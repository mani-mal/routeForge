"""B154 at the HTTP boundary: `GET /v1/token`, a token reading its own spend.

Contract a client holding only an `rf_live_…` token relies on: the figures
match the B82 ledger the admin view shows (settled + in-flight), an uncapped
token gets nulls, every auth failure is the same OpenAI-shaped 401 as
/v1/chat/completions, and the call is not a model request -- no usage row, no
routing_outcomes row, no admission charge. And the operator's: it describes
the calling token only, never its secret or hash, never another token or app.
"""
from __future__ import annotations

import datetime as dt

import pytest
from fastapi.testclient import TestClient

from app.apps.models import CredentialReservation, RoutingOutcome, UsageRecord
from tests.conftest import v1_error
from tests.onboarding.harness import (
    _login, add_model, conformance_client, disable_seeded_models, onboard, set_policy_direct,
)

_HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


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


def _rows(c: TestClient, model, **where):
    async def go():
        from sqlalchemy import select
        async with c.app.state.db.session() as s:
            stmt = select(model)
            for k, v in where.items():
                stmt = stmt.where(getattr(model, k) == v)
            return list((await s.execute(stmt)).scalars().all())
    return c.portal.call(go)


def _admin_row(c: TestClient, app_id: str, token_id: str) -> dict:
    _login(c)
    r = c.get(f"/admin/applications/{app_id}")
    assert r.status_code == 200, r.text
    return next(t for t in r.json()["tokens"] if t["id"] == token_id)


def _priced(c: TestClient) -> None:
    disable_seeded_models(c)
    add_model(c, "selfm", tier="cheap", price_input=1.0, price_output=2.0)


# Exactly the spec fields: no scope (workload/aliases), no secret, no hash.
_KEYS = {"object", "token_id", "application_id", "name",
         "max_spend_usd", "spent_usd", "reserved_usd", "remaining_usd", "as_of"}


# --- figures ------------------------------------------------------------------------

def test_a_capped_token_sees_its_spend_after_a_served_request():
    with conformance_client() as c:
        onboard(c, "self-cap")
        _priced(c)
        token, tid = _issue(c, "self-cap", 5.0)
        c.cookies.clear()  # the token alone: no admin session
        before = _self(c, token)
        r = c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"},
                   json={**_HI, "max_tokens": 50})
        assert r.status_code == 200, r.text
        after = _self(c, token)
        usage = _rows(c, UsageRecord, application_id="self-cap", status="ok")
        admin = _admin_row(c, "self-cap", tid)
    assert before.status_code == 200, before.text
    b = before.json()
    assert b["spent_usd"] == 0.0 and b["reserved_usd"] == 0.0 and b["remaining_usd"] == 5.0
    assert after.status_code == 200, after.text
    body = after.json()
    assert set(body) == _KEYS
    assert body["object"] == "token" and body["token_id"] == tid
    assert body["application_id"] == "self-cap" and body["name"] == "attempt"
    assert body["max_spend_usd"] == 5.0
    assert usage and usage[0].cost_usd > 0
    # The same ledger read the admin view shows.
    assert body["spent_usd"] == pytest.approx(usage[0].cost_usd)
    assert body["spent_usd"] == admin["spent_usd"]
    assert body["reserved_usd"] == admin["reserved_usd"] == 0.0
    assert body["remaining_usd"] == pytest.approx(5.0 - usage[0].cost_usd)
    assert dt.datetime.fromisoformat(body["as_of"]).tzinfo is not None


def test_an_in_flight_reservation_shows_as_reserved():
    with conformance_client() as c:
        onboard(c, "self-held")
        token, tid = _issue(c, "self-held", 1.0)
        held = c.portal.call(lambda: c.app.state.credential_ledger.reserve(
            tid, "req-held", cap=1.0, amount=0.4, floor=0.0))
        during = _self(c, token).json()
        c.portal.call(held.release)
        after = _self(c, token).json()
    assert during["reserved_usd"] == pytest.approx(0.4)
    assert during["remaining_usd"] == pytest.approx(0.6)
    assert after["reserved_usd"] == 0.0


