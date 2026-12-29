"""SQLAlchemy ORM models for the application layer.

All five tables are defined now (schema-complete) even though Phase 1 only
exercises applications / tokens / usage — there is no migration tool yet, so
`Base.metadata.create_all` is the single source of the schema. Later phases fill
in policy, admin auth, and per-app Langfuse columns without a migration.

Never stores prompt/answer text — usage rows keep the same redaction guarantee
as the rest of the system (types only, no PII, no CCR contents).
"""
from __future__ import annotations

import datetime as dt

from sqlalchemy import (
    JSON,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.apps.db import Base


def utcnow() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


class Application(Base):
    """A client application (a.k.a. tenant). `id` is a stable slug used as the
    `application_id` on traces and usage rows and as the key into
    `policy.yaml` tenants."""

    __tablename__ = "applications"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    owner_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|archived
    default_residency: Mapped[str] = mapped_column(String(32), default="any")

    # Per-app Langfuse project (Phase 5). secret key is encrypted at rest.
    langfuse_project_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    langfuse_public_key: Mapped[str | None] = mapped_column(String(128), nullable=True)
    langfuse_secret_key_enc: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    langfuse_host: Mapped[str | None] = mapped_column(String(255), nullable=True)

    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)

    tokens: Mapped[list["AppToken"]] = relationship(
        back_populates="application", cascade="all, delete-orphan")
    policy: Mapped["AppPolicy | None"] = relationship(
        back_populates="application", uselist=False, cascade="all, delete-orphan")
    recognizers: Mapped[list["AppRecognizer"]] = relationship(
        cascade="all, delete-orphan")
    sensitivity_rules: Mapped[list["AppSensitivityRule"]] = relationship(
        cascade="all, delete-orphan")


class AppToken(Base):
    """An API token for an application. Only the sha256 hash is stored; the
    plaintext is shown once at creation."""

    __tablename__ = "app_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    prefix: Mapped[str] = mapped_column(String(32))  # display only
    name: Mapped[str] = mapped_column(String(100), default="default")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|revoked
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # Attempt-scoped tokens (all optional; null = the old behaviour).
    # `expires_at`: refused after this instant, exactly like a revoked token.
    # `session_binding`: refused unless the call's `x-routeforge-session`
    # equals it. `issued_by`: the ServiceCredential that created the token
    # (null = an administrator); a service credential may revoke only its own.
    expires_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    session_binding: Mapped[str | None] = mapped_column(String(128), nullable=True)
    issued_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # B143 scope (null = unscoped): a fixed workload tag, and the model aliases
    # the token may request.
    workload: Mapped[str | None] = mapped_column(String(64), nullable=True)
    allowed_aliases: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)
    # B82: lifetime spend cap of this credential in USD (null = no cap). Set
    # at issue, never changed (revoke and reissue). Enforced by
    # app/apps/credential_cap.py. Added after the table's first release:
    # scripts/migrate_app_policies.py.
    max_spend_usd: Mapped[float | None] = mapped_column(Float, nullable=True)

    application: Mapped[Application] = relationship(back_populates="tokens")


class ServiceCredential(Base):
    """A machine credential scoped to ONE application: it may create tokens
    for that application and revoke the tokens it created -- nothing else. It
    is not an app token (it cannot call /v1/*) and not an admin session (every
    other /admin/* route still refuses it). Only the sha256 hash is stored."""

    __tablename__ = "service_credentials"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), index=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    prefix: Mapped[str] = mapped_column(String(32))  # display only
    name: Mapped[str] = mapped_column(String(100), default="default")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active|revoked
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    last_used_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    # B143 scope (null = unscoped); tokens it mints cannot be wider.
    workload: Mapped[str | None] = mapped_column(String(64), nullable=True)
    allowed_aliases: Mapped[list[str] | None] = mapped_column(JSON, nullable=True)


