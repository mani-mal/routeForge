"""B15(c): `LangfuseProvisioner` against a fake Langfuse org API."""
import asyncio
import json
import logging

import httpx
import pytest

from app.apps import langfuse_provision as lp
from app.config.schema import LangfuseCfg
from tests._fake_langfuse import ORG_PK, ORG_SK, FakeLangfuse

CREATED = "2026-12-27T10:00:00"


def _run(fake: FakeLangfuse, app_id: str = "acme", created: str = CREATED):
    async def go():
        async with fake.client() as c:
            prov = lp.LangfuseProvisioner(host="http://lf:3000/", org_public=ORG_PK,
                                          org_secret=ORG_SK, client=c)
            return await prov.provision(app_id, created)
    return asyncio.run(go())


def _run_with(handler, **kw):
    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as c:
            prov = lp.LangfuseProvisioner(
                host="http://lf:3000", org_public=kw.get("pk", ORG_PK),
                org_secret=kw.get("sk", ORG_SK), client=c)
            return await prov.provision("acme", CREATED)
    return asyncio.run(go())


def test_creates_project_named_after_app_id_and_mints_a_key():
    fake = FakeLangfuse()
    got = _run(fake)
    assert fake.calls() == [("GET", "/api/public/organizations/projects"),
                            ("POST", "/api/public/projects"),
                            ("POST", f"/api/public/projects/{got.creds.project_id}/apiKeys")]
    proj = fake.projects[got.creds.project_id]
    assert proj["name"] == "acme"
    assert proj["metadata"] == {"routeforge_app": "acme",
                                "routeforge_app_created_at": CREATED}
    assert got.creds.host == "http://lf:3000"
    assert got.creds.secret_key in fake.all_secrets()
    assert got.reused_project is False and got.key_id
    assert fake.keys[got.creds.project_id][0]["note"] == "routeforge:acme"


def test_create_body_sends_required_retention_zero():
    fake = FakeLangfuse()
    _run(fake)
    assert json.loads(fake.requests[1].content)["retention"] == 0


def test_reuses_a_project_left_by_a_half_finished_run():
    fake = FakeLangfuse()
    pid = fake.add_project("acme", {"routeforge_app": "acme",
                                    "routeforge_app_created_at": CREATED})
    got = _run(fake)
    assert got.creds.project_id == pid and got.reused_project is True
    assert ("POST", "/api/public/projects") not in fake.calls()
    assert len(fake.projects) == 1


def test_refuses_a_project_left_by_an_earlier_app_with_the_same_id():
    fake = FakeLangfuse()
    pid = fake.add_project("acme", {"routeforge_app": "acme",
                                    "routeforge_app_created_at": "2025-01-01T00:00:00"})
    with pytest.raises(lp.ProvisionError) as e:
        _run(fake)
    assert pid in str(e.value) and "earlier application" in str(e.value)
    assert fake.keys == {}


def test_older_langfuse_without_list_endpoint_still_creates():
    fake = FakeLangfuse(has_list_endpoint=False)
    got = _run(fake)
    assert got.creds.project_id in fake.projects


def test_duplicate_name_is_a_provision_error():
    fake = FakeLangfuse(has_list_endpoint=False)
    fake.add_project("acme")
    with pytest.raises(lp.ProvisionError, match="HTTP 409"):
        _run(fake)


def test_unlicensed_oss_langfuse_names_the_enterprise_requirement():
    with pytest.raises(lp.ProvisionError, match="Enterprise"):
        _run(FakeLangfuse(licensed=False))


def test_wrong_key_is_a_provision_error():
    fake = FakeLangfuse()
    with pytest.raises(lp.ProvisionError, match="rejected"):
        _run_with(fake.handle, pk="pk-lf-x", sk="sk-lf-wrong")


def test_key_mint_failure_is_an_error_and_leaves_a_reusable_project(caplog):
    caplog.set_level(logging.DEBUG)
    fake = FakeLangfuse(fail_key_mint=True)
    with pytest.raises(lp.ProvisionError, match="HTTP 500"):
        _run(fake)
    assert len(fake.projects) == 1
    fake.fail_key_mint = False
    got = _run(fake)                      # the retry heals it
    assert got.reused_project is True and len(fake.projects) == 1
    assert ORG_SK not in caplog.text
    assert all(s not in caplog.text for s in fake.all_secrets())


