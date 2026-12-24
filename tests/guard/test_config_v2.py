"""Content guard v2 config (B131 presets + ceiling raise, B133 per-category
actions): the pure parser and helpers in app/policy/guard/config.py."""
import pytest

from app.policy.guard.config import (
    GuardConfigError,
    parse_guard_config,
    raise_guard_to,
    resolve_guard_preset,
)

RULES = {"rules": [{"id": "r1", "kind": "keyword", "value": "x", "category": "c"}]}


def _cfg(**kw):
    c = {"mode": "monitor", "deterministic": RULES}
    c.update(kw)
    return c


def _reason(raw):
    with pytest.raises(GuardConfigError) as e:
        parse_guard_config(raw)
    return e.value.reason


# --- B133 category_actions ---------------------------------------------------

def test_v1_config_has_no_category_actions():
    cfg = parse_guard_config(_cfg())
    assert cfg.category_actions == ()
    assert cfg.action_for(["c"]) == "monitor"


def test_category_actions_parse_sorted_and_hashable():
    cfg = parse_guard_config(_cfg(category_actions={"violence": "enforce",
                                                    "profanity": "monitor"}))
    assert cfg.category_actions == (("profanity", "monitor"), ("violence", "enforce"))
    hash(cfg)


@pytest.mark.parametrize("bad", [
    {"violence": "off"}, {"violence": "block"}, {"violence": None},
    {"": "enforce"}, {"x" * 65: "enforce"}, ["violence"], "enforce",
    {i: "enforce" for i in range(1)},
])
def test_bad_category_actions_refused(bad):
    assert _reason(_cfg(category_actions=bad)) in ("bad_category_action", "bad_shape")


def test_too_many_category_actions_refused():
    many = {f"c{i}": "enforce" for i in range(65)}
    assert _reason(_cfg(category_actions=many)) == "too_many_categories"


def test_action_for_unlisted_uses_mode_and_strictest_wins():
    cfg = parse_guard_config(_cfg(mode="enforce",
                                  category_actions={"profanity": "monitor"}))
    assert cfg.action_for(["profanity"]) == "monitor"
    assert cfg.action_for(["other"]) == "enforce"
    assert cfg.action_for(["profanity", "other"]) == "enforce"
    assert cfg.action_for([]) == "enforce"


def test_action_for_monitor_mode_with_enforce_category():
    cfg = parse_guard_config(_cfg(category_actions={"violence": "enforce"}))
    assert cfg.action_for(["violence"]) == "enforce"
    assert cfg.action_for(["profanity"]) == "monitor"
    assert cfg.action_for(["profanity", "violence"]) == "enforce"


def test_fails_closed_when_any_enforce_obligation():
    assert parse_guard_config(_cfg(mode="enforce")).fails_closed
    assert not parse_guard_config(_cfg(mode="monitor")).fails_closed
    assert parse_guard_config(_cfg(category_actions={"v": "enforce"})).fails_closed
    assert not parse_guard_config(_cfg(category_actions={"v": "monitor"})).fails_closed
    # off is off, whatever the map says (D13).
    assert not parse_guard_config(_cfg(mode="off",
                                       category_actions={"v": "enforce"})).fails_closed


# --- B131 presets ------------------------------------------------------------

PRESETS = {"base": {"mode": "enforce", "deterministic": RULES,
                    "category_actions": {"c": "monitor"}}}


def test_no_preset_key_passes_through_unchanged():
    raw = _cfg()
    assert resolve_guard_preset(raw, PRESETS) == (raw, None)
    assert resolve_guard_preset(None, PRESETS) == (None, None)


def test_preset_ref_alone_is_the_preset():
    merged, name = resolve_guard_preset({"preset": "base"}, PRESETS)
    assert name == "base" and merged == PRESETS["base"]
    assert "preset" not in merged


def test_app_keys_override_preset_shallowly():
    merged, _ = resolve_guard_preset(
        {"preset": "base", "mode": "monitor", "category_actions": {"v": "enforce"}},
        PRESETS)
    assert merged["mode"] == "monitor"
    assert merged["category_actions"] == {"v": "enforce"}   # replaced whole
    assert merged["deterministic"] == RULES


def test_unknown_preset_refused():
    with pytest.raises(GuardConfigError) as e:
        resolve_guard_preset({"preset": "nope"}, PRESETS)
    assert e.value.reason == "unknown_preset"


@pytest.mark.parametrize("bad", [None, 3, "", "Bad Name", ["base"]])
def test_bad_preset_name_refused(bad):
    with pytest.raises(GuardConfigError) as e:
        resolve_guard_preset({"preset": bad}, PRESETS)
    assert e.value.reason == "bad_preset"


def test_preset_key_is_not_a_parser_key():
    # A preset body may not itself name a preset (no nesting): the parser
    # never accepts `preset`.
    assert _reason({"preset": "base", "mode": "enforce", "deterministic": RULES}) \
        == "bad_shape"


def test_presets_not_a_mapping_means_unknown():
    with pytest.raises(GuardConfigError) as e:
        resolve_guard_preset({"preset": "base"}, None)
    assert e.value.reason == "unknown_preset"


# --- ceiling raise -------------------------------------------------------------

def test_raise_to_off_is_identity():
    cfg = parse_guard_config(_cfg(category_actions={"v": "monitor"}))
    assert raise_guard_to(cfg, "off") is cfg


def test_raise_to_enforce_raises_mode_and_every_category():
    cfg = parse_guard_config(_cfg(category_actions={"v": "monitor"}))
    up = raise_guard_to(cfg, "enforce")
    assert up.mode == "enforce"
    assert up.category_actions == (("v", "enforce"),)
    assert up.action_for(["v"]) == "enforce"


def test_raise_to_monitor_never_lowers():
    cfg = parse_guard_config(_cfg(mode="enforce", category_actions={"v": "monitor"}))
    up = raise_guard_to(cfg, "monitor")
    assert up.mode == "enforce" and up.category_actions == (("v", "monitor"),)
    off = parse_guard_config(_cfg(mode="off"))
    assert raise_guard_to(off, "monitor").mode == "monitor"
