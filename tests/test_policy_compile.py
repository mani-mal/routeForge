"""The compiler is a pure function: no DB, no clock, no request."""
import pytest

from app.config.loader import load_settings
from app.apps.policy import AppPolicyView
from app.policy.compile import (UNIMPLEMENTED, PolicyViolation, apply_signals,
                                compile_policy, validate_effective)

S = load_settings()


def _rule(residency: str, risk_class: str, require_verification: bool,
          sensitivity: str):
    return type("R", (), {"residency": residency, "risk_class": risk_class,
                          "require_verification": require_verification,
                          "sensitivity": sensitivity})()


def test_preset_enforced_maps_to_redact_both_sides():
    eff = compile_policy(AppPolicyView(residency="any", policy_mode="enforced"), S)
    assert eff.protection.model_input == "redact"
    assert eff.protection.client_output == "redact"
    assert eff.protection.sources["model_input"] == "preset:enforced"


def test_preset_passthrough_maps_to_raw_both_sides_and_no_detection():
    eff = compile_policy(AppPolicyView(residency="any", policy_mode="passthrough"), S)
    assert eff.protection.model_input == "raw"
    assert eff.protection.client_output == "raw"
    # pii_detection unset under passthrough resolves to off -- today's behavior
    assert eff.protection.detection == "off"


def test_explicit_axis_beats_preset():
    eff = compile_policy(
        AppPolicyView(residency="any", policy_mode="passthrough",
              model_input="raw", client_output="redact"), S)
    assert eff.protection.client_output == "redact"
    assert eff.protection.sources["client_output"] == "app_policy"


def test_ceiling_beats_explicit_axis():
    locked = S.model_copy(update={"serving": S.serving.model_copy(
        update={"allow_app_passthrough": False})})
    eff = compile_policy(
        AppPolicyView(residency="any", model_input="raw", client_output="raw"), locked)
    assert eff.protection.model_input == "redact"
    assert eff.protection.client_output == "redact"
    assert eff.protection.sources["model_input"] == "ceiling"


def test_placement_never_changed_by_a_protection_axis():
    base = compile_policy(AppPolicyView(residency="onprem_only"), S)
    # policy_mode is in the sweep deliberately: it is the axis the design says
    # silently loosened placement (choosing passthrough disabled the detector,
    # so a detected SSN stopped forcing onprem_only -- counterexample CE-3).
    for axis, values in (("model_input", ("raw", "redact")),
                         ("client_output", ("raw", "redact")),
                         ("policy_mode", ("enforced", "passthrough")),
                         ("content_integrity", ("exact", "transformations_allowed")),
                         ("pii_detection", ("off", "regex", "presidio")),
                         ("capture_io", ("off", "redacted", "full"))):
        for value in values:
            eff = compile_policy(
                AppPolicyView(residency="onprem_only", **{axis: value}), S)
            assert eff.placement == base.placement, (axis, value)


def test_apply_signals_is_raise_only():
    eff = compile_policy(AppPolicyView(residency="onprem_only"), S)
    # a rule that would *loosen* placement must be ignored
    loosening = _rule("any", "low", False, "public")
    assert apply_signals(eff, ("PERSON",), loosening).placement.residency == "onprem_only"


def test_apply_signals_records_the_rule_that_fired():
    eff = compile_policy(AppPolicyView(residency="any"), S)
    tightening = _rule("onprem_only", "high", True, "restricted")
    out = apply_signals(eff, ("US_SSN",), tightening)
    assert out.placement.residency == "onprem_only"
    assert "rule:restricted" in out.placement.sources
    assert out.require_verification is True


def test_escalation_switch_off_blocks_tightening_but_keeps_the_floor():
    eff = compile_policy(
        AppPolicyView(residency="private_cloud_ok",
              escalate_residency_on_detection=False), S)
    tightening = _rule("onprem_only", "high", True, "restricted")
    out = apply_signals(eff, ("US_SSN",), tightening)
    assert out.placement.residency == "private_cloud_ok"   # not raised
    assert out.require_verification is True                 # verification still applies


