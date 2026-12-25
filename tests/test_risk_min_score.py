"""B122: `risk_min_score` -- a per-app bar below which a span of a
deployment-listed noisy type (`policy.tool_args_bar_types`) is ignored when
the gate derives the request's RISK FLOOR (sensitivity rule -> risk class ->
minimum tier). Nothing else.

Presidio tags code identifiers, dates, paths and URLs as PERSON / LOCATION /
DATE_TIME / US_DRIVER_LICENSE / NRP / URL at low scores; the PERSON rule makes
that `confidential` / risk `medium`, and the medium floor sends code traffic to
the mid tier. An app can opt out of THAT, and only that:

* placement (residency, `onprem_only`, the sensitivity-rule escalation,
  `allowed_providers`) still sees every detection (CLAUDE.md rules 2a/3);
* detection and redaction are unchanged -- those spans are still redacted;
* `require_verification` and `sensitivity` still come from every detection;
* the deployment ceiling `max_risk_min_score` defaults to 0.0 (axis off), an
  app value above it is refused, and an unparseable one denies to 0.0.

This file is the compiler/config/gate half; the HTTP contract is
tests/test_risk_min_score_pipeline.py."""
from __future__ import annotations

import re

import pytest

from app.apps.policy import AppPolicyView
from app.config.lint import lint_settings
from app.config.loader import load_settings
from app.models import ChatRequest, Entity, Message
from app.policy.compile import (PolicyViolation, check_invariants, compile_policy,
                                policy_version, validate_effective)
from app.policy.detectors import RegexDetector
from app.policy.gate import Gate, risk_floor_ignored


def _settings(ceiling: float = 0.6):
    s = load_settings()
    s.serving.max_risk_min_score = ceiling
    return s


# --- compile ---------------------------------------------------------------

def test_default_is_zero_and_ceiling_defaults_to_zero():
    s = load_settings()
    assert s.serving.max_risk_min_score == 0.0
    eff = compile_policy(AppPolicyView(), s)
    assert eff.protection.risk_min_score == 0.0
    assert eff.protection.sources["risk_min_score"] == "deployment_default"


def test_app_value_within_ceiling_resolves_to_itself():
    eff = compile_policy(AppPolicyView(risk_min_score=0.5), _settings(0.6))
    assert eff.protection.risk_min_score == 0.5
    assert eff.protection.sources["risk_min_score"] == "app_policy"
    assert eff.clamped == () and eff.rejected == ()


def test_app_value_above_ceiling_is_clamped_and_the_write_refused():
    s = _settings(0.4)
    eff = compile_policy(AppPolicyView(risk_min_score=0.5), s)
    assert eff.protection.risk_min_score == 0.4          # served at the ceiling
    assert eff.protection.sources["risk_min_score"] == "ceiling"
    assert ("risk_min_score", "0.5") in eff.clamped
    with pytest.raises(PolicyViolation) as exc:
        validate_effective(eff, s, has_own_langfuse_project=False)
    assert exc.value.code == "RISK_MIN_SCORE_ABOVE_CEILING"
    assert "max_risk_min_score" in exc.value.message and "0.4" in exc.value.message


def test_default_ceiling_refuses_any_positive_value():
    s = load_settings()
    eff = compile_policy(AppPolicyView(risk_min_score=0.3), s)
    assert eff.protection.risk_min_score == 0.0
    with pytest.raises(PolicyViolation) as exc:
        validate_effective(eff, s, has_own_langfuse_project=False)
    assert exc.value.code == "RISK_MIN_SCORE_ABOVE_CEILING"
    # 0.0 is always legal, even under the default ceiling.
    validate_effective(compile_policy(AppPolicyView(risk_min_score=0.0), s), s,
                       has_own_langfuse_project=False)


@pytest.mark.parametrize("bad", [-0.1, 1.5, float("nan"), True, "0.5"])
def test_unparseable_value_denies_to_zero_and_is_refused(bad):
    s = _settings(1.0)
    eff = compile_policy(AppPolicyView(risk_min_score=bad), s)
    assert eff.protection.risk_min_score == 0.0
    assert eff.protection.sources["risk_min_score"] == "rejected"
    with pytest.raises(PolicyViolation) as exc:
        validate_effective(eff, s, has_own_langfuse_project=False)
    assert exc.value.code == "RISK_MIN_SCORE_INVALID"