class AppPolicy(Base):
    """Per-application routing/quota policy (Phase 2). null lists/values mean
    'no restriction'; the global privacy rules always still apply on top."""

    __tablename__ = "app_policies"

    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), primary_key=True)
    allowed_tiers: Mapped[list | None] = mapped_column(JSON, nullable=True)
    allowed_providers: Mapped[list | None] = mapped_column(JSON, nullable=True)
    allowed_models: Mapped[list | None] = mapped_column(JSON, nullable=True)
    residency: Mapped[str | None] = mapped_column(String(32), nullable=True)
    max_spend_usd_per_day: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Display-only monthly budget (USD) for the Metrics tab's month-end forecast.
    # NEVER enforced and NEVER part of AppPolicy.version(): the daily cap above is
    # the only spend limit that blocks requests.
    monthly_budget_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Per-request cost cap (USD) for this app. null = inherit
    # policy.yaml budgets.default_max_spend_usd. Agent clients send 25K-token
    # turns, which a deployment-wide $0.05 cap rejects on any priced model.
    max_cost_usd_per_request: Mapped[float | None] = mapped_column(Float, nullable=True)
    max_rpm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B59: tokens per rolling minute (prompt + completion; the admission
    # estimate, reconciled to the metered count) and requests in flight. null =
    # no limit. Enforced across replicas by app/apps/admission.py. Added after
    # the table shipped: scripts/migrate_app_policies.py.
    max_tpm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    max_concurrent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B64: conservative | calibrated. null = conservative (RouteForge's own
    # token count, as before). `calibrated` prices admission at the endpoint's
    # measured backend/RouteForge ratio (app/routing/calibration.py). Added
    # after the table shipped: scripts/migrate_app_policies.py.
    cost_estimate_stance: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Per-app Headroom (step 5) override. null = inherit the live global toggle
    # (app.state.co_cfg.enabled); True/False = force on/off for this app. Only
    # ever gates whether compression is *attempted* — the residency/high-risk/
    # restricted bypass rules (config/serving.yaml) still fire on top, so an app
    # can never force compression onto content the safety rules exclude.
    compression_enabled: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Per-app eval-capture override (F1 Phase B). null = inherit the live global
    # switch (s.serving.observability.langfuse.capture_io). "off"|"redacted"|"full".
    # "full" is gated: only an app that is NOT onprem_only AND has its own
    # provisioned Langfuse project may resolve to it (write-time lint in
    # admin_routes.set_policy + runtime clamp in api/routes.py).
    capture_io: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Per-app protection posture. null = inherit the deployment-wide default
    # (serving.yaml policy.default_policy_mode). One of
    # app.policy.enums.POLICY_MODES (enforced|passthrough). "passthrough" turns
    # this app into router + meter + tracer only: no PII detection, no input or
    # egress redaction, no custom recognizers. It is a PROTECTION switch, never a
    # placement one — residency/onprem_only and allowed_providers are untouched
    # (CLAUDE.md rule 3 holds), and the deployment ceiling
    # serving.policy.allow_app_passthrough can forbid it install-wide.
    policy_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Per-app PII-detection override. null = inherit live global
    # (s.serving.pii_detection). One of app.policy.enums.PII_MODES (off|regex|presidio).
    pii_detection: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Per-app streaming-mode override. null = inherit (reject inbound
    # stream:true per server.reject_stream_requests). One of
    # app.policy.enums.STREAM_MODES.
    stream_mode: Mapped[str | None] = mapped_column(String(24), nullable=True)
    # Per-app PII entity denylist: entity TYPES the gate detects but must NOT
    # redact for this app (false positives that mangle mandatory field values,
    # e.g. US_DRIVER_LICENSE on a shop-order number). null/[] = redact everything
    # detected. US_SSN can never be suppressed (FilteredDetector.PROTECTED_ENTITIES).
    # Narrows detection only; residency/onprem_only is unaffected (context.py).
    pii_entity_denylist: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # Per-app minimum Presidio confidence [0,1]: detected entities scoring below
    # this are treated as non-matches (culls low-confidence recognizers). null =
    # no threshold. Never drops US_SSN (protected) or unscored regex/custom hits.
    pii_score_threshold: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Per-app value-shape exemption: regexes describing the app's OWN identifier
    # formats (drawing/order numbers, etc.). Any detected entity whose VALUE
    # fullmatches a pattern is dropped BEFORE redaction/classification, regardless
    # of the entity TYPE Presidio assigned or surrounding whitespace -- the
    # type-independent complement to pii_entity_denylist. US_SSN can never be
    # exempted (FilteredDetector.PROTECTED_ENTITIES). null/[] = no exemption.
    pii_exempt_patterns: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # B69: minimum detector score [0,1] for a span inside tool-call ARGUMENTS
    # to be rewritten (the "tool-argument bar"). null = inherit serving.yaml
    # policy.tool_args_min_score (0.5). Rewriting only -- detection,
    # classification and message text are unchanged; US_SSN, unscored regex
    # and custom-recognizer matches are never exempted. Added after the table
    # shipped: a deployed DB needs the ALTER in docs/guides/admin-setup.md.
    tool_args_min_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # B122: below this detector score [0,1] a span of a serving.yaml
    # `policy.tool_args_bar_types` type is ignored when the request's RISK
    # FLOOR (minimum tier) is derived -- nothing else: placement, detection
    # and redaction still see it. null = 0.0 (ignore nothing). Capped by
    # serving.yaml policy.max_risk_min_score (default 0.0 = axis off). Added
    # after the table shipped: scripts/migrate_app_policies.py adds it.
    risk_min_score: Mapped[float | None] = mapped_column(Float, nullable=True)
    # --- P1a data-handling axes. null = inherit (resolved by
    # app/policy/compile.py). `policy_mode` remains a PRESET over
    # model_input/client_output; an explicit value here beats the preset, and
    # the allow_app_passthrough ceiling beats both.
    model_input: Mapped[str | None] = mapped_column(String(16), nullable=True)
    client_output: Mapped[str | None] = mapped_column(String(16), nullable=True)
    content_integrity: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # Declared cross-axis rule switch: may a detected entity RAISE this app's
    # residency? null = true (today's behavior). false only ever prevents
    # tightening -- it can never lower the app's own residency floor.
    escalate_residency_on_detection: Mapped[bool | None] = mapped_column(
        Boolean, nullable=True)
    # B72: trajectory-scoped policy envelope. null = off. `header` | `sticky`
    # -- see app/policy/trajectory.py. Raise-only: it can add inherited entity
    # types to a request's rule match and never removes one. Added after the
    # table shipped: a deployed DB needs the ALTER in
    # docs/reference/per-app-config.md.
    trajectory_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # --- P1b app-side data-handling REQUIREMENTS (design doc §3). null = no
    # constraint. Resolved explicit-or-null in app/policy/compile.py -- unlike
    # the P1a axes above, neither has a `policy_mode` preset or a deployment
    # default to fall back to. Placement-ADJACENT, not a protection axis: they
    # narrow WHERE a request may run (region) and WHAT retention promise an
    # endpoint must make, never what the gate does to the data. May only ever
    # NARROW the candidate set -- no value of either may widen
    # allowed_providers, clear onprem_only, or add a model (P1a noninterference
    # must survive). No enforcement lives here yet: Tasks 3-5 apply the three
    # exclusion rules against ModelRegistry.effective_pool()'s resolved
    # region/prompt_retention/accepts_raw_sensitive (Task 1). This task only
    # stores, resolves and validates the shape.
    allowed_regions: Mapped[list | None] = mapped_column(JSON, nullable=True)
    require_no_retention: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # Per-app pinned model aliases: {alias name -> model slug}. A client sends
    # the alias as `model`; the request path swaps in the slug before anything
    # else sees it, so it is an ordinary slug pin from there on. Null = none.
    # Added after the table shipped: a deployed DB needs the ALTER in
    # docs/reference/per-app-config.md.
    model_aliases: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # B80 per-app quality floors {workload -> floor in (0, 1]} and floor mode
    # (off | shadow | enforce). Null = inherit the deployment's. Raise-only:
    # the effective floor is the max of the two, never a lower app value. Added
    # after the table shipped: a deployed DB needs the ALTERs in
    # docs/guides/admin-setup.md, run before rolling the image.
    quality_floors: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    quality_floor_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # B108 per-app Switchyard advisor mode (off | shadow | enforce) and the
    # deterministic share of `enforce` requests it is applied to (0..1). Null =
    # inherit: the deployment `routing.switchyard.mode` capped at `shadow`, rate
    # 1.0 (app/routing/adaptive.py). Raise-only TOWARD the deployment ceiling,
    # never past it. Not a placement or protection axis. Added after the table
    # shipped: a deployed DB needs the ALTERs in docs/reference/per-app-config.md.
    adaptive_routing: Mapped[str | None] = mapped_column(String(16), nullable=True)
    adaptive_routing_sample_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    # B81 step 2a router-chosen reasoning effort: mode (off | shadow | enforce),
    # the share of `enforce` requests treated (0..1), and the app's own
    # {workload -> level} table, overriding the deployment's key by key. Null =
    # inherit (app/routing/effort.py). Not a placement or protection axis.
    # Added after the table shipped: a deployed DB needs the ALTERs in
    # docs/reference/per-app-config.md, run before rolling the image.
    reasoning_effort_routing: Mapped[str | None] = mapped_column(String(8), nullable=True)
    reasoning_effort_sample_rate: Mapped[float | None] = mapped_column(Float, nullable=True)
    reasoning_effort_workloads: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # Content guard config (input-side request blocker, step 2). NULL = mode
    # off. Added after the table's first release: scripts/migrate_app_policies.py.
    content_guard: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # B95: the governance narrowings this app's clients may request through
    # `x-routeforge-governance` (app/policy/governance.py NARROWINGS). NULL =
    # not opted in: a request carrying the header is refused (422). `[]` =
    # state recording only. Nullable, no default: every existing row is NULL,
    # so this column on its own changes no application's behaviour.
    governance_narrowings: Mapped[list | None] = mapped_column(JSON, nullable=True)

    application: Mapped[Application] = relationship(back_populates="policy")


class AppRecognizer(Base):
    """A customer-defined entity recognizer: a named regex whose matches are
    tagged with `name` (a custom entity type) and fed into classification."""
    __tablename__ = "app_recognizers"
    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), primary_key=True)
    name: Mapped[str] = mapped_column(String(32), primary_key=True)
    regex: Mapped[str] = mapped_column(Text)
    score: Mapped[float] = mapped_column(Float, default=0.85)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)


