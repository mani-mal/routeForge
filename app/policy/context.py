from __future__ import annotations

from typing import TYPE_CHECKING

from app.config.schema import Settings
from app.models import Entity, ExecutionPolicyContext
from app.policy.compile import compile_policy, policy_version, resolve_residency
from app.policy.feasible import (  # noqa: F401  (re-exported: app/pipeline.py imports registry_permits from here)
    APP_SCOPE,
    DATA_HANDLING_HINTS,
    GOVERNANCE_MAX_TIER,
    REASONING_EFFORT_UNSUPPORTED,
    MODEL_SCOPE,
    ONPREM_ONLY_PROVIDERS,
    REASON_DISABLED,
    RESIDENCY,
    DataHandling,
    _ctx_scope,
    _placement_providers,
    candidate_rejection,
    endpoint_allows_app,
    feasible_set,
    registry_permits,
)
from app.routing.quality_floor import resolve_floor
from app.routing.adaptive import resolve_adaptive_routing
from app.routing.effort import resolve_effort_policy

if TYPE_CHECKING:  # avoid importing the apps layer at module load
    from app.apps.policy import AppPolicyView
    from app.policy.governance import GovernanceHint
    from app.apps.registry import ModelRegistry

_RESIDENCY_RANK = {"any": 0, "private_cloud_ok": 1, "onprem_only": 2}


def _stricter(a: str, b: str) -> str:
    return a if _RESIDENCY_RANK[a] >= _RESIDENCY_RANK[b] else b


def _match_rule(rules, etypes: set[str]):
    # Rules are ordered most-to-least severe; return the first whose entity set
    # overlaps. Entity sets are disjoint today, so order only matters if a future
    # entity type appears in more than one rule. `rules` may be either the config
    # SensitivityRule list (`.entities` is a list) or a list of SensitivityRuleView
    # (`.entities` is a frozenset) -- `set(...)` normalizes both for the `&`.
    for rule in rules:
        if rule.entities and etypes & set(rule.entities):
            return rule
    return rules[-1]  # the public/empty rule


def match_sensitivity_rule(settings: Settings, app_rules: list | None,
                           etypes: set[str]):
    """The one declared cross-axis rule (design §5) for these detected entity
    types: the app's own resolved `sensitivity_rules` when it has a privacy
    profile, else `config/policy.yaml`'s.

    Exposed so the gate can hand the SAME matched rule to
    `app/policy/compile.py::apply_signals` that `build_context` below uses,
    instead of each re-deriving it and drifting.
    """
    rules = app_rules if app_rules is not None else settings.policy.sensitivity_rules
    return _match_rule(rules, etypes)


def pinned_model_reason(pool, ctx: ExecutionPolicyContext, registry: "ModelRegistry | None",
                        tenant_id: str, name: str) -> str:
    """Which gate refused a pinned `model`, phrased as what to change.

    The gates themselves are `app/policy/feasible.py`'s, asked one candidate at
    a time with no pin and nothing excluded, so this message can never describe
    a filter the request did not actually hit.
    """
    c = next((c for c in pool if c.name == name), None)
    not_found = "it is not onboarded, or is disabled (see GET /v1/models)"
    if c is None:
        return not_found
    # A model scoped to other applications reads exactly like an unknown slug,
    # BEFORE any stage whose reason describes the endpoint (B81 security
    # review: the reasoning-effort reason names its declared levels).
    if not endpoint_allows_app(c, registry, tenant_id):
        return not_found
    # Narrow exactly as `feasible_set` does (B52): under onprem_only only the
    # on-prem provider is placeable, whatever `allowed_providers` says, so a
    # pinned cloud model reads residency, never "disabled".
    providers = (ctx.allowed_providers & ONPREM_ONLY_PROVIDERS if ctx.onprem_only
                 else ctx.allowed_providers)
    rejection = candidate_rejection(
        c, allowed_providers=providers, onprem_only=ctx.onprem_only,
        in_scope=_ctx_scope(ctx), requested_model=None,
        exclude=frozenset(), registry=registry, tenant_id=tenant_id,
        data_handling=DataHandling.from_context(ctx),
        max_tier=ctx.governance_max_tier,
        reasoning_effort=ctx.reasoning_effort)
    if rejection is None:
        return "it is disabled"
    if rejection.code == RESIDENCY:
        return (f"provider {c.provider!r} is excluded by residency or the "
                "application's allowed_providers")
    # The data-handling rules (P1b design §4). Their own `reason` already names
    # the requirement AND what the endpoint declared -- collapsing that into
    # the generic "not permitted for application" below is exactly what this
    # branch exists to prevent, since the two are fixed by different settings.
    # The fix hint comes from `DATA_HANDLING_HINTS`, the same table the router
    # explains a rejected candidate from, so one rule never gets two different
    # instructions.
    if rejection.code in DATA_HANDLING_HINTS:
        return f"{rejection.reason} ({DATA_HANDLING_HINTS[rejection.code][1]})"
    if rejection.code == GOVERNANCE_MAX_TIER:
        return (f"its tier {c.tier!r} is above this request's governance hint "
                f"max_tier={ctx.governance_max_tier}")
    if rejection.code == REASONING_EFFORT_UNSUPPORTED:
        # B81: the reason names the level asked for and the levels declared.
        return rejection.reason
    if rejection.code == APP_SCOPE:
        return "it is outside the application's allowed_tiers / allowed_models"
    if rejection.code == MODEL_SCOPE and rejection.reason == REASON_DISABLED:
        return "it is disabled"
    # A model scoped to other applications gets the same text as an unknown
    # slug: naming allowed_app_ids would disclose that a model scoped to
    # another application exists (cross-tenant).
    return not_found


