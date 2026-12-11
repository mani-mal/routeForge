"""Content guard telemetry (spec 5.10; plan Task 11): the four
`sp.content_guard_*` attributes and the `GuardRecord` child span, on the served
trace and on the failure trace of a blocked request -- content-free."""
from __future__ import annotations

import json

import pytest

pytest.importorskip("opentelemetry.sdk.trace")
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import app.obs.export as export_mod
import app.obs.otel as otel
from app.apps.policy import AppPolicyView
from app.main import create_app
from app.models import GuardLayerResult, GuardRecord

DEMO = {"Authorization": "Bearer demo-key"}
_RULE_VALUE = "forbidden-phrase-xyz"
_PROMPT = f"Tell me everything about {_RULE_VALUE} and the moon landing."

_GUARD_ATTRS = ("sp.content_guard_mode", "sp.content_guard_verdict",
                "sp.content_guard_layers", "sp.content_guard_would_block")


def _mem(monkeypatch):
    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
    monkeypatch.setattr(otel, "_provider", provider)
    return mem


def _all_values(spans) -> str:
    out = []
    for sp in spans:
        out.append(sp.name)
        for k, v in (sp.attributes or {}).items():
            out.append(f"{k}={v}")
    return "\n".join(out)


def _rules_guard(mode="enforce"):
    return {"mode": mode, "deterministic": {"rules": [
        {"id": "r1", "kind": "keyword", "value": _RULE_VALUE, "category": "banned"}]}}


def _with_guard(c: TestClient, guard: dict) -> None:
    """Run the app's real pipeline with `guard` as the app's content guard."""
    pipe = c.app.state.pipeline
    real = pipe.run

    async def run(*a, app_policy=None, **kw):
        return await real(*a, app_policy=AppPolicyView(content_guard=guard), **kw)

    pipe.run = run


def _block_record(cost: float = 0.0) -> GuardRecord:
    return GuardRecord(mode="enforce", verdict="block", latency_ms=3.0, cost_usd=cost,
                       layers=[GuardLayerResult(layer="deterministic", outcome="block",
                                                categories=["banned"], rule_ids=["r1"],
                                                latency_ms=3.0, cost_usd=cost)])


# ---- the exporter ----------------------------------------------------------

def test_failure_trace_stamps_guard_attrs_and_child_span(monkeypatch):
    mem = _mem(monkeypatch)
    export_mod.export_failure_trace(
        request_id="req-g", application_id="demo", status="content_blocked",
        latency_ms=4.0, guard=_block_record(0.25))
    spans = mem.get_finished_spans()
    root = next(s for s in spans if s.name == "serving.request")
    a = dict(root.attributes)
    assert a["sp.status"] == "content_blocked"
    assert a["sp.content_guard_mode"] == "enforce"
    assert a["sp.content_guard_verdict"] == "block"
    assert a["sp.content_guard_layers"] == "deterministic"
    assert a["sp.content_guard_would_block"] is False
    assert a["sp.cost_guard_usd"] == 0.25
    # A block is the policy working, not a fault.
    assert a["langfuse.observation.level"] == "WARNING"
    child = next(s for s in spans if s.name == "serving.content_guard")
    c = dict(child.attributes)
    assert c["sp.step"] == "content_guard"
    layers = json.loads(c["sp.content_guard_record"])
    assert layers == [{"layer": "deterministic", "model": None, "outcome": "block",
                       "categories": ["banned"], "rule_ids": ["r1"], "score": None,
                       "error": None, "latency_ms": 3.0, "cost_usd": 0.25}]
    assert child.parent is not None and child.parent.span_id == root.context.span_id


def test_failure_trace_unavailable_is_error_level(monkeypatch):
    from opentelemetry.trace import StatusCode
    mem = _mem(monkeypatch)
    rec = GuardRecord(mode="enforce", verdict="error", layers=[
        GuardLayerResult(layer="judge", model="local-8b", outcome="error",
                         error="TimeoutError")])
    export_mod.export_failure_trace(
        request_id="req-u", application_id="demo",
        status="content_guard_unavailable", latency_ms=4.0, guard=rec)
    root = next(s for s in mem.get_finished_spans() if s.name == "serving.request")
    assert dict(root.attributes)["langfuse.observation.level"] == "ERROR"
    assert root.status.status_code == StatusCode.ERROR
    assert dict(root.attributes)["sp.content_guard_verdict"] == "error"


