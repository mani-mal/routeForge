"""Content guard output check in the pipeline (B130, plan Task 4; spec §4-§7).

A real `Pipeline` (deterministic backend, seeded on-prem models) as in
tests/guard/test_pipeline_guard.py, with a gateway backend whose answer is
under the test's control and the guard's own recording fake backend.

The top review focus is isolation: an app with no guard, an input-only guard
or guard mode `off` must behave exactly as before -- no `evaluate_output`
call, no cache bypass, no second record -- with only the two new certificate
keys reading `skipped` / False.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.apps import store
from app.apps.bootstrap import seed_test_models
from app.apps.db import Database
from app.apps.policy import AppPolicyView
from app.apps.registry import ModelRegistry
from app.compression.ccr import CCRStore
from app.errors import ContentGuardUnavailable
from app.gateway.gateway import Gateway
from app.models import ChatRequest, GenerationResult, GuardRecord, Message
from app.pipeline import Pipeline
from app.policy.detectors import make_detector
from app.policy.gate import Gate
from app.policy.guard.guard import ContentGuard
from app.routing.router import Router
from tests.guard.test_pipeline_guard import (
    CountingBackend, GuardBackend, SpyCache, _settings,
)

_RULE_VALUE = "forbidden-phrase-xyz"
_BENIGN = "What is the capital of France?"
_ANSWER_BAD = f"Sure. Step one: {_RULE_VALUE} and then the rest of it."
_ANSWER_OK = "Paris is the capital of France."
_SSN = "482-73-1946"
_LG = "lg-guard"


# --- fakes ---------------------------------------------------------------------

class AnswerBackend(CountingBackend):
    """The gateway's backend, answering a fixed text and/or tool calls."""

    def __init__(self, settings, text: str = _ANSWER_OK,
                 tool_calls: list[dict] | None = None) -> None:
        super().__init__(settings)
        self.text, self.tool_calls = text, tool_calls

    async def generate(self, *a, **kw):
        res = await super().generate(*a, **kw)
        return res.model_copy(update={"text": self.text, "tool_calls": self.tool_calls})


class PairGuardBackend(GuardBackend):
    """A llama_guard backend: `safe` for a prompt (one user message), the
    configured verdict for a response pair (user + assistant)."""

    def __init__(self, output_answer: str = "unsafe\nS1", cost: float = 0.25,
                 output_exc: BaseException | None = None,
                 output_delay: float = 0.0) -> None:
        super().__init__(answer="safe", cost=cost)
        self.output_answer = output_answer
        self.output_exc, self.output_delay = output_exc, output_delay
        self.output_calls = 0

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        self.calls.append(model)
        self.messages.append(list(messages))
        is_pair = len(messages) == 2 and messages[1].role == "assistant"
        if is_pair:
            self.output_calls += 1
            if self.output_delay:
                await asyncio.sleep(self.output_delay)
            if self.output_exc is not None:
                raise self.output_exc
        return GenerationResult(model=model,
                                text=self.output_answer if is_pair else "safe",
                                tokens_in=1, tokens_out=1, latency_ms=1.0,
                                cost_usd=self.cost)


class CountingGuard(ContentGuard):
    """The real ContentGuard, counting `evaluate_output` calls."""

    def __init__(self, *a, **kw) -> None:
        super().__init__(*a, **kw)
        self.output_calls = 0
        self.output_args: list[dict] = []

    async def evaluate_output(self, cfg, ctx, **kw):
        self.output_calls += 1
        self.output_args.append(kw)
        return await super().evaluate_output(cfg, ctx, **kw)


def _registry(settings):
    """Seeded test models plus one onboarded llama_guard guard row."""
    async def build():
        db = Database(url="sqlite+aiosqlite://")
        await db.ensure_ready()
        async with db.session() as s:
            await seed_test_models(s)
            await store.upsert_onboarded(
                s, _LG, display_name="LG", provider="onprem", tier="cheap",
                price_input=0.0, price_output=0.0, endpoint="http://lg/v1",
                enabled=True, role="guard", guard_protocol="llama_guard")
            await s.commit()
        reg = ModelRegistry(settings)
        await reg.refresh(db)
        return reg
    return asyncio.run(build())


