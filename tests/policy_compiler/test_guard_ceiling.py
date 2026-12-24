"""B131/B133 in the compiler: the guard ceiling (`content_guard_required`), the
shared presets, the default preset, and how per-category actions meet the
ceiling. Property-style where the claim is a property (never lowered, junk
denies); examples where it is a precedence rule."""
from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from app.apps.policy import AppPolicyView
from app.policy.compile import (PolicyViolation, check_invariants, compile_policy,
                                validate_effective)
from tests.policy_compiler.strategies import BASE, app_policies

import pytest

RANK = {"off": 0, "monitor": 1, "enforce": 2}
RULES = {"rules": [{"id": "r1", "kind": "keyword", "value": "falcon", "category": "topic"}]}
PRESETS = {
    "base": {"mode": "monitor", "deterministic": RULES,
             "category_actions": {"topic": "monitor"}},
    "strict": {"mode": "enforce", "deterministic": RULES},
}


def _dep(ceiling="off", presets=PRESETS, default=None):
    serving = BASE.serving.model_copy(update={
        "content_guard_required": ceiling, "content_guard_presets": presets,
        "content_guard_default_preset": default})
    return BASE.model_copy(update={"serving": serving})


def _view(guard=None, **kw):
    return AppPolicyView(residency="any", content_guard=guard, **kw)


def _guard(mode="monitor", **kw):
    return {"mode": mode, "deterministic": RULES, **kw}


def _refusal(eff, dep):
    with pytest.raises(PolicyViolation) as e:
        validate_effective(eff, dep, has_own_langfuse_project=False)
    return e.value.code


def _ok(eff, dep):
    validate_effective(eff, dep, has_own_langfuse_project=False)


GUARDS = st.sampled_from([
    None, _guard("off"), _guard("monitor"), _guard("enforce"),
    _guard("monitor", category_actions={"topic": "enforce"}),
    _guard("enforce", category_actions={"topic": "monitor", "x": "monitor"}),
    {"preset": "base"}, {"preset": "strict"}, {"preset": "base", "mode": "off"},
    {"preset": "nope"}, {"preset": 3}, {"mode": "bogus"},
])
CEILINGS = st.sampled_from(["off", "monitor", "enforce"])
JUNK_CEILINGS = st.sampled_from([False, True, None, "", "Enforce", "block", 1, "on"])


# --- properties ---------------------------------------------------------------

@given(guard=GUARDS, ceiling=CEILINGS)
def test_ceiling_never_lowered(guard, ceiling):
    """The effective mode and every per-category action sit at or above the
    ceiling, and at or above what the same app compiles to with no ceiling."""
    dep = _dep(ceiling, default="base")
    eff = compile_policy(_view(guard), dep)
    p = eff.protection
    assert RANK[p.content_guard_mode] >= RANK[ceiling]
    base = compile_policy(_view(guard), _dep("off", default="base")).protection
    assert RANK[p.content_guard_mode] >= RANK[base.content_guard_mode]
    if p.content_guard is not None:
        assert p.content_guard.mode == p.content_guard_mode
        for _, action in p.content_guard.category_actions:
            assert RANK[action] >= RANK[ceiling]
    assert p.content_guard_required == ceiling


@given(guard=GUARDS, ceiling=JUNK_CEILINGS)
def test_unparseable_ceiling_denies_to_enforce(guard, ceiling):
    eff = compile_policy(_view(guard), _dep(ceiling, default="base"))
    assert eff.protection.content_guard_mode == "enforce"
    assert eff.protection.content_guard_required == "enforce"


@given(view=app_policies(), ceiling=CEILINGS)
def test_ceiling_reads_nothing_about_placement(view, ceiling):
    """A guard ceiling is protection: it never moves placement (rule 2a)."""
    a = compile_policy(view, _dep("off", default="base"))
    b = compile_policy(view, _dep(ceiling, default="base"))
    assert a.placement == b.placement


# --- v1 unchanged ---------------------------------------------------------------

def test_ceiling_off_unguarded_app_is_v1():
    view = _view()
    eff = compile_policy(view, _dep("off"))
    assert eff.protection.content_guard is None
    assert eff.protection.content_guard_mode == "off"
    assert eff.protection.sources["content_guard"] == "default"
    assert eff.protection.content_guard_preset is None
    assert eff.version == view.version()


def test_ceiling_off_v1_guard_is_v1():
    view = _view(_guard("monitor"))
    eff = compile_policy(view, _dep("off"))
    assert eff.protection.content_guard_mode == "monitor"
    assert eff.protection.sources["content_guard"] == "app_policy"
    assert eff.version == view.version()


# --- ceiling --------------------------------------------------------------------

def test_stored_monitor_raised_to_enforce_and_write_refused():
    dep = _dep("enforce", default="strict")
    eff = compile_policy(_view(_guard("monitor")), dep)
    assert eff.protection.content_guard_mode == "enforce"
    assert eff.protection.sources["content_guard"] == "ceiling"
    assert _refusal(eff, dep) == "CONTENT_GUARD_BELOW_CEILING"