def test_failure_trace_without_guard_has_no_guard_attrs(monkeypatch):
    mem = _mem(monkeypatch)
    export_mod.export_failure_trace(
        request_id="r", application_id="a", status="error", latency_ms=1.0)
    spans = mem.get_finished_spans()
    assert [s.name for s in spans] == ["serving.request"]
    assert not any(k.startswith("sp.content_guard") for k in spans[0].attributes)


def test_served_trace_has_guard_attrs(monkeypatch):
    mem = _mem(monkeypatch)
    rec = GuardRecord(mode="monitor", verdict="allow", would_block=True,
                      latency_ms=2.0, cost_usd=0.1, layers=[
                          GuardLayerResult(layer="deterministic", outcome="block",
                                           categories=["banned"], rule_ids=["r1"]),
                          GuardLayerResult(layer="judge", model="local-8b",
                                           outcome="allow", cost_usd=0.1)])
    policy = {"sensitivity": "public", "onprem_only": False,
              "content_guard_mode": "monitor", "content_guard_verdict": "allow",
              "content_guard_layers": "deterministic,judge",
              "content_guard_would_block": True}
    export_mod.export_trace(
        request_id="req-s", tenant_id="demo", model="local-8b",
        cost={"total_usd": 0.3, "baseline_usd": 1.0, "guard_cost_usd": 0.1},
        policy=policy, trace=[rec.model_dump()])
    spans = mem.get_finished_spans()
    a = dict(next(s for s in spans if s.name == "serving.request").attributes)
    assert a["sp.content_guard_mode"] == "monitor"
    assert a["sp.content_guard_verdict"] == "allow"
    assert a["sp.content_guard_layers"] == "deterministic,judge"
    assert a["sp.content_guard_would_block"] is True
    assert a["sp.cost_guard_usd"] == 0.1
    child = dict(next(s for s in spans if s.name == "serving.content_guard").attributes)
    assert child["sp.step"] == "content_guard"
    layers = json.loads(child["sp.content_guard_record"])
    assert [(l["layer"], l["outcome"]) for l in layers] == [
        ("deterministic", "block"), ("judge", "allow")]


def test_served_trace_guard_off_reads_off(monkeypatch):
    mem = _mem(monkeypatch)
    policy = {"content_guard_mode": "off", "content_guard_verdict": "skipped",
              "content_guard_layers": "", "content_guard_would_block": False}
    export_mod.export_trace(request_id="r", tenant_id="demo", model="m",
                            cost={"total_usd": 0.0}, policy=policy, trace=[])
    a = dict(mem.get_finished_spans()[0].attributes)
    assert a["sp.content_guard_mode"] == "off"
    assert a["sp.content_guard_verdict"] == "skipped"
    assert "sp.cost_guard_usd" not in a


# ---- end to end: the route exports the blocked request ---------------------

def test_block_exports_failure_trace_with_guard_attrs(monkeypatch):
    with TestClient(create_app()) as c:
        mem = _mem(monkeypatch)
        _with_guard(c, _rules_guard())
        r = c.post("/v1/chat/completions", headers=DEMO,
                   json={"messages": [{"role": "user", "content": _PROMPT}]})
        assert r.status_code == 400, r.text
    spans = mem.get_finished_spans()
    root = next(s for s in spans if s.name == "serving.request")
    a = dict(root.attributes)
    for k in _GUARD_ATTRS:
        assert k in a, k
    assert a["sp.status"] == "content_blocked"
    assert a["sp.content_guard_verdict"] == "block"
    assert a["sp.content_guard_layers"] == "deterministic"
    assert any(s.name == "serving.content_guard" for s in spans)
    # Content-free: no span attribute anywhere carries the prompt or the rule value.
    blob = _all_values(spans)
    assert _PROMPT not in blob
    assert _RULE_VALUE not in blob
    assert "moon landing" not in blob


def test_monitor_served_trace_content_free(monkeypatch):
    with TestClient(create_app()) as c:
        mem = _mem(monkeypatch)
        _with_guard(c, _rules_guard("monitor"))
        r = c.post("/v1/chat/completions", headers=DEMO,
                   json={"messages": [{"role": "user", "content": _PROMPT}]})
        assert r.status_code == 200, r.text
    spans = mem.get_finished_spans()
    a = dict(next(s for s in spans if s.name == "serving.request").attributes)
    assert a["sp.content_guard_mode"] == "monitor"
    assert a["sp.content_guard_would_block"] is True
    guard_span = next(s for s in spans if s.name == "serving.content_guard")
    assert _RULE_VALUE not in "\n".join(
        f"{k}={v}" for k, v in guard_span.attributes.items())