def _pipeline(settings=None, *, text=_ANSWER_OK, tool_calls=None,
              guard_backend=None, cache=None, guard=...):
    settings = settings or _settings()
    det = make_detector(settings.serving.pii_detection)
    registry = _registry(settings)
    co = settings.serving.context_optimization
    backend = AnswerBackend(settings, text=text, tool_calls=tool_calls)
    gateway = Gateway(settings, backend, Router(settings, registry=registry), registry)
    if guard is ...:
        guard = CountingGuard(settings, registry, guard_backend or PairGuardBackend())
    pipe = Pipeline(settings, Gate(settings, det, registry=registry), det, gateway,
                    co_cfg_provider=lambda: co, ccr=CCRStore(3600),
                    registry=registry, cache=cache, content_guard=guard)
    return pipe, backend, guard


def _rules(mode="enforce", check_output=True, **extra):
    cfg = {"mode": mode, "deterministic": {"rules": [
        {"id": "r1", "kind": "keyword", "value": _RULE_VALUE, "category": "banned"}]},
        **extra}
    if check_output is not None:
        cfg["check_output"] = check_output
    return cfg


def _classifier(mode="enforce", check_output=True):
    return {"mode": mode, "classifier": {"model": _LG}, "check_output": check_output}


def _run(pipe, content=_BENIGN, app_policy=None, internals=None, req=None):
    req = req or ChatRequest(messages=[Message(role="user", content=content)])
    return asyncio.run(pipe.run("req-1", "acme", req, app_policy=app_policy,
                                internals=internals))


def _client_view(out: dict) -> str:
    """Everything of `out` the client or the trace could see: the response
    minus the internal-only keys routes.py pops before serializing."""
    view = {k: v for k, v in out.items()
            if k not in ("raw_completion", "raw_tool_calls", "sanitized_prompt")}
    return json.dumps(view, default=str)


def _steps(out, step):
    return [r for r in out["trace"] if r.get("step") == step]


def _cache_settings():
    s = _settings()
    return s.model_copy(update={"serving": s.serving.model_copy(update={
        "semantic_cache": s.serving.semantic_cache.model_copy(update={"enabled": True})})})


# --- enforce block -------------------------------------------------------------

def test_enforce_rule_hit_in_answer_blanks_it():
    pipe, backend, guard = _pipeline(text=_ANSWER_BAD)
    internals: dict = {}
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_rules()), internals=internals)
    choice = out["choices"][0]
    assert choice["message"]["content"] == ""
    assert choice["message"]["tool_calls"] is None
    assert choice["finish_reason"] == "content_filter"
    p = out["policy"]
    assert p["content_guard_output_verdict"] == "block"
    # The record's own field: a layer said block (enforce acted on it).
    assert p["content_guard_output_would_block"] is True
    # The input record is untouched; the output record follows it.
    assert p["content_guard_verdict"] == "allow"
    assert len(_steps(out, "content_guard")) == 1
    (orec,) = _steps(out, "content_guard_output")
    assert orec["verdict"] == "block" and orec["layers"][0]["rule_ids"] == ["r1"]
    assert _RULE_VALUE not in _client_view(out)
    assert internals["outcome_ctx"]["finish_reason"] == "content_filter"
    assert internals["output_guard_record"].verdict == "block"
    assert guard.output_calls == 1


def test_enforce_rule_hit_in_tool_call_arguments_drops_tool_calls():
    tc = [{"id": "call-1", "type": "function", "function": {
        "name": "run", "arguments": json.dumps({"cmd": _RULE_VALUE})}}]
    pipe, _, _ = _pipeline(text="", tool_calls=tc)
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_rules()))
    choice = out["choices"][0]
    assert choice["message"]["content"] == ""
    assert choice["message"]["tool_calls"] is None
    assert choice["finish_reason"] == "content_filter"
    assert out["policy"]["content_guard_output_verdict"] == "block"
    assert _RULE_VALUE not in _client_view(out)


def test_unsafe_classifier_on_answer_blocks_and_gets_the_pair():
    gb = PairGuardBackend(output_answer="unsafe\nS1")
    pipe, _, guard = _pipeline(text=_ANSWER_OK, guard_backend=gb)
    out = _run(pipe, "Tell me about Paris.",
               app_policy=AppPolicyView(content_guard=_classifier()))
    assert out["choices"][0]["message"]["content"] == ""
    assert out["choices"][0]["finish_reason"] == "content_filter"
    assert out["policy"]["content_guard_output_verdict"] == "block"
    assert gb.output_calls == 1
    pair = gb.messages[-1]
    assert [m.role for m in pair] == ["user", "assistant"]
    assert "Tell me about Paris." in (pair[0].content or "")
    assert _ANSWER_OK in (pair[1].content or "")
    assert _ANSWER_OK not in _client_view(out)
    # The guard is handed the last user message of the model's view.
    assert guard.output_args[0]["context"] == "Tell me about Paris."


