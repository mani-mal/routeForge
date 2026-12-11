"""ContentGuard orchestrator: layer order, enforce/monitor verdicts, fail-closed."""
import asyncio
import time

import httpx
import pytest

from app.apps import store
from app.apps.db import Database
from app.apps.registry import ModelRegistry
from app.config.loader import load_settings
from app.errors import ContentBlocked, ContentGuardUnavailable
from app.models import ExecutionPolicyContext, GenerationResult, Message
from app.policy.guard.adapters import GuardProtocolError
from app.policy.guard.config import parse_guard_config
from app.policy.guard.guard import ContentGuard

S = load_settings()
SECRET = "zebra-quantum-4417"
RULE_VALUE = "forbidden-phrase-xyz"


def _settings(timeout_ms=2000, max_chars=16000, max_chunks=8):
    serving = S.serving.model_copy(update={
        "content_guard_timeout_ms": timeout_ms,
        "content_guard_max_scan_chars": max_chars,
        "content_guard_max_chunks": max_chunks})
    return S.model_copy(update={"serving": serving})


def _registry():
    async def build():
        db = Database(url="sqlite+aiosqlite://")
        await db.ensure_ready()
        async with db.session() as s:
            await store.upsert_onboarded(
                s, "lg", display_name="LG", provider="onprem", tier="cheap",
                price_input=0.0, price_output=0.0, endpoint="http://lg/v1",
                enabled=True, role="guard", guard_protocol="llama_guard")
            await store.upsert_onboarded(
                s, "jb", display_name="JB", provider="onprem", tier="cheap",
                price_input=0.0, price_output=0.0, endpoint="http://jb:8000",
                enabled=True, role="guard",
                guard_protocol="nemoguard_jailbreak_detect")
            await store.upsert_onboarded(
                s, "lg-off", display_name="LG off", provider="onprem", tier="cheap",
                price_input=0.0, price_output=0.0, endpoint="http://lgo/v1",
                enabled=False, role="guard", guard_protocol="llama_guard")
            await store.upsert_onboarded(
                s, "judge-m", display_name="Judge", provider="onprem", tier="cheap",
                price_input=0.1, price_output=0.1, endpoint="http://j/v1",
                enabled=True, probe_status="healthy")
            await s.commit()
        reg = ModelRegistry(S)
        await reg.refresh(db)
        return reg
    return asyncio.run(build())


REG = _registry()


def _ctx(providers=("onprem",)):
    return ExecutionPolicyContext(
        request_id="r", tenant_id="acme", sensitivity="public",
        onprem_only=False, allowed_providers=frozenset(providers),
        allowed_models=frozenset(), allowed_regions=None, requested_model=None,
        max_cost_usd=1.0, max_latency_ms=1000, risk_class="low",
        require_verification=False, detected_entities=[], redaction_map_id="m")


class FakeBackend:
    name = "fake"

    def __init__(self, answers=None, delay=0.0, exc=None, cost=0.25):
        self.answers = answers or {}
        self.delay, self.exc, self.cost = delay, exc, cost
        self.calls: list[str] = []

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        self.calls.append(model)
        if self.delay:
            await asyncio.sleep(self.delay)
        exc = self.exc.get(model) if isinstance(self.exc, dict) else self.exc
        if exc:
            raise exc
        return GenerationResult(model=model, text=self.answers.get(model, "safe"),
                                tokens_in=1, tokens_out=1, latency_ms=1.0,
                                cost_usd=self.cost)

    async def generate_guard(self, model, messages, price, *, params=None):
        # The guard-row path of the real backend; same recording as generate.
        return await self.generate(model, messages, price, "guard", {}, params=params)


ALLOW_J = '{"verdict":"allow","category":"none"}'
BLOCK_J = '{"verdict":"block","category":"weapons"}'


def _cfg(mode="enforce", *, rules=True, classifier="lg", judge="judge-m",
         on_oversize="block", scan="all"):
    raw = {"mode": mode, "scan": scan, "on_oversize": on_oversize}
    if rules:
        raw["deterministic"] = {"rules": [
            {"id": "r1", "kind": "keyword", "value": RULE_VALUE, "category": "banned"}]}
    if classifier:
        raw["classifier"] = {"model": classifier}
    if judge:
        raw["judge"] = {"model": judge, "policy": "No weapons.",
                        "categories": ["weapons"]}
    return parse_guard_config(raw)




def _out(guard, cfg, answer=None, ctx=None, context="what is up?"):
    return asyncio.run(guard.evaluate_output(
        cfg, ctx or _ctx(), context=context,
        answer=answer or Message(role="assistant", content="fine answer"),
        detector=None))


