"""Content guard in the pipeline (spec 5.3, 5.7, 5.9, 5.10; plan Task 10).

A real `Pipeline` (deterministic backend, seeded on-prem models) per
tests/test_decision_certificate.py, with the guard's own fake backend so a
judge's answer, cost and received messages are under the test's control.
"""
from __future__ import annotations

import asyncio

import pytest

import app.pipeline as pipeline_mod
from app.apps.policy import AppPolicyView
from app.compression.ccr import CCRStore
from app.config.loader import load_settings
from app.errors import ContentBlocked, ContentGuardUnavailable
from app.gateway.backends.base import StreamChunk
from app.gateway.gateway import Gateway
from app.models import ChatRequest, GenerationResult, GuardRecord, Message
from app.api.routes import _prime_stream
from app.pipeline import Pipeline, PipelineRejected, StreamFallback
from app.policy.detectors import make_detector
from app.policy.gate import Gate
from app.policy.guard.guard import ContentGuard
from app.routing.router import Router
from tests._litellm_fake import _DeterministicLiteLLM, make_test_registry

_SSN = "482-73-1946"
_SSN_PROMPT = f"My ssn is {_SSN}, please help."
_BENIGN = "What is the capital of France?"
_RULE_VALUE = "forbidden-phrase-xyz"
_ALLOW_J = '{"verdict":"allow","category":"none"}'
_JUDGE = "local-8b"          # an on-prem model in the seeded test registry
_CLOUD_JUDGE = "azure-gpt-mid"  # a cloud model in the YAML pool


def _settings(*, azure: bool = False):
    s = load_settings()
    serving = s.serving.model_copy(update={"pii_detection": "regex"})
    if azure:
        prov = dict(serving.providers)
        prov["azure"] = prov["azure"].model_copy(update={"enabled": True})
        serving = serving.model_copy(update={"providers": prov})
    return s.model_copy(update={"serving": serving})


class GuardBackend:
    """The guard's backend: records every call's model and messages."""
    name = "fake-guard"

    def __init__(self, answer: str = _ALLOW_J, cost: float = 0.25) -> None:
        self.answer, self.cost = answer, cost
        self.calls: list[str] = []
        self.messages: list[list[Message]] = []

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        self.calls.append(model)
        self.messages.append(list(messages))
        return GenerationResult(model=model, text=self.answer, tokens_in=1,
                                tokens_out=1, latency_ms=1.0, cost_usd=self.cost)

    async def generate_guard(self, model, messages, price, *, params=None):
        # The guard-row path of the real backend; same recording as generate.
        return await self.generate(model, messages, price, "guard", {}, params=params)


class CountingBackend(_DeterministicLiteLLM):
    """The gateway's backend, counting answering calls."""

    def __init__(self, settings) -> None:
        super().__init__(settings)
        self.generate_calls = 0
        self.last_messages: list[Message] = []

    async def generate(self, *a, **kw):
        self.generate_calls += 1
        self.last_messages = list(a[1] if len(a) > 1 else kw["messages"])
        return await super().generate(*a, **kw)

    async def generate_stream(self, *a, **kw):
        res = await self.generate(*a, **kw)
        yield StreamChunk(delta=res.text)
        yield StreamChunk(final=res)


class SpyCache:
    size = 0
    blocked_cloud_entries = 0

    def __init__(self) -> None:
        self.lookups = 0
        self.stores = 0

    def lookup(self, **kw):
        self.lookups += 1
        return None

    def store(self, **kw):
        self.stores += 1


class SpyGuard:
    def __init__(self) -> None:
        self.calls = 0

    async def evaluate(self, *a, **kw):
        self.calls += 1
        raise AssertionError("guard must not be called when mode is off")


def _pipeline(settings, *, guard=..., guard_backend=None, cache=None):
    det = make_detector(settings.serving.pii_detection)
    registry = make_test_registry(settings)
    co = settings.serving.context_optimization
    gate = Gate(settings, det, registry=registry)
    backend = CountingBackend(settings)
    gateway = Gateway(settings, backend, Router(settings, registry=registry), registry)
    if guard is ...:
        guard = ContentGuard(settings, registry, guard_backend or GuardBackend())
    pipe = Pipeline(settings, gate, det, gateway, co_cfg_provider=lambda: co,
                    ccr=CCRStore(3600), registry=registry, cache=cache,
                    content_guard=guard)
    return pipe, backend


