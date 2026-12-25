"""Per-application policy: the view the router honors, plus quota helpers.

`AppPolicyView` is a plain, immutable snapshot decoupled from the ORM so it can
travel into `build_context` (and be cached / passed around) without a live DB
session. A null field means "no restriction" — the global privacy rules always
still apply on top; per-app policy can only ever *narrow* them.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from dataclasses import dataclass, field

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.apps.models import Application, UsageRecord
from app.policy.guard.config import canonical_json


@dataclass(frozen=True)
class AppPolicyView:
    """What the router is allowed to do for one application."""

    residency: str = "any"                     # any | private_cloud_ok | onprem_only
    allowed_tiers: frozenset[str] | None = None
    allowed_providers: frozenset[str] | None = None
    allowed_models: frozenset[str] | None = None
    max_spend_usd_per_day: float | None = None
    max_cost_usd_per_request: float | None = None  # None = inherit budgets.default_max_spend_usd
    max_rpm: int | None = None
    # B59: tokens per rolling minute and requests in flight; None = no limit.
    # Enforced across replicas by app/apps/admission.py.
    max_tpm: int | None = None
    max_concurrent: int | None = None
    # B64: conservative | calibrated; None = conservative (today's estimate).
    cost_estimate_stance: str | None = None
    compression_enabled: bool | None = None   # None = inherit live global toggle
    capture_io: str | None = None             # None = inherit global capture_io
    # enforced | passthrough. None = inherit serving.policy.default_policy_mode.
    # Protection posture only — never widens placement (residency is separate).
    policy_mode: str | None = None
    pii_detection: str | None = None          # None = inherit global pii_detection
    stream_mode: str | None = None            # None = inherit (reject inbound stream)
    pii_entity_denylist: frozenset[str] | None = None  # entity types to NOT redact
    pii_score_threshold: float | None = None  # min Presidio confidence; None = no floor
    pii_exempt_patterns: frozenset[str] | None = None  # regexes; VALUE fullmatch => not redacted
    # B69: min detector score for rewriting a span inside tool-call arguments.
    # None = inherit serving.yaml policy.tool_args_min_score. Resolved by
    # app/policy/compile.py (effective = max(pii_score_threshold, this)).
    tool_args_min_score: float | None = None
    # B122: below this detector score a span of a `tool_args_bar_types` type
    # is ignored when the request's RISK FLOOR is derived (placement,
    # detection and redaction unaffected). None = 0.0 (ignore nothing).
    # Capped by serving.yaml policy.max_risk_min_score; resolved by
    # app/policy/compile.py.
    risk_min_score: float | None = None
    # --- P1a data-handling axes. null = inherit; resolved by
    # app/policy/compile.py::compile_policy, not here.
    model_input: str | None = None            # None = inherit (policy_mode preset)
    client_output: str | None = None          # None = inherit (policy_mode preset)
    content_integrity: str | None = None      # None = inherit (transformations_allowed)
    escalate_residency_on_detection: bool | None = None  # None = inherit (true)
    # --- P1b app-side data-handling requirements (design doc §3). null = no
    # constraint; resolved explicit-or-null by app/policy/compile.py (no
    # preset, no deployment default -- unlike the P1a axes above). Narrows
    # the candidate set only; never widens allowed_providers/onprem_only.
    allowed_regions: frozenset[str] | None = None       # None = no regional constraint
    require_no_retention: bool | None = None            # None = inherit (false)
    # B72: off | header | sticky; None = off. app/policy/trajectory.py.
    trajectory_mode: str | None = None
    # Pinned model aliases as sorted (alias, slug) pairs: a tuple keeps the
    # frozen view hashable. None = no aliases.
    model_aliases: tuple[tuple[str, str], ...] | None = None
    # B80: this app's own quality floors as sorted (workload, floor) pairs
    # (hashable, like model_aliases) and floor mode. None = inherit. Raise-only:
    # resolved against the deployment's floors elsewhere, never lowering them.
    quality_floors: tuple[tuple[str, float], ...] | None = None
    quality_floor_mode: str | None = None
    # B108: the Switchyard advisor for this app -- off | shadow | enforce, and
    # the share of `enforce` requests the proposal is applied to. None =
    # inherit (the deployment ceiling capped at `shadow`; rate 1.0). Resolved
    # by app/routing/adaptive.py. A routing preference, never placement or
    # protection (CLAUDE.md rule 2a): no policy axis reads it.
    adaptive_routing: str | None = None
    adaptive_routing_sample_rate: float | None = None
    # B81 step 2a: router-chosen reasoning effort -- off | shadow | enforce,
    # the share of `enforce` requests treated (0..1), and this app's own
    # {workload -> level} table as sorted pairs (hashable, like
    # quality_floors). None = inherit. Resolved, and any unparseable value
    # denied to `off`, by app/routing/effort.py::resolve_effort_policy. A
    # routing preference, never placement or protection (CLAUDE.md rule 2a).
    reasoning_effort_routing: str | None = None
    reasoning_effort_sample_rate: float | None = None
    reasoning_effort_workloads: tuple | None = None
    # Content guard (an input-side request blocker in step 2): the stored
    # config object, validated and compiled by app/policy/compile.py. None =
    # off; there is no deployment default and no preset. Kept out of repr
    # (rule values are operator patterns, never logged) and out of the hash
    # (a dict is unhashable; equality still compares it).
    content_guard: dict | None = field(default=None, repr=False, hash=False)
    # B95: the governance narrowings this app's clients may request
    # (`x-routeforge-governance`). The stored column as-is; None = not opted
    # in. Resolved (and an unparseable value denied to "not opted in") by
    # `governance_allowed()`. Out of the hash: a stored list is unhashable.
    governance_narrowings: object = field(default=None, hash=False)

    def alias_target(self, name: str) -> str | None:
        """The slug this app's alias `name` points at, or None if it has none."""
        for alias, slug in self.model_aliases or ():
            if alias == name:
                return slug
        return None

    def governance_allowed(self) -> frozenset[str] | None:
        """B95: the narrowing names this app may request, or None (not opted
        in). An unparseable stored value denies to None -- every header is
        refused -- never to "everything allowed"."""
        from app.policy.governance import resolve_opt_in
        return resolve_opt_in(self.governance_narrowings)[0]

    def version(self) -> str:
        """First 12 hex of sha256 over this app policy's decision-relevant
        fields. Stamped on every response (and trace) so a consumer — notably a
        client's own conformance probe — can tell whether a cached PASS/FAIL
        result predates a later policy change: the version differs the instant an
        operator edits residency, policy_mode (the protection posture — an app
        flipped to `passthrough` must never be unprotected invisibly),
        pii_detection, the denylist, the score floor, the value-shape exempt
        patterns, a tier/model/provider allowlist, or (when set) one of the
        P1a data-handling axes (model_input, client_output, content_integrity,
        escalate_residency_on_detection), or one of the P1b app-side
        requirements (allowed_regions, require_no_retention) -- all
        mutated out-of-band via the admin API, which is exactly what makes a
        stale probe indistinguishable from a live one without this). Sorted-key
        JSON → stable across boots for equal policy. Mirrors
        `app/config/loader.py::_policy_version` for routing.

        Scope note: this covers the per-app `AppPolicy` surface only. Custom
        recognizers / sensitivity rules live in the separate privacy *profile*
        and are not folded in here."""
        fields = {
            "residency": self.residency,
            "allowed_tiers": sorted(self.allowed_tiers) if self.allowed_tiers else None,
            "allowed_providers":
                sorted(self.allowed_providers) if self.allowed_providers else None,
            "allowed_models": sorted(self.allowed_models) if self.allowed_models else None,
            "max_spend_usd_per_day": self.max_spend_usd_per_day,
            "max_rpm": self.max_rpm,
            "compression_enabled": self.compression_enabled,
            "capture_io": self.capture_io,
            "policy_mode": self.policy_mode,
            "pii_detection": self.pii_detection,
            "stream_mode": self.stream_mode,
            "pii_entity_denylist":
                sorted(self.pii_entity_denylist) if self.pii_entity_denylist else None,
            "pii_score_threshold": self.pii_score_threshold,
            "pii_exempt_patterns":
                sorted(self.pii_exempt_patterns) if self.pii_exempt_patterns else None,
        }
        # Folded in only when set, so an unset cap leaves every existing app's
        # version hash unchanged (matches the field's null = inherit default).
        if self.max_cost_usd_per_request is not None:
            fields["max_cost_usd_per_request"] = self.max_cost_usd_per_request
        # P1a data-handling axes: same "fold in only when set" rule, so an app
        # with all four still-null columns hashes identically to before this
        # task landed them.
        if self.model_input is not None:
            fields["model_input"] = self.model_input
        if self.client_output is not None:
            fields["client_output"] = self.client_output
        if self.content_integrity is not None:
            fields["content_integrity"] = self.content_integrity
        if self.escalate_residency_on_detection is not None:
            fields["escalate_residency_on_detection"] = \
                self.escalate_residency_on_detection
        if self.trajectory_mode is not None:
            fields["trajectory_mode"] = self.trajectory_mode
        # B69: same "fold in only when set" rule.
        if self.tool_args_min_score is not None:
            fields["tool_args_min_score"] = self.tool_args_min_score
        # B122: the risk-floor bar changes which tier serves a request: same
        # "fold in only when set" rule.
        if self.risk_min_score is not None:
            fields["risk_min_score"] = self.risk_min_score
        # P1b data-handling requirements: same "fold in only when set" rule.
        if self.allowed_regions is not None:
            fields["allowed_regions"] = sorted(self.allowed_regions)
        if self.require_no_retention is not None:
            fields["require_no_retention"] = self.require_no_retention
        # Aliases change which model a request name means: same rule.
        if self.model_aliases is not None:
            fields["model_aliases"] = dict(self.model_aliases)
        # B80 floors change which model serves a request: same rule.
        if self.quality_floors is not None:
            fields["quality_floors"] = dict(self.quality_floors)
        if self.quality_floor_mode is not None:
            fields["quality_floor_mode"] = self.quality_floor_mode
        # B59/B64: admission limits and the cost-estimate stance change which
        # requests are admitted: same "fold in only when set" rule.
        if self.max_tpm is not None:
            fields["max_tpm"] = self.max_tpm
        if self.max_concurrent is not None:
            fields["max_concurrent"] = self.max_concurrent
        if self.cost_estimate_stance is not None:
            fields["cost_estimate_stance"] = self.cost_estimate_stance
        # B108: the advisor may change which tier serves a request: same rule.
        if self.adaptive_routing is not None:
            fields["adaptive_routing"] = self.adaptive_routing
        if self.adaptive_routing_sample_rate is not None:
            fields["adaptive_routing_sample_rate"] = self.adaptive_routing_sample_rate
        # B81 step 2a: the effort the router may send changes what a call
        # costs and returns: same rule. `workload_map` never raises, so a
        # hand-edited non-map row folds as its marker instead.
        if self.reasoning_effort_routing is not None:
            fields["reasoning_effort_routing"] = self.reasoning_effort_routing
        if self.reasoning_effort_sample_rate is not None:
            fields["reasoning_effort_sample_rate"] = self.reasoning_effort_sample_rate
        if self.reasoning_effort_workloads is not None:
            from app.routing.effort import workload_map  # lazy: avoid import cycle
            fields["reasoning_effort_workloads"] = workload_map(
                self.reasoning_effort_workloads)
        # Content guard: canonical JSON (key-order independent), same rule.
        # `total` so a corrupt stored value can never make version() raise.
        if self.content_guard is not None:
            fields["content_guard"] = canonical_json(self.content_guard, total=True)
        # B95: which narrowings a client may request changes what a call can
        # be: same "fold in only when set" rule (an empty opt-in IS set).
        if self.governance_narrowings is not None:
            allowed = self.governance_allowed()
            fields["governance_narrowings"] = (sorted(allowed) if allowed is not None
                                               else str(self.governance_narrowings))
        blob = json.dumps(fields, sort_keys=True, default=str)
        return hashlib.sha256(blob.encode()).hexdigest()[:12]


