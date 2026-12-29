"""Admin API (Phase 3): applications, tokens, per-app policy, usage.

All routes except /admin/login require an admin session cookie. This surface is
separate from the token-authed serving API (/v1/*) — different auth, different
audience. The dashboard (Phase 4) is the only intended client.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import math
import os
import re
import time
from typing import Any, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, Body, Depends, HTTPException, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, SecretStr, StrictFloat, StrictInt, field_validator
from sqlalchemy import case, func, select

from app.apps import store
from app.apps.admin_auth import SESSION_COOKIE, require_admin
from app.apps.calibration_sets import (
    CalibrationError, validate_bounds, validate_recommendation,
)
from app.apps.langfuse_provision import (
    PROJECT_NAME_MIN, LangfuseProvisioner, ProvisionError, created_at_tag, encrypt_secret,
)
from app.apps.cache_miss import cache_report
from app.apps.trajectory_report import is_valid_key, timeline, trajectory_summary
from app.apps.credential_cap import valid_cap
from app.apps.models import (AppToken, OutcomeFeedback, RoutingOutcome,
                             ServiceCredential, TrajectoryEnvelope, USAGE_REASONS,
                             UsageRecord)
from app.apps.outcomes import _WORKLOAD_RE, _validate_tag
from app.apps.policy_lint import price_warnings
from app.apps.probe import probe_endpoint
from app.apps.secret_box import (decrypt_or_none, encrypt_required,
                                  endpoint_key_encryption_problem)
from app.apps.policy import AppPolicyView, alias_pairs, floor_pairs, policy_view_from
from app.apps.snapshot import build_config_snapshot
from app.apps.tokens import new_service_credential, new_token
from app.api.routes import _sanitize_session_id
from app.config.schema import QUALITY_FLOOR_MODES
from app.models import REASONING_EFFORTS, ReasoningEffort
from app.policy.compile import (TELEMETRY_IOS, PolicyViolation, check_invariants, compile_policy,
                                resolve_risk_min_score_ceiling, validate_effective)
from app.routing.pricing import savings_price_warnings
from app.routing.calibration import COST_ESTIMATE_STANCES
from app.routing.adaptive import (ADAPTIVE_ROUTING_MODES, parse_mode as parse_adaptive_mode,
                                  parse_sample_rate as parse_adaptive_rate,
                                  resolve_adaptive_routing)
from app.routing.effort import effort_app_field_errors, resolve_effort_policy
from app.policy.effective import PROTECTED_ENTITIES
from app.policy.guard.adapters import GUARD_PROTOCOLS, OUTPUT_CAPABLE_PROTOCOLS
from app.policy.guard.config import (GuardConfigError, parse_guard_config,
                                     resolve_guard_preset)
from app.policy.enums import (
    PII_MODES,
    POLICY_MODES,
    PROMPT_RETENTION_VALUES,
    RESIDENCY,
    RISK_CLASS,
    SENSITIVITY,
    STREAM_MODES,
)
from app.policy.recognizers import PRESIDIO_BUILTINS, validate_recognizer
from app.policy.trajectory import (ANONYMOUS_KEY, TRAJECTORY_MODES, inheritance_scope,
                                   inherited_types)

admin_router = APIRouter(prefix="/admin", tags=["admin"])


# --- serialization helpers --------------------------------------------------

def _iso(v: dt.datetime | None) -> str | None:
    return v.isoformat() if v is not None else None


def _token_dict(t) -> dict:
    # An active token past its `expires_at` is reported as "expired": it is
    # refused exactly like a revoked one, so it must not count as active.
    status = "expired" if t.status == "active" and store.token_expired(t) else t.status
    return {"id": t.id, "prefix": t.prefix, "name": t.name, "status": status,
            "created_at": _iso(t.created_at), "last_used_at": _iso(t.last_used_at),
            "revoked_at": _iso(t.revoked_at), "expires_at": _iso(t.expires_at and store._to_utc(t.expires_at)),
            "session": t.session_binding, "issued_by": t.issued_by,
            "workload": t.workload, "allowed_aliases": t.allowed_aliases,
            # B82: the lifetime cap (null = none); `spent_usd` / `reserved_usd`
            # are filled from the ledger by `_fill_token_spend` where a route
            # reads them, else null.
            "max_spend_usd": getattr(t, "max_spend_usd", None),
            "spent_usd": None, "reserved_usd": None}


async def _fill_token_spend(request: Request, apps: list[dict]) -> None:
    """B82: settled and in-flight spend of every capped token in `apps`'
    token lists, from the credential ledger. Best effort: a ledger error
    leaves them null (display only, never enforcement)."""
    capped = [t for a in apps for t in a.get("tokens") or []
              if t.get("max_spend_usd") is not None]
    if not capped:
        return
    try:
        spend = await request.app.state.credential_ledger.spend([t["id"] for t in capped])
    except Exception:
        logging.getLogger("serving.admin").warning(
            "credential spend read failed (shown as unknown)", exc_info=True)
        return
    for t in capped:
        t["spent_usd"], t["reserved_usd"] = spend.get(t["id"], (0.0, 0.0))


def _service_credential_dict(c) -> dict:
    return {"id": c.id, "application_id": c.application_id, "prefix": c.prefix,
            "name": c.name, "status": c.status, "created_at": _iso(c.created_at),
            "last_used_at": _iso(c.last_used_at), "revoked_at": _iso(c.revoked_at),
            "workload": c.workload, "allowed_aliases": c.allowed_aliases}


def _policy_dict(p) -> dict | None:
    if p is None:
        return None
    return {"allowed_tiers": p.allowed_tiers, "allowed_providers": p.allowed_providers,
            "allowed_models": p.allowed_models, "residency": p.residency,
            "max_spend_usd_per_day": p.max_spend_usd_per_day,
            "monthly_budget_usd": p.monthly_budget_usd,
            "max_cost_usd_per_request": p.max_cost_usd_per_request, "max_rpm": p.max_rpm,
            "max_tpm": p.max_tpm, "max_concurrent": p.max_concurrent,
            "cost_estimate_stance": p.cost_estimate_stance,
            "compression_enabled": p.compression_enabled, "capture_io": p.capture_io,
            "pii_detection": p.pii_detection, "stream_mode": p.stream_mode,
            "trajectory_mode": p.trajectory_mode,
            "policy_mode": p.policy_mode,
            "pii_entity_denylist": p.pii_entity_denylist,
            "pii_score_threshold": p.pii_score_threshold,
            "pii_exempt_patterns": p.pii_exempt_patterns,
            "tool_args_min_score": p.tool_args_min_score,
            "risk_min_score": p.risk_min_score,
            "model_aliases": p.model_aliases,
            "quality_floors": p.quality_floors,
            "quality_floor_mode": p.quality_floor_mode,
            "adaptive_routing": p.adaptive_routing,
            "adaptive_routing_sample_rate": p.adaptive_routing_sample_rate,
            "reasoning_effort_routing": p.reasoning_effort_routing,
            "reasoning_effort_sample_rate": p.reasoning_effort_sample_rate,
            "reasoning_effort_workloads": p.reasoning_effort_workloads,
            "content_guard": p.content_guard,
            "governance_narrowings": p.governance_narrowings}


_INVALID_ENV_MASK = "(invalid: not an env var name \u2014 edit to fix)"


def _masked_api_key_env(v: str | None) -> str | None:
    """api_key_env must be an env-var NAME. A value stored before that
    validation existed may be a raw key; never echo it back."""
    if v is None or _ENV_NAME_RE.match(v):
        return v
    return _INVALID_ENV_MASK


def _api_key_source(m) -> str | None:
    """B68: which credential this row uses -- "stored" (an encrypted key given
    at onboarding), "env" (api_key_env) or None. Never the key itself."""
    return _source_of(getattr(m, "api_key_enc", None), m.api_key_env)


def _api_key_hint(m) -> str | None:
    """Last 4 characters of a stored key, only when the key is at least 12
    characters long (shorter keys get no hint: 4 of 8 characters is half the
    secret). None when nothing is stored or it no longer decrypts."""
    plain = decrypt_or_none(getattr(m, "api_key_enc", None))
    if plain is None or len(plain) < 12:
        return None
    return plain[-4:]


def _onboarded_dict(m) -> dict:
    return {"slug": m.slug, "display_name": m.display_name, "provider": m.provider,
            "tier": m.tier, "quality": m.quality, "price_input": m.price_input,
            "price_output": m.price_output,
            "price_cached_input": m.price_cached_input, "endpoint": m.endpoint,
            "api_key_env": _masked_api_key_env(m.api_key_env),
            # B68: write-only key. Neither the key nor its ciphertext is ever
            # returned -- only where the credential comes from and a hint.
            "api_key_source": _api_key_source(m),
            "api_key_hint": _api_key_hint(m),
            "context_window": m.context_window,
            "context_window_source": m.context_window_source,
            "enabled": m.enabled, "allowed_app_ids": m.allowed_app_ids,
            "probe_status": m.probe_status, "probe_error": m.probe_error,
            "notes": m.notes, "updated_at": _iso(m.updated_at),
            # P1b declarations (design §2/§8) -- the STORED, raw values (not
            # resolved: no provider-default fallback, no "unknown" backfill).
            # `ModelRegistry.effective_pool()` is what resolves these for
            # routing; this is what the operator declared for THIS row, so
            # the form can render exactly what was saved.
            "region": m.region, "prompt_retention": m.prompt_retention,
            "accepts_raw_sensitive": m.accepts_raw_sensitive,
            "role": getattr(m, "role", None) or "chat",
            "guard_protocol": getattr(m, "guard_protocol", None),
            # B82: concurrency admission across every app (null = no limit).
            "max_concurrent": getattr(m, "max_concurrent", None),
            # B66: declared capacity (declaration only; null = not declared).
            "declared_requests_per_minute": getattr(m, "declared_requests_per_minute", None),
            "declared_tokens_per_minute": getattr(m, "declared_tokens_per_minute", None),
            "declared_output_tokens_per_minute": getattr(m, "declared_output_tokens_per_minute", None),
            # B81: declared reasoning-effort levels (null = not declared).
            "reasoning_efforts": getattr(m, "reasoning_efforts", None)}


def _circuit_dict(st, now: float) -> dict:
    """Step-7 breaker state (B45) for one onboarded model row. `now` is a
    single `time.monotonic()` snapshot taken once per list call so every
    row's `open_until_s` is relative to the same instant. Per-process, like
    the breaker itself (app/gateway/breaker.py) -- THIS REPLICA's view only;
    another API replica may disagree.

    `open_until_s` is only meaningful while still counting DOWN to a retry --
    i.e. `state == "open"`. `half_open` keeps the same `open_until` timestamp
    internally (it is how the breaker recognizes the cooldown has elapsed),
    but that is now a moment in the past: surfacing it as "seconds from now"
    would render a negative number ("retry in -12s"), which reads as a bug
    rather than "already admitted". Clamp to None for every other state."""
    open_until_s = (st.open_until - now) if st.state == "open" else None
    return {"state": st.state, "consecutive_failures": st.consecutive_failures,
            "open_until_s": open_until_s}


def _effective_dict(app, settings) -> dict:
    """The compiled `EffectivePolicy`'s axis VALUES only -- no sources, no
    cross-axis rules, no version; the certificate (Task 9) already carries
    those on a served REQUEST. This is the fix for Task 9 review round 1's
    Important finding: `ui/src/admin/AppSettings.tsx` used to re-derive this
    same precedence client-side (`effDetectionFor`) and it drifted the moment
    a rung was added server-side -- `compile_policy`'s `allow_pii_downgrade`
    ceiling (app/policy/compile.py ~line 309) reassigns `detection` back to
    the deployment default whenever the ceiling is false and the resolved
    value is off/regex, INCLUDING the `passthrough` preset case, not just an
    explicit per-app override. A client-side mirror had no way to learn that
    without literally re-implementing `compile_policy`, and it fell behind.

    The fix is server-driven, not a better mirror: hand the client the
    already-compiled values and let it read them. `compile_policy` is pure
    and cheap (no DB, no I/O -- see its own docstring), so recomputing it on
    every app read is free; this is the one place it runs for the admin
    surface, and every `_app_dict` caller gets it, so GET and the PUT
    response can never disagree about what the app's policy actually
    resolves to."""
    view = policy_view_from(app)
    eff = compile_policy(view, settings)
    # B108: not a compiled axis (rule 2a) -- resolved by its own pure
    # function, the one `build_context` calls, so the console and the request
    # path can never disagree. `adaptive_routing` is min(deployment ceiling,
    # app setting): an `enforce` stored under a lower ceiling reads capped.
    adaptive_mode, adaptive_rate = resolve_adaptive_routing(settings, view)
    # B81 step 2a: same reasoning -- the request path's own resolver. The
    # mode is min(ceiling, app); a stored value the CURRENT `levels` range no
    # longer accepts reads `off` here exactly as it resolves per request.
    effort = resolve_effort_policy(settings, view, None)
    return {
        "model_input": eff.protection.model_input,
        "client_output": eff.protection.client_output,
        "telemetry_io": eff.protection.telemetry_io,
        "detection": eff.protection.detection,
        "content_integrity": eff.protection.content_integrity,
        # B69: the EFFECTIVE tool-argument bar (inherit + pii_score_threshold
        # folded in), so the console never re-derives it.
        "tool_args_min_score": eff.protection.tool_args_min_score,
        # B122: the EFFECTIVE risk-floor bar (0.0 unset; the ceiling when a
        # stored value is above it) and the deployment ceiling itself, so the
        # console can show the legal range without re-deriving it.
        "risk_min_score": eff.protection.risk_min_score,
        "max_risk_min_score": resolve_risk_min_score_ceiling(settings),
        # P1b app-side data-handling requirements (design doc §3). Server-
        # resolved so the console never re-derives normalisation itself.
        "allowed_regions":
            sorted(eff.allowed_regions) if eff.allowed_regions else None,
        "require_no_retention": eff.require_no_retention,
        "adaptive_routing": adaptive_mode,
        "adaptive_routing_sample_rate": adaptive_rate,
        "reasoning_effort_routing": effort.mode,
        "reasoning_effort_sample_rate": effort.sample_rate,
        # Content guard: the compiled mode and which layers are configured
        # (names only, never rule values or the judge policy). An unparseable
        # stored config compiles to a layerless enforce deny: no layers listed.
        "content_guard_mode": eff.protection.content_guard_mode,
        "content_guard_layers": _guard_layers(eff.protection.content_guard),
        # B131/B133: the rung the mode came from, the preset it resolved
        # through, the deployment ceiling (a locked minimum in the console),
        # and the compiled per-category actions (after the ceiling raise).
        "content_guard_source": eff.protection.sources.get("content_guard", ""),
        "content_guard_preset": eff.protection.content_guard_preset,
        "content_guard_required": eff.protection.content_guard_required,
        "content_guard_category_actions": (
            dict(eff.protection.content_guard.category_actions)
            if eff.protection.content_guard is not None else {}),
    }


def _guard_layers(cfg) -> list[str]:
    if cfg is None:
        return []
    return [name for name, on in (("deterministic", bool(cfg.rules)),
                                  ("classifier", cfg.classifier is not None),
                                  ("judge", cfg.judge is not None)) if on]


def _app_dict(app, *, with_children: bool = True, settings=None) -> dict:
    d = {"id": app.id, "name": app.name, "owner_email": app.owner_email,
         "status": app.status, "default_residency": app.default_residency,
         "langfuse_project_id": app.langfuse_project_id,
         "langfuse_host": app.langfuse_host,
         "has_langfuse_keys": bool(app.langfuse_public_key and app.langfuse_secret_key_enc),
         "created_at": _iso(app.created_at)}
    if with_children:
        d["policy"] = _policy_dict(app.policy)
        d["tokens"] = [_token_dict(t) for t in sorted(
            app.tokens, key=lambda t: t.created_at or dt.datetime.min)]
        # `settings` is optional only so a caller with no deployment context
        # (there is none in this codebase today) degrades to omitting the
        # block rather than crashing -- every real call site below passes it.
        if settings is not None:
            d["effective"] = _effective_dict(app, settings)
    return d


# --- request models ---------------------------------------------------------

class LoginIn(BaseModel):
    email: str
    password: str


class CreateAppIn(BaseModel):
    id: str
    name: str
    owner_email: str | None = None
    default_residency: str = "any"


class UpdateAppIn(BaseModel):
    name: str | None = None
    owner_email: str | None = None
    status: str | None = None
    default_residency: str | None = None


# pii_exempt_patterns caps (ReDoS/DoS guard on operator-supplied regex).
MAX_EXEMPT_PATTERNS = 25
MAX_EXEMPT_PATTERN_LEN = 200


INT32_MAX = 2_147_483_647


class PolicyIn(BaseModel):
    allowed_tiers: list[str] | None = None
    allowed_providers: list[str] | None = None
    allowed_models: list[str] | None = None
    residency: str | None = None
    max_spend_usd_per_day: float | None = None
    monthly_budget_usd: float | None = None   # display only; never enforced
    max_cost_usd_per_request: float | None = None  # None = inherit budgets.default_max_spend_usd
    # INTEGER columns: a value past int32 is a 422 here, not a DB error (500).
    max_rpm: int | None = Field(None, le=INT32_MAX)
    # B59: tokens per rolling minute / requests in flight. None = no limit.
    max_tpm: StrictInt | None = Field(None, le=INT32_MAX)   # strict: true/"5"/5.0 -> 422
    max_concurrent: StrictInt | None = Field(None, le=INT32_MAX)
    # B64: conservative | calibrated. None = conservative.
    cost_estimate_stance: str | None = None
    compression_enabled: bool | None = None   # None = inherit global Headroom toggle
    capture_io: str | None = None   # None = inherit global; off|redacted|full
    pii_detection: str | None = None   # None = inherit global; off|regex|presidio
    stream_mode: str | None = None   # None = inherit (reject inbound stream); see STREAM_MODES
    # Protection posture, independent of `residency` (which is placement only).
    # None = inherit serving.policy.default_policy_mode; enforced|passthrough.
    policy_mode: str | None = None
    # Narrow the gate WITHOUT disabling it: entity types to detect-but-not-redact
    # for this app (false positives that mangle mandatory field values), and a
    # minimum Presidio confidence below which a match is dropped. US_SSN can
    # never be denylisted (rules 3/8). See docs/reference/per-app-config.md.
    pii_entity_denylist: list[str] | None = None
    pii_score_threshold: float | None = None
    # Type-independent complement to pii_entity_denylist: regexes over the
    # detected entity's VALUE (fullmatch). US_SSN can never be exempted
    # (rules 3/8). See docs/reference/per-app-config.md.
    pii_exempt_patterns: list[str] | None = None
    # P1a data-handling axes (types only here -- validation is Task 3).
    # None = inherit; see app/policy/compile.py for how these resolve.
    model_input: str | None = None
    client_output: str | None = None
    content_integrity: str | None = None
    escalate_residency_on_detection: bool | None = None
    # B72: off | header | sticky (app/policy/trajectory.py). None = inherit (off).
    trajectory_mode: str | None = None
    # B69: minimum detector score [0,1] for rewriting a span inside tool-call
    # arguments. None = inherit serving.yaml policy.tool_args_min_score.
    tool_args_min_score: float | None = None
    # B122: below this detector score a span of a serving.yaml
    # `tool_args_bar_types` type is ignored for the RISK FLOOR (tier) only.
    # None = 0.0. Must be <= serving.yaml policy.max_risk_min_score (422).
    risk_min_score: float | None = None
    # P1b app-side data-handling requirements (design doc §3; types only here
    # -- shape/normalisation validation is app/policy/compile.py::
    # validate_effective, like every other axis). None = no constraint. No
    # enforcement yet (Tasks 3-5 own narrowing the candidate set).
    allowed_regions: list[str] | None = None
    require_no_retention: bool | None = None
    # Pinned model aliases {name -> model slug}. A PUT carrying this REPLACES
    # the whole map (not a per-key merge); clear it with `reset`. Validated
    # against the registry in `_validate_model_aliases`.
    model_aliases: dict[str, str] | None = None
    # B80 per-app quality floors {workload -> floor} and floor mode. Raise-only
    # against the deployment's floors; validated in `_validate_quality_floors`.
    # Typed loosely so a bad shape is our 422 naming the field, not pydantic's.
    quality_floors: Any = None
    quality_floor_mode: str | None = None
    # B108 per-app Switchyard advisor: off | shadow | enforce, and the share
    # (0..1) of `enforce` requests the proposal is applied to. None = inherit
    # (the deployment ceiling capped at shadow; rate 1.0). Typed loosely so a
    # bad value is our 422 naming the field. Validated in
    # `_validate_adaptive_routing`; the effective (capped) mode is returned
    # under `effective.adaptive_routing`.
    adaptive_routing: Any = None
    adaptive_routing_sample_rate: Any = None
    # B81 step 2a router-chosen reasoning effort: off | shadow | enforce, the
    # share (0..1) of `enforce` requests treated, and the app's own
    # {workload -> level} table (a whole-map replace, like model_aliases;
    # overrides the deployment's table key by key -- not raise-only). None =
    # inherit. Typed loosely so a bad value is our 422 naming the field;
    # validated by `app/routing/effort.py::effort_app_field_errors`. The
    # effective (capped) mode is returned under
    # `effective.reasoning_effort_routing`.
    reasoning_effort_routing: Any = None
    reasoning_effort_sample_rate: Any = None
    reasoning_effort_workloads: Any = None
    # Content guard config object (a whole-object replace, like model_aliases;
    # clear it with `reset`). Typed loosely so a bad shape is our 422 naming
    # the reason (`CONTENT_GUARD_INVALID: ...`), validated by the one compiler
    # path (`validate_effective`) plus `_validate_guard_refs` for model slugs.
    content_guard: dict | None = None
    # B95: the governance narrowings this app's clients may request through
    # `x-routeforge-governance` -- a subset of placement / max_tier /
    # require_verification / no_cache. `[]` = state recording only; `reset`
    # it to NULL = not opted in (a request carrying the header is refused).
    # Typed loosely so a bad shape is our 422, validated in
    # `_validate_governance_narrowings`.
    governance_narrowings: Any = None
    # --- the one escape from the merge -------------------------------------
    # This PUT is a MERGE: `null` means "leave the stored value alone", which
    # plenty of callers depend on. That left no way to put a field BACK to NULL
    # ("inherit the deployment default") once it had been set — an operator who
    # set pii_score_threshold=0.85 or policy_mode=passthrough was stuck with it.
    # `reset` names the fields to NULL out, applied after the merge. It is
    # additive and explicit: merge semantics are unchanged, and a field is only
    # cleared when it is named here. Names are validated against
    # `store.POLICY_FIELDS` (422 on an unknown name — never silently ignored),
    # and naming a field here AND giving it a non-null value in the same request
    # is a 422 rather than a silent precedence rule. Every clamp below keys on
    # the post-RESET effective value, so a reset can never sneak an app into a
    # posture the clamps forbid.
    reset: list[str] | None = None


class LangfuseCredsIn(BaseModel):
    """Partial update (B33): any subset of the four fields; an omitted field
    keeps its stored value, `secret_key` omitted = keep the stored secret.
    A supplied value that is blank or whitespace-only is a 422 -- a blank would
    still encrypt to a non-empty Fernet token and silently unlock 'full'
    capture with no valid sink (fail closed)."""
    host: str | None = None
    public_key: str | None = None
    secret_key: str | None = None
    project_id: str | None = None

    @field_validator("host", "public_key", "secret_key", "project_id")
    @classmethod
    def _not_blank(cls, v: str | None) -> str | None:
        if v is None:
            return v
        v = v.strip()
        if not v:
            raise ValueError("must not be blank")
        return v

    @field_validator("host")
    @classmethod
    def _host_is_url(cls, v: str | None) -> str | None:
        # Mirror onboard_model's endpoint check (~admin_routes.py:431), and
        # refuse userinfo (`user:pass@host`) and anything urlparse rejects.
        if v is None:
            return v
        from urllib.parse import urlparse
        try:
            u = urlparse(v)
            u.port  # noqa: B018 -- raises ValueError on a bad port
        except ValueError:
            raise ValueError("host is not a valid URL")
        if u.scheme not in ("http", "https") or not u.hostname:
            raise ValueError("host must be an http(s) URL")
        if "@" in u.netloc:
            raise ValueError("host must not contain credentials (user:pass@)")
        return v


# Longest lifetime a caller may ask for with `expires_in_s` (30 days). An
# attempt-scoped token lives for one attempt; anything longer-lived is an
# administrator's ordinary, non-expiring token.
MAX_TOKEN_EXPIRES_IN_S = 30 * 24 * 3600


MAX_SCOPE_ALIASES = 32


class _ScopeIn(BaseModel):
    """B143 scope fields shared by token and service-credential creation."""
    # Fixed workload tag (same rule as the `x-routeforge-workload` header).
    workload: str | None = None
    # 1-32 unique alias names; checked against the app's policy on create.
    allowed_aliases: list[str] | None = None

    @field_validator("workload")
    @classmethod
    def _workload_is_a_valid_tag(cls, v: str | None) -> str | None:
        if v is None:
            return None
        tag = _validate_tag(v)
        if tag is None:
            raise ValueError("workload must be a valid workload tag")
        return tag

    @field_validator("allowed_aliases")
    @classmethod
    def _aliases_shape(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if not 1 <= len(v) <= MAX_SCOPE_ALIASES:
            raise ValueError(
                f"allowed_aliases must hold 1-{MAX_SCOPE_ALIASES} names "
                "(omit it for an unscoped credential)")
        if len(set(v)) != len(v):
            raise ValueError("allowed_aliases must not repeat a name")
        return v


async def _check_aliases_exist(session, app_id: str, aliases: list[str] | None) -> None:
    """422 `unknown_alias` unless every name is a current key of the
    application's policy `model_aliases`."""
    if not aliases:
        return
    app = await store.get_application_with_policy(session, app_id)
    known = set((app.policy.model_aliases or {}) if app and app.policy else {})
    unknown = sorted(a for a in aliases if a not in known)
    if unknown:
        raise HTTPException(422, f"unknown_alias: {', '.join(unknown)}")