def test_compiler_is_deterministic_and_frozen():
    a = compile_policy(AppPolicyView(residency="any"), S)
    b = compile_policy(AppPolicyView(residency="any"), S)
    assert a == b
    with pytest.raises(Exception):
        a.protection.model_input = "raw"   # frozen dataclass


# --- requirements from the brief that its snippets did not pin down ----------

def test_no_app_policy_compiles_to_the_deployment_default():
    eff = compile_policy(None, S)
    assert eff.placement.residency == "any"
    assert eff.protection.model_input == "redact"      # default_policy_mode: enforced
    assert eff.escalate_residency_on_detection is True


def test_pii_downgrade_ceiling_restores_the_deployment_default():
    locked = S.model_copy(update={"serving": S.serving.model_copy(
        update={"allow_app_pii_downgrade": False})})
    eff = compile_policy(AppPolicyView(residency="any", pii_detection="off"), locked)
    assert eff.protection.detection == locked.serving.pii_detection
    assert eff.protection.sources["detection"] == "ceiling"


def test_content_integrity_defaults_to_transformations_allowed():
    assert compile_policy(AppPolicyView(residency="any"), S) \
        .protection.content_integrity == "transformations_allowed"
    assert compile_policy(AppPolicyView(residency="any", content_integrity="exact"), S) \
        .protection.content_integrity == "exact"


def test_unimplemented_axis_value_fails_closed():
    eff = compile_policy(AppPolicyView(residency="any", model_input="tokenize",
                               client_output="authorized_rehydrate"), S)
    assert eff.protection.model_input == "redact"
    assert eff.protection.client_output == "redact"
    assert eff.protection.sources["model_input"] == "ceiling"


def test_apply_signals_with_no_detections_is_the_identity():
    eff = compile_policy(AppPolicyView(residency="any"), S)
    assert apply_signals(eff, (), _rule("onprem_only", "high", True, "restricted")) is eff


# --- fail-closed on garbage, and the evidence that survives it ---------------

#: (constructor kwarg, compiled axis name, the SAFE value a garbage string
#: must compile to). One row per axis the compiler resolves.
_GARBAGE_AXES = [
    ("residency", "residency", "onprem_only"),
    ("policy_mode", "policy_mode", "enforced"),
    ("model_input", "model_input", "redact"),
    ("client_output", "client_output", "redact"),
    ("pii_detection", "detection", "presidio"),
    ("capture_io", "telemetry_io", "off"),
    ("content_integrity", "content_integrity", "exact"),
    ("stream_mode", "stream_mode", "off"),
]


@pytest.mark.parametrize("kwarg,axis,safe", _GARBAGE_AXES)
def test_every_axis_fed_garbage_compiles_to_the_safe_value(kwarg, axis, safe):
    """A malformed stored value must DENY, never raise. A KeyError here is a
    500 on the request path where a denial was required (CLAUDE.md rule 5)."""
    kw = {"residency": "any"}
    kw[kwarg] = "bogus-not-a-real-value"
    eff = compile_policy(AppPolicyView(**kw), S)         # must not raise
    got = (eff.placement.residency if axis == "residency"
           else getattr(eff.protection, axis, None))
    if axis == "policy_mode":
        # policy_mode has no compiled field of its own; it shows up as the
        # preset both protection sides fall back to.
        assert eff.protection.model_input == "redact"
        assert eff.protection.client_output == "redact"
    else:
        assert got == safe


@pytest.mark.parametrize("kwarg,axis,safe", _GARBAGE_AXES)
def test_a_rejected_value_is_preserved_for_validation(kwarg, axis, safe):
    """Failing closed must not erase WHAT was rejected: `capture_io="sometimes"`
    and `capture_io="off"` both compile to telemetry_io "off", so without this
    a typo is indistinguishable from a deliberate setting and the admin API
    can only answer 200."""
    kw = {"residency": "any"}
    kw[kwarg] = "bogus-not-a-real-value"
    eff = compile_policy(AppPolicyView(**kw), S)
    assert (axis, "bogus-not-a-real-value") in eff.rejected


