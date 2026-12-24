import pytest

from app.models import GuardLayerResult, GuardRecord
from app.policy.guard.config import (
    GuardConfigError,
    canonical_json,
    parse_guard_config,
    screen_guard_regexes,
)


def _rule(**kw):
    r = {"id": "r1", "kind": "keyword", "value": "x", "category": "c"}
    r.update(kw)
    return r


def _cfg(**kw):
    c = {"mode": "enforce", "deterministic": {"rules": [_rule()]}}
    c.update(kw)
    return c


def _reason(raw):
    with pytest.raises(GuardConfigError) as e:
        parse_guard_config(raw)
    return e.value.reason


def test_none_is_none():
    assert parse_guard_config(None) is None


def test_minimal_enforce_with_one_rule_parses():
    cfg = parse_guard_config(_cfg())
    assert cfg.mode == "enforce" and cfg.has_layers
    assert cfg.rules[0].kind == "keyword"
    assert cfg.rules[0].pattern.search("an X here")
    hash(cfg)


def test_keyword_is_literal_case_insensitive():
    cfg = parse_guard_config(_cfg(deterministic={"rules": [_rule(value="a.b")]}))
    p = cfg.rules[0].pattern
    assert p.search("A.B") and not p.search("axb")


def test_mode_off_needs_no_layers():
    assert parse_guard_config({"mode": "off"}).mode == "off"
    assert parse_guard_config(_cfg(mode="off")).mode == "off"


def test_monitor_without_layers_rejected():
    assert _reason({"mode": "monitor"}) == "no_layers"
    assert _reason({"mode": "enforce", "deterministic": {"rules": []}}) == "no_layers"


def _judge(**kw):
    j = {"model": "m", "policy": "p"}
    j.update(kw)
    return {"mode": "enforce", "judge": j}


@pytest.mark.parametrize(
    "raw,reason",
    [
        (_cfg(mode="bogus"), "bad_mode"),
        ({"deterministic": {"rules": [_rule()]}}, "bad_mode"),
        (_cfg(deterministic={"rules": [_rule(id=f"r{i}") for i in range(51)]}), "too_many_rules"),
        (_cfg(deterministic={"rules": [_rule(value="a" * 201)]}), "rule_value_too_long"),
        (_cfg(deterministic={"rules": [_rule(value="a" * 200, id=f"r{i}") for i in range(50)]}), None),
        (_cfg(deterministic={"rules": [_rule(id="Bad Id")]}), "bad_slug"),
        (_cfg(deterministic={"rules": [_rule(category="a" * 65)]}), "bad_slug"),
        (_cfg(deterministic={"rules": [_rule(kind="regex", value="(")]}), "bad_regex"),
        (_cfg(deterministic={"rules": [_rule(id="a\n")]}), "bad_slug"),
        (_cfg(deterministic={"rules": [_rule(category="a\n")]}), "bad_slug"),
        (_judge(categories=["a\n"]), "bad_slug"),
        (_cfg(deterministic={"rules": [_rule(), _rule()]}), "duplicate_rule_id"),
        (_judge(policy="   "), "bad_shape"),
        (_judge(model=" "), "bad_shape"),
        ({"mode": "enforce", "classifier": {"model": "  "}}, "bad_shape"),
        (_cfg(deterministic=[_rule()]), "bad_shape"),
        ({"mode": "enforce", "classifier": "m"}, "bad_shape"),
        ({"mode": "enforce", "judge": ["m"]}, "bad_shape"),
        (_judge(policy="p" * 4001), "policy_too_long"),
        (_judge(categories=[f"c{i}" for i in range(33)]), "too_many_categories"),
        (_judge(categories=["Not Slug"]), "bad_slug"),
        (
            {"mode": "enforce", "classifier": {"model": "m", "block_categories": ["S"] * 65}},
            "too_many_categories",
        ),
        ({"mode": "enforce", "classifier": {"model": "m", "min_score": 1.5}}, "bad_min_score"),
        ({"mode": "enforce", "classifier": {"model": "m", "min_score": -0.1}}, "bad_min_score"),
        ({"mode": "enforce", "classifier": {"model": "m", "min_score": "x"}}, "bad_min_score"),
        ({"mode": "enforce", "classifier": {"model": "m", "block_categories": [1]}}, "bad_shape"),
        ("nope", "bad_shape"),
        (_cfg(scan="sometimes"), "bad_shape"),
    ],
)
def test_limits(raw, reason):
    if reason is None:
        assert parse_guard_config(raw) is not None
    else:
        assert _reason(raw) == reason


def test_invalid_regex_rejected():
    assert _reason(_cfg(deterministic={"rules": [_rule(kind="regex", value="[a-")]})) == "bad_regex"


def test_regex_rule_compiled_as_given():
    cfg = parse_guard_config(
        _cfg(deterministic={"rules": [_rule(kind="regex", value="(?i)ignore (all )?previous")]})
    )
    assert cfg.rules[0].pattern.search("IGNORE all Previous")


def test_defaults():
    cfg = parse_guard_config({"mode": "enforce", "classifier": {"model": "m"}})
    assert cfg.scan == "all" and cfg.on_oversize == "block"
    assert cfg.classifier.min_score == 0.5 and cfg.classifier.block_categories == ()
    assert cfg.judge is None and cfg.rules == ()