class AppSensitivityRule(Base):
    """Per-app classification rule. `position` orders rules most-severe-first,
    mirroring config/policy.yaml. Overrides the global sensitivity_rules for
    this application when any row exists."""
    __tablename__ = "app_sensitivity_rules"
    application_id: Mapped[str] = mapped_column(
        ForeignKey("applications.id", ondelete="CASCADE"), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, primary_key=True)
    entities: Mapped[list] = mapped_column(JSON)
    sensitivity: Mapped[str] = mapped_column(String(16))
    risk_class: Mapped[str] = mapped_column(String(8))
    residency: Mapped[str] = mapped_column(String(24))
    require_verification: Mapped[bool] = mapped_column(Boolean, default=False)


# B135: why a `rejected` usage row was rejected -- a closed, content-free
# enum (never an exception message). NULL on every other status and on rows
# written before the column existed.
USAGE_REASONS: frozenset[str] = frozenset({
    "budget",                     # daily spend cap reached (429)
    "content_blocked",            # content guard blocked the request (400)
    "content_guard_unavailable",  # content guard errored in enforce (503)
    "pinned_model",               # client-pinned model the app may not use
    "no_eligible",                # no candidate satisfied the policy (422)
    "context_overflow",           # request exceeds the context window (400)
    "verify_failed",              # step 9 refused a served answer (422)
    "rate_limited",               # B59: max_rpm / max_tpm / max_concurrent (429)
    "credential_cap",             # B82: the token's max_spend_usd (429)
    "at_capacity",                # B82: every eligible endpoint at max_concurrent (503)
})


class UsageRecord(Base):
    """One row per served (or rejected) request. Durable replacement for the
    in-memory HistoryStore; feeds per-app dashboards and budget enforcement."""

    __tablename__ = "usage_records"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("applications.id", ondelete="CASCADE"), index=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)

    model: Mapped[str] = mapped_column(String(100), default="?")
    provider: Mapped[str] = mapped_column(String(50), default="?")
    tier: Mapped[str] = mapped_column(String(20), default="?")

    # Token meaning differs by status (B139; docs/reference/per-app-config.md
    # "Tokens and cost on a usage row"): an `ok` row carries the FINAL answer's
    # tokens (the wire `usage`); a rejected/error/cancelled row whose request
    # had already paid a model carries the SUM over every paid backend call, to
    # match its `cost_usd`. `cost_usd` always covers every paid call.
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    total_tokens: Mapped[int] = mapped_column(Integer, default=0)
    # Nullable with no default: this column is added to deployed databases by
    # scripts/migrate_app_policies.py, whose stated invariant is that every
    # column it adds is nullable with no default. Readers coerce NULL to 0.
    cached_prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    quality: Mapped[float] = mapped_column(Float, default=0.0)
    quality_source: Mapped[str] = mapped_column(String(20), default="?")

    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    baseline_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    # Per-lever savings against the uncached baseline (`baseline_usd` is B0).
    # Nullable with no default (added by scripts/migrate_app_policies.py): NULL
    # `routing_saved_usd` marks a pre-change row. New rows write 0.0, never NULL.
    compression_saved_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    routing_saved_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    prompt_cache_saved_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    semantic_cache_saved_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Cost of content-guard model calls for this request (USD); NULL = none made.
    # Added after the table's first release: scripts/migrate_app_policies.py.
    guard_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)

    sensitivity: Mapped[str] = mapped_column(String(20), default="?")
    onprem_only: Mapped[bool] = mapped_column(Boolean, default=False)
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok|rejected|error
    # B135: one of USAGE_REASONS on a `rejected` row, else NULL. Nullable with
    # no default (added by scripts/migrate_app_policies.py); older rows read
    # NULL ("not recorded").
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # B146: True when `cost_usd`/tokens are RouteForge's ESTIMATE, not the
    # provider's report -- a real-token stream that failed or was abandoned
    # before its final usage chunk (prompt the router priced + completion
    # tokens counted as emitted, at the registry price). False/NULL = reported.
    # Nullable with no default (added by scripts/migrate_app_policies.py).
    cost_estimated: Mapped[bool | None] = mapped_column(Boolean, nullable=True)


