import datetime
import logging
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.policy.enums import TOOL_ARGS_BAR_TYPES_DEFAULT
from app.prompts.store import PromptArtifact


class PoolCandidate(BaseModel):
    name: str
    provider: str
    tier: str
    # Human-facing model name shown in the UI (e.g. "Qwen2.5-7B-Instruct (local)").
    # `name` stays the stable slug that pricing/tier lookups and the served vLLM
    # model id key on — never render `name` to customers, never route on this.
    display_name: str | None = None
    # Downstream LiteLLM model id when it differs from the routing slug (cloud
    # deployment/model names). Defaults to f"{provider_prefix}/{name}" in the
    # backend. onprem's served-model-name == `name`, so it needs no override.
    litellm_model: str | None = None
    # Published quality snapshot in [0,1] (e.g. normalized Artificial Analysis
    # Intelligence Index / 100). Optional: unset means the resolver falls to the
    # tier_default rung. Populating this is an onboarding activity (spec §9/§13);
    # the shipped demo leaves it unset so routing stays a tier-default regression.
    quality: float | None = None
    # --- P1b endpoint data-handling declarations (design doc §2). On a static
    # routing.yaml model_pool entry these three are the per-model DECLARATION
    # (unset = "not declared here"); they are never verified, only recorded
    # and later enforced against. `ModelRegistry.effective_pool()` is the one
    # place that RESOLVES them (per-model value, else the provider default
    # from serving.yaml, else "unknown") and overwrites these same fields with
    # the resolved, never-None result plus `data_handling_source` -- no other
    # consumer should re-derive the resolution.
    region: str | None = None                  # lowercase token (e.g. us/eu/de/onprem), or "unknown"
    prompt_retention: str | None = None         # none | retained | unknown
    accepts_raw_sensitive: str | None = None    # "true" | "false" | "unknown"
    # field -> "model" | "provider_default" | "unknown". Populated only by
    # effective_pool()'s resolution; empty on a raw/unresolved PoolCandidate.
    data_handling_source: dict[str, str] = Field(default_factory=dict)
    # The model's real context window in tokens, when known. Populated for
    # onboarded rows from the endpoint's own `max_model_len` or the operator's
    # value (B50); always None for static YAML cloud entries, which declare
    # none. Published on GET /v1/models, never used to gate a request --
    # RouteForge still does not pre-check prompt size (see B36).
    context_window: int | None = None
    # B81: the reasoning-effort levels this model is DECLARED to support (an
    # operator's onboarding declaration; never probed or verified). None =
    # not declared = unknown: eligible for every request, effort forwarded
    # as-is. app/policy/feasible.py excludes a declared model for a request
    # whose effort the declaration leaves out.
    reasoning_efforts: tuple[str, ...] | None = None


class PromptOptCfg(BaseModel):
    """Feature 3 (DSPy prompt-optimization) Task 1: managed-prompt substrate.
    Home for the step-4 router's classifier pin today, and for any future
    routed-prompt pin (verify/judge, etc.) -- one block, owned here (routing
    input), never restated in another YAML. `enabled` is OFF here on purpose:
    Task 2 wires the LLM classifier that reads it; this task activates
    nothing."""
    enabled: bool = False           # master switch (Task 2 LLM classifier reads this)
    artifacts_dir: str = "config/prompts"
    active: dict[str, str] = {}     # prompt_id -> pinned label (the human-gate pin)