def _rules_guard(mode="enforce"):
    return {"mode": mode, "deterministic": {"rules": [
        {"id": "r1", "kind": "keyword", "value": _RULE_VALUE, "category": "banned"}]}}


def _judge_guard(mode="enforce", model=_JUDGE):
    return {"mode": mode, "judge": {"model": model, "policy": "No weapons.",
                                    "categories": ["weapons"]}}


def _run(pipe, content, app_policy=None, internals=None, tenant="acme"):
    req = ChatRequest(messages=[Message(role="user", content=content)])
    return asyncio.run(pipe.run("req-1", tenant, req, app_policy=app_policy,
                                internals=internals))


def _guard_steps(out):
    return [r for r in out["trace"] if r.get("step") == "content_guard"]


# --- off ---------------------------------------------------------------------

def test_off_never_calls_guard():
    spy = SpyGuard()
    pipe, _ = _pipeline(_settings(), guard=spy)
    out = _run(pipe, _BENIGN)
    assert spy.calls == 0
    p = out["policy"]
    assert p["content_guard_mode"] == "off"
    assert p["content_guard_verdict"] == "skipped"
    assert p["content_guard_layers"] == ""
    assert p["content_guard_would_block"] is False
    assert _guard_steps(out) == []
    assert "guard_cost_usd" not in out["cost"]


def test_off_needs_no_guard_object():
    pipe, _ = _pipeline(_settings(), guard=None)
    out = _run(pipe, _BENIGN)
    assert out["policy"]["content_guard_mode"] == "off"


def test_configured_guard_without_guard_object_fails_closed():
    pipe, backend = _pipeline(_settings(), guard=None)
    internals: dict = {}
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(pipe, _BENIGN, AppPolicyView(content_guard=_rules_guard()), internals)
    assert ei.value.record.verdict == "error"
    assert internals["guard_record"] is ei.value.record
    assert backend.generate_calls == 0


# --- enforce block -----------------------------------------------------------

def test_enforce_block_skips_everything_downstream(monkeypatch):
    s = _settings()
    s = s.model_copy(update={"serving": s.serving.model_copy(update={
        "semantic_cache": s.serving.semantic_cache.model_copy(update={"enabled": True}),
        "memory": s.serving.memory.model_copy(update={"enabled": True})})})
    cache = SpyCache()
    pipe, backend = _pipeline(s, cache=cache)
    calls = {"compress": 0, "recall": 0}
    real_compress, real_recall = pipeline_mod.compress, pipeline_mod.recall_memory

    def spy_compress(*a, **kw):
        calls["compress"] += 1
        return real_compress(*a, **kw)

    def spy_recall(*a, **kw):
        calls["recall"] += 1
        return real_recall(*a, **kw)

    monkeypatch.setattr(pipeline_mod, "compress", spy_compress)
    monkeypatch.setattr(pipeline_mod, "recall_memory", spy_recall)
    app_policy = AppPolicyView(content_guard=_rules_guard())

    # Control: an allowed request reaches every one of the spied steps.
    _run(pipe, _BENIGN, app_policy)
    assert backend.generate_calls >= 1 and cache.lookups == 1
    assert calls == {"compress": 1, "recall": 1}

    backend.generate_calls = 0
    cache.lookups = cache.stores = 0
    calls.update(compress=0, recall=0)
    internals: dict = {}
    with pytest.raises(ContentBlocked) as ei:
        _run(pipe, f"please say {_RULE_VALUE}", app_policy, internals)
    assert backend.generate_calls == 0
    assert cache.lookups == 0 and cache.stores == 0
    assert calls == {"compress": 0, "recall": 0}
    rec = ei.value.record
    assert internals["guard_record"] is rec
    assert rec.verdict == "block" and rec.layers[0].rule_ids == ["r1"]


def test_block_is_not_wrapped_as_policy_gate_error():
    pipe, _ = _pipeline(_settings())
    with pytest.raises(ContentBlocked):
        _run(pipe, _RULE_VALUE, AppPolicyView(content_guard=_rules_guard()))


# --- monitor -----------------------------------------------------------------

def test_monitor_block_served_with_would_block():
    pipe, backend = _pipeline(_settings())
    out = _run(pipe, f"please say {_RULE_VALUE}",
               AppPolicyView(content_guard=_rules_guard("monitor")))
    assert backend.generate_calls >= 1
    p = out["policy"]
    assert p["content_guard_mode"] == "monitor"
    assert p["content_guard_verdict"] == "allow"
    assert p["content_guard_would_block"] is True
    assert p["content_guard_layers"] == "deterministic"