class AdmissionState(Base):
    """B59: one lock row per limited application. Every admission's first
    statement is an UPDATE of this row, which serializes one app's admissions
    across replicas (a row lock on Postgres, the write lock on SQLite) before
    anything is read. `seq` counts admissions; nothing reads it."""

    __tablename__ = "admission_state"

    application_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("applications.id", ondelete="CASCADE"), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)


class AdmissionLease(Base):
    """B59: one row per admitted request of an application with a limit. The
    RPM count is over rows admitted in the last window; the TPM sum over
    in-flight rows admitted in it plus released rows charged in it; a row is
    in flight while `released_at` is NULL and `lease_until` is in the future.
    Times are epoch seconds from the DATABASE's clock. Content-free: ids, a
    token count and times."""

    __tablename__ = "admission_leases"
    __table_args__ = (
        Index("ix_admission_leases_app_admitted", "application_id", "admitted_at"),
    )

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("applications.id", ondelete="CASCADE"))
    admitted_at: Mapped[float] = mapped_column(Float)
    tokens: Mapped[int] = mapped_column(Integer, default=0)
    lease_until: Mapped[float] = mapped_column(Float)
    released_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    # When the reconciled `tokens` were charged (= release time). A released
    # row counts toward `max_tpm` at this instant, an in-flight one at
    # `admitted_at`. Added after the table's first commit:
    # scripts/migrate_app_policies.py.
    charged_at: Mapped[float | None] = mapped_column(Float, nullable=True)
    replica_id: Mapped[str] = mapped_column(String(32))


class CredentialSpend(Base):
    """B82: one row per capped token that has been used -- its settled spend,
    and the per-token lock row: every reservation and settlement's first
    statement is an UPDATE of it, which serializes one token's ledger across
    replicas. Content-free: an id, a number."""

    __tablename__ = "credential_spend"

    token_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("app_tokens.id", ondelete="CASCADE"), primary_key=True)
    spent_usd: Mapped[float] = mapped_column(Float, default=0.0)
    seq: Mapped[int] = mapped_column(Integer, default=0)


class CredentialReservation(Base):
    """B82: one row per in-flight request of a capped token: the worst case
    reserved before dispatch (`reserved_usd`) and the least it keeps if it
    fails after dispatch (`floor_usd`). Deleted when settled. A lease like
    B59's: a row whose `lease_until` passed (its replica died) is settled at
    `reserved_usd`. Times are epoch seconds from the DATABASE's clock."""

    __tablename__ = "credential_reservations"

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    token_id: Mapped[str] = mapped_column(String(64), index=True)
    reserved_usd: Mapped[float] = mapped_column(Float)
    floor_usd: Mapped[float] = mapped_column(Float, default=0.0)
    admitted_at: Mapped[float] = mapped_column(Float)
    lease_until: Mapped[float] = mapped_column(Float)
    replica_id: Mapped[str] = mapped_column(String(32))


class EndpointSlotState(Base):
    """B82: one lock row per onboarded endpoint with a `max_concurrent`.
    Every slot acquisition's first statement is an UPDATE of it."""

    __tablename__ = "endpoint_slot_state"

    slug: Mapped[str] = mapped_column(String(100), primary_key=True)
    seq: Mapped[int] = mapped_column(Integer, default=0)


class EndpointSlot(Base):
    """B82: one row per held concurrency slot on an endpoint, across every
    application. Deleted on release; a lapsed lease (a dead replica) is
    deleted by the next acquisition. Content-free: ids and times."""

    __tablename__ = "endpoint_slots"

    slot_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    slug: Mapped[str] = mapped_column(String(100), index=True)
    request_id: Mapped[str] = mapped_column(String(64))
    acquired_at: Mapped[float] = mapped_column(Float)
    lease_until: Mapped[float] = mapped_column(Float)
    replica_id: Mapped[str] = mapped_column(String(32))


class EndpointObservation(Base):
    """One backend attempt's outcome (signal hardening, spec §3.1). The
    persisted half of the live SignalStore's input; boot seeding replays it.
    Endpoint health only -- no tenant, request id or content, by design."""

    __tablename__ = "endpoint_observations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    model: Mapped[str] = mapped_column(String(100), index=True)
    outcome: Mapped[str] = mapped_column(String(8))          # ok | error
    latency_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    streamed: Mapped[bool] = mapped_column(Boolean, default=False)
    ttft_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Non-streamed ok only; NULL for streams/errors and pre-change rows.
    completion_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)


# B155: the widest stored `user_agent` / `session`; longer values are cut.
TOKEN_SELF_READ_TEXT_MAX = 200


