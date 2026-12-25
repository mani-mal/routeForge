"""B95: folding a governance hint into the policy context -- raise-only.

The hint is folded at step 3 (`build_context`, after the gate's detection)
and into the compiled policy (`apply_governance`). These tests state the
property the brief names -- a hint can never widen placement or change a
protection axis -- exhaustively over the vocabulary and with Hypothesis over
app policies, then pin each narrowing's effect on the context, the feasible
set and the router."""
from __future__ import annotations

import itertools

import pytest
from hypothesis import given, settings as hsettings, strategies as st

from app.apps.policy import AppPolicyView
from app.config.loader import load_settings
from app.errors import NoEligibleCandidate
from app.models import Entity
from app.policy.compile import apply_governance, compile_policy
from app.policy.context import build_context
from app.policy.feasible import feasible_set
from app.policy.governance import GovernanceHint
from app.routing.router import Router

_S0 = load_settings()
_prov = dict(_S0.serving.providers)
_prov["azure"] = _prov["azure"].model_copy(update={"enabled": True})
_prov["bedrock"] = _prov["bedrock"].model_copy(update={"enabled": True})
S = _S0.model_copy(update={"serving": _S0.serving.model_copy(update={"providers": _prov})})

_RANK = {"any": 0, "private_cloud_ok": 1, "onprem_only": 2}
SSN = [Entity(type="US_SSN", start=0, end=11, value="482-73-1946")]


def _all_hints():
    for onprem, tier, rv, nc in itertools.product(
            (False, True), (None, "cheap", "mid", "frontier"), (False, True), (False, True)):
        yield GovernanceHint(state="M", onprem_only=onprem, max_tier=tier,
                             require_verification=rv, no_cache=nc)


def _ctx(app, hint=None, entities=()):
    return build_context(S, "r", "t", list(entities), None, app_policy=app,
                         governance=hint)


# --- the property ------------------------------------------------------------------
#
# Over a REAL mixed pool (M2): the test registry's on-prem cheap + mid models
# (local-8b, local-32b) plus the cloud pool (azure mid, bedrock frontier), so
# `onprem_only` has genuine candidates and "every eligible candidate is on-prem
# under the hint" is a statement about a non-empty set, not a vacuous one.

_REG = None


def _reg():
    global _REG
    if _REG is None:
        from tests._litellm_fake import make_test_registry
        _REG = make_test_registry(S)
    return _REG


def _rctx(app, hint=None, entities=()):
    return build_context(S, "r", "t", list(entities), None, app_policy=app,
                         registry=_reg(), governance=hint)


def _eligible(ctx):
    return {(c.name, c.provider) for c in feasible_set(S, _reg(), ctx, tenant_id="t").eligible}


_policies = st.builds(
    AppPolicyView,
    residency=st.sampled_from(["any", "private_cloud_ok", "onprem_only"]),
    policy_mode=st.sampled_from([None, "enforced", "passthrough"]),
    model_input=st.sampled_from([None, "raw", "redact"]),
    client_output=st.sampled_from([None, "raw", "redact"]),
    pii_detection=st.sampled_from([None, "regex", "off"]),
    allowed_providers=st.sampled_from([None, frozenset({"onprem"}),
                                       frozenset({"onprem", "azure"}),
                                       frozenset({"azure", "bedrock"})]),
    allowed_tiers=st.sampled_from([None, frozenset({"cheap"}),
                                   frozenset({"mid", "frontier"})]),
    allowed_models=st.sampled_from([None, frozenset({"local-8b"}),
                                    frozenset({"local-32b", "azure-gpt-mid"}),
                                    frozenset({"bedrock-frontier"})]),
    allowed_regions=st.sampled_from([None, frozenset({"eu-west"}),
                                     frozenset({"us-east", "eu-west"})]),
    require_no_retention=st.sampled_from([None, False, True]),
    capture_io=st.sampled_from([None, "off", "redacted", "full"]),
    stream_mode=st.sampled_from([None, "off", "verified_then_stream",
                                 "stream_unverified", "incremental_verify"]),
    escalate_residency_on_detection=st.sampled_from([None, True, False]),
)


