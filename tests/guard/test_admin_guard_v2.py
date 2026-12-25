"""B131/B133 admin surface: preset references and category_actions through
the policy PUT, named refusals, the presets list, the effective block, and
the startup check for a preset removed while referenced."""
import pytest
import yaml
from fastapi.testclient import TestClient

from app.main import create_app

_ADMIN = {"email": "admin@routeforge.local", "password": "changeme"}
_RULE = {"id": "r1", "kind": "keyword", "value": "falcon", "category": "secret"}
_DET = {"rules": [_RULE]}
PRESETS = {"base": {"mode": "monitor", "deterministic": _DET},
           "strict": {"mode": "enforce", "deterministic": _DET,
                      "category_actions": {"secret": "enforce"}}}


def _overlay(tmp_path, monkeypatch, **policy):
    d = tmp_path / "overlay"
    d.mkdir(exist_ok=True)
    (d / "serving.yaml").write_text(yaml.safe_dump({"policy": policy}))
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(d))


def _client(tmp_path, monkeypatch, **policy):
    _overlay(tmp_path, monkeypatch, **policy)
    c = TestClient(create_app())
    assert c.post("/admin/login", json=_ADMIN).status_code == 200
    c.post("/admin/applications", json={"id": "g1", "name": "G1"})
    return c


def _put(c, guard, app="g1"):
    return c.put(f"/admin/applications/{app}/policy", json={"content_guard": guard})


def _detail(r):
    assert r.status_code == 422, r.text
    return r.json()["detail"]


def test_preset_reference_roundtrips(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, content_guard_presets=PRESETS)
    r = _put(c, {"preset": "strict"})
    assert r.status_code == 200, r.text
    eff = r.json()["effective"]
    assert eff["content_guard_mode"] == "enforce"
    assert eff["content_guard_preset"] == "strict"
    assert eff["content_guard_source"] == "guard_preset:strict"
    assert eff["content_guard_required"] == "off"
    assert eff["content_guard_layers"] == ["deterministic"]
    assert r.json()["policy"]["content_guard"] == {"preset": "strict"}


def test_unknown_preset_refused_named(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, content_guard_presets=PRESETS)
    assert _detail(_put(c, {"preset": "nope"})).startswith("CONTENT_GUARD_PRESET_UNKNOWN")


def test_category_actions_roundtrip_and_bad_value_refused(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch)
    g = {"mode": "monitor", "deterministic": _DET,
         "category_actions": {"secret": "enforce"}}
    r = _put(c, g)
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["content_guard_category_actions"] == {"secret": "enforce"}
    bad = {**g, "category_actions": {"secret": "off"}}
    assert _detail(_put(c, bad)).startswith("CONTENT_GUARD_INVALID: bad_category_action")


def test_write_below_ceiling_refused(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, content_guard_required="enforce",
                content_guard_presets=PRESETS, content_guard_default_preset="strict")
    d = _detail(_put(c, {"mode": "monitor", "deterministic": _DET}))
    assert d.startswith("CONTENT_GUARD_BELOW_CEILING")
    d = _detail(_put(c, {"mode": "enforce", "deterministic": _DET,
                         "category_actions": {"secret": "monitor"}}))
    assert d.startswith("CONTENT_GUARD_BELOW_CEILING")
    assert "falcon" not in d
    assert _put(c, {"mode": "enforce", "deterministic": _DET}).status_code == 200
    # A preset below the ceiling is raised, not refused (design D3).
    r = _put(c, {"preset": "base"})
    assert r.status_code == 200, r.text
    assert r.json()["effective"]["content_guard_mode"] == "enforce"


def test_unguarded_app_under_ceiling_shows_default_preset(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, content_guard_required="monitor",
                content_guard_presets=PRESETS, content_guard_default_preset="base")
    eff = c.get("/admin/applications/g1").json()["effective"]
    assert eff["content_guard_mode"] == "monitor"
    assert eff["content_guard_preset"] == "base"
    assert eff["content_guard_source"] == "deployment_default"
    assert eff["content_guard_required"] == "monitor"


def test_presets_list_endpoint(tmp_path, monkeypatch):
    c = _client(tmp_path, monkeypatch, content_guard_required="monitor",
                content_guard_presets=PRESETS, content_guard_default_preset="base")
    r = c.get("/admin/content-guard/presets")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["required"] == "monitor" and body["default_preset"] == "base"
    by = {p["name"]: p for p in body["presets"]}
    assert set(by) == {"base", "strict"}
    assert by["strict"]["mode"] == "enforce"
    assert by["strict"]["layers"] == ["deterministic"]
    assert by["strict"]["category_actions"] == {"secret": "enforce"}
    assert "falcon" not in r.text                     # names only, no rule values


def test_presets_list_needs_admin(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    c = TestClient(create_app())
    assert c.get("/admin/content-guard/presets").status_code in (401, 403)


def test_startup_reports_preset_removed_while_referenced(tmp_path, monkeypatch, caplog):
    import logging
    c = _client(tmp_path, monkeypatch, content_guard_presets=PRESETS)
    assert _put(c, {"preset": "strict"}).status_code == 200
    db = c.app.state.db
    # Same DB, new boot with the preset gone.
    _overlay(tmp_path, monkeypatch, content_guard_presets={"base": PRESETS["base"]})
    app2 = create_app()
    app2.state.db = db
    with caplog.at_level(logging.ERROR, logger="serving.policy"):
        with TestClient(app2) as c2:
            h = c2.get("/health").json()
    assert h["content_guard_presets_missing"] == ["strict"]
    assert any("CONTENT_GUARD_PRESET_MISSING" in r.message and "g1" in r.message
               for r in caplog.records)


def test_health_clean_when_no_refs(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch)
    with TestClient(create_app()) as c:
        assert c.get("/health").json()["content_guard_presets_missing"] == []
