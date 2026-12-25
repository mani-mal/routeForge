"""B131 boot lint: the guard ceiling, the shared presets and the default preset
(serving.yaml `policy:`). Every violation is a named boot failure."""
import pytest

from app.config.lint import lint_settings
from app.config.loader import load_settings
from tests.test_config_lint import _config_copy

RULES = {"rules": [{"id": "r1", "kind": "keyword", "value": "x", "category": "c"}]}
GOOD = {"mode": "enforce", "deterministic": RULES}


def _errs(tmp_path, **policy):
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r["policy"].update(policy)})
    return lint_settings(load_settings(d))


def test_shipped_defaults_are_off_and_empty():
    s = load_settings()
    assert s.serving.content_guard_required == "off"
    assert s.serving.content_guard_presets == {}
    assert s.serving.content_guard_default_preset is None


def test_valid_ceiling_and_presets_lint_clean(tmp_path):
    assert _errs(tmp_path, content_guard_required="enforce",
                 content_guard_presets={"base": GOOD},
                 content_guard_default_preset="base") == []


@pytest.mark.parametrize("bad", [False, True, "Enforce", "block", 1, ""])
def test_bad_ceiling_is_named(tmp_path, bad):
    errs = _errs(tmp_path, content_guard_required=bad)
    assert any(e.startswith("CONTENT_GUARD_REQUIRED_INVALID") for e in errs), errs


def test_unquoted_off_hint(tmp_path):
    errs = _errs(tmp_path, content_guard_required=False)
    assert any("quote" in e for e in errs), errs


def test_env_override_of_ceiling(monkeypatch):
    monkeypatch.setenv("SP_CONTENT_GUARD_REQUIRED", "monitor")
    assert load_settings().serving.content_guard_required == "monitor"


@pytest.mark.parametrize("ceiling", ["monitor", "enforce"])
def test_ceiling_needs_default_preset(tmp_path, ceiling):
    errs = _errs(tmp_path, content_guard_required=ceiling,
                 content_guard_presets={"base": GOOD})
    assert any(e.startswith("CONTENT_GUARD_CEILING_NEEDS_DEFAULT_PRESET")
               for e in errs), errs


def test_default_preset_must_exist(tmp_path):
    errs = _errs(tmp_path, content_guard_presets={"base": GOOD},
                 content_guard_default_preset="nope")
    assert any(e.startswith("CONTENT_GUARD_DEFAULT_PRESET_UNKNOWN") for e in errs), errs


@pytest.mark.parametrize("preset,reason", [
    ({"mode": "enforce"}, "no_layers"),
    ({"mode": "nope", "deterministic": RULES}, "bad_mode"),
    ({"preset": "other", **GOOD}, "bad_shape"),
    ({**GOOD, "category_actions": {"c": "off"}}, "bad_category_action"),
    ({"mode": "enforce", "deterministic": {"rules": [
        {"id": "r1", "kind": "regex", "value": "(a+)+$", "category": "c"}]}},
     "regex_too_slow"),
])
def test_invalid_preset_named_with_reason(tmp_path, preset, reason):
    errs = _errs(tmp_path, content_guard_presets={"base": preset})
    hit = [e for e in errs if e.startswith("CONTENT_GUARD_PRESET_INVALID")]
    assert hit and "base" in hit[0] and reason in hit[0], errs


def test_bad_preset_name_and_shape(tmp_path):
    errs = _errs(tmp_path / "a", content_guard_presets={"Bad Name": GOOD})
    assert any(e.startswith("CONTENT_GUARD_PRESET_INVALID") for e in errs), errs
    errs = _errs(tmp_path / "b", content_guard_presets=["base"])
    assert any(e.startswith("CONTENT_GUARD_PRESET_INVALID") for e in errs), errs


def test_preset_rule_value_never_in_message(tmp_path):
    secret = "zz-secret-term"
    errs = _errs(tmp_path, content_guard_presets={"base": {
        "mode": "enforce", "deterministic": {"rules": [
            {"id": "r1", "kind": "regex", "value": secret + "(", "category": "c"}]}}})
    assert errs and not any(secret in e for e in errs)


@pytest.mark.parametrize("key", ["content_guard_required", "content_guard_presets",
                                 "content_guard_default_preset"])
def test_new_keys_flattened(tmp_path, caplog, key):
    import logging
    d = _config_copy(tmp_path, {"serving.yaml": lambda r: r.update({key: "x"})})
    with caplog.at_level(logging.WARNING, logger="app.config.lint"):
        errs = lint_settings(load_settings(d))
    assert errs == []
    assert any("UNKNOWN_CONFIG_KEY" in r.message and key in r.message
               for r in caplog.records)


def test_default_preset_below_ceiling_fails_boot(tmp_path):
    errs = _errs(tmp_path, content_guard_required="enforce",
                 content_guard_presets={"mon": {"mode": "monitor", "deterministic": RULES}},
                 content_guard_default_preset="mon")
    assert any(e.startswith("CONTENT_GUARD_DEFAULT_PRESET_BELOW_CEILING") for e in errs), errs


def test_default_preset_without_layers_fails_boot(tmp_path):
    errs = _errs(tmp_path, content_guard_required="monitor",
                 content_guard_presets={"none": {"mode": "off"}},
                 content_guard_default_preset="none")
    assert any(e.startswith("CONTENT_GUARD_DEFAULT_PRESET_NO_LAYERS") for e in errs), errs
    assert any(e.startswith("CONTENT_GUARD_DEFAULT_PRESET_BELOW_CEILING") for e in errs)


def test_preset_declaring_reserved_judge_category_fails_boot(tmp_path):
    errs = _errs(tmp_path, content_guard_presets={"j": {
        "mode": "enforce", "judge": {"model": "m", "policy": "p",
                                     "categories": ["policy"]}}})
    assert any(e.startswith("CONTENT_GUARD_PRESET_INVALID") and "reserved_category" in e
               for e in errs), errs
