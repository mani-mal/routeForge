"""B67 item 1: the answer confidence on the record.

`GenerationResult.confidence` -- the backend's `min(1, exp(mean token
logprob / T))`, or `DEFAULT_CONFIDENCE` when the provider returned no
logprobs -- used to be read once by `Gateway.run` (to decide an escalation)
and dropped. It is now recorded, with its source (`logprob` / `default` /
`none`), on the `step="router"` DecisionRecord, the trace (`sp.*`) and the
`routing_outcomes` row. Recording only: escalation behaviour is unchanged.

Content-free: a number and a closed enum.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.apps.outcomes import trace_features
from app.config.loader import load_settings
from app.gateway.backends import litellm_backend
from app.gateway.backends.litellm_backend import DEFAULT_CONFIDENCE, LiteLLMBackend
from app.gateway.gateway import Gateway, answer_confidence_source
from app.models import DecisionRecord, ExecutionPolicyContext, GenerationResult, Message
from app.routing.router import Router
from tests._litellm_fake import (
    _DeterministicLiteLLM, make_recording_acompletion, make_response, make_test_registry)


def _gen(**kw) -> GenerationResult:
    base = dict(model="m", text="ok", tokens_in=1, tokens_out=1, latency_ms=1.0,
                cost_usd=0.0)
    return GenerationResult(**{**base, **kw})


# --- the backend says where its figure came from ---------------------------------

def _backend_result(monkeypatch, response) -> GenerationResult:
    settings = load_settings()
    registry = make_test_registry(settings)
    backend = LiteLLMBackend(settings, registry=registry)
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(response))
    price = registry.price_for("local-8b")
    return asyncio.run(backend.generate(
        "local-8b", [Message(role="user", content="hi")], price, "cheap", {}))


def test_backend_marks_a_logprob_figure(monkeypatch):
    result = _backend_result(monkeypatch, make_response(logprobs=[-0.1, -0.2]))
    assert result.confidence_source == "logprob"
    assert 0.0 < result.confidence < 1.0


def test_backend_marks_the_default_when_no_logprobs(monkeypatch):
    result = _backend_result(monkeypatch, make_response())
    assert result.confidence == DEFAULT_CONFIDENCE
    assert result.confidence_source == "default"


def test_source_helper():
    assert answer_confidence_source(_gen(confidence=None)) == "none"
    assert answer_confidence_source(
        _gen(confidence=0.7, confidence_source="logprob")) == "logprob"
    assert answer_confidence_source(
        _gen(confidence=0.9, confidence_source="default")) == "default"
    # A backend that reports a figure without saying where it came from is
    # not credited with a measurement.
    assert answer_confidence_source(_gen(confidence=0.95)) == "default"


# --- the DecisionRecord ------------------------------------------------------------

def test_record_drops_the_fields_when_unset():
    dumped = DecisionRecord(step="gateway", chosen=None, reason="x").model_dump()
    assert "answer_confidence" not in dumped
    assert "answer_confidence_source" not in dumped


def test_record_keeps_the_fields_when_set():
    dumped = DecisionRecord(step="router", chosen="m", reason="x",
                            answer_confidence=0.8,
                            answer_confidence_source="logprob").model_dump()
    assert dumped["answer_confidence"] == 0.8
    assert dumped["answer_confidence_source"] == "logprob"


_S = load_settings()
_REG = make_test_registry(_S)


def _gateway():
    backend = _DeterministicLiteLLM(_S, registry=_REG)
    return Gateway(_S, backend, Router(_S, registry=_REG), _REG)


def _ctx() -> ExecutionPolicyContext:
    providers = frozenset({"onprem"})
    return ExecutionPolicyContext(
        request_id="r", tenant_id="t", sensitivity="public", onprem_only=True,
        allowed_providers=providers,
        allowed_models=frozenset(c.name for c in _REG.effective_pool()
                                 if c.provider in providers),
        max_cost_usd=0.05, max_latency_ms=15000, risk_class="low",
        require_verification=False, detected_entities=(), redaction_map_id=None)


def test_router_hop_records_the_confidence_and_escalation_is_unchanged():
    """A low confidence still escalates exactly as before; each router hop
    records ITS OWN answer's figure."""
    gw = _gateway()
    threshold = gw._s.routing.confidence_escalation_threshold
    low = threshold - 0.2
    _, records = asyncio.run(gw.run(
        _ctx(), [Message(role="user", content="hi")], 10, 0.1,
        {"mock_confidence": low}))
    hops = [r for r in records if r.step == "router"]
    assert len(hops) == 2                       # one escalation, as before
    assert hops[0].answer_confidence == pytest.approx(low)
    # the fake labels nothing, so the figure is not credited as measured
    assert hops[0].answer_confidence_source == "default"
    # the escalated call drops mock_confidence -> the fake's own 0.95
    assert hops[1].answer_confidence == pytest.approx(0.95)


