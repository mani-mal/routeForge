"""B128: `GET /admin/rejections` -- a rejections view over content-free rows.

History stores served requests only; refused ones live in `usage_records`
(`status="rejected"`, B135 `reason`) and `routing_outcomes`. This endpoint
lists them newest-first. Nothing here may carry request content.
"""
from __future__ import annotations

import datetime as dt

from fastapi.testclient import TestClient

from app.apps import store
from app.apps.models import RoutingOutcome
from app.errors import ContentBlocked
from app.main import create_app
from app.models import GuardLayerResult, GuardRecord
from tests.test_admin_api import _login

# Relative to now: the endpoint defaults to a 7-day window.
T0 = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)).replace(
    second=0, microsecond=0)


def _client() -> TestClient:
    return TestClient(create_app(), raise_server_exceptions=False)


def _seed(c, rows, outcomes=()):
    """rows: (request_id, minutes_after_T0, status, reason, app, cost, guard_cost)."""
    async def go():
        async with c.app.state.db.session() as s:
            for rid, mins, status, reason, app, cost, gcost in rows:
                r = await store.record_usage(
                    s, application_id=app, request_id=rid, model="-", provider="-",
                    tier="-", prompt_tokens=0, completion_tokens=0, total_tokens=0,
                    cost_usd=cost, baseline_usd=0.0, latency_ms=0.0,
                    sensitivity="-", onprem_only=False, status=status,
                    reason=reason, guard_cost_usd=gcost)
                r.ts = T0 + dt.timedelta(minutes=mins)
            for rid, app, status in outcomes:
                s.add(RoutingOutcome(request_id=rid, application_id=app,
                                     status=status, ts=T0))
            await s.commit()
    c.portal.call(go)


def _rows():
    return [
        ("r1", 1, "rejected", "budget", "default", 0.0, None),
        ("r2", 2, "rejected", "content_blocked", "default", 0.3, 0.3),
        ("r3", 3, "rejected", "content_blocked", "default", 0.1, 0.1),
        ("r4", 4, "ok", None, "default", 0.0, None),
        ("r5", 5, "error", None, "default", 0.0, None),
        ("r6", 6, "rejected", None, "default", 0.0, None),
    ]


def test_requires_admin():
    with _client() as c:
        assert c.get("/admin/rejections").status_code == 401


def test_lists_only_rejected_newest_first_with_counts():
    with _client() as c:
        _seed(c, _rows())
        _login(c)
        body = c.get("/admin/rejections").json()
    assert [i["request_id"] for i in body["items"]] == ["r6", "r3", "r2", "r1"]
    assert body["counts_by_reason"] == {
        "unknown": 1, "content_blocked": 2, "budget": 1}
    assert body["total"] == 4
    item = body["items"][1]
    assert item["reason"] == "content_blocked"
    assert item["status"] == "rejected"
    assert item["application_id"] == "default"
    assert item["application_name"]
    assert item["cost_usd"] == 0.1 and item["guard_cost_usd"] == 0.1
    assert item["created_at"] == (T0 + dt.timedelta(minutes=3)).isoformat()
    assert body["items"][0]["reason"] is None


def test_include_errors_adds_error_rows():
    with _client() as c:
        _seed(c, _rows())
        _login(c)
        body = c.get("/admin/rejections?include_errors=true").json()
    assert [i["request_id"] for i in body["items"]] == ["r6", "r5", "r3", "r2", "r1"]
    assert [i["status"] for i in body["items"]][1] == "error"


def test_filters_reason_app_and_window():
    with _client() as c:
        _seed(c, _rows() + [("r7", 7, "rejected", "budget", "other", 0.0, None)])
        _login(c)
        by_reason = c.get("/admin/rejections?reason=content_blocked").json()
        by_app = c.get("/admin/rejections?application_id=other").json()
        windowed = c.get("/admin/rejections", params={
            "since": (T0 + dt.timedelta(minutes=2)).isoformat(),
            "until": (T0 + dt.timedelta(minutes=3, seconds=30)).isoformat()}).json()
        bad = c.get("/admin/rejections?reason=nope")
        bad_dt = c.get("/admin/rejections?since=yesterday")
    assert [i["request_id"] for i in by_reason["items"]] == ["r3", "r2"]
    # counts describe the window, not the reason filter, so the summary stays
    # usable for picking another reason.
    assert by_reason["counts_by_reason"]["budget"] == 2
    assert [i["request_id"] for i in by_app["items"]] == ["r7"]
    assert by_app["counts_by_reason"] == {"budget": 1}
    assert [i["request_id"] for i in windowed["items"]] == ["r3", "r2"]
    assert bad.status_code == 422 and bad_dt.status_code == 422