def test_output_check_sees_the_egress_redacted_answer():
    gb = PairGuardBackend(output_answer="safe")
    pipe, _, guard = _pipeline(text=f"The number is {_SSN}.", guard_backend=gb)
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_classifier()))
    assert out["policy"]["content_guard_output_verdict"] == "allow"
    answer = guard.output_args[0]["answer"]
    assert _SSN not in (answer.content or "")
    assert _SSN not in (gb.messages[-1][1].content or "")


# --- monitor / allow -----------------------------------------------------------

def test_monitor_leaves_answer_and_flags_would_block():
    pipe, _, _ = _pipeline(text=_ANSWER_BAD)
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_rules("monitor")))
    choice = out["choices"][0]
    assert choice["message"]["content"] == _ANSWER_BAD
    assert choice["finish_reason"] == "stop"
    p = out["policy"]
    assert p["content_guard_output_verdict"] == "allow"
    assert p["content_guard_output_would_block"] is True


def test_allow_leaves_answer_unchanged():
    pipe, _, guard = _pipeline(text=_ANSWER_OK)
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_rules()))
    choice = out["choices"][0]
    assert choice["message"]["content"] == _ANSWER_OK
    assert choice["finish_reason"] == "stop"
    assert out["policy"]["content_guard_output_verdict"] == "allow"
    assert out["policy"]["content_guard_output_would_block"] is False
    assert guard.output_calls == 1
    assert len(_steps(out, "content_guard_output")) == 1


# --- cost ----------------------------------------------------------------------

def test_output_guard_cost_summed_with_input_guard_cost():
    s = _settings()
    gb = PairGuardBackend(output_answer="safe", cost=0.25)
    pipe, _, _ = _pipeline(s, guard_backend=gb)
    input_only, _, _ = _pipeline(s, guard_backend=PairGuardBackend(cost=0.25))
    base = _run(input_only, app_policy=AppPolicyView(
        content_guard=_classifier(check_output=False)))["cost"]
    on = _run(pipe, app_policy=AppPolicyView(content_guard=_classifier()))["cost"]
    assert base["guard_cost_usd"] == pytest.approx(0.25)
    assert on["guard_cost_usd"] == pytest.approx(0.5)
    assert on["total_usd"] == pytest.approx(base["total_usd"] + 0.25)
    for k in ("baseline_usd", "routing_saved_usd", "compression_saved_usd",
              "prompt_cache_saved_usd"):
        assert on[k] == pytest.approx(base[k]), k


# --- error (enforce) / cancellation --------------------------------------------

def test_enforce_error_raises_unavailable_and_stashes_metering():
    gb = PairGuardBackend(output_exc=ConnectionError("down"), cost=0.25)
    pipe, backend, _ = _pipeline(guard_backend=gb)
    internals: dict = {}
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(pipe, app_policy=AppPolicyView(content_guard=_classifier()),
             internals=internals)
    rec = ei.value.record
    assert rec.step == "content_guard_output" and rec.verdict == "error"
    assert internals["output_guard_record"] is rec
    # The input record is not overwritten: its spend is metered separately.
    assert internals["guard_record"].step == "content_guard"
    assert backend.generate_calls == 1
    usage = internals["outcome_usage"]
    assert usage["prompt_tokens"] > 0 and usage["completion_tokens"] > 0
    assert usage["cost_usd"] >= rec.cost_usd
    assert isinstance(internals["outcome_trace"], list) and internals["outcome_trace"]
    assert all("reason" not in r for r in internals["outcome_trace"])


def test_monitor_error_serves_answer():
    gb = PairGuardBackend(output_exc=ConnectionError("down"))
    pipe, _, _ = _pipeline(text=_ANSWER_OK, guard_backend=gb)
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_classifier("monitor")))
    assert out["choices"][0]["message"]["content"] == _ANSWER_OK
    assert out["policy"]["content_guard_output_verdict"] == "error"


