"""B135: a `rejected` usage row says WHY it was rejected.

`status="rejected"` covers a daily-budget refusal, a content guard block or
outage, and every other non-served exit after money was spent (a pinned-model
refusal, `no_eligible`, `context_overflow`, `verify_failed`). The usage row
carries a content-free `reason` from a closed enum so the console can tell
budget exhaustion from policy and content refusals. Rows written before the
column existed read NULL.

Driven through `POST /v1/chat/completions` (consumer-contract style); the
assertions read the durable usage rows and the admin usage API.
"""
from __future__ import annotations

from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from app.apps import store
from app.apps.models import USAGE_REASONS, UsageRecord
from app.apps.policy import AppPolicyView
from app.errors import ContentBlocked, ContentGuardUnavailable
from app.main import create_app
from app.models import GuardLayerResult, GuardRecord, VerificationRecord

DEMO = {"Authorization": "Bearer demo-key"}
QUESTION = {"messages": [{"role": "user", "content":
                          "Summarise the attached support ticket in two lines."}]}


@contextmanager
def _client():
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        yield c


def _usage(c: TestClient) -> list[UsageRecord]:
    async def go():
        async with c.app.state.db.session() as session:
            return await store.list_usage(session, limit=1000)
    return c.portal.call(go)


def _allow(cost: float = 0.2) -> GuardRecord:
    return GuardRecord(mode="enforce", verdict="allow", cost_usd=cost,
                       layers=[GuardLayerResult(layer="judge", outcome="allow",
                                                cost_usd=cost)])


def _allowed_then(exc: Exception):
    """A pipeline whose guard allowed (spending money) and which then raised."""
    async def run(*a, internals=None, **kw):
        internals["guard_record"] = _allow()
        internals["guard_passed"] = True
        raise exc
    return run


def test_reason_enum_is_closed_and_fits_the_column():
    assert USAGE_REASONS == frozenset({
        "budget", "content_blocked", "content_guard_unavailable", "pinned_model",
        "no_eligible", "context_overflow", "verify_failed", "rate_limited",
        "credential_cap", "at_capacity"})
    width = UsageRecord.__table__.c.reason.type.length
    assert all(len(r) <= width for r in USAGE_REASONS)
    assert UsageRecord.__table__.c.reason.nullable


def test_unknown_reason_is_never_stored():
    """Closed enum: a value outside it is dropped to NULL (the row itself is
    still written -- metering never fails on a label)."""
    with _client() as c:
        async def go():
            async with c.app.state.db.session() as session:
                await store.record_usage(
                    session, application_id="default", request_id="r1", model="-",
                    provider="-", tier="-", prompt_tokens=0, completion_tokens=0,
                    total_tokens=0, cost_usd=0.0, baseline_usd=0.0, latency_ms=0.0,
                    sensitivity="-", onprem_only=False, status="rejected",
                    reason="user said: my SSN is 123-45-6789")
                await session.commit()
        c.portal.call(go)
        rows = _usage(c)
    assert [(r.status, r.reason) for r in rows] == [("rejected", None)]


def test_budget_refusal_reason():
    from tests.onboarding.harness import conformance_client, onboard

    with conformance_client() as c:
        app = onboard(c, "reason-budget", max_spend_usd_per_day=0.5)

        async def spend():
            async with c.app.state.db.session() as session:
                await store.record_usage(
                    session, application_id="reason-budget", request_id="seed",
                    model="local-8b", provider="onprem", tier="cheap", prompt_tokens=1,
                    completion_tokens=1, total_tokens=2, cost_usd=1.0, baseline_usd=1.0,
                    latency_ms=1.0, sensitivity="public", onprem_only=False, status="ok")
                await session.commit()
        c.portal.call(spend)
        r = app.chat(QUESTION)
        assert r.status_code == 429, r.text
        rows = [u for u in _usage(c) if u.application_id == "reason-budget"]
    assert sorted((u.status, u.reason) for u in rows) == [
        ("ok", None), ("rejected", "budget")]


