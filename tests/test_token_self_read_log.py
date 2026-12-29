"""B155: every successful `GET /v1/token` leaves one content-free
`token_self_reads` row, and an admin can list them.

A study's runner reads its token between attempts; the agent inside an attempt
holds the same token and could read it too. The log lets the study flag a read
stamped inside an attempt's window. Contract: one row per 200 and none for any
refusal; a failed write never changes the response; the row holds the token
id, app, instant, and cut User-Agent / session values -- never the token.
"""
from __future__ import annotations

import datetime as dt
import logging

from fastapi.testclient import TestClient

from app.apps import store
from app.apps.models import TokenSelfRead
from tests.onboarding.harness import _login, conformance_client, onboard


def _issue(c: TestClient, app_id: str, cap: float | None = None, **extra) -> tuple[str, str]:
    _login(c)
    body = {"name": "attempt", **extra}
    if cap is not None:
        body["max_spend_usd"] = cap
    r = c.post(f"/admin/applications/{app_id}/tokens", json=body)
    assert r.status_code in (200, 201), r.text
    return r.json()["token"], r.json()["id"]


def _self(c: TestClient, token: str | None, **headers):
    h = dict(headers)
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    return c.get("/v1/token", headers=h)


def _reads(c: TestClient) -> list[TokenSelfRead]:
    async def go():
        from sqlalchemy import select
        async with c.app.state.db.session() as s:
            return list((await s.execute(
                select(TokenSelfRead).order_by(TokenSelfRead.id))).scalars().all())
    return c.portal.call(go)


def _seed(c: TestClient, rows: list[tuple[str, str, dt.datetime]]) -> None:
    async def go():
        async with c.app.state.db.session() as s:
            for token_id, app_id, at in rows:
                await store.record_token_self_read(
                    s, token_id=token_id, application_id=app_id,
                    user_agent="seed", session_header=None, at=at)
            await s.commit()
    c.portal.call(go)


# --- writing -------------------------------------------------------------------

def test_a_200_writes_exactly_one_row_with_the_right_fields():
    with conformance_client() as c:
        onboard(c, "log-one")
        token, tid = _issue(c, "log-one", 2.0)
        c.cookies.clear()
        before = dt.datetime.now(dt.timezone.utc)
        r = _self(c, token, **{"User-Agent": "study-runner/1.0",
                               "x-routeforge-session": "attempt-7"})
        after = dt.datetime.now(dt.timezone.utc)
        rows = _reads(c)
    assert r.status_code == 200, r.text
    assert len(rows) == 1
    row = rows[0]
    assert row.token_id == tid and row.application_id == "log-one"
    assert row.user_agent == "study-runner/1.0" and row.session == "attempt-7"
    at = row.at if row.at.tzinfo else row.at.replace(tzinfo=dt.timezone.utc)
    assert before - dt.timedelta(seconds=1) <= at <= after + dt.timedelta(seconds=1)


def test_absent_headers_store_null():
    with conformance_client() as c:
        onboard(c, "log-null")
        token, _ = _issue(c, "log-null")
        c.cookies.clear()
        assert _self(c, token, **{"User-Agent": ""}).status_code == 200
        rows = _reads(c)
    assert len(rows) == 1
    assert rows[0].user_agent is None and rows[0].session is None


def test_each_200_writes_its_own_row():
    with conformance_client() as c:
        onboard(c, "log-many")
        token, tid = _issue(c, "log-many", 1.0)
        c.cookies.clear()
        for _ in range(3):
            assert _self(c, token).status_code == 200
        rows = _reads(c)
    assert [r.token_id for r in rows] == [tid] * 3