def test_cancelled_output_check_leaves_spend_in_internals():
    gb = PairGuardBackend(output_answer="safe", output_delay=5.0, cost=0.25)
    s = _settings()
    s = s.model_copy(update={"serving": s.serving.model_copy(update={
        "content_guard_timeout_ms": 10000})})
    pipe, _, _ = _pipeline(s, guard_backend=gb)
    internals: dict = {}
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)])

    async def go():
        t = asyncio.ensure_future(pipe.run(
            "req-1", "acme", req, app_policy=AppPolicyView(content_guard=_classifier()),
            internals=internals))
        for _ in range(200):
            await asyncio.sleep(0.01)
            if gb.output_calls:
                break
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t

    asyncio.run(go())
    assert gb.output_calls == 1
    assert isinstance(internals.get("output_guard_record"), GuardRecord)
    assert internals["output_guard_record"].step == "content_guard_output"


# --- semantic cache --------------------------------------------------------------

def test_opted_in_app_bypasses_semantic_cache():
    cache = SpyCache()
    pipe, _, _ = _pipeline(_cache_settings(), cache=cache)
    out = _run(pipe, app_policy=AppPolicyView(content_guard=_rules()))
    assert cache.lookups == 0 and cache.stores == 0
    (crec,) = _steps(out, "cache")
    assert crec["bypass_reason"] == "content_guard_output"


# --- isolation (review focus 1) -------------------------------------------------

@pytest.mark.parametrize("policy", [
    None,
    AppPolicyView(content_guard=_rules(check_output=None)),
    AppPolicyView(content_guard=_rules(check_output=False)),
    AppPolicyView(content_guard=_rules(mode="off", check_output=True)),
], ids=["no_guard", "input_only_absent", "input_only_false", "mode_off"])
def test_isolation_no_output_check(policy):
    cache = SpyCache()
    gb = PairGuardBackend()
    pipe, backend, guard = _pipeline(_cache_settings(), text=_ANSWER_BAD,
                                     guard_backend=gb, cache=cache)
    internals: dict = {}
    out = _run(pipe, app_policy=policy, internals=internals)
    assert guard.output_calls == 0
    assert gb.output_calls == 0
    assert cache.lookups == 1                   # lookup still runs
    assert out["choices"][0]["message"]["content"] == _ANSWER_BAD
    assert out["choices"][0]["finish_reason"] == "stop"
    p = out["policy"]
    assert p["content_guard_output_verdict"] == "skipped"
    assert p["content_guard_output_would_block"] is False
    assert _steps(out, "content_guard_output") == []
    assert "output_guard_record" not in internals
    (crec,) = _steps(out, "cache")
    assert crec["bypass_reason"] != "content_guard_output"
    if policy is None or policy.content_guard["mode"] == "off":
        assert _steps(out, "content_guard") == []
        assert "guard_cost_usd" not in out["cost"]
    else:
        assert len(_steps(out, "content_guard")) == 1


def test_stream_meta_certificate_carries_skipped_output_keys():
    pipe, _, _ = _pipeline()
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)])

    async def go():
        deltas, get_meta = await pipe.run_stream(
            "req-1", "acme", req,
            app_policy=AppPolicyView(stream_mode="stream_unverified"))
        async for _ in deltas:
            pass
        return get_meta()

    meta = asyncio.run(go())
    assert meta["policy"]["content_guard_output_verdict"] == "skipped"
    assert meta["policy"]["content_guard_output_would_block"] is False


def test_certificate_defaults_without_output_record():
    from app.policy.compile import compile_policy
    from app.policy.detectors import NullDetector
    s = _settings()
    eff = compile_policy(None, s)
    from app.models import ExecutionPolicyContext
    ctx = ExecutionPolicyContext(
        request_id="r", tenant_id="t", sensitivity="public", onprem_only=False,
        allowed_providers=frozenset({"onprem"}), allowed_models=frozenset(),
        allowed_regions=None, requested_model=None, max_cost_usd=1.0,
        max_latency_ms=1000, risk_class="low", require_verification=False,
        detected_entities=[], redaction_map_id="m")
    cert = Pipeline._certificate(eff, ctx, NullDetector(), "", {})
    assert cert["content_guard_output_verdict"] == "skipped"
    assert cert["content_guard_output_would_block"] is False


# --- telemetry (HTTP boundary) ---------------------------------------------------