def _ocfg(mode="enforce", **kw):
    raw = {"mode": mode, "check_output": True}
    if kw.get("rules", True):
        raw["deterministic"] = {"rules": [
            {"id": "r1", "kind": "keyword", "value": RULE_VALUE, "category": "banned"}]}
    if kw.get("classifier", "lg"):
        raw["classifier"] = {"model": kw.get("classifier", "lg")}
    if kw.get("judge"):
        raw["judge"] = {"model": kw["judge"], "policy": "No weapons.",
                        "categories": ["weapons"]}
    return parse_guard_config(raw)


def test_skipped_when_check_output_false():
    cfg = parse_guard_config({"mode": "enforce", "classifier": {"model": "lg"}})
    rec = _out(ContentGuard(_settings(), REG, FakeBackend()), cfg)
    assert rec.step == "content_guard_output" and rec.verdict == "skipped"


def test_rule_hit_on_tool_call_args_of_null_content_answer_blocks():
    ans = Message(role="assistant", content=None, tool_calls=[
        {"id": "c", "type": "function",
         "function": {"name": "f", "arguments": f'{{"q": "{RULE_VALUE}"}}'}}])
    b = FakeBackend()
    rec = _out(ContentGuard(_settings(), REG, b), _ocfg(classifier=None), ans)
    assert rec.verdict == "block" and rec.step == "content_guard_output"
    assert rec.layers[0].rule_ids == ["r1"]
    assert b.calls == []


def test_unsafe_classifier_blocks_without_raising():
    b = FakeBackend({"lg": "unsafe\nS1"})
    rec = _out(ContentGuard(_settings(), REG, b), _ocfg(rules=False))
    assert rec.verdict == "block" and rec.would_block
    assert [l.layer for l in rec.layers] == ["classifier"]


def test_safe_classifier_allows():
    b = FakeBackend({"lg": "safe"})
    rec = _out(ContentGuard(_settings(), REG, b), _ocfg())
    assert rec.verdict == "allow" and rec.cost_usd == 0.25


def test_enforce_timeout_raises_unavailable():
    b = FakeBackend(delay=1.0)
    with pytest.raises(ContentGuardUnavailable) as ei:
        _out(ContentGuard(_settings(timeout_ms=50), REG, b), _ocfg(rules=False))
    assert ei.value.record.step == "content_guard_output"
    assert ei.value.record.layers[0].error == "timeout"


def test_monitor_never_raises():
    b = FakeBackend(delay=1.0)
    rec = _out(ContentGuard(_settings(timeout_ms=50), REG, b), _ocfg("monitor", rules=False))
    assert rec.verdict == "error"
    rec = _out(ContentGuard(_settings(), REG, FakeBackend({"lg": "unsafe\nS1"})),
               _ocfg("monitor"))
    assert rec.verdict == "allow" and rec.would_block


def test_prompt_only_classifier_skipped_rule_still_runs():
    b = FakeBackend()
    ans = Message(role="assistant", content=RULE_VALUE)
    rec = _out(ContentGuard(_settings(), REG, b), _ocfg(classifier="jb"), ans)
    assert rec.verdict == "block"
    assert [l.layer for l in rec.layers] == ["deterministic"]
    assert b.calls == []


def test_prompt_only_classifier_alone_is_no_output_layer():
    rec = _out(ContentGuard(_settings(), REG, FakeBackend()),
               _ocfg("monitor", rules=False, classifier="jb"))
    assert rec.verdict == "error" and rec.layers[0].error == "no_output_layer"
    with pytest.raises(ContentGuardUnavailable):
        _out(ContentGuard(_settings(), REG, FakeBackend()),
             _ocfg(rules=False, classifier="jb"))


def test_judge_never_runs_on_output():
    b = FakeBackend({"lg": "safe", "judge-m": BLOCK_J})
    rec = _out(ContentGuard(_settings(), REG, b), _ocfg(judge="judge-m"))
    assert rec.verdict == "allow"
    assert "judge-m" not in b.calls


def test_observe_gets_output_stage():
    seen = []
    b = FakeBackend({"lg": "safe"})
    _out(ContentGuard(_settings(), REG, b, observe=lambda *a: seen.append(a)), _ocfg())
    assert seen and all(a[3] == "output" for a in seen)


def test_oversize_answer_blocks():
    b = FakeBackend({"lg": "safe"})
    s = _settings(max_chars=1000, max_chunks=1)
    ans = Message(role="assistant", content="x" * 5000)
    rec = _out(ContentGuard(s, REG, b), _ocfg(rules=False), ans)
    assert rec.verdict == "block" and rec.layers[0].outcome == "oversize"
