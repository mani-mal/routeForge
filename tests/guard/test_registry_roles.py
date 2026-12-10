"""Guard-role onboarded models: stored, looked up, never routed."""
import asyncio
import sqlite3

from fastapi.testclient import TestClient
from sqlalchemy import create_engine

from app.apps import store
from app.apps.db import Database
from app.apps.models import Base
from app.apps.policy import AppPolicyView
from app.apps.registry import ModelRegistry
from app.config.loader import load_settings
from app.main import create_app
from app.policy.feasible import feasible_set
from app.policy.guard.adapters import GUARD_PROTOCOLS
from tests.test_app_policy import _seed_policy, _with_db

S = load_settings()

_GUARD = dict(display_name="Guard", provider="onprem", tier="cheap",
              price_input=0.01, price_output=0.02, endpoint="http://guard/v1",
              api_key_env="GUARD_KEY", enabled=True, role="guard",
              guard_protocol="llama_guard", region="eu",
              prompt_retention="none", accepts_raw_sensitive=True)
_CHAT = dict(display_name="Chat", provider="onprem", tier="cheap",
             price_input=0.1, price_output=0.1, endpoint="http://chat/v1",
             enabled=True)


async def _reg(rows):
    db = Database(url="sqlite+aiosqlite://")
    await db.ensure_ready()
    async with db.session() as s:
        for slug, f in rows.items():
            await store.upsert_onboarded(s, slug, **f)
        await s.commit()
    reg = ModelRegistry(S)
    await reg.refresh(db)
    return reg


def _reg_sync(rows):
    return asyncio.run(_reg(rows))


def test_guard_protocols_constant():
    assert GUARD_PROTOCOLS == (
        "llama_guard", "nemoguard_content_safety", "nemoguard_jailbreak_detect",
        "granite_guardian", "sequence_classifier")


def test_guard_row_excluded_from_effective_pool():
    reg = _reg_sync({"g1": _GUARD, "c1": _CHAT})
    names = {c.name for c in reg.effective_pool()}
    assert "c1" in names and "g1" not in names


def test_guard_row_not_healthy_onprem():
    reg = _reg_sync({"g1": _GUARD})
    assert reg.has_healthy_onprem() is False
    reg = _reg_sync({"g1": _GUARD, "c1": _CHAT})
    assert reg.has_healthy_onprem() is True


def test_guard_row_never_routable_even_if_allowlisted():
    reg = _reg_sync({"g1": _GUARD, "c1": _CHAT})
    view = AppPolicyView(allowed_models=frozenset({"g1", "c1"}))
    fs = feasible_set(S, reg, view, tenant_id="acme")
    assert "g1" not in {c.name for c in fs.eligible}
    assert "c1" in {c.name for c in fs.eligible}


def test_null_role_reads_chat():
    reg = _reg_sync({"c1": _CHAT})
    assert reg._onboarded()["c1"].role == "chat"
    assert reg.guard_model("c1") is None


def test_guard_model_lookup():
    reg = _reg_sync({"g1": _GUARD, "c1": _CHAT,
                     "g2": {**_GUARD, "enabled": False,
                            "guard_protocol": "sequence_classifier"}})
    g = reg.guard_model("g1")
    assert g is not None
    assert (g.slug, g.provider, g.endpoint, g.api_key_env, g.protocol, g.enabled) == (
        "g1", "onprem", "http://guard/v1", "GUARD_KEY", "llama_guard", True)
    assert g.price == reg.price_for("g1")
    assert g.candidate.name == "g1"
    assert (g.candidate.region, g.candidate.prompt_retention,
            g.candidate.accepts_raw_sensitive) == ("eu", "none", "true")
    assert reg.guard_model("c1") is None
    assert reg.guard_model("nope") is None
    # disabled guard rows are returned, with enabled reflecting the row
    g2 = reg.guard_model("g2")
    assert g2 is not None and g2.enabled is False
    assert reg.guard_slugs() == ("g1",)
    assert reg.endpoint_for("g1") == ("http://guard/v1", "GUARD_KEY")
    assert "g1" in reg.known_slugs()


def _run_script(db_path):
    import subprocess
    import sys
    from tests.test_migration_completeness import SCRIPT
    r = subprocess.run([sys.executable, str(SCRIPT)], capture_output=True, text=True,
                       env={"DATABASE_URL": f"sqlite+aiosqlite:///{db_path}",
                            "PATH": "/usr/bin:/bin"}, timeout=120)
    assert r.returncode == 0, r.stdout + r.stderr


_NEW_ALL = [("app_policies", "content_guard"), ("onboarded_models", "role"),
            ("onboarded_models", "guard_protocol"), ("usage_records", "guard_cost_usd")]


def _db_without(path, cols):
    eng = create_engine(f"sqlite:///{path}")
    Base.metadata.create_all(eng)
    eng.dispose()
    con = sqlite3.connect(path)
    for table, col in cols:
        con.execute(f"ALTER TABLE {table} DROP COLUMN {col}")
    con.commit()
    con.close()


def test_migrate_adds_guard_columns(tmp_path):
    path = tmp_path / "old.db"
    _db_without(path, _NEW_ALL)
    _run_script(path)
    con = sqlite3.connect(path)
    for table, col in _NEW_ALL:
        have = {r[1] for r in con.execute(f'PRAGMA table_info("{table}")')}
        assert col in have, (table, col)
    con.close()


def test_health_reports_missing_guard_columns(tmp_path, monkeypatch):
    path = tmp_path / "rf.db"
    # Only the columns boot does not itself read: seeding touches
    # onboarded_models, which then fails before the check can run.
    cols = [("app_policies", "content_guard"), ("usage_records", "guard_cost_usd")]
    _db_without(path, cols)
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{path}")
    with TestClient(create_app()) as c:
        missing = c.get("/health").json()["schema_missing"]
    assert set(missing) == {f"{t}.{col}" for t, col in cols}


def test_v1_models_excludes_guard(tmp_path):
    db_url, restore = _with_db(tmp_path)
    try:
        _seed_policy(db_url, "acme", allowed_models=["local-8b", "g1"])

        async def add_guard():
            db = Database(url=db_url)
            async with db.session() as s:
                await store.upsert_onboarded(s, "g1", **_GUARD)
                await s.commit()
            await db.dispose()
        asyncio.run(add_guard())
        with TestClient(create_app()) as c:
            r = c.get("/v1/models", headers={"Authorization": "Bearer acme-key"})
            assert r.status_code == 200
            ids = {m["id"] for m in r.json()["data"]}
            assert "g1" not in ids and "local-8b" in ids
    finally:
        restore()


def test_backend_guard_path_resolves_only_guard_rows():
    """C1: the backend's guard path resolves a role=guard row; the routed path
    never does, and the guard path never resolves a routable chat row."""
    import pytest

    from app.gateway.backends.litellm_backend import LiteLLMBackend

    reg = _reg_sync({"g1": _GUARD, "c1": _CHAT})
    b = LiteLLMBackend(S, registry=reg)
    model, conn = b._map("g1", guard=True)
    assert model == "openai/g1" and conn["api_base"] == "http://guard/v1"
    with pytest.raises(KeyError):
        b._map("g1")
    with pytest.raises(RuntimeError):
        b._map("c1", guard=True)