class TokenSelfRead(Base):
    """B155: one successful `GET /v1/token` (B154) -- which token read its own
    spend, and when. A study's runner reads between attempts; a read stamped
    inside an attempt's window came from something else holding the token.

    CONTENT-FREE BY CONTRACT: the token's id (never its value or hash), its
    application, the instant, and the caller's `User-Agent` and
    `x-routeforge-session` header values (each cut to 200 chars, NULL when
    absent). No IP, no other header. Not an FK on `application_id` or
    `token_id`: like `routing_outcomes`, the log outlives a deleted row and is
    pruned on its own retention. A NEW table -> create_all, no ALTER."""

    __tablename__ = "token_self_reads"
    __table_args__ = (
        Index("ix_token_self_reads_app_at", "application_id", "at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    token_id: Mapped[str] = mapped_column(String(64), index=True)
    application_id: Mapped[str] = mapped_column(String(64))
    at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    user_agent: Mapped[str | None] = mapped_column(
        String(TOKEN_SELF_READ_TEXT_MAX), nullable=True)
    session: Mapped[str | None] = mapped_column(
        String(TOKEN_SELF_READ_TEXT_MAX), nullable=True)


class RoutingOutcome(Base):
    """One routed request's outcome (P2b-2): what was eligible, what was tried,
    what was served, what it cost, and how it verified -- the substrate P2b-3
    learns from. CONTENT-FREE BY CONTRACT: ids, enums, numbers, entity TYPES
    and version hashes only; never prompt/completion text, reason strings or
    upstream error text (spec §4.3). A NEW table -> create_all, no migration."""

    __tablename__ = "routing_outcomes"
    __table_args__ = (
        # B72 step 4 fix round 1: the per-app trajectory list picks its page
        # of keys from one app's window by an index-only scan of this index
        # (no table rows read, nothing sorted to disk). Added after release
        # -> scripts/migrate_app_policies.py INDEXES.
        Index("ix_routing_outcomes_app_ts", "application_id", "ts", "trajectory_key"),
    )

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("applications.id", ondelete="CASCADE"), index=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    trace_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    # Widened 20 -> 32 for the content guard's `content_guard_unavailable`
    # (25 chars); a deployed Postgres is widened by migrate_app_policies.py.
    status: Mapped[str] = mapped_column(String(32))
    app_policy_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    endpoint_registry_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    routing_policy_version: Mapped[str | None] = mapped_column(String(64), nullable=True)
    workload: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    workload_source: Mapped[str] = mapped_column(String(8), default="none")
    # The client's own `x-routeforge-session` label (validated; null when
    # absent or invalid) -- never the server-derived session id. Content-free
    # by contract. Deployed DBs need the ALTER + index in
    # docs/reference/routing-outcomes.md.
    session: Mapped[str | None] = mapped_column(String(128), nullable=True, index=True)
    tier_target: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Why the served model sits in its tier (content-free enum; see
    # app/apps/outcomes.py ROUTE_REASONS). Deployed DBs need the ALTER.
    route_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    complexity: Mapped[float | None] = mapped_column(Float, nullable=True)
    prompt_tokens_bucket: Mapped[str | None] = mapped_column(String(8), nullable=True)
    sensitivity: Mapped[str | None] = mapped_column(String(20), nullable=True)
    risk_class: Mapped[str | None] = mapped_column(String(8), nullable=True)
    onprem_only: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    detected_entity_types: Mapped[list] = mapped_column(JSON, default=list)
    eligible: Mapped[list] = mapped_column(JSON, default=list)
    rejected: Mapped[list] = mapped_column(JSON, default=list)
    attempts: Mapped[list] = mapped_column(JSON, default=list)
    chosen: Mapped[str | None] = mapped_column(String(100), nullable=True)
    scoring: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    circuit_bypass: Mapped[bool] = mapped_column(Boolean, default=False)
    # True when a semantic-cache entry served the request: no router ran, so
    # `chosen`/`attempts` stay empty.
    cache_hit: Mapped[bool] = mapped_column(Boolean, default=False)
    cost_usd: Mapped[float] = mapped_column(Float, default=0.0)
    latency_ms: Mapped[float] = mapped_column(Float, default=0.0)
    prompt_tokens: Mapped[int] = mapped_column(Integer, default=0)
    completion_tokens: Mapped[int] = mapped_column(Integer, default=0)
    verify_required: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verify_performed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verify_passed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    verify_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # B55: the client's model pin (null = unpinned / `model: "auto"`) and its
    # output-token cap (`max_completion_tokens` else `max_tokens`; null = none
    # set), so the policy simulator replays a pinned request pinned and prices
    # it at the client's own cap. Added after the table shipped: a deployed DB
    # needs the ALTERs in docs/reference/routing-outcomes.md.
    requested_model: Mapped[str | None] = mapped_column(String(100), nullable=True)
    # The per-app alias the client sent as `model` (null = it sent no alias);
    # `requested_model` above is then the slug it resolved to. Content-free
    # label by contract. Added after the table shipped: a deployed DB needs the
    # ALTER in docs/reference/routing-outcomes.md.
    requested_alias: Mapped[str | None] = mapped_column(String(64), nullable=True)
    max_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B81: the client's requested `reasoning_effort` (app/models.py::
    # REASONING_EFFORTS; null = not sent), on every status, so the policy
    # simulator replays the effort's feasible-set exclusion. A closed enum --
    # content-free. Added after the table shipped:
    # scripts/migrate_app_policies.py.
    reasoning_effort: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # P3b: the minimal conflicting core of a `no_eligible` row
    # (`ConflictingCore.to_record()`: requirement ids/security/source/detail,
    # endpoint state, candidates considered -- content-free); null on every
    # other status. Added after the table shipped: a deployed DB needs
    # `ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS conflicting_core JSON;`.
    conflicting_core: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # B117: one `{model, type, http_status, kind}` per FAILED attempt, in
    # `attempts` order -- the exception class name, the status it carried and a
    # closed kind enum (`timeout | connect | http_4xx | http_429 | http_5xx |
    # context_overflow | local_error | other`). Never a message. Null when no
    # attempt failed. Added after the table shipped: a deployed DB needs
    # `ALTER TABLE routing_outcomes ADD COLUMN IF NOT EXISTS backend_errors JSON;`.
    backend_errors: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # B60: the token count the router was given (`tokens_after`: RouteForge's
    # own post-gate, post-compression count), on EVERY status -- so the policy
    # simulator can replay a rejected request at its real size. Not the
    # backend's billed count; that stays `prompt_tokens`. Null on a
    # semantic-cache hit and on rows written before the column existed. Added
    # after the table shipped: a deployed DB needs the ALTER in
    # docs/reference/routing-outcomes.md.
    routing_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B141: prompt tokens the serving provider reported as prompt-cache hits.
    # None = not reported (or no provider call: a semantic-cache hit, a
    # failure) -- distinct from a reported 0, as in `usage_records`. Added
    # after the table shipped: scripts/migrate_app_policies.py adds it.
    cached_prompt_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B134: the content guard spend INSIDE `cost_usd` (input + output check),
    # so the policy simulator can compare routing cost with routing cost.
    # NULL = not recorded (a row written before the column, or a refusal row);
    # the simulator reports that as unknown, never 0. Added after the table
    # shipped: scripts/migrate_app_policies.py adds it.
    guard_cost_usd: Mapped[float | None] = mapped_column(Float, nullable=True)
    # B72: the hashed trajectory id (None = no envelope in use or no id sent)
    # and the entity TYPES this request inherited from its envelope. Both are
    # content-free. `detected_entity_types` above already includes the
    # inherited types, so replay needs neither; they are here so an inherited
    # restriction is never silent. Deployed DBs need the two ALTERs in
    # docs/reference/routing-outcomes.md.
    trajectory_key: Mapped[str | None] = mapped_column(String(32), nullable=True, index=True)
    inherited_entity_types: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # B71 item 7: the entity TYPES that fired a sensitivity rule which
    # tightened placement, and the residency it tightened to. Null when
    # detection did not move placement. Content-free. Deployed DBs need the
    # two ALTERs in docs/reference/routing-outcomes.md.
    placement_raised_by: Mapped[list | None] = mapped_column(JSON, nullable=True)
    placement_raised_to: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # B95: the client's governance hint -- its validated state label and the
    # canonical narrowings it requested (e.g. ["placement=onprem_only"]). Both
    # null when no hint was sent. Content-free (a charset-checked label and a
    # fixed vocabulary). What B97's forecast replays.
    governance_state: Mapped[str | None] = mapped_column(String(64), nullable=True)
    governance_narrowing: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # B71 item 6: the content-free shape of the backend's reply. An HTTP 200
    # with no text and no tool call is a served row; these say so. Null on a
    # row with no reply and on rows written before the columns existed.
    # Deployed DBs need the four ALTERs in docs/reference/routing-outcomes.md.
    finish_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reply_has_text: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    reply_tool_calls: Mapped[int | None] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B69: what the tool-argument bar did on this request (ingress + egress
    # summed): spans rewritten inside tool-call arguments, spans that passed
    # through below `tool_args_min_score`, and the latter's entity TYPES --
    # never a value. Null on rows written before the columns existed.
    # Deployed DBs need the three ALTERs in docs/reference/routing-outcomes.md.
    tool_arg_redactions: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_arg_skipped: Mapped[int | None] = mapped_column(Integer, nullable=True)
    tool_arg_skipped_types: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # B104/B105: what the Switchyard advisor proposed for this request, when
    # it ran (`routing.switchyard.mode != off`). Its mode, the role and tier
    # it proposed, its confidence, whether the served tier agreed with it
    # (null on a fallback or when nothing was served), and why it fell back.
    # Ids, enums, a number and a bool -- content-free. Null when the advisor
    # did not run and on rows written before the columns existed. Deployed DBs
    # need the six ALTERs in docs/reference/routing-outcomes.md.
    switchyard_mode: Mapped[str | None] = mapped_column(String(16), nullable=True)
    switchyard_role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    switchyard_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    switchyard_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    switchyard_agreed: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    switchyard_fallback_cause: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # B108: true when the proposal was passed to the router (effective mode
    # `enforce`, request sampled, no fallback); false when the advisor ran but
    # the proposal was only recorded. Null when the advisor did not run.
    # Deployed DBs need the ALTER in docs/reference/routing-outcomes.md.
    switchyard_applied: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # B123: the client request's content-free shape (`ChatRequest.shape()`):
    # tools offered, the serving path taken, messages per role, content parts
    # per type, the parts flattening dropped, empty instruction messages.
    # Closed-set keys and counts only. Null on rows written before the column
    # existed. Deployed DBs need the ALTER in docs/reference/routing-outcomes.md.
    request_shape: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # B82: why this request's prompt missed the prompt cache its predecessor
    # (same app + trajectory key, else session label) had warmed -- one of
    # `app/apps/cache_miss.py::CACHE_MISS_CAUSES`. Null when not a miss, when
    # the endpoint reports no cached counts, or with no predecessor.
    # Content-free. Added after the table shipped:
    # scripts/migrate_app_policies.py.
    cache_miss_cause: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # B67 item 1: the FIRST answer's confidence (`GenerationResult.confidence`
    # of the first router hop that answered -- the figure the escalation rule
    # compared with the threshold; the served answer's when nothing escalated)
    # and its source -- "logprob",
    # "default" (a fixed stand-in such as DEFAULT_CONFIDENCE) or "none" (no
    # figure: a streamed answer). A number and an enum, content-free. Null with
    # no served answer and on rows written before the columns existed. Added
    # after the table shipped: scripts/migrate_app_policies.py adds them.
    answer_confidence: Mapped[float | None] = mapped_column(Float, nullable=True)
    answer_confidence_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # B81 step 2a: the router-chosen reasoning effort, read off the first
    # served hop (the first decision hop on a failed request). Closed enums,
    # content-free: `sent` is an effort level, `source` router|client|none,
    # `reason` / `arm` closed vocabularies (app/routing/effort.py), `shadow`
    # what the table would have chosen. NULL = before the feature.
    reasoning_effort_sent: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reasoning_effort_source: Mapped[str | None] = mapped_column(String(8), nullable=True)
    reasoning_effort_reason: Mapped[str | None] = mapped_column(String(24), nullable=True)
    reasoning_effort_shadow: Mapped[str | None] = mapped_column(String(16), nullable=True)
    reasoning_effort_arm: Mapped[str | None] = mapped_column(String(10), nullable=True)

    # B150: the risk class the router's tier floor actually used
    # (`ctx.risk_class_for_floor`; equals `risk_class` unless the app's
    # `risk_min_score` lowered it) and what that axis set aside: {entity TYPE:
    # span count}. Types and counts only, never a value or a score. Null =
    # not recorded (a row written before the columns existed). Added after the
    # table shipped: scripts/migrate_app_policies.py adds them.
    floor_risk_class: Mapped[str | None] = mapped_column(String(8), nullable=True)
    risk_ignored_entities: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # B152: which guard layer / category / rule id refused the request. Set only
    # on `content_blocked` / `content_guard_unavailable` rows (NULL on every
    # other row, monitor-mode would-blocks included). Layer names, operator
    # category slugs / protocol codes, rule ids and reason codes only -- never a
    # rule value, matched text, judge policy or model output. Added after the
    # table shipped: scripts/migrate_app_policies.py adds it.
    guard_block: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    # B66 item 9: the SERVED backend call's own duration in whole
    # milliseconds -- the attempt that produced the answer, as the backend
    # adapter timed it, never RouteForge's own steps, a failed attempt or an
    # earlier escalated call. NULL on a semantic-cache hit, on a row with no
    # served call, and on rows written before the column. And when the request
    # entered RouteForge (the handler's start, UTC), so arrival is recorded,
    # not estimated as `ts - latency_ms`. A number and a timestamp,
    # content-free. Added after the table shipped:
    # scripts/migrate_app_policies.py adds them.
    backend_ms: Mapped[int | None] = mapped_column(Integer, nullable=True)
    request_started_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)


class OutcomeFeedback(Base):
    """A score attached to one routed request (P2b-2 §4.2). `request_id` is a
    LOGICAL link to routing_outcomes, not an FK, so pruning order never
    orphans or blocks. `application_id` is always the AUTHENTICATED caller's.
    `comment`/`corrected_output` text is never stored here -- it goes to the
    app's own Langfuse project exactly as before."""

    __tablename__ = "outcome_feedback"
    # Feedback is read per (app, request). create_all only builds this on a
    # fresh DB; a deployed one needs the CREATE INDEX in
    # docs/reference/routing-outcomes.md's deploy note.
    __table_args__ = (
        Index("ix_outcome_feedback_app_request", "application_id", "request_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    ts: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    score_name: Mapped[str] = mapped_column(String(32))
    value_num: Mapped[float | None] = mapped_column(Float, nullable=True)
    value_cat: Mapped[str | None] = mapped_column(String(100), nullable=True)
    source: Mapped[str] = mapped_column(String(8))   # app | admin


class TrajectoryEnvelope(Base):
    """B72: the entity TYPES one trajectory has seen (app/policy/trajectory.py).
    Type names and a hash of the client's id -- no text, no id in clear."""

    __tablename__ = "trajectory_envelopes"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    application_id: Mapped[str] = mapped_column(String(64), index=True)
    trajectory_key: Mapped[str] = mapped_column(String(32), index=True)
    entity_types: Mapped[list] = mapped_column(JSON)
    updated_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)


class RequestSnapshot(Base):
    """Durable, redaction-safe snapshot of one served request for the operator
    console (list/detail/stats/fleet + live stream rebuild). Replaces the
    process-local in-memory HistoryStore so the console is coherent across API
    replicas (B3). A bounded UI cache — UsageRecord remains the permanent
    metering record. `full_json` holds ONLY the already-redacted resp dict
    (raw prompt/completion popped before the record path; see CLAUDE.md rule 2)."""

    __tablename__ = "request_snapshots"

    request_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    application_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("applications.id", ondelete="CASCADE"), index=True)
    ts: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, index=True)
    summary_json: Mapped[dict] = mapped_column(JSON)
    full_json: Mapped[dict] = mapped_column(JSON)


class AdminUser(Base):
    """A dashboard admin (Phase 3). Password hashed with argon2."""

    __tablename__ = "admin_users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    email: Mapped[str] = mapped_column(String(320), unique=True, index=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)


class ModelQuality(Base):
    """Per-model quality score with provenance, for the routing quality ladder.
    Written by the Stage 2 calibration harness (source=calibrated) or a
    customer-declared override (source=customer). A NEW table, so create_all
    handles it — no migration. This is model metadata, not a promotion/registry
    system (spec §5/§10). Not a copy of any request content — no PII."""

    __tablename__ = "model_quality"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_name: Mapped[str] = mapped_column(String(100), index=True)
    # Reserved for quality_by_class (Stage 3+); NULL = the scalar quality today.
    task_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    score: Mapped[float] = mapped_column(Float)
    source: Mapped[str] = mapped_column(String(20))  # customer | calibrated
    calibrated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)
    eval_run_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)


