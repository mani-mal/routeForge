"""B119: pipeline/route behaviour of the detector executor fix.

* the gate is the bounded entry hop: a full lane refuses the request
  fail-closed (`DetectorOverloaded` -> 503 `detector_overloaded`) and nothing
  past the gate runs;
* a failing per-app Presidio build is cached briefly, still failing closed;
* hops with no detector work do not queue (egress tool-call redaction with no
  tool_calls, step-9 verify over an empty completion, the export hop under a
  working `full` capture) -- and the output is identical to what the queued
  hop produced;
* hops WITH detector work still queue, with unchanged redaction.

Stand-ins come from tests/test_gate_off_event_loop.py: `_RecordingDetector`
is a RegexDetector subclass, so the pool treats it as an expensive engine.
"""
from __future__ import annotations

import asyncio
import json
import threading
import time

import pytest

from app.errors import DetectorOverloaded, PolicyGateError

from app.output.verify import verify
from app.policy import detector_pool, detectors
from app.policy.detector_pool import start_request_timing
from app.policy.gate import redact_tool_calls_with_entities
from tests.test_gate_off_event_loop import (
    _SSN, _RecordingDetector, _SpyGateway, _ToolCallBackend, _pipeline,
    _request, _tool_request,
)


@pytest.fixture(autouse=True)
def _pool_defaults():
    detector_pool.configure(max_queued=detector_pool.DEFAULT_MAX_QUEUED,
                            stream_lane=True)
    yield
    detector_pool.configure(max_queued=detector_pool.DEFAULT_MAX_QUEUED,
                            stream_lane=True)


def _hops(timing) -> dict:
    return json.loads(timing.by_hop_json())


def _executor_jobs(timing, hop: str) -> int:
    return _hops(timing).get(hop, [0])[0]


class _EmptyToolCallBackend(_ToolCallBackend):
    """A tool-call-only turn: no completion text, one tool call with an SSN."""

    async def generate(self, *a, **kw):
        result = await super().generate(*a, **kw)
        return result.model_copy(update={"text": ""})


# --- bounded admission at the gate --------------------------------------------


@pytest.mark.parametrize("stream", [False, True])
def test_gate_refused_when_its_lane_is_full_and_nothing_past_it_runs(stream: bool):
    detector_pool.configure(max_queued=1, stream_lane=True)
    det = _RecordingDetector()
    pipeline = _pipeline(det)
    _SpyGateway.calls = 0

    async def main():
        release = threading.Event()
        # Another request's long pass runs, and one more waits behind it.
        running = asyncio.create_task(detector_pool.run_detector_for(
            det, release.wait, 5, hop_label="gate", admit=True))
        await asyncio.sleep(0.05)
        queued = asyncio.create_task(detector_pool.run_detector_for(
            det, lambda: None, hop_label="gate", admit=True))
        await asyncio.sleep(0.05)
        assert detector_pool.lane_stats(det)["waiting"] == 1
        try:
            if stream:
                await pipeline.run_stream("req-b119-full-s", "acme", _request())
            else:
                await pipeline.run("req-b119-full", "acme", _request())
        finally:
            release.set()
            await asyncio.gather(running, queued)

    det.thread_names.clear()
    with pytest.raises(DetectorOverloaded) as exc:
        asyncio.run(main())
    assert isinstance(exc.value, PolicyGateError)
    assert _SpyGateway.calls == 0
    assert det.thread_names == [], "the refused gate pass ran anyway"


def test_overloaded_maps_to_503_with_its_own_code_and_is_metered_as_rejected(monkeypatch):
    from fastapi.testclient import TestClient

    from app.api import routes
    from app.main import create_app
    from tests.test_stream_unverified import _make_app

    client = TestClient(create_app())
    token = _make_app(client, "b119-overload", stream_mode="off")

    async def refuse(*_a, **_kw):
        raise DetectorOverloaded("detector queue full (64 waiting; hop=gate)")

    monkeypatch.setattr(client.app.state.pipeline, "run", refuse)
    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(routes.metrics, "observe_request",
                        lambda model, status: seen.append((model, status)))
    r = client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "auto", "messages": [
                        {"role": "user", "content": "What is 2+2?"}]})
    assert r.status_code == 503, r.text
    err = r.json()["error"]
    assert err["code"] == "detector_overloaded"
    assert isinstance(err["type"], str) and err["type"]   # OpenAI error envelope
    assert "queue" in err["message"]
    # Same treatment as any other gate failure.
    assert ("-", "rejected") in seen


def test_gate_failure_and_overload_share_the_rejection_classification():
    from app.api import routes
    for exc in (PolicyGateError("x"), DetectorOverloaded("y")):
        assert routes._outcome_failure_status(exc) is None
        assert routes._usage_reject_reason(exc) is None
        assert routes._error_status_detail(exc)[0] == 503
    assert routes._error_status_detail(PolicyGateError("x"))[2] == "policy_unavailable"


