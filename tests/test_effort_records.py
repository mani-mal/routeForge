"""B81 step 2a, Task 5: the router-chosen effort on the trace and routing_outcomes."""
from __future__ import annotations

import json

from app.gateway.backends import litellm_backend
from tests._litellm_fake import CALLS, make_response
from tests.onboarding.harness import add_model, onboard
from tests.test_effort_routing_contract import (_client, _overlay, _post,  # noqa: F401
                                                effort_served)

_COLS = ("reasoning_effort_sent", "reasoning_effort_source", "reasoning_effort_reason",
         "reasoning_effort_shadow", "reasoning_effort_arm")


def _rows(c, app_id):
    r = c.get("/admin/outcomes/export", params={"application_id": app_id})
    assert r.status_code == 200, r.text
    out = [json.loads(ln)["outcome"] for ln in r.text.splitlines() if ln.strip()]
    return [x for x in out if x.get("application_id") == app_id]


def test_outcome_row_carries_first_served_hop(effort_served):
    add_model(effort_served, "eff-rec-a", tier="cheap", reasoning_efforts=["low", "medium"])
    app = onboard(effort_served, "b81s2-rec", reasoning_effort_routing="enforce")
    assert _post(app, max_tokens=400).status_code == 200
    row = _rows(effort_served, "b81s2-rec")[0]
    assert row["reasoning_effort_sent"] == "low"
    assert row["reasoning_effort_source"] == "router"
    assert row["reasoning_effort_reason"] == "default"
    assert row["reasoning_effort_shadow"] == "low"
    assert row["reasoning_effort_arm"] == "treatment"


def test_ceiling_off_row_has_source_none_and_client_row_has_client(tmp_path, monkeypatch):
    # Ceiling off (no overlay): the hop carries no fields -> source "none", rest NULL.
    CALLS.clear()
    from tests.onboarding.harness import conformance_client, disable_seeded_models
    from tests._litellm_fake import make_recording_acompletion
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="ok")))
    with conformance_client() as c:
        disable_seeded_models(c)
        add_model(c, "eff-rec-off", tier="cheap", reasoning_efforts=["low"])
        app = onboard(c, "b81s2-off")
        assert _post(app).status_code == 200
        row = _rows(c, "b81s2-off")[0]
        assert row["reasoning_effort_source"] == "none"
        for k in _COLS:
            if k != "reasoning_effort_source":
                assert row[k] is None


def test_client_valued_row(effort_served):
    add_model(effort_served, "eff-rec-c", tier="cheap", reasoning_efforts=["low", "high"])
    app = onboard(effort_served, "b81s2-cli", reasoning_effort_routing="enforce")
    assert _post(app, max_tokens=400, reasoning_effort="high").status_code == 200
    row = _rows(effort_served, "b81s2-cli")[0]
    assert row["reasoning_effort_source"] == "client"
    assert row["reasoning_effort_sent"] == "high"


def test_failure_row_uses_first_decision_hop(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    with _client(monkeypatch) as c:
        from tests.onboarding.harness import disable_seeded_models
        disable_seeded_models(c)
        add_model(c, "eff-rec-f", tier="cheap", reasoning_efforts=["low"])
        app = onboard(c, "b81s2-fail", reasoning_effort_routing="enforce")

        async def boom(**kwargs):
            raise RuntimeError("upstream connection reset")

        monkeypatch.setattr(litellm_backend, "acompletion", boom)
        r = _post(app, max_tokens=400)
        assert r.status_code >= 500, r.text
        rows = _rows(c, "b81s2-fail")
    assert rows and rows[0]["status"] == "backend_failed"
    assert rows[0]["reasoning_effort_source"] == "router"
    assert rows[0]["reasoning_effort_sent"] == "low"
    assert rows[0]["reasoning_effort_reason"] == "default"


def _spans_for(monkeypatch, rec_extra):
    from app.obs import export as export_mod
    from app.obs import otel
    from tests.test_decision_certificate import _cert_sample
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
    monkeypatch.setattr(otel, "_provider", provider)
    kw = _cert_sample()
    kw["trace"][0].update({"step": "router", **rec_extra})
    export_mod.export_trace(**kw)
    provider.force_flush()
    return {s.name: s.attributes for s in mem.get_finished_spans()}["serving.router"]


def test_trace_attributes(monkeypatch):
    a = _spans_for(monkeypatch, {
        "reasoning_effort_source": "router", "reasoning_effort_sent": "low",
        "reasoning_effort_reason": "default", "reasoning_effort_shadow": "low",
        "reasoning_effort_arm": "treatment"})
    assert a["sp.reasoning_effort_source"] == "router"
    assert a["sp.reasoning_effort_sent"] == "low"
    assert a["sp.reasoning_effort_reason"] == "default"
    assert a["sp.reasoning_effort_shadow"] == "low"
    assert a["sp.reasoning_effort_arm"] == "treatment"
    b = _spans_for(monkeypatch, {"reasoning_effort_source": "none"})
    assert b["sp.reasoning_effort_source"] == "none"
    assert b["sp.reasoning_effort_sent"] == "unset"
    for k in ("reason", "shadow", "arm"):
        assert f"sp.reasoning_effort_{k}" not in b
    # Ceiling off: the hop has no field at all -> no attribute at all (final
    # review F3: a non-opted app's span gains nothing; this used to default
    # the source to "none").
    c = _spans_for(monkeypatch, {})
    assert not [k for k in c if k.startswith("sp.reasoning_effort_")]


def test_failover_row_names_the_served_hop(tmp_path, monkeypatch):
    """On-prem -> on-prem failover: A (sent `low`) fails, B serves at `medium`
    (it declares only that). The row's effort columns name B, not A."""
    from tests.onboarding.harness import disable_seeded_models
    _overlay(tmp_path, monkeypatch)
    with _client(monkeypatch) as c:
        disable_seeded_models(c)
        add_model(c, "eff-rec-fa", tier="cheap", price_input=0.01, price_output=0.01,
                  reasoning_efforts=["low"])
        add_model(c, "eff-rec-fb", tier="cheap", price_input=0.5, price_output=0.5,
                  reasoning_efforts=["medium"])
        app = onboard(c, "b81s2-rec-fo", reasoning_effort_routing="enforce")
        CALLS.clear()

        async def first_fails(**kwargs):
            CALLS.append(kwargs)
            if len(CALLS) == 1:
                raise RuntimeError("upstream connection reset")
            return make_response(content="ok")

        monkeypatch.setattr(litellm_backend, "acompletion", first_fails)
        assert _post(app, max_tokens=400).status_code == 200
        assert [k.get("reasoning_effort") for k in CALLS] == ["low", "medium"]
        row = _rows(c, "b81s2-rec-fo")[0]
    assert row["reasoning_effort_sent"] == "medium"
    assert row["reasoning_effort_source"] == "router"
    assert row["reasoning_effort_reason"] == "default"
    assert row["reasoning_effort_shadow"] == "medium"