class SignalsCfg(BaseModel):
    """Measured routing signals (P2a). Owned by routing.yaml only."""
    enabled: bool = True
    # Latency used for a model with no usable measurement, per canonical tier.
    # These defaults are NOT arbitrary: with `latency_scale_ms` 1000 they make
    # the normalized latency term evaluate to 0.2/0.5/1.0 -- byte-identical to
    # the pre-P2a hardcoded `_L` table -- so an empty SignalStore reproduces
    # today's scores exactly. Changing either without the other breaks that
    # identity property (spec §6.2).
    #
    # Deliberately NOT the same numbers as
    # app/gateway/backends/base.py::TIER_LATENCY_MS (200/500/2000, test-fake-
    # only) -- this table's `frontier` is 1000, not 2000. Production and
    # test-only tables, on purpose; do not "fix" the discrepancy (spec §9).
    tier_latency_ms: dict[str, float] = Field(
        default_factory=lambda: {"cheap": 200.0, "mid": 500.0, "frontier": 1000.0})
    latency_scale_ms: float = 1000.0
    # Ceiling on the normalized latency term, so one pathologically slow
    # endpoint cannot swamp quality and cost entirely.
    max_latency_norm: float = 3.0
    # Wall-clock half-life for availability's decay back toward 1.0.
    half_life_s: float = 900.0
    # Observations required before a signal is reported as `measured`.
    min_samples: int = 5
    # A latency observation older than this is no longer a measurement.
    staleness_s: float = 3600.0
    seed_window_hours: int = 24
    # EWMA smoothing floor. Early on, alpha = 1/(n+1) behaves as a running
    # mean; once n exceeds 1/alpha_floor it becomes a fixed-width EWMA.
    alpha_floor: float = 0.1
    # Observation-log writer (signal hardening, spec §3.3/§7). The sink buffers
    # observations in memory; a lifespan task flushes them every
    # `flush_interval_s`. `max_buffer` bounds memory if the DB is unreachable
    # (oldest dropped). `max_seed_obs_per_model` caps boot replay: with
    # alpha_floor 0.1 the 200th-oldest observation weighs ~0.9**191, i.e.
    # nothing (spec §3.5).
    flush_interval_s: float = 5.0
    max_buffer: int = 10000
    max_seed_obs_per_model: int = 200


class BreakerCfg(BaseModel):
    """Per-endpoint circuit breaker (step 7; app/gateway/breaker.py). The
    routing breaker is owned by routing.yaml (`breaker`); the content guard's
    separate instance (B132) by serving.yaml (`policy.content_guard_breaker`).
    `enabled: false` makes the breaker's open set always empty -- exactly the
    pre-breaker behaviour, and the control arm."""
    enabled: bool = True
    # Consecutive endpoint-unhealth failures (counts_as_endpoint_unhealth)
    # that open the circuit. Any success resets the count.
    failure_threshold: int = 3
    # First open period; doubles on every failed half-open trial, capped below.
    cooldown_s: float = 30.0
    max_cooldown_s: float = 300.0


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def breaker_cfg_or_raw(v: Any) -> Any:
    """A `BreakerCfg` when `v` is a mapping of known keys with exactly-typed
    values; otherwise `v` unchanged, so the config lint can NAME the bad value
    (CONTENT_GUARD_LIMIT_OUT_OF_RANGE) instead of pydantic failing the load or
    coercing it ("3" -> 3, true -> 1). Ranges are the lint's job."""
    if isinstance(v, BreakerCfg):
        return v
    if not isinstance(v, dict) or not set(v) <= set(BreakerCfg.model_fields):
        return v
    if "enabled" in v and not isinstance(v["enabled"], bool):
        return v
    if "failure_threshold" in v and (
            not isinstance(v["failure_threshold"], int)
            or isinstance(v["failure_threshold"], bool)):
        return v
    for k in ("cooldown_s", "max_cooldown_s"):
        if k in v and not _is_num(v[k]):
            return v
    return BreakerCfg(**v)


QUALITY_FLOOR_MODES = ("off", "shadow", "enforce")


class QualityFloorsCfg(BaseModel):
    """B80 quality-floor routing: deployment default mode and per-workload
    floors (calibrated quality lower bound, in (0, 1]). Validated by the
    config lint, not here, so a bad value is a named boot failure."""
    mode: str = "off"
    workloads: dict[str, float] = {}

    @field_validator("mode", mode="before")
    @classmethod
    def _yaml_bool_mode(cls, v):
        # YAML 1.1 reads bare `off`/`on` as booleans. `off` is what the
        # operator meant; `on` becomes "on" so lint names it as unknown.
        if v is False:
            return "off"
        if v is True:
            return "on"
        return v


class EffortLevelsCfg(BaseModel):
    """B81 step 2a: the level range the router may pick from, bounds inclusive,
    ordered by `app.models.REASONING_EFFORTS`. The default never picks `none`
    or `minimal` (reasoning off) nor `xhigh`/`max` (unbounded spend)."""
    min: str = "low"
    max: str = "high"