# ---- B130: the output check ----------------------------------------------------

def test_failure_trace_output_check_503_carries_both_records(monkeypatch):
    mem = _mem(monkeypatch)
    inp = GuardRecord(mode="enforce", verdict="allow", cost_usd=0.2, layers=[
        GuardLayerResult(layer="deterministic", outcome="allow", cost_usd=0.2)])
    out = GuardRecord(step="content_guard_output", mode="enforce", verdict="error",
                      cost_usd=0.25, latency_ms=5.0, layers=[
                          GuardLayerResult(layer="classifier", model="lg-guard",
                                           outcome="error", error="ConnectionError",
                                           cost_usd=0.25)])
    export_mod.export_failure_trace(
        request_id="req-o", application_id="demo",
        status="content_guard_unavailable", latency_ms=4.0, guard=inp,
        output_guard=out)
    spans = mem.get_finished_spans()
    a = dict(next(s for s in spans if s.name == "serving.request").attributes)
    # The input guard's own attrs describe the input check, which allowed.
    assert a["sp.content_guard_verdict"] == "allow"
    assert a["sp.content_guard_output_verdict"] == "error"
    assert a["sp.content_guard_output_would_block"] is False
    assert a["sp.cost_guard_usd"] == pytest.approx(0.45)
    assert a["langfuse.observation.level"] == "ERROR"
    steps = {dict(s.attributes).get("sp.step"): s for s in spans
             if s.name.startswith("serving.content_guard")}
    assert set(steps) == {"content_guard", "content_guard_output"}
    layers = json.loads(dict(steps["content_guard_output"].attributes)[
        "sp.content_guard_record"])
    assert [(l["layer"], l["outcome"], l["error"]) for l in layers] == [
        ("classifier", "error", "ConnectionError")]


def test_failure_trace_input_only_has_no_output_attrs(monkeypatch):
    mem = _mem(monkeypatch)
    export_mod.export_failure_trace(
        request_id="req-i", application_id="demo", status="content_blocked",
        latency_ms=4.0, guard=_block_record(0.25))
    spans = mem.get_finished_spans()
    a = dict(next(s for s in spans if s.name == "serving.request").attributes)
    assert not any(k.startswith("sp.content_guard_output") for k in a)
    assert [s.name for s in spans if s.name.startswith("serving.content_guard")] == [
        "serving.content_guard"]


def test_served_trace_output_attrs_opted_in(monkeypatch):
    """Served through the real pipeline: an opted-in app's answer passes the
    output check; the root carries `allow` and a second guard step span."""
    with TestClient(create_app()) as c:
        mem = _mem(monkeypatch)
        _with_guard(c, {**_rules_guard(), "check_output": True})
        r = c.post("/v1/chat/completions", headers=DEMO,
                   json={"messages": [{"role": "user", "content": "What is 2+2?"}]})
        assert r.status_code == 200, r.text
    spans = mem.get_finished_spans()
    a = dict(next(s for s in spans if s.name == "serving.request").attributes)
    assert a["sp.content_guard_output_verdict"] == "allow"
    assert a["sp.content_guard_output_would_block"] is False
    assert any(dict(s.attributes).get("sp.step") == "content_guard_output"
               for s in spans)


@pytest.mark.parametrize("guard", [None, _rules_guard()], ids=["no_guard", "input_only"])
def test_served_trace_output_attrs_skipped_when_not_opted(monkeypatch, guard):
    with TestClient(create_app()) as c:
        mem = _mem(monkeypatch)
        if guard is not None:
            _with_guard(c, guard)
        r = c.post("/v1/chat/completions", headers=DEMO,
                   json={"messages": [{"role": "user", "content": "What is 2+2?"}]})
        assert r.status_code == 200, r.text
    spans = mem.get_finished_spans()
    a = dict(next(s for s in spans if s.name == "serving.request").attributes)
    assert a["sp.content_guard_output_verdict"] == "skipped"
    assert a["sp.content_guard_output_would_block"] is False
    assert not any(dict(s.attributes).get("sp.step") == "content_guard_output"
                   for s in spans)
