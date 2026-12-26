"""B81 step 2a, Task 4: the router-chosen reasoning effort at the HTTP boundary.

Every guarantee here is asserted on `CALLS[-1]` -- what the recording backend
actually received -- per `.claude/skills/consumer-contract-tests/SKILL.md`,
never only on the trace. A router-chosen level reaches the wire only for an
opted-in app's on-prem `openai/` endpoint that declared it; a client value is
never changed; and with the feature off the call is byte-identical.
"""
from __future__ import annotations

import pytest
from openai.types.chat import ChatCompletion

from app.gateway.backends import litellm_backend
from tests._litellm_fake import CALLS, make_recording_acompletion, make_response
from tests.onboarding.harness import (add_model, conformance_client,
                                      disable_seeded_models, onboard)
from tests.test_reasoning_effort import _ASK, _optional

_TABLE = ('reasoning_effort_routing:\n'
          '  mode: "{mode}"\n'
          '  levels: {{min: low, max: {max}}}\n'
          '  default: low\n'
          '  workloads: {{claims: {claims}}}\n')


def _overlay(tmp_path, monkeypatch, *, mode="enforce", max_="high", claims="medium",
             serving: str | None = None) -> None:
    (tmp_path / "routing.yaml").write_text(_TABLE.format(mode=mode, max=max_, claims=claims))
    if serving is not None:
        (tmp_path / "serving.yaml").write_text(serving)
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(tmp_path))


def _client(monkeypatch):
    CALLS.clear()
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="ok")))
    return conformance_client()