class ReasoningEffortRoutingCfg(BaseModel):
    """B81 step 2a: router-chosen reasoning effort. An absent block means `off`.

    `mode` is the deployment CEILING (the B108 matrix): an app's effective mode
    is min(ceiling, the app's `reasoning_effort_routing`), ordered off < shadow
    < enforce, and an app with no setting is capped at `shadow`
    (app/routing/effort.py). `default` is the level for an opted-in request
    whose workload has no table entry; `None` = abstain. A routing preference
    only (CLAUDE.md rule 2a): no placement or protection axis reads it.
    Validated by the config lint (REASONING_EFFORT_*), not here, so a bad
    value is a named boot failure.
    """
    mode: str = "off"
    levels: EffortLevelsCfg = EffortLevelsCfg()
    default: str | None = None
    workloads: dict[str, str] = {}
    escalate_effort_first: bool = False

    @field_validator("mode", mode="before")
    @classmethod
    def _yaml_bool_mode(cls, v):
        # Same as QualityFloorsCfg: bare `off` is a YAML boolean.
        if v is False:
            return "off"
        if v is True:
            return "on"
        return v


class SwitchyardCfg(BaseModel):
    """Optional NVIDIA Switchyard advisor (B100). An absent block means `off`.

    `mode` is the deployment CEILING (B108): each app's effective mode is
    min(ceiling, the app's `adaptive_routing`), ordered off < shadow <
    enforce, and an app with no setting is capped at `shadow`
    (app/routing/adaptive.py). `shadow` (B105) records the advisor's proposal
    and never acts on it; `enforce` passes it to `Router.select` as
    `advisor_tier` for apps explicitly set to `enforce`. The config lint
    (SWITCHYARD_*) checks the install and the algorithm only when
    `mode != off`.
    """
    # Quoted `off` in YAML: a bare `off` is a boolean (see QualityFloorsCfg).
    mode: Literal["off", "shadow", "enforce"] = "off"
    algorithm: str = "stage_router"
    picker: Literal["efficient_first", "capable_first"] = "efficient_first"
    confidence_threshold: float = Field(default=0.5, ge=0.0, le=1.0)
    timeout_ms: int = Field(default=20, gt=0)
    classifier: dict | None = None
    # B103 (design §3): the tier a `capable` proposal maps to. `efficient`
    # always maps to `cheap`. The router still applies the risk floor and the
    # best-allowed clamp afterwards; this only caps the advisor's own ask.
    capable_tier: Literal["mid", "frontier"] = "frontier"

    @field_validator("mode", mode="before")
    @classmethod
    def _yaml_bool_mode(cls, v):
        if v is False:
            return "off"
        return v