def test_unimplemented_values_are_rejected_by_name():
    """Design §9: a policy naming one of these gets a 422 saying it is not
    implemented. The compiler denies it AND keeps the name so it can."""
    eff = compile_policy(AppPolicyView(residency="any", model_input="tokenize",
                               client_output="authorized_rehydrate"), S)
    assert ("model_input", "tokenize") in eff.rejected
    assert ("client_output", "authorized_rehydrate") in eff.rejected
    assert {v for _, v in eff.rejected} <= UNIMPLEMENTED


def test_a_legal_value_is_never_rejected():
    eff = compile_policy(
        AppPolicyView(residency="onprem_only", policy_mode="passthrough",
              model_input="raw", client_output="redact", pii_detection="regex",
              capture_io="full", content_integrity="exact",
              stream_mode="stream_unverified"), S)
    assert eff.rejected == ()


def test_a_ceiling_clamp_of_a_legal_value_is_not_a_rejection():
    """`source == "ceiling"` is ambiguous on its own -- it also means a legal
    `raw` was clamped by allow_app_passthrough. That case must NOT appear in
    `rejected`, or the validator would 422 a policy the operator may keep."""
    locked = S.model_copy(update={"serving": S.serving.model_copy(
        update={"allow_app_passthrough": False})})
    eff = compile_policy(AppPolicyView(residency="any", model_input="raw"), locked)
    assert eff.protection.model_input == "redact"
    assert eff.protection.sources["model_input"] == "ceiling"
    assert eff.rejected == ()


def test_rule_that_did_not_move_residency_is_not_named_in_placement_sources():
    """The app is already onprem_only, so a restricted rule changes nothing.
    placement.sources must not claim it did; cross_axis_rules_fired records it."""
    eff = compile_policy(AppPolicyView(residency="onprem_only"), S)
    out = apply_signals(eff, ("US_SSN",),
                        _rule("onprem_only", "high", True, "restricted"))
    assert out.placement.sources == eff.placement.sources
    assert "rule:restricted" in out.cross_axis_rules_fired
    assert out.require_verification is True


def test_rule_fired_with_escalation_off_is_recorded_but_not_in_placement():
    eff = compile_policy(AppPolicyView(residency="private_cloud_ok",
                               escalate_residency_on_detection=False), S)
    out = apply_signals(eff, ("US_SSN",),
                        _rule("onprem_only", "high", True, "restricted"))
    assert "rule:restricted" in out.cross_axis_rules_fired
    assert "rule:restricted" not in out.placement.sources


def test_apply_signals_never_touches_protection():
    eff = compile_policy(AppPolicyView(residency="any", policy_mode="passthrough"), S)
    out = apply_signals(eff, ("US_SSN",),
                        _rule("onprem_only", "high", True, "restricted"))
    assert out.protection == eff.protection


# --- P1b requirements: the two new columns (design doc §3) -------------------
#
# Explicit-or-null (no ceiling, no preset, no deployment default), resolved
# independently of placement and protection -- placement-adjacent, not a
# protection axis, and never fed into either computation.

def test_requirements_default_to_no_constraint():
    eff = compile_policy(AppPolicyView(residency="any"), S)
    assert eff.allowed_regions is None
    assert eff.require_no_retention is False


def test_allowed_regions_normalised_to_lowercase_tokens():
    eff = compile_policy(
        AppPolicyView(residency="any",
                      allowed_regions=frozenset({"US", " eu "})), S)
    assert eff.allowed_regions == frozenset({"us", "eu"})


def test_require_no_retention_explicit_value_is_honored():
    eff = compile_policy(
        AppPolicyView(residency="any", require_no_retention=True), S)
    assert eff.require_no_retention is True


