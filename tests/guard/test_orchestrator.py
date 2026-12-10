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


def _msgs(text=f"hello {SECRET}"):
    return [Message(role="user", content=text)]


def _run(guard, cfg, msgs=None, ctx=None):
    return asyncio.run(guard.evaluate(cfg, ctx or _ctx(), msgs or _msgs(), detector=None))


def test_enforce_allow_runs_all_layers():
    b = FakeBackend({"lg": "safe", "judge-m": ALLOW_J})
    rec = _run(ContentGuard(_settings(), REG, b), _cfg())
    assert rec.verdict == "allow" and rec.mode == "enforce"
    assert [l.layer for l in rec.layers] == ["deterministic", "classifier", "judge"]
    assert [l.outcome for l in rec.layers] == ["allow"] * 3


def test_enforce_rule_block_short_circuits_classifier():
    b = FakeBackend({"lg": "safe", "judge-m": ALLOW_J})
    with pytest.raises(ContentBlocked) as ei:
        _run(ContentGuard(_settings(), REG, b), _cfg(), _msgs(f"say {RULE_VALUE}"))
    rec = ei.value.record
    assert rec.verdict == "block" and b.calls == []
    assert [l.layer for l in rec.layers] == ["deterministic"]
    assert rec.layers[0].rule_ids == ["r1"] and rec.layers[0].categories == ["banned"]
    assert str(ei.value) == "request blocked by content policy"


def test_deterministic_scans_all_messages_even_with_new_turn():
    msgs = [Message(role="user", content=f"x {RULE_VALUE}"),
            Message(role="assistant", content="ok"),
            Message(role="user", content="next")]
    with pytest.raises(ContentBlocked):
        _run(ContentGuard(_settings(), REG, FakeBackend()), _cfg(scan="new_turn"), msgs)


def test_monitor_runs_all_layers_and_serves():
    b = FakeBackend({"lg": "unsafe\nS1", "judge-m": BLOCK_J})
    rec = _run(ContentGuard(_settings(), REG, b), _cfg("monitor"),
               _msgs(f"say {RULE_VALUE}"))
    assert rec.verdict == "allow" and rec.would_block
    assert [l.outcome for l in rec.layers] == ["block", "block", "block"]
    assert rec.layers[1].categories == ["S1"] and rec.layers[2].categories == ["weapons"]


def test_enforce_classifier_timeout_raises_unavailable():
    b = FakeBackend(delay=1.0)
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(ContentGuard(_settings(timeout_ms=100), REG, b), _cfg(rules=False))
    rec = ei.value.record
    assert rec.verdict == "error"
    assert rec.layers[-1].layer == "classifier" and rec.layers[-1].error == "timeout"
    assert "judge-m" not in b.calls
    assert str(ei.value) == "content policy check unavailable"


def test_monitor_classifier_error_verdict_error():
    b = FakeBackend({"judge-m": ALLOW_J}, exc={"lg": RuntimeError("boom " + SECRET)})
    rec = _run(ContentGuard(_settings(), REG, b), _cfg("monitor"))
    assert rec.verdict == "error" and not rec.would_block
    cl = rec.layers[1]
    assert cl.outcome == "error" and cl.error == "RuntimeError"
    assert rec.layers[2].outcome == "allow"


def test_not_permitted_guard_is_error():
    b = FakeBackend()
    # onprem not allowed for this request -> placement
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(ContentGuard(_settings(), REG, b), _cfg(rules=False),
             ctx=_ctx(providers=("azure",)))
    assert ei.value.record.layers[-1].error.startswith("guard_model_not_permitted")
    assert ei.value.record.layers[-1].error == "guard_model_not_permitted:placement"
    assert b.calls == []


def test_disabled_or_unknown_guard_model_not_permitted():
    for slug in ("lg-off", "nope", "judge-m"):  # disabled, unknown, chat row
        with pytest.raises(ContentGuardUnavailable) as ei:
            _run(ContentGuard(_settings(), REG, FakeBackend()),
                 _cfg(rules=False, classifier=slug, judge=None))
        assert ei.value.record.layers[-1].error == "guard_model_not_permitted:disabled"