class ModelQualityBound(Base):
    """Calibrated LOWER credible bound on a (model, workload) quality, written
    by a calibration apply beside the `model_quality` score rows (B80). The
    quality-floor router reads it; it never feeds the ranking score. NEW table
    -> create_all, no migration. Ids, enums and numbers only -- content-free."""

    __tablename__ = "model_quality_bounds"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    model_name: Mapped[str] = mapped_column(String(100), index=True)
    task_class: Mapped[str | None] = mapped_column(String(64), nullable=True)
    lower: Mapped[float] = mapped_column(Float)
    ci_level: Mapped[float] = mapped_column(Float)
    set_id: Mapped[str] = mapped_column(String(64), index=True)
    calibrated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow)


class OnboardedModel(Base):
    """A registered on-prem model routeForge routes to but never deploys.
    Self-sufficient: identity + routing + pricing + endpoint. Replaces the
    infra_models/infra_settings tables. NEW table -> create_all, no migration.
    See 2026-08-03-model-registry-onboarding-design.md."""

    __tablename__ = "onboarded_models"

    slug: Mapped[str] = mapped_column(String(100), primary_key=True)
    display_name: Mapped[str] = mapped_column(String(200))
    provider: Mapped[str] = mapped_column(String(32), default="onprem")
    tier: Mapped[str] = mapped_column(String(16))
    quality: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_input: Mapped[float] = mapped_column(Float)
    price_output: Mapped[float] = mapped_column(Float)
    # USD/1M for prompt tokens this endpoint served from its own prompt cache.
    # NULL = undeclared -> cached tokens bill at `price_input` (no invented
    # discount). On-prem endpoints normally declare this EQUAL to price_input:
    # a prefix-cache hit saves latency, not GPU amortization.
    price_cached_input: Mapped[float | None] = mapped_column(Float, nullable=True)
    endpoint: Mapped[str] = mapped_column(String(255))
    api_key_env: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # B68: the endpoint's API key, given at onboarding time, as a Fernet token
    # under ENCRYPTION_KEY (`app/apps/secret_box.py`). Never plaintext: with no
    # usable ENCRYPTION_KEY the admin route refuses the key (422). Write-only --
    # no admin read, snapshot, trace or outcome row carries it. At most one of
    # api_key_env / api_key_enc is set per row. Added after the table's first
    # release: `ALTER TABLE onboarded_models ADD COLUMN IF NOT EXISTS
    # api_key_enc TEXT;` (scripts/migrate_app_policies.py).
    api_key_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    context_window: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Where `context_window` came from: "operator" (a human typed it) or
    # "probed" (read from the endpoint's own /v1/models max_model_len). NULL
    # when context_window is NULL. Same honesty as the P1b data-handling
    # declarations: a number RouteForge inferred must not look like one the
    # operator asserted. (B50)
    context_window_source: Mapped[str | None] = mapped_column(String(16), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    allowed_app_ids: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # P1b endpoint data-handling declarations (P1b endpoint-data-handling
    # design §2). These are
    # DECLARATIONS an operator records about this endpoint -- RouteForge
    # cannot verify a provider's contractual claim, only record what was
    # declared and enforce policy against that record. null on every field
    # means "not declared here"; ModelRegistry.effective_pool() resolves
    # null to the provider default (serving.yaml) or finally "unknown" --
    # "unknown" is the normal value for every endpoint onboarded before this
    # feature existed, never an error.
    region: Mapped[str | None] = mapped_column(String(64), nullable=True)
    prompt_retention: Mapped[str | None] = mapped_column(String(16), nullable=True)  # none|retained|unknown
    accepts_raw_sensitive: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    # `chat` | `guard`; NULL reads as `chat`. A guard model never routes user
    # traffic. Added after the table's first release:
    # scripts/migrate_app_policies.py.
    role: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # Required when role=guard; one of app/policy/guard/adapters.py::GUARD_PROTOCOLS.
    guard_protocol: Mapped[str | None] = mapped_column(String(40), nullable=True)
    # B82: the most requests in flight on this endpoint across every app and
    # replica (null = no limit). Added after the table's first release:
    # scripts/migrate_app_policies.py.
    max_concurrent: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # B66: capacity limits an operator DECLARES for the offline capacity
    # simulator -- DECLARATION ONLY, nothing at request time reads them (unlike
    # max_concurrent above, which is enforced admission and is also what the
    # simulator reads for `max_concurrency`). NULL = not declared. Added after
    # the table's first release: scripts/migrate_app_policies.py.
    declared_requests_per_minute: Mapped[float | None] = mapped_column(Float, nullable=True)
    declared_tokens_per_minute: Mapped[float | None] = mapped_column(Float, nullable=True)
    declared_output_tokens_per_minute: Mapped[float | None] = mapped_column(Float, nullable=True)
    # B81: the reasoning-effort levels the operator DECLARES this endpoint
    # supports (a list from app/models.py::REASONING_EFFORTS). NULL = not
    # declared = unknown: eligible for every request. Enforced as a
    # feasible-set exclusion (app/policy/feasible.py). Added after the
    # table's first release: scripts/migrate_app_policies.py.
    reasoning_efforts: Mapped[list | None] = mapped_column(JSON, nullable=True)
    probe_status: Mapped[str] = mapped_column(String(16), default="unknown")
    probe_error: Mapped[str | None] = mapped_column(String(500), nullable=True)
    notes: Mapped[str | None] = mapped_column(String(255), nullable=True)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow)




