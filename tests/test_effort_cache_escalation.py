"""B81 step 2a, Task 6: the semantic cache keys on the planned/sent effort, and
effort-first escalation -- at the HTTP boundary (`CALLS`), per
`.claude/skills/consumer-contract-tests/SKILL.md`.

Cache rule (design §8.1, D-14): the lookup key is the client's value, else the
level `planned_effort` gives before any candidate is known; the store key is the
level the served hop actually sent. When the two differ nothing is stored
(`effort_mismatch` on the CacheRecord). The key is the LEVEL, not who set it: a
client `low` and a router `low` share a partition, because the design keys on
the level an answer was produced at and nothing else.

Effort-first escalation (design §7, D-11, owner decision 2): behind
`escalate_effort_first`, logprob-sourced only, once per request, and it spends
the same `max_escalations` budget, so a request never makes more calls.
"""
from __future__ import annotations

import pytest

from app.gateway.backends import litellm_backend
from tests._litellm_fake import CALLS, make_response
from tests.onboarding.harness import (add_model, conformance_client,
                                      disable_seeded_models, onboard, set_policy_direct)
from tests.test_reasoning_effort import _ASK

_SERVING = "semantic_cache:\n  enabled: true\n"


def _routing(*, min_="low", max_="high", default="low", first=False, max_esc=1) -> str:
    return ('reasoning_effort_routing:\n'
            '  mode: "enforce"\n'
            f'  levels: {{min: {min_}, max: {max_}}}\n'
            f'  default: {default}\n'
            f'  escalate_effort_first: {"true" if first else "false"}\n'
            f'max_escalations: {max_esc}\n')


def _overlay(tmp_path, monkeypatch, **routing) -> None:
    (tmp_path / "routing.yaml").write_text(_routing(**routing))
    (tmp_path / "serving.yaml").write_text(_SERVING)
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(tmp_path))


def _backend(monkeypatch, *responses):
    """Serve `responses` in order (the last one repeats); record every call."""
    CALLS.clear()

    async def _call(**kwargs):
        CALLS.append(kwargs)
        return responses[min(len(CALLS), len(responses)) - 1]

    monkeypatch.setattr(litellm_backend, "acompletion", _call)


def _post(app, **extra):
    return app.client.post("/v1/chat/completions", headers=app.headers,
                           json={"messages": _ASK, **extra})


def _content(r) -> str:
    return r.json()["choices"][0]["message"]["content"]


def _cache_rec(body) -> dict:
    recs = [h for h in body["trace"] if h.get("step") == "cache"]
    assert recs, body["trace"]
    return recs[0]


def _router_hops(body) -> list[dict]:
    return [h for h in body["trace"] if h["step"] == "router" and h.get("chosen")]


def _slug(call) -> str:
    return call["model"].split("/", 1)[1]


# --- The cache -------------------------------------------------------------