class TokenIn(_ScopeIn):
    name: str = "default"
    # Optional: refused (like a revoked token) this many seconds after creation.
    expires_in_s: int | None = Field(default=None, ge=1, le=MAX_TOKEN_EXPIRES_IN_S)
    # Optional: refused unless the call's `x-routeforge-session` equals this.
    session: str | None = None
    # B82: optional lifetime spend cap in USD (finite, > 0, <= 1 000 000).
    # Enforced atomically across replicas (app/apps/credential_cap.py).
    # Fixed at issue: revoke and reissue to change it.
    max_spend_usd: float | None = None

    @field_validator("max_spend_usd")
    @classmethod
    def _cap_is_a_valid_amount(cls, v: float | None) -> float | None:
        return valid_cap(v)

    @field_validator("session")
    @classmethod
    def _session_is_a_valid_header_value(cls, v: str | None) -> str | None:
        # Must be a value `x-routeforge-session` can actually carry, or the
        # token could never authenticate.
        if v is not None and _sanitize_session_id(v) != v:
            raise ValueError("session must be 1-128 chars of [A-Za-z0-9._:-]")
        return v


class ServiceCredentialIn(_ScopeIn):
    name: str = "default"


class OnboardIn(BaseModel):
    slug: str
    display_name: str
    tier: str                       # cheap|mid|frontier
    endpoint: str
    api_key_env: str | None = None
    # B68: the endpoint's API key itself, stored encrypted (ENCRYPTION_KEY)
    # and never returned. Exactly one of api_key / api_key_env per model:
    # both -> 422. On PUT an OMITTED api_key preserves the stored key
    # -- the console cannot resubmit a write-only value -- and (B153) an OMITTED
    # api_key_env preserves the stored env-var name; an explicit `null` clears
    # either, and a non-null api_key_env replaces the stored key. See `_resolved_api_key`. SecretStr keeps it out of any
    # repr/log of the body.
    api_key: SecretStr | None = None
    price_input: float
    price_output: float
    # B82: the most requests in flight on this endpoint across every app and
    # replica; null = no limit. Full-replace like the other optional fields.
    max_concurrent: int | None = Field(default=None, ge=1, le=100_000)
    # B66: capacity the operator DECLARES for the offline simulator. Nothing
    # at request time reads these (max_concurrent above is the enforced one,
    # and the simulator's `max_concurrency`). Full-replace; null = not declared.
    declared_requests_per_minute: StrictFloat | None = Field(default=None, gt=0, allow_inf_nan=False)
    declared_tokens_per_minute: StrictFloat | None = Field(default=None, gt=0, allow_inf_nan=False)
    declared_output_tokens_per_minute: StrictFloat | None = Field(default=None, gt=0,
                                                         allow_inf_nan=False)
    # USD/1M for prompt tokens this endpoint served from its own prompt
    # cache. None = undeclared -> price_for bills cached tokens at the full
    # price_input rate (no invented discount). Like accepts_raw_sensitive
    # below (not like region/prompt_retention), this field does NOT
    # full-replace on omission: an omitted field PRESERVES the stored value
    # and only an explicit null CLEARS it -- see `_resolved_price_cached_input`.
    # A price silently reverting to "no discount" on an unrelated edit would
    # overstate spend with no operator action.
    price_cached_input: float | None = None
    quality: float | None = None
    context_window: int | None = None
    allowed_app_ids: list[str] | None = None
    notes: str | None = None
    enabled: bool = True
    # P1b endpoint data-handling declarations (design §2/§8; Task 1's DB
    # columns and store.upsert_onboarded already accept these -- this is the
    # admin-HTTP wiring that was missing). None = undeclared ("unknown" at
    # resolution time -- app/policy/feasible.py::_declared reads None the
    # same way it reads an explicit "unknown"). `accepts_raw_sensitive` is a
    # JSON boolean here, matching the DB column -- the YAML pool's string
    # token form ("true"/"false"/"unknown") is a different surface (Task 1's
    # concern note) and not this one.
    # Free customer vocabulary (design §2) -- deliberately unvalidated (no
    # RouteForge-owned geography enum), so the literal string "unknown"
    # typed into the form is a legal, storable value here and reads back
    # indistinguishable from an omitted/null region: both resolve to
    # "unknown" at app/policy/feasible.py::_declared. Not worth guarding
    # against -- same resolved behaviour either way -- just a trap for a
    # reader who expects the stored string to prove which one happened.
    region: str | None = None
    prompt_retention: str | None = None       # none|retained|unknown, or None (undeclared)
    # Content guard: a `guard` row is a classifier endpoint, never routed for
    # user traffic. None reads as chat. `guard_protocol` is required for guard
    # and refused otherwise (`_static_validate_guard_role`). On PUT an omitted value keeps the stored one (a guard row never silently becomes chat); explicit values replace.
    role: Literal["chat", "guard"] | None = None
    guard_protocol: str | None = None
    # JSON boolean; None (undeclared). UNLIKE every other optional field on
    # this route (including region/prompt_retention above), an OMITTED
    # accepts_raw_sensitive on a PUT/re-POST does NOT full-replace to None --
    # see `_resolved_accepts_raw_sensitive` below for why, and do not "fix"
    # this back into consistency with the other fields.
    accepts_raw_sensitive: bool | None = None
    # B81: the reasoning-effort levels this endpoint supports, as the operator
    # DECLARES them (not probed, not verified). None = undeclared = unknown:
    # every request is eligible and its effort is forwarded as-is. A request
    # naming a level a declaration leaves out makes this model ineligible
    # (app/policy/feasible.py). Full-replace like region/prompt_retention.
    # Stored de-duplicated in the SDK's canonical order; an empty list is
    # refused -- omit the field to declare nothing.
    reasoning_efforts: list[ReasoningEffort] | None = None

    @field_validator("reasoning_efforts")
    @classmethod
    def _canonical_efforts(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if not v:
            raise ValueError("list at least one level, or omit reasoning_efforts "
                             "to leave it undeclared")
        return [e for e in REASONING_EFFORTS if e in set(v)]


class RecognizerIn(BaseModel):
    name: str
    regex: str
    score: float = 0.85
    enabled: bool = True


class RuleIn(BaseModel):
    entities: list[str]
    sensitivity: str
    risk_class: str
    residency: str
    require_verification: bool = False


class PrivacyProfileIn(BaseModel):
    recognizers: list[RecognizerIn] = []
    rules: list[RuleIn] = []


def _validate_profile(body: PrivacyProfileIn) -> None:
    """Whole-profile validation, run BEFORE any persistence. Raises ValueError
    (caught by the caller -> 422) on the first violation found."""
    if len(body.recognizers) > 32:
        raise ValueError("too many recognizers (max 32)")
    if len(body.rules) > 64:
        raise ValueError("too many rules (max 64)")
    names: set[str] = set()
    for r in body.recognizers:
        if not (0.0 <= r.score <= 1.0):
            raise ValueError(f"recognizer {r.name!r} score {r.score!r} out of range [0.0, 1.0]")
        validate_recognizer(r.name, r.regex)  # raises ValueError
        if r.name in names:
            raise ValueError(f"duplicate recognizer {r.name!r}")
        names.add(r.name)
    known = PRESIDIO_BUILTINS | names
    for rule in body.rules:
        if rule.sensitivity not in SENSITIVITY:
            raise ValueError(f"bad sensitivity {rule.sensitivity!r}")
        if rule.risk_class not in RISK_CLASS:
            raise ValueError(f"bad risk_class {rule.risk_class!r}")
        if rule.residency not in RESIDENCY:
            raise ValueError(f"bad residency {rule.residency!r}")
        for e in rule.entities:
            if e not in known:
                raise ValueError(f"unknown entity {e!r}")


# --- auth endpoints ---------------------------------------------------------

@admin_router.post("/login")
async def login(body: LoginIn, request: Request, response: Response) -> dict:
    from app.apps.admin_auth import authenticate
    async with request.app.state.db.session() as session:
        admin = await authenticate(session, body.email, body.password)
        if admin is not None:
            await session.commit()  # nothing to persist, but keep the pattern
    if admin is None:
        raise HTTPException(401, "invalid credentials")
    sid = request.app.state.admin_sessions.create(admin.id)
    response.set_cookie(SESSION_COOKIE, sid, httponly=True, samesite="lax")
    return {"email": admin.email}


@admin_router.post("/logout")
async def logout(request: Request, response: Response) -> dict:
    request.app.state.admin_sessions.delete(request.cookies.get(SESSION_COOKIE))
    response.delete_cookie(SESSION_COOKIE)
    return {"ok": True}


@admin_router.get("/me")
async def me(request: Request, admin_id: str = Depends(require_admin)) -> dict:
    """Session identity plus the deployment's read-only policy envelope.

    The console needs the second half to be honest about two things it
    otherwise has to guess at. (1) A per-app field left null inherits a
    deployment default, and a control that renders that as a bare
    "(global default)" tells the operator nothing — it can now name the
    value being inherited. (2) The deployment ceilings decide whether a
    posture is reachable AT ALL; without them the UI can only offer
    `passthrough` and let the write fail with a 422.

    Deliberately read-only. These live in `serving.yaml` (the operator's
    ConfigMap) and constrain what an admin may do — an admin-editable
    ceiling would not be a ceiling. Nothing here is per-tenant or secret:
    it is the same envelope every app in this deployment sits inside.
    """
    s = request.app.state.settings
    return {
        "admin_id": admin_id,
        "deployment": {
            "default_policy_mode": s.serving.default_policy_mode,
            "default_pii_detection": s.serving.pii_detection,
            "default_capture_io": s.serving.observability.langfuse.capture_io,
            # B15(c): whether "Create a project for this app" is offered.
            "langfuse_provisioning": _langfuse_provisioning_on(s),
            "reject_stream_requests": s.serving.reject_stream_requests,
            "allow_app_passthrough": s.serving.allow_app_passthrough,
            "allow_app_pii_downgrade": s.serving.allow_app_pii_downgrade,
            # B80: the deployment's floors, so the settings page can show an
            # app value beside the one it can only raise.
            "quality_floors": {
                "mode": s.routing.quality_floors.mode,
                "workloads": dict(s.routing.quality_floors.workloads),
            },
        },
    }


# --- applications -----------------------------------------------------------

@admin_router.get("/applications")
async def list_applications(request: Request, _: str = Depends(require_admin)) -> list:
    async with request.app.state.db.session() as session:
        out = []
        for app in await store.list_applications(session):
            full = await store.get_application_with_policy(session, app.id)
            out.append(_app_dict(full, settings=request.app.state.settings))
    await _fill_token_spend(request, out)
    return out


@admin_router.post("/applications")
async def create_application(body: CreateAppIn, request: Request,
                             _: str = Depends(require_admin)) -> dict:
    # Validated against the enum like every other placement/posture field. It
    # is not cosmetic: a policy row with a null `residency` inherits
    # `app.default_residency` (see `policy_view_from`), so a typo here becomes
    # that app's placement. Unvalidated, it was the way an unparseable
    # residency reached the request path at all.
    if body.default_residency not in RESIDENCY:
        raise HTTPException(422, f"bad default_residency {body.default_residency!r}")
    async with request.app.state.db.session() as session:
        if await store.get_application(session, body.id) is not None:
            raise HTTPException(409, f"application {body.id!r} already exists")
        await store.create_application(
            session, app_id=body.id, name=body.name, owner_email=body.owner_email,
            default_residency=body.default_residency)
        # Issue one initial token and return the plaintext ONCE.
        raw = new_token()
        await store.add_token(session, application_id=body.id, raw_token=raw,
                              name="default")
        await session.commit()
    settings = request.app.state.settings
    provisioning = None
    if _langfuse_provision_on_create(settings):
        # B15(c), opt-in: give the app its own Langfuse project now. Never
        # fails the create -- on failure the app stays on the shared project,
        # where capture is never raw.
        try:
            outcome = await _provision_app_langfuse(request, body.id)
            provisioning = {"status": "created" if outcome["created"] else "existing"}
        except HTTPException as exc:
            provisioning = {"status": "failed", "detail": exc.detail}
        except Exception:  # noqa: BLE001 -- provisioning must never break app creation
            logging.getLogger("serving.admin").warning(
                "Langfuse provisioning raised for app %r (app stays on the shared "
                "project)", body.id)
            provisioning = {"status": "failed", "detail": "unexpected provisioning error"}
    async with request.app.state.db.session() as session:
        full = await store.get_application_with_policy(session, body.id)
        out = {"application": _app_dict(full, settings=settings), "token": raw}
    if provisioning is not None:
        out["langfuse_provisioning"] = provisioning
    return out


@admin_router.get("/applications/{app_id}")
async def get_application(app_id: str, request: Request,
                          _: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        full = await store.get_application_with_policy(session, app_id)
        if full is None:
            raise HTTPException(404, "application not found")
        out = _app_dict(full, settings=request.app.state.settings)
    await _fill_token_spend(request, [out])
    return out


@admin_router.patch("/applications/{app_id}")
async def update_application(app_id: str, body: UpdateAppIn, request: Request,
                            _: str = Depends(require_admin)) -> dict:
    # Same enum check as on create: this PATCH is the other door to
    # `app.default_residency`, and `store.update_application` whitelists the
    # column without validating it.
    if (body.default_residency is not None
            and body.default_residency not in RESIDENCY):
        raise HTTPException(422, f"bad default_residency {body.default_residency!r}")
    settings = request.app.state.settings
    async with request.app.state.db.session() as session:
        if body.default_residency is not None:
            # A policy row with no residency of its own inherits
            # `default_residency` (`policy_view_from`), so changing it changes
            # that app's effective policy -- and must pass the same rules a
            # policy PUT does. Without this, an off-prem `pii_detection: off` +
            # `capture_io: full` app could be moved to `onprem_only` here,
            # where pii off alone is not a declared posture (B31 review).
            current = await store.get_application_with_policy(session, app_id)
            if current is None:
                raise HTTPException(404, "application not found")
            if body.default_residency != current.default_residency:
                await _validate_default_residency_change(
                    current, body.default_residency, settings)
        app = await store.update_application(
            session, app_id, **body.model_dump(exclude_none=True))
        if app is None:
            raise HTTPException(404, "application not found")
        await session.commit()
        full = await store.get_application_with_policy(session, app_id)
        return _app_dict(full, settings=settings)


async def _validate_default_residency_change(app, new_default: str, settings) -> None:
    """Judge the post-write policy of `app` with `default_residency` moved to
    `new_default`, exactly as `set_policy` judges a policy PUT: compile it,
    run `validate_effective` + `check_invariants`, 422 on a violation. Only a
    policy row that sets no residency of its own is affected."""
    import dataclasses

    from app.apps.langfuse_provision import load_app_langfuse
    view = policy_view_from(app)
    if app.policy is None or not app.policy.residency:
        view = dataclasses.replace(view, residency=new_default)
    try:
        validate_effective(
            compile_policy(view, settings), settings,
            has_own_langfuse_project=lambda: load_app_langfuse(app) is not None)
        check_invariants(view, settings)
    except PolicyViolation as exc:
        raise HTTPException(422, exc.message)


def _langfuse_http_client():
    """Outbound client for verify-on-save. A seam so tests never touch the network.

    Private / in-cluster hosts are deliberately NOT blocked: the normal Langfuse
    address is `http://langfuse-web:3000`, so an SSRF allow-list of public
    ranges would break the main use case. The admin is trusted to point at
    internal services; the mitigations are no redirects, a hard total timeout,
    a capped body, and never sending a stored secret to a changed host."""
    import httpx
    return httpx.AsyncClient(timeout=5.0, follow_redirects=False)


_VERIFY_MAX_BODY = 64 * 1024


def _norm_origin(host: str | None) -> tuple | None:
    """scheme + host + port, normalised, for 'is this the same Langfuse'."""
    if not host:
        return None
    from urllib.parse import urlparse
    try:
        u = urlparse(host.strip())
        port = u.port or (443 if u.scheme == "https" else 80)
    except ValueError:
        return None
    return (u.scheme.lower(), (u.hostname or "").lower(), port)


def _effective_langfuse_host(app) -> tuple[str | None, str]:
    """(host, source): the app's own host, else the deployment LANGFUSE_HOST
    that `load_app_langfuse` falls back to (auto-provisioned apps)."""
    if app.langfuse_host:
        return app.langfuse_host, "app"
    env = os.environ.get("LANGFUSE_HOST") or None
    return env, "deployment"


async def _verify_langfuse_creds(host: str, public_key: str, secret_key: str,
                                 project_id: str) -> None:
    """Check the pair from THIS process (B33): reachable, accepted, and the
    pair's project is `project_id`. Raises HTTPException(422). Messages are built
    only from host / status / project ids -- never the secret."""
    import asyncio
    import httpx
    unreachable = HTTPException(
        422, f"host {host} is not reachable from the RouteForge API process "
             "(use the address the API container can reach, not the browser URL)")
    url = host.rstrip("/") + "/api/public/projects"
    body = b""
    try:
        async with asyncio.timeout(5):          # total, not per phase
            async with _langfuse_http_client() as c:
                async with c.stream("GET", url, auth=(public_key, secret_key)) as r:
                    status = r.status_code
                    if status == 200:
                        async for chunk in r.aiter_bytes():
                            body += chunk
                            if len(body) > _VERIFY_MAX_BODY:
                                raise HTTPException(
                                    422, "Langfuse returned HTTP 200 with an oversized body")
    except HTTPException:
        raise
    except (httpx.HTTPError, httpx.InvalidURL, OSError, TimeoutError):
        raise unreachable
    if status in (401, 403):
        raise HTTPException(422, "Langfuse rejected these keys")
    if status != 200:
        raise HTTPException(422, f"Langfuse returned HTTP {status}")
    try:
        ids = [str(x.get("id")) for x in (json.loads(body).get("data") or [])]
    except Exception:
        raise HTTPException(422, "Langfuse returned HTTP 200 with an unreadable body")
    if project_id not in ids:
        found = ", ".join(i[:64] for i in ids[:5]) if ids else "no project"
        raise HTTPException(
            422, f"these keys belong to project {found}, not {project_id}")


def _langfuse_summary(app) -> dict:
    """Non-secret read-back (B33). The secret is never returned; its last 4
    characters only when it is long enough (>= 12) that they reveal little."""
    from app.apps.langfuse_provision import decrypt_secret
    secret_set = bool(app.langfuse_secret_key_enc)
    last4 = None
    if secret_set:
        try:
            sk = decrypt_secret(app.langfuse_secret_key_enc)
            if len(sk) >= 12:
                last4 = sk[-4:]
        except Exception:
            last4 = None
    host, source = _effective_langfuse_host(app)
    return {"host": host, "host_source": source,
            "public_key": app.langfuse_public_key,
            "project_id": app.langfuse_project_id, "secret_set": secret_set,
            "secret_last4": last4}


@admin_router.get("/applications/{app_id}/langfuse")
async def get_langfuse_creds(app_id: str, request: Request,
                             _: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        app = await store.get_application_with_policy(session, app_id)
        if app is None:
            raise HTTPException(404, "application not found")
        return _langfuse_summary(app)


@admin_router.put("/applications/{app_id}/langfuse")
async def set_langfuse_creds(app_id: str, body: LangfuseCredsIn, request: Request,
                             verify: bool = True,
                             _: str = Depends(require_admin)) -> dict:
    """Manual per-app Langfuse creds for an air-gapped operator who can't reach
    the org-scoped provisioning API (B15). Stored the same way auto-provisioning
    stores them (secret encrypted at rest via `encrypt_secret`), so once set,
    `load_app_langfuse(app)` returns non-None and the app becomes
    capture_io='full'-eligible under the existing Phase-B lint in `set_policy`.

    Partial update; the merged set is verified against Langfuse from this
    process before anything is stored (`?verify=false` skips that for
    air-gapped setups and the response says `verified: false`).
    """
    from app.apps.langfuse_provision import decrypt_secret
    # Read, then close the session BEFORE the outbound call so no DB
    # connection is held open for up to 5 s of network wait.
    async with request.app.state.db.session() as session:
        cur = await store.get_application_with_policy(session, app_id)
        if cur is None:
            raise HTTPException(404, "application not found")
        stored_host, _src = _effective_langfuse_host(cur)
        stored_pub = cur.langfuse_public_key
        stored_pid = cur.langfuse_project_id
        stored_enc = cur.langfuse_secret_key_enc
        stored_sk = decrypt_secret(stored_enc) if stored_enc else None
        own_host = cur.langfuse_host
    host = body.host or stored_host
    pub = body.public_key or stored_pub
    pid = body.project_id or stored_pid
    sk = body.secret_key or stored_sk
    missing = [n for n, v in (("host", host), ("public_key", pub),
                              ("secret_key", sk), ("project_id", pid)) if not v]
    if missing:
        raise HTTPException(
            422, "no stored value to keep for: " + ", ".join(missing))
    if not body.secret_key:
        # The stored secret must only ever go to the host/key it was saved with.
        if (_norm_origin(host) != _norm_origin(stored_host)
                or pub != stored_pub):
            raise HTTPException(
                422, "changing the host or public key requires re-entering the secret key")
    if verify:
        await _verify_langfuse_creds(host, pub, sk, pid)
    async with request.app.state.db.session() as session:
        await store.update_application(
            session, app_id,
            langfuse_host=(body.host if body.host else own_host),
            langfuse_public_key=pub, langfuse_project_id=pid,
            langfuse_secret_key_enc=(encrypt_secret(sk) if body.secret_key
                                     else stored_enc))
        await session.commit()
        full = await store.get_application_with_policy(session, app_id)
        out = _app_dict(full, settings=request.app.state.settings)
        out["langfuse"] = _langfuse_summary(full)
        out["verified"] = bool(verify)
        return out


@admin_router.delete("/applications/{app_id}/langfuse")
async def delete_langfuse_creds(app_id: str, request: Request,
                                _: str = Depends(require_admin)) -> dict:
    """Remove the app's own Langfuse credential set. Refused while the app's
    resolved capture_io is 'full': raw capture requires the own project
    (CLAUDE.md rule 2) and removing it would strand that."""
    settings = request.app.state.settings
    async with request.app.state.db.session() as session:
        app = await store.get_application_with_policy(session, app_id)
        if app is None:
            raise HTTPException(404, "application not found")
        eff = compile_policy(policy_view_from(app), settings)
        if eff.protection.telemetry_io == "full":
            raise HTTPException(
                422, "this app's capture_io resolves to 'full', which requires its own "
                     "Langfuse project; set capture_io to redacted or off before "
                     "removing the credentials")
        await store.update_application(
            session, app_id, langfuse_host=None, langfuse_public_key=None,
            langfuse_project_id=None, langfuse_secret_key_enc=None)
        await session.commit()
        full = await store.get_application_with_policy(session, app_id)
        return _app_dict(full, settings=settings)


# --- B15(c): per-app Langfuse project provisioning ---------------------------

def _langfuse_provisioning_on(settings) -> bool:
    """The explicit provision action (and the console button) is available."""
    lf = settings.serving.observability.langfuse
    return bool(lf.enabled and lf.provision_projects)


def _langfuse_provision_on_create(settings) -> bool:
    """App creation also provisions: needs all three switches."""
    lf = settings.serving.observability.langfuse
    return _langfuse_provisioning_on(settings) and bool(lf.provision_on_create)


def _langfuse_cred_state(app) -> str:
    """'none' | 'complete' | 'partial' for the app's own credential columns."""
    core = (app.langfuse_project_id, app.langfuse_public_key, app.langfuse_secret_key_enc)
    if all(core):
        return "complete"
    if any(core) or app.langfuse_host:
        return "partial"
    return "none"


CREDENTIALS_CHANGED = "credentials_changed_during_provision"


def _provision_lock(request: Request, app_id: str) -> asyncio.Lock:
    """One provision at a time per app, within this process (B15(c) review M1):
    a console double-click must not create two Langfuse projects. Kept on
    app.state so each app instance (and its event loop) has its own locks.
    Best-effort across replicas -- the conditional credential write is what
    keeps concurrent provisions from overwriting each other there."""
    locks = getattr(request.app.state, "langfuse_provision_locks", None)
    if locks is None:
        locks = request.app.state.langfuse_provision_locks = {}
    return locks.setdefault(app_id, asyncio.Lock())


async def _provision_app_langfuse(request: Request, app_id: str) -> dict:
    """Give `app_id` its own Langfuse project, or report the one it has.

    Returns {"created", "reused_project"}; raises HTTPException with a
    content-free detail. Existing credentials -- operator-entered or earlier
    provisioned -- are never overwritten. Nothing is stored unless the whole
    provision succeeded, so a failure leaves the app on the shared project.
    No DB connection is held during the outbound calls."""
    settings = request.app.state.settings
    if not _langfuse_provisioning_on(settings):
        raise HTTPException(
            409, "Langfuse project provisioning is disabled for this deployment "
                 "(observability.langfuse.enabled and provision_projects must both be "
                 "true in serving.yaml)")
    async with _provision_lock(request, app_id):
        return await _provision_app_langfuse_locked(request, app_id)


async def _provision_app_langfuse_locked(request: Request, app_id: str) -> dict:
    settings = request.app.state.settings
    lf = settings.serving.observability.langfuse
    async with request.app.state.db.session() as session:
        app = await store.get_application(session, app_id)
        if app is None:
            raise HTTPException(404, "application not found")
        state = _langfuse_cred_state(app)
        created_tag = created_at_tag(app.created_at)
    if state == "complete":
        return {"created": False, "reused_project": False}
    if state == "partial":
        raise HTTPException(
            409, "this application has partial Langfuse credentials; complete them "
                 "(PUT .../langfuse) or remove them (DELETE .../langfuse) first")
    if len(app_id) < PROJECT_NAME_MIN:
        raise HTTPException(
            422, f"application id {app_id!r} is too short to name a Langfuse project "
                 f"(Langfuse needs {PROJECT_NAME_MIN}-60 characters); attach a project by "
                 "hand with PUT .../langfuse instead")
    prov = LangfuseProvisioner.from_settings(lf)
    if not prov.is_configured():
        missing = prov.missing_env() or ["observability.langfuse.host"]
        raise HTTPException(
            503, "Langfuse project provisioning is not configured: "
                 + ", ".join(missing) + " not set")
    log = logging.getLogger("serving.admin")
    try:
        result = await prov.provision(app_id, created_tag)
    except ProvisionError as exc:
        log.warning("Langfuse provisioning failed for app %r: %s "
                    "(app stays on the shared project)", app_id, exc)
        raise HTTPException(502, str(exc))
    async with request.app.state.db.session() as session:
        # Conditional UPDATE: applies only while all four credential columns
        # are still empty, so a manual PUT (or another replica's provision)
        # that committed while we were calling Langfuse always wins.
        stored = await store.set_langfuse_creds_if_empty(
            session, app_id, host=result.creds.host,
            project_id=result.creds.project_id,
            public_key=result.creds.public_key,
            secret_key_enc=encrypt_secret(result.creds.secret_key))
        await session.commit()
    if not stored:
        # Ids only, never keys.
        log.warning("Langfuse key %s in project %s minted for app %r is unused "
                    "(credentials changed during provisioning); revoke it in Langfuse",
                    result.key_id, result.creds.project_id, app_id)
        raise HTTPException(
            409, f"{CREDENTIALS_CHANGED}: this application's Langfuse credentials were "
                 "set while provisioning ran and were kept. The key minted for it "
                 f"(key id {result.key_id}, project {result.creds.project_id}) is unused: "
                 "revoke it in Langfuse")
    return {"created": True, "reused_project": result.reused_project}


@admin_router.post("/applications/{app_id}/langfuse/provision")
async def provision_langfuse_project(app_id: str, request: Request,
                                     _: str = Depends(require_admin)) -> dict:
    """B15(c): create (or reuse) this application's own Langfuse project and
    store its key pair the same way manual credentials are stored. Idempotent.
    The secret key is never returned -- RouteForge is its only consumer."""
    outcome = await _provision_app_langfuse(request, app_id)
    async with request.app.state.db.session() as session:
        full = await store.get_application_with_policy(session, app_id)
        out = _app_dict(full, settings=request.app.state.settings)
        out["langfuse"] = _langfuse_summary(full)
    out.update(outcome)
    return out


@admin_router.put("/applications/{app_id}/policy")
async def set_policy(app_id: str, body: PolicyIn, request: Request,
                     _: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        app = await store.get_application_with_policy(session, app_id)
        if app is None:
            raise HTTPException(404, "application not found")

        # --- `reset`: validate the names before anything else looks at them.
        # store.POLICY_FIELDS is the authority on what a policy column is; an
        # unknown name is a typo that would otherwise silently leave the field
        # set, so it is refused rather than dropped.
        reset_fields = set(body.reset or ())
        unknown = sorted(reset_fields - store.POLICY_FIELDS)
        if unknown:
            raise HTTPException(
                422, f"reset names unknown policy field(s) {unknown}; legal fields: "
                f"{sorted(store.POLICY_FIELDS)}")
        # Naming a field in `reset` AND sending a value for it in the same
        # request is a contradiction ("clear it" + "set it to X"). Refuse it
        # instead of inventing a precedence rule: either order would be a silent
        # guess at intent on the exact fields (policy_mode, capture_io) where
        # guessing wrong changes the app's protection posture, and a UI that
        # emits both is buggy in a way the operator must be told about.
        conflicting = sorted(f for f in reset_fields if getattr(body, f, None) is not None)
        if conflicting:
            raise HTTPException(
                422, f"reset names field(s) {conflicting} that also carry a value in "
                "this request. Send either the value (to set it) or the name in "
                "`reset` (to clear it back to the deployment default), not both.")

        if body.residency is not None and body.residency not in RESIDENCY:
            raise HTTPException(422, f"bad residency {body.residency!r}")
        if body.pii_detection is not None and body.pii_detection not in PII_MODES:
            raise HTTPException(422, f"bad pii_detection {body.pii_detection!r}")
        if body.stream_mode is not None and body.stream_mode not in STREAM_MODES:
            raise HTTPException(422, f"bad stream_mode {body.stream_mode!r}")
        if body.capture_io is not None and body.capture_io not in TELEMETRY_IOS:
            raise HTTPException(
                422, f"bad capture_io {body.capture_io!r}; legal values: "
                f"{list(TELEMETRY_IOS)}")
        if body.trajectory_mode is not None and body.trajectory_mode not in TRAJECTORY_MODES:
            raise HTTPException(422, f"bad trajectory_mode {body.trajectory_mode!r}")
        if body.policy_mode is not None and body.policy_mode not in POLICY_MODES:
            raise HTTPException(422, f"bad policy_mode {body.policy_mode!r}")
        if body.pii_entity_denylist is not None:
            for ent in body.pii_entity_denylist:
                if ent in PROTECTED_ENTITIES:
                    raise HTTPException(
                        422, f"{ent!r} cannot be denylisted: it carries an absolute "
                        "redaction guarantee (CLAUDE.md rules 3/8)")
                if ent not in PRESIDIO_BUILTINS:
                    raise HTTPException(
                        422, f"unknown pii entity {ent!r} (not a Presidio built-in)")
        if body.pii_score_threshold is not None and not (
                0.0 <= body.pii_score_threshold <= 1.0):
            raise HTTPException(
                422, f"pii_score_threshold {body.pii_score_threshold!r} out of range [0.0, 1.0]")
        if body.tool_args_min_score is not None and not (
                0.0 <= body.tool_args_min_score <= 1.0):
            raise HTTPException(
                422, f"tool_args_min_score {body.tool_args_min_score!r} out of range [0.0, 1.0]")
        if body.risk_min_score is not None and not (0.0 <= body.risk_min_score <= 1.0):
            raise HTTPException(
                422, f"risk_min_score {body.risk_min_score!r} out of range [0.0, 1.0]")
        if body.max_cost_usd_per_request is not None and not body.max_cost_usd_per_request > 0:
            raise HTTPException(
                422, "max_cost_usd_per_request must be > 0. Omit it, or name it in "
                "`reset`, to inherit the deployment's budgets.default_max_spend_usd.")
        _validate_quality_floors(body.quality_floors, body.quality_floor_mode)
        if body.governance_narrowings is not None:
            body.governance_narrowings = _validate_governance_narrowings(
                body.governance_narrowings)
        _validate_adaptive_routing(body.adaptive_routing,
                                   body.adaptive_routing_sample_rate)
        _validate_reasoning_effort(body, request.app.state.settings)
        if body.pii_exempt_patterns is not None:
            if len(body.pii_exempt_patterns) > MAX_EXEMPT_PATTERNS:
                raise HTTPException(
                    422, f"pii_exempt_patterns: at most {MAX_EXEMPT_PATTERNS} patterns")
            for pat in body.pii_exempt_patterns:
                if len(pat) > MAX_EXEMPT_PATTERN_LEN:
                    raise HTTPException(
                        422, f"pii_exempt_patterns regex too long "
                        f"(>{MAX_EXEMPT_PATTERN_LEN} chars): {pat!r}")
                try:
                    re.compile(pat)
                except re.error as ex:
                    raise HTTPException(
                        422, f"invalid pii_exempt_patterns regex {pat!r}: {ex}")

        settings = request.app.state.settings
        stored = app.policy
        await _validate_policy_values(body, settings, session, stored, app_id)

        def _stored(field: str):
            """The stored value this write will leave behind, BEFORE the body's
            own value is layered on: NULL for anything named in `reset`.

            Every field of the post-write view below goes through this, and
            that is the whole safety argument for `reset`. A reset changes the
            effective post-write value, so validating `stored.<field>` directly
            would judge a state that is not the one being written — e.g.
            resetting `policy_mode` on an onprem_only + passthrough +
            capture_io=full app reverts the posture to the deployment default
            (normally `enforced`) and leaves an ENFORCED onprem_only app storing
            raw I/O, exactly what `CAPTURE_FULL_NEEDS_NO_PROTECTION`
            exists to forbid (CLAUDE.md rules 2/8). Routed through here, the
            compiled policy resolves to `enforced` — hence `model_input:
            redact` — and that write is refused, whole, like any other.
            """
            if field in reset_fields:
                return None
            return getattr(stored, field) if stored else None

        # --- The effective post-write policy, judged by the compiler.
        #
        # The PUT is a MERGE (see `exclude_none=True` below), so what must be
        # validated is "body value if provided, else the stored value, else the
        # deployment default" — the state that will actually land. Every clamp
        # this replaced keyed on such an `eff_*` value by hand, and the two
        # Criticals that shaped them are both merge bugs: a partial PUT judged
        # on a value it was about to overwrite, and a partial PUT skipping a
        # clamp entirely because the field it keys on was never mentioned (a
        # stored `pii_detection: off` app pushed to `capture_io: redacted`, or a
        # stored `stream_unverified` app flipped to `onprem_only`). Building one
        # post-write `AppPolicyView` and compiling it makes that structural:
        # there is no path by which a rule can read the body instead.
        #
        # `_stored` is what makes `reset` safe here — see its docstring. A reset
        # changes the effective post-write value, so the view below is built
        # from post-reset values and the write is judged on the state it
        # actually produces.
        def _merged(field: str):
            """Body value if this write carries one, else what the row will
            still hold afterwards (NULL for anything named in `reset`)."""
            value = getattr(body, field, None)
            return value if value is not None else _stored(field)

        # `residency` alone falls back to the APPLICATION's default, which is
        # not a policy column: a null policy residency inherits
        # `app.default_residency`, exactly as `policy_view_from` resolves it.
        # The three `reasoning_effort_*` fields are omitted, as `adaptive_routing`
        # is: none is a compiled axis (validated by `effort_app_field_errors`).
        post_write = AppPolicyView(
            residency=_merged("residency") or app.default_residency,
            capture_io=_merged("capture_io"),
            policy_mode=_merged("policy_mode"),
            pii_detection=_merged("pii_detection"),
            stream_mode=_merged("stream_mode"),
            model_input=_merged("model_input"),
            client_output=_merged("client_output"),
            content_integrity=_merged("content_integrity"),
            escalate_residency_on_detection=_merged(
                "escalate_residency_on_detection"),
            allowed_regions=_merged("allowed_regions"),
            require_no_retention=_merged("require_no_retention"),
            trajectory_mode=_merged("trajectory_mode"),
            pii_score_threshold=_merged("pii_score_threshold"),
            tool_args_min_score=_merged("tool_args_min_score"),
            risk_min_score=_merged("risk_min_score"),
            model_aliases=alias_pairs(_merged("model_aliases")),
            quality_floors=floor_pairs(_merged("quality_floors")),
            quality_floor_mode=_merged("quality_floor_mode"),
            content_guard=_merged("content_guard"),
        )
        # An app's own provisioned Langfuse project is the one condition the
        # compiler cannot see: it is DB state, not policy. Raw capture requires
        # it and nothing ever relaxes that (CLAUDE.md rule 2), so it is passed
        # in rather than inferred.
        #
        # Passed as a CALLABLE, and `validate_effective` only invokes it when
        # the effective capture is 'full' — matching the old clamp, which was
        # reached only inside `if eff_capture == "full"`. `load_app_langfuse`
        # decrypts the stored secret, and ciphertext left behind by a key
        # rotation can raise (decrypt_secret swallows Fernet errors but not a
        # UnicodeDecodeError on garbage plaintext). Resolved eagerly, that would
        # 500 an unrelated PUT — editing `max_rpm` on such an app — instead of
        # only the writes that actually depend on the answer.
        from app.apps.langfuse_provision import load_app_langfuse
        try:
            # Off the event loop: the content-guard ReDoS screen times up to
            # 50 regexes. Safe in a thread: the compiled policy is plain data
            # and the callable only reads already-loaded column attributes of
            # `app` (loaded above, not expired, no DB I/O).
            await asyncio.to_thread(
                validate_effective,
                compile_policy(post_write, settings), settings,
                has_own_langfuse_project=lambda: load_app_langfuse(app) is not None)
            # A policy can pass every rule in `validate_effective` and still
            # make the COMPILER misbehave for this app -- monotonicity,
            # noninterference, or "placement never weakens protection"
            # (design §7, invariants 1-3). `check_invariants` compiles this
            # one app's post-write policy over a small fixed grid to catch
            # that before it is persisted, not after.
            check_invariants(post_write, settings)
        except PolicyViolation as exc:
            # Every refusal reaches the operator as the 422 it always did; the
            # rules, their reasons and their wording now live beside the
            # compiler that resolves the axes, in `app/policy/compile.py`. Read
            # them there before changing anything here — each one encodes a
            # privacy invariant, and two of them encode deliberate asymmetries
            # (which axes fall through to a deployment default, and which do
            # not) that have been re-broken before.
            raise HTTPException(422, exc.message)

        # exclude_none=True makes this a MERGE, not a full replace: an
        # omitted field keeps its stored value instead of being wiped to
        # None (the Critical this fixed — see Part A in the task-9 brief).
        # `reset` is the one explicit escape from that (see PolicyIn): the
        # named fields are written as NULL after the merge, so "inherit the
        # deployment default" is reachable without weakening the merge for
        # every other caller. It is applied last, and only reaches here once
        # every clamp above has judged the post-reset effective state — a
        # refused write applies nothing at all (no commit has happened yet).
        fields = body.model_dump(exclude_none=True)
        fields.pop("reset", None)   # a request knob, not a policy column
        fields.update({f: None for f in reset_fields})
        await store.upsert_policy(session, app_id, **fields)
        await session.commit()
        # `app.policy` was eager-loaded (possibly as None) above for the
        # eligibility check; expire it so upsert_policy's write is actually
        # re-read below instead of returning the stale cached relationship
        # (expire_on_commit=False on this sessionmaker).
        session.expire(app)
        full = await store.get_application_with_policy(session, app_id)
        app_dict = _app_dict(full, settings=settings)
        view = policy_view_from(full)
    # Outside the session block: registry.ensure_loaded() opens its own
    # db.session(), which would deadlock on the non-reentrant SQLite
    # write-lock (app/apps/db.py) if called while the outer session above is
    # still open.
    # The policy is already committed: a failure computing advisory warnings
    # must never turn a successful save into a 500.
    try:
        registry = request.app.state.registry
        await registry.ensure_loaded(request.app.state.db)
        from app.apps import policy_lint
        warnings = policy_lint.policy_warnings(settings, registry, app_id, view)
    except Exception:
        logging.getLogger("serving.admin").exception(
            "policy saved for %s but computing warnings failed", app_id)
        warnings = []
    return {**app_dict, "warnings": warnings}


# --- tokens -----------------------------------------------------------------

class _Caller(BaseModel):
    """Who called a token route: an administrator, or a service credential
    scoped to one application."""
    admin_id: str | None = None
    service_id: str | None = None
    service_app_id: str | None = None


async def require_admin_or_service(request: Request) -> _Caller:
    """Admin session cookie, else a `Bearer rf_svc_…` service credential.
    Used ONLY by the token create/revoke routes, the outcome export and the
    trajectory reports (where the credential is forced to its own
    application); every other /admin/*
    route keeps `require_admin`, so a service credential reaches nothing else."""
    try:
        return _Caller(admin_id=await require_admin(request))
    except HTTPException:
        pass
    raw = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    async with request.app.state.db.session() as session:
        cred = await store.resolve_service_credential(session, raw)
        if cred is None:
            raise HTTPException(401, "admin login or service credential required")
        caller = _Caller(service_id=cred.id, service_app_id=cred.application_id)
        await session.commit()  # persist last_used_at
        return caller


@admin_router.post("/applications/{app_id}/tokens")
async def create_token(app_id: str, body: TokenIn, request: Request,
                       caller: _Caller = Depends(require_admin_or_service)) -> dict:
    if caller.service_id is not None and caller.service_app_id != app_id:
        raise HTTPException(403, "service credential is scoped to another application")
    expires_at = None
    if body.expires_in_s is not None:
        expires_at = dt.datetime.now(dt.timezone.utc) + dt.timedelta(
            seconds=body.expires_in_s)
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        workload, aliases = body.workload, body.allowed_aliases
        if caller.service_id is not None:
            cred = await session.get(ServiceCredential, caller.service_id)
            if cred is None:  # fail closed: scope cannot be verified
                raise HTTPException(403, "service credential not found")
            # A scoped credential never mints a wider token: omitted fields
            # inherit (never unscoped), a subset of aliases narrows, anything
            # else is scope_widening.
            if cred.workload is not None:
                if workload is None:
                    workload = cred.workload
                elif workload != cred.workload:
                    raise HTTPException(403, "scope_widening")
            if cred.allowed_aliases:
                if aliases is None:
                    aliases = list(cred.allowed_aliases)
                elif not set(aliases) <= set(cred.allowed_aliases):
                    raise HTTPException(403, "scope_widening")
        await _check_aliases_exist(session, app_id, aliases)
        raw = new_token()
        token = await store.add_token(session, application_id=app_id,
                                      raw_token=raw, name=body.name,
                                      expires_at=expires_at,
                                      session_binding=body.session,
                                      issued_by=caller.service_id,
                                      workload=workload,
                                      allowed_aliases=aliases,
                                      max_spend_usd=body.max_spend_usd)
        await session.commit()
        # Plaintext returned ONCE — never retrievable again.
        return {"token": raw, "id": token.id, "prefix": token.prefix,
                "expires_at": _iso(expires_at), "session": body.session,
                "workload": workload, "allowed_aliases": aliases,
                "max_spend_usd": body.max_spend_usd,
                "spent_usd": 0.0 if body.max_spend_usd is not None else None,
                "reserved_usd": 0.0 if body.max_spend_usd is not None else None}


@admin_router.post("/tokens/{token_id}/revoke")
async def revoke_token(token_id: str, request: Request,
                       caller: _Caller = Depends(require_admin_or_service)) -> dict:
    async with request.app.state.db.session() as session:
        if caller.service_id is not None:
            # A service credential revokes only tokens it created; any other
            # token is answered exactly like one that does not exist.
            existing = await session.get(AppToken, token_id)
            if existing is None or existing.issued_by != caller.service_id:
                raise HTTPException(404, "token not found")
        token = await store.revoke_token(session, token_id)
        if token is None:
            raise HTTPException(404, "token not found")
        await session.commit()
        return {"ok": True, "id": token_id}


# --- service credentials (admin-only) ---------------------------------------

@admin_router.post("/applications/{app_id}/service-credentials")
async def create_service_credential(app_id: str, body: ServiceCredentialIn,
                                    request: Request,
                                    _: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        await _check_aliases_exist(session, app_id, body.allowed_aliases)
        raw = new_service_credential()
        cred = await store.add_service_credential(
            session, application_id=app_id, raw=raw, name=body.name,
            workload=body.workload, allowed_aliases=body.allowed_aliases)
        await session.commit()
        # Plaintext returned ONCE — never retrievable again.
        return {"credential": raw, "id": cred.id, "prefix": cred.prefix,
                "application_id": app_id, "workload": cred.workload,
                "allowed_aliases": cred.allowed_aliases}


#: B82: outcome rows one cache-report page covers (oldest first).
CACHE_REPORT_MAX_ROWS = 5000


@admin_router.get("/applications/{app_id}/cache-report")
async def cache_report_route(app_id: str, request: Request, key: str,
                             kind: str = "trajectory", offset: int = 0,
                             _: str = Depends(require_admin)) -> dict:
    """B82: the prompt-cache report of one trajectory (`kind=trajectory`,
    `key` = the hashed `trajectory_key` on its outcome rows) or one client
    session (`kind=session`, `key` = the `x-routeforge-session` label): input,
    cached and re-sent tokens, realised cache saving vs. estimated uncached
    cost, misses by cause, semantic-cache hits, and a per-endpoint breakdown
    labelled by cache kind (`app/apps/cache_miss.py`). Content-free.

    Paged, oldest first: one page covers at most `CACHE_REPORT_MAX_ROWS`
    outcome rows from `offset`; `truncated` says more exist and
    `next_offset` is where the next page starts (re-sent tokens are counted
    within a page)."""
    if kind not in ("trajectory", "session"):
        raise HTTPException(422, "kind must be 'trajectory' or 'session'")
    if offset < 0:
        raise HTTPException(422, "offset must be >= 0")
    limit = CACHE_REPORT_MAX_ROWS
    col = RoutingOutcome.trajectory_key if kind == "trajectory" else RoutingOutcome.session
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        outs = (await session.execute(
            select(RoutingOutcome).where(RoutingOutcome.application_id == app_id,
                                         col == key)
            .order_by(RoutingOutcome.ts.asc(), RoutingOutcome.request_id.asc())
            .offset(offset).limit(limit + 1))).scalars().all()
        truncated = len(outs) > limit
        outs = outs[:limit]
        ids = [o.request_id for o in outs]
        usage_rows = (await session.execute(
            select(UsageRecord.request_id, UsageRecord.provider, UsageRecord.cost_usd,
                   UsageRecord.prompt_cache_saved_usd)
            .where(UsageRecord.application_id == app_id,
                   UsageRecord.request_id.in_(ids)))).all() if ids else []
    cols = ("request_id", "ts", "status", "cache_hit", "chosen", "prompt_tokens",
            "cached_prompt_tokens", "cache_miss_cause")
    rows = [{c: getattr(o, c) for c in cols} for o in outs]
    # A request can have more than one usage row (e.g. a guard row beside the
    # model's): money adds up; the provider is the first model row's.
    usage: dict[str, dict] = {}
    for u in usage_rows:
        e = usage.setdefault(u.request_id, {"provider": None, "cost_usd": 0.0,
                                            "prompt_cache_saved_usd": 0.0})
        e["cost_usd"] += float(u.cost_usd or 0.0)
        e["prompt_cache_saved_usd"] += float(u.prompt_cache_saved_usd or 0.0)
        if e["provider"] in (None, "-") and u.provider:
            e["provider"] = u.provider
    return {"application_id": app_id, "kind": kind, "key": key,
            "offset": offset, "rows": len(rows), "truncated": truncated,
            "next_offset": offset + len(rows) if truncated else None,
            **cache_report(rows, usage)}


# --- trajectory reports (B72 step 4) ----------------------------------------
#
# Task-level reporting: the outcome rows of one application that share one
# `trajectory_key`, added back up into the task (app/apps/trajectory_report.py).
# A query over routing_outcomes -- no table of its own. Read-only and
# content-free. Admin session: any application; a service credential only its
# own (403 for any other, before anything is read).

#: Outcome rows one trajectory detail page covers (the newest in its window).
TRAJECTORY_DETAIL_MAX_ROWS = 5000
TRAJECTORY_LIST_MAX = 200
#: The widest window the list aggregates over (fix round 1, I1): it bounds
#: the rows one page reads on the shared database.
TRAJECTORY_LIST_MAX_WINDOW = dt.timedelta(days=31)


def _trajectory_scope(caller: _Caller, app_id: str) -> None:
    if caller.service_id is not None and caller.service_app_id != app_id:
        raise HTTPException(403, "service credential is scoped to another application")


def _trajectory_window(since: str | None, until: str | None,
                       default: dt.timedelta | None) -> tuple[dt.datetime | None, dt.datetime]:
    until_dt = _parse_export_dt(until) or dt.datetime.now(dt.timezone.utc)
    since_dt = _parse_export_dt(since)
    if since_dt is None and default is not None:
        since_dt = until_dt - default
    if since_dt is not None and since_dt > until_dt:
        raise HTTPException(422, "since must not be after until")
    return since_dt, until_dt


def trajectory_page_query(app_id: str, since: dt.datetime, until: dt.datetime,
                          limit: int, offset: int):
    """Step 1 of the list: the page of keys, most recently active first. Reads
    only `(application_id, ts, trajectory_key)`, so Postgres answers it by an
    index-only scan of `ix_routing_outcomes_app_ts` and a small in-memory
    hash of keys -- no table rows, no sort of the window."""
    O = RoutingOutcome
    last_seen = func.max(O.ts)
    return (select(O.trajectory_key, last_seen.label("last_seen"))
            .where(O.application_id == app_id, O.trajectory_key.is_not(None),
                   O.ts >= since, O.ts <= until)
            .group_by(O.trajectory_key)
            .order_by(last_seen.desc(), O.trajectory_key.asc())
            .offset(offset).limit(limit + 1))


def trajectory_figures_query(app_id: str, keys: list[str], since: dt.datetime,
                             until: dt.datetime):
    """Step 2: the figures of one page's keys only (through
    `ix_routing_outcomes_trajectory_key`). Two-level so that no aggregate is
    DISTINCT (Postgres cannot hash-aggregate one): the inner level groups by
    (key, served endpoint of a model call), the outer by key, and
    `models_used` counts the inner groups whose endpoint is not null."""
    O = RoutingOutcome
    served = O.status == "ok"
    model_call = served & O.cache_hit.is_(False)
    endpoint = case((model_call, O.chosen))
    inner = (select(
            O.trajectory_key.label("k"),
            endpoint.label("m"),
            func.count().label("calls"),
            func.sum(case((served, 1), else_=0)).label("served"),
            func.sum(O.cost_usd).label("cost_usd"),
            func.sum(O.latency_ms).label("latency_ms_total"),
            func.sum(O.prompt_tokens).label("prompt_tokens"),
            func.sum(O.completion_tokens).label("completion_tokens"),
            func.sum(O.cached_prompt_tokens).label("cached_prompt_tokens"),
            func.sum(case((O.onprem_only.is_(True), 1), else_=0)).label("onprem_only_calls"),
            func.sum(case((O.placement_raised_to.is_not(None), 1), else_=0))
                .label("placement_raised_calls"),
            func.min(O.ts).label("first_seen"))
        .where(O.application_id == app_id, O.trajectory_key.in_(keys),
               O.ts >= since, O.ts <= until)
        .group_by(O.trajectory_key, endpoint)
        .subquery())
    return (select(
            inner.c.k.label("trajectory_key"),
            func.sum(inner.c.calls).label("calls"),
            func.sum(inner.c.served).label("served"),
            func.sum(inner.c.cost_usd).label("cost_usd"),
            func.sum(inner.c.latency_ms_total).label("latency_ms_total"),
            func.sum(inner.c.prompt_tokens).label("prompt_tokens"),
            func.sum(inner.c.completion_tokens).label("completion_tokens"),
            func.sum(inner.c.cached_prompt_tokens).label("cached_prompt_tokens"),
            func.count(inner.c.m).label("models_used"),
            func.sum(inner.c.onprem_only_calls).label("onprem_only_calls"),
            func.sum(inner.c.placement_raised_calls).label("placement_raised_calls"),
            func.min(inner.c.first_seen).label("first_seen"))
        .group_by(inner.c.k))


def _as_dt(v) -> dt.datetime:
    """A `min`/`max` over a subquery column comes back as a string on SQLite."""
    return dt.datetime.fromisoformat(v) if isinstance(v, str) else v


@admin_router.get("/applications/{app_id}/trajectories")
async def list_trajectories(
        app_id: str, request: Request, since: str | None = None,
        until: str | None = None,
        limit: int = Query(50, ge=1, le=TRAJECTORY_LIST_MAX),
        offset: int = Query(0, ge=0),
        caller: _Caller = Depends(require_admin_or_service)) -> dict:
    """B72 step 4: the application's trajectories seen in `[since, until]`
    (default: the last 7 days; at most 31 days wide), most recently active
    first. Figures cover the window only; the detail route covers the whole
    trajectory unless given the same window."""
    _trajectory_scope(caller, app_id)
    since_dt, until_dt = _trajectory_window(since, until, dt.timedelta(days=7))
    if until_dt - since_dt > TRAJECTORY_LIST_MAX_WINDOW:
        raise HTTPException(422, "the window may be at most 31 days wide")
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        page = (await session.execute(
            trajectory_page_query(app_id, since_dt, until_dt, limit, offset))).all()
        more = len(page) > limit
        page = page[:limit]
        keys = [p.trajectory_key for p in page]
        figures = {r.trajectory_key: r for r in (await session.execute(
            trajectory_figures_query(app_id, keys, since_dt, until_dt))).all()} if keys else {}
    items = []
    for p in page:
        r = figures.get(p.trajectory_key)
        if r is None:   # its rows were pruned between the two statements
            continue
        items.append({
            "trajectory_key": p.trajectory_key,
            "anonymous": p.trajectory_key == "-",
            "first_seen": _export_iso(_as_dt(r.first_seen)),
            "last_seen": _export_iso(_as_dt(p.last_seen)),
            "calls": int(r.calls), "served": int(r.served or 0),
            "cost_usd": float(r.cost_usd or 0.0),
            "latency_ms_total": float(r.latency_ms_total or 0.0),
            "prompt_tokens": int(r.prompt_tokens or 0),
            "completion_tokens": int(r.completion_tokens or 0),
            "cached_prompt_tokens": (None if r.cached_prompt_tokens is None
                                     else int(r.cached_prompt_tokens)),
            "models_used": int(r.models_used or 0),
            "onprem_only_calls": int(r.onprem_only_calls or 0),
            "placement_raised_calls": int(r.placement_raised_calls or 0),
        })
    return {"application_id": app_id, "since": _export_iso(since_dt),
            "until": _export_iso(until_dt), "offset": offset, "trajectories": items,
            "next_offset": offset + limit if more else None}


#: Outcome columns the trajectory summary and timeline read. Content-free.
_TRAJECTORY_COLUMNS = (
    "request_id", "ts", "status", "cache_hit", "chosen", "tier_target", "cost_usd",
    "guard_cost_usd", "latency_ms", "prompt_tokens", "completion_tokens",
    "cached_prompt_tokens", "onprem_only", "placement_raised_to", "placement_raised_by",
    "inherited_entity_types", "eligible", "attempts")


@admin_router.get("/applications/{app_id}/trajectories/{trajectory_key}")
async def trajectory_detail(
        app_id: str, trajectory_key: str, request: Request,
        since: str | None = None, until: str | None = None,
        offset: int = Query(0, ge=0),
        caller: _Caller = Depends(require_admin_or_service)) -> dict:
    """B72 step 4: one trajectory's task-level summary (calls, cost, latency,
    models, switches, re-sent and cached prompt tokens, placement
    tightenings), its per-call timeline, and its envelope.

    Covers the trajectory's rows in `[since, until]` (no `since`: from its
    first row; no `until`: now). One page is the NEWEST
    `TRAJECTORY_DETAIL_MAX_ROWS` rows of the window, summarised oldest first;
    `truncated` says older rows exist and `next_offset` pages back to them.

    `envelope.next_call_inherits` is what a call of this trajectory made now
    would inherit, read by the same function the gate uses
    (`app/policy/trajectory.py::inherited_types`) under the app's compiled
    `trajectory_mode`: under `sticky` that is the union of ALL the app's live
    envelopes, not only this key's."""
    _trajectory_scope(caller, app_id)
    if not is_valid_key(trajectory_key):
        raise HTTPException(422, "trajectory_key must be 32 hex characters or '-'")
    since_dt, until_dt = _trajectory_window(since, until, None)
    O = RoutingOutcome
    limit = TRAJECTORY_DETAIL_MAX_ROWS
    now = dt.datetime.now(dt.timezone.utc)
    cols = [getattr(O, c) for c in _TRAJECTORY_COLUMNS]
    q = select(*cols).where(O.application_id == app_id, O.trajectory_key == trajectory_key,
                            O.ts <= until_dt)
    if since_dt is not None:
        q = q.where(O.ts >= since_dt)
    async with request.app.state.db.session() as session:
        app = await store.get_application_with_policy(session, app_id)
        if app is None:
            raise HTTPException(404, "application not found")
        outs = (await session.execute(
            q.order_by(O.ts.desc(), O.request_id.desc())
            .offset(offset).limit(limit + 1))).all()
        # This key's own live observations (read-only).
        env = (await session.execute(
            select(TrajectoryEnvelope.entity_types, TrajectoryEnvelope.expires_at)
            .where(TrajectoryEnvelope.application_id == app_id,
                   TrajectoryEnvelope.trajectory_key == trajectory_key,
                   TrajectoryEnvelope.expires_at > now))).all()
    if not outs and offset == 0:
        raise HTTPException(404, "trajectory not found")
    mode = compile_policy(policy_view_from(app), request.app.state.settings).trajectory_mode
    scope, _k = inheritance_scope(mode, None if trajectory_key == ANONYMOUS_KEY else trajectory_key)
    inherits = await inherited_types(
        request.app.state.trajectory_store, app_id, mode,
        None if trajectory_key == ANONYMOUS_KEY else trajectory_key, now)
    truncated = len(outs) > limit
    rows = [dict(r._mapping) for r in outs[:limit]]
    own_types = sorted({t for types, _e in env for t in (types or [])})
    expires = max((_aware_ts(e) for _t, e in env), default=None)
    return {"application_id": app_id, "truncated": truncated,
            "since": _export_iso(since_dt) if since_dt else None,
            "until": _export_iso(until_dt), "offset": offset,
            "next_offset": offset + limit if truncated else None,
            "summary": trajectory_summary(trajectory_key, rows),
            "calls": timeline(rows),
            "envelope": {"trajectory_mode": mode, "inherit_scope": scope,
                         "next_call_inherits": sorted(inherits),
                         "live_entity_types": own_types,
                         "expires_at": _export_iso(expires) if expires else None}}


def _aware_ts(ts: dt.datetime) -> dt.datetime:
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=dt.timezone.utc)


@admin_router.get("/pricing-warnings")
async def pricing_warnings_route(request: Request,
                                 hours: int = Query(720, ge=1, le=8760),
                                 _: str = Depends(require_admin)) -> dict:
    """B125: why the console's Saved figure can be negative -- every model that
    served traffic in the window and is priced above the savings baseline, or has
    no cached-input price while serving cached tokens and the baseline has one.
    Prices come from the registry and `pricing.yaml`; the only usage read is a
    per-model cached-token sum. Content-free; nothing is stored or changed."""
    settings = request.app.state.settings
    registry = request.app.state.registry
    await registry.ensure_loaded(request.app.state.db)
    pricing = settings.pricing
    baseline = pricing.models[pricing.baseline_model]
    since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    async with request.app.state.db.session() as session:
        rows = (await session.execute(
            select(UsageRecord.model, func.sum(UsageRecord.cached_prompt_tokens))
            .where(UsageRecord.ts >= since, UsageRecord.status == "ok")
            .group_by(UsageRecord.model))).all()
    # Only models that served traffic in the window are blamed (an idle model
    # cannot be why Saved is negative). price_for also resolves a model that has
    # since been disabled; a slug with no price any more is skipped.
    models = {}
    for slug, _n in rows:
        try:
            models[slug] = registry.price_for(slug)
        except KeyError:
            continue
    cached = {m: int(n or 0) for m, n in rows}
    return {"window_hours": hours,
            "baseline": {"model": pricing.baseline_model, "input": baseline.input,
                         "output": baseline.output, "cached_input": baseline.cached_input},
            "warnings": savings_price_warnings(pricing.baseline_model, baseline,
                                               models, cached)}


@admin_router.get("/applications/{app_id}/service-credentials")
async def list_service_credentials(app_id: str, request: Request,
                                   _: str = Depends(require_admin)) -> list[dict]:
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        creds = await store.list_service_credentials(session, app_id)
        return [_service_credential_dict(c) for c in creds]


@admin_router.post("/service-credentials/{cred_id}/revoke")
async def revoke_service_credential(cred_id: str, request: Request,
                                    _: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        cred = await store.revoke_service_credential(session, cred_id)
        if cred is None:
            raise HTTPException(404, "service credential not found")
        await session.commit()
        return {"ok": True, "id": cred_id}


# --- usage ------------------------------------------------------------------

@admin_router.get("/usage")
async def usage(request: Request, application_id: str | None = None,
                hours: int | None = None, _: str = Depends(require_admin)) -> dict:
    since = None
    if hours is not None:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    async with request.app.state.db.session() as session:
        return await store.usage_summary(
            session, application_id=application_id, since=since)


@admin_router.get("/usage/by-application")
async def usage_by_application(request: Request, hours: int | None = None,
                               _: str = Depends(require_admin)) -> dict:
    since = None
    if hours is not None:
        since = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    async with request.app.state.db.session() as session:
        apps = await store.usage_by_application(session, since=since)
    return {"apps": apps, "window_hours": hours}


@admin_router.get("/usage/token-ratio")
async def usage_token_ratio(request: Request, _: str = Depends(require_admin)) -> dict:
    """B64 (1): RouteForge's own prompt-token count against the
    backend-reported one, from served rows (`routing_outcomes`): per endpoint
    across all applications (the admin's aggregate view), and per application
    per endpoint -- the numbers the `calibrated` stance actually uses (serving
    calibrates each app from its own rows only). Read-only: the serving
    snapshot refreshes on its own schedule. Content-free: ids and counts."""
    from app.routing.calibration import (
        CALIBRATION_MAX_ROWS, CALIBRATION_MIN_ROUTING_TOKENS, CALIBRATION_MIN_ROWS,
        CALIBRATION_REFRESH_S, CALIBRATION_WINDOW_DAYS, app_ratio_report, ratio_report)
    async with request.app.state.db.session() as session:
        records = await store.load_token_count_records(session)
    return {"endpoints": ratio_report(records),
            "applications": app_ratio_report(records),
            "min_rows": CALIBRATION_MIN_ROWS,
            "min_routing_tokens": CALIBRATION_MIN_ROUTING_TOKENS,
            "max_rows_per_endpoint": CALIBRATION_MAX_ROWS,
            "window_days": CALIBRATION_WINDOW_DAYS,
            "refresh_interval_s": CALIBRATION_REFRESH_S}


# --- rejections view (B128) -------------------------------------------------

_REJECTIONS_DEFAULT_LIMIT = 100
_REJECTIONS_MAX_LIMIT = 1000


@admin_router.get("/rejections")
async def rejections(
        request: Request, application_id: str | None = None,
        reason: str | None = None, since: str | None = None,
        until: str | None = None, include_errors: bool = False,
        limit: int = _REJECTIONS_DEFAULT_LIMIT, offset: int = 0,
        _: str = Depends(require_admin)) -> dict:
    """Refused requests, newest first, from existing content-free rows
    (`usage_records` + the matching `routing_outcomes` status). `rejected`
    rows by default; `include_errors=true` adds `error` rows. Window
    defaults to the last 7 days. Paged by `limit` (capped) / `offset`. No request content is ever returned."""
    if reason is not None and reason != "unknown" and reason not in USAGE_REASONS:
        raise HTTPException(
            422, f"unknown reason {reason!r}; expected one of "
                 f"{sorted(USAGE_REASONS)} or 'unknown'")
    if limit < 1:
        raise HTTPException(422, "limit must be >= 1")
    if offset < 0:
        raise HTTPException(422, "offset must be >= 0")
    limit = min(limit, _REJECTIONS_MAX_LIMIT)
    # Bounded like /outcomes/export: no `since` means the last 7 days.
    until_dt = _parse_export_dt(until) or dt.datetime.now(dt.timezone.utc)
    since_dt = _parse_export_dt(since) or (until_dt - dt.timedelta(days=7))
    async with request.app.state.db.session() as session:
        res = await store.list_rejections(
            session, application_id=application_id, reason=reason,
            since=since_dt, until=until_dt, include_errors=include_errors,
            limit=limit, offset=offset)
    items = [{
        "request_id": r.request_id,
        "created_at": _export_iso(r.ts),
        "application_id": r.application_id,
        "application_name": res["names"].get(r.application_id, r.application_id),
        "status": r.status,
        "reason": r.reason,
        "model": r.model, "provider": r.provider, "tier": r.tier,
        "cost_usd": float(r.cost_usd or 0.0),
        "guard_cost_usd": float(r.guard_cost_usd or 0.0),
        "outcome_status": res["outcome_status"].get((r.application_id, r.request_id)),
        # B152: which guard layer/category/rule refused it (null if none).
        "guard": res["guard_blocks"].get((r.application_id, r.request_id)),
    } for r in res["rows"]]
    return {"items": items, "total": res["total"], "limit": limit, "offset": offset,
            "since": _export_iso(since_dt), "until": _export_iso(until_dt),
            "counts_by_reason": res["counts"]}


# --- per-app privacy profile (recognizers + sensitivity rules) --------------

@admin_router.get("/applications/{app_id}/privacy")
async def get_privacy(app_id: str, request: Request,
                      _: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        prof = await store.get_privacy_profile(session, app_id)
    return {
        "recognizers": [{"name": r.name, "regex": r.pattern, "score": r.score}
                        for r in prof.recognizers],
        "rules": [{"entities": sorted(r.entities), "sensitivity": r.sensitivity,
                   "risk_class": r.risk_class, "residency": r.residency,
                   "require_verification": r.require_verification}
                  for r in prof.rules],
    }


@admin_router.put("/applications/{app_id}/privacy")
async def put_privacy(app_id: str, body: PrivacyProfileIn, request: Request,
                      _: str = Depends(require_admin)) -> dict:
    try:
        _validate_profile(body)
    except ValueError as e:
        raise HTTPException(422, str(e))
    async with request.app.state.db.session() as session:
        if await store.get_application(session, app_id) is None:
            raise HTTPException(404, "application not found")
        await store.replace_privacy_profile(
            session, app_id,
            recognizers=[r.model_dump() for r in body.recognizers],
            rules=[r.model_dump() for r in body.rules])
        await session.commit()
    request.app.state.profile_cache.clear(app_id)
    return {"ok": True}


# --- on-prem model onboarding (runtime registry; probe-gated activation) ----
#
# routeForge deploys nothing — these endpoints register an externally-served
# OpenAI-compatible endpoint as a routable on-prem model. A model is saved
# `enabled=True` only if the admin requested enabled AND `probe_endpoint`
# reached it and confirmed it serves the given slug (enabled = requested_enabled
# AND probe_ok); an unreachable model is always saved disabled regardless of
# admin intent. Downstream, ModelRegistry.has_healthy_onprem() keys on
# `enabled`, so a probe-failed model correctly never satisfies onprem_only
# routing. `provider` is always forced to "onprem" — never taken from the
# request body.

_ALIAS_NAME = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")


def _validate_adaptive_routing(mode, rate) -> None:
    """B108: 422 on an unparseable `adaptive_routing` or sample rate -- the
    same parsers the request path uses (`app/routing/adaptive.py`), so what
    is accepted here is exactly what resolves. `enforce` under a lower
    deployment ceiling is ACCEPTED: it is capped at read time and the
    response's `effective.adaptive_routing` shows the capped mode."""
    if mode is not None and not parse_adaptive_mode(mode)[1]:
        raise HTTPException(
            422, f"adaptive_routing {mode!r} is not one of "
            f"{', '.join(ADAPTIVE_ROUTING_MODES)}. Name it in `reset` to inherit.")
    if rate is not None and not parse_adaptive_rate(rate)[1]:
        raise HTTPException(
            422, f"adaptive_routing_sample_rate must be a number >= 0 and <= 1, "
            f"got {rate!r}. Name it in `reset` to inherit (1.0).")


def _validate_reasoning_effort(body, settings) -> None:
    """B81 step 2a: 422 on an unparseable per-app effort mode, sample rate or
    workload map, judged against the deployment's CURRENT `levels` range.
    `enforce` under a lower ceiling is accepted and shown capped, as B108."""
    lv = settings.routing.reasoning_effort_routing.levels
    errs = effort_app_field_errors(
        body.reasoning_effort_routing, body.reasoning_effort_sample_rate,
        body.reasoning_effort_workloads, levels=(lv.min, lv.max))
    if errs:
        raise HTTPException(422, "; ".join(errs))


def _validate_governance_narrowings(value) -> list[str]:
    """B95: 422 unless `value` is a list of distinct narrowing names from the
    fixed vocabulary; returns it in canonical (vocabulary) order."""
    from app.policy.governance import NARROWINGS, resolve_opt_in
    allowed, parsed = resolve_opt_in(value) if isinstance(value, list) else (None, False)
    if not parsed or allowed is None:
        raise HTTPException(
            422, "governance_narrowings must be a list of distinct names from "
            f"{list(NARROWINGS)} ([] records the state only). Name it in `reset` "
            "to opt the application out.")
    return [n for n in NARROWINGS if n in allowed]


def _validate_quality_floors(floors, mode) -> None:
    """422 on a malformed per-app floor map or mode. Same rules as the
    deployment lint: mode in QUALITY_FLOOR_MODES, workload keys fullmatch
    `_WORKLOAD_RE` (never lower-cased), floors finite and in (0, 1]."""
    if mode is not None and mode not in QUALITY_FLOOR_MODES:
        raise HTTPException(
            422, f"quality_floor_mode {mode!r} is not one of "
            f"{', '.join(QUALITY_FLOOR_MODES)}. Name it in `reset` to inherit.")
    if floors is None:
        return
    if not isinstance(floors, dict) or not floors:
        raise HTTPException(
            422, "quality_floors must be a non-empty map of workload to floor. "
            "Omit it, or name it in `reset`, to inherit.")
    for workload, floor in floors.items():
        if not isinstance(workload, str) or not _WORKLOAD_RE.fullmatch(workload):
            raise HTTPException(
                422, f"quality_floors workload {workload!r} must match "
                f"{_WORKLOAD_RE.pattern} (lower case)")
        if (isinstance(floor, bool) or not isinstance(floor, (int, float))
                or not math.isfinite(floor) or not 0 < floor <= 1):
            raise HTTPException(
                422, f"quality_floors[{workload!r}] must be a number > 0 and <= 1, "
                f"got {floor!r}")


def _validate_model_aliases(aliases: dict[str, str], known: set[str]) -> None:
    """422 for any alias map that could shadow a real name or point nowhere.
    An alias is checked against slugs HERE, at write time; a slug onboarded
    later that reuses an alias name is shadowed by the alias for that app."""
    if not aliases:
        raise HTTPException(
            422, "model_aliases is an empty map. Omit the field to leave it "
            "unchanged, or name it in `reset` to clear it.")
    for name, target in aliases.items():
        if not _ALIAS_NAME.match(name):
            raise HTTPException(
                422, f"model_aliases name {name!r} must match "
                f"{_ALIAS_NAME.pattern}")
        if name == "auto":
            raise HTTPException(422, "model_aliases name 'auto' is reserved")
        if name in known:
            raise HTTPException(
                422, f"model_aliases name {name!r} is already a model slug; "
                "an alias must not shadow one")
        if not isinstance(target, str) or target not in known:
            raise HTTPException(
                422, f"model_aliases target {target!r} for {name!r} is not in "
                "the YAML pool and not onboarded")


async def _validate_policy_values(body: "PolicyIn", settings, session,
                                  stored=None, app_id: str | None = None) -> None:
    """Refuse values that can never route. Empty allowlists are refused because
    the store reads [] as 'no restriction', the opposite of what an operator
    who clears a list means.

    Only values this write CHANGES are checked. The console always sends the
    whole policy, so a value stored before these checks existed (max_rpm=0, a
    since-retired model slug) must not block an unrelated edit; changing it,
    or setting a new illegal value, is still refused."""
    def changed(field: str) -> bool:
        v = getattr(body, field)
        return v is not None and v != (getattr(stored, field) if stored else None)

    for field in ("allowed_tiers", "allowed_providers", "allowed_models"):
        v = getattr(body, field)
        if changed(field) and len(v) == 0:
            raise HTTPException(
                422, f"{field} is an empty list, which RouteForge reads as 'no "
                "restriction'. Omit the field to leave it unchanged, or name it in "
                "`reset` to clear it.")
    if changed("allowed_tiers"):
        bad = sorted(set(body.allowed_tiers) - set(settings.routing.tiers))
        if bad:
            raise HTTPException(
                422, f"unknown tier(s) {bad}; legal tiers: {list(settings.routing.tiers)}")
    if changed("allowed_providers"):
        bad = sorted(set(body.allowed_providers) - set(settings.serving.providers))
        if bad:
            raise HTTPException(
                422, f"unknown provider(s) {bad}; legal providers: "
                f"{sorted(settings.serving.providers)}")
    if changed("allowed_models"):
        known = ({c.name for c in settings.routing.model_pool}
                 | {m.slug for m in await store.list_onboarded(session)})
        bad = sorted(set(body.allowed_models) - known)
        if bad:
            raise HTTPException(
                422, f"unknown model(s) {bad}: not in the YAML pool and not onboarded")
    if body.model_aliases is not None:
        # Always validated, not only when changed: the map is replaced whole.
        # Slugs come from the open session (as for allowed_models above), not
        # the registry, whose ensure_loaded would nest a second session.
        known = ({c.name for c in settings.routing.model_pool}
                 | {m.slug for m in await store.list_onboarded(session)})
        _validate_model_aliases(body.model_aliases, known)
    if body.content_guard is not None:
        await _validate_guard_refs(body.content_guard, settings, session, app_id)
    if changed("max_rpm") and body.max_rpm < 1:
        raise HTTPException(
            422, "max_rpm must be >= 1 (0 rejects every request). Omit it, or reset it, "
            "for no rate limit.")
    for field in ("max_tpm", "max_concurrent"):
        if changed(field) and getattr(body, field) < 1:
            raise HTTPException(
                422, f"{field} must be a whole number >= 1 (0 rejects every request). "
                "Omit it, or reset it, for no limit.")
    if (changed("cost_estimate_stance")
            and body.cost_estimate_stance not in COST_ESTIMATE_STANCES):
        raise HTTPException(
            422, f"cost_estimate_stance must be one of {sorted(COST_ESTIMATE_STANCES)}. "
            "Omit it, or reset it, for conservative (RouteForge's own token count).")
    if changed("max_spend_usd_per_day") and not body.max_spend_usd_per_day > 0:
        raise HTTPException(
            422, "max_spend_usd_per_day must be > 0 (0 rejects every request). Omit it, "
            "or reset it, for no daily cap.")
    if changed("monthly_budget_usd") and not body.monthly_budget_usd > 0:
        raise HTTPException(
            422, "monthly_budget_usd must be > 0. Omit it, or reset it, for no "
            "monthly budget (it is display only and never blocks a request).")


async def _validate_guard_refs(raw: dict, settings, session, app_id: str | None) -> None:
    """422 `CONTENT_GUARD_INVALID: <reason>` when the guard names a model that
    cannot serve its layer. Shape, limits and regexes are NOT judged here: an
    unparseable config returns quietly and `validate_effective` (the one
    compiler path every write goes through) refuses it with the parser's
    reason, so there is a single source of those messages.

    Rows come from the open session, not the registry (whose `ensure_loaded`
    would nest a second session), so the check reads the DB as it is now.
    A YAML pool entry is a `chat` model with no app scope."""
    try:
        # B131: judge the config the app will actually run (preset merged in).
        merged, _ = resolve_guard_preset(
            raw, getattr(settings.serving, "content_guard_presets", None))
        cfg = parse_guard_config(merged)
    except GuardConfigError:
        return
    if cfg is None:
        return
    rows = {m.slug: m for m in await store.list_onboarded(session)}
    yaml_names = {c.name for c in settings.routing.model_pool}

    def refuse(reason: str) -> None:
        raise HTTPException(422, f"CONTENT_GUARD_INVALID: {reason}")

    if cfg.reserved_dropped:
        # `policy` / `unknown` are the judge's fallback sentinels; a stored v1
        # row still runs, but no write may declare one.
        refuse("reserved_category")

    if cfg.classifier is not None:
        row = rows.get(cfg.classifier.model)
        if row is None and cfg.classifier.model not in yaml_names:
            refuse("unknown_classifier_model")
        if row is None or (row.role or "chat") != "guard":
            refuse("classifier_not_guard_role")
    if cfg.check_output and cfg.mode != "off" and not cfg.rules:
        crow = rows.get(cfg.classifier.model) if cfg.classifier is not None else None
        if crow is None or crow.guard_protocol not in OUTPUT_CAPABLE_PROTOCOLS:
            refuse("no_output_layers")
    if cfg.judge is not None:
        row = rows.get(cfg.judge.model)
        if row is None and cfg.judge.model not in yaml_names:
            refuse("unknown_judge_model")
        if row is not None:
            if (row.role or "chat") != "chat":
                refuse("judge_not_chat_role")
            if row.allowed_app_ids and app_id not in row.allowed_app_ids:
                refuse("judge_not_allowed_for_app")


def _resolved_guard_role(body: "OnboardIn", existing) -> tuple[str | None, str | None]:
    """(role, guard_protocol) this write stores. Omitted keeps the stored
    value (PUT only; `existing` is None otherwise), so an unrelated edit can
    never turn a guard row into a routable chat row; an explicit value
    (including null) replaces."""
    role, proto = body.role, body.guard_protocol
    if existing is not None:
        if "role" not in body.model_fields_set:
            role = existing.role
        if "guard_protocol" not in body.model_fields_set:
            proto = existing.guard_protocol
    return role, proto


def _static_validate_guard_role(role: str | None, guard_protocol: str | None) -> None:
    if role == "guard":
        if not guard_protocol:
            raise HTTPException(
                422, "GUARD_PROTOCOL_REQUIRED: a guard-role model needs a "
                f"guard_protocol; one of {list(GUARD_PROTOCOLS)}")
        if guard_protocol not in GUARD_PROTOCOLS:
            raise HTTPException(
                422, f"GUARD_PROTOCOL_UNKNOWN: {guard_protocol!r}; legal "
                f"values: {list(GUARD_PROTOCOLS)}")
    elif guard_protocol is not None:
        raise HTTPException(
            422, "GUARD_PROTOCOL_WITHOUT_ROLE: guard_protocol is only legal "
            "with role 'guard'")


_ENV_NAME_RE = re.compile(r"^(?=.{1,128}$)[A-Z_][A-Z0-9_]*$")


def _onboard_warnings(s, body: OnboardIn) -> list[str]:
    warns = price_warnings(s, body.price_input, body.price_output)
    if body.api_key_env and not os.environ.get(body.api_key_env):
        warns = [*warns, f"env var {body.api_key_env} is not set in the API container"]
    return warns


def _static_validate_onboard(body: OnboardIn, s) -> None:
    tiers = set(s.routing.tiers)
    if body.tier not in tiers:
        raise HTTPException(422, f"bad tier {body.tier!r}")
    if not re.match(r"^https?://", body.endpoint):
        raise HTTPException(422, "endpoint must be an http(s) URL")
    # B32/B61: api_key_env is the NAME of an env var, never the key. The shape
    # check also stops a pasted key from being stored (and echoed) in clear.
    if body.api_key_env is not None and not _ENV_NAME_RE.match(body.api_key_env):
        raise HTTPException(
            422, "api_key_env is the NAME of an environment variable in the API "
            "container (e.g. SP_ONPREM_API_KEY), not the key itself")
    _static_validate_api_key(body)
    if body.price_input < 0 or body.price_output < 0:
        raise HTTPException(422, "price must be >= 0")
    if body.price_cached_input is not None and body.price_cached_input < 0:
        raise HTTPException(422, "price_cached_input must be >= 0")
    # B50: zero (or negative) is never a valid context window -- refuse it
    # here rather than store it verbatim and label it "operator" (design
    # §4.2). `/v1/models` would omit a falsy value anyway, but junk should
    # not reach the database in the first place.
    if body.context_window is not None and body.context_window < 1:
        raise HTTPException(422, "context_window must be >= 1, or omit/null for unknown")
    # P1b: prompt_retention is a fixed enum (app/policy/enums.py, shared with
    # the YAML lint so an admin-accepted value is a value the resolver will
    # actually read as a real declaration) -- None (undeclared) is always
    # legal and is not in the set. `region` is deliberately NOT validated
    # here: it is customer vocabulary with no RouteForge-owned list (design
    # §2), matched exactly after normalisation, not against an enum.
    if (body.prompt_retention is not None
            and body.prompt_retention not in PROMPT_RETENTION_VALUES):
        raise HTTPException(
            422, f"bad prompt_retention {body.prompt_retention!r}; legal values: "
            f"{sorted(PROMPT_RETENTION_VALUES)}, or omit/null for undeclared")


def _source_of(api_key_enc: str | None, api_key_env: str | None) -> str | None:
    return "stored" if api_key_enc else ("env" if api_key_env else None)


_KEY_CHARS_RE = re.compile(r"[\x21-\x7e]+")


def _origin(url: str | None) -> tuple[str, str, int | None] | None:
    """(scheme, host, port) of an endpoint URL, default ports filled in, so
    `http://h/v1` and `http://h:80/v2` are the same origin."""
    if not url:
        return None
    try:
        u = urlsplit(url.strip())
        scheme = (u.scheme or "").lower()
        port = u.port or {"http": 80, "https": 443}.get(scheme)
        return scheme, (u.hostname or "").lower(), port
    except ValueError:
        return None


def _static_validate_api_key(body: OnboardIn) -> None:
    """B68 rulings, checked before anything touches the DB or the network:
    exactly one of api_key / api_key_env; no empty key; and a key is refused
    outright -- never stored in clear -- without a usable ENCRYPTION_KEY."""
    if body.api_key is None:
        return
    if body.api_key_env is not None:
        raise HTTPException(
            422, "give either api_key (stored encrypted) or api_key_env (name of an "
            "environment variable), not both")
    key = body.api_key.get_secret_value().strip()
    if not key:
        raise HTTPException(422, "api_key must not be empty; send null to remove a stored key")
    # Printable ASCII, no spaces or control characters: anything else is not a
    # valid bearer token, and an HTTP client that rejects it echoes it back in
    # its error text, escaped -- which would land in probe_error (I-2).
    if not _KEY_CHARS_RE.fullmatch(key):
        raise HTTPException(
            422, "api_key must be printable ASCII with no spaces or control characters")
    problem = endpoint_key_encryption_problem()
    if problem is not None:
        raise HTTPException(422, problem)


def _resolved_api_key(body: OnboardIn, existing, *, preserve: bool
                      ) -> tuple[str | None, str | None, str | None]:
    """(api_key_enc, api_key_env, key_to_probe_with) to store for this write.

    `preserve` is True only for PUT (edit). A POST -- including a re-POST over
    a disabled row (B19) -- never inherits a prior row's stored key. And a
    stored key never follows an endpoint to a new origin: a PUT that changes
    scheme, host or port with `api_key` omitted is 422, so neither an admin
    session nor a repointed model can send a write-only key to a new host.

    - api_key given -> encrypt it; api_key_env is cleared (one call switches
      env -> stored);
    - api_key_env given -> stored key cleared (stored -> env);
    - explicit `api_key: null` (and no env) -> both cleared;
    - api_key omitted -> the stored key is PRESERVED (the console never holds
      it to resubmit), and the probe uses it. Likewise (B153) an omitted
      api_key_env keeps the stored env-var name; an explicit null clears it. A preserved key that no longer
      decrypts probes with no key: the endpoint answers 401 -> unauthorized.
    Surrounding whitespace is stripped from a given key (a pasted key with a
    trailing newline is never a valid bearer token)."""
    if body.api_key is not None:
        plain = body.api_key.get_secret_value().strip()
        return encrypt_required(plain), None, plain
    if body.api_key_env is not None:
        return None, body.api_key_env, None
    if "api_key" in body.model_fields_set:
        return None, None, None
    inherit = preserve and existing is not None
    # B153: an omitted api_key_env keeps the stored env-var NAME, like an omitted
    # api_key keeps the stored key; only an explicit `api_key_env: null` clears it.
    keep_env = (existing.api_key_env if inherit
                and "api_key_env" not in body.model_fields_set else None)
    enc = existing.api_key_enc if inherit else None
    if (enc or keep_env) and _origin(body.endpoint) != _origin(existing.endpoint):
        raise HTTPException(
            422, "changing the endpoint requires re-entering api_key (or api_key_env), "
            "or sending api_key: null to remove it")
    if keep_env and not enc:
        return None, keep_env, None
    return enc, None, decrypt_or_none(enc)


def _probe_guard_kwargs(role: str | None, protocol: str | None) -> dict:
    """`guard_protocol=` for `probe_endpoint` only for a guard-role row, so the
    chat probe call (and stand-ins written against it) is unchanged."""
    return {"guard_protocol": protocol} if role == "guard" else {}


def _probe_key_kwargs(probe_key: str | None) -> dict:
    """`api_key=` for `probe_endpoint` only when there is a key to send, so
    the 3-argument probe signature (and stand-ins written against it) is
    unchanged for the api_key_env / no-key paths."""
    return {"api_key": probe_key} if probe_key else {}


def _normalized_region(region: str | None) -> str | None:
    """Store `region` pre-normalized (stripped + lowercased) so a value the
    admin API accepted reads back exactly as `ModelRegistry._resolve_data_handling`
    would resolve it -- the same `.strip().lower()` that function already
    applies at read time (app/apps/registry.py), done once here so the GET
    response and the form show the same token the router will actually
    match, rather than the raw un-normalized input. A blank/whitespace-only
    string is undeclared, same as omitting the field."""
    if region is None:
        return None
    stripped = region.strip().lower()
    return stripped or None


def _resolved_accepts_raw_sensitive(body: OnboardIn, existing) -> bool | None:
    """`accepts_raw_sensitive` is the one field on this route that does NOT
    full-replace on omission, unlike every other optional OnboardIn field
    (region/prompt_retention included) -- deliberate, found in Task 8's
    console review, not an oversight.

    Why it's asymmetric: `region`/`prompt_retention` clearing to "unknown"
    makes app/policy/feasible.py's stage-2 rule MORE restrictive (an app
    that requires a region or no-retention excludes an "unknown" endpoint),
    so full-replace-on-omission fails CLOSED for those two -- safe.
    `accepts_raw_sensitive` is the opposite: the raw-sensitive rule
    (`_data_handling_rejection`) fires ONLY on a declared `false` -- an
    "unknown" endpoint is KEPT, not excluded. So clearing a declared
    `false` to unknown/None on omission would SILENTLY REOPEN an endpoint
    an operator had explicitly closed to raw sensitive traffic the moment
    any caller resubmits a body that doesn't happen to name this field
    (e.g. a scripted price update written against an older body shape) --
    fail-OPEN, with no error or warning. CLAUDE.md rule 5 (fail closed) and
    rule 2a (a no-protection posture is never silent) both rule that out.

    So: the field being ABSENT from the request (`"accepts_raw_sensitive"
    not in body.model_fields_set`) keeps whatever is already stored (`None`
    on a brand-new row -- nothing to preserve). The field being PRESENT --
    including an explicit JSON `null` -- is honoured as real intent: an
    operator who explicitly clears the declaration must still be able to,
    on this same route; only silent, accidental clearing via omission is
    blocked.
    """
    if "accepts_raw_sensitive" not in body.model_fields_set:
        return existing.accepts_raw_sensitive if existing is not None else None
    return body.accepts_raw_sensitive


def _resolved_price_cached_input(body: OnboardIn, existing) -> float | None:
    """Same rule as `_resolved_accepts_raw_sensitive`, applied to the P2a
    cached-input rate: omission preserves, explicit null clears. A price
    quietly reverting to "no discount" on an unrelated edit (e.g. a scripted
    display-name update written against an older body shape) would overstate
    spend with no operator action -- fail-OPEN on cost accuracy, which
    CLAUDE.md rule 2a's "a no-protection posture is never silent" spirit
    rules out here too, even though this isn't a protection axis."""
    if "price_cached_input" not in body.model_fields_set:
        return existing.price_cached_input if existing is not None else None
    return body.price_cached_input


def _resolved_context_window(
        body: OnboardIn, probed: int | None, existing) -> tuple[int | None, str | None]:
    """`context_window` and its source (B50, design §4.2, amended after Task 5
    review round 1).

    Provenance is decided by the **value**, not by whether the field was
    populated. The console pre-fills its edit form from the stored row and
    resubmits the whole body on every save, so a naive "populated -> operator"
    rule relabels a probed number as human-entered the moment anyone next
    saves the model -- destroying the exact honesty this column exists to
    record.

    So: a submitted value that equals what RouteForge would have stored by
    itself -- the freshly probed `max_model_len`, or (when this probe learned
    nothing) the existing row's own value whose source was already `"probed"`
    -- stays `"probed"`. Any other submitted value is `"operator"`: a human
    changed it to something RouteForge would not itself have produced. Typing
    the exact number the endpoint reports is recorded as `"probed"`, not
    `"operator"` -- the column records where the number came from, not who
    pressed save. No submitted value falls back to the probe; neither present
    leaves both NULL.
    """
    if body.context_window is None:
        if probed is not None:
            return probed, "probed"
        return None, None
    if body.context_window == probed:
        return body.context_window, "probed"
    if (probed is None and existing is not None
            and existing.context_window_source == "probed"
            and body.context_window == existing.context_window):
        return body.context_window, "probed"
    return body.context_window, "operator"


@admin_router.post("/infra/models")
async def onboard_model(body: OnboardIn, request: Request,
                        _: str = Depends(require_admin)) -> dict:
    s = request.app.state.settings
    reg = request.app.state.registry
    yaml_names = {c.name for c in s.routing.model_pool}
    _static_validate_onboard(body, s)
    role, proto = _resolved_guard_role(body, None)
    _static_validate_guard_role(role, proto)
    async with request.app.state.db.session() as session:
        # yaml cloud-pool names are never re-onboardable. An existing onboarded
        # row 409s only when it is ENABLED (edit a working model with PUT); a
        # DISABLED row — e.g. one saved unreachable on a first attempt with a
        # stray-typo endpoint — is re-probed and upserted below, so a bad
        # onboarding self-heals via a clean re-POST instead of needing a manual
        # DB delete (B19).
        existing = await store.get_onboarded(session, body.slug)
        if body.slug in yaml_names or (existing is not None and existing.enabled):
            raise HTTPException(409, f"slug {body.slug!r} already exists")
        if body.allowed_app_ids:
            for aid in body.allowed_app_ids:
                if await store.get_application(session, aid) is None:
                    raise HTTPException(422, f"unknown application {aid!r}")
        api_key_enc, api_key_env, probe_key = _resolved_api_key(
            body, existing, preserve=False)
        _probe = await probe_endpoint(body.endpoint, body.slug, api_key_env,
                                      **_probe_key_kwargs(probe_key),
                                      **_probe_guard_kwargs(role, proto))
        ok, detail = _probe.ok, _probe.detail
        # `enabled` is explicit admin intent, ANDed with probe result: an
        # unreachable model can NEVER end up enabled (registry.has_healthy_onprem()
        # and onprem_only fail-closed depend on that), but a reachable model can
        # still be turned off on request.
        final_enabled = body.enabled and ok
        context_window, context_window_source = _resolved_context_window(
            body, _probe.max_model_len, existing)
        await store.upsert_onboarded(
            session, body.slug, display_name=body.display_name, provider="onprem",
            tier=body.tier, endpoint=body.endpoint, api_key_env=api_key_env,
            api_key_enc=api_key_enc,
            price_input=body.price_input, price_output=body.price_output,
            price_cached_input=_resolved_price_cached_input(body, existing),
            quality=body.quality, context_window=context_window,
            context_window_source=context_window_source,
            allowed_app_ids=body.allowed_app_ids, notes=body.notes,
            enabled=final_enabled, probe_status=_probe.status,
            probe_error=(None if ok else detail),
            # P1b declarations. `region`/`prompt_retention` are full-replace,
            # same as every other optional field on this route (api_key_env,
            # quality, notes, …): the body IS the new stored state, so an
            # omitted/null field clears back to "undeclared" rather than
            # being preserved. The console's edit form always resubmits the
            # full row (see ui/src/admin/InfrastructurePanel.tsx::
            # fieldsOf/toBody), so this matches what an operator editing in
            # place actually intends. `accepts_raw_sensitive` is the
            # deliberate exception -- see `_resolved_accepts_raw_sensitive`.
            # Applied here too, not just on the PUT below: a re-POST of an
            # existing (disabled) row is the same self-heal upsert path
            # (B19) and carries the identical silent-reopen risk once the
            # row re-enables.
            region=_normalized_region(body.region),
            prompt_retention=body.prompt_retention,
            role=role, guard_protocol=proto, max_concurrent=body.max_concurrent,
            declared_requests_per_minute=body.declared_requests_per_minute,
            declared_tokens_per_minute=body.declared_tokens_per_minute,
            declared_output_tokens_per_minute=body.declared_output_tokens_per_minute,
            reasoning_efforts=body.reasoning_efforts,
            accepts_raw_sensitive=_resolved_accepts_raw_sensitive(body, existing))
        await session.commit()
    await reg.refresh(request.app.state.db)
    return {"slug": body.slug, "enabled": final_enabled,
            "probe_status": _probe.status,
            "api_key_source": _source_of(api_key_enc, api_key_env),
            "probe_error": None if ok else detail,
            "warnings": _onboard_warnings(s, body)}


# {slug:path} (not {slug}) so real OpenAI-compatible ids that contain a slash
# — Qwen/Qwen2.5-1.5B-Instruct, meta-llama/Llama-3.1-8B-Instruct — are captured.
# A bare {slug} matches [^/]+, so a slashed slug 404s and the row becomes
# un-editable/un-deletable (B19). The UI already sends encodeURIComponent(slug);
# uvicorn decodes %2F back to '/' before routing, which {slug:path} then matches.
@admin_router.put("/infra/models/{slug:path}")
async def edit_onboarded_model(slug: str, body: OnboardIn, request: Request,
                               _: str = Depends(require_admin)) -> dict:
    s = request.app.state.settings
    reg = request.app.state.registry
    _static_validate_onboard(body, s)
    async with request.app.state.db.session() as session:
        existing = await store.get_onboarded(session, slug)
        if existing is None:
            raise HTTPException(404, f"onboarded model {slug!r} not found")
        role, proto = _resolved_guard_role(body, existing)
        _static_validate_guard_role(role, proto)
        if body.allowed_app_ids:
            for aid in body.allowed_app_ids:
                if await store.get_application(session, aid) is None:
                    raise HTTPException(422, f"unknown application {aid!r}")
        api_key_enc, api_key_env, probe_key = _resolved_api_key(
            body, existing, preserve=True)
        _probe = await probe_endpoint(body.endpoint, slug, api_key_env,
                                      **_probe_key_kwargs(probe_key),
                                      **_probe_guard_kwargs(role, proto))
        ok, detail = _probe.ok, _probe.detail
        # Same intent-AND-probe rule as onboard_model — see comment there.
        final_enabled = body.enabled and ok
        context_window, context_window_source = _resolved_context_window(
            body, _probe.max_model_len, existing)
        await store.upsert_onboarded(
            session, slug, display_name=body.display_name, provider="onprem",
            tier=body.tier, endpoint=body.endpoint, api_key_env=api_key_env,
            api_key_enc=api_key_enc,
            price_input=body.price_input, price_output=body.price_output,
            price_cached_input=_resolved_price_cached_input(body, existing),
            quality=body.quality, context_window=context_window,
            context_window_source=context_window_source,
            allowed_app_ids=body.allowed_app_ids, notes=body.notes,
            enabled=final_enabled, probe_status=_probe.status,
            probe_error=(None if ok else detail),
            # region/prompt_retention: same full-replace semantics as
            # onboard_model above. accepts_raw_sensitive: the deliberate
            # exception -- see _resolved_accepts_raw_sensitive.
            region=_normalized_region(body.region),
            prompt_retention=body.prompt_retention,
            role=role, guard_protocol=proto, max_concurrent=body.max_concurrent,
            declared_requests_per_minute=body.declared_requests_per_minute,
            declared_tokens_per_minute=body.declared_tokens_per_minute,
            declared_output_tokens_per_minute=body.declared_output_tokens_per_minute,
            reasoning_efforts=body.reasoning_efforts,
            accepts_raw_sensitive=_resolved_accepts_raw_sensitive(body, existing))
        await session.commit()
    await reg.refresh(request.app.state.db)
    return {"slug": slug, "enabled": final_enabled,
            "probe_status": _probe.status,
            "api_key_source": _source_of(api_key_enc, api_key_env),
            "probe_error": None if ok else detail,
            "warnings": _onboard_warnings(s, body)}


@admin_router.delete("/infra/models/{slug:path}")  # {slug:path} for slashed ids — see PUT above (B19)
async def delete_onboarded_model(slug: str, request: Request,
                                 _: str = Depends(require_admin)) -> dict:
    reg = request.app.state.registry
    async with request.app.state.db.session() as session:
        deleted = await store.delete_onboarded(session, slug)
        if not deleted:
            raise HTTPException(404, f"onboarded model {slug!r} not found")
        await session.commit()
    await reg.refresh(request.app.state.db)
    return {"ok": True, "slug": slug}


@admin_router.get("/content-guard/presets")
async def list_content_guard_presets(request: Request,
                                     _: str = Depends(require_admin)) -> dict:
    """B131: the deployment's guard ceiling, default preset and shared presets
    (read-only; they live in serving.yaml). Names, modes, layer names and
    category actions only -- never rule values or a judge policy, like
    `content_guard_layers` on the effective block."""
    serving = request.app.state.settings.serving
    raw = serving.content_guard_presets if isinstance(
        serving.content_guard_presets, dict) else {}
    presets = []
    for name in sorted(raw):
        try:
            cfg = parse_guard_config(raw[name])
        except GuardConfigError:
            continue                       # unreachable past the boot lint
        if cfg is None:
            continue
        presets.append({"name": name, "mode": cfg.mode, "layers": _guard_layers(cfg),
                        "category_actions": dict(cfg.category_actions),
                        "check_output": cfg.check_output})
    return {"required": serving.content_guard_required,
            "default_preset": serving.content_guard_default_preset,
            "presets": presets}


def _liveness_dict(request: Request, slug: str, enabled: bool) -> dict | None:
    """A disabled row is never checked, so it reads `unknown` even if this
    replica's tracker still holds an entry from before it was disabled."""
    if getattr(request.app.state, "model_liveness_checker", None) is None:
        return None
    tracker = getattr(request.app.state, "model_liveness", None)
    entry = tracker.get(slug) if (tracker is not None and enabled) else None
    if entry is None:
        from app.apps.liveness import LivenessEntry
        entry = LivenessEntry()
    return entry.as_dict()


@admin_router.get("/infra/models")
async def list_onboarded_models(request: Request,
                                _: str = Depends(require_admin)) -> list:
    br = getattr(request.app.state, "breaker", None)
    cg = getattr(request.app.state, "content_guard", None)
    now = time.monotonic()
    async with request.app.state.db.session() as session:
        rows = []
        onboarded = await store.list_onboarded(session)
        cache = await store.cache_reporting_status(session, [m.slug for m in onboarded])
        for m in onboarded:
            d = _onboarded_dict(m)
            d["cache_reporting"] = cache.get(m.slug, "unknown")
            # B132: a guard row shows the GUARD endpoint's own circuit (separate
            # instance from the step-7 breaker); every other row, including a
            # chat model used as a judge, keeps the routing circuit.
            is_guard = d["role"] == "guard"
            src = cg if is_guard else br
            d["circuit"] = (_circuit_dict(
                                (cg.breaker_state(m.slug, now=now) if is_guard
                                 else br.state(m.slug, now=now)), now)
                            if src is not None
                            else {"state": "closed", "consecutive_failures": 0,
                                  "open_until_s": None})
            d["circuit_scope"] = "guard" if is_guard else "routing"
            # B156: THIS replica's observational liveness (null when the
            # check is off). `unknown` = not checked yet, or disabled rows,
            # which are never checked. Never feeds `enabled`/`probe_status`.
            d["liveness"] = _liveness_dict(request, m.slug, bool(m.enabled))
            rows.append(d)
        return rows


# --- routing outcomes export (P2b-2 Task 6) ---------------------------------
#
# GET /admin/outcomes/export streams the routing_outcomes table (+ its joined
# outcome_feedback) as NDJSON for offline analysis -- the eval/RLHF substrate
# CLAUDE.md's RLHF-readiness note has in mind. Admin session: all
# applications. A service credential (`rf_svc_`) may also call it, but is
# forced to its own application (403 for another). The data is content-free by
# construction (see app/apps/store.py's P2b-2 section docstring), so an admin
# sees only routing metadata across every tenant, and a service credential
# only its own application's.

_EXPORT_DEFAULT_LIMIT = 100_000
_EXPORT_MAX_LIMIT = 100_000
# Module-level so tests can monkeypatch it to exercise a page boundary
# without needing 1000+ rows; referenced by bare name below, not captured as
# a default arg, so a patched value takes effect on the next page fetch.
_EXPORT_PAGE_SIZE = 1000


def _export_iso(ts: dt.datetime) -> str:
    """ISO-8601 UTC. SQLite (the test DB) hands `ts` back naive for a
    `DateTime(timezone=True)` column; Postgres hands it back aware. Treat a
    naive value as already UTC -- same convention as app/apps/store.py's
    `_to_utc` -- so the exported timestamp always carries an explicit offset
    on either backend, instead of Postgres rows getting `+00:00` and SQLite
    rows silently getting none."""
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=dt.timezone.utc)
    return ts.isoformat()


def _export_outcome_dict(row: RoutingOutcome) -> dict:
    d = {c.name: getattr(row, c.name) for c in RoutingOutcome.__table__.columns}
    d["ts"] = _export_iso(row.ts)
    # B66 item 9: the request's start, exported like `ts`; null on a row
    # written before the column.
    if row.request_started_at is not None:
        d["request_started_at"] = _export_iso(row.request_started_at)
    return d


def _export_feedback_list(rows: list[OutcomeFeedback]) -> list[dict]:
    return [
        {"score_name": r.score_name,
         "value": r.value_num if r.value_num is not None else r.value_cat,
         "source": r.source,
         "ts": _export_iso(r.ts)}
        for r in rows
    ]


def _parse_export_dt(raw: str | None) -> dt.datetime | None:
    """`datetime.fromisoformat`, 422 on a bad value. A naive result (no
    offset in `raw`) is treated as UTC -- see `_export_iso`'s docstring for
    why that convention is safe against both backends."""
    if raw is None:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        raise HTTPException(422, f"bad datetime {raw!r}; expected ISO-8601")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


async def _export_lines(db, *, since: dt.datetime, until: dt.datetime,
                        application_id: str | None, limit: int):
    """NDJSON line generator: keyset-paged through `iter_outcomes`, a fresh
    session per page (never one session -- or the whole export -- held open
    or in memory at once), joining `feedback_for` per page and stopping once
    `limit` lines have been emitted, even mid-page."""
    after: tuple[dt.datetime, str] | None = None
    emitted = 0
    while emitted < limit:
        async with db.session() as s:
            rows = await store.iter_outcomes(
                s, since=since, until=until, application_id=application_id,
                after=after, page=_EXPORT_PAGE_SIZE)
            if not rows:
                return
            # Joined by (application_id, request_id): one scoped lookup per
            # app on the page, so feedback can never attach across apps.
            by_app: dict[str, list[str]] = {}
            for r in rows:
                by_app.setdefault(r.application_id, []).append(r.request_id)
            feedback = {
                app_id: await store.feedback_for(s, ids, application_id=app_id)
                for app_id, ids in by_app.items()}
        for row in rows:
            if emitted >= limit:
                return
            obj = {
                "schema": "routeforge.outcome/v1",
                "outcome": _export_outcome_dict(row),
                "feedback": _export_feedback_list(
                    feedback[row.application_id].get(row.request_id, [])),
            }
            yield json.dumps(obj, separators=(",", ":"), default=str) + "\n"
            emitted += 1
        after = (rows[-1].ts, rows[-1].request_id)
        if len(rows) < _EXPORT_PAGE_SIZE:
            return   # short page -- no more rows to fetch


@admin_router.get("/outcomes/export")
async def export_outcomes(
        request: Request, since: str | None = None, until: str | None = None,
        application_id: str | None = None, limit: int = _EXPORT_DEFAULT_LIMIT,
        caller: _Caller = Depends(require_admin_or_service)) -> StreamingResponse:
    if caller.service_id is not None:
        # A service credential reads only its own application's outcomes (and
        # feedback, which is joined per application). Omitted -> its own app.
        if application_id is None:
            application_id = caller.service_app_id
        elif application_id != caller.service_app_id:
            raise HTTPException(
                403, "service credential is scoped to another application")
    if limit < 1:
        raise HTTPException(422, "limit must be >= 1")
    limit = min(limit, _EXPORT_MAX_LIMIT)
    until_dt = _parse_export_dt(until) or dt.datetime.now(dt.timezone.utc)
    since_dt = _parse_export_dt(since) or (until_dt - dt.timedelta(days=7))
    return StreamingResponse(
        _export_lines(request.app.state.db, since=since_dt, until=until_dt,
                      application_id=application_id, limit=limit),
        media_type="application/x-ndjson")


# --- token self-read log (B155) ----------------------------------------------
#
# GET /admin/token-self-reads lists the content-free `token_self_reads` rows
# (one per successful GET /v1/token), so a study can flag a read stamped inside
# an attempt's window. Admin session only: a service credential may issue the
# tokens being audited, so it does not read this log.

_SELF_READS_DEFAULT_LIMIT = 10_000
_SELF_READS_MAX_LIMIT = 100_000


@admin_router.get("/token-self-reads")
async def list_token_self_reads(
        request: Request, application_id: list[str] | None = Query(None),
        since: str | None = None, until: str | None = None,
        limit: int = _SELF_READS_DEFAULT_LIMIT,
        after_at: str | None = None, after_id: int | None = None,
        _: str = Depends(require_admin)) -> dict:
    """Ordered by (`at`, `id`). `application_id` may repeat or be
    comma-separated; `since`/`until` are ISO-8601 (naive = UTC; 422 when
    unparseable or reversed). `limit` defaults to 10000; above 100000 is a
    422, never a silent clamp. `has_more` says rows were left out; pass the
    response's `next_after_at` / `next_after_id` back as `after_at` /
    `after_id` (with the same filters) for the next page -- keyset paging,
    so a paged export returns every row exactly once."""
    if limit < 1 or limit > _SELF_READS_MAX_LIMIT:
        raise HTTPException(422, f"limit must be between 1 and {_SELF_READS_MAX_LIMIT}")
    since_dt, until_dt = _parse_export_dt(since), _parse_export_dt(until)
    if since_dt is not None and until_dt is not None and since_dt > until_dt:
        raise HTTPException(422, "since must not be after until")
    if (after_at is None) != (after_id is None):
        raise HTTPException(422, "after_at and after_id go together")
    after = None
    if after_at is not None:
        after = (_parse_export_dt(after_at), after_id)
    app_ids = sorted({a.strip() for raw in application_id or () for a in raw.split(",")
                      if a.strip()}) or None
    async with request.app.state.db.session() as session:
        rows = await store.list_token_self_reads(
            session, application_ids=app_ids, since=since_dt, until=until_dt,
            limit=limit + 1, after=after)
    has_more = len(rows) > limit
    rows = rows[:limit]
    last = rows[-1] if has_more else None
    return {"object": "list", "data": [
        {"token_id": r.token_id, "application_id": r.application_id,
         "at": _export_iso(r.at), "user_agent": r.user_agent, "session": r.session}
        for r in rows],
        "has_more": has_more,
        "next_after_at": _export_iso(last.at) if last else None,
        "next_after_id": last.id if last else None}


# --- policy simulator snapshot (P3a) -----------------------------------------

@admin_router.get("/config-snapshot")
async def config_snapshot(request: Request, _: str = Depends(require_admin)) -> dict:
    """Content-free, secret-free snapshot of everything a routing decision
    reads (P3a spec §4), for the offline policy simulator
    (`scripts/policy_simulate.py`). Read-only: it changes nothing."""
    state = request.app.state
    # Outside the session block below (same reason as the other admin routes
    # that call this): registry.ensure_loaded() opens its own db.session(),
    # which would deadlock on the non-reentrant SQLite write-lock if nested
    # inside the one below. Without this, a registry that's never taken a
    # live request yet (registry.py: "lazily loaded on the first request")
    # snapshots as an empty effective pool/registry_version even though
    # `onboarded` (read straight from the DB, not the registry) is accurate
    # -- exactly the discrepancy the P3a round-trip test (spec §9.10) exists
    # to catch.
    await state.registry.ensure_loaded(state.db)
    async with state.db.session() as session:
        return await build_config_snapshot(
            session, settings=state.settings, registry=state.registry,
            quality=state.quality, signals=state.signals,
            now=dt.datetime.now(dt.timezone.utc))


# --- quality calibration (P2b-3 Task 5) -------------------------------------

def _audit_calibration(fields: dict) -> None:
    """ONE structured audit line per apply/revert: a compact JSON object of
    ids, counts and flags (content-free), also attached as `extra` for a
    structured handler."""
    logging.getLogger("serving.admin").info(
        "%s", json.dumps(fields, sort_keys=True, separators=(",", ":")),
        extra={"audit": fields})


def _shadowed_by(model: str, workload: str | None, customer: dict,
                 calibrated: dict) -> list[dict]:
    """Existing override rows MORE SPECIFIC than a proposed `(model, None)`
    unit, which will keep winning for their workload after apply: a
    `customer` or `calibrated` row keyed `(model, wl)`. A per-workload unit
    has nothing more specific, so its list is always empty. (A model-wide
    customer row is not "shadowing" -- it is `customer_wins`.)"""
    if workload is not None:
        return []
    out = []
    for source, rows in (("customer", customer), ("calibrated", calibrated)):
        for (m, wl), q in rows.items():
            if m == model and wl is not None:
                out.append({"workload": wl, "source": source, "set_id": q.set_id})
    return sorted(out, key=lambda x: (x["workload"], x["source"]))


@admin_router.post("/quality/calibrations")
async def apply_calibration(
        request: Request, rec: dict = Body(...),
        dry_run: bool = False, force_registry_mismatch: bool = False,
        admin_id: str = Depends(require_admin)) -> dict:
    """Validate a `recommendation.json` against the live registry, then
    either preview it (`dry_run=true`, writes nothing) or apply it (one
    `write_calibration_set` transaction + `refresh_quality`). See spec §6."""
    registry = request.app.state.registry
    await registry.ensure_loaded(request.app.state.db)
    current_registry_version = registry.registry_version()
    try:
        recommended = validate_recommendation(
            rec, registry=registry, current_registry_version=current_registry_version,
            force_registry_mismatch=force_registry_mismatch)
        bounds = validate_bounds(rec, registry=registry)
    except CalibrationError as exc:
        raise HTTPException(422, str(exc)) from exc

    set_id = rec.get("set_id")
    version_match = rec.get("registry_version") == current_registry_version
    forced = force_registry_mismatch and not version_match

    if dry_run:
        quality = request.app.state.quality
        customer, calibrated = quality.override_maps()
        units = []
        for u in recommended:
            model, workload = u["model"], u.get("workload")
            current = quality.resolve(model, workload)
            units.append({
                "model": model,
                "workload": workload,
                "current": {"score": current.score, "source": current.source,
                            "set_id": current.set_id},
                "proposed": u["mean"],
                # Same order `resolve` applies: customer (m, wl) -> customer
                # (m, None) beat ANY calibrated row, however specific.
                "customer_wins": quality.customer_override(model, workload) is not None,
                "shadowed_by": _shadowed_by(model, workload, customer, calibrated),
            })
        return {
            "set_id": set_id,
            "registry_version_match": version_match,
            "units": units,
            "bounds": bounds,
        }

    async with request.app.state.db.session() as session:
        try:
            applied = await store.write_calibration_set(
                session, set_id=set_id,
                units=[{"model": u["model"], "workload": u.get("workload"),
                        "score": u["mean"]} for u in recommended],
                bounds=bounds)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        await session.commit()

    from app.main import refresh_quality  # local import: avoids admin_routes<->main cycle
    refreshed = await refresh_quality(request.app)
    _audit_calibration({
        "event": "quality_calibration_applied", "set_id": set_id,
        "units": applied, "bounds": len(bounds), "forced": forced,
        "registry_version_match": version_match, "admin_id": admin_id})
    return {"set_id": set_id, "applied": applied, "refreshed": refreshed,
            "registry_version_match": version_match, "forced": forced}


@admin_router.get("/quality/calibrations")
async def list_calibrations(request: Request, _: str = Depends(require_admin)) -> list:
    async with request.app.state.db.session() as session:
        sets = await store.list_calibration_sets(session)
    return [{"set_id": s["set_id"], "applied_at": _iso(s["applied_at"]),
             "units": s["units"], "bounds": s["bounds"]} for s in sets]


@admin_router.delete("/quality/calibrations/{set_id}")
async def revert_calibration(set_id: str, request: Request,
                             admin_id: str = Depends(require_admin)) -> dict:
    async with request.app.state.db.session() as session:
        deleted = await store.delete_calibration_set(session, set_id)
        if deleted == 0:
            raise HTTPException(404, f"calibration set not found: {set_id}")
        await session.commit()

    from app.main import refresh_quality  # local import: avoids admin_routes<->main cycle
    await refresh_quality(request.app)
    _audit_calibration({
        "event": "quality_calibration_reverted", "set_id": set_id,
        "units": deleted, "forced": False, "admin_id": admin_id})
    return {"set_id": set_id, "deleted": deleted}