def test_explicit_off_below_monitor_ceiling_refused():
    dep = _dep("monitor", default="base")
    eff = compile_policy(_view(_guard("off")), dep)
    assert eff.protection.content_guard_mode == "monitor"
    assert _refusal(eff, dep) == "CONTENT_GUARD_BELOW_CEILING"


def test_at_or_above_ceiling_accepted():
    dep = _dep("monitor", default="base")
    for mode in ("monitor", "enforce"):
        eff = compile_policy(_view(_guard(mode)), dep)
        assert eff.protection.sources["content_guard"] == "app_policy"
        _ok(eff, dep)


def test_category_monitor_cannot_undercut_enforce_ceiling():
    dep = _dep("enforce", default="strict")
    eff = compile_policy(_view(_guard("enforce", category_actions={"topic": "monitor"})),
                         dep)
    cfg = eff.protection.content_guard
    assert cfg.category_actions == (("topic", "enforce"),)
    assert cfg.action_for(["topic"]) == "enforce"
    assert _refusal(eff, dep) == "CONTENT_GUARD_BELOW_CEILING"


def test_unguarded_app_under_ceiling_runs_default_preset():
    dep = _dep("enforce", default="base")
    eff = compile_policy(_view(), dep)
    p = eff.protection
    assert p.content_guard_mode == "enforce"           # base is monitor: raised
    assert p.content_guard.rules and p.content_guard_preset == "base"
    assert p.sources["content_guard"] == "ceiling"
    _ok(eff, dep)                                       # inheriting is not a refusal
    eff = compile_policy(_view(), _dep("monitor", default="base"))
    assert eff.protection.sources["content_guard"] == "deployment_default"
    assert eff.protection.content_guard_mode == "monitor"


def test_ceiling_without_default_preset_fails_closed():
    """Lint bypassed: an unguarded app is denied to the layerless enforce
    config (503 per request), never served unguarded."""
    eff = compile_policy(_view(), _dep("monitor", default=None))
    p = eff.protection
    assert p.content_guard_mode == "enforce" and not p.content_guard.has_layers
    assert p.sources["content_guard"] == "ceiling"


def test_preset_below_ceiling_is_raised_not_refused():
    dep = _dep("enforce", default="strict")
    eff = compile_policy(_view({"preset": "base"}), dep)
    assert eff.protection.content_guard_mode == "enforce"
    assert eff.protection.content_guard.category_actions == (("topic", "enforce"),)
    _ok(eff, dep)


# --- presets ----------------------------------------------------------------------

def test_preset_reference_resolves():
    eff = compile_policy(_view({"preset": "strict"}), _dep())
    p = eff.protection
    assert p.content_guard_mode == "enforce" and p.content_guard_preset == "strict"
    assert p.sources["content_guard"] == "guard_preset:strict"
    assert p.content_guard.rules[0].id == "r1"


def test_app_mode_beats_preset_mode():
    eff = compile_policy(_view({"preset": "strict", "mode": "monitor"}), _dep())
    assert eff.protection.content_guard_mode == "monitor"
    assert eff.protection.sources["content_guard"] == "app_policy"
    assert eff.protection.content_guard_preset == "strict"


def test_unknown_preset_denies_and_write_refused():
    dep = _dep()
    eff = compile_policy(_view({"preset": "nope"}), dep)
    p = eff.protection
    assert p.content_guard_mode == "enforce" and not p.content_guard.has_layers
    assert ("content_guard", "unknown_preset") in eff.rejected
    assert _refusal(eff, dep) == "CONTENT_GUARD_PRESET_UNKNOWN"


def test_removed_preset_fails_closed():
    eff = compile_policy(_view({"preset": "base"}), _dep(presets={}))
    assert eff.protection.content_guard_mode == "enforce"
    assert not eff.protection.content_guard.has_layers


def test_bad_preset_name_refused():
    dep = _dep()
    eff = compile_policy(_view({"preset": "Bad Name"}), dep)
    assert _refusal(eff, dep) == "CONTENT_GUARD_INVALID"


# --- app_policy_version -------------------------------------------------------------

def test_version_folds_ceiling_and_preset_body():
    view = _view({"preset": "base"})
    v_off = compile_policy(view, _dep("off")).version
    assert v_off != view.version()                     # preset body folded in
    edited = {**PRESETS, "base": {**PRESETS["base"], "mode": "enforce"}}
    assert compile_policy(view, _dep("off", presets=edited)).version != v_off
    assert compile_policy(view, _dep("monitor", default="base")).version != v_off
    # Deterministic.
    assert compile_policy(view, _dep("off")).version == v_off


def test_version_of_unguarded_app_moves_only_with_a_ceiling():
    view = _view()
    assert compile_policy(view, _dep("off", default="base")).version == view.version()
    assert compile_policy(view, _dep("enforce", default="base")).version \
        != view.version()


# --- save-time invariants still hold under a ceiling -----------------------------

@pytest.mark.parametrize("ceiling", ["off", "monitor", "enforce"])
def test_check_invariants_passes_under_ceiling(ceiling):
    check_invariants(_view(_guard("enforce")), _dep(ceiling, default="strict"))