class ExternalSnapshot(Base):
    """Header of one dated import/fetch of published (Artificial Analysis)
    metrics. Display-only: nothing in routing/policy/gateway reads it."""

    __tablename__ = "external_snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(32))          # "artificial_analysis"
    origin: Mapped[str] = mapped_column(String(8))           # fetch | import
    retrieved_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), index=True)
    index_version: Mapped[str | None] = mapped_column(String(16), nullable=True)
    api_tier: Mapped[str | None] = mapped_column(String(16), nullable=True)
    row_count: Mapped[int] = mapped_column(Integer)
    # True when an import carried no fetch date, so retrieved_at is the upload time.
    dated_at_upload: Mapped[bool] = mapped_column(Boolean, default=False)


class ExternalModelMetric(Base):
    """One published model's metrics inside a snapshot. Null = not published."""

    __tablename__ = "external_model_metrics"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    snapshot_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("external_snapshots.id"), index=True)
    ext_model_slug: Mapped[str] = mapped_column(String(128), index=True)
    ext_model_name: Mapped[str] = mapped_column(String(200))
    ext_creator: Mapped[str | None] = mapped_column(String(100), nullable=True)
    intelligence_index: Mapped[float | None] = mapped_column(Float, nullable=True)
    coding_index: Mapped[float | None] = mapped_column(Float, nullable=True)
    math_index: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_in: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_out: Mapped[float | None] = mapped_column(Float, nullable=True)
    price_blended: Mapped[float | None] = mapped_column(Float, nullable=True)
    output_tps: Mapped[float | None] = mapped_column(Float, nullable=True)
    ttft_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    ttfat_s: Mapped[float | None] = mapped_column(Float, nullable=True)
    prompt_length: Mapped[str] = mapped_column(String(16), default="medium")
    measurement_window: Mapped[str] = mapped_column(String(16), default="5d")


class ExternalModelMap(Base):
    """Operator mapping: RouteForge model name -> published model slug."""

    __tablename__ = "external_model_map"

    model: Mapped[str] = mapped_column(String(100), primary_key=True)
    ext_model_slug: Mapped[str] = mapped_column(String(128))
    mapped_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    mapped_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