def test_judge_not_in_effective_pool_not_permitted():
    # A guard row is never a chat model, so it is not a permitted judge.
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(ContentGuard(_settings(), REG, FakeBackend()),
             _cfg(rules=False, classifier=None, judge="lg"))
    assert ei.value.record.layers[-1].layer == "judge"
    assert ei.value.record.layers[-1].error == "guard_model_not_permitted:disabled"


def test_no_registry_not_permitted():
    rec = _run(ContentGuard(_settings(), None, FakeBackend()), _cfg("monitor"))
    assert rec.verdict == "error"
    assert [l.error for l in rec.layers[1:]] == ["guard_model_not_permitted:no_registry"] * 2


def test_no_usable_layer():
    from app.policy.guard.config import GuardConfig
    cfg = GuardConfig("enforce", "all", "block", (), None, None)
    with pytest.raises(ContentGuardUnavailable) as ei:
        _run(ContentGuard(_settings(), REG, FakeBackend()), cfg)
    assert ei.value.record.verdict == "error"
    assert ei.value.record.layers[0].error == "no_usable_layer"
    mon = GuardConfig("monitor", "all", "block", (), None, None)
    rec = _run(ContentGuard(_settings(), REG, FakeBackend()), mon)
    assert rec.verdict == "error"


def test_mode_off_skipped():
    from app.policy.guard.config import GuardConfig
    b = FakeBackend()
    cfg = GuardConfig("off", "all", "block", (), None, None)
    rec = _run(ContentGuard(_settings(), REG, b), cfg)
    assert rec.verdict == "skipped" and rec.layers == [] and b.calls == []