# --- failed per-app builds are cached ---------------------------------------


def test_failed_per_app_presidio_build_is_cached_and_still_fails_closed(monkeypatch):
    import app.pipeline as pipeline_mod
    from app.apps.policy import AppPolicyView
    from app.policy.detectors import RegexDetector

    attempts: list[float] = []

    def failing_make(mode):
        assert mode == "presidio"
        attempts.append(time.monotonic())
        raise OSError("spaCy model en_core_web_lg not found")

    now = [1000.0]
    monkeypatch.setattr(pipeline_mod, "make_detector", failing_make)
    monkeypatch.setattr(pipeline_mod, "_monotonic", lambda: now[0])
    pipeline = _pipeline(RegexDetector())
    policy = AppPolicyView(pii_detection="presidio")
    _SpyGateway.calls = 0

    def run_once():
        with pytest.raises(PolicyGateError):
            asyncio.run(pipeline.run("b", "acme", _request(), app_policy=policy))

    run_once()
    assert len(attempts) == 1
    now[0] += pipeline_mod.DETECTOR_BUILD_FAILURE_TTL_S - 1
    run_once()                      # inside the window: refused, no rebuild
    assert len(attempts) == 1
    now[0] += 2
    run_once()                      # window over: one retry
    assert len(attempts) == 2
    assert _SpyGateway.calls == 0
    assert "presidio" not in pipeline._detectors


def test_build_failure_ttl_is_thirty_seconds():
    import app.pipeline as pipeline_mod
    assert pipeline_mod.DETECTOR_BUILD_FAILURE_TTL_S == 30.0


# --- hops with no detector work do not queue --------------------------------


def test_egress_redaction_with_no_tool_calls_does_not_queue():
    det = _RecordingDetector()
    pipeline = _pipeline(det)

    async def main():
        timing = start_request_timing()
        out = await pipeline.run("req-b119-no-tc", "acme", _request())
        return timing, out

    timing, out = asyncio.run(main())
    assert out["choices"][0]["message"].get("tool_calls") in (None, [])
    assert "egress_redact" not in _hops(timing)
    assert _executor_jobs(timing, "gate") == 1        # the gate still went off-loop
    assert _executor_jobs(timing, "verify") == 1      # a non-empty completion is scanned


def test_egress_redaction_with_tool_calls_still_queues_and_redacts_the_same():
    det = _RecordingDetector()
    pipeline = _pipeline(det, backend_cls=_ToolCallBackend)

    async def main():
        timing = start_request_timing()
        out = await pipeline.run("req-b119-tc", "acme", _tool_request())
        return timing, out

    timing, out = asyncio.run(main())
    assert _executor_jobs(timing, "egress_redact") == 1
    sent = out["choices"][0]["message"]["tool_calls"]
    raw = [{"id": "call_1", "type": "function",
            "function": {"name": "lookup", "arguments": f'{{"ssn": "{_SSN}"}}'}}]
    expected = redact_tool_calls_with_entities(raw, detectors.RegexDetector(), 0.5).tool_calls
    assert sent == expected
    assert _SSN not in json.dumps(sent)


def test_verify_over_an_empty_completion_does_not_queue_and_records_the_same():
    det = _RecordingDetector()
    pipeline = _pipeline(det, backend_cls=_EmptyToolCallBackend)

    async def main():
        timing = start_request_timing()
        out = await pipeline.run("req-b119-empty", "acme", _tool_request())
        return timing, out

    timing, out = asyncio.run(main())
    assert _executor_jobs(timing, "verify") == 0       # inline: nothing queued
    assert _executor_jobs(timing, "egress_redact") == 1   # the tool call IS scanned
    msg = out["choices"][0]["message"]
    assert (msg.get("content") or "") == ""
    assert _SSN not in json.dumps(msg["tool_calls"])
    vrec = next(r for r in out["trace"] if r.get("step") == "verify")
    # What the queued pass recorded over "" -- computed with the real detector.
    ctx = type("Ctx", (), {"require_verification": vrec["required"]})()
    _text, expected = verify(detectors.RegexDetector(), ctx, "", client_output="redact")
    # Tool-call entity types are folded in after verify; compare the rest.
    assert vrec["passed"] == expected.passed
    assert vrec["reason"] == expected.reason
    assert vrec["performed"] == expected.performed
    assert set(vrec["entities_found"]) == {"US_SSN"}