def test_remaining_is_floored_at_zero():
    from app.apps.models import CredentialSpend
    with conformance_client() as c:
        onboard(c, "self-over")
        token, tid = _issue(c, "self-over", 1.0)

        async def seed():
            async with c.app.state.db.session() as s:
                s.add(CredentialSpend(token_id=tid, spent_usd=1.25, seq=1))
                await s.commit()
        c.portal.call(seed)
        body = _self(c, token).json()
    assert body["spent_usd"] == pytest.approx(1.25) and body["remaining_usd"] == 0.0


def test_an_uncapped_token_gets_nulls_and_never_touches_the_ledger(monkeypatch):
    with conformance_client() as c:
        onboard(c, "self-free")
        token, tid = _issue(c, "self-free")

        async def boom(*a, **kw):
            raise AssertionError("ledger read for an uncapped token")
        monkeypatch.setattr(c.app.state.credential_ledger, "spend", boom)
        r = _self(c, token)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["token_id"] == tid
    assert body["max_spend_usd"] is None and body["remaining_usd"] is None
    assert body["spent_usd"] == 0.0 and body["reserved_usd"] == 0.0


def test_a_ledger_error_fails_closed_with_503():
    with conformance_client() as c:
        onboard(c, "self-down")
        token, _ = _issue(c, "self-down", 1.0)

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        c.app.state.credential_ledger._db = Broken()
        r = _self(c, token)
    assert r.status_code == 503
    assert v1_error(r)["code"] == "admission_unavailable"


# --- auth: identical to /v1/chat/completions -------------------------------------------

def _same_401(c: TestClient, token: str | None, **headers) -> None:
    h = dict(headers)
    if token is not None:
        h["Authorization"] = f"Bearer {token}"
    mine = c.get("/v1/token", headers=h)
    chat = c.post("/v1/chat/completions", headers=h, json=_HI)
    assert mine.status_code == chat.status_code == 401
    assert mine.json() == chat.json()
    assert v1_error(mine)["code"] == "invalid_api_key"


def test_missing_and_unknown_tokens_are_the_chat_401():
    with conformance_client() as c:
        onboard(c, "self-auth")
        c.cookies.clear()
        _same_401(c, None)
        _same_401(c, "rf_live_not-a-real-token")
        _same_401(c, "rf_svc_not-a-real-credential")


def test_a_revoked_token_is_the_chat_401():
    with conformance_client() as c:
        onboard(c, "self-rev")
        token, tid = _issue(c, "self-rev", 1.0)
        assert _self(c, token).status_code == 200  # warms the auth cache too
        assert c.post(f"/admin/tokens/{tid}/revoke").status_code == 200
        c.cookies.clear()
        _same_401(c, token)


def test_an_expired_token_is_the_chat_401():
    with conformance_client() as c:
        onboard(c, "self-exp")
        token, tid = _issue(c, "self-exp", 1.0, expires_in_s=60)
        from sqlalchemy import update
        from app.apps.models import AppToken

        async def expire():
            async with c.app.state.db.session() as s:
                await s.execute(update(AppToken).where(AppToken.id == tid).values(
                    expires_at=dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=5)))
                await s.commit()
        c.portal.call(expire)
        c.cookies.clear()
        _same_401(c, token)


def test_a_disabled_application_is_the_chat_401():
    with conformance_client() as c:
        onboard(c, "self-off")
        token, _ = _issue(c, "self-off", 1.0)
        assert c.patch("/admin/applications/self-off",
                       json={"status": "disabled"}).status_code == 200
        c.cookies.clear()
        _same_401(c, token)


