"""P3a Task 1: `GET /admin/config-snapshot` -- admin-only, read-only,
content-free and secret-free (spec §4)."""
from __future__ import annotations

import json

from fastapi.testclient import TestClient

from app.apps.probe import ProbeResult
from app.main import create_app
from tests.test_admin_api import _login

FORBIDDEN_KEYS = {"endpoint", "api_key_env", "observability", "pii_exempt_patterns",
                  "content_guard",
                  "recognizers", "langfuse_public_key", "langfuse_secret_key",
                  "langfuse_secret_enc", "public_key", "secret_key"}


def _all_keys(obj) -> set[str]:
    keys: set[str] = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys |= _all_keys(v)
    elif isinstance(obj, list):
        for v in obj:
            keys |= _all_keys(v)
    return keys


def test_snapshot_requires_admin():
    with TestClient(create_app()) as c:
        assert c.get("/admin/config-snapshot").status_code == 401


def test_snapshot_shape_and_versions():
    with TestClient(create_app()) as c:
        _login(c)
        r = c.get("/admin/config-snapshot")
        assert r.status_code == 200
        doc = r.json()
        assert doc["schema"] == "routeforge.config-snapshot/v1"
        assert doc["routing_policy_version"] == c.app.state.settings.routing_policy_version
        assert doc["registry_version"] == c.app.state.registry.registry_version()
        assert set(doc["settings"]) == {"routing", "pricing", "policy", "providers",
                                        "serving_policy"}
        for p in doc["settings"]["providers"].values():
            assert set(p) == {"enabled", "region", "prompt_retention", "accepts_raw_sensitive"}
        slugs = [o["slug"] for o in doc["onboarded"]]
        assert slugs == sorted(slugs) and "local-8b" in slugs   # SP_SEED_TEST_MODELS
        ids = [a["application_id"] for a in doc["apps"]]
        # Seeded apps are acme/hospital/default (app/apps/bootstrap.py::SEED_APPS)
        # -- there is no "demo" application id.
        assert ids == sorted(ids) and "default" in ids
        app = next(a for a in doc["apps"] if a["application_id"] == "default")
        assert "pii_exempt_patterns" not in app["policy"]
        assert "residency" in app["policy"]
        assert set(doc["quality"]) == {"customer", "calibrated", "bounds"}


def test_snapshot_has_no_forbidden_keys_or_secret_values(monkeypatch):
    monkeypatch.setenv("SP_ONPREM_API_KEY", "sk-SEEDED-SECRET-VALUE-123")
    monkeypatch.setenv("LANGFUSE_SECRET_KEY", "lf-SEEDED-SECRET-456")
    with TestClient(create_app()) as c:
        _login(c)
        doc = c.get("/admin/config-snapshot").json()
    assert _all_keys(doc) & FORBIDDEN_KEYS == set()
    text = json.dumps(doc)
    assert "sk-SEEDED-SECRET-VALUE-123" not in text
    assert "lf-SEEDED-SECRET-456" not in text
    assert "http://" not in text and "https://" not in text   # no endpoint URLs


def test_snapshot_includes_disabled_onboarded_rows(monkeypatch):
    # No PATCH route exists for /admin/infra/models/{slug} -- only
    # POST/PUT/DELETE/GET (app/api/admin_routes.py). Disabling a model is a
    # full PUT replace with the existing row's fields and enabled=False,
    # same as tests/test_onboard_api.py::test_put_can_disable_healthy_model.
    # probe_endpoint is monkeypatched so the PUT doesn't attempt a real
    # network call against the seeded test fixture endpoint.
    async def _ok(*a, **k):
        return ProbeResult(True, "ok")

    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", _ok)
    with TestClient(create_app()) as c:
        _login(c)
        before = c.get("/admin/config-snapshot").json()["onboarded"][0]
        slug = before["slug"]
        row = c.get("/admin/infra/models").json()
        row = next(m for m in row if m["slug"] == slug)
        body = {
            "slug": row["slug"], "display_name": row["display_name"],
            "tier": row["tier"], "endpoint": row["endpoint"],
            "api_key_env": row["api_key_env"], "price_input": row["price_input"],
            "price_output": row["price_output"],
            "price_cached_input": row["price_cached_input"],
            "quality": row["quality"], "context_window": row["context_window"],
            "allowed_app_ids": row["allowed_app_ids"], "notes": row["notes"],
            "enabled": False, "region": row["region"],
            "prompt_retention": row["prompt_retention"],
            "accepts_raw_sensitive": row["accepts_raw_sensitive"],
        }
        r = c.put(f"/admin/infra/models/{slug}", json=body)
        assert r.status_code == 200, r.text
        assert r.json()["enabled"] is False
        doc = c.get("/admin/config-snapshot").json()
        row = next(o for o in doc["onboarded"] if o["slug"] == slug)
        assert row["enabled"] is False