@pytest.mark.parametrize("exc,code,reason", [
    (ContentBlocked(GuardRecord(mode="enforce", verdict="block", cost_usd=0.1, layers=[
        GuardLayerResult(layer="judge", outcome="block", categories=["x"],
                         cost_usd=0.1)])), 400, "content_blocked"),
    (ContentGuardUnavailable(GuardRecord(mode="enforce", verdict="error", cost_usd=0.1,
                                         layers=[GuardLayerResult(
                                             layer="judge", outcome="error",
                                             error="TimeoutError", cost_usd=0.1)])),
     503, "content_guard_unavailable"),
], ids=["content_blocked", "content_guard_unavailable"])
def test_guard_refusal_reason(exc, code, reason):
    with _client() as c:
        async def run(*a, internals=None, **kw):
            internals["guard_record"] = exc.record
            raise exc
        c.app.state.pipeline.run = run
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == code
        rows = _usage(c)
    assert [(u.status, u.reason) for u in rows] == [("rejected", reason)]


def _post_guard_exits():
    from app.errors import ContextWindowExceeded, NoEligibleCandidate
    from app.pipeline import PipelineRejected
    return [
        ("pinned_model", PipelineRejected("requested model 'x' is not allowed"), 422),
        ("no_eligible", NoEligibleCandidate("none"), 422),
        ("verify_failed", PipelineRejected("leak"), 422),
        ("context_overflow", ContextWindowExceeded("m: too long"), 400),
    ]


@pytest.mark.parametrize("reason,exc,code", _post_guard_exits(),
                         ids=[e[0] for e in _post_guard_exits()])
def test_post_guard_exit_reason(reason, exc, code):
    with _client() as c:
        c.app.state.pipeline.run = _allowed_then(exc)
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == code
        rows = _usage(c)
    assert [(u.status, u.reason) for u in rows] == [("rejected", reason)]


def test_real_verify_failure_reason(monkeypatch):
    """Real pipeline, unguarded app: the step-9 refusal's row says so."""
    import app.pipeline as pipeline_mod

    def _verify(det, ctx, text, **kw):
        return text, VerificationRecord(required=True, performed=True, passed=False,
                                        reason="leak detected; failed closed")
    monkeypatch.setattr(pipeline_mod, "verify", _verify)
    with _client() as c:
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == 422
        rows = _usage(c)
    assert [(u.status, u.reason) for u in rows] == [("rejected", "verify_failed")]


def test_served_and_failed_rows_carry_no_reason(monkeypatch):
    """`reason` is for `rejected` rows only: ok / error / cancelled stay NULL."""
    with _client() as c:
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == 200
        c.app.state.pipeline.run = _allowed_then(RuntimeError("boom"))
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == 500
        rows = _usage(c)
    assert sorted((u.status, u.reason) for u in rows) == [
        ("error", None), ("ok", None)]


def test_admin_usage_breaks_rejections_down_by_reason():
    """The admin usage API exposes the split; the old `rejected_count` total
    is unchanged, and a pre-column (NULL) row counts as `unknown`."""
    from tests.test_admin_api import _login

    with _client() as c:
        async def seed():
            async with c.app.state.db.session() as session:
                common = dict(application_id="default", model="-", provider="-",
                              tier="-", prompt_tokens=0, completion_tokens=0,
                              total_tokens=0, cost_usd=0.0, baseline_usd=0.0,
                              latency_ms=0.0, sensitivity="-", onprem_only=False,
                              status="rejected")
                for i, reason in enumerate(["budget", "budget", "content_blocked",
                                            None]):
                    await store.record_usage(session, request_id=f"r{i}",
                                             reason=reason, **common)
                await session.commit()
        c.portal.call(seed)
        _login(c)
        summary = c.get("/admin/usage").json()
        by_app = c.get("/admin/usage/by-application").json()["apps"]
    expected = {"budget": 2, "content_blocked": 1, "unknown": 1}
    assert summary["rejected_count"] == 4
    assert summary["rejected_by_reason"] == expected
    assert [a["rejected_by_reason"] for a in by_app] == [expected]
