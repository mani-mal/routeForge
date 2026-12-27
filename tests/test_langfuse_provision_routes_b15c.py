"""B15(c): POST /admin/applications/{id}/langfuse/provision, provisioning on app
create, and the /admin/me switch -- all against a fake Langfuse org API.

The switches gate everything: with them off (and the org key set) no request
reaches Langfuse. A failed provision stores nothing, so the app stays on the
shared project and raw capture stays refused (CLAUDE.md rule 2).
"""
import logging

import pytest
from fastapi.testclient import TestClient

from app.apps import langfuse_provision as lp
from app.apps import store
from app.main import create_app
from tests._fake_langfuse import ORG_PK, ORG_SK, FakeLangfuse

_ADMIN = {"email": "admin@routeforge.local", "password": "changeme"}
URL = "/admin/applications/{}/langfuse/provision"


@pytest.fixture
def fake(monkeypatch):
    f = FakeLangfuse()
    monkeypatch.setattr(lp, "provision_http_client", f.client)
    monkeypatch.setenv("LANGFUSE_ORG_PUBLIC_KEY", ORG_PK)
    monkeypatch.setenv("LANGFUSE_ORG_SECRET_KEY", ORG_SK)
    monkeypatch.setenv("ENCRYPTION_KEY", "c" * 64)
    return f


@pytest.fixture
def admin(fake):
    with TestClient(create_app()) as c:
        assert c.post("/admin/login", json=_ADMIN).status_code == 200
        yield c


def _lf(c):
    return c.app.state.settings.serving.observability.langfuse


def _switch(c, monkeypatch, *, projects=True, on_create=False, enabled=True):
    lf = _lf(c)
    monkeypatch.setattr(lf, "enabled", enabled)
    monkeypatch.setattr(lf, "provision_projects", projects)
    monkeypatch.setattr(lf, "provision_on_create", on_create)


def _create(c, app_id="b15c-app"):
    r = c.post("/admin/applications", json={"id": app_id, "name": "Acme Hospital"})
    assert r.status_code == 200, r.text
    return r.json()


# --- the switches gate every Langfuse call --------------------------------

def test_switches_off_create_and_provision_make_no_langfuse_call(admin, fake):
    body = _create(admin)                       # defaults: both switches off
    assert "langfuse_provisioning" not in body
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 409
    assert "provision_projects" in r.json()["detail"]
    assert fake.requests == []
    assert admin.get("/admin/applications/b15c-app/langfuse").json()["secret_set"] is False


def test_on_create_without_provision_projects_makes_no_call(admin, fake, monkeypatch):
    _switch(admin, monkeypatch, projects=False, on_create=True)
    assert "langfuse_provisioning" not in _create(admin)
    assert fake.requests == []


@pytest.mark.parametrize("on_create", [False, True])
def test_langfuse_disabled_makes_no_call(admin, fake, monkeypatch, on_create):
    _switch(admin, monkeypatch, enabled=False, on_create=on_create)
    _create(admin)
    assert admin.post(URL.format("b15c-app")).status_code == 409
    assert fake.requests == []


def test_provision_projects_alone_does_not_provision_on_create(admin, fake, monkeypatch):
    _switch(admin, monkeypatch, projects=True, on_create=False)
    assert "langfuse_provisioning" not in _create(admin)
    assert fake.requests == []


# --- the explicit action ----------------------------------------------------