def test_paging_and_limit_cap():
    with _client() as c:
        _seed(c, _rows())
        _login(c)
        p1 = c.get("/admin/rejections?limit=3").json()
        p2 = c.get("/admin/rejections?limit=3&offset=3").json()
        capped = c.get("/admin/rejections?limit=100000").json()
        zero = c.get("/admin/rejections?limit=0")
        neg = c.get("/admin/rejections?offset=-1")
    assert [i["request_id"] for i in p1["items"]] == ["r6", "r3", "r2"]
    assert [i["request_id"] for i in p2["items"]] == ["r1"]
    assert p1["total"] == 4 and p1["limit"] == 3 and p2["offset"] == 3
    assert capped["limit"] == 1000
    assert zero.status_code == 422 and neg.status_code == 422


def test_default_limit_is_100():
    with _client() as c:
        _login(c)
        assert c.get("/admin/rejections").json()["limit"] == 100


def test_joins_routing_outcome_when_present_and_absent():
    with _client() as c:
        _seed(c, _rows(), outcomes=[("r2", "default", "content_blocked")])
        _login(c)
        items = {i["request_id"]: i
                 for i in c.get("/admin/rejections").json()["items"]}
    assert items["r2"]["outcome_status"] == "content_blocked"
    assert items["r1"]["outcome_status"] is None


def test_content_free_for_a_real_blocked_request():
    secret = "my SSN is 123-45-6789 and the launch code is zebra-tango"
    exc = ContentBlocked(GuardRecord(mode="enforce", verdict="block", cost_usd=0.1,
                                     layers=[GuardLayerResult(
                                         layer="judge", outcome="block",
                                         categories=["x"], cost_usd=0.1)]))
    with _client() as c:
        async def run(*a, internals=None, **kw):
            internals["guard_record"] = exc.record
            raise exc
        c.app.state.pipeline.run = run
        r = c.post("/v1/chat/completions", headers={"Authorization": "Bearer demo-key"},
                   json={"messages": [{"role": "user", "content": secret}]})
        assert r.status_code == 400
        _login(c)
        resp = c.get("/admin/rejections")
    body = resp.json()
    assert [i["reason"] for i in body["items"]] == ["content_blocked"]
    for needle in ("123-45-6789", "zebra-tango", "launch code"):
        assert needle not in resp.text


def test_default_window_is_seven_days_and_echoed():
    old = [("old", -8 * 24 * 60, "rejected", "budget", "default", 0.0, None),
           ("new", 1, "rejected", "budget", "default", 0.0, None)]
    with _client() as c:
        _seed(c, old)
        _login(c)
        default = c.get("/admin/rejections").json()
        explicit = c.get("/admin/rejections", params={
            "since": (T0 - dt.timedelta(days=9)).isoformat()}).json()
    assert [i["request_id"] for i in default["items"]] == ["new"]
    assert [i["request_id"] for i in explicit["items"]] == ["new", "old"]
    assert default["counts_by_reason"] == {"budget": 1}
    d_since = dt.datetime.fromisoformat(default["since"])
    d_until = dt.datetime.fromisoformat(default["until"])
    assert d_until - d_since == dt.timedelta(days=7)
    assert explicit["since"] == (T0 - dt.timedelta(days=9)).isoformat()


def test_join_absent_when_no_outcome_row():
    with _client() as c:
        _seed(c, _rows())
        _login(c)
        items = c.get("/admin/rejections").json()["items"]
    assert items and all(i["outcome_status"] is None for i in items)