def test_refusals_write_nothing():
    with conformance_client() as c:
        onboard(c, "log-refuse")
        token, tid = _issue(c, "log-refuse", 1.0, session="run-1")
        # A service credential: 403.
        _login(c)
        r = c.post("/admin/applications/log-refuse/service-credentials", json={"name": "svc"})
        assert r.status_code == 200, r.text
        cred = r.json()["credential"]
        c.cookies.clear()
        assert _self(c, None).status_code == 401
        assert _self(c, "rf_live_nope").status_code == 401
        assert _self(c, token).status_code == 401  # session-bound, no session
        assert _self(c, token, **{"x-routeforge-session": "run-2"}).status_code == 401
        assert _self(c, cred).status_code == 403
        # A ledger error: 503.
        class Broken:
            def session(self):
                raise RuntimeError("db down")
        real = c.app.state.credential_ledger._db
        c.app.state.credential_ledger._db = Broken()
        assert _self(c, token, **{"x-routeforge-session": "run-1"}).status_code == 503
        c.app.state.credential_ledger._db = real
        # A revoked token: 401.
        _login(c)
        assert c.post(f"/admin/tokens/{tid}/revoke").status_code == 200
        c.cookies.clear()
        assert _self(c, token, **{"x-routeforge-session": "run-1"}).status_code == 401
        rows = _reads(c)
    assert rows == []


def test_a_write_failure_still_returns_the_same_200(monkeypatch, caplog):
    with conformance_client() as c:
        onboard(c, "log-fail")
        token, _ = _issue(c, "log-fail", 3.0)
        c.cookies.clear()
        ok = _self(c, token).json()

        async def boom(*a, **kw):
            raise RuntimeError("insert failed")
        monkeypatch.setattr(store, "record_token_self_read", boom)
        with caplog.at_level(logging.WARNING, logger="serving.api"):
            r = _self(c, token)
        rows = _reads(c)
    assert r.status_code == 200, r.text
    body = r.json()
    assert {k: v for k, v in body.items() if k != "as_of"} == \
        {k: v for k, v in ok.items() if k != "as_of"}
    assert len(rows) == 1  # only the first, successful write
    failed = [rec for rec in caplog.records
              if "token_self_read_record_failed" in rec.getMessage()]
    assert len(failed) == 1 and failed[0].levelno == logging.WARNING
    assert token not in caplog.text


def test_user_agent_and_session_are_cut_to_200_chars():
    with conformance_client() as c:
        onboard(c, "log-cut")
        token, _ = _issue(c, "log-cut")
        c.cookies.clear()
        ua, sess = "u" * 250 + "TAIL", "s" * 300
        assert _self(c, token, **{"User-Agent": ua,
                                  "x-routeforge-session": sess}).status_code == 200
        rows = _reads(c)
    assert rows[0].user_agent == "u" * 200
    assert rows[0].session == "s" * 200


def test_no_token_value_or_hash_is_ever_stored():
    from app.apps.tokens import hash_token
    with conformance_client() as c:
        onboard(c, "log-secret")
        token, _ = _issue(c, "log-secret", 1.0)
        c.cookies.clear()
        # Even a client that echoes its token in every header it controls.
        assert _self(c, token, **{"User-Agent": f"agent {token}",
                                  "x-routeforge-session": token}).status_code == 200
        rows = _reads(c)
    assert {col.name for col in TokenSelfRead.__table__.columns} == {
        "id", "token_id", "application_id", "at", "user_agent", "session"}
    secret = token.removeprefix("rf_live_")
    digest = hash_token(token)
    assert len(rows) == 1
    for col in TokenSelfRead.__table__.columns:
        value = str(getattr(rows[0], col.name))
        assert secret not in value and digest not in value, col.name
    # The echoed bearer is replaced, the rest of the header kept.
    assert rows[0].user_agent == "agent [token]"
    assert rows[0].session == "[token]"


# --- export ----------------------------------------------------------------------

_T0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)


def _seeded_client(c: TestClient) -> None:
    _seed(c, [("tok-a1", "exp-a", _T0),
              ("tok-b1", "exp-b", _T0 + dt.timedelta(hours=1)),
              ("tok-a1", "exp-a", _T0 + dt.timedelta(hours=2)),
              ("tok-c1", "exp-c", _T0 + dt.timedelta(hours=3))])