@pytest.mark.parametrize("bad", [-0.1, 1.5, "x", None, True])
def test_unparseable_ceiling_denies_to_zero(bad):
    s = load_settings()
    s.serving.max_risk_min_score = bad
    eff = compile_policy(AppPolicyView(risk_min_score=0.5), s)
    assert eff.protection.risk_min_score == 0.0


def test_axis_never_moves_placement_and_passes_the_invariant_grid():
    s = _settings(0.6)
    for residency in ("any", "private_cloud_ok", "onprem_only"):
        a = compile_policy(AppPolicyView(residency=residency), s)
        b = compile_policy(AppPolicyView(residency=residency, risk_min_score=0.6), s)
        assert a.placement == b.placement
    check_invariants(AppPolicyView(risk_min_score=0.5), s)        # does not raise


def test_version_folds_the_value_only_when_set():
    s = _settings(0.6)
    base = AppPolicyView()
    assert AppPolicyView(risk_min_score=None).version() == base.version()
    assert AppPolicyView(risk_min_score=0.5).version() != base.version()
    assert (AppPolicyView(risk_min_score=0.5).version()
            != AppPolicyView(risk_min_score=0.4).version())
    # A ceiling that clamps a stored value changes what runs, so it changes
    # the version too; an unclamped one leaves it alone.
    v = AppPolicyView(risk_min_score=0.5)
    assert policy_version(v, s) == v.version()
    assert policy_version(v, _settings(0.4)) != v.version()


# --- config lint -----------------------------------------------------------

@pytest.mark.parametrize("bad", [-0.01, 1.01, "high", True])
def test_lint_rejects_a_ceiling_outside_zero_one(bad):
    s = load_settings()
    s.serving.max_risk_min_score = bad
    assert any(e.startswith("MAX_RISK_MIN_SCORE_OUT_OF_RANGE") for e in lint_settings(s))


def test_lint_accepts_the_shipped_config():
    assert not [e for e in lint_settings(load_settings()) if "RISK_MIN_SCORE" in e]


# --- the gate --------------------------------------------------------------

_CODE_PERSON = re.compile(r"\bgetUserName\b")
_SSN = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")


class CodeStub:
    """Presidio-shaped: a weak 0.35 PERSON on a code identifier, a strong 0.85
    PERSON on "John Smith", a 1.0 US_SSN on a dashed SSN."""

    def analyze(self, text: str) -> list[Entity]:
        out = [Entity(type="PERSON", start=m.start(), end=m.end(), value=m.group(),
                      score=0.35) for m in _CODE_PERSON.finditer(text)]
        out += [Entity(type="PERSON", start=m.start(), end=m.end(), value=m.group(),
                       score=0.85) for m in re.finditer(r"\bJohn Smith\b", text)]
        out += [Entity(type="US_SSN", start=m.start(), end=m.end(), value=m.group(),
                       score=1.0) for m in _SSN.finditer(text)]
        return out

    def anonymize(self, text, entities):
        return RegexDetector().anonymize(text, entities)

    def warmup(self) -> None:
        return None


def _gate(text: str, view: AppPolicyView, s=None):
    s = s or _settings(0.6)
    det = CodeStub()
    req = ChatRequest(messages=[Message(role="user", content=text)])
    return Gate(s, det).evaluate("r1", "acme", req, app_policy=view, detector=det,
                                 eff=compile_policy(view, s))


CODE = "def getUserName(self):\n    return self._name\n"


def test_unset_axis_keeps_todays_floor():
    ctx, reps, eff = _gate(CODE, AppPolicyView())
    assert ctx.risk_class == "medium"
    assert ctx.risk_class_for_floor == "medium"
    assert ctx.risk_ignored_entities == ()


def test_weak_noisy_span_is_ignored_for_the_floor_only():
    ctx, reps, eff = _gate(CODE, AppPolicyView(risk_min_score=0.5))
    # The floor ignores the weak PERSON ...
    assert ctx.risk_class_for_floor == "low"
    assert ctx.risk_ignored_entities == (("PERSON", 1),)
    # ... the risk class every other consumer reads does not.
    assert ctx.risk_class == "medium"
    # Placement still sees it: the confidential rule fired and raised residency.
    assert ctx.sensitivity == "confidential"
    assert "PERSON" in ctx.detected_entities
    assert ctx.onprem_only is False
    assert "rule:confidential" in eff.cross_axis_rules_fired
    assert eff.placement.residency == "private_cloud_ok"
    # Detection and redaction unchanged: the span is still redacted.
    assert "getUserName" not in reps.text_redacted


