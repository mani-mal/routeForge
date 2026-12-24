"""Upgrade safety (final review): a STORED v1 judge that declares `policy` or
`unknown` (valid at v1) still parses on read and serves exactly as v1 -- the
reserved names are dropped from the recognised set, so such an answer reads
as `unknown` (closed: = mode for a v1 config). A NEW write is still refused
(`reserved_category`), and startup names the apps."""
import asyncio
import logging

import pytest
from fastapi.testclient import TestClient

from app.apps import store
from app.apps.policy import AppPolicyView
from app.errors import ContentBlocked
from app.main import create_app
from app.models import Message
from app.policy.compile import PolicyViolation, compile_policy, validate_effective
from app.policy.guard.config import parse_guard_config
from app.policy.guard.guard import ContentGuard
from tests.guard.test_orchestrator import REG, S, FakeBackend, _ctx, _settings


def _stored(mode):
    return {"mode": mode, "judge": {"model": "judge-m", "policy": "No weapons.",
                                    "categories": ["policy", "x"]}}


def test_stored_reserved_judge_parses_on_read():
    cfg = parse_guard_config(_stored("monitor"))
    assert cfg.judge.categories == ("x",)
    assert cfg.judge.prompt_categories == ("policy", "x")   # prompt unchanged
    assert cfg.reserved_dropped


def test_compile_serves_but_write_refused():
    eff = compile_policy(AppPolicyView(residency="any", content_guard=_stored("monitor")), S)
    assert eff.protection.content_guard_mode == "monitor"
    assert eff.protection.content_guard.judge is not None      # not denied
    with pytest.raises(PolicyViolation) as e:
        validate_effective(eff, S, has_own_langfuse_project=False)
    assert e.value.code == "CONTENT_GUARD_INVALID"
    assert "reserved_category" in e.value.message


def _eval(mode, answer):
    b = FakeBackend({"judge-m": answer})
    g = ContentGuard(_settings(), REG, b)
    return asyncio.run(g.evaluate(parse_guard_config(_stored(mode)), _ctx(),
                                  [Message(role="user", content="t")], detector=None))


@pytest.mark.parametrize("cat", ["policy", "x", "other"])
def test_v1_monitor_serves_exactly_as_v1(cat):
    rec = _eval("monitor", f'{{"verdict":"block","category":"{cat}"}}')
    assert rec.verdict == "allow" and rec.would_block and rec.mode == "monitor"
    layer = rec.layers[-1]
    assert layer.outcome == "block"
    assert "action" not in layer.model_dump()                   # v1 record shape
    assert _eval("monitor", '{"verdict":"allow","category":"none"}').verdict == "allow"


@pytest.mark.parametrize("cat", ["policy", "x", "other"])
def test_v1_enforce_blocks_exactly_as_v1(cat):
    with pytest.raises(ContentBlocked):
        _eval("enforce", f'{{"verdict":"block","category":"{cat}"}}')
    assert _eval("enforce", '{"verdict":"allow","category":"none"}').verdict == "allow"


def test_reserved_answer_reads_unknown_under_category_actions():
    raw = {**_stored("monitor"),
           "category_actions": {"policy": "monitor", "x": "monitor", "v": "enforce"}}
    b = FakeBackend({"judge-m": '{"verdict":"block","category":"policy"}'})
    g = ContentGuard(_settings(), REG, b)
    with pytest.raises(ContentBlocked) as ei:
        asyncio.run(g.evaluate(parse_guard_config(raw), _ctx(),
                               [Message(role="user", content="t")], detector=None))
    assert ei.value.record.layers[-1].categories == ["unknown"]


def test_startup_logs_reserved_category_apps(caplog):
    async def seed():
        async with db.session() as s:
            await store.create_application(s, app_id="v1j", name="V1J")
            await store.upsert_policy(s, "v1j", content_guard=_stored("monitor"))
            await s.commit()
    with TestClient(create_app()) as c:
        db = c.app.state.db
        c.portal.call(seed)
    app2 = create_app()
    app2.state.db = db
    with caplog.at_level(logging.ERROR, logger="serving.policy"):
        with TestClient(app2):
            pass
    assert any("CONTENT_GUARD_RESERVED_CATEGORY" in r.message and "v1j" in r.message
               for r in caplog.records)


def test_reserved_judge_with_category_actions_denies_not_monitor():
    """A crafted row: reserved judge sentinel + category_actions (impossible
    at v1, so there is no upgrade to preserve). It must deny to enforce with
    no usable layer (503 per request), never serve as monitor."""
    raw = {"mode": "monitor",
           "judge": {"model": "judge-m", "policy": "No weapons.", "categories": ["policy"]},
           "category_actions": {"policy": "monitor"}}
    eff = compile_policy(AppPolicyView(residency="any", content_guard=raw), S)
    p = eff.protection
    assert p.content_guard_mode == "enforce"
    assert p.content_guard.judge is None and p.content_guard.classifier is None
    assert p.content_guard.rules == ()
    assert ("content_guard", "reserved_category") in eff.rejected
    with pytest.raises(PolicyViolation) as e:
        validate_effective(eff, S, has_own_langfuse_project=False)
    assert e.value.code == "CONTENT_GUARD_INVALID"
    assert "reserved_category" in e.value.message