def test_snapshot_carries_live_serving_policy(monkeypatch):
    """P3a final fix, Important 1: the four posture values `compile_policy`
    reads travel in the snapshot, with the LIVE (env-overridden) values."""
    monkeypatch.setenv("SP_ALLOW_APP_PASSTHROUGH", "false")
    monkeypatch.setenv("SP_PII_DETECTION", "regex")
    with TestClient(create_app()) as c:
        _login(c)
        doc = c.get("/admin/config-snapshot").json()
        live = c.app.state.settings.serving
    assert doc["settings"]["serving_policy"] == {
        "pii_detection": "regex",
        "allow_app_pii_downgrade": live.allow_app_pii_downgrade,
        "default_policy_mode": live.default_policy_mode,
        "allow_app_passthrough": False,
        # B69: the tool-argument bar's deployment values.
        "tool_args_min_score": live.tool_args_min_score,
        "tool_args_bar_types": list(live.tool_args_bar_types),
        # B122: the risk_min_score ceiling.
        "max_risk_min_score": live.max_risk_min_score,
    }


def test_snapshot_skips_app_deleted_mid_read(monkeypatch):
    """P3a final fix, M3: an app deleted between the list and the per-app
    read is skipped, not a 500."""
    from app.apps import store
    real = store.get_application_with_policy

    async def racy(session, app_id):
        return None if app_id == "default" else await real(session, app_id)

    monkeypatch.setattr(store, "get_application_with_policy", racy)
    with TestClient(create_app()) as c:
        _login(c)
        monkeypatch.setattr("app.apps.snapshot.store.get_application_with_policy", racy)
        r = c.get("/admin/config-snapshot")
    assert r.status_code == 200, r.text
    ids = [a["application_id"] for a in r.json()["apps"]]
    assert "default" not in ids and ids


def test_snapshot_bounds_and_app_floors_round_trip():
    from app.eval.scenario import build_scenario, close_scenario
    import asyncio
    with TestClient(create_app()) as c:
        _login(c)
        c.app.state.quality.set_bounds({("local-8b", "claims"): (0.9, "cal-1"),
                                        ("local-8b", None): (0.7, "cal-0")})
        doc = c.get("/admin/config-snapshot").json()
        base = c.app.state.settings
    assert doc["quality"]["bounds"] == [
        {"model": "local-8b", "workload": None, "lower": 0.7, "set_id": "cal-0"},
        {"model": "local-8b", "workload": "claims", "lower": 0.9, "set_id": "cal-1"}]
    assert all("quality_floors" in a["policy"] and "quality_floor_mode" in a["policy"]
               for a in doc["apps"])

    async def go():
        scn = await build_scenario(doc, base=base)
        try:
            return scn.quality.bounds_map()
        finally:
            await close_scenario(scn)
    assert asyncio.run(go()) == {("local-8b", "claims"): (0.9, "cal-1"),
                                 ("local-8b", None): (0.7, "cal-0")}


def test_policy_dict_omits_content_guard():
    """The guard config carries operator patterns and judge policy text, so
    the content-free snapshot leaves it out, like pii_exempt_patterns."""
    from app.apps.policy import AppPolicyView
    from app.apps.snapshot import policy_dict

    view = AppPolicyView(content_guard={"mode": "enforce", "deterministic": {
        "rules": [{"id": "r", "kind": "keyword", "value": "falcon",
                   "category": "topic"}]}})
    assert "content_guard" not in policy_dict(view)