def requestable_models(settings: Settings, registry: "ModelRegistry | None",
                       tenant_id: str, app_policy: "AppPolicyView") -> list:
    """The pool candidates this application may pin as `model` on a request
    that carries no sensitive data -- what GET /v1/models lists. The same one
    filter the pipeline's pinned-model check and the router run
    (`app/policy/feasible.py`), asked without a request: no pin, nothing
    excluded, and the app's own stored residency rather than a per-request
    escalation of it. A request whose content escalates residency (e.g. an SSN
    under an onprem_only rule) can narrow this further, never widen it."""
    return list(feasible_set(settings, registry, app_policy,
                             tenant_id=tenant_id).eligible)


def build_context(settings: Settings, request_id: str, tenant_id: str,
                  entities: list[Entity], redaction_map_id: str | None,
                  app_policy: "AppPolicyView | None" = None,
                  app_rules: list | None = None,
                  registry: "ModelRegistry | None" = None,
                  escalate_residency: bool = True,
                  content_integrity: str | None = None,
                  model_input: str | None = None,
                  workload: str | None = None,
                  inherited_entity_types: frozenset[str] = frozenset(),
                  governance: "GovernanceHint | None" = None,
                  ) -> ExecutionPolicyContext:
    """Step 3: the immutable ExecutionPolicyContext.

    `content_integrity` is the app's COMPILED
    `eff.protection.content_integrity` (design §2.2), threaded in by
    `app/policy/gate.py` from the same `EffectivePolicy` every other consumer
    reads. It used to be read straight off `app_policy.content_integrity`
    here — a second resolution path for one axis, agreeing with the compiler
    only by coincidence (same shape as the residency fail-open the Hypothesis
    harness found: `_get(...) or default` in one place, a raw column read in
    another). `None` means "no caller supplied one", and the compiler is then
    run here rather than the precedence being re-implemented — so this
    function has no way to answer differently from `compile_policy`.

    `escalate_residency` is the app's compiled
    `escalate_residency_on_detection` (design §5) — whether the declared
    cross-axis rule may raise PLACEMENT for this app. It is the only switch
    over placement here, and it is one-directional: the rule may **tighten**
    residency and never loosen it, so `False` can only ever leave the app's own
    residency floor exactly where the operator set it. Sensitivity,
    `risk_class` and `require_verification` still come from the matched rule
    either way — they are protection/verification signals, not placement.
    No protection axis is read anywhere in this function; that is the
    noninterference property the compiler exists to make checkable.
    """
    # B72: entity types the request's trajectory envelope has already seen
    # are matched exactly as if they had been detected in this request. A
    # union can only select the same or a stricter rule.
    etypes = {e.type for e in entities} | set(inherited_entity_types)
    rule = match_sensitivity_rule(settings, app_rules, etypes)
    # One compile, read for whatever the caller did not already supply. The
    # gate threads `content_integrity`/`model_input` in from the SAME
    # `EffectivePolicy` every other consumer reads; `None` means "no caller
    # supplied one", and the compiler is run here rather than the precedence
    # being re-implemented.
    eff = compile_policy(app_policy, settings)
    if content_integrity is None:
        content_integrity = eff.protection.content_integrity
    if model_input is None:
        model_input = eff.protection.model_input

    # Residency: stricter of the entity rule and the application's own residency.
    # With a per-app policy we take residency from it (seeded to match
    # policy.yaml); otherwise fall back to the policy.yaml tenant default so the
    # internal/direct-pipeline paths keep working unchanged.
    if app_policy is not None:
        app_residency = app_policy.residency
    else:
        tenant = settings.policy.tenants.get(
            tenant_id, settings.policy.tenants["default"])
        app_residency = tenant.default_residency
    # Resolve through the compiler's authority BEFORE `_stricter` (which would
    # otherwise KeyError on an unparseable value) and before the placement
    # filter. An unparseable residency denies to `onprem_only`, so it can never
    # be routed as `any` -- the same answer `compile_policy` gives for the same
    # stored value, by construction.
    app_residency, _parsed = resolve_residency(app_residency)
    # Raise-only, and only when the app declares the escalation on (default).
    residency = (_stricter(rule.residency, app_residency) if escalate_residency
                 else app_residency)
    # P3b explanation only: the matched rule's entity types, and only when that
    # rule actually raised residency above the app's own. Computed BEFORE the
    # governance fold below, so a raise the client's hint made is never
    # credited to a sensitivity rule.
    escalation_entities = (tuple(sorted(etypes & set(rule.entities or ())))
                           if escalate_residency and residency != app_residency
                           else ())
    # B95: the client's governance hint -- the second declared, raise-only
    # cross-axis input. The SAME `_stricter` operator the sensitivity rule
    # uses, so it can only tighten; it reads no protection axis and is read by
    # none. Everything below (placement providers, the feasible set,
    # `allowed_models`, the data-handling set) then derives from the narrowed
    # residency, so every downstream path inherits it by construction.
    if governance is not None and governance.onprem_only:
        residency = _stricter(residency, "onprem_only")
    onprem_only = residency == "onprem_only"
    allowed = _placement_providers(settings, residency, app_policy, registry)

    # The one eligibility filter (`app/policy/feasible.py`), given the placement
    # this function has just resolved -- `_placement_providers` cannot re-derive
    # it, because a detected entity may have TIGHTENED residency above the one
    # the stored policy shows. There is no pin and nothing excluded here: both
    # belong to a request, and the router applies them to this same filter.
    # The app's COMPILED data-handling requirements (design §3), plus the one
    # request-shaped condition rule 3 needs. "Would send raw sensitive content"
    # is computed HERE and only here -- this is the one function holding both
    # halves (the compiled `model_input` axis and the sensitivity the matched
    # rule just assigned) -- and travels on the context as a single boolean, so
    # the rule's condition exists in exactly one expression.
    #
    # `above public` is read off `policy.yaml`'s canonical
    # `sensitivity_scale`, the same single source every other sensitivity
    # comparison uses. A request that matched no entity rule is `public`, so it
    # sends nothing sensitive and rule 3 cannot fire for it, however raw its
    # `model_input` is.
    scale = settings.policy.sensitivity_scale
    above_public = (scale.index(rule.sensitivity) > 0
                    if rule.sensitivity in scale else rule.sensitivity != "public")
    # `detection == "off"` is the SECOND way to send raw sensitive content, and
    # without it the rule was permanently inert for the one app class that by
    # definition sends unredacted content. A `passthrough` app resolves to
    # `model_input: raw` AND `detection: off`; with no detector nothing is ever
    # detected, no sensitivity rule matches, `rule.sensitivity` is the
    # `entities: []` fallback (`public`), and `above_public` is false forever.
    # The endpoint that declared it will not accept raw sensitive content would
    # have stayed eligible for exactly the requests it refused.
    #
    # An app that has declared it sends UNCLASSIFIED raw data cannot prove its
    # content is public, and an endpoint that declared it will not accept raw
    # sensitive content should not be handed content nobody has classified.
    # This is the same fail-closed posture as "unknown never satisfies a
    # requirement", applied to the request side rather than the endpoint's.
    unclassified_raw = eff.protection.detection == "off"
    data_handling = DataHandling(
        allowed_regions=eff.allowed_regions,
        require_no_retention=eff.require_no_retention,
        sends_raw_sensitive=(model_input == "raw"
                             and (above_public or unclassified_raw)))

    feasible = feasible_set(settings, registry, app_policy, tenant_id=tenant_id,
                            allowed_providers=frozenset(allowed),
                            onprem_only=onprem_only,
                            data_handling=data_handling)
    # PLACEMENT and APP SCOPE only (the filter's stages 1 and 3) -- that is
    # what `allowed_models` has always meant and what every consumer reads it
    # as. Every other stage's rejections stay OUT of the subtraction, so each
    # keeps its own, more specific operator-facing reason instead of being
    # relabelled "not permitted for application" when the router re-applies
    # this set: "disabled by admin" for a disabled row, a deliberately vague
    # "unknown model" for one another application owns, and (from Task 4) the
    # data-handling exclusions. A new stage added to the seam therefore needs
    # no change here.
    allowed_models = frozenset(
        [c.name for c in feasible.eligible]
        + [r.name for r in feasible.rejected
           if r.code not in (RESIDENCY, APP_SCOPE)])
    model_scope_active = bool(
        app_policy is not None
        and (app_policy.allowed_tiers is not None
             or app_policy.allowed_models is not None)
    )

    quality_floor, quality_floor_mode = resolve_floor(settings, app_policy, workload)
    # B108: read AFTER placement and eligibility are final, and fed into
    # neither -- a routing preference, never a policy axis (rule 2a).
    adaptive_routing, adaptive_rate = resolve_adaptive_routing(settings, app_policy)
    # B81 step 2a: likewise read AFTER placement and eligibility are final and
    # fed into neither (rule 2a). Only the router's effort choice, made after
    # model selection, reads it; nothing above this line may.
    effort_policy = resolve_effort_policy(settings, app_policy, workload)

    return ExecutionPolicyContext(
        request_id=request_id,
        tenant_id=tenant_id,
        sensitivity=rule.sensitivity,
        onprem_only=onprem_only,
        allowed_providers=frozenset(allowed),
        allowed_models=allowed_models,
        # P3b: the app's own residency, pre-escalation -- explanation only
        # (the conflicting core's `residency` source), never placement.
        app_residency=app_residency,
        escalation_entities=escalation_entities,
        model_scope_active=model_scope_active,
        app_allowed_tiers=(app_policy.allowed_tiers
                           if app_policy is not None else None),
        app_allowed_models=(app_policy.allowed_models
                            if app_policy is not None else None),
        max_cost_usd=(app_policy.max_cost_usd_per_request
                      if app_policy is not None
                      and app_policy.max_cost_usd_per_request is not None
                      else settings.policy.budgets["default_max_spend_usd"]),
        max_latency_ms=int(settings.policy.budgets["default_max_latency_ms"]),
        risk_class=rule.risk_class,
        # B95: the hint may set it, never clear it.
        require_verification=(rule.require_verification
                              or bool(governance is not None
                                      and governance.require_verification)),
        detected_entities=tuple(sorted(etypes)),
        inherited_entities=tuple(sorted(inherited_entity_types)),
        request_entities=tuple(sorted({e.type for e in entities})),
        redaction_map_id=redaction_map_id,
        # P2b-3: carried for the router's quality term ONLY. Nothing above --
        # placement, `feasible_set`, `allowed_models` -- reads it.
        workload=workload,
        quality_floor=quality_floor,
        quality_floor_mode=quality_floor_mode,
        adaptive_routing=adaptive_routing,
        cost_estimate_stance=((app_policy.cost_estimate_stance or "conservative")
                              if app_policy is not None else "conservative"),
        adaptive_routing_sample_rate=adaptive_rate,
        effort_policy=effort_policy,
        compression_override=(app_policy.compression_enabled
                              if app_policy is not None else None),
        # The COMPILED axis, never the raw nullable column: one authority
        # (`compile_policy`), threaded in by the gate or resolved above when a
        # caller supplies none. A DATA axis only -- computed independently of
        # `residency`/`rule` above, never folded into the placement decision.
        content_integrity=content_integrity,
        # B131: the app row's hash with the guard ceiling and preset folded
        # in -- the same value `compile_policy` reports (`policy_version`).
        app_policy_version=policy_version(app_policy, settings),
        # Placement-ADJACENT requirements, carried so that every later consumer
        # of this context (the router, the pinned-model check, the decision
        # certificate's eligibility check) asks `app/policy/feasible.py` the
        # SAME question this function just asked -- the seam's whole point.
        allowed_regions=data_handling.allowed_regions,
        require_no_retention=data_handling.require_no_retention,
        sends_raw_sensitive=data_handling.sends_raw_sensitive,
        # B95: the hint's remaining narrowings and its audit record. None /
        # empty without a hint, so no-hint contexts are unchanged.
        **_governance_fields(governance, app_policy),
    )


def _governance_fields(governance: "GovernanceHint | None",
                       app_policy: "AppPolicyView | None") -> dict:
    if governance is None:
        return {}
    app_version = app_policy.version() if app_policy is not None else ""
    return {
        "governance_state": governance.recorded_state,   # M1: the gate's one redaction
        "governance_narrowing": governance.narrowing,
        "governance_onprem": governance.onprem_only,
        "governance_max_tier": governance.max_tier,
        "governance_no_cache": governance.no_cache,
        "request_policy_version": governance.version(app_version),
    }