@pytest.mark.parametrize("exc", [httpx.ConnectError("refused"), httpx.ReadTimeout("slow")])
def test_unreachable_langfuse_is_a_provision_error(exc):
    def boom(req):
        raise exc
    with pytest.raises(lp.ProvisionError, match="not reachable"):
        _run_with(boom)


def test_secrets_never_appear_in_error_messages():
    with pytest.raises(lp.ProvisionError) as e:
        _run(FakeLangfuse(licensed=False))
    assert ORG_SK not in str(e.value) and ORG_PK not in str(e.value)


def test_oversized_body_is_refused():
    with pytest.raises(lp.ProvisionError, match="oversized"):
        _run_with(lambda req: httpx.Response(
            200, content=b"x" * (lp.MAX_BODY_BYTES + 1)))


def test_long_app_id_is_shortened_deterministically():
    long_id = "a" * 64
    name = lp.project_name_for(long_id)
    assert len(name) <= 60 and name == lp.project_name_for(long_id)
    assert name.startswith("a" * 51 + "-")
    assert lp.project_name_for("acme") == "acme"


def _cfg(**kw) -> LangfuseCfg:
    return LangfuseCfg(enabled=True, host="http://lf:3000", redact_on_export=True, **kw)


def test_not_configured_without_org_keys(monkeypatch):
    monkeypatch.delenv("LANGFUSE_ORG_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("LANGFUSE_ORG_SECRET_KEY", raising=False)
    prov = lp.LangfuseProvisioner.from_settings(_cfg())
    assert prov.is_configured() is False
    assert prov.missing_env() == ["LANGFUSE_ORG_PUBLIC_KEY", "LANGFUSE_ORG_SECRET_KEY"]
    with pytest.raises(lp.ProvisionError, match="not configured"):
        asyncio.run(prov.provision("acme", CREATED))
    monkeypatch.setenv("LANGFUSE_ORG_PUBLIC_KEY", ORG_PK)
    monkeypatch.setenv("LANGFUSE_ORG_SECRET_KEY", ORG_SK)
    assert lp.LangfuseProvisioner.from_settings(_cfg()).is_configured() is True


def test_custom_env_names_are_honoured_and_default_names_ignored(monkeypatch):
    # The default-named vars are set, the custom-named ones are not: unconfigured.
    monkeypatch.setenv("LANGFUSE_ORG_PUBLIC_KEY", ORG_PK)
    monkeypatch.setenv("LANGFUSE_ORG_SECRET_KEY", ORG_SK)
    monkeypatch.delenv("MY_ORG_PK", raising=False)
    monkeypatch.delenv("MY_ORG_SK", raising=False)
    cfg = _cfg(org_public_key_env="MY_ORG_PK", org_secret_key_env="MY_ORG_SK")
    prov = lp.LangfuseProvisioner.from_settings(cfg)
    assert prov.is_configured() is False
    assert prov.missing_env() == ["MY_ORG_PK", "MY_ORG_SK"]
    monkeypatch.setenv("MY_ORG_PK", "pk-custom")
    monkeypatch.setenv("MY_ORG_SK", "sk-custom")
    prov = lp.LangfuseProvisioner.from_settings(cfg)
    assert prov.is_configured() is True
    assert prov._pub == "pk-custom" and prov._sec == "sk-custom"


def test_constructor_has_no_env_fallback(monkeypatch):
    monkeypatch.setenv("LANGFUSE_ORG_PUBLIC_KEY", ORG_PK)
    monkeypatch.setenv("LANGFUSE_ORG_SECRET_KEY", ORG_SK)
    monkeypatch.setenv("LANGFUSE_HOST", "http://lf:3000")
    assert lp.LangfuseProvisioner(host="", org_public=None, org_secret=None
                                  ).is_configured() is False


def test_created_at_tag_is_utc_seconds():
    import datetime as dt
    naive = dt.datetime(2026, 12, 27, 10, 0, 0, 123456)
    aware = dt.datetime(2026, 12, 27, 11, 0, 0, tzinfo=dt.timezone(dt.timedelta(hours=1)))
    assert lp.created_at_tag(naive) == "2026-12-27T10:00:00"
    assert lp.created_at_tag(aware) == "2026-12-27T10:00:00"