def test_provision_creates_stores_encrypted_and_never_returns_the_secret(
        admin, fake, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _switch(admin, monkeypatch)
    _create(admin)
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["created"] is True and out["reused_project"] is False
    (pid,) = fake.projects
    assert out["langfuse"]["project_id"] == pid
    assert out["langfuse"]["host"] == _lf(admin).host.rstrip("/")
    assert out["langfuse"]["host_source"] == "app"
    assert out["langfuse"]["secret_set"] is True
    assert out["has_langfuse_keys"] is True
    (secret,) = fake.all_secrets()
    for text in (r.text, admin.get("/admin/applications/b15c-app/langfuse").text, caplog.text):
        assert secret not in text and ORG_SK not in text

    async def stored():
        async with admin.app.state.db.session() as s:
            return (await store.get_application(s, "b15c-app")).langfuse_secret_key_enc
    blob = admin.portal.call(stored)
    assert bytes(blob).startswith(b"gAAAAA")      # Fernet, like manual creds
    assert lp.decrypt_secret(blob) == secret


def test_provision_is_idempotent(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    _create(admin)
    first = admin.post(URL.format("b15c-app")).json()
    n = len(fake.requests)
    again = admin.post(URL.format("b15c-app"))
    assert again.status_code == 200
    assert again.json()["created"] is False
    assert again.json()["langfuse"]["project_id"] == first["langfuse"]["project_id"]
    assert len(fake.requests) == n and len(fake.projects) == 1


def test_operator_entered_credentials_are_never_overwritten(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    _create(admin)
    manual = {"host": "http://own-lf:3000", "public_key": "pk-lf-manual",
              "secret_key": "sk-lf-manual-0123456789", "project_id": "manual-proj"}
    assert admin.put("/admin/applications/b15c-app/langfuse?verify=false",
                     json=manual).status_code == 200
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 200 and r.json()["created"] is False
    got = admin.get("/admin/applications/b15c-app/langfuse").json()
    assert (got["host"], got["public_key"], got["project_id"]) == (
        "http://own-lf:3000", "pk-lf-manual", "manual-proj")
    assert fake.requests == []


def test_partial_credentials_are_409_and_untouched(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    _create(admin)

    async def partial():
        async with admin.app.state.db.session() as s:
            await store.update_application(s, "b15c-app", langfuse_project_id="half")
            await s.commit()
    admin.portal.call(partial)
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 409
    assert admin.get("/admin/applications/b15c-app/langfuse").json()["project_id"] == "half"
    assert fake.requests == []


def test_unknown_app_is_404(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    assert admin.post(URL.format("nope")).status_code == 404
    assert fake.requests == []


def test_requires_admin(fake, monkeypatch):
    with TestClient(create_app()) as c:
        _switch(c, monkeypatch)
        assert c.post(URL.format("b15c-app")).status_code in (401, 403)
    assert fake.requests == []


def test_missing_org_env_is_503_naming_the_vars_and_no_call(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    monkeypatch.delenv("LANGFUSE_ORG_SECRET_KEY")
    _create(admin)
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 503
    assert "LANGFUSE_ORG_SECRET_KEY" in r.json()["detail"]
    assert fake.requests == []


def test_custom_env_var_names_are_honoured_and_defaults_ignored(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    monkeypatch.setattr(_lf(admin), "org_public_key_env", "MY_ORG_PK")
    monkeypatch.setattr(_lf(admin), "org_secret_key_env", "MY_ORG_SK")
    _create(admin)
    # default-named vars are set (fixture), custom ones are not -> refused
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 503 and "MY_ORG_PK" in r.json()["detail"]
    assert fake.requests == []
    monkeypatch.setenv("MY_ORG_PK", ORG_PK)
    monkeypatch.setenv("MY_ORG_SK", ORG_SK)
    monkeypatch.delenv("LANGFUSE_ORG_PUBLIC_KEY")
    monkeypatch.delenv("LANGFUSE_ORG_SECRET_KEY")
    assert admin.post(URL.format("b15c-app")).status_code == 200


def test_failure_stores_nothing_and_full_capture_stays_refused(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    fake.licensed = False
    _create(admin)
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 502
    assert "Enterprise" in r.json()["detail"]
    assert ORG_SK not in r.text
    assert admin.get("/admin/applications/b15c-app/langfuse").json()["secret_set"] is False
    # still on the shared project: raw capture is refused (rule 2, fail closed)
    p = admin.put("/admin/applications/b15c-app/policy",
                  json={"capture_io": "full", "policy_mode": "passthrough"})
    assert p.status_code == 422


def test_provisioned_project_unlocks_full_capture(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    _create(admin)
    assert admin.post(URL.format("b15c-app")).status_code == 200
    p = admin.put("/admin/applications/b15c-app/policy",
                  json={"capture_io": "full", "policy_mode": "passthrough"})
    assert p.status_code == 200, p.text


# --- on create --------------------------------------------------------------

def test_on_create_provisions_when_both_switches_are_on(admin, fake, monkeypatch):
    _switch(admin, monkeypatch, on_create=True)
    body = _create(admin)
    assert body["langfuse_provisioning"]["status"] == "created"
    assert body["application"]["has_langfuse_keys"] is True
    assert "token" in body
    (secret,) = fake.all_secrets()
    assert secret not in str(body)
    # The app's free-text name is never sent to Langfuse
    assert all(b"Acme Hospital" not in (r.content or b"") for r in fake.requests)


def test_on_create_failure_still_creates_the_app_on_the_shared_project(
        admin, fake, monkeypatch):
    _switch(admin, monkeypatch, on_create=True)
    fake.licensed = False
    body = _create(admin)
    assert body["langfuse_provisioning"]["status"] == "failed"
    assert "Enterprise" in body["langfuse_provisioning"]["detail"]
    assert body["application"]["has_langfuse_keys"] is False
    assert admin.get("/admin/applications/b15c-app").status_code == 200


def test_on_create_with_missing_env_reports_failed_without_a_call(admin, fake, monkeypatch):
    _switch(admin, monkeypatch, on_create=True)
    monkeypatch.delenv("LANGFUSE_ORG_PUBLIC_KEY")
    body = _create(admin)
    assert body["langfuse_provisioning"]["status"] == "failed"
    assert "LANGFUSE_ORG_PUBLIC_KEY" in body["langfuse_provisioning"]["detail"]
    assert fake.requests == []


# --- the console's switch ---------------------------------------------------

def test_admin_me_reports_whether_provisioning_is_available(admin, monkeypatch):
    assert admin.get("/admin/me").json()["deployment"]["langfuse_provisioning"] is False
    _switch(admin, monkeypatch)
    assert admin.get("/admin/me").json()["deployment"]["langfuse_provisioning"] is True
    _switch(admin, monkeypatch, enabled=False)
    assert admin.get("/admin/me").json()["deployment"]["langfuse_provisioning"] is False


# --- fix round 1: the credential write is conditional (review I1/M1/M2/M5/M7) --

def test_manual_put_committed_mid_provision_is_never_overwritten(
        admin, fake, monkeypatch, caplog):
    """A manual credential write that commits while Langfuse is minting the key
    wins; the provision reports the abandoned key with a distinct 409."""
    caplog.set_level(logging.DEBUG)
    _switch(admin, monkeypatch)
    _create(admin)

    async def operator_saves_manual_creds():
        async with admin.app.state.db.session() as s:
            await store.update_application(
                s, "b15c-app", langfuse_host="http://own-lf:3000",
                langfuse_public_key="pk-lf-manual", langfuse_project_id="manual-proj",
                langfuse_secret_key_enc=lp.encrypt_secret("sk-lf-manual-0123456789"))
            await s.commit()
    fake.on_key_mint = operator_saves_manual_creds

    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 409
    detail = r.json()["detail"]
    assert detail.startswith("credentials_changed_during_provision")
    (pid,) = fake.projects
    (key,) = fake.keys[pid]
    assert key["id"] in detail and pid in detail
    got = admin.get("/admin/applications/b15c-app/langfuse").json()
    assert (got["host"], got["public_key"], got["project_id"]) == (
        "http://own-lf:3000", "pk-lf-manual", "manual-proj")
    assert key["id"] in caplog.text                       # orphan logged by id
    assert key["secretKey"] not in caplog.text and key["secretKey"] not in r.text


def test_two_provisions_racing_exactly_one_stores_its_key(admin, fake, monkeypatch):
    """Two provisions for one app on different replicas (the in-process lock
    cannot serialise them): the conditional write lets exactly one store its
    key; the other gets the distinct 409 naming its abandoned key."""
    _switch(admin, monkeypatch)
    _create(admin)
    other = {"secret": "sk-lf-other-replica-0123456789"}

    async def other_replica_stores_first():
        async with admin.app.state.db.session() as s:
            ok = await store.set_langfuse_creds_if_empty(
                s, "b15c-app", host="http://lf:3000", project_id="proj-other",
                public_key="pk-lf-other", secret_key_enc=lp.encrypt_secret(other["secret"]))
            await s.commit()
        other["stored"] = ok
    fake.on_key_mint = other_replica_stores_first

    r = admin.post(URL.format("b15c-app"))
    assert other["stored"] is True
    assert r.status_code == 409
    assert r.json()["detail"].startswith("credentials_changed_during_provision")
    got = admin.get("/admin/applications/b15c-app/langfuse").json()
    assert (got["project_id"], got["public_key"]) == ("proj-other", "pk-lf-other")


def test_conditional_write_refuses_any_existing_column(admin):
    _create(admin)

    async def go():
        async with admin.app.state.db.session() as s:
            await store.update_application(s, "b15c-app", langfuse_host="http://h")
            await s.commit()
        async with admin.app.state.db.session() as s:
            ok = await store.set_langfuse_creds_if_empty(
                s, "b15c-app", host="x", project_id="p", public_key="k",
                secret_key_enc=b"e")
            await s.commit()
            return ok
    assert admin.portal.call(go) is False
    got = admin.get("/admin/applications/b15c-app/langfuse").json()
    assert got["project_id"] is None and got["host"] == "http://h"


def test_concurrent_clicks_on_one_replica_create_one_project(admin, fake, monkeypatch):
    """The per-app lock: two simultaneous calls on one process produce one
    project and one key; the second sees the first's credentials (a no-op)."""
    import threading
    _switch(admin, monkeypatch)
    _create(admin)
    results = []

    def click():
        results.append(admin.post(URL.format("b15c-app")))
    threads = [threading.Thread(target=click) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(r.status_code for r in results) == [200, 200]
    assert sorted(r.json()["created"] for r in results) == [False, True]
    assert len(fake.projects) == 1
    assert sum(len(v) for v in fake.keys.values()) == 1


def test_short_app_id_is_a_clear_422_without_a_call(admin, fake, monkeypatch):
    _switch(admin, monkeypatch)
    _create(admin, "ab")
    r = admin.post(URL.format("ab"))
    assert r.status_code == 422
    assert "3-60" in r.json()["detail"]
    assert fake.requests == []


@pytest.mark.parametrize("bad", [b"[]", b'"ok"', b'{"projects": [{"name": "x", '
                                                   b'"metadata": {"routeforge_app": "b15c-app"}}]}'])
def test_malformed_langfuse_body_is_502(admin, fake, monkeypatch, bad):
    import httpx
    _switch(admin, monkeypatch)
    _create(admin)
    monkeypatch.setattr(lp, "provision_http_client", lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, content=bad))))
    r = admin.post(URL.format("b15c-app"))
    assert r.status_code == 502
    assert "unexpected response" in r.json()["detail"]