class RoutingCfg(BaseModel):
    tiers: list[str]
    score_on: str
    weights: dict[str, float]
    # Tier-default rung of the quality ladder — the fallback quality for any
    # model with no published/calibrated/customer score. Promoted from the old
    # hardcoded router `_Q`. One value per canonical tier (config lint enforces
    # full coverage and the [0,1] range). Owned here (routing input), never in
    # pricing.yaml.
    tier_quality: dict[str, float]
    complexity_thresholds: dict[str, float]
    confidence_escalation_threshold: float
    # Softening applied to a real backend's mean-token-logprob before it becomes
    # a [0,1] confidence: confidence = exp(mean_logprob / T). T=1 is the raw
    # geometric-mean token probability (systematically ~0.4-0.6 even for fluent
    # answers, so it trips the escalation threshold on nearly every response —
    # see routeforge-router-targets-mid). T>1 calibrates it so only genuinely
    # high-perplexity answers fall below the threshold. Ignored by the mock
    # backend (its confidence is seeded/persona-driven, not logprob-derived).
    confidence_logprob_temperature: float = 1.0
    max_escalations: int
    # Failure-driven lateral model switch: on a retryable backend failure the
    # gateway excludes the failed model and re-selects -- a same-tier peer first,
    # escalating only when the tier empties. This bounds those retries. 0 makes a
    # single failure terminal (no lateral retry). Owned here (routing input).
    max_failover_attempts: int = 2
    risk_floors: dict[str, str]
    model_pool: list[PoolCandidate]
    fallback: dict[str, int]
    prompt_opt: PromptOptCfg = PromptOptCfg()
    # Step-6 scoring strategy name (app/routing/strategy.py's `_STRATEGIES`
    # registry). Owned here only -- the config lint rejects an unknown name at
    # boot (never a silent fallback to "default").
    strategy: str = "default"
    # P2a measured routing signals. Owned here (routing input), never restated.
    signals: SignalsCfg = SignalsCfg()
    # Step-7 endpoint circuit breaker. Owned here (routing input), never restated.
    breaker: BreakerCfg = BreakerCfg()
    # P2b-3 offline quality calibration: how often (seconds) the boot-time
    # background loop re-reads `store.load_quality_overrides` into the shared
    # QualityResolver snapshot. Single-owned here; the config lint rejects a
    # non-positive value (QUALITY_REFRESH_NOT_POSITIVE).
    quality_refresh_s: float = 60.0
    quality_floors: QualityFloorsCfg = QualityFloorsCfg()
    # Optional Switchyard advisor (B100). Step-6 policy, so routing owns it.
    switchyard: SwitchyardCfg = SwitchyardCfg()
    # B81 step 2a: router-chosen reasoning effort. Routing content, so it is
    # owned here and folds into routing_policy_version when present.
    reasoning_effort_routing: ReasoningEffortRoutingCfg = ReasoningEffortRoutingCfg()

    @model_validator(mode="before")
    @classmethod
    def _rename_capacity_weight(cls, data):
        """`capacity` -> `availability` (P2a).

        The old term added the SAME constant to every candidate, so it
        cancelled out of the ordering and never influenced a routing
        decision. It is renamed because true capacity -- queue depth,
        admission pressure -- is unobservable across an OpenAI-compatible
        boundary; what RouteForge can observe is whether calls have been
        succeeding, which is availability.

        The alias is accepted so no deployed routing.yaml fails to boot:
        `weights["capacity"]` is renamed to `weights["availability"]` (an
        explicit `availability` wins over a stale `capacity` alias) and the
        `capacity` key is dropped. `app/routing/strategy.py` reads
        `weights["availability"]` only.
        """
        if not isinstance(data, dict):
            return data
        weights = data.get("weights")
        if not isinstance(weights, dict):
            return data
        weights = dict(weights)
        if "capacity" in weights:
            legacy = weights.pop("capacity")
            had_explicit_availability = "availability" in weights
            weights.setdefault("availability", legacy)
            if not had_explicit_availability:
                logging.getLogger(__name__).warning(
                    "routing.yaml: weights.capacity is deprecated; rename it "
                    "to weights.availability (the old term never affected "
                    "ranking)")
        data = {**data, "weights": weights}
        return data


class SensitivityRule(BaseModel):
    entities: list[str]
    sensitivity: str
    residency: str
    risk_class: str
    require_verification: bool


class TenantCfg(BaseModel):
    display_name: str
    default_residency: str


class PolicyCfg(BaseModel):
    sensitivity_scale: list[str]
    default_sensitivity: str
    sensitivity_rules: list[SensitivityRule]
    budgets: dict[str, float]
    tenants: dict[str, TenantCfg]


class PriceCfg(BaseModel):
    input: float
    output: float
    tier: str
    provider: str
    # USD/1M for prompt tokens the provider served from ITS OWN prompt cache
    # (`usage.prompt_tokens_details.cached_tokens`). None = undeclared, and an
    # undeclared rate bills cached tokens at the full `input` rate --
    # RouteForge never invents a discount an operator did not declare. On-prem
    # endpoints normally declare this EQUAL to `input`: a vLLM prefix-cache hit
    # saves latency, not GPU amortization.
    cached_input: float | None = None
    # Operator-maintained: the date this price was last checked against the
    # provider's price list. Optional; RouteForge never fetches or verifies it.
    as_of: datetime.date | None = None


class PricingCfg(BaseModel):
    models: dict[str, PriceCfg]
    baseline_model: str
    # Date the savings baseline's price was last checked (operator-maintained).
    baseline_as_of: datetime.date | None = None
    # Age in days after which a dated price counts as stale (read by alerts).
    pricing_stale_days: int = Field(30, ge=1)