def test_judge_categories_tuple():
    cfg = parse_guard_config(_judge(categories=["a", "b"]))
    assert cfg.judge.categories == ("a", "b")
    assert parse_guard_config(_judge()).judge.categories == ()


def test_unknown_top_level_key_rejected():
    assert _reason(_cfg(extra=1)) == "bad_shape"


def test_error_does_not_leak_value():
    secret = "SECRET-PATTERN-("
    with pytest.raises(GuardConfigError) as e:
        parse_guard_config(_cfg(deterministic={"rules": [_rule(kind="regex", value=secret)]}))
    assert secret not in str(e.value) and secret not in repr(e.value.args)


def test_canonical_json_is_key_order_independent():
    assert canonical_json({"b": 1, "a": 2}) == canonical_json({"a": 2, "b": 1})


def test_guard_record_has_no_text_fields():
    assert set(GuardRecord.model_fields) == {
        "step", "mode", "verdict", "would_block", "partial", "layers", "latency_ms", "cost_usd",
    }
    assert set(GuardLayerResult.model_fields) == {
        "layer", "model", "outcome", "categories", "rule_ids", "score", "error",
        "latency_ms", "cost_usd",
        # B133: an action enum and category code -> action enum; no text.
        "action", "category_actions",
    }


# --- ReDoS screen: write path only, split from parsing ------------------------

def test_parse_does_not_screen_slow_regex():
    """Parsing is static (no clock): a catastrophic pattern parses; the timed
    screen is a separate, write-time step."""
    cfg = parse_guard_config(_cfg(deterministic={"rules": [_rule(kind="regex", value="(a+)+$")]}))
    assert cfg.rules[0].kind == "regex"


def test_screen_rejects_slow_regex():
    cfg = parse_guard_config(_cfg(deterministic={"rules": [_rule(kind="regex", value="(a+)+$")]}))
    with pytest.raises(GuardConfigError) as e:
        screen_guard_regexes(cfg)
    assert e.value.reason == "regex_too_slow"
    assert "(a+)+$" not in str(e.value)


def test_screen_passes_benign_and_keyword_rules():
    cfg = parse_guard_config(_cfg(deterministic={"rules": [
        _rule(id="k", value="(a+)+$"),                        # keyword: escaped literal
        _rule(id="r", kind="regex", value="(?i)ignore (all )?previous")]}))
    screen_guard_regexes(cfg)                                 # no raise


# --- memoised parsing ---------------------------------------------------------

def test_parse_is_memoised_by_canonical_json(monkeypatch):
    import app.policy.guard.config as gc

    calls = []
    real = gc._parse_uncached
    monkeypatch.setattr(gc, "_parse_uncached", lambda raw: calls.append(1) or real(raw))
    raw = _cfg(deterministic={"rules": [_rule(id="memo-ok", value="memo ok")]})
    a = parse_guard_config(raw)
    b = parse_guard_config(dict(reversed(list(raw.items()))))    # same canonical JSON
    assert a is b
    assert len(calls) == 1


def test_parse_error_is_memoised_too(monkeypatch):
    import app.policy.guard.config as gc

    calls = []
    real = gc._parse_uncached
    monkeypatch.setattr(gc, "_parse_uncached", lambda raw: calls.append(1) or real(raw))
    raw = {"mode": "enforce", "deterministic": {"rules": [_rule(id="memo-bad", kind="regex", value="(")]}}
    assert _reason(raw) == "bad_regex"
    assert _reason(raw) == "bad_regex"
    assert len(calls) == 1


def test_parse_cache_is_bounded():
    import app.policy.guard.config as gc

    for i in range(gc._PARSE_CACHE_MAX + 20):
        parse_guard_config(_cfg(deterministic={"rules": [_rule(id=f"b{i}")]}))
    assert len(gc._PARSE_CACHE) <= gc._PARSE_CACHE_MAX


def test_canonical_json_total_never_raises():
    assert isinstance(canonical_json({"a": {1, 2}}, total=True), str)
    assert isinstance(canonical_json({1: "a", "b": 2}, total=True), str)


def test_check_output_defaults_false():
    assert parse_guard_config(_cfg()).check_output is False


@pytest.mark.parametrize("val", [True, False])
def test_check_output_bool_parses(val):
    assert parse_guard_config(_cfg(check_output=val)).check_output is val


@pytest.mark.parametrize("val", ["yes", 1, None, "true", []])
def test_check_output_non_bool_bad_shape(val):
    assert _reason(_cfg(check_output=val)) == "bad_shape"


def test_guard_record_step_literal():
    assert GuardRecord(mode="monitor", verdict="allow").step == "content_guard"
    r = GuardRecord(step="content_guard_output", mode="monitor", verdict="allow")
    assert r.step == "content_guard_output"
    with pytest.raises(Exception):
        GuardRecord(step="other", mode="monitor", verdict="allow")


def test_output_capable_protocols_constant():
    from app.policy.guard.adapters import OUTPUT_CAPABLE_PROTOCOLS
    assert OUTPUT_CAPABLE_PROTOCOLS == ("llama_guard", "nemoguard_content_safety",
                                        "granite_guardian")