def test_export_under_working_full_capture_does_not_queue(monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from fastapi.testclient import TestClient
    from opentelemetry import trace as otel_trace

    from app.api import routes
    from app.main import create_app
    from app.obs import export
    from tests.test_gate_off_event_loop import _expensive_app_detector, _on_detector_thread
    from tests.test_raw_completion_capture import force_full_capture_with_enforced_client
    from tests.test_trace_full_io import _make_full_app

    export_threads: list[bool] = []
    real_export = routes.export_trace

    def recording_export(**kw):
        export_threads.append(_on_detector_thread())
        return real_export(**kw)

    monkeypatch.setattr(routes, "export_trace", recording_export)
    monkeypatch.setattr(export, "get_app_tracer",
                        lambda *a, **k: otel_trace.get_tracer("b119-test"))
    _expensive_app_detector(monkeypatch)
    force_full_capture_with_enforced_client(monkeypatch)

    client = TestClient(create_app())
    token = _make_full_app(client, "b119-full-ok", enforced_client=True)
    r = client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "auto", "messages": [
                        {"role": "user", "content": f"my ssn is {_SSN}"}]})
    assert r.status_code == 200, r.text
    assert export_threads == [False], (
        f"a full export with a working tracer queued on the executor: {export_threads}")
    assert r.json()["display"]["mode"] == "full"
    assert not detectors.OFF_LOOP_VIOLATIONS


def test_export_needs_detector_decision():
    from app.obs.export import export_needs_detector

    det = object()
    ok_project = type("LF", (), {"host": "h", "public_key": "p", "secret_key": "s"})()
    kw = dict(raw_prompt="raw", prompt="p", redacted_prompt=None, completion="c")
    assert export_needs_detector("off", app_langfuse=None, detector=det, **kw) is False
    assert export_needs_detector("redacted", app_langfuse=None, detector=None, **kw) is False
    assert export_needs_detector("redacted", app_langfuse=None, detector=det, **kw) is True
    # The prompt is already redacted by the gate and the completion is empty:
    # the export has nothing left to scan.
    assert export_needs_detector(
        "redacted", app_langfuse=None, detector=det, raw_prompt="raw", prompt="p",
        redacted_prompt="<X>", completion="") is False
    assert export_needs_detector(
        "redacted", app_langfuse=None, detector=det, raw_prompt="raw", prompt="p",
        redacted_prompt="<X>", completion="c") is True
    assert export_needs_detector(
        "redacted", app_langfuse=None, detector=det, raw_prompt="", prompt="p",
        redacted_prompt=None, completion="") is True
    # `full` with no own project is `redacted` on the shared tracer.
    assert export_needs_detector("full", app_langfuse=None, detector=det, **kw) is True
    assert export_needs_detector("full", app_langfuse=ok_project, detector=det,
                                 tracer_ok=lambda _lf: True, **kw) is False
    # B118's downgrade case stays on the executor.
    assert export_needs_detector("full", app_langfuse=ok_project, detector=det,
                                 tracer_ok=lambda _lf: False, **kw) is True


def test_display_needs_detector_decision():
    from app.obs.redact import redacted_copy_needs_detector
    assert redacted_copy_needs_detector("", None) is False
    assert redacted_copy_needs_detector("text", "<X>") is False
    assert redacted_copy_needs_detector("text", None) is True


# --- single-sourced raw check for the tool view ----------------------------


def test_tool_view_detector_is_none_only_for_raw_model_input():
    from app.pipeline import Pipeline

    class _Eff:
        def __init__(self, mi):
            self.protection = type("P", (), {"model_input": mi})()

    class _Reps:
        detector = object()

    assert Pipeline._tool_view_detector(_Reps(), _Eff("raw")) is None
    assert Pipeline._tool_view_detector(_Reps(), _Eff("redact")) is _Reps.detector



@pytest.mark.parametrize("required", [False, True])
@pytest.mark.parametrize("client_output", ["redact", "raw"])
def test_verify_detector_gives_identical_results_on_empty_and_non_empty_text(
        required, client_output):
    """`verify_detector` swaps only the ENGINE for an empty text: the per-app
    layers still run, so even a custom recognizer that matches the empty
    string redacts exactly as the queued pass did."""
    from app.output.verify import verify_detector
    from app.policy.effective import EffectiveDetector, FilteredDetector
    from app.policy.recognizers import CustomRecognizer

    engine = _RecordingDetector()
    det = EffectiveDetector(FilteredDetector(engine, ["PERSON"]),
                            [CustomRecognizer("ODD", r"\d*")])
    ctx = type("Ctx", (), {"require_verification": required})()
    for text in ("", " ", f"ssn {_SSN}"):
        chosen = verify_detector(det, text)
        expected = verify(det, ctx, text, client_output=client_output)
        assert verify(chosen, ctx, text, client_output=client_output) == expected
        assert (detector_pool.needs_detector_executor(chosen) is (text != "")), text
    # The original detector is untouched by the swap.
    assert det._base._base is engine


# --- fix wave ------------------------------------------------------------------