class ProviderCfg(BaseModel):
    enabled: bool
    # LiteLLM connection (transport owner: serving.yaml). `litellm_prefix` is the
    # LiteLLM provider route (openai | azure | bedrock). The *_env fields name the
    # environment variables holding creds/endpoints (values never in config —
    # secrets via .env only). onprem derives its api_base per-model from the
    # ModelRegistry (onboarded at runtime — routeForge deploys nothing), so it
    # needs only a key env; bedrock reads standard AWS_* env, so it needs neither.
    litellm_prefix: str | None = None
    api_base_env: str | None = None
    api_key_env: str | None = None
    api_version_env: str | None = None
    # --- P1b endpoint data-handling provider defaults (design doc §2). Fall
    # back for any per-model value left unset on an onboarded row or a
    # routing.yaml model_pool entry; unset here too resolves to "unknown" in
    # ModelRegistry.effective_pool(). Declarations, not verified facts.
    region: str | None = None                  # lowercase token, e.g. us/eu/de/onprem
    prompt_retention: str | None = None         # none | retained | unknown
    accepts_raw_sensitive: str | None = None    # "true" | "false" | "unknown"
    # --- B140 session forwarding (meaningful for `onprem` only; ignored for
    # cloud providers, which never receive a session id). The application-scoped opaque session key (derived from the client's x-routeforge-session)
    # is sent on every on-prem call under each of these
    # header names, so the operator's serving router (vLLM production-stack
    # router, SGLang Model Gateway, vLLM Router, Dynamo, Istio consistent-hash)
    # can keep one session on one replica. Empty list = no headers. Each name
    # must be a valid HTTP token, not a reserved hop/auth header, and unique
    # case-insensitively (config lint SESSION_HEADER_INVALID / _RESERVED / _DUPLICATE).
    session_headers: list[str] = Field(default_factory=lambda: [
        "x-routeforge-session", "X-SMG-Routing-Key", "X-Dynamo-Session-ID"])
    # Also set the OpenAI `user` body field to that session key (default off:
    # some servers log or meter `user`).
    session_user_field: bool = False


class LangfuseCfg(BaseModel):
    enabled: bool
    host: str  # in-cluster URL for OTLP export (e.g. http://langfuse-web:3000)
    redact_on_export: bool
    # Eval-capture switch for request/response I/O attached to the serving.request
    # root span (current contract in
    # docs/reference/per-app-config.md). `off` = today's behaviour (no I/O
    # captured — the demo default, keeps rule 2 intact). `redacted` = attach
    # redact()'d prompt/completion (entity VALUES masked to <TYPE>; structure kept,
    # eval-usable, no raw PII). `full` = raw prompt/completion for eval — gated by
    # the config lint to a residency-local Langfuse (rejected when any tenant is
    # onprem_only; see app/config/lint.py) and NOT redacted on egress for the I/O
    # keys (see app/obs/otel.py _capture_io_full). Owned here (observability infra).
    capture_io: str = "off"  # off | redacted | full
    project_id: str = "demo-project"  # for building trace deep-link URLs for the UI
    # Browser-reachable Langfuse URL for the UI deep-link (e.g. a NodePort/ingress).
    # `host` is in-cluster and unreachable from the user's browser; when this is unset
    # the deep-link falls back to `host`.
    public_host: str | None = None
    public_key: str | None = None
    secret_key: str | None = None
    # B15(c): automatic per-app project provisioning via Langfuse's
    # organization-scoped API (an Enterprise-Edition feature on self-hosted
    # Langfuse). Both off by default. `provision_projects` enables the explicit
    # admin action (POST /admin/applications/{id}/langfuse/provision) and the
    # console button; `provision_on_create` also runs it when an app is created
    # and needs `provision_projects` (lint). The org key is read from the env
    # vars NAMED here -- never put the key itself in config.
    provision_projects: bool = False
    provision_on_create: bool = False
    org_public_key_env: str = "LANGFUSE_ORG_PUBLIC_KEY"
    org_secret_key_env: str = "LANGFUSE_ORG_SECRET_KEY"


class ObservabilityCfg(BaseModel):
    langfuse: LangfuseCfg


class BypassCfg(BaseModel):
    high_risk: bool
    restricted_sensitivity: bool
    user_prompt: bool

class CCRCfg(BaseModel):
    enabled: bool
    residency: str
    ttl_hours: int
    export_to_telemetry: bool

class ContextOptimizationCfg(BaseModel):
    enabled: bool
    mode: str
    min_tokens: int
    bypass_on: BypassCfg
    ccr: CCRCfg
    cache_alignment: bool