def test_allowed_regions_garbage_denies_and_is_preserved_for_validation():
    """Not a list -- denies to frozenset() (matches no region, the most
    restrictive reading for an axis whose unset value is 'no constraint'),
    and the offending value survives in `rejected` so the write is refused
    rather than silently persisted (CE-2's lesson, applied to this axis)."""
    eff = compile_policy(AppPolicyView(residency="any", allowed_regions="us"), S)
    assert eff.allowed_regions == frozenset()
    assert ("allowed_regions", "us") in eff.rejected


def test_allowed_regions_blank_token_denies_and_is_rejected():
    eff = compile_policy(
        AppPolicyView(residency="any", allowed_regions=frozenset({"  "})), S)
    assert eff.allowed_regions == frozenset()
    assert any(axis == "allowed_regions" for axis, _ in eff.rejected)


def test_allowed_regions_invalid_shape_is_refused_at_write_time():
    eff = compile_policy(AppPolicyView(residency="any", allowed_regions="us"), S)
    with pytest.raises(PolicyViolation) as exc:
        validate_effective(eff, S, has_own_langfuse_project=False)
    assert exc.value.code == "ALLOWED_REGIONS_INVALID"
    # The message must name the way OUT, not only the legal shape: an empty
    # list is refused, so `reset` is the only way to clear the field and an
    # operator who does not know that has no next move.
    assert "reset" in exc.value.message


def test_requirements_never_move_placement_or_protection():
    base = compile_policy(AppPolicyView(residency="onprem_only"), S)
    for regions in (frozenset({"us"}), frozenset(), None):
        eff = compile_policy(
            AppPolicyView(residency="onprem_only", allowed_regions=regions), S)
        assert eff.placement == base.placement
        assert eff.protection == base.protection
    for retention in (True, False, None):
        eff = compile_policy(
            AppPolicyView(residency="onprem_only",
                          require_no_retention=retention), S)
        assert eff.placement == base.placement
        assert eff.protection == base.protection


def test_residency_and_protection_axes_never_move_requirements():
    """The reverse direction of the noninterference property: sweeping every
    residency and protection axis must leave a fixed requirement untouched."""
    base = compile_policy(
        AppPolicyView(residency="any", allowed_regions=frozenset({"us"}),
                      require_no_retention=True), S)
    for residency in ("any", "private_cloud_ok", "onprem_only"):
        eff = compile_policy(
            AppPolicyView(residency=residency, allowed_regions=frozenset({"us"}),
                          require_no_retention=True), S)
        assert eff.allowed_regions == base.allowed_regions
        assert eff.require_no_retention == base.require_no_retention
    for axis, values in (("model_input", ("raw", "redact")),
                         ("client_output", ("raw", "redact")),
                         ("policy_mode", ("enforced", "passthrough"))):
        for value in values:
            eff = compile_policy(
                AppPolicyView(residency="any", allowed_regions=frozenset({"us"}),
                              require_no_retention=True, **{axis: value}), S)
            assert eff.allowed_regions == base.allowed_regions
            assert eff.require_no_retention == base.require_no_retention


def test_placement_raised_by_names_only_the_rule_matched_types():
    """B71 item 7: only a rule that MOVED placement records its entity types."""
    rule = type("R", (), {"residency": "onprem_only", "risk_class": "high",
                          "require_verification": False, "sensitivity": "restricted",
                          "entities": ["CREDIT_CARD", "US_BANK_NUMBER"]})()
    eff = compile_policy(AppPolicyView(residency="any"), S)
    out = apply_signals(eff, ("CREDIT_CARD", "PERSON"), rule)
    assert out.placement_raised_by == ("CREDIT_CARD",)
    # already onprem_only: the rule fires but moves nothing -> not a raise
    already = compile_policy(AppPolicyView(residency="onprem_only"), S)
    assert apply_signals(already, ("CREDIT_CARD",), rule).placement_raised_by == ()
    # escalation off: no move -> not a raise
    off = compile_policy(AppPolicyView(residency="any",
                                       escalate_residency_on_detection=False), S)
    assert apply_signals(off, ("CREDIT_CARD",), rule).placement_raised_by == ()