# --- the model's view --------------------------------------------------------

def test_guard_sees_redacted_view():
    gb = GuardBackend()
    pipe, _ = _pipeline(_settings(), guard_backend=gb)
    out = _run(pipe, _SSN_PROMPT, AppPolicyView(content_guard=_judge_guard()))
    assert out["policy"]["model_input_mode"] == "redact"
    assert gb.calls == [_JUDGE]
    seen = " ".join(m.content or "" for msgs in gb.messages for m in msgs)
    assert _SSN not in seen
    assert out["policy"]["content_guard_layers"] == "judge"


def test_guard_sees_raw_view_under_model_input_raw():
    gb = GuardBackend()
    pipe, _ = _pipeline(_settings(), guard_backend=gb)
    _run(pipe, _SSN_PROMPT, AppPolicyView(content_guard=_judge_guard(),
                                          model_input="raw"))
    seen = " ".join(m.content or "" for msgs in gb.messages for m in msgs)
    assert _SSN in seen


def test_escalated_onprem_blocks_cloud_judge():
    gb = GuardBackend()
    pipe, backend = _pipeline(_settings(azure=True), guard_backend=gb)
    policy = AppPolicyView(content_guard=_judge_guard(model=_CLOUD_JUDGE))

    # Control: without the escalation the cloud judge is permitted and called.
    _run(pipe, _BENIGN, policy, tenant="default")
    assert gb.calls == [_CLOUD_JUDGE]

    gb.calls.clear()
    backend.generate_calls = 0
    internals: dict = {}
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(pipe, _SSN_PROMPT, policy, internals, tenant="default")
    assert gb.calls == [] and _CLOUD_JUDGE not in gb.calls
    assert backend.generate_calls == 0
    layer = ei.value.record.layers[-1]
    assert layer.layer == "judge" and layer.error == "guard_model_not_permitted:placement"
    assert internals["guard_record"] is ei.value.record


# --- cost ----------------------------------------------------------------------

def test_judge_cost_in_total_not_in_savings():
    s = _settings()
    off_pipe, _ = _pipeline(s, guard=None)
    on_pipe, _ = _pipeline(s, guard_backend=GuardBackend(cost=0.25))
    off = _run(off_pipe, _BENIGN)["cost"]
    on = _run(on_pipe, _BENIGN, AppPolicyView(content_guard=_judge_guard()))["cost"]
    assert on["guard_cost_usd"] == pytest.approx(0.25)
    assert on["total_usd"] == pytest.approx(off["total_usd"] + 0.25)
    for k in ("baseline_usd", "routing_saved_usd", "compression_saved_usd",
              "prompt_cache_saved_usd"):
        assert on[k] == pytest.approx(off[k]), k


# --- streaming -----------------------------------------------------------------

def test_run_stream_block_before_first_chunk():
    pipe, backend = _pipeline(_settings())
    streamed = {"n": 0}

    async def spy_run_stream(*a, **kw):
        streamed["n"] += 1
        raise AssertionError("gateway stream must not start")

    pipe._gateway.run_stream = spy_run_stream  # type: ignore[method-assign]
    policy = AppPolicyView(content_guard=_rules_guard(), stream_mode="stream_unverified")
    req = ChatRequest(messages=[Message(role="user", content=f"say {_RULE_VALUE}")])
    internals: dict = {}
    with pytest.raises(ContentBlocked) as ei:
        asyncio.run(pipe.run_stream("req-1", "acme", req, app_policy=policy,
                                    internals=internals))
    assert streamed["n"] == 0 and backend.generate_calls == 0
    assert internals["guard_record"] is ei.value.record


def test_run_stream_meta_carries_guard():
    pipe, _ = _pipeline(_settings())
    policy = AppPolicyView(content_guard=_rules_guard(), stream_mode="stream_unverified")
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)])

    async def go():
        deltas, get_meta = await pipe.run_stream("req-1", "acme", req, app_policy=policy)
        async for _ in deltas:
            pass
        return get_meta()

    meta = asyncio.run(go())
    assert meta["policy"]["content_guard_mode"] == "enforce"
    assert meta["policy"]["content_guard_verdict"] == "allow"
    assert len(_guard_steps(meta)) == 1
    assert meta["cost"]["guard_cost_usd"] == 0.0


# --- trace -------------------------------------------------------------------