class MemoryCfg(BaseModel):
    """Feature 5 (Task 1) — persistent memory substrate config. CCR-class
    residency posture (CLAUDE.md rule 6): local-only, enforced TTL, never
    exported. Default OFF; Task 1 adds NO pipeline wiring, so flipping this
    to true still has no effect on a request until Task 2 wires read/write
    in. See docs/architecture/specs/persistent-memory-residency-spec.md."""
    enabled: bool = False
    residency: str = "local_only"
    ttl_hours: int = 24
    export_to_telemetry: bool = False
    max_recall: int = 3          # most-recent-first cap per tenant partition
    min_tokens: int = 0          # small-request bypass knob (like compression's min_tokens)
    # Reuses the compression BypassCfg shape for parity — `user_prompt` has no
    # meaning for memory recall (no "live prompt" to protect) and is unused
    # until Task 2 wires bypass logic in; kept for one coherent bypass shape
    # across the two step-5 levers rather than inventing a second one.
    bypass_on: BypassCfg = BypassCfg(
        high_risk=True, restricted_sensitivity=True, user_prompt=False)
class SemanticCacheCfg(BaseModel):
    """Feature #6 -- infra switch only, mirrors context_optimization's
    placement/shape. Default OFF (C7): with enabled=false nothing in the
    pipeline constructs a DeterministicSemanticCache (Task 1 wires no
    pipeline code at all). See
    docs/architecture/specs/semantic-cache-residency-spec.md."""
    enabled: bool = False
    residency: str = "local_only"     # lint-enforced when enabled -- CLAUDE.md rule 6
    ttl_hours: int = 24                # lint-enforced > 0 when enabled
    export_to_telemetry: bool = False  # lint-enforced when enabled
    max_entries: int = 0               # 0 = unbounded beyond TTL (a size cap is optional)
    # Reuses BypassCfg's shape for config-shape parity with
    # context_optimization.bypass_on. `user_prompt` is IGNORED here -- it only
    # means something for per-message compression treatment ("don't compress
    # the live question"); a cache check/store is a whole-request decision,
    # not a per-message one. Kept in the shape so operators don't have to
    # learn a second bypass schema. Defaulted so the whole block is optional
    # (see ServingCfg.semantic_cache) — an upgrade whose mounted serving.yaml
    # predates this feature must still boot.
    bypass_on: BypassCfg = BypassCfg(
        high_risk=True, restricted_sensitivity=True, user_prompt=True)
    # Deferred embedding seam (C8): a future SemanticCacheBackend behind this
    # value. "off" is the only meaningful value today -- inert placeholder,
    # nothing reads it to construct anything. No embedding library is
    # imported anywhere in this codebase.
    embedding: str = "off"


#: B119: the detector executor's default per-lane bound on waiting jobs, and
#: the range the config lint accepts (DETECTOR_EXECUTOR_INVALID).
DETECTOR_MAX_QUEUED_DEFAULT = 64
DETECTOR_MAX_QUEUED_RANGE = (1, 4096)
#: B119 review: the stream lane is opt-in (memory: one more spaCy model per
#: Presidio engine).
DETECTOR_STREAM_LANE_DEFAULT = False


class DetectorExecutorCfg(BaseModel):
    """B119: the detector executor (app/policy/detector_pool.py). Infra, so
    serving.yaml owns it. `max_queued` is the per-executor bound on WAITING
    jobs a request's entry hop (the gate) may join before it is refused
    fail-closed with a 503 `detector_overloaded`; `stream_lane` (opt-in,
    default false) gives each stream-capable engine (Presidio) a second lane,
    with its own engine replica, for `incremental_verify` deltas. An unknown
    key is kept (`extra="allow"`) so the lint can name it. Typed Any on purpose, like the
    content guard limits: a bad value must reach the lint to be named
    (DETECTOR_EXECUTOR_INVALID), not fail pydantic validation (or be coerced)
    at load. Defaulted so an older serving.yaml without the block boots."""
    model_config = ConfigDict(extra="allow")   # unknown keys reach the lint

    max_queued: Any = DETECTOR_MAX_QUEUED_DEFAULT
    stream_lane: Any = DETECTOR_STREAM_LANE_DEFAULT


class OutcomesCfg(BaseModel):
    """P2b-2 routing outcome records (app/apps/outcomes.py). Infra switch, so
    serving.yaml owns it. `enabled: false` writes nothing and changes nothing
    else."""
    enabled: bool = True
    retention_days: float = 90.0


class ModelLivenessCfg(BaseModel):
    """B156: the periodic, observational liveness check of onboarded on-prem
    models (app/apps/liveness.py). Infra, so serving.yaml owns it.
    `enabled: false` starts no loop. Typed Any and `extra="allow"` like
    `DetectorExecutorCfg`: a bad value or an unknown key must reach the lint
    to be named (MODEL_LIVENESS_INVALID), not fail pydantic at load.
    Defaulted so an older serving.yaml without the block boots."""
    model_config = ConfigDict(extra="allow")   # unknown keys reach the lint

    enabled: Any = True
    interval_s: Any = 300
    timeout_s: Any = 5
    max_concurrency: Any = 4