def test_placement_identical_with_and_without_the_axis():
    off, _, eff_off = _gate(CODE, AppPolicyView(residency="any"))
    on, _, eff_on = _gate(CODE, AppPolicyView(residency="any", risk_min_score=0.5))
    for f in ("onprem_only", "allowed_providers", "allowed_models", "sensitivity",
              "detected_entities", "require_verification", "escalation_entities"):
        assert getattr(off, f) == getattr(on, f), f
    assert eff_off.placement == eff_on.placement
    assert eff_off.cross_axis_rules_fired == eff_on.cross_axis_rules_fired


def test_strong_span_of_the_same_type_keeps_the_floor():
    ctx, _, _ = _gate(CODE + "# author: John Smith\n", AppPolicyView(risk_min_score=0.5))
    assert ctx.risk_class_for_floor == "medium"
    assert ctx.risk_ignored_entities == ()


def test_ssn_still_floors_routes_onprem_and_redacts():
    ctx, reps, _ = _gate(CODE + "# 123-45-6789\n", AppPolicyView(risk_min_score=0.6))
    assert ctx.risk_class_for_floor == "high"
    assert ctx.onprem_only is True and ctx.require_verification is True
    assert "123-45-6789" not in reps.text_redacted


def test_a_type_not_in_the_bar_list_is_never_ignored():
    s = _settings(0.6)
    s.serving.tool_args_bar_types = ["LOCATION"]            # PERSON not listed
    ctx, _, _ = _gate(CODE, AppPolicyView(risk_min_score=0.5), s)
    assert ctx.risk_class_for_floor == "medium"
    assert ctx.risk_ignored_entities == ()


def test_inherited_types_are_never_ignored():
    s = _settings(0.6)
    det = CodeStub()
    view = AppPolicyView(risk_min_score=0.5)
    req = ChatRequest(messages=[Message(role="user", content=CODE)])
    ctx, _, _ = Gate(s, det).evaluate("r1", "acme", req, app_policy=view, detector=det,
                                      eff=compile_policy(view, s),
                                      inherited_entity_types=frozenset({"PERSON"}))
    assert ctx.risk_class_for_floor == "medium"


def test_unscored_and_custom_matches_are_never_ignored():
    weak = Entity(type="PERSON", start=0, end=1, value="x", score=0.1)
    unscored = Entity(type="PERSON", start=0, end=1, value="x")
    custom = Entity(type="PERSON", start=0, end=1, value="x", score=0.1, source="custom")
    bar = frozenset({"PERSON"})
    assert risk_floor_ignored([weak], 0.5, bar, frozenset()) == {"PERSON": 1}
    assert risk_floor_ignored([weak, unscored], 0.5, bar, frozenset()) == {}
    assert risk_floor_ignored([weak, custom], 0.5, bar, frozenset()) == {}
    assert risk_floor_ignored([weak], 0.0, bar, frozenset()) == {}


def _high_person_settings():
    """An operator whose rules declare a noisy type high-risk (e.g. PERSON as
    PHI -- the hospital persona)."""
    from app.config.schema import SensitivityRule
    s = _settings(0.6)
    s.policy.sensitivity_rules = [
        SensitivityRule(entities=["US_SSN", "PERSON"], sensitivity="restricted",
                        residency="onprem_only", risk_class="high",
                        require_verification=True),
        *s.policy.sensitivity_rules[1:],
    ]
    return s


def test_a_high_floor_is_never_lowered():
    # Rule 8: the axis lowers medium -> low only; a rule that puts the
    # request at `high` is left exactly where it is, weak spans or not.
    ctx, _, _ = _gate(CODE, AppPolicyView(risk_min_score=0.5), _high_person_settings())
    assert ctx.risk_class == "high"
    assert ctx.risk_class_for_floor == "high"
    assert ctx.floor_risk_class is None
    assert ctx.risk_ignored_entities == ()
    assert ctx.onprem_only is True and ctx.require_verification is True


def test_unparseable_value_is_labelled_rejected():
    eff = compile_policy(AppPolicyView(risk_min_score="0.5"), _settings(1.0))
    assert eff.protection.sources["risk_min_score"] == "rejected"