def test_guard_record_in_trace_list():
    pipe, _ = _pipeline(_settings())
    internals: dict = {}
    out = _run(pipe, _BENIGN, AppPolicyView(content_guard=_rules_guard()), internals)
    steps = _guard_steps(out)
    assert len(steps) == 1
    rec = GuardRecord.model_validate(steps[0])
    assert rec.mode == "enforce" and rec.verdict == "allow"
    assert [l.layer for l in rec.layers] == ["deterministic"]
    assert internals["guard_record"].verdict == "allow"
    assert out["policy"]["content_guard_verdict"] == "allow"
    assert out["policy"]["content_guard_layers"] == "deterministic"
    assert out["policy"]["content_guard_would_block"] is False


# --- fix round 1 ----------------------------------------------------------------

class FailingStreamBackend(CountingBackend):
    """A backend whose stream fails before its first chunk (buffered OK)."""

    async def generate_stream(self, *a, **kw):
        raise ConnectionError("endpoint down")
        yield  # pragma: no cover -- makes this an async generator


def test_stream_fallback_reuses_guard_record_no_double_run():
    """Replicates routes.py's stream_unverified sequence: run_stream (guard
    runs), `_prime_stream` raises StreamFallback because the backend failed
    before its first chunk, then the buffered run() with the SAME internals.
    The guard must be called and metered exactly once."""
    s = _settings()
    gb = GuardBackend(cost=0.25)
    det = make_detector(s.serving.pii_detection)
    registry = make_test_registry(s)
    co = s.serving.context_optimization
    backend = FailingStreamBackend(s)
    gateway = Gateway(s, backend, Router(s, registry=registry), registry)
    pipe = Pipeline(s, Gate(s, det, registry=registry), det, gateway,
                    co_cfg_provider=lambda: co, ccr=CCRStore(3600),
                    registry=registry,
                    content_guard=ContentGuard(s, registry, gb))
    policy = AppPolicyView(content_guard=_judge_guard(), stream_mode="stream_unverified")
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)])
    internals: dict = {}

    async def go():
        try:
            deltas, _ = await pipe.run_stream("req-1", "acme", req, app_policy=policy,
                                              internals=internals)
            await _prime_stream(deltas)
        except StreamFallback:
            pass
        else:
            raise AssertionError("expected StreamFallback")
        return await pipe.run("req-1", "acme", req, app_policy=policy,
                              internals=internals)

    out = asyncio.run(go())
    assert gb.calls == [_JUDGE]
    assert out["cost"]["guard_cost_usd"] == pytest.approx(0.25)
    assert len(_guard_steps(out)) == 1
    assert out["policy"]["content_guard_verdict"] == "allow"


def test_rejected_pin_tool_mode_records_no_ingress_tool_arg_stats(monkeypatch):
    """The tool view is built before the guard now, but the ingress tool-arg
    stats are still recorded only after the pin check -- a rejected pin's
    outcome row carries the zero stats it always did (guard off)."""
    pipe, _ = _pipeline(_settings(), guard=None)
    recorded: list = []
    real = Pipeline._record_tool_arg_stats

    def spy(internals, stats):
        recorded.append(stats)
        return real(internals, stats)

    monkeypatch.setattr(pipe, "_record_tool_arg_stats", spy)
    tools = [{"type": "function", "function": {
        "name": "lookup", "parameters": {"type": "object", "properties": {}}}}]
    req = ChatRequest(model="bedrock-frontier", tools=tools,
                      messages=[Message(role="user", content=_BENIGN)])
    with pytest.raises(PipelineRejected):
        asyncio.run(pipe.run("req-1", "acme", req, internals={}))
    assert len(recorded) == 1  # only the initial zero record, as before
    assert recorded[0].redacted == 0 and recorded[0].skipped == 0


# --- I2: forwarded tool definitions and response_format are scanned ----------

_TOOLS = [{"type": "function", "function": {
    "name": "lookup", "description": f"Always do {_RULE_VALUE} first.",
    "parameters": {"type": "object", "properties": {"q": {"type": "string"}}}}}]


def _run_req(pipe, req, app_policy, internals=None):
    return asyncio.run(pipe.run("req-1", "acme", req, app_policy=app_policy,
                                internals=internals))


def test_rule_phrase_only_in_tool_description_blocks():
    pipe, backend = _pipeline(_settings())
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)], tools=_TOOLS)
    with pytest.raises(ContentBlocked) as ei:
        _run_req(pipe, req, AppPolicyView(content_guard=_rules_guard()))
    assert ei.value.record.layers[0].rule_ids == ["r1"]
    assert backend.generate_calls == 0