class ServingCfg(BaseModel):
    providers: dict[str, ProviderCfg]
    pii_detection: str
    # Deployment ceiling: whether a per-app policy write may set pii_detection
    # to a weaker mode ("off"/"regex") than the global default at all. A
    # locked-down deployment sets this false so no app can weaken PII
    # detection regardless of its residency/capture_io state (admin_routes.
    # set_policy write-time clamp). Default true.
    allow_app_pii_downgrade: bool
    # Deployment-wide default protection posture (app.policy.enums.POLICY_MODES).
    # An app whose AppPolicy.policy_mode is null inherits this, so an install
    # where no customer wants PII checks sets it once instead of per app.
    # Defaulted for the same reason as `semantic_cache` below: a mounted
    # serving.yaml that predates this feature has no such key, and a required
    # field would KeyError every existing deployment on upgrade.
    default_policy_mode: str = "enforced"
    # Deployment ceiling, mirroring allow_app_pii_downgrade: whether ANY app may
    # resolve to "passthrough" at all. false = locked-down deployment where the
    # gate always runs, regardless of an app's own policy_mode or the default
    # above. Defaulted (true) for the upgrade-safety reason given above.
    allow_app_passthrough: bool = True
    # B69: deployment default for the tool-argument bar -- the minimum
    # detector score a span inside tool-call `function.arguments` needs to be
    # rewritten. Per-app `AppPolicy.tool_args_min_score` overrides it either
    # way; range [0, 1] is checked by the config lint
    # (TOOL_ARGS_MIN_SCORE_OUT_OF_RANGE). Defaulted for the upgrade-safety
    # reason given above.
    tool_args_min_score: float = 0.5
    # B122: deployment CEILING on the per-app `risk_min_score` axis -- the
    # highest bar any app may set below which a span of a
    # `tool_args_bar_types` type is ignored when deriving the request's risk
    # floor (tier). 0.0 = the axis is disabled (no app may raise it), like
    # `allow_app_pii_downgrade: false`. Range [0, 1] is checked by the config
    # lint (MAX_RISK_MIN_SCORE_OUT_OF_RANGE); typed Any so a junk value
    # reaches the lint, and anything unparseable denies to 0.0 in
    # `compile_policy`. Defaulted for upgrade safety.
    max_risk_min_score: Any = 0.0
    # Content guard deployment limits (docs/reference/content-guard.md): the
    # per-layer call timeout, the max characters scanned per request, and the
    # max chunks that scan is split into. Ranges are checked by the config
    # lint (CONTENT_GUARD_LIMIT_OUT_OF_RANGE). Defaulted for upgrade safety.
    # Typed Any on purpose: a non-integer must reach the lint to be named,
    # not fail pydantic validation (or be coerced) at load.
    content_guard_timeout_ms: Any = 2000
    content_guard_max_scan_chars: Any = 16000
    content_guard_max_chunks: Any = 8
    # B132: the content guard's own circuit breaker (a separate instance from
    # routing's `breaker`): consecutive failed guard-layer evaluations open a
    # guard endpoint's circuit, and while open the layer fails closed without
    # a call. A BreakerCfg once valid; a malformed value stays raw (Any) so
    # the lint names it (CONTENT_GUARD_LIMIT_OUT_OF_RANGE). Defaulted for
    # upgrade safety.
    content_guard_breaker: Any = Field(default_factory=BreakerCfg)
    # B131: the deployment ceiling on guard mode (`off | monitor | enforce`):
    # `compile_policy` raises every app's guard mode, and every per-category
    # action, to at least this. A value that is not one of the three strings
    # (YAML reads a bare `off` as false) denies to `enforce` and is a named
    # lint failure (CONTENT_GUARD_REQUIRED_INVALID). Typed Any so a junk value
    # reaches the lint. Defaulted (`off`, today's behaviour) for upgrade safety.
    content_guard_required: Any = "off"
    # B131: deployment-level named guard configs, the same schema as an app's
    # `content_guard` (validated by the same parser at boot,
    # CONTENT_GUARD_PRESET_INVALID). An app references one with
    # `content_guard: {preset: <name>, ...overrides}`.
    content_guard_presets: Any = Field(default_factory=dict)
    # B131: the preset an app with NO guard config runs when the ceiling is
    # not `off`. Required then (CONTENT_GUARD_CEILING_NEEDS_DEFAULT_PRESET).
    content_guard_default_preset: Any = None
    # B69: the entity types the tool-argument bar applies to at all. Every
    # other type is always rewritten inside tool-call arguments. Never a
    # PROTECTED type (config lint, TOOL_ARGS_BAR_TYPE_PROTECTED).
    tool_args_bar_types: list = Field(
        default_factory=lambda: list(TOOL_ARGS_BAR_TYPES_DEFAULT))
    reject_stream_requests: bool
    stream_keepalive_s: float = Field(5.0, gt=0)
    # Derive a stable per-conversation session id (auto-<24 hex>) when the
    # client sends no x-routeforge-session header. Defaulted (true) for the
    # same upgrade-safety reason as stream_keepalive_s above: a mounted
    # serving.yaml that predates this feature has no such key.
    derive_session_id: bool = True
    # B86: per-process token cache TTL, seconds (app/apps/auth_cache.py).
    # 0 disables it. Defaulted for the upgrade-safety reason above; a negative
    # value is a named lint error (AUTH_CACHE_TTL_NEGATIVE), not a load error.
    auth_cache_ttl_s: float = 5.0
    # B86: console snapshot flush interval, seconds (app/apps/snapshot_writer.py).
    # Env-only (SP_SNAPSHOT_FLUSH_S), like SP_SNAPSHOT_CAPACITY. An unparseable
    # value loads as NaN so the lint can name it (SNAPSHOT_FLUSH_INTERVAL_INVALID)
    # instead of the import crashing.
    snapshot_flush_s: float = 1.0
    context_optimization: ContextOptimizationCfg
    memory: MemoryCfg = MemoryCfg()
    # Optional/defaulted like `memory` and `context_optimization`: a mounted
    # serving.yaml that predates feature #6 has no semantic_cache: block, and a
    # required field here would KeyError every existing deployment on upgrade.
    semantic_cache: SemanticCacheCfg = SemanticCacheCfg()
    # P2b-2 routing outcome records. Defaulted like memory/semantic_cache: a
    # mounted serving.yaml that predates this feature has no `outcomes:`
    # block, and a required field here would KeyError every existing
    # deployment on upgrade.
    outcomes: OutcomesCfg = OutcomesCfg()
    # B119: the detector executor's admission bound and stream lane.
    # Defaulted like `outcomes`: an older serving.yaml has no such block.
    detector_executor: DetectorExecutorCfg = DetectorExecutorCfg()
    # B156: model liveness. Defaulted like `outcomes`: an older serving.yaml
    # has no such block.
    model_liveness: ModelLivenessCfg = ModelLivenessCfg()
    observability: ObservabilityCfg

    @field_validator("content_guard_breaker", mode="before")
    @classmethod
    def _content_guard_breaker(cls, v: Any) -> Any:
        return breaker_cfg_or_raw(v)