# --- content_guard: a protection axis (content guard spec §5.2) --------------

_GUARD = {"mode": "enforce", "deterministic": {"rules": [
    {"id": "no-falcon", "kind": "keyword", "value": "project falcon",
     "category": "confidential_topic"}]}}


def test_guard_absent_is_off():
    eff = compile_policy(AppPolicyView(residency="any"), S)
    assert eff.protection.content_guard_mode == "off"
    assert eff.protection.content_guard is None
    assert eff.protection.sources["content_guard"] == "default"
    assert eff.rejected == ()


def test_guard_app_value_wins():
    eff = compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    assert eff.protection.content_guard_mode == "enforce"
    assert eff.protection.sources["content_guard"] == "app_policy"
    cfg = eff.protection.content_guard
    assert cfg is not None and cfg.mode == "enforce"
    assert [r.id for r in cfg.rules] == ["no-falcon"]
    assert eff.rejected == ()


@pytest.mark.parametrize("bad,reason", [
    ({"mode": "enforce"}, "no_layers"),
    ({"mode": "sometimes"}, "bad_mode"),
    ("not-a-dict", "bad_shape"),
])
def test_guard_unparseable_denies_to_enforce_no_layers(bad, reason):
    eff = compile_policy(AppPolicyView(residency="any", content_guard=bad), S)  # no raise
    p = eff.protection
    assert p.content_guard_mode == "enforce"
    assert p.content_guard is not None
    assert p.content_guard.mode == "enforce"
    assert p.content_guard.has_layers is False
    assert p.sources["content_guard"] == "ceiling"
    [(axis, got)] = [r for r in eff.rejected if r[0] == "content_guard"]
    if reason is not None:
        assert got == reason


def test_guard_rejection_carries_reason_code_not_content():
    """A rejected rule's pattern value must never appear in the evidence."""
    bad = {"mode": "enforce", "deterministic": {"rules": [
        {"id": "x", "kind": "regex", "value": "secret(unclosed",
         "category": "c"}]}}
    eff = compile_policy(AppPolicyView(residency="any", content_guard=bad), S)
    assert ("content_guard", "bad_regex") in eff.rejected
    assert "secret" not in repr(eff)


def test_validate_effective_refuses_bad_guard():
    eff = compile_policy(
        AppPolicyView(residency="any", content_guard={"mode": "enforce"}), S)
    with pytest.raises(PolicyViolation) as exc:
        validate_effective(eff, S, has_own_langfuse_project=False)
    assert exc.value.code == "CONTENT_GUARD_INVALID"
    assert exc.value.message.startswith("CONTENT_GUARD_INVALID: no_layers")


def test_validate_effective_accepts_good_guard():
    eff = compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    validate_effective(eff, S, has_own_langfuse_project=False)


def test_passthrough_preset_leaves_guard():
    open_ = S.model_copy(update={"serving": S.serving.model_copy(
        update={"allow_app_passthrough": True})})
    eff = compile_policy(AppPolicyView(residency="any", policy_mode="passthrough",
                                       content_guard=_GUARD), open_)
    assert eff.protection.model_input == "raw"          # the preset did apply
    assert eff.protection.content_guard_mode == "enforce"
    assert eff.protection.sources["content_guard"] == "app_policy"
    # and a passthrough app with no guard is still off, not preset to anything
    none = compile_policy(AppPolicyView(residency="any", policy_mode="passthrough"),
                          open_)
    assert none.protection.content_guard_mode == "off"


def test_residency_does_not_change_guard():
    onprem = compile_policy(
        AppPolicyView(residency="onprem_only", content_guard=_GUARD), S)
    cloud = compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    assert onprem.protection.content_guard == cloud.protection.content_guard
    assert onprem.protection.content_guard_mode == cloud.protection.content_guard_mode
    assert onprem.protection.sources["content_guard"] == \
        cloud.protection.sources["content_guard"]