def test_high_confidence_does_not_escalate():
    gw = _gateway()
    _, records = asyncio.run(gw.run(
        _ctx(), [Message(role="user", content="hi")], 10, 0.1,
        {"mock_confidence": 0.99}))
    hops = [r for r in records if r.step == "router"]
    assert len(hops) == 1
    assert hops[0].answer_confidence == pytest.approx(0.99)


# --- the outcome row -----------------------------------------------------------------

def test_trace_features_reads_the_first_answer():
    trace = [
        {"step": "router", "chosen": "a", "chosen_tier": "cheap",
         "answer_confidence": 0.4, "answer_confidence_source": "logprob"},
        {"step": "router", "chosen": "b", "chosen_tier": "mid",
         "answer_confidence": 0.9, "answer_confidence_source": "default"},
    ]
    f = trace_features(trace)
    # The FIRST answer -- the one compared against the escalation threshold.
    assert f["answer_confidence"] == 0.4
    assert f["answer_confidence_source"] == "logprob"


def test_an_escalated_request_records_the_triggering_figure():
    """Through the real gateway: a low first answer escalates; the outcome
    row's figure is that first answer's, not the escalated answer's."""
    gw = _gateway()
    low = gw._s.routing.confidence_escalation_threshold - 0.2
    _, records = asyncio.run(gw.run(
        _ctx(), [Message(role="user", content="hi")], 10, 0.1,
        {"mock_confidence": low}))
    trace = [r.model_dump() for r in records]
    assert sum(1 for r in trace if r["step"] == "router") == 2   # it escalated
    f = trace_features(trace)
    assert f["answer_confidence"] == pytest.approx(low)
    assert f["answer_confidence"] < gw._s.routing.confidence_escalation_threshold
    assert f["route_reason"] == "escalation"


def test_trace_features_null_without_a_served_hop():
    f = trace_features([{"step": "cache", "hit": True}])
    assert f["answer_confidence"] is None
    assert f["answer_confidence_source"] is None


def test_trace_features_null_on_an_older_trace():
    f = trace_features([{"step": "router", "chosen": "a", "chosen_tier": "cheap"}])
    assert f["answer_confidence"] is None
    assert f["answer_confidence_source"] is None


# --- the trace -------------------------------------------------------------------------

def test_export_stamps_the_answer_confidence(monkeypatch):
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
        InMemorySpanExporter)

    import app.obs.export as export_mod
    import app.obs.otel as otel
    from tests.test_decision_certificate import _cert_sample

    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
    monkeypatch.setattr(otel, "_provider", provider)

    sample = _cert_sample()
    sample["trace"][0].update(answer_confidence=0.71, answer_confidence_source="logprob")
    export_mod.export_trace(**sample)
    provider.force_flush()
    hop = next(s for s in mem.get_finished_spans() if s.name == "serving.route")
    assert hop.attributes["sp.answer_confidence"] == pytest.approx(0.71)
    assert hop.attributes["sp.answer_confidence_source"] == "logprob"

    mem.clear()
    export_mod.export_trace(**_cert_sample())
    provider.force_flush()
    hop = next(s for s in mem.get_finished_spans() if s.name == "serving.route")
    assert "sp.answer_confidence" not in hop.attributes
    assert "sp.answer_confidence_source" not in hop.attributes
    json.dumps(dict(hop.attributes))            # content-free and serializable


# --- review minor 2: the streaming hop and a failed request ------------------------

def test_the_streaming_router_hop_records_none_with_no_value():
    gw = _gateway()

    async def go():
        stream, records = await gw.run_stream(
            _ctx(), [Message(role="user", content="hi")], 10, 0.1, {})
        await stream.aclose()
        return records

    (hop,) = [r for r in asyncio.run(go()) if r.step == "router"]
    assert hop.answer_confidence_source == "none"
    assert hop.answer_confidence is None
    dumped = hop.model_dump()
    assert dumped["answer_confidence_source"] == "none"
    assert dumped["answer_confidence"] is None


def test_a_backend_failed_row_has_null_confidence_fields():
    from app.apps.outcomes import build_failure_outcome

    failed_hop = DecisionRecord(
        step="gateway", chosen=None, reason="local-8b failed; retrying peer/escalating",
        attempted="local-8b", tier_target="cheap",
        scoring={"candidates": [{"name": "local-8b"}]}).model_dump()
    row = build_failure_outcome(
        status="backend_failed", request_id="r", application_id="a", outcome_ctx={},
        routing_policy_version="v", endpoint_registry_version=None, workload=None,
        workload_source="none", attempts=("local-8b",), routing_trace=[failed_hop])
    assert row["answer_confidence"] is None
    assert row["answer_confidence_source"] is None