def test_planned_lookup_and_matching_store(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    _backend(monkeypatch, make_response(content="LOW"))
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-c-match", tier="cheap", reasoning_efforts=["low"])
        app = onboard(c, "b81s2-c-match", reasoning_effort_routing="enforce")
        CALLS.clear()
        first = _post(app, max_tokens=400)
        second = _post(app, max_tokens=400)
    assert first.status_code == 200 and second.status_code == 200, second.text
    assert len(CALLS) == 1
    assert CALLS[0]["reasoning_effort"] == "low"
    assert _cache_rec(second.json())["hit"] is True
    assert _content(second) == "LOW"
    pol = second.json()["policy"]
    assert pol["reasoning_effort"] == "low"
    assert pol["reasoning_effort_source"] == "router"


def test_router_low_answer_never_serves_a_non_opted_request(tmp_path, monkeypatch):
    """Carried release blocker (Task 4): a router-sent `low` answer used to be
    stored under the client-effort partition (absent), so the same app's next
    non-opted request was served it."""
    _overlay(tmp_path, monkeypatch)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-c-leak", tier="cheap", reasoning_efforts=["low"])
        app = onboard(c, "b81s2-c-leak", reasoning_effort_routing="enforce")
        _backend(monkeypatch, make_response(content="LOW"))
        assert _post(app, max_tokens=400).status_code == 200
        assert CALLS[-1]["reasoning_effort"] == "low"

        # (a) The app opts out: its request is keyed absent (model default).
        set_policy_direct(c, "b81s2-c-leak", reasoning_effort_routing="off")
        _backend(monkeypatch, make_response(content="DEFAULT"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert len(CALLS) == 1, "the router-low answer was served to a non-opted request"
        assert "reasoning_effort" not in CALLS[-1]
        assert _content(r) == "DEFAULT"
        assert _cache_rec(r.json())["hit"] is False

        # (b) A client `low`: the same level, so the same key (design §8.1
        # keys on the level only). Served the `low` answer, without a router
        # stamp -- the client set the level, not the router.
        _backend(monkeypatch, make_response(content="CLIENT"))
        r = _post(app, max_tokens=400, reasoning_effort="low")
        assert r.status_code == 200, r.text
        assert CALLS == []
        assert _content(r) == "LOW"
        assert "reasoning_effort_source" not in r.json()["policy"]


def test_absent_entry_never_serves_planned_low(tmp_path, monkeypatch):
    # Seed an absent-keyed (model default) entry the way the cache gets one:
    # a control-arm request, which `store`s under `reasoning_effort=None`.
    _overlay(tmp_path, monkeypatch)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-c-absent", tier="cheap", reasoning_efforts=["low"])
        app = onboard(c, "b81s2-c-absent", reasoning_effort_routing="enforce",
                      reasoning_effort_sample_rate=0.0)
        _backend(monkeypatch, make_response(content="ABSENT"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert "reasoning_effort" not in CALLS[-1]   # control arm: model default
        # Treated: planned `low` must not be served the absent entry.
        set_policy_direct(c, "b81s2-c-absent", reasoning_effort_sample_rate=1.0)
        _backend(monkeypatch, make_response(content="LOW"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert len(CALLS) == 1
        assert CALLS[-1]["reasoning_effort"] == "low"
        assert _content(r) == "LOW"
        # The reverse: control-arm requests are keyed absent and are served
        # the absent entry, never the `low` one.
        set_policy_direct(c, "b81s2-c-absent", reasoning_effort_sample_rate=0.0)
        _backend(monkeypatch, make_response(content="NEW"))
        r = _post(app, max_tokens=400)
        assert CALLS == []
        assert _content(r) == "ABSENT"
        assert "reasoning_effort_source" not in r.json()["policy"]


def test_round_up_mismatch_is_not_stored(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-c-round", tier="cheap", reasoning_efforts=["medium"])
        app = onboard(c, "b81s2-c-round", reasoning_effort_routing="enforce")
        _backend(monkeypatch, make_response(content="MEDIUM"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert CALLS[-1]["reasoning_effort"] == "medium"   # planned low, rounded UP
        assert "effort_mismatch" in _cache_rec(r.json())["bypass_reason"]
        assert c.app.state.cache.size == 0
        r = _post(app, max_tokens=400)
        assert len(CALLS) == 2
        assert _cache_rec(r.json())["hit"] is False


def test_none_partition_is_distinct(tmp_path, monkeypatch):
    """Review Focus 3: `none` is a real level, never the absent key."""
    _overlay(tmp_path, monkeypatch, min_="none", default="none")
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-c-none", tier="cheap", reasoning_efforts=["none", "low"])
        app = onboard(c, "b81s2-c-none", reasoning_effort_routing="enforce",
                      reasoning_effort_sample_rate=0.0)
        _backend(monkeypatch, make_response(content="ABSENT"))
        assert _post(app, max_tokens=400).status_code == 200
        assert "reasoning_effort" not in CALLS[-1]
        set_policy_direct(c, "b81s2-c-none", reasoning_effort_sample_rate=1.0)
        _backend(monkeypatch, make_response(content="NONE"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert len(CALLS) == 1
        assert CALLS[-1]["reasoning_effort"] == "none"
        assert _content(r) == "NONE"
        # Stored under `none`: the next treated request is served it.
        r = _post(app, max_tokens=400)
        assert len(CALLS) == 1
        assert _content(r) == "NONE"
        assert r.json()["policy"]["reasoning_effort"] == "none"


# --- Effort-first escalation ------------------------------------------------

_UNSURE = make_response(content="UNSURE", logprobs=[-10.0] * 5)
_SURE = make_response(content="SURE", logprobs=[-0.01] * 5)


def test_effort_first_escalation(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch, first=True)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-e-cheap", tier="cheap", reasoning_efforts=["low", "medium"])
        add_model(c, "eff-e-mid", tier="mid", price_input=1.0, price_output=1.0,
                  reasoning_efforts=["low", "medium"])
        app = onboard(c, "b81s2-e-first", reasoning_effort_routing="enforce")
        _backend(monkeypatch, _UNSURE, _SURE)
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        size = c.app.state.cache.size
    assert len(CALLS) == 2
    assert CALLS[0]["model"] == CALLS[1]["model"]
    assert [c_["reasoning_effort"] for c_ in CALLS] == ["low", "medium"]
    body = r.json()
    hops = _router_hops(body)
    assert [h["chosen"] for h in hops] == ["eff-e-cheap", "eff-e-cheap"]
    assert hops[0]["reasoning_effort_reason"] == "default"
    assert hops[1]["reasoning_effort_reason"] == "escalated"
    assert hops[1]["reasoning_effort_sent"] == "medium"
    assert hops[1]["reasoning_effort_source"] == "router"
    assert body["policy"]["reasoning_effort"] == "medium"
    # Cost is accumulated per call: both hops are paid for.
    assert all(h["actual_cost_usd"] is not None for h in hops)
    # Served `medium` against the planned `low`: nothing is stored.
    assert "effort_mismatch" in _cache_rec(body)["bypass_reason"]
    assert size == 0


_FALLBACK = {
    "no_higher_declared": dict(routing={"first": True}, declared=["low"], capped=True),
    "above_levels_max": dict(routing={"first": True, "max_": "low"},
                             declared=["low", "medium"], capped=True),
    "above_uncapped_medium": dict(routing={"first": True},
                                  declared=["medium", "high"], capped=False),
    "default_confidence": dict(routing={"first": True}, declared=["low", "medium"],
                               capped=True, default_conf=0.1),
    "flag_off": dict(routing={"first": False}, declared=["low", "medium"], capped=True),
}


@pytest.mark.parametrize("case", sorted(_FALLBACK))
def test_effort_first_falls_back_to_tier(case, tmp_path, monkeypatch):
    """Review Focus 2, and carried item 2: the tier escalation's mid call
    carries NO reasoning effort (`min_tier` set: a hard abstain)."""
    spec = _FALLBACK[case]
    _overlay(tmp_path, monkeypatch, **spec["routing"])
    first = _UNSURE
    if "default_conf" in spec:
        # A figure the backend did not measure (no logprobs) but below the
        # threshold: today it tier-escalates, and it must never go effort-first.
        monkeypatch.setattr(litellm_backend, "DEFAULT_CONFIDENCE", spec["default_conf"])
        first = make_response(content="UNSURE")
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-f-cheap", tier="cheap", reasoning_efforts=spec["declared"])
        add_model(c, "eff-f-mid", tier="mid", price_input=1.0, price_output=1.0,
                  reasoning_efforts=["low", "medium", "high"])
        app = onboard(c, f"b81s2-f-{case.replace('_', '-')}",
                      reasoning_effort_routing="enforce")
        _backend(monkeypatch, first, _SURE)
        r = _post(app, **({"max_tokens": 400} if spec["capped"] else {}))
        assert r.status_code == 200, r.text
    assert len(CALLS) == 2                        # the call bound: 1 + max_escalations
    assert _slug(CALLS[0]) == "eff-f-cheap"
    assert _slug(CALLS[1]) == "eff-f-mid"         # a tier escalation, not same-model
    assert "reasoning_effort" not in CALLS[1]
    hops = _router_hops(r.json())
    assert hops[0]["reasoning_effort_source"] == "router"
    assert hops[1]["reasoning_effort_reason"] == "risk_floor"
    assert all(h.get("reasoning_effort_reason") != "escalated" for h in hops)


def test_default_confidence_above_threshold_makes_no_second_call(tmp_path, monkeypatch):
    """Case (d) as it ships: no logprobs -> the default figure, which never escalates."""
    _overlay(tmp_path, monkeypatch, first=True)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-d-cheap", tier="cheap", reasoning_efforts=["low", "medium"])
        add_model(c, "eff-d-mid", tier="mid", price_input=1.0, price_output=1.0)
        app = onboard(c, "b81s2-d-default", reasoning_effort_routing="enforce")
        _backend(monkeypatch, make_response(content="DEFAULT"))
        assert _post(app, max_tokens=400).status_code == 200
    assert len(CALLS) == 1


@pytest.mark.parametrize("max_esc", [0, 1, 2])
def test_call_bound_holds(max_esc, tmp_path, monkeypatch):
    """Owner decision 2: effort-first spends `max_escalations`; every hop
    unsure, so the request makes exactly 1 + max_escalations calls, as today."""
    _overlay(tmp_path, monkeypatch, first=True, max_esc=max_esc)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-b-cheap", tier="cheap", reasoning_efforts=["low", "medium", "high"])
        add_model(c, "eff-b-mid", tier="mid", price_input=1.0, price_output=1.0,
                  reasoning_efforts=["low", "medium", "high"])
        add_model(c, "eff-b-frontier", tier="frontier", price_input=2.0, price_output=2.0)
        app = onboard(c, f"b81s2-b-{max_esc}", reasoning_effort_routing="enforce")
        _backend(monkeypatch, _UNSURE)
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
    assert len(CALLS) == 1 + max_esc
    efforts = [c_.get("reasoning_effort") for c_ in CALLS]
    if max_esc >= 1:
        # The first escalation is effort-first (once per request) ...
        assert _slug(CALLS[1]) == "eff-b-cheap" and efforts[:2] == ["low", "medium"]
    if max_esc >= 2:
        # ... and the second is a tier escalation, never a second effort step.
        assert _slug(CALLS[2]) == "eff-b-mid" and efforts[2] is None


# --- Review round 1 ----------------------------------------------------------

@pytest.mark.parametrize("flag", [True, False])
def test_frontier_hop_never_effort_escalates(flag, tmp_path, monkeypatch):
    """I1: effort-first runs only where a tier escalation would run today, so a
    top-tier hop makes exactly one call with the flag on, as with it off."""
    _overlay(tmp_path, monkeypatch, first=flag)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-t-top", tier="frontier", reasoning_efforts=["low", "medium"])
        app = onboard(c, f"b81s2-t-top-{flag}".lower(), reasoning_effort_routing="enforce")
        _backend(monkeypatch, _UNSURE, _SURE)
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
    assert len(CALLS) == 1
    assert CALLS[0]["reasoning_effort"] == "low"


def _escalating_app(c, app_id):
    disable_seeded_models(c)
    add_model(c, "eff-k-cheap", tier="cheap", reasoning_efforts=["low", "medium"])
    # A same-tier peer the re-send must never turn into.
    add_model(c, "eff-k-peer", tier="cheap", price_input=0.5, price_output=0.5,
              reasoning_efforts=["low", "medium"])
    return onboard(c, app_id, reasoning_effort_routing="enforce")


def _assert_kept_first_answer(r):
    assert r.status_code == 200, r.text
    assert _content(r) == "UNSURE"
    body = r.json()
    hops = _router_hops(body)
    assert [h["chosen"] for h in hops] == ["eff-k-cheap"]
    skip = [h for h in body["trace"] if h["step"] == "gateway"
            and "effort escalation skipped" in (h.get("reason") or "")]
    assert len(skip) == 1, body["trace"]
    assert body["policy"]["reasoning_effort"] == "low"
    return body


def test_failed_effort_resend_keeps_the_served_answer(tmp_path, monkeypatch):
    """I2: the re-send raises -> the first answer is kept; no lateral call."""
    _overlay(tmp_path, monkeypatch, first=True)
    with conformance_client() as c:
        app = _escalating_app(c, "b81s2-k-raise")
        CALLS.clear()

        async def second_fails(**kwargs):
            CALLS.append(kwargs)
            if len(CALLS) == 2:
                raise RuntimeError("upstream connection reset")
            return _UNSURE

        monkeypatch.setattr(litellm_backend, "acompletion", second_fails)
        r = _post(app, max_tokens=400)
    assert len(CALLS) == 2
    assert [_slug(k) for k in CALLS] == ["eff-k-cheap", "eff-k-cheap"]
    assert [k["reasoning_effort"] for k in CALLS] == ["low", "medium"]
    body = _assert_kept_first_answer(r)
    failed = [h for h in body["trace"] if h["step"] == "gateway" and h.get("attempted")]
    assert len(failed) == 1
    assert failed[0]["attempted"] == "eff-k-cheap"
    assert failed[0]["reasoning_effort_sent"] == "medium"
    assert failed[0]["reasoning_effort_reason"] == "escalated"


def test_full_endpoint_on_resend_keeps_the_served_answer(tmp_path, monkeypatch):
    """I2: the endpoint is full when the re-send asks for a slot -> same."""
    from app.gateway.gateway import Gateway
    _overlay(tmp_path, monkeypatch, first=True)
    seen: list[str] = []

    async def slot(self, slug, request_id):
        seen.append(slug)
        return (True, None) if len(seen) == 2 else (False, None)

    monkeypatch.setattr(Gateway, "_acquire_slot", slot)
    with conformance_client() as c:
        app = _escalating_app(c, "b81s2-k-full")
        _backend(monkeypatch, _UNSURE)
        r = _post(app, max_tokens=400)
    assert seen == ["eff-k-cheap", "eff-k-cheap"]
    assert len(CALLS) == 1
    _assert_kept_first_answer(r)


def test_shadow_answer_is_stored_under_absent(tmp_path, monkeypatch):
    """M3: shadow sends nothing, plans nothing, so it stores under absent."""
    _overlay(tmp_path, monkeypatch)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-s-shadow", tier="cheap", reasoning_efforts=["low"])
        app = onboard(c, "b81s2-s-shadow", reasoning_effort_routing="shadow")
        _backend(monkeypatch, make_response(content="SHADOW"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert "reasoning_effort" not in CALLS[-1]
        assert "effort_mismatch" not in _cache_rec(r.json())["bypass_reason"]
        # An absent-keyed request (the app opted out) is served it ...
        set_policy_direct(c, "b81s2-s-shadow", reasoning_effort_routing="off")
        r = _post(app, max_tokens=400)
        assert len(CALLS) == 1 and _content(r) == "SHADOW"
        # ... and a request planned at `low` is not.
        set_policy_direct(c, "b81s2-s-shadow", reasoning_effort_routing="enforce")
        r = _post(app, max_tokens=400)
        assert len(CALLS) == 2 and CALLS[-1]["reasoning_effort"] == "low"


def test_planned_low_on_undeclared_candidate_stores_nothing(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-u-undecl", tier="cheap")
        app = onboard(c, "b81s2-u-undecl", reasoning_effort_routing="enforce")
        _backend(monkeypatch, make_response(content="X"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert "reasoning_effort" not in CALLS[-1]
        assert "effort_mismatch" in _cache_rec(r.json())["bypass_reason"]
        assert c.app.state.cache.size == 0


def test_planned_low_on_cloud_candidate_stores_nothing(tmp_path, monkeypatch):
    (tmp_path / "routing.yaml").write_text(_routing())
    (tmp_path / "serving.yaml").write_text(_SERVING + "providers:\n  azure: {enabled: true}\n")
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(tmp_path))
    with conformance_client() as c:
        disable_seeded_models(c)
        app = onboard(c, "b81s2-u-cloud", reasoning_effort_routing="enforce",
                      allowed_providers=["azure"], max_cost_usd_per_request=5.0)
        _backend(monkeypatch, make_response(content="X"))
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert CALLS[-1]["model"].startswith("azure/")
        assert "reasoning_effort" not in CALLS[-1]
        assert _router_hops(r.json())[-1]["reasoning_effort_reason"] == "cloud_candidate"
        assert "effort_mismatch" in _cache_rec(r.json())["bypass_reason"]
        assert c.app.state.cache.size == 0


def test_failed_effort_resend_is_not_a_failover(tmp_path, monkeypatch):
    """Task 7 carried item: the failed re-send's gateway record stays in the
    trace and in `backend_errors`, but it is not a failover -- the served
    answer was kept. The row's `route_reason` is what it would be without the
    re-send, and the response certificate's `failover_attempts` is 0."""
    import json as _json
    _overlay(tmp_path, monkeypatch, first=True)
    with conformance_client() as c:
        app = _escalating_app(c, "b81s2-k-nofo")
        CALLS.clear()

        async def second_fails(**kwargs):
            CALLS.append(kwargs)
            if len(CALLS) == 2:
                raise RuntimeError("upstream connection reset")
            return _UNSURE

        monkeypatch.setattr(litellm_backend, "acompletion", second_fails)
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        assert [_slug(k) for k in CALLS] == ["eff-k-cheap", "eff-k-cheap"]
        assert [k.get("reasoning_effort") for k in CALLS] == ["low", "medium"]
        exp = c.get("/admin/outcomes/export", params={"application_id": "b81s2-k-nofo"})
        assert exp.status_code == 200, exp.text
        rows = [_json.loads(ln)["outcome"] for ln in exp.text.splitlines() if ln.strip()]
    policy = r.json()["policy"]
    assert policy["failover_attempts"] == 0
    row = next(x for x in rows if x.get("application_id") == "b81s2-k-nofo")
    assert row["status"] == "ok"
    # Two cheap on-prem candidates, cheap length tier: the reason the same
    # request reads with no re-send at all.
    assert row["route_reason"] == "length_tier"
    assert row["attempts"] == ["eff-k-cheap", "eff-k-cheap"]
    assert [e["model"] for e in row["backend_errors"]] == ["eff-k-cheap"]
    assert row["backend_errors"][0]["effort_escalation"] is True