def test_guard_never_moves_placement():
    base = compile_policy(AppPolicyView(residency="any"), S)
    with_guard = compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    assert base.placement == with_guard.placement


def test_version_unchanged_without_guard():
    """Hashes captured from AppPolicyView.version() before the axis existed:
    an app with no guard keeps its app_policy_version."""
    assert AppPolicyView().version() == "39260c5ee1ad"
    assert AppPolicyView(residency="onprem_only", policy_mode="passthrough",
                         model_input="raw").version() == "49f71ccc847b"
    assert AppPolicyView(content_guard=None).version() == "39260c5ee1ad"


def test_version_changes_with_guard():
    plain = AppPolicyView(residency="any")
    guarded = AppPolicyView(residency="any", content_guard=_GUARD)
    assert guarded.version() != plain.version()
    # key order does not matter: the canonical JSON is folded in
    reordered = AppPolicyView(residency="any", content_guard=dict(reversed(_GUARD.items())))
    assert reordered.version() == guarded.version()
    monitor = AppPolicyView(residency="any", content_guard={**_GUARD, "mode": "monitor"})
    assert monitor.version() != guarded.version()


def test_view_repr_does_not_carry_guard_patterns():
    assert "project falcon" not in repr(AppPolicyView(content_guard=_GUARD))
    eff = compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    assert "project falcon" not in repr(eff.protection)



def test_compile_does_not_run_the_redos_screen():
    """compile_policy is static (no clock): a slow regex compiles as given; the
    timed screen runs only on the write path, in validate_effective."""
    slow = {"mode": "enforce", "deterministic": {"rules": [
        {"id": "slow", "kind": "regex", "value": "(a+)+$", "category": "c"}]}}
    eff = compile_policy(AppPolicyView(residency="any", content_guard=slow), S)
    assert eff.rejected == ()
    assert eff.protection.content_guard_mode == "enforce"
    assert eff.protection.sources["content_guard"] == "app_policy"


def test_validate_effective_refuses_slow_regex_at_write():
    slow = {"mode": "enforce", "deterministic": {"rules": [
        {"id": "slow", "kind": "regex", "value": "(a+)+$", "category": "c"}]}}
    eff = compile_policy(AppPolicyView(residency="any", content_guard=slow), S)
    with pytest.raises(PolicyViolation) as exc:
        validate_effective(eff, S, has_own_langfuse_project=False)
    assert exc.value.code == "CONTENT_GUARD_INVALID"
    assert exc.value.message.startswith("CONTENT_GUARD_INVALID: regex_too_slow")
    assert "(a+)+$" not in exc.value.message


def test_two_compiles_share_one_parsed_guard():
    a = compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    b = compile_policy(AppPolicyView(residency="onprem_only", content_guard=dict(_GUARD)), S)
    assert a.protection.content_guard is b.protection.content_guard


def test_version_and_compile_total_on_non_json_guard():
    for odd in ({"mode": {1, 2}}, {1: "a", "mode": "enforce"}):
        view = AppPolicyView(residency="any", content_guard=odd)
        assert isinstance(view.version(), str)
        eff = compile_policy(view, S)                    # must not raise
        assert eff.protection.content_guard_mode == "enforce"
        assert any(axis == "content_guard" for axis, _ in eff.rejected)


def test_unexpected_parse_error_logs_class_name_only(monkeypatch, caplog):
    import logging

    import app.policy.compile as c

    def boom(raw):
        raise RuntimeError("SECRET-CONTENT")

    monkeypatch.setattr(c, "parse_guard_config", boom)
    with caplog.at_level(logging.WARNING):
        eff = c.compile_policy(AppPolicyView(residency="any", content_guard=_GUARD), S)
    assert ("content_guard", "bad_shape") in eff.rejected
    assert "RuntimeError" in caplog.text
    assert "SECRET-CONTENT" not in caplog.text
