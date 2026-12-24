"""B133 (security review): the judge's fallback sentinels (`policy`, `unknown`)
can never collide with a declared category. Declaring either is refused, and
with declared categories an unrecognised answer is `unknown` (closed)."""
import asyncio

import pytest

from app.errors import ContentBlocked, ContentGuardUnavailable
from app.models import Message
from app.policy.guard.config import GuardConfigError, parse_guard_config
from app.policy.guard.guard import ContentGuard
from app.policy.guard.judge_prompt import POLICY_CATEGORY, parse_judge
from tests.guard.test_orchestrator import REG, FakeBackend, _ctx, _settings


def _judge(categories):
    return {"mode": "monitor", "judge": {"model": "judge-m", "policy": "No weapons.",
                                         "categories": categories}}


@pytest.mark.parametrize("reserved", ["policy", "unknown"])
def test_declaring_reserved_judge_category_refused(reserved):
    with pytest.raises(GuardConfigError) as e:
        parse_guard_config(_judge(["weapons", reserved]))
    assert e.value.reason == "reserved_category"


def test_undeclared_answer_with_declared_categories_is_unknown():
    v = parse_judge('{"verdict":"block","category":"drugs"}', ("weapons",))
    assert v.unsafe and v.categories == ("unknown",)
    v = parse_judge('{"verdict":"block","category":"weapons"}', ("weapons",))
    assert v.categories == ("weapons",)


def test_no_declared_categories_keeps_policy_fallback():
    v = parse_judge('{"verdict":"block","category":"anything"}', ())
    assert v.categories == (POLICY_CATEGORY,)


def test_undeclared_judge_answer_is_closed_even_with_policy_monitor():
    cfg = parse_guard_config({**_judge(["weapons"]), "category_actions": {
        "weapons": "monitor", "policy": "monitor", "violence": "enforce"}})
    b = FakeBackend({"judge-m": '{"verdict":"block","category":"drugs"}'})
    g = ContentGuard(_settings(), REG, b)
    with pytest.raises((ContentBlocked, ContentGuardUnavailable)) as ei:
        asyncio.run(g.evaluate(cfg, _ctx(), [Message(role="user", content="t")],
                               detector=None))
    layer = ei.value.record.layers[-1]
    assert layer.categories == ["unknown"] and layer.action == "enforce"


def test_reserved_judge_category_named_in_admin_422(client):
    assert client.post("/admin/login", json={"email": "admin@routeforge.local",
                                             "password": "changeme"}).status_code == 200
    client.post("/admin/applications", json={"id": "jr", "name": "JR"})
    r = client.put("/admin/applications/jr/policy",
                   json={"content_guard": {**_judge(["policy"]), "mode": "enforce"}})
    assert r.status_code == 422, r.text
    assert r.json()["detail"].startswith("CONTENT_GUARD_INVALID: reserved_category")