def test_the_property_pool_has_real_onprem_and_cloud_candidates():
    """Guards the property below against passing trivially (M2)."""
    app = AppPolicyView(residency="any")
    base = _eligible(_rctx(app))
    assert {p for _, p in base} >= {"onprem", "azure", "bedrock"}
    hinted = _eligible(_rctx(app, GovernanceHint(state="M", onprem_only=True)))
    assert hinted and {p for _, p in hinted} == {"onprem"}
    assert hinted < base


@hsettings(max_examples=200, deadline=None)
@given(_policies, st.booleans())
def test_a_hint_never_widens_placement_or_touches_protection(app, with_ssn):
    entities = SSN if with_ssn else ()
    base = _rctx(app, None, entities)
    base_eff = compile_policy(app, S)
    base_eligible = _eligible(base)
    for hint in _all_hints():
        ctx = _rctx(app, hint, entities)
        eff = apply_governance(base_eff, hint)
        # protection: every axis byte-identical
        assert eff.protection == base_eff.protection
        # placement: raise-only
        assert _RANK[eff.placement.residency] >= _RANK[base_eff.placement.residency]
        assert ctx.allowed_providers <= base.allowed_providers
        assert ctx.onprem_only >= base.onprem_only
        assert ctx.require_verification >= base.require_verification
        eligible = _eligible(ctx)
        assert eligible <= base_eligible
        if hint.onprem_only:
            assert ctx.onprem_only is True
            assert all(p == "onprem" for _, p in eligible), eligible
        # nothing else on the context moved
        for field in ("sensitivity", "risk_class", "detected_entities",
                      "content_integrity", "sends_raw_sensitive",
                      "allowed_regions", "require_no_retention", "max_cost_usd",
                      "app_policy_version", "app_residency", "escalation_entities"):
            assert getattr(ctx, field) == getattr(base, field), field


def test_no_hint_is_the_identity():
    app = AppPolicyView(residency="any")
    eff = compile_policy(app, S)
    assert apply_governance(eff, None) is eff
    assert _ctx(app, None) == build_context(S, "r", "t", [], None, app_policy=app)


# --- each narrowing ---------------------------------------------------------------

def test_placement_narrowing_makes_cloud_unreachable():
    app = AppPolicyView(residency="any")
    ctx = _ctx(app, GovernanceHint(state="M", onprem_only=True))
    assert ctx.onprem_only is True
    assert ctx.allowed_providers <= {"onprem"}
    assert ctx.governance_onprem is True
    eligible = feasible_set(S, None, ctx, tenant_id="t").eligible
    assert all(c.provider == "onprem" for c in eligible)


def test_placement_narrowing_is_named_on_the_compiled_policy():
    app = AppPolicyView(residency="any")
    eff = apply_governance(compile_policy(app, S), GovernanceHint(state="M", onprem_only=True))
    assert eff.placement.residency == "onprem_only"
    assert "governance:placement" in eff.placement.sources
    assert "governance:placement" in eff.cross_axis_rules_fired


def test_placement_narrowing_on_an_onprem_app_is_recorded_but_moves_nothing():
    app = AppPolicyView(residency="onprem_only")
    eff = apply_governance(compile_policy(app, S), GovernanceHint(state="M", onprem_only=True))
    assert "governance:placement" not in eff.placement.sources
    assert "governance:placement" in eff.cross_axis_rules_fired


def test_escalation_entities_never_credit_a_rule_for_the_hints_raise():
    """An EMAIL rule that does not raise residency must not be named as the
    reason placement moved when the hint moved it."""
    app = AppPolicyView(residency="any")
    email = [Entity(type="EMAIL_ADDRESS", start=0, end=5, value="a@b.c")]
    base = _ctx(app, None, email)
    hinted = _ctx(app, GovernanceHint(state="M", onprem_only=True), email)
    assert hinted.escalation_entities == base.escalation_entities


def test_require_verification_narrowing():
    ctx = _ctx(AppPolicyView(residency="any"),
               GovernanceHint(state="M", require_verification=True))
    assert ctx.require_verification is True
    eff = apply_governance(compile_policy(AppPolicyView(), S),
                           GovernanceHint(state="M", require_verification=True))
    assert eff.require_verification is True


