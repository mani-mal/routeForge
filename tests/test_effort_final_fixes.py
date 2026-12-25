"""B81 step 2a, final-review fix wave -- at the HTTP boundary where it can be.

F1: the randomised arm is a property of the REQUEST, computed once (with
`planned_effort`, before any candidate check) and recorded on EVERY outcome row
of the request -- served, failed over to cloud, and semantic-cache hits -- so a
treatment request's failures never vanish from the A/B as `no_arm`.

F2: the effort arm hashes `"effort:" + request_id`, so it is independent of the
B108 adaptive arm (which hashes the bare id) at equal rates.

F3: an app the feature does not reach (ceiling `off`) gets no new trace
attribute; its outcome row's `reasoning_effort_source` is `client` when the
client sent a value, else `none`.
"""
from __future__ import annotations

import json

from app.eval.effort_report import summarize_effort
from app.gateway.backends import litellm_backend
from tests._litellm_fake import CALLS, make_recording_acompletion, make_response
from tests.onboarding.harness import (add_model, conformance_client,
                                      disable_seeded_models, onboard)
from tests.test_reasoning_effort import _ASK

_ROUTING = ('reasoning_effort_routing:\n'
            '  mode: "enforce"\n'
            '  levels: {min: low, max: high}\n'
            '  default: low\n')


def _overlay(tmp_path, monkeypatch, *, routing: str | None = _ROUTING,
             serving: str | None = None) -> None:
    if routing is not None:
        (tmp_path / "routing.yaml").write_text(routing)
    if serving is not None:
        (tmp_path / "serving.yaml").write_text(serving)
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(tmp_path))


def _post(app, **extra):
    return app.client.post("/v1/chat/completions", headers=app.headers,
                           json={"messages": _ASK, **extra})


def _rows(c, app_id):
    r = c.get("/admin/outcomes/export", params={"application_id": app_id})
    assert r.status_code == 200, r.text
    out = [json.loads(ln)["outcome"] for ln in r.text.splitlines() if ln.strip()]
    return [x for x in out if x.get("application_id") == app_id]


# --- F1: the arm is the request's ---------------------------------------------

def test_treatment_failover_to_cloud_row_keeps_its_arm(tmp_path, monkeypatch):
    """The on-prem attempt (sent `low`) errors; azure serves. The served hop
    is a cloud candidate (no hop arm), but the REQUEST was treatment."""
    _overlay(tmp_path, monkeypatch, serving="providers:\n  azure: {enabled: true}\n")
    CALLS.clear()

    async def first_fails(**kwargs):
        CALLS.append(kwargs)
        if len(CALLS) == 1:
            raise RuntimeError("upstream connection reset")
        return make_response(content="ok")

    monkeypatch.setattr(litellm_backend, "acompletion", first_fails)
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-ff-fo", tier="cheap", price_input=0.01, price_output=0.01,
                  reasoning_efforts=["low", "medium"])
        app = onboard(c, "b81s2-ff-fo", reasoning_effort_routing="enforce",
                      allowed_providers=["onprem", "azure"], max_cost_usd_per_request=5.0)
        CALLS.clear()
        r = _post(app, max_tokens=400)
        assert r.status_code == 200, r.text
        rows = _rows(c, "b81s2-ff-fo")
    assert CALLS[0]["reasoning_effort"] == "low"
    assert CALLS[1]["model"].startswith("azure/")
    assert len(rows) == 1
    row = rows[0]
    # The per-hop fields still describe the served (cloud) hop ...
    assert row["reasoning_effort_reason"] == "cloud_candidate"
    assert row["reasoning_effort_source"] == "none"
    # ... the arm describes the request.
    assert row["reasoning_effort_arm"] == "treatment"
    # The report compares it; nothing is excluded as `no_arm`.
    s = summarize_effort(rows, min_per_arm=1, resamples=10)
    assert s["n_armed"] == 1 and s["excluded"] == {}