@pytest.mark.parametrize("stream_mode", ["stream_unverified", "incremental_verify"])
def test_overloaded_gate_on_a_live_stream_is_a_503_before_any_stream_bytes(
        monkeypatch, stream_mode):
    """A real-token stream (no keepalive) runs the gate eagerly in
    `run_stream`, before the response starts: an overloaded gate must be a
    plain 503 JSON error, never a 200 SSE stream with an error frame."""
    from fastapi.testclient import TestClient

    import app.pipeline as pipeline_mod
    from app.main import create_app
    from tests.test_stream_unverified import _make_app

    real = pipeline_mod.run_detector_for

    async def refusing(detector, fn, /, *args, admit=False, **kw):
        if admit:
            raise DetectorOverloaded("detector queue full (64 waiting; hop=gate)")
        return await real(detector, fn, *args, admit=admit, **kw)

    monkeypatch.setattr(pipeline_mod, "run_detector_for", refusing)
    client = TestClient(create_app())
    token = _make_app(client, f"b119-live-{stream_mode}", stream_mode=stream_mode)
    r = client.post("/v1/chat/completions",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"model": "auto", "stream": True, "messages": [
                        {"role": "user", "content": "What is 2+2?"}]})
    assert r.status_code == 503, r.text
    assert not r.headers.get("content-type", "").startswith("text/event-stream")
    assert "data:" not in r.text
    assert r.json()["error"]["code"] == "detector_overloaded"


def test_first_real_build_failure_is_counted_too(monkeypatch):
    pytest.importorskip("prometheus_client")
    from prometheus_client import REGISTRY

    import app.pipeline as pipeline_mod
    from app.apps.policy import AppPolicyView
    from app.policy.detectors import RegexDetector

    def count():
        return REGISTRY.get_sample_value(
            "routeforge_detector_rejections_total",
            {"hop": "warmup", "reason": "build_failed"}) or 0.0

    def failing_make(_mode):
        raise OSError("spaCy model missing")

    now = [5000.0]
    monkeypatch.setattr(pipeline_mod, "make_detector", failing_make)
    monkeypatch.setattr(pipeline_mod, "_monotonic", lambda: now[0])
    pipeline = _pipeline(RegexDetector())
    policy = AppPolicyView(pii_detection="presidio")
    before = count()
    for _ in range(2):           # the real failure, then a cached refusal
        with pytest.raises(PolicyGateError):
            asyncio.run(pipeline.run("b", "acme", _request(), app_policy=policy))
    assert count() == before + 2


def test_export_decision_failure_falls_back_to_the_executor():
    from app.obs.export import export_needs_detector

    def broken(_lf):
        raise RuntimeError("tracer resolution broke")

    lf = type("LF", (), {"host": "h", "public_key": "p", "secret_key": "s"})()
    assert export_needs_detector(
        "full", app_langfuse=lf, detector=object(), raw_prompt="r", prompt="p",
        redacted_prompt=None, completion="c", tracer_ok=broken) is True


def test_incremental_stream_delta_scan_failure_is_an_error_frame_not_raw_text(monkeypatch):
    """A delta the detector could not scan (e.g. the stream-lane replica
    failed to build) is never released: the stream ends with an OpenAI
    error frame and [DONE], fail-closed."""
    from app.api import routes
    from app.apps.policy import AppPolicyView
    from app.apps.privacy import AppPrivacyProfile
    from app.config.loader import load_settings
    from app.models import ChatRequest, Message

    class _FailingVerifier:
        def __init__(self, *_a, **_kw):
            pass

        def feed(self, delta):
            raise detectors.StreamReplicaUnavailable("replica failed recently")

        def flush(self):
            return ""

    async def no_finalize(*_a, **_kw):
        return None

    monkeypatch.setattr(routes, "StreamingVerifier", _FailingVerifier)
    monkeypatch.setattr(routes, "_finalize", no_finalize)

    async def main() -> bytes:
        async def deltas():
            yield f"my ssn is {_SSN}"

        def get_meta():
            return {"raw_completion": "x", "trace": [], "model": "local-8b"}
        get_meta.detector = _RecordingDetector()
        get_meta.ctx = None
        resp = routes._incremental_verify_response(
            object(), request_id="req-b119-frame", deltas=deltas(),
            get_meta=get_meta,
            body=ChatRequest(model="auto", messages=[Message(role="user", content="hi")]),
            tenant="acme", app_policy=AppPolicyView(), app_langfuse=None,
            profile=AppPrivacyProfile(recognizers=(), rules=()),
            session_id=None, s=load_settings(), started=0.0)
        body = bytearray()

        async def send(message):
            body.extend(message.get("body", b""))

        async def receive():
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

        await resp({"type": "http", "asgi": {"spec_version": "2.3"}}, receive, send)
        return bytes(body)

    body = asyncio.run(main()).decode()
    assert _SSN not in body
    assert '"error"' in body and "[DONE]" in body