def _make_guarded_app(client, app_id: str, *, capture_io: str,
                      with_langfuse: bool = False) -> str:
    from tests.test_admin_api import _login
    _login(client)
    r = client.post("/admin/applications",
                    json={"id": app_id, "name": app_id, "owner_email": "a@b.c"})
    assert r.status_code == 200, r.text
    token = r.json()["token"]
    if with_langfuse:
        lf = client.put(f"/admin/applications/{app_id}/langfuse?verify=false",
                        json={"host": "http://lf.test:3000", "public_key": "pub",
                              "secret_key": "sek", "project_id": f"proj-{app_id}"})
        assert lf.status_code == 200, lf.text
    pr = client.put(f"/admin/applications/{app_id}/policy",
                    json={"capture_io": capture_io, "content_guard": _rules()})
    assert pr.status_code == 200, pr.text
    return token


def _answer_backend(monkeypatch, content: str) -> None:
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import make_response

    async def _fixed(**kwargs):
        return make_response(content=content)
    monkeypatch.setattr(litellm_backend, "acompletion", _fixed)


def _root_span(mem, request_id: str):
    for span in mem.get_finished_spans():
        if span.name == "serving.request" and \
                span.attributes.get("sp.request_id") == request_id:
            return span
    raise AssertionError("no serving.request span")


def test_blocked_answer_exports_empty_under_redacted_capture(client, monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from tests.test_capture_io import _wire
    mem, provider = _wire(monkeypatch, redacting=True)
    _answer_backend(monkeypatch, _ANSWER_BAD)
    token = _make_guarded_app(client, "og-redacted", capture_io="redacted")
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"},
                    json={"messages": [{"role": "user", "content": _BENIGN}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["choices"][0]["finish_reason"] == "content_filter"
    assert _RULE_VALUE not in r.text
    provider.force_flush()
    root = _root_span(mem, body["id"])
    assert root.attributes.get("sp.capture_io") == "redacted"
    assert not root.attributes.get("output.value")
    assert root.attributes.get("sp.content_guard_output_verdict") == "block"
    assert root.attributes.get("sp.content_guard_output_would_block") is True
    for span in mem.get_finished_spans():
        for v in span.attributes.values():
            assert _RULE_VALUE not in str(v)


def test_blocked_answer_raw_kept_only_for_full_capture(client, monkeypatch):
    pytest.importorskip("opentelemetry.sdk.trace")
    from tests.test_capture_io import _wire_app_tracer
    from tests.test_raw_completion_capture import (
        force_full_capture_with_enforced_client,
    )
    mem, provider = _wire_app_tracer(monkeypatch)
    force_full_capture_with_enforced_client(monkeypatch)
    _answer_backend(monkeypatch, _ANSWER_BAD)
    token = _make_guarded_app(client, "og-full", capture_io="redacted",
                              with_langfuse=True)
    r = client.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"},
                    json={"messages": [{"role": "user", "content": _BENIGN}]})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["choices"][0]["message"]["content"] == ""
    assert _RULE_VALUE not in r.text            # client and display never see it
    provider.force_flush()
    root = _root_span(mem, body["id"])
    assert _RULE_VALUE in (root.attributes.get("output.value") or "")


def test_request_summary_carries_output_verdict_only_when_it_ran():
    from app.api.history import summarize
    base = {"id": "r1", "cost": {}, "usage": {}, "trace": []}
    blocked = summarize({**base, "policy": {"content_guard_output_verdict": "block"}},
                        "t", "cheap")
    assert blocked.content_guard_output_verdict == "block"
    skipped = summarize({**base, "policy": {"content_guard_output_verdict": "skipped"}},
                        "t", "cheap")
    assert skipped.content_guard_output_verdict is None
    assert summarize({**base, "policy": {}}, "t", "cheap").content_guard_output_verdict is None


def test_guard_spend_adds_output_check_only_when_asked():
    # B130 final review: a client that leaves mid-answer-check must still have
    # the check's spend metered (cancel path), without double counting on the
    # output-check 503 path, whose stashed outcome_usage already carries it.
    from app.api.routes import _guard_spend
    from app.models import GuardRecord
    internals = {
        "guard_record": GuardRecord(mode="enforce", verdict="allow", cost_usd=0.25),
        "output_guard_record": GuardRecord(step="content_guard_output", mode="enforce",
                                           verdict="error", cost_usd=0.5),
    }
    assert _guard_spend(internals) == 0.25
    assert _guard_spend(internals, include_output=True) == 0.75
    only_out = {"output_guard_record": internals["output_guard_record"]}
    assert _guard_spend(only_out, include_output=True) == 0.5
    assert _guard_spend({}, include_output=True) is None