def test_the_export_requires_an_admin():
    with conformance_client() as c:
        onboard(c, "exp-auth")
        token, _ = _issue(c, "exp-auth")
        _login(c)
        r = c.post("/admin/applications/exp-auth/service-credentials", json={"name": "svc"})
        cred = r.json()["credential"]
        c.cookies.clear()
        anon = c.get("/admin/token-self-reads")
        as_token = c.get("/admin/token-self-reads",
                         headers={"Authorization": f"Bearer {token}"})
        as_svc = c.get("/admin/token-self-reads",
                       headers={"Authorization": f"Bearer {cred}"})
    assert anon.status_code == 401
    assert as_token.status_code == 401
    assert as_svc.status_code == 401


def test_the_export_lists_everything_ordered_by_at():
    with conformance_client() as c:
        _seeded_client(c)
        _login(c)
        r = c.get("/admin/token-self-reads")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["object"] == "list"
    assert [d["token_id"] for d in body["data"]] == ["tok-a1", "tok-b1", "tok-a1", "tok-c1"]
    first = body["data"][0]
    assert set(first) == {"token_id", "application_id", "at", "user_agent", "session"}
    assert dt.datetime.fromisoformat(first["at"]) == _T0
    assert first["user_agent"] == "seed" and first["session"] is None


def test_the_export_filters_by_application_repeated_or_comma_separated():
    with conformance_client() as c:
        _seeded_client(c)
        _login(c)
        one = c.get("/admin/token-self-reads?application_id=exp-a").json()["data"]
        rep = c.get("/admin/token-self-reads?application_id=exp-a&application_id=exp-c"
                    ).json()["data"]
        csv = c.get("/admin/token-self-reads?application_id=exp-b,exp-c").json()["data"]
    assert {d["application_id"] for d in one} == {"exp-a"} and len(one) == 2
    assert [d["application_id"] for d in rep] == ["exp-a", "exp-a", "exp-c"]
    assert [d["application_id"] for d in csv] == ["exp-b", "exp-c"]


def test_the_export_filters_by_since_until_and_limit():
    with conformance_client() as c:
        _seeded_client(c)
        _login(c)
        since = (_T0 + dt.timedelta(hours=1)).isoformat()
        until = (_T0 + dt.timedelta(hours=2)).isoformat()
        window = c.get("/admin/token-self-reads",
                       params={"since": since, "until": until}).json()["data"]
        naive = c.get("/admin/token-self-reads",
                      params={"since": "2026-12-01T02:30:00"}).json()["data"]
        lim = c.get("/admin/token-self-reads?limit=2").json()["data"]
        bad = c.get("/admin/token-self-reads?since=yesterday")
        bad_until = c.get("/admin/token-self-reads?until=2026-13-01")
        reversed_ = c.get("/admin/token-self-reads",
                          params={"since": until, "until": since})
        zero = c.get("/admin/token-self-reads?limit=0")
    assert [d["token_id"] for d in window] == ["tok-b1", "tok-a1"]
    assert [d["token_id"] for d in naive] == ["tok-c1"]  # naive = UTC
    assert [d["token_id"] for d in lim] == ["tok-a1", "tok-b1"]
    assert bad.status_code == 422 and bad_until.status_code == 422
    assert reversed_.status_code == 422 and zero.status_code == 422


def test_a_live_read_shows_up_in_the_export():
    with conformance_client() as c:
        onboard(c, "exp-live")
        token, tid = _issue(c, "exp-live")
        c.cookies.clear()
        assert _self(c, token, **{"x-routeforge-session": "s1"}).status_code == 200
        _login(c)
        data = c.get("/admin/token-self-reads?application_id=exp-live").json()["data"]
    assert len(data) == 1
    assert data[0]["token_id"] == tid and data[0]["session"] == "s1"
    assert dt.datetime.fromisoformat(data[0]["at"]).tzinfo is not None


# --- retention -------------------------------------------------------------------

def test_prune_drops_rows_past_retention_only():
    with conformance_client() as c:
        now = dt.datetime.now(dt.timezone.utc)
        _seed(c, [("old", "ret", now - dt.timedelta(days=100)),
                  ("new", "ret", now - dt.timedelta(days=1))])

        async def go():
            async with c.app.state.db.session() as s:
                n = await store.prune_token_self_reads(s, older_than_days=90)
                await s.commit()
                return n
        n = c.portal.call(go)
        rows = _reads(c)
    assert n == 1
    assert [r.token_id for r in rows] == ["new"]