def test_cache_hit_rows_carry_their_arm(tmp_path, monkeypatch):
    """A semantic-cache hit has no router hop; its row still has the arm --
    treatment (planned-key hit) and control (absent-key hit)."""
    _overlay(tmp_path, monkeypatch, serving="semantic_cache:\n  enabled: true\n")
    CALLS.clear()
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="ok")))
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-ff-c", tier="cheap", reasoning_efforts=["low"])
        treat = onboard(c, "b81s2-ff-ct", reasoning_effort_routing="enforce")
        ctrl = onboard(c, "b81s2-ff-cc", reasoning_effort_routing="enforce",
                       reasoning_effort_sample_rate=0.0)
        for app in (treat, ctrl):
            first, second = _post(app, max_tokens=400), _post(app, max_tokens=400)
            assert first.status_code == second.status_code == 200, second.text
            assert [h for h in second.json()["trace"]
                    if h.get("step") == "cache"][0]["hit"] is True
        t_rows, c_rows = _rows(c, "b81s2-ff-ct"), _rows(c, "b81s2-ff-cc")
    assert len(t_rows) == len(c_rows) == 2
    assert sorted(r["cache_hit"] for r in t_rows) == [False, True]
    assert {r["reasoning_effort_arm"] for r in t_rows} == {"treatment"}
    assert {r["reasoning_effort_arm"] for r in c_rows} == {"control"}
    s = summarize_effort(t_rows + c_rows, min_per_arm=1, resamples=10)
    assert s["n_armed"] == 4 and s["excluded"] == {}


# --- F2: the effort hash is salted --------------------------------------------

def test_effort_arm_is_independent_of_the_adaptive_arm():
    from app.routing.adaptive import sampled
    from app.routing.effort import effort_sampled
    ids = [f"req-{i:05d}" for i in range(1000)]
    adaptive = {i for i in ids if sampled(i, 0.5)}
    effort = {i for i in ids if effort_sampled(i, 0.5)}
    assert 400 < len(adaptive) < 600 and 400 < len(effort) < 600
    overlap = len(adaptive & effort) / len(ids)
    assert 0.20 < overlap < 0.30, overlap          # independent: ~25%, not ~50%
    assert effort == {i for i in ids if effort_sampled(i, 0.5)}   # deterministic
    assert all(effort_sampled(i, 0.5) == sampled("effort:" + i, 0.5) for i in ids)


# --- F3: non-opted apps -------------------------------------------------------

def _mem_spans(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from app.obs import otel
    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
    monkeypatch.setattr(otel, "_provider", provider)
    return mem, provider


def _off_run(tmp_path, monkeypatch, app_id, **extra):
    _overlay(tmp_path, monkeypatch, routing=_ROUTING.replace('"enforce"', '"off"'))
    CALLS.clear()
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="ok")))
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-ff-off", tier="cheap", reasoning_efforts=["low", "high"])
        app = onboard(c, app_id)
        mem, provider = _mem_spans(monkeypatch)
        r = _post(app, max_tokens=400, **extra)
        assert r.status_code == 200, r.text
        provider.force_flush()
        rows = _rows(c, app_id)
    spans = [dict(s.attributes) for s in mem.get_finished_spans()]
    assert spans, "no span was exported"
    return spans, rows


def _no_effort_attrs(spans):
    for a in spans:
        assert not [k for k in a if k.startswith("sp.reasoning_effort_")], a


def test_off_ceiling_client_value_no_new_attribute_row_source_client(tmp_path, monkeypatch):
    spans, rows = _off_run(tmp_path, monkeypatch, "b81s2-ff-offc", reasoning_effort="high")
    assert CALLS[-1]["reasoning_effort"] == "high"
    _no_effort_attrs(spans)
    assert any(a.get("sp.reasoning_effort") == "high" for a in spans)   # step 1, unchanged
    (row,) = rows
    assert row["reasoning_effort_source"] == "client"
    assert row["reasoning_effort_sent"] == "high"
    for k in ("reasoning_effort_reason", "reasoning_effort_shadow", "reasoning_effort_arm"):
        assert row[k] is None


def test_off_ceiling_no_client_value_no_new_attribute_row_source_none(tmp_path, monkeypatch):
    spans, rows = _off_run(tmp_path, monkeypatch, "b81s2-ff-offn")
    assert "reasoning_effort" not in CALLS[-1]
    _no_effort_attrs(spans)
    (row,) = rows
    assert row["reasoning_effort_source"] == "none"
    for k in ("reasoning_effort_sent", "reasoning_effort_reason",
              "reasoning_effort_shadow", "reasoning_effort_arm"):
        assert row[k] is None


def test_hop_arm_planned_level_and_request_arm_agree():
    """One salted split: wherever a hop has an arm it is the request's arm,
    and `planned_effort` plans a level exactly for the treatment arm."""
    from app.routing.effort import choose_effort, planned_effort, request_arm
    from tests.routing.test_effort_choose import _DECLARED, _ctx, _pol
    pol = _pol(rate=0.5)
    for i in range(200):
        ctx = _ctx(request_id=f"r-{i}")
        arm = request_arm(pol, ctx)
        assert arm in ("treatment", "control")
        assert choose_effort(pol, ctx, _DECLARED, None, None, onprem_openai=True,
                             output_capped=True).arm == arm
        assert (planned_effort(pol, ctx, output_capped=True) is not None) == (arm == "treatment")