def test_a_session_bound_token_needs_its_session():
    with conformance_client() as c:
        onboard(c, "self-sess")
        token, tid = _issue(c, "self-sess", 1.0, session="run-1")
        c.cookies.clear()
        _same_401(c, token)
        _same_401(c, token, **{"x-routeforge-session": "run-2"})
        ok = _self(c, token, **{"x-routeforge-session": "run-1"})
    assert ok.status_code == 200 and ok.json()["token_id"] == tid


# --- isolation --------------------------------------------------------------------------

def test_a_token_sees_only_itself_never_another_token_or_app():
    with conformance_client() as c:
        onboard(c, "self-a")
        onboard(c, "self-b")
        _priced(c)
        tok_a, tid_a = _issue(c, "self-a", 5.0)
        tok_a2, tid_a2 = _issue(c, "self-a", 3.0)
        tok_b, tid_b = _issue(c, "self-b", 2.0)
        c.cookies.clear()
        assert c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {tok_a}"},
                      json={**_HI, "max_tokens": 50}).status_code == 200
        # Nothing the caller sends selects another token: query, header, path.
        a2 = c.get(f"/v1/token?token_id={tid_a}",
                   headers={"Authorization": f"Bearer {tok_a2}",
                            "x-routeforge-token-id": tid_a}).json()
        b = c.get(f"/v1/token?token_id={tid_a}&application_id=self-a",
                  headers={"Authorization": f"Bearer {tok_b}"}).json()
        a = _self(c, tok_a).json()
        path = c.get(f"/v1/token/{tid_a}", headers={"Authorization": f"Bearer {tok_b}"})
    assert a["token_id"] == tid_a and a["spent_usd"] > 0
    assert a2["token_id"] == tid_a2 and a2["spent_usd"] == 0.0 and a2["max_spend_usd"] == 3.0
    assert b["token_id"] == tid_b and b["application_id"] == "self-b"
    assert b["spent_usd"] == 0.0 and b["max_spend_usd"] == 2.0
    assert path.status_code == 404
    # Never the secret, its hash, or another token's id.
    for body, own_tok in ((a, tok_a), (a2, tok_a2), (b, tok_b)):
        text = str(body)
        assert own_tok not in text and "hash" not in text
        assert "rf_live_" not in text
    assert tid_a not in str(b) and tid_a not in str(a2)


def test_a_scoped_token_reads_exactly_the_spec_fields_and_not_its_scope():
    with conformance_client() as c:
        add_model(c, "slug-a")
        onboard(c, "self-scope")
        _login(c)
        assert c.put("/admin/applications/self-scope/policy",
                     json={"model_aliases": {"memory": "slug-a"}}).status_code == 200
        token, tid = _issue(c, "self-scope", 1.0, workload="arm-cheap-only",
                            allowed_aliases=["memory"])
        uncapped, _ = _issue(c, "self-scope", workload="arm-cheap-only")
        c.cookies.clear()
        # The self-read takes no model or workload: a scoped token needs no header.
        r = _self(c, token)
        free = _self(c, uncapped)
    assert r.status_code == 200 and free.status_code == 200
    body = r.json()
    assert set(body) == _KEYS and set(free.json()) == _KEYS
    assert body["token_id"] == tid
    assert body["max_spend_usd"] == 1.0 and body["remaining_usd"] == 1.0
    # An operator label (e.g. a study arm) is never readable by the holder.
    assert "arm-cheap-only" not in r.text and "arm-cheap-only" not in free.text
    assert "memory" not in r.text