def _fs(v) -> frozenset[str] | None:
    return frozenset(v) if v else None


def alias_pairs(v) -> tuple[tuple[str, str], ...] | None:
    return tuple(sorted(v.items())) if v else None


def floor_pairs(v) -> tuple[tuple[str, float], ...] | None:
    """A {workload: floor} dict (or an already-paired list) as sorted pairs."""
    if not v:
        return None
    items = v.items() if isinstance(v, dict) else v
    return tuple(sorted((str(k), float(f)) for k, f in items))


_SCALARS = (str, int, float, bool, type(None))


def effort_pairs(v) -> tuple | None:
    """A stored {workload: level} map as sorted `(workload, level)` pairs, so
    the frozen view stays hashable. Never raises: a stored value that is not a
    map (a hand-edited JSON column) becomes the 1-tuple `(repr,)`, which no
    parser accepts, so the app denies to `off` (rule 5). A non-scalar level
    becomes its repr, which is no level either."""
    if v is None:
        return None
    if not isinstance(v, dict):
        return (repr(v),)
    return tuple(sorted(((str(k), lvl if isinstance(lvl, _SCALARS) else repr(lvl))
                         for k, lvl in v.items()), key=lambda kv: kv[0]))


def policy_view_from(app: Application) -> AppPolicyView:
    """Build the view from a loaded Application (its `policy` must be eagerly
    loaded). Residency falls back to the application's default when no policy
    row overrides it."""
    p = app.policy
    if p is None:
        return AppPolicyView(residency=app.default_residency)
    return AppPolicyView(
        residency=p.residency or app.default_residency,
        allowed_tiers=_fs(p.allowed_tiers),
        allowed_providers=_fs(p.allowed_providers),
        allowed_models=_fs(p.allowed_models),
        max_spend_usd_per_day=p.max_spend_usd_per_day,
        max_cost_usd_per_request=p.max_cost_usd_per_request,
        max_rpm=p.max_rpm,
        max_tpm=p.max_tpm,
        max_concurrent=p.max_concurrent,
        cost_estimate_stance=p.cost_estimate_stance,
        compression_enabled=p.compression_enabled,
        capture_io=p.capture_io,
        policy_mode=p.policy_mode,
        pii_detection=p.pii_detection,
        stream_mode=p.stream_mode,
        pii_entity_denylist=_fs(p.pii_entity_denylist),
        pii_score_threshold=p.pii_score_threshold,
        pii_exempt_patterns=_fs(p.pii_exempt_patterns),
        model_input=p.model_input,
        client_output=p.client_output,
        content_integrity=p.content_integrity,
        escalate_residency_on_detection=p.escalate_residency_on_detection,
        allowed_regions=_fs(p.allowed_regions),
        require_no_retention=p.require_no_retention,
        trajectory_mode=p.trajectory_mode,
        tool_args_min_score=p.tool_args_min_score,
        risk_min_score=p.risk_min_score,
        model_aliases=alias_pairs(p.model_aliases),
        quality_floors=floor_pairs(p.quality_floors),
        quality_floor_mode=p.quality_floor_mode,
        adaptive_routing=p.adaptive_routing,
        adaptive_routing_sample_rate=p.adaptive_routing_sample_rate,
        reasoning_effort_routing=p.reasoning_effort_routing,
        reasoning_effort_sample_rate=p.reasoning_effort_sample_rate,
        reasoning_effort_workloads=effort_pairs(p.reasoning_effort_workloads),
        # NULL (every pre-guard row) reads as None: guard off.
        content_guard=p.content_guard,
        # B95: NULL (every pre-B95 row) = not opted in.
        governance_narrowings=p.governance_narrowings,
    )