def test_audit_fields_on_the_context():
    hint = GovernanceHint(state="M", max_tier="cheap", no_cache=True)
    ctx = _ctx(AppPolicyView(residency="any"), hint)
    assert ctx.governance_state == "M"
    assert ctx.governance_narrowing == ("max_tier=cheap", "no_cache")
    assert ctx.governance_max_tier == "cheap"
    assert ctx.governance_no_cache is True
    assert ctx.request_policy_version == hint.version(ctx.app_policy_version)
    assert ctx.request_policy_version != ctx.app_policy_version


def test_max_tier_is_a_feasible_set_stage():
    ctx = _ctx(AppPolicyView(residency="any"), GovernanceHint(state="M", max_tier="mid"))
    fs = feasible_set(S, None, ctx, tenant_id="t")
    assert all(c.tier in ("cheap", "mid") for c in fs.eligible)
    capped = [r for r in fs.rejected if r.code == "governance_max_tier"]
    assert capped and all(r.tier == "frontier" for r in capped)


# --- max_tier against the risk floor (rule 8) -------------------------------------

def _select(ctx, router=None):
    router = router or Router(S, registry=None)
    return router.select(ctx, 20, 0.1, None)


def test_max_tier_below_the_risk_floor_is_rejected_never_served_below_it():
    """A high-risk request floors at frontier (routing.yaml risk_floors). A
    hint capping at mid must not lower that floor -- it rejects, naming both
    requirements in the conflicting core."""
    ctx = _ctx(AppPolicyView(residency="any"), GovernanceHint(state="M", max_tier="mid"))
    ctx = ctx.model_copy(update={"risk_class": "high"})
    assert S.routing.risk_floors["high"] == "frontier"
    with pytest.raises(NoEligibleCandidate) as e:
        _select(ctx)
    core = e.value.core
    assert core is not None
    assert set(core.ids()) == {"governance_max_tier", "risk_floor"}
    req = next(r for r in core.requirements if r.id == "governance_max_tier")
    assert req.source == "governance_hint" and req.security is False


def test_max_tier_at_or_above_the_floor_serves_within_the_cap():
    ctx = _ctx(AppPolicyView(residency="any"), GovernanceHint(state="M", max_tier="mid"))
    d = _select(ctx)
    assert d.chosen.tier in ("cheap", "mid")


def test_residency_still_beats_the_floor_under_a_cap():
    """onprem_only + high risk: rule 8 clamps the floor to the best ON-PREM
    tier; a cap at or above that clamped floor still serves on-prem."""
    from tests._litellm_fake import make_test_registry
    reg = make_test_registry(S)
    router = Router(S, registry=reg)
    ctx = build_context(S, "r", "t", [], None, app_policy=AppPolicyView(residency="any"),
                        registry=reg,
                        governance=GovernanceHint(state="M", onprem_only=True,
                                                  max_tier="mid"))
    ctx = ctx.model_copy(update={"risk_class": "high"})
    d = router.select(ctx, 20, 0.1, None)
    assert d.chosen.provider == "onprem" and d.chosen.tier == "mid"


def test_empty_capped_set_names_the_hint_in_the_core():
    ctx = _ctx(AppPolicyView(residency="any", allowed_tiers=frozenset({"frontier"})),
               GovernanceHint(state="M", max_tier="cheap"))
    with pytest.raises(NoEligibleCandidate) as e:
        _select(ctx)
    assert "governance_max_tier" in e.value.core.ids()


def test_onprem_hint_with_no_onprem_model_names_the_hint_as_residency_source():
    ctx = _ctx(AppPolicyView(residency="any"), GovernanceHint(state="M", onprem_only=True))
    # registry=None: the static pool has no on-prem candidate.
    with pytest.raises(NoEligibleCandidate) as e:
        _select(ctx)
    req = next(r for r in e.value.core.requirements if r.id == "residency")
    assert req.source == "governance_hint"
    assert "governance hint" in req.label