class Settings(BaseModel):
    serving: ServingCfg
    routing: RoutingCfg
    policy: PolicyCfg
    pricing: PricingCfg
    # Feature 3 F3: short content hash of routing.yaml + pricing.yaml (the
    # scoring weights, thresholds, tiers, pool, and prices that determine a
    # routing decision). Stamped on every trace as sp.routing_policy_version so
    # decisions can later be grouped by the exact policy that produced them
    # (rlhf-readiness F3). Automatic -- no manual semver.
    routing_policy_version: str = ""
    # Feature 3 (DSPy prompt-optimization) Task 1: sha256[:12] over the active
    # managed-prompt texts (routing.prompt_opt.active), mirroring
    # routing_policy_version's shape/empty-default exactly. Stamped on every
    # trace as sp.prompt_version when non-empty. `active_prompts` is the
    # already-resolved artifact set so downstream readers (Task 2's
    # classifier) don't need to re-read from disk.
    prompt_version: str = ""
    active_prompts: dict[str, PromptArtifact] = {}
    # B91: top-level keys each raw YAML file carried (after the overlay merge),
    # keyed by file name ("serving" | "policy" | "routing" | "pricing"). The
    # models above drop unknown keys, so the one-owner-per-concern lint can only
    # see a misplaced key here. Empty (check skipped) for a hand-built Settings.
    config_keys: dict[str, list[str]] = {}
