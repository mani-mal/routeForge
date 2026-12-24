"""Content guard v2 at the HTTP boundary (B131 ceiling + presets, B133
per-category actions): what an OpenAI client sees on /v1/chat/completions.
An unguarded app under ceiling `off` is byte-for-byte the v1 response."""
from __future__ import annotations

import pytest
import yaml

from tests._litellm_fake import CALLS
from tests.conftest import v1_error
from tests.onboarding.harness import conformance_client
from tests.onboarding import test_content_guard_contract as v1
from tests.onboarding.test_content_guard_contract import _msgs, _setup

VIOLENT, RUDE = "violent-term-q", "rude-term-q"
DET = {"rules": [
    {"id": "v", "kind": "keyword", "value": VIOLENT, "category": "violence"},
    {"id": "p", "kind": "keyword", "value": RUDE, "category": "profanity"}]}
PER_CAT = {"mode": "monitor", "deterministic": DET,
           "category_actions": {"violence": "enforce", "profanity": "monitor"}}
PRESETS = {"baseline": {"mode": "monitor", "deterministic": DET},
           # A default preset must satisfy the ceiling (boot lint, M3).
           "strict": {"mode": "enforce", "deterministic": DET}}


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    CALLS.clear()
    v1.install_dual_fake(monkeypatch)


def _overlay(tmp_path, monkeypatch, **policy):
    d = tmp_path / "overlay"
    d.mkdir(exist_ok=True)
    (d / "serving.yaml").write_text(yaml.safe_dump({"policy": policy}))
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(d))


def test_per_category_monitor_serves_and_records_would_block():
    with conformance_client() as c:
        app = _setup(c, "cg2-mon", content_guard=PER_CAT)
        r = app.chat(_msgs(f"why say {RUDE}?"))
    assert r.status_code == 200, r.text
    p = r.json()["policy"]
    assert p["content_guard_mode"] == "monitor"
    assert p["content_guard_verdict"] == "allow"
    assert p["content_guard_would_block"] is True
    assert p["content_guard_source"] == "app_policy"
    step = next(s for s in r.json()["trace"] if s.get("step") == "content_guard")
    assert step["layers"][0]["action"] == "monitor"
    assert step["layers"][0]["category_actions"] == {"profanity": "monitor"}
    assert len(CALLS) == 1
    assert RUDE not in str(step)


def test_enforce_category_blocks():
    with conformance_client() as c:
        app = _setup(c, "cg2-block", content_guard=PER_CAT)
        r = app.chat(_msgs(f"{RUDE} then {VIOLENT}"))
    assert r.status_code == 400, r.text
    err = v1_error(r)
    assert err["code"] == "content_blocked"
    assert sorted(err["content_guard"]["categories"]) == ["profanity", "violence"]
    assert CALLS == []


def test_ceiling_forces_enforce_on_monitor_app(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch, content_guard_required="enforce",
             content_guard_presets=PRESETS, content_guard_default_preset="strict")
    with conformance_client() as c:
        # A stored row (written before the ceiling rose): raised, not refused.
        app = _setup(c, "cg2-ceil", content_guard={"mode": "monitor",
                                                   "deterministic": DET})
        r = app.chat(_msgs(f"say {RUDE}"))
        ok = app.chat(_msgs("What is the capital of France?"))
    assert r.status_code == 400, r.text
    assert v1_error(r)["code"] == "content_blocked"
    p = ok.json()["policy"]
    assert p["content_guard_mode"] == "enforce"
    assert p["content_guard_source"] == "ceiling"
    assert p["content_guard_required"] == "enforce"


def test_unguarded_app_under_ceiling_runs_default_preset(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch, content_guard_required="enforce",
             content_guard_presets=PRESETS, content_guard_default_preset="strict")
    with conformance_client() as c:
        app = _setup(c, "cg2-default")
        blocked = app.chat(_msgs(f"say {VIOLENT}"))
        ok = app.chat(_msgs("What is the capital of France?"))
    assert blocked.status_code == 400, blocked.text
    p = ok.json()["policy"]
    assert p["content_guard_preset"] == "strict"
    assert p["content_guard_mode"] == "enforce"
    assert p["app_policy_version"] != v1.PRE_GUARD_APP_POLICY_VERSION


def test_preset_reference_served(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch, content_guard_presets=PRESETS)
    with conformance_client() as c:
        app = _setup(c, "cg2-preset", content_guard={"preset": "baseline"})
        r = app.chat(_msgs(f"say {VIOLENT}"))
    assert r.status_code == 200, r.text
    p = r.json()["policy"]
    assert p["content_guard_source"] == "guard_preset:baseline"
    assert p["content_guard_would_block"] is True


def test_removed_preset_fails_closed(tmp_path, monkeypatch):
    _overlay(tmp_path, monkeypatch, content_guard_presets=PRESETS)
    with conformance_client() as c:
        app = _setup(c, "cg2-gone", content_guard={"preset": "missing"})
        r = app.chat(_msgs("What is the capital of France?"))
    assert r.status_code == 503, r.text
    assert v1_error(r)["code"] == "content_guard_unavailable"
    assert CALLS == []


def test_unguarded_app_ceiling_off_byte_for_byte(tmp_path, monkeypatch):
    """Ceiling explicitly `off` and presets defined but unused: an unguarded
    app's responses equal the v1 baseline exactly (same check as v1's
    test_unguarded_app_unchanged, which also still runs unchanged)."""
    _overlay(tmp_path, monkeypatch, content_guard_required="off",
             content_guard_presets=PRESETS)
    v1.test_unguarded_app_unchanged()