def test_a_token_revoked_behind_a_warm_auth_cache_reads_401():
    """The row re-check, not `_authenticate`, refuses here: the revocation is
    written the way another replica's would look to this one (no local cache
    invalidation), so chat still accepts the token from the cache."""
    from sqlalchemy import update
    from app.apps.db import AUTH_STAMP_OPTION
    from app.apps.models import AppToken
    from app.apps.tokens import hash_token
    with conformance_client() as c:
        onboard(c, "self-warm")
        token, tid = _issue(c, "self-warm", 1.0)
        c.cookies.clear()
        assert _self(c, token).status_code == 200  # warms the auth cache

        async def revoke_elsewhere():
            async with c.app.state.db.session() as s:
                await s.execute(update(AppToken).where(AppToken.id == tid)
                                .values(status="revoked")
                                .execution_options(**{AUTH_STAMP_OPTION: True}))
                await s.commit()
        c.portal.call(revoke_elsewhere)
        h = {"Authorization": f"Bearer {token}"}
        cached = c.app.state.auth_cache.get(hash_token(token))
        mine = c.get("/v1/token", headers=h)
    assert cached is not None, "precondition: the auth cache still holds the token"
    assert mine.status_code == 401
    assert v1_error(mine)["code"] == "invalid_api_key"


def test_a_401_logs_a_reason_and_never_the_token(caplog):
    import json
    import logging
    with conformance_client() as c:
        onboard(c, "self-log")
        c.cookies.clear()
        secret = "rf_live_leaked-looking-secret"
        with caplog.at_level(logging.WARNING, logger="serving.api"):
            assert _self(c, secret).status_code == 401
            assert _self(c, None).status_code == 401
    lines = [json.loads(r.getMessage()) for r in caplog.records
             if "token_self_read_unauthorized" in r.getMessage()]
    assert [ln["reason"] for ln in lines] == ["not_accepted", "missing"]
    assert all(ln["status"] == 401 and ln["request_id"].startswith("req-") for ln in lines)
    assert all(r.levelno == logging.WARNING for r in caplog.records
               if "token_self_read_unauthorized" in r.getMessage())
    assert secret not in caplog.text and "leaked-looking" not in caplog.text


def test_a_service_credential_is_refused_with_403():
    with conformance_client() as c:
        onboard(c, "self-svc")
        _login(c)
        r = c.post("/admin/applications/self-svc/service-credentials", json={"name": "svc"})
        assert r.status_code == 200, r.text
        cred, cred_id = r.json()["credential"], r.json()["id"]
        c.cookies.clear()
        got = c.get("/v1/token", headers={"Authorization": f"Bearer {cred}"})
        _login(c)
        listed = c.get("/admin/applications/self-svc/service-credentials").json()
    assert got.status_code == 403
    err = v1_error(got)
    assert err["code"] == "service_credential_not_a_token"
    assert cred_id not in got.text and "spent_usd" not in got.text
    # Read only: the refused call does not stamp the credential as used.
    assert next(x for x in listed if x["id"] == cred_id)["last_used_at"] is None


# --- not a model request -------------------------------------------------------------------

def test_no_usage_outcome_or_reservation_row_is_written():
    with conformance_client() as c:
        onboard(c, "self-quiet")
        token, tid = _issue(c, "self-quiet", 1.0)
        c.cookies.clear()
        for _ in range(5):
            assert _self(c, token).status_code == 200
        usage = _rows(c, UsageRecord, application_id="self-quiet")
        outcomes = _rows(c, RoutingOutcome, application_id="self-quiet")
        held = _rows(c, CredentialReservation, token_id=tid)
    assert usage == [] and outcomes == [] and held == []


def test_it_takes_no_admission_charge():
    with conformance_client() as c:
        onboard(c, "self-rpm")
        set_policy_direct(c, "self-rpm", max_rpm=1)
        token, _ = _issue(c, "self-rpm", 5.0)
        c.cookies.clear()
        for _ in range(5):
            assert _self(c, token).status_code == 200
        # The one request the app may make this minute is still available.
        r = c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {token}"},
                   json=_HI)
        # ...and the limit is live: the next model request is refused.
        again = c.post("/v1/chat/completions",
                       headers={"Authorization": f"Bearer {token}"}, json=_HI)
    assert r.status_code == 200, r.text
    assert again.status_code == 429