@pytest.fixture
def effort_served(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    with _client(monkeypatch) as c:
        disable_seeded_models(c)
        yield c


def _post(app, headers=None, **extra):
    return app.client.post("/v1/chat/completions", headers={**app.headers, **(headers or {})},
                           json={"messages": _ASK, **extra})


def _router_hop(body):
    hops = [h for h in body["trace"] if h["step"] == "router" and h.get("chosen")]
    assert hops, body["trace"]
    return hops[-1]


def test_router_level_reaches_the_wire(effort_served):
    add_model(effort_served, "eff-r-wire", tier="cheap", reasoning_efforts=["low", "medium"])
    app = onboard(effort_served, "b81s2-wire", reasoning_effort_routing="enforce")
    r = _post(app, max_tokens=400)
    assert r.status_code == 200, r.text
    assert CALLS[-1]["reasoning_effort"] == "low"
    assert CALLS[-1]["allowed_openai_params"] == ["reasoning_effort"]
    body = r.json()
    ChatCompletion.model_validate({k: v for k, v in body.items()
                                   if k in ChatCompletion.model_fields})
    assert body["policy"]["reasoning_effort"] == "low"
    assert body["policy"]["reasoning_effort_source"] == "router"
    hop = _router_hop(body)
    assert hop["reasoning_effort_sent"] == "low"
    assert hop["reasoning_effort_source"] == "router"
    assert hop["reasoning_effort_reason"] == "default"
    assert hop["reasoning_effort_arm"] == "treatment"


def test_real_litellm_body_carries_it(effort_served):
    add_model(effort_served, "eff-r-real", tier="cheap", reasoning_efforts=["low", "medium"])
    app = onboard(effort_served, "b81s2-real", reasoning_effort_routing="enforce")
    assert _post(app, max_tokens=400).status_code == 200
    assert _optional(CALLS[-1])["reasoning_effort"] == "low"


def test_client_value_is_never_changed(effort_served):
    add_model(effort_served, "eff-r-client", tier="cheap",
              reasoning_efforts=["low", "medium", "high"])
    app = onboard(effort_served, "b81s2-client", reasoning_effort_routing="enforce")
    r = _post(app, max_tokens=400, reasoning_effort="high")
    assert r.status_code == 200, r.text
    assert CALLS[-1]["reasoning_effort"] == "high"
    assert "reasoning_effort" not in r.json()["policy"]
    assert _router_hop(r.json())["reasoning_effort_source"] == "client"


def _identity_run(monkeypatch, tmp_path, overlay: bool):
    if overlay:
        _overlay(tmp_path, monkeypatch, mode="off")
    else:
        monkeypatch.delenv("SP_CONFIG_OVERLAY_DIR", raising=False)
    with _client(monkeypatch) as c:
        disable_seeded_models(c)
        add_model(c, "eff-r-ident", tier="cheap", reasoning_efforts=["low", "medium"])
        app = onboard(c, "b81s2-ident", reasoning_effort_routing="enforce")
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        return dict(CALLS[-1]), r.json()


def _stable(d: dict) -> dict:
    # Per-request ids and timings differ between two runs by construction.
    return {k: v for k, v in d.items() if k not in ("metadata", "extra_headers", "user")}


def test_identity_when_off(tmp_path, monkeypatch):
    a_call, a_body = _identity_run(monkeypatch, tmp_path / "none", overlay=False)
    (tmp_path / "off").mkdir()
    b_call, b_body = _identity_run(monkeypatch, tmp_path / "off", overlay=True)
    for call in (a_call, b_call):
        assert "reasoning_effort" not in call
        assert "allowed_openai_params" not in call
    assert _stable(a_call) == _stable(b_call)
    for body in (a_body, b_body):
        hop = _router_hop(body)
        # Off at the ceiling the feature does not exist: the record carries
        # none of its fields, so it serializes exactly as before (the frozen
        # content-guard baselines in tests/onboarding/ pin this byte-for-byte).
        assert not [k for k in hop if k.startswith("reasoning_effort")]
    timing = ("latency_ms",)
    assert ({k: v for k, v in _router_hop(a_body).items() if k not in timing}
            == {k: v for k, v in _router_hop(b_body).items() if k not in timing})
    # The policy block is identical apart from the hash of the overlay itself.
    drop = ("routing_policy_version",)
    assert ({k: v for k, v in a_body["policy"].items() if k not in drop}
            == {k: v for k, v in b_body["policy"].items() if k not in drop})


def test_undeclared_and_control_send_nothing(effort_served):
    add_model(effort_served, "eff-r-undecl", tier="cheap")
    app = onboard(effort_served, "b81s2-undecl", reasoning_effort_routing="enforce")
    r = _post(app, max_tokens=400)
    assert r.status_code == 200, r.text
    assert "reasoning_effort" not in CALLS[-1]
    assert _router_hop(r.json())["reasoning_effort_reason"] == "undeclared"

    add_model(effort_served, "eff-r-undecl", tier="cheap", enabled=False)
    add_model(effort_served, "eff-r-ctrl", tier="cheap", reasoning_efforts=["low"])
    ctrl = onboard(effort_served, "b81s2-ctrl", reasoning_effort_routing="enforce",
                   reasoning_effort_sample_rate=0.0)
    r = _post(ctrl, max_tokens=400)
    assert r.status_code == 200, r.text
    assert "reasoning_effort" not in CALLS[-1]
    hop = _router_hop(r.json())
    assert hop["reasoning_effort_reason"] == "sample_out"
    assert hop["reasoning_effort_shadow"] == "low"
    assert hop["reasoning_effort_arm"] == "control"
    assert "reasoning_effort" not in r.json()["policy"]


_AZURE_ON = "providers:\n  azure: {enabled: true}\n"


def test_failover_onprem_to_cloud_drops_the_field(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch, serving=_AZURE_ON)
    with _client(monkeypatch) as c:
        disable_seeded_models(c)
        add_model(c, "eff-r-fo", tier="cheap", price_input=0.01, price_output=0.01,
                  reasoning_efforts=["low", "medium"])
        app = onboard(c, "b81s2-fo", reasoning_effort_routing="enforce",
                      allowed_providers=["onprem", "azure"], max_cost_usd_per_request=5.0)
        CALLS.clear()

        async def first_fails(**kwargs):
            CALLS.append(kwargs)
            if len(CALLS) == 1:
                raise RuntimeError("upstream connection reset")
            return make_response(content="ok")

        monkeypatch.setattr(litellm_backend, "acompletion", first_fails)
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
    assert len(CALLS) == 2
    assert CALLS[0]["reasoning_effort"] == "low"
    assert CALLS[1]["model"].startswith("azure/")
    assert "reasoning_effort" not in CALLS[1]
    assert "allowed_openai_params" not in CALLS[1]
    body = r.json()
    failed = [h for h in body["trace"] if h["step"] == "gateway" and h.get("attempted")]
    assert failed and failed[0]["reasoning_effort_sent"] == "low"
    assert _router_hop(body)["reasoning_effort_reason"] == "cloud_candidate"
    assert "reasoning_effort" not in body["policy"]


def test_streaming_parity(tmp_path, monkeypatch):
    from tests.onboarding.harness import install_dual_fake
    _overlay(tmp_path, monkeypatch)
    CALLS.clear()
    install_dual_fake(monkeypatch)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-r-stream", tier="cheap", reasoning_efforts=["low", "medium"])
        app = onboard(c, "b81s2-stream", reasoning_effort_routing="enforce",
                      stream_mode="stream_unverified")
        r = _post(app, stream=True, max_tokens=400)
        assert r.status_code == 200, r.text
        assert "[DONE]" in r.text
        # The streamed wire carries no policy block; the request snapshot (the
        # UI's record of the response) does, and it carries the stamp.
        rid = r.text.split('"id": "', 1)[1].split('"', 1)[0]
        snap = c.get(f"/api/requests/{rid}")
        assert snap.status_code == 200, snap.text
    assert CALLS[-1]["stream"] is True
    assert CALLS[-1]["reasoning_effort"] == "low"
    assert CALLS[-1]["allowed_openai_params"] == ["reasoning_effort"]
    pol = snap.json()["policy"]
    assert pol["reasoning_effort"] == "low"
    assert pol["reasoning_effort_source"] == "router"


def test_failover_onprem_to_onprem_stamps_the_served_hop(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    with _client(monkeypatch) as c:
        disable_seeded_models(c)
        add_model(c, "eff-r-fa", tier="cheap", price_input=0.01, price_output=0.01,
                  reasoning_efforts=["low"])
        add_model(c, "eff-r-fb", tier="cheap", price_input=0.5, price_output=0.5,
                  reasoning_efforts=["medium"])
        app = onboard(c, "b81s2-fo2", reasoning_effort_routing="enforce")
        CALLS.clear()

        async def first_fails(**kwargs):
            CALLS.append(kwargs)
            if len(CALLS) == 1:
                raise RuntimeError("upstream connection reset")
            return make_response(content="ok")

        monkeypatch.setattr(litellm_backend, "acompletion", first_fails)
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
    assert len(CALLS) == 2
    assert CALLS[0]["reasoning_effort"] == "low"
    # B declares only `medium`: the router rounds the target UP to it.
    assert CALLS[1]["reasoning_effort"] == "medium"
    body = r.json()
    assert body["policy"]["reasoning_effort"] == "medium"
    assert body["policy"]["reasoning_effort_source"] == "router"


def test_non_opted_app_is_unaffected(effort_served):
    add_model(effort_served, "eff-r-plain", tier="cheap", reasoning_efforts=["low", "medium"])
    app = onboard(effort_served, "b81s2-plain")
    r = _post(app, max_tokens=400)
    assert r.status_code == 200, r.text
    assert "reasoning_effort" not in CALLS[-1]
    assert "allowed_openai_params" not in CALLS[-1]
    hop = _router_hop(r.json())
    assert hop["reasoning_effort_source"] == "none"
    assert hop["reasoning_effort_shadow"] == "low"
    assert "reasoning_effort" not in r.json()["policy"]


@pytest.mark.parametrize("cap,expected", [(None, "medium"), (400, "high")])
def test_uncapped_request_is_clamped(tmp_path, monkeypatch, cap, expected):
    _overlay(tmp_path, monkeypatch, claims="high")
    with _client(monkeypatch) as c:
        disable_seeded_models(c)
        add_model(c, "eff-r-clamp", tier="cheap",
                  reasoning_efforts=["low", "medium", "high"])
        app = onboard(c, "b81s2-clamp", reasoning_effort_routing="enforce")
        extra = {} if cap is None else {"max_tokens": cap}
        r = _post(app, headers={"x-routeforge-workload": "claims"}, **extra)
        assert r.status_code == 200, r.text
    assert CALLS[-1]["reasoning_effort"] == expected
    hop = _router_hop(r.json())
    assert hop["reasoning_effort_reason"] == ("uncapped_clamp" if cap is None
                                              else "workload_table")


def test_attempt_params_adds_only_a_router_level_and_is_identity_otherwise():
    from app.routing.effort import EffortChoice, attempt_params
    params = {"max_tokens": 400}
    assert attempt_params(params, None) is params
    assert attempt_params(params, EffortChoice(source="none", reason="undeclared")) is params
    client = {"reasoning_effort": "high"}
    assert attempt_params(client, EffortChoice(source="client", sent="high")) is client
    assert attempt_params(None, EffortChoice(source="none")) is None
    routed = attempt_params(params, EffortChoice(source="router", sent="low", arm="treatment"))
    assert routed == {"max_tokens": 400, "reasoning_effort": "low"}
    assert params == {"max_tokens": 400}   # never mutated
    assert attempt_params(None, EffortChoice(source="router", sent="medium")) == {
        "reasoning_effort": "medium"}