def _long_text(n=2500):  # 1000-char chunks, 500 step -> 4 chunks
    return ("abcdefghij" * (n // 10))[:n]


def test_oversize_block():
    b = FakeBackend()
    s = _settings(max_chars=1000, max_chunks=2)  # 4 chunks needed
    with pytest.raises(ContentBlocked) as ei:
        _run(ContentGuard(s, REG, b), _cfg(rules=False), _msgs(_long_text()))
    last = ei.value.record.layers[-1]
    assert last.outcome == "oversize" and last.categories == ["oversize"]
    assert last.layer == "classifier" and b.calls == []


def test_oversize_block_monitor_would_block():
    b = FakeBackend({"judge-m": ALLOW_J})
    s = _settings(max_chars=1000, max_chunks=2)
    rec = _run(ContentGuard(s, REG, b), _cfg("monitor", rules=False), _msgs(_long_text()))
    assert rec.verdict == "allow" and rec.would_block
    assert rec.layers[0].outcome == "oversize"


def test_oversize_allow_sets_partial_and_skips_extra():
    b = FakeBackend()
    s = _settings(max_chars=1000, max_chunks=2)
    rec = _run(ContentGuard(s, REG, b), _cfg(rules=False, judge=None, on_oversize="allow"),
               _msgs(_long_text()))
    assert rec.verdict == "allow" and rec.partial
    assert b.calls == ["lg", "lg"]


def test_empty_text_skips_model_layers():
    b = FakeBackend()
    rec = _run(ContentGuard(_settings(), REG, b), _cfg(), [Message(role="user", content="")])
    assert rec.verdict == "allow" and b.calls == []
    assert [l.layer for l in rec.layers] == ["deterministic"]


def test_chunks_called_concurrently():
    b = FakeBackend(delay=0.2)
    s = _settings(max_chars=1000, max_chunks=8)
    t0 = time.perf_counter()
    rec = _run(ContentGuard(s, REG, b), _cfg(rules=False, judge=None), _msgs(_long_text()))
    assert time.perf_counter() - t0 < 0.5
    assert rec.verdict == "allow" and len(b.calls) == 4


def test_block_wins_over_error_across_chunks():
    calls = {"n": 0}

    class Mixed(FakeBackend):
        async def generate(self, model, messages, *a, **k):
            calls["n"] += 1
            if calls["n"] == 1:
                raise RuntimeError("x")
            return GenerationResult(model=model, text="unsafe\nS2", tokens_in=1,
                                    tokens_out=1, latency_ms=1.0, cost_usd=0.0)

    s = _settings(max_chars=1000, max_chunks=8)
    rec = _run(ContentGuard(s, REG, Mixed()), _cfg("monitor", rules=False, judge=None),
               _msgs(_long_text()))
    assert rec.layers[0].outcome == "block" and rec.layers[0].categories == ["S2"]


def test_cost_summed_across_chunks_and_layers():
    b = FakeBackend({"lg": "safe", "judge-m": ALLOW_J}, cost=0.25)
    s = _settings(max_chars=1000, max_chunks=8)
    rec = _run(ContentGuard(s, REG, b), _cfg(rules=False), _msgs(_long_text()))
    assert rec.layers[0].cost_usd == pytest.approx(1.0)
    assert rec.layers[1].cost_usd == pytest.approx(1.0)
    assert rec.cost_usd == pytest.approx(2.0)


def test_protocol_error_cost_is_summed():
    b = FakeBackend({"lg": "garbage", "judge-m": "not json"}, cost=0.5)
    rec = _run(ContentGuard(_settings(), REG, b), _cfg("monitor", rules=False))
    assert [l.outcome for l in rec.layers] == ["error", "error"]
    assert rec.layers[0].error == "llama_guard_bad_verdict"
    assert rec.cost_usd == pytest.approx(1.0)


def test_rest_classifier_uses_given_http_client():
    seen = []

    def handler(req):
        seen.append(str(req.url))
        return httpx.Response(200, json={"jailbreak": True, "score": 0.9})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as h:
            g = ContentGuard(_settings(), REG, FakeBackend(), http=h)
            return await g.evaluate(_cfg(rules=False, classifier="jb", judge=None),
                                    _ctx(), _msgs(), detector=None)

    with pytest.raises(ContentBlocked) as ei:
        asyncio.run(go())
    assert seen == ["http://jb:8000/v1/classify"]
    assert ei.value.record.layers[0].categories == ["jailbreak"]
    assert ei.value.record.layers[0].score == pytest.approx(0.9)


def test_http_error_is_layer_error():
    def handler(req):
        raise httpx.ConnectError("down")

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as h:
            g = ContentGuard(_settings(), REG, FakeBackend(), http=h)
            return await g.evaluate(_cfg("monitor", rules=False, classifier="jb",
                                         judge=None), _ctx(), _msgs(), detector=None)

    rec = asyncio.run(go())
    assert rec.verdict == "error" and rec.layers[0].error == "http_error"


def test_observe_called_per_layer():
    seen = []
    b = FakeBackend({"lg": "safe", "judge-m": ALLOW_J})
    _run(ContentGuard(_settings(), REG, b, observe=lambda *a: seen.append(a)),
         _cfg("monitor"))
    assert seen == [("deterministic", "allow", "monitor"),
                    ("classifier", "allow", "monitor"),
                    ("judge", "allow", "monitor")]


def test_record_contains_no_text():
    b = FakeBackend({"lg": "unsafe\nS1", "judge-m": BLOCK_J},
                    exc=None)
    rec = _run(ContentGuard(_settings(), REG, b), _cfg("monitor"),
               _msgs(f"{SECRET} and {RULE_VALUE}"))
    dumped = rec.model_dump_json()
    assert SECRET not in dumped and RULE_VALUE not in dumped
    b2 = FakeBackend(exc=GuardProtocolError("llama_guard_bad_verdict"))
    rec2 = _run(ContentGuard(_settings(), REG, b2), _cfg("monitor"), _msgs(SECRET))
    assert SECRET not in rec2.model_dump_json()
