"""B143a: workload- and alias-scoped tokens and service credentials (admin API)."""
from __future__ import annotations

import pytest

from tests.onboarding.harness import add_model, onboard
from tests.test_admin_api import _login
from tests.test_outcome_hooks import _client

MEMORY = "svc.memory"
PLANNER = "svc.planner"
APP = "scoped-app"


def _bearer(raw: str) -> dict:
    return {"Authorization": f"Bearer {raw}"}


@pytest.fixture
def c():
    with _client() as client:
        add_model(client, "slug-a")
        add_model(client, "slug-b")
        onboard(client, APP)
        _login(client)
        r = client.put(f"/admin/applications/{APP}/policy", json={
            "model_aliases": {MEMORY: "slug-a", PLANNER: "slug-b"}})
        assert r.status_code == 200, r.text
        yield client


def _mk_cred(c, **body):
    _login(c)
    return c.post(f"/admin/applications/{APP}/service-credentials",
                  json={"name": "svc", **body})


def _scoped_cred(c) -> str:
    r = _mk_cred(c, workload="memory", allowed_aliases=[MEMORY])
    assert r.status_code == 200, r.text
    c.cookies.clear()
    return r.json()["credential"]


def test_credential_create_echoes_and_lists_scope(c):
    r = _mk_cred(c, workload="memory", allowed_aliases=[MEMORY])
    assert r.status_code == 200, r.text
    assert r.json()["workload"] == "memory"
    assert r.json()["allowed_aliases"] == [MEMORY]
    listed = c.get(f"/admin/applications/{APP}/service-credentials").json()
    assert listed[0]["workload"] == "memory"
    assert listed[0]["allowed_aliases"] == [MEMORY]


def test_unscoped_credential_has_null_scope(c):
    r = _mk_cred(c)
    assert r.json()["workload"] is None and r.json()["allowed_aliases"] is None


def test_unknown_alias_is_422(c):
    r = _mk_cred(c, allowed_aliases=["svc.nope"])
    assert r.status_code == 422
    assert "unknown_alias" in r.text


def test_empty_alias_list_is_422(c):
    assert _mk_cred(c, allowed_aliases=[]).status_code == 422


def test_duplicate_and_oversize_alias_lists_are_422(c):
    assert _mk_cred(c, allowed_aliases=[MEMORY, MEMORY]).status_code == 422
    assert _mk_cred(c, allowed_aliases=[f"a{i}" for i in range(33)]).status_code == 422


def test_bad_workload_is_422(c):
    assert _mk_cred(c, workload="Bad Tag!").status_code == 422


def test_admin_token_validation_and_echo(c):
    _login(c)
    url = f"/admin/applications/{APP}/tokens"
    assert c.post(url, json={"workload": "Bad Tag!"}).status_code == 422
    assert c.post(url, json={"allowed_aliases": []}).status_code == 422
    r = c.post(url, json={"allowed_aliases": ["svc.nope"]})
    assert r.status_code == 422 and "unknown_alias" in r.text
    r = c.post(url, json={"workload": "memory", "allowed_aliases": [PLANNER]})
    assert r.status_code == 200
    assert r.json()["workload"] == "memory"
    assert r.json()["allowed_aliases"] == [PLANNER]
    app = c.get(f"/admin/applications/{APP}").json()
    mine = [t for t in app["tokens"] if t["workload"] == "memory"]
    assert mine and mine[0]["allowed_aliases"] == [PLANNER]


def test_admin_unscoped_token_has_null_scope(c):
    _login(c)
    r = c.post(f"/admin/applications/{APP}/tokens", json={})
    assert r.json()["workload"] is None and r.json()["allowed_aliases"] is None


def test_scoped_credential_token_inherits_scope(c):
    svc = _scoped_cred(c)
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc), json={})
    assert r.status_code == 200, r.text
    assert r.json()["workload"] == "memory"
    assert r.json()["allowed_aliases"] == [MEMORY]


def test_scoped_credential_rejects_wider_aliases(c):
    svc = _scoped_cred(c)
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc),
               json={"allowed_aliases": [MEMORY, PLANNER]})
    assert r.status_code == 403 and "scope_widening" in r.text


def test_scoped_credential_rejects_other_workload(c):
    svc = _scoped_cred(c)
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc),
               json={"workload": "planner"})
    assert r.status_code == 403 and "scope_widening" in r.text


def test_scoped_credential_allows_same_workload_and_narrower_aliases(c):
    _login(c)
    r = c.post(f"/admin/applications/{APP}/service-credentials", json={
        "workload": "memory", "allowed_aliases": [MEMORY, PLANNER]})
    svc = r.json()["credential"]
    c.cookies.clear()
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc),
               json={"workload": "memory", "allowed_aliases": [PLANNER]})
    assert r.status_code == 200, r.text
    assert r.json()["allowed_aliases"] == [PLANNER]


def test_alias_only_credential_still_inherits_when_aliases_omitted(c):
    _login(c)
    svc = c.post(f"/admin/applications/{APP}/service-credentials",
                 json={"allowed_aliases": [MEMORY]}).json()["credential"]
    c.cookies.clear()
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc),
               json={"workload": "anything"})
    assert r.status_code == 200
    assert r.json()["allowed_aliases"] == [MEMORY]
    assert r.json()["workload"] == "anything"


def test_unscoped_credential_takes_body_as_given(c):
    _login(c)
    svc = c.post(f"/admin/applications/{APP}/service-credentials",
                 json={}).json()["credential"]
    c.cookies.clear()
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc),
               json={"workload": "planner", "allowed_aliases": [PLANNER]})
    assert r.status_code == 200, r.text
    assert r.json()["workload"] == "planner"
    assert r.json()["allowed_aliases"] == [PLANNER]


def test_service_credential_row_missing_fails_closed(c, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession

    from app.apps.models import ServiceCredential
    svc = _scoped_cred(c)
    orig = AsyncSession.get

    async def _get(self, entity, *a, **k):
        if entity is ServiceCredential:
            return None
        return await orig(self, entity, *a, **k)

    monkeypatch.setattr(AsyncSession, "get", _get)
    r = c.post(f"/admin/applications/{APP}/tokens", headers=_bearer(svc),
               json={"allowed_aliases": [MEMORY, PLANNER]})
    assert r.status_code == 403, r.text