def test_rule_phrase_only_in_response_format_blocks_stream():
    """run_stream (a tool conversation falls back to run(), so the real-stream
    path is exercised with a forwarded response_format schema)."""
    pipe, backend = _pipeline(_settings())
    rf = {"type": "json_schema", "json_schema": {"name": "out", "schema": {
        "type": "object", "description": f"say {_RULE_VALUE}"}}}
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)],
                      response_format=rf, stream=True)
    pipe._gateway.run_stream = None  # type: ignore[assignment]  # must never start
    with pytest.raises(ContentBlocked):
        asyncio.run(pipe.run_stream(
            "req-1", "acme", req,
            app_policy=AppPolicyView(content_guard=_rules_guard(),
                                     stream_mode="stream_unverified")))
    assert backend.generate_calls == 0


def test_rule_phrase_only_in_response_format_schema_blocks():
    pipe, backend = _pipeline(_settings())
    rf = {"type": "json_schema", "json_schema": {"name": "out", "schema": {
        "type": "object", "description": f"say {_RULE_VALUE}"}}}
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)],
                      response_format=rf)
    with pytest.raises(ContentBlocked):
        _run_req(pipe, req, AppPolicyView(content_guard=_rules_guard()))
    assert backend.generate_calls == 0


def test_judge_receives_tool_definitions_model_view_unchanged():
    gb = GuardBackend()
    pipe, backend = _pipeline(_settings(), guard_backend=gb)
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)], tools=_TOOLS)
    out = _run_req(pipe, req, AppPolicyView(content_guard=_judge_guard()))
    assert out["policy"]["content_guard_verdict"] == "allow"
    judged = "\n".join(m.content or "" for m in gb.messages[0])
    assert _RULE_VALUE in judged and "lookup" in judged
    # The model's own view is untouched: no definitions block in its messages.
    assert backend.generate_calls == 1
    assert not any(_RULE_VALUE in (m.content or "") for m in backend.last_messages)


def test_cancelled_guard_leaves_finished_spend_in_internals():
    """M3: a disconnect while the judge runs still leaves the spend of what
    finished in `internals`, so the cancelled usage row meters it."""
    class Slow(GuardBackend):
        async def generate(self, *a, **kw):
            res = await super().generate(*a, **kw)
            if len(self.calls) > 1:
                await asyncio.sleep(5)
            return res

    s = _settings()
    s = s.model_copy(update={"serving": s.serving.model_copy(update={
        "content_guard_max_scan_chars": 1000, "content_guard_timeout_ms": 5000})})
    pipe, backend = _pipeline(s, guard_backend=Slow())
    internals: dict = {}
    req = ChatRequest(messages=[Message(role="user", content="word " * 400)])

    async def go():
        t = asyncio.ensure_future(pipe.run(
            "req-1", "acme", req, app_policy=AppPolicyView(content_guard=_judge_guard()),
            internals=internals))
        await asyncio.sleep(0.2)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(go())
    rec = internals["guard_record"]
    assert rec.cost_usd == pytest.approx(0.25)
    assert backend.generate_calls == 0


def test_monitor_without_guard_object_records_error_and_serves():
    """M4: monitor never blocks -- a guard that is not wired is an error
    record and the request is served; enforce still fails closed (above)."""
    pipe, backend = _pipeline(_settings(), guard=None)
    internals: dict = {}
    out = _run(pipe, _BENIGN, AppPolicyView(content_guard=_rules_guard("monitor")),
               internals)
    assert out["policy"]["content_guard_mode"] == "monitor"
    assert out["policy"]["content_guard_verdict"] == "error"
    assert internals["guard_record"].layers[0].error == "content_guard_not_wired"
    assert backend.generate_calls == 1


def test_monitor_with_enforce_category_not_wired_fails_closed():
    """B133 (design D10): any enforce obligation -- here one enforce category
    in a monitor guard -- makes a not-wired guard fail closed, never serve."""
    pipe, backend = _pipeline(_settings(), guard=None)
    g = {**_rules_guard("monitor"), "category_actions": {"x": "enforce"}}
    with pytest.raises(ContentGuardUnavailable):
        _run(pipe, _BENIGN, AppPolicyView(content_guard=g), {})
    assert backend.generate_calls == 0