async def load_policy_view(session: AsyncSession, app_id: str) -> AppPolicyView | None:
    """Load an application's policy view by id (admin/side uses). None if the
    application does not exist."""
    stmt = (select(Application)
            .where(Application.id == app_id)
            .options(selectinload(Application.policy)))
    app = (await session.execute(stmt)).scalar_one_or_none()
    return policy_view_from(app) if app is not None else None


async def day_spend_usd(session: AsyncSession, app_id: str) -> float:
    """Sum of today's (UTC) spend for an application: `cost_usd` on EVERY row,
    whatever its status (B139). Each usage-row writer sets `cost_usd` to what
    the request actually spent -- a served request its full cost; a request
    served and then refused (`verify_failed`, an output-check 503) or
    abandoned after the model answered, the model's cost plus any content
    guard spend (spec 5.7); a guard-only refusal its guard spend
    (`cost_usd == guard_cost_usd`); a budget, rate-limit or pre-model refusal
    0 -- so summing it counts every dollar once. Before B139 a non-`ok` row
    counted only `guard_cost_usd`, which left a refused answer's model cost
    out of the budget."""
    start = dt.datetime.now(dt.timezone.utc).replace(
        hour=0, minute=0, second=0, microsecond=0)
    stmt = select(func.coalesce(func.sum(UsageRecord.cost_usd), 0.0)).where(
        UsageRecord.application_id == app_id,
        UsageRecord.ts >= start,
    )
    return float((await session.execute(stmt)).scalar_one())
