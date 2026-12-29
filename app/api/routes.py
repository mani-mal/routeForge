import asyncio
from contextvars import ContextVar
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import time
from dataclasses import dataclass
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable

import anyio
from fastapi.encoders import jsonable_encoder
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app.api.history import summarize
from app.policy.trajectory import Trajectory, parse_trajectory_id
from app.policy.governance import (
    CODE_NOT_PERMITTED as GOVERNANCE_CODE_NOT_PERMITTED, HEADER as GOVERNANCE_HEADER,
    GovernanceHintError, parse_governance, permitted_or_raise)
from app.api.openai_errors import (
    CODE_BACKEND_UNAVAILABLE, CODE_CONTENT_BLOCKED, CODE_CONTENT_GUARD_UNAVAILABLE,
    CODE_CONTEXT_LENGTH_EXCEEDED, CODE_DETECTOR_OVERLOADED, CODE_INSUFFICIENT_QUOTA,
    CODE_INTERNAL_ERROR, CODE_INVALID_API_KEY, CODE_INVALID_VALUE, CODE_MODEL_NOT_FOUND,
    CODE_NO_ELIGIBLE_MODEL, CODE_POLICY_UNAVAILABLE, CODE_RATE_LIMIT_EXCEEDED,
    CODE_RESPONSE_FAILED_VERIFICATION, CODE_STREAMING_NOT_SUPPORTED, CODE_UNKNOWN_MODEL_ALIAS, TYPE_INSUFFICIENT_QUOTA,
    CODE_MODEL_NOT_ALLOWED, CODE_WORKLOAD_MISMATCH, CODE_ADMISSION_UNAVAILABLE,
    CODE_ENDPOINT_CAPACITY_EXHAUSTED, CODE_SERVICE_CREDENTIAL_NOT_A_TOKEN,
    CODE_GOVERNANCE_HINT_NOT_PERMITTED, CODE_INVALID_GOVERNANCE_HINT,
    ApiError,
)
from app.gateway.backends.base import count_tokens
from app.api.streaming import (
    SSE_DONE, SSE_KEEPALIVE, chunk_text, openai_chunk, sse_error_frame, sse_frame,
    usage_chunk,
    sse_response,
)
from app.apps import store
from app.apps.credential_cap import CREDENTIAL_OUTPUT_BOUND, CapExhausted, Reservation
from app.apps.endpoint_slots import CAPACITY_RETRY_AFTER_S
from app.apps.admission import (
    ADMISSION_OUTPUT_CAP, UNAVAILABLE_RETRY_AFTER_S, AdmissionLimits, AdmissionRejected, AdmissionTicket,
    AdmissionUnavailable, release_shielded,
)
from app.apps.auth_cache import AuthCache, AuthEntry
from app.apps.models import AppToken
from app.apps.langfuse_provision import load_app_langfuse
from app.apps.tokens import hash_token
from app.apps.secret_box import scrub_secrets, scrubbed_exception
from app.apps.outcomes import (
    backend_errors as outcome_backend_errors, build_failure_outcome, build_ok_outcome,
    feedback_values, guard_block_record, parse_workload, response_evidence,
)
from app.apps.policy import AppPolicyView, day_spend_usd, policy_view_from
from app.apps.privacy import AppPrivacyProfile
from app.errors import (
    BackendUnavailable, ContentBlocked, ContentGuardUnavailable, ContextWindowExceeded,
    DetectorOverloaded, EndpointCapacityExhausted, NoEligibleCandidate, PolicyGateError,
)
from app.models import ChatRequest, ExecutionPolicyContext, GuardRecord, client_finish_reason
from app.routing.router import client_output_cap
from app.obs import metrics
from app.obs.export import (
    export_failure_trace, export_needs_detector, export_trace, resolve_capture_io,
)
from app.obs.redact import redacted_copy, redacted_copy_needs_detector
from app.obs.scores import SCORE_NAMES, ensure_score_config, post_score
from app.output.streaming_verify import StreamingVerifier
from app.pipeline import PipelineRejected, StreamFallback, _is_tool_conversation
from app.policy.compile import compile_policy
from app.policy.detector_pool import current_timing, run_detector_for, start_request_timing
from app.policy.context import requestable_models
from app.policy.enums import STREAM_MODES

router = APIRouter()

#: The Unix epoch, UTC: `request_started_at` is built from it in integers.
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.timezone.utc)

_STREAM_REJECT = ("streaming is not supported for this application: set the "
                  "application's stream_mode (verified_then_stream, stream_unverified "
                  "or incremental_verify)")


# B17: opaque, client-supplied workflow-run correlation id. A label only —
# never a policy control — so it FAILS OPEN: absent / over-long / malformed
# values yield None (the request is still served, just ungrouped). Bounded at
# intake (length + narrow charset) so it is safe to render in the console and
# to place in an OTel attribute without escaping. It is NOT redacted on either
# surface — grouping needs the value intact — so RouteForge treats it as an
# opaque, non-PII label BY CONTRACT: the client must not put PII in the
# correlation id. The charset alone does not exclude PII (e.g. an SSN like
# 123-45-6789 is digit-and-hyphen only and would pass), so this is a contract,
# not a filter.
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9._:-]+")


def _sanitize_session_id(raw: str | None) -> str | None:
    if not raw:
        return None
    raw = raw.strip()
    if not raw or len(raw) > 128 or not _SESSION_ID_RE.fullmatch(raw):
        return None
    return raw


def _read_session_id(request: Request) -> str | None:
    return _sanitize_session_id(request.headers.get("x-routeforge-session"))


_session_id_key_cache: bytes | None = None
_session_id_key_logged = False


def _reset_session_id_key_cache() -> None:
    """Test-only: clear the cached process-random key (and the "logged
    already" flag) so tests can exercise both the SP_SESSION_ID_KEY and the
    random-key path cleanly, and re-resolve SP_SESSION_ID_KEY after changing
    it via monkeypatch."""
    global _session_id_key_cache, _session_id_key_logged
    _session_id_key_cache = None
    _session_id_key_logged = False


def _session_id_key() -> bytes:
    """The HMAC key `_derive_session_id` signs with. `SP_SESSION_ID_KEY` (any
    non-empty string, UTF-8 encoded) when set -- the same value on every
    replica keeps derived ids stable across the deployment and across
    restarts. Otherwise a random 32-byte key generated once per process: ids
    stay stable for the life of this process but reset on restart and differ
    across replicas, which the one-time INFO log below calls out. The key
    itself is never logged."""
    global _session_id_key_cache, _session_id_key_logged
    env = os.environ.get("SP_SESSION_ID_KEY", "")
    if env:
        return env.encode()
    if _session_id_key_cache is None:
        _session_id_key_cache = secrets.token_bytes(32)
    if not _session_id_key_logged:
        logging.getLogger("serving.api").info(
            "SP_SESSION_ID_KEY is not set: derived session ids (auto-...) are "
            "signed with a random per-process key. They reset on restart and "
            "differ across replicas. Set SP_SESSION_ID_KEY to the same value "
            "on every replica for stable session grouping across restarts.")
        _session_id_key_logged = True
    return _session_id_key_cache


def _derive_session_id(body: ChatRequest, tenant: str) -> str | None:
    """A stable session id for a conversation whose client sent none: a keyed
    HMAC-SHA256 of the app id plus the conversation's opening turns (first
    system message, first user message). Later turns append history but keep
    those opening turns, so every request in one conversation shares the id.

    Keyed (not a raw unkeyed hash), per SP_SESSION_ID_KEY / `_session_id_key`
    above: this id is exported to Langfuse as `langfuse.session.id`, and an
    unkeyed hash over raw pre-gate text would let a telemetry viewer who sees
    the redacted prompt brute-force a low-entropy redacted value (e.g. an
    SSN) against it."""
    first_user = next((m.content for m in body.messages
                       if m.role == "user" and m.content), None)
    if not first_user:
        return None
    system = next((m.content or "" for m in body.messages if m.role == "system"), "")
    msg = f"{tenant}\x00{system}\x00{first_user}".encode()
    digest = hmac.new(_session_id_key(), msg, hashlib.sha256).hexdigest()[:24]
    return f"auto-{digest}"


@dataclass(frozen=True)
class TokenScope:
    """B143: what a scoped token may do. `None` fields = unscoped."""
    workload: str | None = None
    allowed_aliases: tuple[str, ...] | None = None
    # B82: the credential itself and its lifetime spend cap (None = no cap).
    token_id: str | None = None
    max_spend_usd: float | None = None


async def _authenticate(request: Request
                        ) -> tuple[str, AppPolicyView, object | None, TokenScope] | None:
    """Resolve the bearer token to (application id, policy view, per-app Langfuse
    or None), or None (fail closed). Unknown/missing/revoked/expired token, a
    token bound to a different `x-routeforge-session`, or a disabled
    application -> None -> 401. The application id equals the tenant slug, so
    downstream policy (policy.yaml tenants) is unchanged.

    B86: a successful lookup is cached per process for
    `server.auth_cache_ttl_s` (`app/apps/auth_cache.py`); a hit re-checks
    expiry and session binding and skips the database. A failed lookup is never
    cached, and any cache error falls back to the database lookup.
    `last_used_at` is stamped at most once a minute per token."""
    raw = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
    if not raw:
        return None
    session_id = _read_session_id(request)
    cache: AuthCache | None = getattr(request.app.state, "auth_cache", None)
    key = hash_token(raw)
    entry = None
    generation = 0
    if cache is not None:
        try:
            generation = cache.generation
            entry = cache.get(key)
        except Exception:  # a broken cache is a miss, never an allow
            logging.getLogger("serving.api").warning(
                "auth cache read failed; using the database", exc_info=True)
            entry = None
    if entry is not None:
        if store.expired_at(entry.expires_at):
            return None
        if entry.session_binding is not None and session_id != entry.session_binding:
            return None
        if _stamp_due(cache, entry.token_id):
            await _stamp_last_used(request, entry.token_id)
        return (entry.app_id, entry.policy, entry.app_langfuse,
                TokenScope(entry.workload, entry.allowed_aliases,
                           entry.token_id, entry.max_spend_usd))
    async with request.app.state.db.session() as session:
        token = await store.resolve_token(session, raw, session_id=session_id)
        if token is None:
            return None
        app = token.application
        app_id = app.id
        policy = policy_view_from(app)  # app.policy eager-loaded in the query
        app_langfuse = load_app_langfuse(app)  # None if no project provisioned
        token_id, expires_at, binding = token.id, token.expires_at, token.session_binding
        scope = TokenScope(token.workload, tuple(token.allowed_aliases)
                           if token.allowed_aliases is not None else None,
                           token_id, token.max_spend_usd)
        if _stamp_due(cache, token_id):
            token.last_used_at = store.utcnow()
            await session.commit()  # persist last_used_at
    if cache is not None:
        try:
            cache.put(key, AuthEntry(
                app_id=app_id, policy=policy, app_langfuse=app_langfuse,
                token_id=token_id, expires_at=expires_at,
                session_binding=binding, workload=scope.workload,
                allowed_aliases=scope.allowed_aliases,
                max_spend_usd=scope.max_spend_usd), generation)
        except Exception:
            logging.getLogger("serving.api").warning(
                "auth cache write failed (swallowed)", exc_info=True)
    return app_id, policy, app_langfuse, scope


def _enforce_token_scope(scope: TokenScope, app_policy: AppPolicyView, body: ChatRequest,
                         workload_header: str | None) -> tuple[str | None, str] | None:
    """B143 enforcement, on headers and the model name only (runs before the
    gate). Raises 403 for a model outside `allowed_aliases` or a workload other
    than the token's (an invalid one included: a scoped token never falls back
    to `invalid`). Returns `(workload, "token")` for a workload-scoped token,
    else None (the caller parses the client's tag as before)."""
    # Allowed AND still a live alias of the app: an alias removed from the policy
    # must not fall through to a same-named slug (silent scope widening).
    if scope.allowed_aliases is not None and (
            body.model not in scope.allowed_aliases
            or app_policy.alias_target(body.model) is None):
        raise ApiError(403, "this token may only request its allowed model aliases",
                       code=CODE_MODEL_NOT_ALLOWED)
    if scope.workload is None:
        return None
    tag, source = parse_workload(workload_header, (body.model_extra or {}).get("metadata"))
    if source == "invalid" or (source == "client" and tag != scope.workload):
        raise ApiError(403, "this token is scoped to a different workload",
                       code=CODE_WORKLOAD_MISMATCH)
    return scope.workload, "token"


def _stamp_due(cache: "AuthCache | None", token_id: str) -> bool:
    """Whether to stamp `last_used_at` now (B86 throttle). No cache object at
    all, or a broken one, stamps -- the pre-B86 behaviour."""
    if cache is None:
        return True
    try:
        return cache.stamp_due(token_id)
    except Exception:
        return True


async def _stamp_last_used(request: Request, token_id: str) -> None:
    """Stamp `last_used_at` for a cache-hit request (one UPDATE). Best effort:
    it is a display field, and the request is already authenticated."""
    try:
        async with request.app.state.db.session() as session:
            await store.stamp_token_used(session, token_id)
            await session.commit()
    except Exception:
        logging.getLogger("serving.api").warning(
            "last_used_at stamp failed (swallowed)", exc_info=True)


@router.get("/health")
def health(request: Request) -> dict:
    """`status` is the API process's own liveness (compose healthchecks key on
    it) and stays "ok". `models` lists only models not known to be down; the
    excluded ones are named, with a reason, under `unavailable` (B37).
    `version` / `commit` (B148) are the image's release build args, present
    only when set and non-empty."""
    s = request.app.state.settings
    registry = getattr(request.app.state, "registry", None)
    pool = registry.effective_pool() if registry else s.routing.model_pool
    breaker = getattr(request.app.state, "breaker", None)
    # Side-effect-free read: open_set() mutates the half-open dedup flag and
    # can emit the transition log/metric, which a liveness poll must not do.
    def _circuit_open(name: str) -> bool:
        return breaker is not None and breaker.state(name).state == "open"
    bad_probe = registry.probe_not_healthy() if registry else {}
    models: list[str] = []
    unavailable: list[dict[str, str]] = []
    for c in pool:
        if _circuit_open(c.name):
            unavailable.append({"model": c.name, "reason": "circuit open"})
        elif c.name in bad_probe:
            unavailable.append({"model": c.name,
                                "reason": f"probe: {bad_probe[c.name]}"})
        else:
            models.append(c.name)
    # None = the boot-time check did not run (it errored); [] = ran, clean.
    sm = getattr(request.app.state, "schema_missing", [])
    schema_missing = None if sm is None else list(sm)
    # B127: same None / [] convention for columns that exist but are too narrow.
    tn = getattr(request.app.state, "schema_too_narrow", [])
    schema_too_narrow = None if tn is None else list(tn)
    # B131: guard presets referenced by a stored app but no longer defined
    # (names only, never app ids); same None / [] convention.
    pm = getattr(request.app.state, "content_guard_presets_missing", [])
    # B156: a COUNT of enabled onboarded models this replica's liveness check
    # last saw down -- never their slugs (this route is unauthenticated; the
    # slugs are on GET /admin/infra/models). Observational: `status` and the
    # HTTP status stay as they are, so a dead backend never fails a k8s
    # liveness/readiness probe. null when the check is off.
    # Counted only among models enabled NOW (a model disabled since the last
    # sweep is not counted). `pending` until the first sweep has finished.
    # Any error here degrades to null -- this read must never fail /health.
    liveness_on = getattr(request.app.state, "model_liveness_checker", None) is not None
    tracker = getattr(request.app.state, "model_liveness", None)
    unreachable, liveness_status = None, "disabled"
    if liveness_on and tracker is not None:
        try:
            enabled = ([r.slug for r in registry.enabled_onboarded_rows()]
                       if registry is not None else [])
            unreachable = tracker.count("down", among=enabled)
            liveness_status = ("pending" if tracker.sweeps_completed == 0
                               else "degraded" if unreachable else "ok")
        except Exception:
            unreachable, liveness_status = None, "unavailable"
    body = {"status": "ok", "backend": "litellm",
            "models": models, "unavailable": unavailable,
            "schema_missing": schema_missing,
            "schema_too_narrow": schema_too_narrow,
            "content_guard_presets_missing": None if pm is None else list(pm),
            "models_unreachable": unreachable,
            "model_liveness": liveness_status}
    # B148: the running release (`version`, and `commit` only when passed
    # explicitly), read once at startup; a key is omitted when not given.
    body.update(getattr(request.app.state, "release", None) or {})
    return body


@router.get("/metrics")
def prometheus_metrics() -> Response:
    """Prometheus scrape surface. Open like /health; auth is a production
    concern (same posture as the decision-stream SSE)."""
    if not metrics.AVAILABLE:
        raise HTTPException(503, "metrics unavailable: install the observability extra")
    body, content_type = metrics.render()
    return Response(content=body, media_type=content_type)


@router.get("/v1/models")
async def list_models(request: Request) -> dict:
    """OpenAI model list, scoped to the calling application: exactly the ids it
    may send as `model` on /v1/chat/completions. App-token authenticated and
    fail closed, like inference. `created` is 0: onboarding time is not part of
    the OpenAI contract clients rely on. Each entry also carries `max_model_len`
    (vLLM's own field name, the one clients already read) when the model's real
    context window is known (B50) -- omitted entirely, never null or 0, when
    unknown."""
    auth = await _authenticate(request)
    if auth is None:
        raise ApiError(401, "invalid or missing API token", code=CODE_INVALID_API_KEY)
    tenant, app_policy, _, scope = auth
    registry = request.app.state.registry
    await registry.ensure_loaded(request.app.state.db)
    models = requestable_models(request.app.state.settings, registry, tenant, app_policy)
    by_name = {c.name: c for c in models}
    # This app's own aliases, each listed only when its target is in the
    # feasible set above -- so a listed alias is never rejected for policy,
    # exactly like a listed slug. `alias_of` is an extra field OpenAI clients
    # ignore; it names what the alias resolves to now. An alias wins over a
    # same-named slug at request time, so it does here too: one entry per id.
    aliases = [(alias, by_name[slug]) for alias, slug in app_policy.model_aliases or ()
               if slug in by_name
               and (scope.allowed_aliases is None or alias in scope.allowed_aliases)]
    # (an allowed alias no longer in the policy is simply absent from the list)
    alias_names = {alias for alias, _ in aliases}
    data = [_model_entry(c.name, c, c.provider) for c in models
            if c.name not in alias_names and scope.allowed_aliases is None]
    for alias, target in aliases:
        entry = _model_entry(alias, target, "alias")
        entry["alias_of"] = target.name
        data.append(entry)
    return {"object": "list", "data": data}


@router.get("/v1/token")
async def token_self(request: Request) -> dict:
    """B154: the calling token's own identity and B82 lifetime spend, for a
    client that holds only its `rf_live_…` token (no admin session) and needs
    to stop before the cap refuses a request mid-task.

    Authenticated exactly like /v1/chat/completions (`_authenticate`: same
    revocation, expiry, session-binding and disabled-application rules, fail
    closed) and every failure is the same 401 envelope. It is NOT a model
    request: no policy gate (there is no content), no admission ticket, no
    rate-limit charge, no usage or routing_outcomes row, no credential
    reservation. It describes the calling token only: never another token,
    never the secret or its hash, never another application's data. B155:
    each 200 writes one content-free `token_self_reads` row (best effort).

    Spend comes from the same ledger read the admin view uses
    (`CredentialLedger.spend`): `spent_usd` is settled spend plus lapsed
    reservations, `reserved_usd` the live in-flight reservations. An uncapped
    token never touches the ledger and reports nulls for the cap and the
    remainder (`spent_usd`/`reserved_usd` 0: B82 only meters capped tokens).
    A ledger error is a 503 (fail closed: never a guessed remainder).

    A service credential (`rf_svc_…`) is not an inference token: it gets 403
    `service_credential_not_a_token`, with nothing about it echoed back.

    Known behaviour: an uncapped token reports `spent_usd` 0.0 (not metered,
    not "nothing spent"); the call is not throttled; every call reads the DB
    and, through `_authenticate`, stamps `last_used_at`."""
    auth = await _authenticate(request)
    if auth is None:
        if await _is_service_credential(request):
            raise ApiError(403, "a service credential is not an API token; call this "
                           "endpoint with the application token it issued",
                           code=CODE_SERVICE_CREDENTIAL_NOT_A_TOKEN)
        _token_self_unauthorized(request, "missing" if not _bearer(request)
                                 else "not_accepted")
    tenant, _app_policy, _, scope = auth
    if scope.token_id is None:
        _token_self_unauthorized(request, "no_token_id")
    async with request.app.state.db.session() as session:
        # Read the row even on an auth-cache hit: a token revoked on another
        # replica stops reading at once (stricter than chat's cache TTL).
        token = await session.get(AppToken, scope.token_id)
        if token is None or token.application_id != tenant or token.status != "active":
            _token_self_unauthorized(request, "token_inactive")
        name = token.name
    cap = scope.max_spend_usd
    spent, reserved = 0.0, 0.0
    if cap is not None:
        try:
            spend = await request.app.state.credential_ledger.spend([scope.token_id])
        except Exception as e:
            logging.getLogger("serving.api").warning(
                "credential spend read failed for /v1/token (%s): refusing",
                type(e).__name__)
            raise ApiError(503, "the API token's spend could not be read",
                           code=CODE_ADMISSION_UNAVAILABLE,
                           headers={"Retry-After": str(UNAVAILABLE_RETRY_AFTER_S)})
        spent, reserved = spend.get(scope.token_id, (0.0, 0.0))
    remaining = None if cap is None else max(0.0, float(cap) - spent - reserved)
    # Exactly these fields. Not the token's workload or alias scope: an
    # operator label (e.g. a study arm) must not be readable by the holder.
    body = {"object": "token", "token_id": scope.token_id, "application_id": tenant,
            "name": name, "max_spend_usd": cap, "spent_usd": spent,
            "reserved_usd": reserved, "remaining_usd": remaining,
            "as_of": dt.datetime.now(dt.timezone.utc).isoformat()}
    await _record_token_self_read(request, scope.token_id, tenant)
    return body


async def _record_token_self_read(request: Request, token_id: str,
                                  application_id: str) -> None:
    """B155: one `token_self_reads` row per successful `GET /v1/token`, so a
    study can tell a read made between attempts (its runner) from one made
    during an attempt (whatever else holds the token). Best effort: any
    failure never changes the 200, and is logged with what a study needs to
    place the lost read -- `token_id`, `application_id`, the instant the row
    would have carried, a fresh `request_id` (this route has no other) and
    the error class -- but never the token value or the header text.
    Only the success path calls this; every refusal above raises first."""
    at = dt.datetime.now(dt.timezone.utc)
    try:
        async with request.app.state.db.session() as session:
            await store.record_token_self_read(
                session, token_id=token_id, application_id=application_id,
                user_agent=request.headers.get("user-agent"),
                session_header=request.headers.get("x-routeforge-session"),
                bearer=_bearer(request) or None, at=at)
            await session.commit()
    except Exception as e:
        logging.getLogger("serving.api").warning(json.dumps(
            {"event": "token_self_read_record_failed", "route": "/v1/token",
             "request_id": f"req-{uuid.uuid4().hex}", "token_id": token_id,
             "application_id": application_id, "at": at.isoformat(),
             "error": type(e).__name__}, sort_keys=True))


def _bearer(request: Request) -> str:
    return request.headers.get("authorization", "").removeprefix("Bearer ").strip()


def _token_self_unauthorized(request: Request, reason: str):
    """Log a refused `GET /v1/token` and raise chat's exact 401. The line is
    content-free: a closed-set `reason` and a fresh `request_id`, never the
    bearer or anything derived from it. Not counted in the request metric:
    this is not a model request."""
    logging.getLogger("serving.api").warning(json.dumps(
        {"event": "token_self_read_unauthorized", "request_id": f"req-{uuid.uuid4().hex}",
         "route": "/v1/token", "status": 401, "reason": reason}, sort_keys=True))
    raise ApiError(401, "invalid or missing API token", code=CODE_INVALID_API_KEY)


async def _is_service_credential(request: Request) -> bool:
    """Whether the bearer is a live service credential (B154's 403). Read
    only: the `last_used_at` stamp `resolve_service_credential` sets is never
    committed. Any error answers False (the caller's 401)."""
    raw = _bearer(request)
    if not raw.startswith("rf_svc_"):
        return False
    try:
        async with request.app.state.db.session() as session:
            cred = await store.resolve_service_credential(session, raw)
            await session.rollback()
            return cred is not None
    except Exception:
        return False


def _model_entry(model_id: str, c, owned_by: str) -> dict:
    entry = {"id": model_id, "object": "model", "created": 0, "owned_by": owned_by}
    # vLLM's field name: the one clients already read. Omitted entirely when
    # unknown -- a guessed context window overflows the request it was meant
    # to size (B50).
    if c.context_window:
        entry["max_model_len"] = c.context_window
    return entry


def _resolve_stream_mode(body: ChatRequest, app_policy: AppPolicyView, s) -> str | None:
    """None for a normal (non-stream) request -- including a `stream: true`
    request from an app whose effective mode is "not streaming". Resolves
    the app's `stream_mode` override for `stream: true`: `None`/`STREAM_MODES[0]`
    ("off", no/explicit-off per-app override) keeps today's behavior: reject
    with 400 when the deployment rejects inbound streaming
    (`server.reject_stream_requests`) -- backwards compatible for every app
    that hasn't opted into a stream mode. Normalizes "off" to None here (the
    single source of truth for "not streaming") so the dispatch in
    `chat_completions` only ever has to check `is None`, even when
    `reject_stream_requests` is False and an app explicitly set "off"."""
    if not body.stream:
        return None
    mode = app_policy.stream_mode
    if mode in (None, STREAM_MODES[0]) and s.serving.reject_stream_requests:
        raise ApiError(400, _STREAM_REJECT, code=CODE_STREAMING_NOT_SUPPORTED)
    return None if mode in (None, STREAM_MODES[0]) else mode


def _is_pinned_model_rejection(exc: BaseException) -> bool:
    """A `PipelineRejected` for a client-pinned `model` the app may not use
    (`Pipeline.run`: "requested model ..."). Every other `PipelineRejected` on
    the serving path is a step-9 verification failure. One test, shared by the
    HTTP error mapping and the outcome recorder, so they can never disagree."""
    return isinstance(exc, PipelineRejected) and str(exc).startswith("requested model")


def _error_status_detail(exc: BaseException) -> tuple[int, str, str | None] | None:
    """The (status, detail, openai_code) the HTTP path returns for a serving
    exception. One mapping, used by the plain HTTP path and by the keepalive
    stream's error frame, so the two can never drift -- including the code the
    client branches on (B49). The detail is scrubbed of live endpoint keys
    (B68) as a last line: it reaches the client and the logs."""
    mapped = _raw_error_status_detail(exc)
    if mapped is None:
        return None
    status, detail, code = mapped
    return status, scrub_secrets(detail), code


def _raw_error_status_detail(exc: BaseException) -> tuple[int, str, str | None] | None:
    # Content guard (spec 5.10): fixed messages -- never the matched text,
    # a pattern or a score.
    if isinstance(exc, ContentBlocked):
        return 400, "request blocked by content policy", CODE_CONTENT_BLOCKED
    if isinstance(exc, ContentGuardUnavailable):
        return 503, "content policy check unavailable", CODE_CONTENT_GUARD_UNAVAILABLE
    if isinstance(exc, PipelineRejected):
        message = str(exc)
        rejected_model = _is_pinned_model_rejection(exc)
        prefix = ("model request rejected: " if rejected_model
                  else "response failed verification: ")
        code = (CODE_MODEL_NOT_FOUND if rejected_model
                else CODE_RESPONSE_FAILED_VERIFICATION)
        return 422, f"{prefix}{message}", code
    if isinstance(exc, ContextWindowExceeded):
        return 400, (f"request exceeds the model's context window: {exc} -- "
                     "shorten the conversation (compact or summarise the history) "
                     "or lower max_tokens"), CODE_CONTEXT_LENGTH_EXCEEDED
    if isinstance(exc, EndpointCapacityExhausted):
        # B82: endpoint state, not policy -- a temporary overload (503).
        return (503, f"no endpoint has capacity for this request: {exc}",
                CODE_ENDPOINT_CAPACITY_EXHAUSTED)
    if isinstance(exc, NoEligibleCandidate):
        return (422, f"no model is available for this request's policy: {exc}",
                CODE_NO_ELIGIBLE_MODEL)
    if isinstance(exc, BackendUnavailable):
        return (502, f"no backend could serve this request: {exc}",
                CODE_BACKEND_UNAVAILABLE)
    if isinstance(exc, DetectorOverloaded):
        # B119: a transient capacity refusal, told apart from a broken gate.
        return (503, "policy evaluation unavailable: detector queue full, retry later",
                CODE_DETECTOR_OVERLOADED)
    if isinstance(exc, PolicyGateError):
        return 503, "policy evaluation unavailable", CODE_POLICY_UNAVAILABLE
    return None


def _error_headers(exc: BaseException) -> dict[str, str] | None:
    """Response headers a mapped serving exception carries (B82: a capacity
    refusal says when to retry)."""
    if isinstance(exc, EndpointCapacityExhausted):
        return {"Retry-After": str(CAPACITY_RETRY_AFTER_S)}
    return None


def _error_extra(exc: BaseException) -> dict | None:
    """Extra keys for the inner `error` object of a serving exception's
    envelope (P3b): a `NoEligibleCandidate` carrying a minimal conflicting
    core gets `conflicting_core` (`ConflictingCore.to_dict()`, content-free).
    Shared by the plain HTTP path and the keepalive stream's error frame, like
    `_error_status_detail`. Never raises: the core explains a rejection, it
    must never break the response that reports it.

    A `ContentBlocked` gets `content_guard`: the FIRST blocking layer's name,
    categories and rule ids (operator-declared slugs or a protocol's known
    codes, never text). `ContentGuardUnavailable` gets nothing extra."""
    if isinstance(exc, ContentBlocked):
        return _content_guard_extra(exc.record)
    core = getattr(exc, "core", None) if isinstance(exc, NoEligibleCandidate) else None
    if core is None:
        return None
    try:
        return {"conflicting_core": core.to_dict()}
    except Exception:
        logging.getLogger("serving.api").warning(
            "conflicting core serialization failed (omitted)", exc_info=True)
        return None


def _content_guard_extra(record: GuardRecord) -> dict | None:
    """`{"content_guard": {layer, categories, rule_ids}}` from the first layer
    whose outcome is `block` or `oversize`. Never raises."""
    try:
        flagged = [l for l in record.layers if l.outcome in ("block", "oversize")]
        # B133: name the layer that actually blocked (action `enforce`), not
        # an earlier monitor-only flag; v1 layers carry no action.
        layer = next((l for l in flagged if l.action == "enforce"),
                     flagged[0] if flagged else None)
        if layer is None:
            return {"content_guard": {"layer": None, "categories": [], "rule_ids": []}}
        return {"content_guard": {"layer": layer.layer,
                                  "categories": list(layer.categories),
                                  "rule_ids": list(layer.rule_ids)}}
    except Exception:
        logging.getLogger("serving.api").warning(
            "content guard extra failed (omitted)", exc_info=True)
        return None


def _safe_guard_block(record: GuardRecord | None) -> dict | None:
    """B152: `guard_block_record`, best effort -- a failure to build the
    detail must never turn a 400/503 into a 500 or lose the outcome row."""
    try:
        return guard_block_record(record)
    except Exception:
        logging.getLogger("serving.obs").warning(
            "guard_block build failed (omitted)", exc_info=True)
        return None


def _guard_record(internals: dict | None) -> GuardRecord | None:
    """The request's `GuardRecord`, if the content guard ran (spec 5.9 stashes
    it in `internals` before any raise)."""
    rec = (internals or {}).get("guard_record")
    return rec if isinstance(rec, GuardRecord) else None


def _guard_spend(internals: dict | None, *,
                 include_output: bool = False) -> float | None:
    """Guard spend already incurred by this request (spec 5.7), or None when
    no guard ran. Every failure row after the guard meters it: the judge was
    paid whether or not the request was then served.

    `include_output` (B130) adds the answer check's spend
    (`internals["output_guard_record"]`, stashed by `Pipeline` -- also by its
    `on_cancel` when the client leaves mid-check). Only the cancel path asks
    for it: an output-check 503 already carries that spend in its stashed
    `outcome_usage`, and every other failure happens before the check runs."""
    rec = _guard_record(internals)
    spend = float(rec.cost_usd) if rec is not None else None
    if include_output:
        out = (internals or {}).get("output_guard_record")
        if isinstance(out, GuardRecord):
            spend = (spend or 0.0) + float(out.cost_usd)
    return spend


def _served_usage(internals: dict | None) -> dict | None:
    """The served model's usage (B139), stashed by `Pipeline.run` the moment
    the gateway returned an answer -- `{model, prompt_tokens,
    completion_tokens, cost_usd}`, content-free -- or None when no model has
    answered yet (a refusal before step 6, a cache hit, a failed gateway)."""
    served = (internals or {}).get("served_usage")
    # The accumulator exists from the gateway call on, empty until a backend
    # call is paid: empty reads as "nothing answered yet".
    return served if isinstance(served, dict) and served.get("model") else None


def _carry_stream_estimate(internals: dict | None) -> None:
    """B146: when a live stream falls back to the buffered `run()` after its
    prompt may have been billed (the estimate exists -- B147: from dispatch,
    unless the failure proved the prompt never reached the provider), stash that
    estimate as `internals["stream_fallback_usage"]`. Both calls were made,
    so both are metered, each ONCE: `Pipeline.run` seeds its fresh
    accumulator with it (a refused/failed/cancelled row then carries it), and
    `_finalize` adds its cost to the `ok` row (which never reads that
    accumulator) and flags the row estimated. A stream whose failure proved
    the prompt was never sent (connect error, local error, 4xx/429) leaves no
    estimate and nothing is carried."""
    served = _served_usage(internals)
    if internals is not None and served is not None:
        internals["stream_fallback_usage"] = {**served, "cost_estimated": True}


def _served_cost_estimated(served: dict | None) -> bool | None:
    """B146: `True` when the served usage is RouteForge's estimate of a
    real-token stream that ended before its final usage chunk; `False` when it
    is provider-reported; None when no model answered (nothing to qualify)."""
    if not served:
        return None
    return bool(served.get("cost_estimated", False))


def _served_model_fields(request: Request, served: dict | None) -> dict:
    """The usage row's `model`/`provider`/`tier` for a served-then-unserved
    request: the served model's registry values (B139), `-` when no model
    answered or it is no longer in the pool."""
    name = str(served.get("model") or "-") if served else "-"
    cand = None
    if name != "-":
        try:
            cand = next((c for c in request.app.state.registry.effective_pool()
                         if c.name == name), None)
        except Exception:
            cand = None
    return {"model": name,
            "provider": cand.provider if cand is not None else "-",
            "tier": cand.tier if cand is not None else "-"}


def _core_record(core) -> dict | None:
    """`core.to_record()`, or None when there is no core or it cannot be
    serialized -- a broken core must never cost the outcome row itself."""
    if core is None:
        return None
    try:
        return core.to_record()
    except Exception:
        logging.getLogger("serving.obs").warning(
            "conflicting core record failed (omitted)", exc_info=True)
        return None


def _detector_timing_attributes(timing, request_id: str) -> dict | None:
    """B119 step 1: `timing.attributes()` for a trace, or None. Guarded, so a
    timing failure can never skip the export it would have been attached to."""
    if timing is None:
        return None
    try:
        return timing.attributes()
    except Exception:
        logging.getLogger("serving.obs").warning(
            "detector timing snapshot failed request=%s", request_id, exc_info=True)
        return None


def _log_detector_timing(timing, request_id: str, outcome: str) -> None:
    """B119 step 1: one structured line per request that did detector work,
    with the request's FINAL detector timings -- on success including the
    export and console-display hops, which run after the trace's
    `sp.detector_*` attributes were set. Also written for cancelled, failed
    and rejected requests (`outcome`), so a long queue wait that ended in a
    client timeout is not lost. Content-free: counts, rounded ms, fixed hop
    labels, an outcome enum."""
    if timing is None or timing.empty:
        return
    try:
        attrs = timing.attributes()
        record = {"event": "detector_timing", "request_id": request_id,
                  "outcome": outcome,
                  **{k.removeprefix("sp."): v for k, v in attrs.items()}}
        record["detector_by_hop"] = json.loads(record["detector_by_hop"])
        logging.getLogger("serving.api").info(json.dumps(record, sort_keys=True))
    except Exception:
        logging.getLogger("serving.api").warning(
            "detector_timing log line failed request=%s", request_id, exc_info=True)


def _log_no_eligible(exc: BaseException, request_id: str) -> None:
    """The structured log line for a `no_eligible` request (P3b). No Langfuse
    trace is exported for a request that fails before a response exists
    (`export_trace` runs only in `_finalize`), so this JSON line -- keyed on
    `request_id` -- is where the conflicting core reaches the logs. It carries
    `ConflictingCore.to_record()` only (no label, no hints): content-free."""
    if not isinstance(exc, NoEligibleCandidate):
        return
    core = getattr(exc, "core", None)
    try:
        record = _core_record(core)
        logging.getLogger("serving.api").info(json.dumps(
            {"event": "no_eligible_model", "request_id": request_id,
             "conflicting_core": record}, sort_keys=True))
    except Exception:
        logging.getLogger("serving.api").warning(
            "no_eligible log line failed request=%s", request_id, exc_info=True)


def _log_dropped_parts(request_id: str, shape: dict) -> None:
    """One WARNING line when flattening discarded content parts (B123): a
    message sent as images/files/unknown parts reaches the gate and the model
    without them, so the loss must be visible. Counts by closed-set type
    only -- never a part's text or its client-supplied type string."""
    dropped = shape.get("dropped_parts")
    if not dropped:
        return
    logging.getLogger("serving.api").warning(json.dumps(
        {"event": "content_parts_dropped", "request_id": request_id,
         "dropped_parts": dropped, "empty_messages": shape.get("empty_messages", 0)},
        sort_keys=True))


class ClientDisconnected(Exception):
    """The client went away before a complete answer was ready."""


async def _wait_or_cancel_on_shutdown(task: "asyncio.Task", timeout: float):
    """`asyncio.wait` for `task`, but if THIS coroutine itself is cancelled
    before the wait completes (e.g. the request handler is torn down on
    server shutdown, not a client disconnect), cancel `task` too instead of
    re-raising and leaving it orphaned -- still running, unawaited, with no
    caller left to record or await its outcome. Re-raises either way; the
    caller's own cleanup (or lack of one, on shutdown) is unaffected."""
    try:
        return await asyncio.wait({task}, timeout=timeout)
    except asyncio.CancelledError:
        if not task.done():
            task.cancel()
        raise


async def _await_unless_disconnected(task: "asyncio.Task", is_disconnected,
                                     poll_s: float):
    """Await `task`, polling the client connection every `poll_s`. A client that
    disconnected gets its backend work cancelled; cancelling the task closes the
    in-flight model call, which OpenAI-compatible servers treat as an abort.
    Only for paths that wait for a complete answer; real token streaming keeps
    its drain-on-disconnect accounting."""
    while True:
        done, _ = await _wait_or_cancel_on_shutdown(task, poll_s)
        if done:
            return task.result()
        if await is_disconnected():
            task.cancel()
            try:
                await task
            except (asyncio.CancelledError, Exception):
                # Swallow whatever `task` raises here -- its own cancellation,
                # or a real pipeline exception that happened to land while we
                # were awaiting `is_disconnected()`. Either way the client is
                # already gone, so no status is ever read for this request.
                pass
            raise ClientDisconnected()


def _export_failure_trace(*, status: str, tenant: str, request_id: str,
                          started: float, attempts: tuple[str, ...],
                          app_langfuse: object | None, session_id: str | None,
                          started_ns: int | None,
                          request_shape: dict | None = None,
                          backend_error_kinds: tuple[str, ...] = (),
                          session_forwarded: bool = False,
                          guard: GuardRecord | None = None,
                          output_guard: GuardRecord | None = None) -> None:
    """The minimal, content-free Langfuse trace for a `cancelled`, `error`,
    `content_blocked` or `content_guard_unavailable` request (B78, content
    guard spec 5.10), carrying the request's detector timings (B119), plus the
    `detector_timing` log line with the same `outcome`. Best effort:
    swallowed, never changes the response. `backend_error_kinds` (B117) is
    the closed-enum kind of each failed attempt; `guard` the request's
    `GuardRecord`, when one ran; `output_guard` the output check's record
    (B130), passed only when the output check is what failed."""
    timing = current_timing()
    try:
        export_failure_trace(
            request_id=request_id, application_id=tenant, status=status,
            latency_ms=(time.monotonic() - started) * 1000,
            attempts=tuple(attempts), app_langfuse=app_langfuse,
            session_id=session_id, started_ns=started_ns,
            request_shape=request_shape,
            backend_error_kinds=backend_error_kinds,
            session_forwarded=session_forwarded,
            detector_timing=_detector_timing_attributes(timing, request_id),
            guard=guard,
            **({"output_guard": output_guard} if output_guard is not None else {}))
    except Exception:
        logging.getLogger("serving.obs").warning(
            "failure trace failed request=%s", request_id, exc_info=True)
    _log_detector_timing(timing, request_id, outcome=status)


async def _record_cancelled(request: Request, *, tenant: str, request_id: str,
                            started: float, s=None, internals: dict | None = None,
                            attempts: tuple[str, ...] = (),
                            workload: str | None = None,
                            workload_source: str = "none",
                            outcome_session: str | None = None,
                            requested_alias: str | None = None,
                            app_langfuse: object | None = None,
                            session_id: str | None = None,
                            started_ns: int | None = None) -> None:
    """Meter a request the client abandoned. Distinct from `ok` so dashboards
    and budgets don't count work nobody received as served. Also writes the
    request's `cancelled` routing outcome and a minimal failure trace (B78), so
    outcome exports and Langfuse see the denominator."""
    metrics.observe_request("-", "cancelled")
    if not attempts and internals:
        # The gateway call was in flight when the client left, so no exception
        # carried the attempted models; the pipeline's attempt log did.
        attempts = tuple(internals.get("attempted") or ())
    logging.getLogger("serving.api").info(
        "client disconnected; cancelled %s after %.1fs", request_id,
        time.monotonic() - started)
    guard_spend = _guard_spend(internals, include_output=True)
    # B139: a client that left after the model answered (during step 9 or the
    # output check) still cost the model call -- meter it on this row.
    served = _served_usage(internals)
    model_cost = float(served.get("cost_usd") or 0.0) if served else 0.0
    p_tok = int(served.get("prompt_tokens") or 0) if served else 0
    c_tok = int(served.get("completion_tokens") or 0) if served else 0
    try:
        async with request.app.state.db.session() as session:
            await store.record_usage(
                session, application_id=tenant, request_id=request_id,
                **_served_model_fields(request, served), prompt_tokens=p_tok,
                completion_tokens=c_tok, total_tokens=p_tok + c_tok,
                cost_usd=model_cost + (guard_spend or 0.0),
                baseline_usd=0.0,
                compression_saved_usd=0.0, routing_saved_usd=0.0,
                prompt_cache_saved_usd=0.0, semantic_cache_saved_usd=0.0,
                guard_cost_usd=guard_spend,
                latency_ms=(time.monotonic() - started) * 1000,
                sensitivity="-", onprem_only=False, status="cancelled",
                cost_estimated=_served_cost_estimated(served))
            await session.commit()
    except Exception:
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception(
            "cancelled-usage record failed (swallowed)")
    await _record_failure_outcome(
        request, "cancelled", tenant=tenant, request_id=request_id,
        started=started, s=s, internals=internals, attempts=attempts,
        workload=workload, workload_source=workload_source,
        outcome_session=outcome_session,
        requested_alias=requested_alias)
    _export_failure_trace(
        status="cancelled", tenant=tenant, request_id=request_id, started=started,
        attempts=attempts, app_langfuse=app_langfuse, session_id=session_id,
        started_ns=started_ns, request_shape=(internals or {}).get("request_shape"),
        guard=_guard_record(internals))


async def _record_failed(request: Request, *, tenant: str, request_id: str,
                         started: float, model: str,
                         ctx: ExecutionPolicyContext | None = None,
                         s=None, internals: dict | None = None,
                         attempts: tuple[str, ...] = (),
                         routing_trace: list[dict] | None = None,
                         no_failover: bool = False,
                         workload: str | None = None,
                         workload_source: str = "none",
                         outcome_session: str | None = None,
                         requested_alias: str | None = None,
                         app_langfuse: object | None = None,
                         session_id: str | None = None,
                         started_ns: int | None = None) -> None:
    """Meter a request that failed on the BACKEND (spec §4, B38): one usage row
    with `status="error"`, so an outage shows up in the console instead of
    vanishing from every usage figure.

    Written for exactly two cases: a request that ends in `BackendUnavailable`
    (the non-streamed 502, and the keepalive stream's error frame), and a real
    token stream whose backend raised before or during the stream. Nothing
    else earns one: a context-window overflow is the client's request (400),
    `NoEligibleCandidate` and policy rejections are policy outcomes, and a
    client disconnect is already metered `cancelled`.

    `model` is the last candidate attempted (or the streamed candidate); its
    tier/provider come from the registry -- unless a backend call was paid
    before the failure, when the row names that paid model instead (B139). Tokens and cost are zero --
    nothing was served -- except for what the request already paid: content
    guard spend (spec 5.7, in `guard_cost_usd` too) and, since B139, any
    backend call that returned before the failure (a paid answer whose
    escalation then exhausted failover), from `internals["served_usage"]`.
    `cost_usd` is their sum; the budget and the aggregates count it. `metrics` is untouched:
    the caller's existing `observe_request` already counted the failure.

    It also writes the request's `backend_failed` routing outcome (P2b-2),
    naming `attempts` -- the candidates the gateway tried, in order -- and,
    from `routing_trace`, the routing decision behind them (B70 item 2);
    `no_failover` marks a feasible set of one (B70 item 1)."""
    guard_spend = _guard_spend(internals)
    # B139 (security review): a backend call that returned before the request
    # failed -- e.g. a paid answer whose escalation then exhausted failover --
    # was paid; meter it, and attribute the row to THAT model (its provider
    # and tier), so by-tier spend lands where the money went. The failed
    # candidates stay named on the `backend_failed` outcome row's attempts.
    served = _served_usage(internals)
    model_cost = float(served.get("cost_usd") or 0.0) if served else 0.0
    p_tok = int(served.get("prompt_tokens") or 0) if served else 0
    c_tok = int(served.get("completion_tokens") or 0) if served else 0
    try:
        if served is not None:
            model_fields = _served_model_fields(request, served)
        else:
            cand = next((c for c in request.app.state.registry.effective_pool()
                         if c.name == model), None)
            model_fields = {"model": model,
                            "provider": cand.provider if cand is not None else "-",
                            "tier": cand.tier if cand is not None else "-"}
        async with request.app.state.db.session() as session:
            await store.record_usage(
                session, application_id=tenant, request_id=request_id,
                **model_fields,
                prompt_tokens=p_tok, completion_tokens=c_tok,
                total_tokens=p_tok + c_tok,
                cost_usd=model_cost + (guard_spend or 0.0), baseline_usd=0.0,
                compression_saved_usd=0.0, routing_saved_usd=0.0,
                prompt_cache_saved_usd=0.0, semantic_cache_saved_usd=0.0,
                guard_cost_usd=guard_spend,
                latency_ms=(time.monotonic() - started) * 1000,
                sensitivity=ctx.sensitivity if ctx is not None else "-",
                onprem_only=bool(ctx.onprem_only) if ctx is not None else False,
                status="error",
                cost_estimated=_served_cost_estimated(served))
            await session.commit()
    except Exception:
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception(
            "error-usage record failed (swallowed)")
    await _record_failure_outcome(
        request, "backend_failed", tenant=tenant, request_id=request_id,
        started=started, s=s, internals=internals, attempts=attempts,
        routing_trace=routing_trace, no_failover=no_failover,
        workload=workload, workload_source=workload_source,
        outcome_session=outcome_session,
        requested_alias=requested_alias)
    try:
        kinds = tuple(e["kind"] for e in outcome_backend_errors(
            routing_trace or (internals or {}).get("routing_trace") or []) or ())
    except Exception:
        kinds = ()
    try:   # B140: did any failed on-prem attempt carry the client session?
        forwarded = any(isinstance(r, dict) and r.get("session_forwarded")
                        for r in (routing_trace
                                  or (internals or {}).get("routing_trace") or []))
    except Exception:
        forwarded = False
    _export_failure_trace(
        status="error", tenant=tenant, request_id=request_id, started=started,
        attempts=attempts, app_langfuse=app_langfuse, session_id=session_id,
        started_ns=started_ns, backend_error_kinds=kinds,
        session_forwarded=forwarded,
        request_shape=(internals or {}).get("request_shape"),
        guard=_guard_record(internals))


#: B82: the request's settlement box; a swallowed usage-row write marks it,
#: so a capped credential's settlement knows a missing row means a failed
#: write (keep the guard part), not a request that metered nothing.
_USAGE_WRITE_BOX: ContextVar[dict | None] = ContextVar("usage_write_box", default=None)


def _mark_usage_write_failed() -> None:
    box = _USAGE_WRITE_BOX.get()
    if box is not None:
        box["usage_write_failed"] = True


async def _record_guard_spend_usage(request: Request, *, tenant: str,
                                    request_id: str, started: float,
                                    internals: dict | None, status: str,
                                    reason: str | None = None) -> None:
    """The usage row for a request that ended without being served, on a path
    that writes no usage row of its own (a pinned-model refusal,
    `no_eligible`, `context_overflow`, `verify_failed`, an unmapped 500), when
    it had already spent money:

    - content guard spend (spec 5.7) -- counted toward the usage row and the
      daily budget;
    - the model's cost when a model had already answered (B139: a
      `verify_failed` refusal, or a 500 after the answer) -- the row then
      names the served model and carries its tokens.

    `cost_usd` is the sum of both, `guard_cost_usd` the guard's share, so
    `day_spend_usd` (which sums `cost_usd`) counts each once. `reason` is the
    B135 enum value for a `rejected` row (`_usage_reject_reason`). Nothing at all
    when neither happened, so a request refused before any spend writes no
    row, as before. Best effort; never raises."""
    spend = _guard_spend(internals)
    served = _served_usage(internals)
    if not spend and served is None:
        return
    model_cost = float(served.get("cost_usd") or 0.0) if served else 0.0
    p_tok = int(served.get("prompt_tokens") or 0) if served else 0
    c_tok = int(served.get("completion_tokens") or 0) if served else 0
    outcome_ctx = (internals or {}).get("outcome_ctx") or {}
    try:
        async with request.app.state.db.session() as session:
            await store.record_usage(
                session, application_id=tenant, request_id=request_id,
                **_served_model_fields(request, served), prompt_tokens=p_tok,
                completion_tokens=c_tok, total_tokens=p_tok + c_tok,
                cost_usd=model_cost + (spend or 0.0),
                guard_cost_usd=spend, baseline_usd=0.0,
                compression_saved_usd=0.0, routing_saved_usd=0.0,
                prompt_cache_saved_usd=0.0, semantic_cache_saved_usd=0.0,
                latency_ms=(time.monotonic() - started) * 1000,
                sensitivity=str(outcome_ctx.get("sensitivity") or "-"),
                onprem_only=bool(outcome_ctx.get("onprem_only", False)),
                status=status, reason=reason if status == "rejected" else None,
                cost_estimated=_served_cost_estimated(served))
            await session.commit()
    except Exception:
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception(
            "guard-spend usage record failed (swallowed)")


def _failed_model(exc: BaseException) -> str:
    """The model an `error` row names for a `BackendUnavailable`: the last
    candidate the gateway attempted, or "-" when it recorded none."""
    attempted = getattr(exc, "attempted_models", ())
    return attempted[-1] if attempted else "-"


async def _record_outcome(request: Request, row: dict) -> None:
    """Write one `routing_outcomes` row (P2b-2) in its own session. Best
    effort, like every other record on the serving path: a failed write is
    logged and swallowed, so it can never fail or alter the response, and it
    never touches the usage row. It is inline, like the usage row, so it does
    add one DB commit to the request. `outcomes.enabled: false` writes
    nothing."""
    if not request.app.state.settings.serving.outcomes.enabled:
        return
    try:
        async with request.app.state.db.session() as session:
            await store.write_outcome(session, row)
            await session.commit()
    except Exception:
        logging.getLogger("serving.obs").warning(
            "outcome record failed request=%s", row.get("request_id"), exc_info=True)


async def _record_usage_and_outcome(request: Request, usage: dict | None,
                                    outcome: dict | None) -> None:
    """Write a served request's usage row and routing outcome in ONE session
    and ONE commit (B86). Usage is the durable meter, so a failure never
    trades it away: if writing the pair fails before the commit (nothing has
    been committed), each row is written again on its own, exactly as before
    B86 -- a bad outcome row cannot cost the usage row, nor the reverse. If
    the commit itself fails (its outcome is unknown), that is logged as a
    usage failure, as before, and only the outcome is retried (its primary key
    is the request id, so a retry cannot duplicate it). Never raises."""
    if usage is None and outcome is None:
        return
    log = logging.getLogger("serving.obs")
    commit_attempted = False
    split = False
    try:
        async with request.app.state.db.session() as session:
            try:
                if usage is not None:
                    await store.record_usage(session, **usage)
                if outcome is not None:
                    await store.write_outcome(session, outcome)
                await session.flush()
            except Exception:
                log.warning("combined usage/outcome write failed request=%s; "
                            "writing each on its own", (usage or outcome).get("request_id"),
                            exc_info=True)
                split = True   # closing the session rolls the pair back
            else:
                commit_attempted = True
                await session.commit()
    except Exception:  # metering must never break serving
        if commit_attempted:
            # The commit's outcome is unknown: never rewrite the usage row (a
            # duplicate meter), retry only the outcome (its key is the request id).
            _mark_usage_write_failed()
            log.exception("usage record failed (swallowed)")
            if outcome is not None:
                await _record_outcome(request, outcome)
            return
        # Nothing was committed (the session failed to open, or the rollback
        # after a failed flush raised): write each row on its own.
        log.warning("usage/outcome session failed before commit; writing each on "
                    "its own", exc_info=True)
        split = True
    if split:
        if usage is not None:
            await _record_usage(request, usage)
        if outcome is not None:
            await _record_outcome(request, outcome)


async def _record_usage(request: Request, usage: dict) -> None:
    """One usage row in its own session (the fallback of
    `_record_usage_and_outcome`). Logged and swallowed on failure."""
    try:
        async with request.app.state.db.session() as session:
            await store.record_usage(session, **usage)
            await session.commit()
    except Exception:  # usage metering must never break serving
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception("usage record failed (swallowed)")


def _registry_version(request: Request) -> str | None:
    """The live `ModelRegistry.registry_version()`, or None if it cannot be
    read. A failure row needs it (no response carries it), and reading it
    must never break the error path it is recorded from."""
    try:
        return request.app.state.registry.registry_version()
    except Exception:
        return None


def _outcome_failure_status(exc: BaseException) -> str | None:
    """The routing-outcome status for a serving exception that is NOT a
    backend failure (`_record_failed` writes those), or None when the
    exception is not a routing outcome at all: a pinned-model rejection, a
    policy-gate error, anything unmapped."""
    if isinstance(exc, ContentBlocked):
        return "content_blocked"
    if isinstance(exc, ContentGuardUnavailable):
        return "content_guard_unavailable"
    if isinstance(exc, ContextWindowExceeded):
        return "context_overflow"
    if isinstance(exc, EndpointCapacityExhausted):
        return "at_capacity"
    if isinstance(exc, NoEligibleCandidate):
        return "no_eligible"
    if isinstance(exc, PipelineRejected) and not _is_pinned_model_rejection(exc):
        return "verify_failed"
    return None


def _usage_reject_reason(exc: BaseException) -> str | None:
    """The `reason` (B135, `USAGE_REASONS`) of the `rejected` usage row a
    serving exception writes: the routing-outcome status for the exits that
    have one, `pinned_model` for a pinned-model refusal, else None (a
    policy-gate error, anything unmapped). Derived from the exception's type
    plus, for `PipelineRejected`, the fixed prefix `_is_pinned_model_rejection`
    tests to tell a pinned-model refusal from a verification failure. The
    message itself is never stored: only the enum value is."""
    if _is_pinned_model_rejection(exc):
        return "pinned_model"
    return _outcome_failure_status(exc)


async def _record_failure_outcome(request: Request, status: str, *, tenant: str,
                                  request_id: str, started: float, s=None,
                                  internals: dict | None = None,
                                  attempts: tuple[str, ...] = (),
                                  rejected: tuple = (),
                                  core=None,
                                  routing_trace: list[dict] | None = None,
                                  no_failover: bool = False,
                                  workload: str | None = None,
                                  workload_source: str = "none",
                                  outcome_session: str | None = None,
                                  requested_alias: str | None = None,
                                  guard_block: dict | None = None) -> None:
    """Build and write a failed request's outcome row. Content-free: the
    gate's `outcome_ctx` (ids, enums, entity TYPES), the candidate names
    tried, and the `{name, code}` of each policy rejection -- never the
    exception's message. A `verify_failed` row is attributed from the
    reason-free trace `Pipeline.run` stashed in `internals["outcome_trace"]`
    before refusing the response (a model was served; step 9 refused it).
    `core` is a `no_eligible` request's `ConflictingCore` (P3b), stored in
    its content-free `to_record()` shape. `routing_trace` is the
    reason-free decision trace of a request that reached the router before
    failing (B70 item 2): the gateway's exception carries it on the buffered
    path, and a streamed `backend_failed` row falls back to the one
    `Pipeline.run_stream` stashed in `internals["routing_trace"]`."""
    try:
        s = s if s is not None else request.app.state.settings
        internals = internals or {}
        served: dict = {}
        # B130: an output-check 503 was served then refused, like
        # `verify_failed`: the same stash attributes it (model + output
        # check spend; the input guard's is added below).
        if (status == "verify_failed"
                or (status == "content_guard_unavailable"
                    and internals.get("output_guard_record") is not None)) \
                and internals.get("outcome_trace") is not None:
            served = {"trace": internals["outcome_trace"],
                      **(internals.get("outcome_usage") or {})}
        if routing_trace is None and status == "backend_failed":
            routing_trace = internals.get("routing_trace")
        row = build_failure_outcome(
            status=status, request_id=request_id, application_id=tenant,
            outcome_ctx=internals.get("outcome_ctx") or {},
            routing_policy_version=s.routing_policy_version,
            endpoint_registry_version=_registry_version(request),
            workload=workload, workload_source=workload_source,
            outcome_session=outcome_session,
            requested_alias=requested_alias,
            request_shape=internals.get("request_shape"),
            request_started_at=internals.get("request_started_at"),
            attempts=tuple(attempts), rejected=tuple(rejected),
            latency_ms=(time.monotonic() - started) * 1000,
            conflicting_core=_core_record(core),
            routing_trace=routing_trace, no_failover=no_failover,
            guard_block=guard_block, **served)
        # Content guard spend (spec 5.7) is part of what the request cost,
        # on every failure row after the guard ran -- a served-then-refused
        # `verify_failed` adds it to the model cost, a refusal is only it.
        guard_spend = _guard_spend(internals,
                                   include_output=(status == "cancelled"))
        if guard_spend:
            row["cost_usd"] = float(row.get("cost_usd") or 0.0) + guard_spend
        # B134: the guard share of `cost_usd`, so the simulator can separate
        # it; 0.0 (known) when no guard ran, as on an `ok` row.
        # An output-check 503's cost already carries the output check's spend
        # (in the stashed served usage), so only the guard share adds it.
        out_rec = internals.get("output_guard_record")
        extra_out = (float(out_rec.cost_usd)
                     if status == "content_guard_unavailable"
                     and isinstance(out_rec, GuardRecord) else 0.0)
        row["guard_cost_usd"] = float(guard_spend or 0.0) + extra_out
    except Exception:
        logging.getLogger("serving.obs").warning(
            "outcome record failed request=%s", request_id, exc_info=True)
        return
    await _record_outcome(request, row)


async def _record_exception_outcome(request: Request, exc: BaseException, *,
                                    tenant: str, request_id: str, started: float,
                                    s, internals: dict | None,
                                    workload: str | None,
                                    workload_source: str,
                                    outcome_session: str | None = None,
                                    requested_alias: str | None = None,
                                    app_langfuse: object | None = None,
                                    session_id: str | None = None,
                                    started_ns: int | None = None) -> None:
    """The outcome row for a mapped serving exception, shared by the plain
    HTTP path and the keepalive stream's error frame. A `BackendUnavailable`
    goes through `_record_failed` (usage row + outcome); a content guard
    refusal through `_record_guard_rejection` (usage row, outcome, failure
    trace, decision bus); the other routing outcomes in
    `_outcome_failure_status` get an outcome row only; anything else gets
    nothing."""
    if isinstance(exc, (ContentBlocked, ContentGuardUnavailable)):
        await _record_guard_rejection(
            request, exc, tenant=tenant, request_id=request_id, started=started,
            s=s, internals=internals, workload=workload,
            workload_source=workload_source, outcome_session=outcome_session,
            requested_alias=requested_alias, app_langfuse=app_langfuse,
            session_id=session_id, started_ns=started_ns)
        return
    if isinstance(exc, BackendUnavailable):
        await _record_failed(request, tenant=tenant, request_id=request_id,
                             started=started, model=_failed_model(exc), s=s,
                             internals=internals,
                             attempts=tuple(getattr(exc, "attempted_models", ())),
                             routing_trace=getattr(exc, "routing_trace", None),
                             no_failover=bool(getattr(exc, "no_failover", False)),
                             workload=workload, workload_source=workload_source,
                             outcome_session=outcome_session,
                             requested_alias=requested_alias,
                             app_langfuse=app_langfuse, session_id=session_id,
                             started_ns=started_ns)
        return
    status = _outcome_failure_status(exc)
    # B119: a rejected request's detector timings (BackendUnavailable logs its
    # own via `_record_failed` -> `_export_failure_trace` above).
    # An unmapped exception is a 500 to the client (e.g. the keepalive stream
    # path), not a policy rejection -- label it `error` like the plain path.
    label = status or ("rejected" if _error_status_detail(exc) is not None else "error")
    _log_detector_timing(current_timing(), request_id, outcome=label)
    # None of these exits writes a usage row of its own; guard spend the
    # request already paid still needs one (spec 5.7). Only when spend > 0.
    await _record_guard_spend_usage(
        request, tenant=tenant, request_id=request_id, started=started,
        internals=internals, status="error" if label == "error" else "rejected",
        reason=_usage_reject_reason(exc))
    if isinstance(exc, EndpointCapacityExhausted) and not _guard_spend(
            internals or {}, include_output=False):
        # B82: an operational refusal is always metered (like `rate_limited`),
        # so it shows on the dashboard even with no guard spend to record.
        await _record_rate_limited(request, tenant, request_id, reason="at_capacity")
    if status is None:
        return
    await _record_failure_outcome(
        request, status, tenant=tenant, request_id=request_id, started=started,
        s=s, internals=internals,
        # A `ContextWindowExceeded` from the gateway names the models it tried,
        # like `BackendUnavailable`; the others carry none.
        attempts=tuple(getattr(exc, "attempted_models", ())),
        # ... and the routing decisions behind them (B70 item 2).
        routing_trace=getattr(exc, "routing_trace", None),
        # `NoEligibleCandidate.rejected` is `(name, code)` tuples; the builder
        # takes `{name, code}` mappings (the router trace's shape).
        rejected=tuple({"name": name, "code": code}
                       for name, code in getattr(exc, "rejected", ())),
        # P3b: a `NoEligibleCandidate`'s minimal conflicting core (None for
        # every other exception, and for a router whose core failed).
        core=getattr(exc, "core", None) if isinstance(exc, NoEligibleCandidate) else None,
        workload=workload, workload_source=workload_source,
        outcome_session=outcome_session,
        requested_alias=requested_alias)


async def _record_guard_rejection(request: Request,
                                  exc: ContentBlocked | ContentGuardUnavailable, *,
                                  tenant: str, request_id: str, started: float, s,
                                  internals: dict | None, workload: str | None,
                                  workload_source: str,
                                  outcome_session: str | None = None,
                                  requested_alias: str | None = None,
                                  app_langfuse: object | None = None,
                                  session_id: str | None = None,
                                  started_ns: int | None = None) -> None:
    """Meter, record, trace and publish a request the content guard refused
    (spec 5.7, 5.10). Content-free throughout: the `GuardRecord` carries
    layer names, operator-declared categories and rule ids, reason codes and
    numbers -- never text.

    - Usage row: status `rejected`, `cost_usd == guard_cost_usd ==` the
      guard's spend, so a judge call that blocked is metered and counts
      toward the daily budget (`day_spend_usd`). An OUTPUT-check 503 (B130)
      was served first: its row also carries the model's tokens and cost
      (`internals["outcome_usage"]`), and `guard_cost_usd` is input + output
      guard spend.
    - Outcome row: `content_blocked` / `content_guard_unavailable`.
    - Failure trace with the four `sp.content_guard_*` attributes and the
      record as a child span (`_export_failure_trace`, which also logs the
      request's detector timings).
    - Console decision bus: one `rejected` event (`_publish_rejection`).
    Each step is best effort and independent of the others."""
    status = _outcome_failure_status(exc) or "content_blocked"
    record = exc.record if isinstance(getattr(exc, "record", None), GuardRecord) \
        else _guard_record(internals)
    spend = float(record.cost_usd) if record is not None else 0.0
    cost, prompt_tokens, completion_tokens = spend, 0, 0
    trace_guard, output_guard = record, None
    output_record = _output_guard_error(exc)
    if output_record is not None:
        # B130: the OUTPUT check failed closed after the model answered. The
        # model was paid for, so the row carries it: `outcome_usage` (model +
        # output check, stashed by `Pipeline.run`) plus the input guard's spend
        # from `guard_record` -- each counted once. The trace carries the input
        # record as the request's guard and the output record as its own step.
        input_record = _guard_record(internals)
        input_spend = float(input_record.cost_usd) if input_record is not None else 0.0
        served = (internals or {}).get("outcome_usage") or {}
        spend = input_spend + float(output_record.cost_usd)
        cost = (float(served["cost_usd"]) if served.get("cost_usd") is not None
                else float(output_record.cost_usd)) + input_spend
        prompt_tokens = int(served.get("prompt_tokens") or 0)
        completion_tokens = int(served.get("completion_tokens") or 0)
        trace_guard, output_guard = input_record, output_record
        # B139: name the model that answered, not `-`.
        model_fields = _served_model_fields(request, _served_usage(internals))
    else:
        model_fields = {"model": "-", "provider": "-", "tier": "-"}
    outcome_ctx = (internals or {}).get("outcome_ctx") or {}
    try:
        async with request.app.state.db.session() as session:
            await store.record_usage(
                session, application_id=tenant, request_id=request_id,
                **model_fields, prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens, cost_usd=cost,
                guard_cost_usd=spend, baseline_usd=0.0,
                compression_saved_usd=0.0, routing_saved_usd=0.0,
                prompt_cache_saved_usd=0.0, semantic_cache_saved_usd=0.0,
                latency_ms=(time.monotonic() - started) * 1000,
                sensitivity=str(outcome_ctx.get("sensitivity") or "-"),
                onprem_only=bool(outcome_ctx.get("onprem_only", False)),
                status="rejected", reason=status)
            await session.commit()
    except Exception:
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception(
            "guard-rejection usage record failed (swallowed)")
    await _record_failure_outcome(
        request, status, tenant=tenant, request_id=request_id, started=started,
        s=s, internals=internals, workload=workload,
        workload_source=workload_source, outcome_session=outcome_session,
        requested_alias=requested_alias,
        # B152: the record that refused (the output check's for a B130 503).
        guard_block=_safe_guard_block(output_record or record))
    _export_failure_trace(
        status=status, tenant=tenant, request_id=request_id, started=started,
        attempts=(), app_langfuse=app_langfuse, session_id=session_id,
        started_ns=started_ns, request_shape=(internals or {}).get("request_shape"),
        guard=trace_guard, output_guard=output_guard)
    await _publish_rejection(request, status=status, tenant=tenant,
                             request_id=request_id, record=record)


def _output_guard_error(exc: BaseException) -> GuardRecord | None:
    """The output check's record when `exc` is the 503 the content guard's
    OUTPUT check raised (B130: its record's step is `content_guard_output`),
    else None -- an input-guard refusal is metered exactly as before."""
    if not isinstance(exc, ContentGuardUnavailable):
        return None
    rec = getattr(exc, "record", None)
    if isinstance(rec, GuardRecord) and rec.step == "content_guard_output":
        return rec
    return None


async def _publish_rejection(request: Request, *, status: str, tenant: str,
                             request_id: str, record: GuardRecord | None) -> None:
    """One `rejected` event on the console decision stream, so an operator
    watching sees a content guard refusal live (spec 5.10). Served requests
    publish `request` + `step` events from `_finalize`; no other rejection
    is published today, so this is a new, minimal, content-free event type:
    ids, the status, and the guard's mode, verdict, layers and the first
    blocking layer's categories / rule ids. In-process only (no cross-replica
    NOTIFY: that rides the snapshot writer, and a refusal writes no
    snapshot). Best effort: never raises."""
    try:
        guard = None
        if record is not None:
            first = (_content_guard_extra(record) or {}).get("content_guard") or {}
            guard = {"mode": record.mode, "verdict": record.verdict,
                     "layers": [l.layer for l in record.layers],
                     "would_block": bool(record.would_block),
                     "layer": first.get("layer"),
                     "categories": first.get("categories") or [],
                     "rule_ids": first.get("rule_ids") or [],
                     "cost_usd": float(record.cost_usd)}
        await request.app.state.bus.publish({
            "type": "rejected", "request_id": request_id,
            "application_id": tenant, "status": status,
            "ts": dt.datetime.now(dt.timezone.utc).isoformat(),
            "content_guard": guard})
    except Exception:
        logging.getLogger("serving.obs").exception(
            "rejection publish failed (swallowed)")


def _opt_int(v: object) -> int | None:
    """An optional metered count: None stays None (B75: unreported)."""
    return None if v is None else int(v)


def _wire_usage(usage):
    """The client-facing `usage` object: the ONE place its wire shape is set,
    for the non-stream body and the stream's terminal usage frame alike.

    B43: a known provider prompt-cache count goes out in OpenAI's nested shape,
    `prompt_tokens_details.cached_tokens` -- the shape RouteForge itself reads
    upstream. The flat `cached_prompt_tokens` is still sent beside it,
    DEPRECATED, to be removed in a later release. An unreported count (None,
    B75: unknown is not 0) emits no `prompt_tokens_details` at all rather than
    a null a strict client might reject, and the flat key keeps its pre-B75
    wire value, 0."""
    if not isinstance(usage, dict) or "cached_prompt_tokens" not in usage:
        return usage
    cached = usage["cached_prompt_tokens"]
    if cached is None:
        return {**usage, "cached_prompt_tokens": 0}
    return {**usage, "prompt_tokens_details": {"cached_tokens": int(cached)}}


def _stream_usage(body: ChatRequest, usage: object) -> dict | None:
    """The usage object for the OpenAI terminal usage frame (B53), or None
    when the client did not ask for one.

    Only `stream_options.include_usage is True` asks: without it OpenAI sends
    no usage frame, so neither do we and the stream stays byte-identical to
    before. `stream_options` is read from the request's extras and is never
    forwarded upstream (the backend always requests usage for its own
    metering, independently). The value is RouteForge's own accounting --
    `resp["usage"]`, JSON-encoded exactly as the non-stream body encodes it --
    so a client sees the same numbers whether or not it streamed. None when
    no usage exists (nothing to report is better than a guessed zero)."""
    opts = (body.model_extra or {}).get("stream_options")
    if not (isinstance(opts, dict) and opts.get("include_usage") is True):
        return None
    if usage is None:
        return None
    return jsonable_encoder(_wire_usage(usage))


def _stream_finish_reason(get_meta: Callable[[], dict], meta: dict | None,
                          body: ChatRequest, has_tool_calls: bool) -> str:
    """The client-facing `finish_reason` of a live-streamed turn: the one
    `client_finish_reason` rule fed the backend's own reason
    (`get_meta.finish_reason`, B113) and -- for B116 -- the backend-reported
    completion tokens against the client's own output cap, so a turn that used
    the whole budget reads `length` even when the backend labelled it
    `tool_calls`/`stop`. Shared by the live SSE frame and the recorded
    response so the two can never disagree."""
    usage = (meta or {}).get("usage")
    used = usage.get("completion_tokens") if isinstance(usage, dict) else None
    return client_finish_reason(
        getattr(get_meta, "finish_reason", None), has_tool_calls,
        completion_tokens=used, max_tokens=client_output_cap(body.generation_params()))


def _admission_prompt_tokens(body: ChatRequest) -> int:
    """B59: RouteForge's own count of the request as received -- message
    text, replayed tool_call arguments, message `name` / `tool_call_id`, tool
    schemas, `tool_choice`, and the serialized `response_format` / `stop`
    (B82 review: every client-controlled field sent upstream). Shared by the
    TPM charge and the credential worst case. Local arithmetic on the
    request; nothing leaves the process (rule 1)."""
    return (sum(count_tokens(m.content) for m in body.messages)
            + sum(count_tokens(json.dumps(m.tool_calls))
                  for m in body.messages if m.tool_calls)
            + sum(_serialized_tokens(m.name) for m in body.messages if m.name)
            + sum(_serialized_tokens(m.tool_call_id) for m in body.messages
                  if m.tool_call_id)
            + (count_tokens(json.dumps(body.tools)) if body.tools else 0)
            + _serialized_tokens(body.tool_choice)
            + sum(_serialized_tokens(v) for k, v in body.generation_params().items()
                  if k in _COUNTED_PARAMS))


# B82 review: client-controlled generation parameters the backend is sent and
# bills as prompt (a JSON schema, stop strings), counted serialized.
_COUNTED_PARAMS = ("response_format", "stop")


def _serialized_tokens(value) -> int:
    """Tokens of a client-supplied value as sent upstream, counted
    conservatively (B82 security review): a string at the larger of its UTF-8
    byte length and its JSON-escaped length (`\u00e9` is six characters);
    anything else as ASCII-escaped JSON (`ensure_ascii`, the default), which
    is never shorter than its UTF-8 form. 0 for nothing."""
    if value is None:
        return 0
    if isinstance(value, str):
        size = max(len(value.encode("utf-8")), len(json.dumps(value)) - 2)
        return max(1, size // 4)
    try:
        return count_tokens(json.dumps(value, default=str))
    except (TypeError, ValueError):
        return _serialized_tokens(str(value))


async def _admission_tokens(request: Request, body: ChatRequest,
                            app_policy: AppPolicyView, tenant: str) -> int:
    """The TPM charge at admission: a bounded output estimate (the client's
    own output cap, at most `ADMISSION_OUTPUT_CAP`, else 0) plus the prompt.
    Prompt, conservative: RouteForge's own count. B64
    `calibrated`: the endpoint is not chosen yet, so the largest calibrated
    estimate over every endpoint the request could reach -- the pinned (or
    aliased) one, else the known pool narrowed by the app's allowlist; any
    uncalibrated one, or a registry that is not loaded, is the own count."""
    cap = client_output_cap(body.generation_params())
    output = min(cap, ADMISSION_OUTPUT_CAP) if cap else 0
    return output + await _admission_prompt_estimate(request, body, app_policy, tenant)


async def _admission_prompt_estimate(request: Request, body: ChatRequest,
                                     app_policy: AppPolicyView, tenant: str) -> int:
    rf = _admission_prompt_tokens(body)
    if app_policy.cost_estimate_stance != "calibrated":
        return rf
    if body.model != "auto":
        slugs = [app_policy.alias_target(body.model) or body.model]
    else:
        registry = request.app.state.registry
        try:
            await registry.ensure_loaded(request.app.state.db)
        except Exception:
            return rf
        if not registry.loaded:
            return rf
        slugs = sorted(registry.known_slugs())
        if app_policy.allowed_models:
            slugs = [x for x in slugs if x in app_policy.allowed_models]
    return request.app.state.cost_calibration.admission_tokens(
        tenant, slugs, rf, app_policy.cost_estimate_stance)


async def _record_rate_limited(request: Request, tenant: str, request_id: str,
                               reason: str = "rate_limited") -> None:
    """A content-free `rejected` usage row, reason `rate_limited` (B59) or
    another admission refusal's reason (B82: `credential_cap`, `at_capacity`)."""
    try:
        async with request.app.state.db.session() as session:
            await store.record_usage(
                session, application_id=tenant, request_id=request_id,
                model="-", provider="-", tier="-", prompt_tokens=0,
                completion_tokens=0, total_tokens=0, cost_usd=0.0,
                baseline_usd=0.0, compression_saved_usd=0.0,
                routing_saved_usd=0.0, prompt_cache_saved_usd=0.0,
                semantic_cache_saved_usd=0.0, latency_ms=0.0, sensitivity="-",
                onprem_only=False, status="rejected", reason=reason)
            await session.commit()
    except Exception:
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception(
            "%s usage record failed (swallowed)", reason)


async def _admit(request: Request, body: ChatRequest, *, tenant: str,
                 app_policy: AppPolicyView, request_id: str) -> AdmissionTicket | None:
    """B59 admission: None for an app with no limit (no store access);
    otherwise a ticket, or a 429 (over a limit, with `Retry-After`) or a 503
    (the limiter store failed: fail closed, rule 5)."""
    limits = AdmissionLimits.from_view(app_policy)
    if not limits.active:
        return None
    tokens = (await _admission_tokens(request, body, app_policy, tenant)
              if limits.max_tpm is not None else 0)
    try:
        return await request.app.state.admission.admit(
            tenant, request_id, limits, tokens=tokens)
    except AdmissionRejected as e:
        metrics.observe_request("-", "rate_limited")
        metrics.observe_admission_rejected(e.limit)
        await _record_rate_limited(request, tenant, request_id)
        raise ApiError(429, e.message, code=CODE_RATE_LIMIT_EXCEEDED,
                       headers={"Retry-After": str(e.retry_after)})
    except AdmissionUnavailable as e:
        logging.getLogger("serving.admission").warning(
            "admission limiter unavailable for %s (%s): refusing (fail closed)",
            request_id, e)
        metrics.observe_request("-", "error")
        metrics.observe_admission_rejected("unavailable")
        raise ApiError(503, "admission limits could not be checked; the request "
                       "was refused rather than admitted unchecked",
                       code=CODE_ADMISSION_UNAVAILABLE,
                       headers={"Retry-After": str(UNAVAILABLE_RETRY_AFTER_S)})


def _credential_prices(request: Request, body: ChatRequest,
                       app_policy: AppPolicyView, tenant: str) -> list:
    """B82: the prices of every endpoint this request could reach -- the
    pinned (or aliased) model alone, else the registry's effective pool
    narrowed by the app's STATIC scope (allowed models/providers/tiers, the
    endpoint's own app allowlist, onprem_only -> onprem). A superset of what
    the router can choose (request-time policy only narrows further). A
    candidate with no price raises (the caller fails closed)."""
    registry = request.app.state.registry
    if body.model != "auto":
        slug = app_policy.alias_target(body.model) or body.model
        try:
            return [registry.price_for(slug)]
        except KeyError:
            pass   # an unknown pin is refused later; price the reachable pool
    pool = registry.effective_pool()
    out = []
    for c in pool:
        if app_policy.allowed_models and c.name not in app_policy.allowed_models:
            continue
        if app_policy.allowed_providers and c.provider not in app_policy.allowed_providers:
            continue
        if app_policy.allowed_tiers and c.tier not in app_policy.allowed_tiers:
            continue
        if app_policy.residency == "onprem_only" and c.provider != "onprem":
            continue
        if not registry.is_allowed_for_app(c.name, tenant):
            continue
        out.append(registry.price_for(c.name))
    return out


async def _credential_worst_case(request: Request, body: ChatRequest,
                                 app_policy: AppPolicyView, tenant: str
                                 ) -> tuple[float, float, float, float]:
    """B82: (worst case, floor, one attempt, guard part) in USD for a capped credential's request
    (design R3/R4). Worst case = N x (P x max input + O x max output) / 1e6,
    N = 1 + max_failover_attempts + max_escalations (every backend call the
    gateway can make for one request), P = the admission prompt estimate, O =
    the client's output cap else `CREDENTIAL_OUTPUT_BOUND`, prices the highest
    over `_credential_prices`. Floor = one attempt's prompt at the highest
    input price: what a call whose failure shows nothing was generated keeps.
    One attempt = P x max input + O x max output: what a call cancelled in
    flight or failed after sending keeps. Raises when the registry cannot be
    read (fail closed)."""
    registry = request.app.state.registry
    await registry.ensure_loaded(request.app.state.db)
    if not registry.loaded:
        raise RuntimeError("model registry not loaded")
    prices = _credential_prices(request, body, app_policy, tenant)
    if not prices:
        # Nothing reachable: routing refuses before any model call -- but the
        # content guard still runs first, so its worst case is still reserved
        # (at the highest configured guard price, else the highest pool price).
        guard = _credential_guard_worst_case(
            request, app_policy, body, _credential_output_tokens(body),
            fallback_price=_guard_fallback_price(request))
        return guard, 0.0, 0.0, guard
    max_in = max(float(p.input) for p in prices)
    max_out = max(float(p.output) for p in prices)
    prompt = max(await _admission_prompt_estimate(request, body, app_policy, tenant),
                 _credential_prompt_bytes(body))
    output = _credential_output_tokens(body)
    routing = request.app.state.settings.routing
    calls = 1 + int(routing.max_failover_attempts) + int(routing.max_escalations)
    if body.stream and app_policy.stream_mode in ("stream_unverified", "incremental_verify"):
        calls += 1   # a live stream that fails early falls back to `run()`
    attempt = (prompt * max_in + output * max_out) / 1e6
    guard = _credential_guard_worst_case(request, app_policy, body, output,
                                         fallback_price=max(max_in, max_out))
    return calls * attempt + guard, prompt * max_in / 1e6, attempt, guard


#: B82: what one guard call may generate (the adapters' and judge's
#: `max_tokens`), and the classifier protocols that bill nothing.
GUARD_CALL_OUTPUT_TOKENS = 64
_GUARD_REST_PROTOCOLS = frozenset({"nemoguard_jailbreak_detect", "sequence_classifier"})


def _credential_guard_worst_case(request: Request, app_policy: AppPolicyView,
                                 body: ChatRequest, output_tokens: int, *,
                                 fallback_price: float) -> float:
    """B82: the content guard's worst case for a capped credential, from the
    real call shape (`app/policy/guard/guard.py`). Per model layer that
    applies -- the classifier and the judge on the input, the classifier
    again on the output under `check_output` (output-capable protocols only):

    - input: the text the guard scans -- `scan_text` over the scanned
      messages plus the definitions pseudo-message (tools, response_format),
      built from the request as received -- cut by `scan.chunk`;
    - output: the answer is not known yet: `output_tokens` x 4 ASCII
      characters, chunked ARITHMETICALLY (never materialised: the bound is
      client-sized), each chunk with the real context tail.

    Each chunk is priced on the messages actually sent for it --
    `build_judge_messages(policy, categories, chunk, nonce)` (a fixed nonce of
    the real length), `_chat_messages(protocol, chunk)`,
    `_chat_messages_response(protocol, tail, chunk)`, so the neutralisation
    transforms count -- in UTF-8 bytes (one token per byte at most) at the
    input price, plus 64 output tokens at the output price. REST classifiers
    cost 0; 0 for an unguarded app. Read off the COMPILED policy. A guard
    model the registry cannot price is priced at `fallback_price`."""
    from app.policy.guard.adapters import (
        OUTPUT_CAPABLE_PROTOCOLS, _chat_messages, _chat_messages_response)
    from app.policy.guard.judge_prompt import build_judge_messages
    from app.policy.guard.scan import (
        chunk, request_definitions_message, scan_text,
        select_scan_messages)

    guard = compile_policy(app_policy, request.app.state.settings).protection
    cfg = guard.content_guard
    if guard.content_guard_mode == "off" or cfg is None:
        return 0.0
    serving = request.app.state.settings.serving
    max_chars = int(serving.content_guard_max_scan_chars)
    max_chunks = int(serving.content_guard_max_chunks)
    registry = request.app.state.registry

    messages = list(body.messages)
    defs = request_definitions_message(body.tools,
                                       body.generation_params().get("response_format"))
    if defs is not None:
        messages.append(defs)
    in_text = scan_text(select_scan_messages(messages, cfg.scan))
    in_chunks, _ = chunk(in_text, max_chars, max_chunks)   # bounded by the body
    last_user = next((m.content or "" for m in reversed(body.messages)
                      if m.role == "user"), "")
    tail = last_user[-(max_chars // 4):]
    nonce = "0" * 16                                 # secrets.token_hex(8)'s length

    def sent_bytes(msgs) -> int:
        return sum(_credential_text_tokens(m.content) + 4 for m in msgs)

    def priced(n_tokens: int, price_in: float, price_out: float) -> float:
        return (n_tokens * price_in + GUARD_CALL_OUTPUT_TOKENS * price_out) / 1e6

    def output_pieces() -> list[tuple[int, int]]:
        """(answer chunk size in bytes, how many) of the output check. No
        characters-per-token assumption: any output bound > 0 reserves the
        configured maximum of chunk calls, each with `max_chars` x 4 bytes of
        answer text (the most a chunk of `max_chars` characters can be in
        UTF-8). Never materialised from the client-sized bound."""
        if int(output_tokens) <= 0:
            return []
        return [(max_chars * 4, max_chunks)]

    total = 0.0
    if cfg.classifier is not None:
        gm = registry.guard_model(cfg.classifier.model)
        protocol = getattr(gm, "protocol", None)
        price = getattr(gm, "price", None)
        p_in = float(price.input) if price is not None else float(fallback_price)
        p_out = float(price.output) if price is not None else float(fallback_price)
        if gm is None:
            total += sum(priced(_credential_text_tokens(c), float(fallback_price),
                                float(fallback_price)) for c in in_chunks)
        elif protocol in _GUARD_REST_PROTOCOLS:
            pass                                    # REST classifiers bill nothing
        else:
            total += sum(priced(sent_bytes(_chat_messages(protocol, c)), p_in, p_out)
                         for c in in_chunks)
            if cfg.check_output and protocol in OUTPUT_CAPABLE_PROTOCOLS:
                for size, count in output_pieces():
                    # template + context tail as sent, plus the answer bytes
                    frame = sent_bytes(_chat_messages_response(protocol, tail, ""))
                    total += count * priced(frame + size, p_in, p_out)
    if cfg.judge is not None:
        try:
            price = registry.price_for(cfg.judge.model)
            p_in, p_out = float(price.input), float(price.output)
        except Exception:
            p_in = p_out = float(fallback_price)
        cats = cfg.judge.prompt_categories or cfg.judge.categories
        total += sum(priced(sent_bytes(build_judge_messages(cfg.judge.policy, cats, c,
                                                            nonce)), p_in, p_out)
                     for c in in_chunks)
    return total


def _failed_stream_charge(internals: dict | None) -> tuple[int, float]:
    """B82: (real-token streams that ended without their terminal chunk, the
    partial estimate they put in the meter). The estimate is the carried
    fallback estimate when the stream fell back to the buffered pipeline,
    else the stream's own accumulator. Settlement replaces it with a full
    attempt."""
    internals = internals or {}
    n = len(internals.get("failed_streams") or ())
    if not n:
        return 0, 0.0
    est = internals.get("stream_fallback_usage") or internals.get("served_usage") or {}
    return n, float(est.get("cost_usd") or 0.0)


def _credential_text_tokens(text: str | None) -> int:
    """B82: client text counted for the CREDENTIAL worst case only: its UTF-8
    byte length -- a true upper bound (a BPE token is at least one byte). The
    shared B59/B64 estimate keeps len // 4 (calibration ratios, TPM release
    reconciliation)."""
    return len((text or "").encode("utf-8"))


def _credential_json_bytes(value) -> int:
    if value is None:
        return 0
    if isinstance(value, str):
        return _credential_text_tokens(value)
    try:
        return _credential_text_tokens(json.dumps(value, ensure_ascii=False, default=str))
    except (TypeError, ValueError):
        return _credential_text_tokens(str(value))


def _credential_prompt_bytes(body: ChatRequest) -> int:
    """B82: every client text the backend is sent, in UTF-8 bytes: message
    role and content, `name`, `tool_call_id`, replayed tool calls, tool
    schemas, `tool_choice`, `response_format`, `stop` -- plus
    `CREDENTIAL_FRAMING_TOKENS` per message, per tool call and per tool
    definition."""
    params = body.generation_params()
    return (sum(_credential_text_tokens(m.role) + CREDENTIAL_FRAMING_TOKENS
                + _credential_text_tokens(m.content) + _credential_text_tokens(m.name)
                + _credential_text_tokens(m.tool_call_id)
                + _credential_json_bytes(m.tool_calls)
                + CREDENTIAL_FRAMING_TOKENS * len(m.tool_calls or ())
                for m in body.messages)
            + _credential_json_bytes(body.tools)
            + CREDENTIAL_FRAMING_TOKENS * len(body.tools or ())
            + _credential_json_bytes(body.tool_choice)
            + sum(_credential_json_bytes(params.get(k)) for k in _COUNTED_PARAMS))


#: B82: chat-template framing per message, per tool call and per tool
#: definition (role markers, separators), in tokens.
CREDENTIAL_FRAMING_TOKENS = 8


def _guard_fallback_price(request: Request) -> float:
    """B82: a conservative non-zero price for a guard call nothing else
    prices: the highest price of any guard model configured, else the
    highest price in the pool."""
    registry = request.app.state.registry
    best = 0.0
    try:
        for slug in registry.guard_slugs():
            gm = registry.guard_model(slug)
            if gm is not None and gm.price is not None:
                best = max(best, float(gm.price.input), float(gm.price.output))
    except Exception:
        pass
    if best <= 0.0:
        for cand in registry.effective_pool():
            try:
                price = registry.price_for(cand.name)
                best = max(best, float(price.input), float(price.output))
            except Exception:
                continue
    return best


def _credential_output_tokens(body: ChatRequest) -> int:
    """B82: the output bound of a capped credential's worst case: the LARGER
    of `max_tokens` and `max_completion_tokens` when both are sent (the
    reservation must cover whichever one the backend honours -- never the
    router's preference order, a parser differential), else
    `CREDENTIAL_OUTPUT_BOUND`."""
    caps = [v for v in (body.max_tokens, body.max_completion_tokens) if v]
    return max(int(v) for v in caps) if caps else CREDENTIAL_OUTPUT_BOUND


async def _reserve_credential(request: Request, body: ChatRequest, *, tenant: str,
                              app_policy: AppPolicyView, scope: TokenScope,
                              request_id: str) -> Reservation | None:
    """B82: reserve a capped credential's worst case, or refuse. None for a
    token with no cap (no store access). Over the cap: 429
    `insufficient_quota` (`x-should-retry: false` when waiting cannot help,
    else `Retry-After`). Ledger or pricing error: 503 (fail closed)."""
    if scope.max_spend_usd is None or scope.token_id is None:
        return None
    try:
        amount, floor, attempt, guard = await _credential_worst_case(
            request, body, app_policy, tenant)
        return await request.app.state.credential_ledger.reserve(
            scope.token_id, request_id, cap=float(scope.max_spend_usd),
            amount=amount, floor=floor, attempt=attempt, guard=guard)
    except CapExhausted as e:
        metrics.observe_request("-", "budget_exceeded")
        metrics.observe_admission_rejected("credential_spend")
        await _record_rate_limited(request, tenant, request_id, reason="credential_cap")
        headers = ({"x-should-retry": "false"} if e.permanent
                   else {"Retry-After": str(e.retry_after)})
        raise ApiError(429, e.message, code=CODE_INSUFFICIENT_QUOTA,
                       type=TYPE_INSUFFICIENT_QUOTA, headers=headers)
    except Exception as e:
        logging.getLogger("serving.admission").warning(
            "credential ledger unavailable for %s (%s): refusing (fail closed)",
            request_id, type(e).__name__)
        metrics.observe_request("-", "error")
        metrics.observe_admission_rejected("unavailable")
        raise ApiError(503, "the API token's spend cap could not be checked; the "
                       "request was refused rather than admitted unchecked",
                       code=CODE_ADMISSION_UNAVAILABLE,
                       headers={"Retry-After": str(UNAVAILABLE_RETRY_AFTER_S)})


class _Releases:
    """Everything a request holds past its admission, released together on
    every exit path (B59 ticket, B82 endpoint slots and credential
    reservation). Release order: endpoint slots first (capacity frees
    soonest), then the app ticket, then the reservation -- which settles from
    the usage rows, so it runs after the request has been metered."""

    def __init__(self, items: list) -> None:
        self._items = [i for i in items if i is not None]
        self.released = False

    def __bool__(self) -> bool:
        return bool(self._items)

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        for item in self._items:
            try:
                await item.release()
            except Exception:
                logging.getLogger("serving.admission").warning(
                    "admission release failed (swallowed)", exc_info=True)


class _ReleasingResponse(Response):
    """A streaming response that releases its admission ticket when the ASGI
    call returns -- stream end, client abort, a send error, or a body that
    was never iterated -- not when the body generator finishes (an unstarted
    generator never runs its `finally`)."""

    def __init__(self, inner: StreamingResponse, ticket: AdmissionTicket,
                 pending: set) -> None:
        self.__dict__.update(inner.__dict__)
        self._inner = inner
        self._ticket = ticket
        self._pending = pending

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self._inner(scope, receive, send)
        finally:
            await release_shielded(self._ticket, self._pending)


def _observe_keepalive_failure(e: BaseException,
                               request_id: str) -> tuple[int, str, str | None]:
    """The operator log and metric for a keepalive task that raised -- the
    same whether the generator reports it as an error frame or the
    settlement meters it after a failed send (B149). Returns the client
    mapping (status, detail, code) for the error frame."""
    mapped = _error_status_detail(e)
    if mapped is None:
        logging.getLogger("serving.api").error(
            "unhandled error for %s after stream opened", request_id,
            exc_info=scrubbed_exception(e))
        metrics.observe_request("-", "error")
        return (500, "internal error", CODE_INTERNAL_ERROR)
    if mapped[0] >= 500:
        logging.getLogger("serving.api").warning(
            "request %s failed with %d: %s", request_id, mapped[0], mapped[1])
    metrics.observe_request("-", "rejected")
    _log_no_eligible(e, request_id)
    return mapped


class _KeepaliveSettlement:
    """B149: meters a keepalive stream's pipeline task exactly once and
    settles it, from whichever runs first -- the body generator or the
    response's `__call__` `finally` (`_TaskBoundResponse`).

    Metering is tracked EXPLICITLY (`metered`), never inferred from
    `task.done()`: a task that finished while `http.response.start` or the
    first body send was blocked, and whose send then failed, is done but was
    never finalized -- inferring "metered" from done would leave its backend
    cost unrecorded and fail open on the spend cap. Each `meter_*` sets the
    flag BEFORE awaiting, so a cancellation mid-write cannot cause a second
    row. `settle()` then meters whatever is still unmetered by how the task
    ended: served (`_finalize`, the real cost), raised
    (`_record_exception_outcome`) or cancelled by us (`_record_cancelled`)."""

    def __init__(self, task: "asyncio.Task[dict]", *, request_id: str,
                 record_cancelled: Callable[[], Awaitable[None]],
                 record_served: Callable[[dict], Awaitable[None]],
                 record_exception: Callable[[BaseException], Awaitable[None]]) -> None:
        self.task = task
        self.request_id = request_id
        self._cancelled = record_cancelled
        self._served = record_served
        self._exception = record_exception
        self.metered = False
        self.settled = False

    def _claim(self) -> bool:
        if self.metered:
            return False
        self.metered = True
        return True

    async def _detached(self, coro: Awaitable[None]) -> None:
        """B151: run `coro` as its own task, shielded the way
        `release_shielded` runs the admission release. A native cancel of the
        caller (even a second one) raises here but leaves the task running to
        completion; `_SETTLE_WRITES` keeps it referenced, and a recorder
        failure is logged, never silently dropped."""
        task = asyncio.ensure_future(coro)
        _SETTLE_WRITES.add(task)

        def _done(t: "asyncio.Task[None]") -> None:
            _SETTLE_WRITES.discard(t)
            if not t.cancelled() and t.exception() is not None:
                logging.getLogger("serving.api").error(
                    "keepalive settlement write failed for %s", self.request_id,
                    exc_info=scrubbed_exception(t.exception()))
        task.add_done_callback(_done)
        await asyncio.shield(task)

    async def record_cancelled(self) -> None:
        if self._claim():
            await self._detached(self._cancelled())

    async def meter_served(self, resp: dict) -> None:
        if self._claim():
            await self._detached(self._served(resp))

    async def meter_exception(self, e: BaseException) -> None:
        if self._claim():
            await self._detached(self._exception(e))

    async def _retire(self, *, only_if_cancelled: bool) -> None:
        # Retrieve the outcome on every exit path, or asyncio logs "Task
        # exception was never retrieved".
        await asyncio.gather(self.task, return_exceptions=True)
        if self.metered:
            return
        if self.task.cancelled():
            await self.record_cancelled()
        elif only_if_cancelled:
            return  # finished first: `settle()` records it as served/raised
        elif self.task.exception() is not None:
            e = self.task.exception()
            _observe_keepalive_failure(e, self.request_id)
            await self.meter_exception(e)
        else:
            # Served but never delivered: the backend was paid, so the
            # row carries the real cost through the same `_finalize`.
            await self.meter_served(self.task.result())

    async def after_disconnect(self) -> None:
        """The generator's disconnect branch, after `task.cancel()`: retrieve
        the task and record `cancelled` only if it really was cancelled (B151)."""
        with anyio.CancelScope(shield=True):
            await self._detached(self._retire(only_if_cancelled=True))

    async def settle(self) -> None:
        """Meter whatever is still unmetered, once. Retrieving the cancelled
        task and writing the row are ONE detached task (B151): a second native
        cancel of the caller, even while a slow-cancelling backend call is
        still unwinding, cannot stop either. After such a cancel the caller
        returns -- and the admission slot may be released -- while the write is
        still running, so a new request can pass admission before this one's
        cost lands; the row is never lost, but the budget can lag briefly."""
        if self.settled:
            return
        self.settled = True
        if not self.task.done():
            self.task.cancel()
        # The anyio shield covers a real ASGI disconnect (Starlette's cancel
        # scope keeps re-cancelling the generator) for the common case; the
        # detached task covers a native asyncio cancel it cannot.
        with anyio.CancelScope(shield=True):
            await self._detached(self._retire(only_if_cancelled=False))


# Keeps a reference to in-flight settlement row writes (B151). Nothing awaits
# these at shutdown: a write still running when the event loop closes is lost.
# That is a far narrower window than the second-cancel one B151 closed, and it
# never blocks shutdown.
_SETTLE_WRITES: set = set()


def _keepalive_settlement(request: Request, task: "asyncio.Task[dict]", *,
                          request_id: str, body: ChatRequest, tenant: str,
                          app_policy: AppPolicyView, app_langfuse: object | None,
                          profile: AppPrivacyProfile, session_id: str | None, s,
                          started: float, internals: dict | None,
                          started_ns: int | None, workload: str | None = None,
                          workload_source: str = "none",
                          outcome_session: str | None = None,
                          requested_alias: str | None = None) -> _KeepaliveSettlement:
    """The settlement for one keepalive stream, its three recorders bound to
    the request (module globals read at call time, so test spies apply)."""
    outcome = dict(workload=workload, workload_source=workload_source,
                   outcome_session=outcome_session, requested_alias=requested_alias)
    common = dict(tenant=tenant, request_id=request_id, s=s, internals=internals,
                  started_ns=started_ns, **outcome)
    return _KeepaliveSettlement(
        task, request_id=request_id,
        record_cancelled=lambda: _record_cancelled(
            request, started=started, app_langfuse=app_langfuse,
            session_id=session_id, **common),
        record_served=lambda resp: _finalize(
            request, resp, body=body, app_policy=app_policy,
            app_langfuse=app_langfuse, profile=profile, session_id=session_id,
            **common),
        record_exception=lambda e: _record_exception_outcome(
            request, e, started=started, app_langfuse=app_langfuse,
            session_id=session_id, **common))


class _TaskBoundResponse(StreamingResponse):
    """B149: a keepalive SSE response that owns its pipeline task. When the
    ASGI call returns -- stream end, a send error on `http.response.start` or
    mid-body, a body never iterated, or the call itself cancelled -- the
    `finally` closes the body generator (running its own `finally` if it
    started; a no-op if it never did) and then settles the task. Exactly once:
    a task the generator already settled is not touched again. Runs inside
    the B59 `_ReleasingResponse` wrapper, so the admission slot is released
    only after the task has been cancelled and metered."""

    def __init__(self, inner: StreamingResponse, body: AsyncIterator[str],
                 settlement: _KeepaliveSettlement) -> None:
        self.__dict__.update(inner.__dict__)
        self._inner = inner
        self._body = body
        self._settlement = settlement

    async def __call__(self, scope, receive, send) -> None:
        try:
            await self._inner(scope, receive, send)
        finally:
            with anyio.CancelScope(shield=True):
                try:
                    await self._body.aclose()
                except Exception:
                    logging.getLogger("serving.api").warning(
                        "keepalive body close failed (swallowed)", exc_info=True)
                await self._settlement.settle()


def _release_when_sent(resp: StreamingResponse, ticket: AdmissionTicket,
                       pending: set) -> Response:
    return _ReleasingResponse(resp, ticket, pending)


@router.post("/v1/chat/completions", response_model=None)
async def chat_completions(body: ChatRequest, request: Request) -> dict | StreamingResponse:
    s = request.app.state.settings
    # The full 128-bit uuid: this id is the `routing_outcomes` primary key,
    # retained for 90 days, so a short id's collisions would lose rows and
    # misattach feedback (P2b-2 final review #2).
    request_id = f"req-{uuid.uuid4().hex}"
    started = time.monotonic()
    started_ns = time.time_ns()
    # B119 step 1: this request's detector queue/run timings. Installed here,
    # in the request's own task, BEFORE the pipeline task is created (a task
    # copies the context) and before any streaming response is returned (its
    # generator is not a context boundary: it runs in the task that iterates
    # it, which inherits this context), so every detector hop of the request
    # (stream feed/flush included) lands in the same accumulator.
    start_request_timing()
    auth = await _authenticate(request)
    if auth is None:
        # Fail closed: no valid token -> reject. Never fall through to a
        # default tenant (that was the old fail-open behavior). A stream
        # request gets the same 401: answering it with "streaming is not
        # supported" sent operators to change stream_mode when the real
        # fault was a missing or wrong key (a non-stream request already
        # returns 401, so this reveals nothing new).
        metrics.observe_request("-", "unauthorized")
        raise ApiError(401, "invalid or missing API token", code=CODE_INVALID_API_KEY)
    tenant, app_policy, app_langfuse, scope = auth
    try:
        token_workload = _enforce_token_scope(
            scope, app_policy, body, request.headers.get("x-routeforge-workload"))
    except ApiError:
        metrics.observe_request("-", "forbidden")
        raise
    # B95: the client's governance hint. Parsed (strictly) and checked against
    # the app's opt-in HERE, before quotas and before the pipeline: parsing is
    # pure and sends nothing anywhere, so rule 1's ordering is untouched, and
    # an off-grammar or unpermitted hint is refused before any work is done.
    # Never dropped, never ignored -- see app/policy/governance.py.
    try:
        governance = parse_governance(request.headers.getlist(GOVERNANCE_HEADER))
        permitted_or_raise(governance, app_policy.governance_allowed()
                           if hasattr(app_policy, "governance_allowed") else None)
    except GovernanceHintError as e:
        metrics.observe_request("-", "invalid_governance")
        raise ApiError(422, str(e), code=(
            CODE_GOVERNANCE_HINT_NOT_PERMITTED if e.code == GOVERNANCE_CODE_NOT_PERMITTED
            else CODE_INVALID_GOVERNANCE_HINT))
    # Passed to the pipeline only when a hint was accepted: a no-hint request
    # makes exactly the pipeline call it made before B95.
    gov_kw = {"governance": governance} if governance is not None else {}
    stream_mode = _resolve_stream_mode(body, app_policy, s)
    # P2b-2: the client's optional workload tag, for the routing outcome row
    # only. The header wins over `metadata.workload`; an invalid tag is
    # recorded as such and the request is served regardless. `metadata` is
    # never forwarded upstream (it is not in `FORWARDED_PARAMS`).
    workload, workload_source = parse_workload(
        request.headers.get("x-routeforge-workload"),
        (body.model_extra or {}).get("metadata"))
    if token_workload is not None:
        workload, workload_source = token_workload
    outcome_kw = {"workload": workload, "workload_source": workload_source}
    # B72: the client's optional trajectory id. Only a handle is built here;
    # whether an envelope applies is the app's compiled `trajectory_mode`,
    # decided in the pipeline. An invalid id is dropped, never guessed at.
    traj_id, traj_source = parse_trajectory_id(
        request.headers.get("x-routeforge-trajectory"))
    # No store on this process: the handle still exists, so an app whose mode
    # is not `off` fails closed in the gate instead of losing its envelope.
    trajectory = Trajectory(getattr(request.app.state, "trajectory_store", None),
                            tenant, traj_id, traj_source)

    # Per-application quotas (fail closed). Admission limits first (B59:
    # max_rpm / max_tpm / max_concurrent, shared across replicas; an app with
    # none set never touches the limiter), then -- in `_serve_admitted` -- the
    # daily spend cap (one indexed sum). Both reject with 429 and record a
    # `rejected` usage row so they show in the dashboard. The concurrency slot
    # (if any) is released on every exit path below: an exception, a returned
    # body, or -- for a streaming response -- when the ASGI send finishes,
    # whatever ended it.
    ticket = await _admit(request, body, tenant=tenant, app_policy=app_policy,
                          request_id=request_id)
    pending = request.app.state.admission_pending
    # B82: a capped credential reserves its worst case before dispatch and
    # settles to the meter on every exit path below. A token with no cap
    # never touches the ledger.
    try:
        reservation = await _reserve_credential(
            request, body, tenant=tenant, app_policy=app_policy, scope=scope,
            request_id=request_id)
    except BaseException:
        await release_shielded(ticket, pending)
        raise
    # The pipeline's `internals`, so the settlement can count backend calls
    # that failed after they may have been billed (never metered).
    meter: dict = {}
    if reservation is not None:
        reservation.failed_attempts = lambda: len(
            (meter.get("internals") or {}).get("failed_dispatches") or ())
        reservation.refused_attempts = lambda: len(
            (meter.get("internals") or {}).get("refused_dispatches") or ())
        reservation.failed_streams = lambda: _failed_stream_charge(
            meter.get("internals"))
        reservation.guard_unknown = lambda: bool(
            (meter.get("internals") or {}).get("guard_unknown"))
        reservation.guard_metered = lambda: float(
            _guard_spend(meter.get("internals")) or 0.0)
        reservation.usage_write_failed = lambda: bool(meter.get("usage_write_failed"))
        _USAGE_WRITE_BOX.set(meter)
        reservation.dispatched = lambda: bool(
            (meter.get("internals") or {}).get("attempted"))
    slots = request.app.state.endpoint_slots.request_handle(request_id)
    try:
        out = await _serve_admitted(
            body, request, s=s, request_id=request_id, started=started,
            started_ns=started_ns, tenant=tenant, app_policy=app_policy,
            app_langfuse=app_langfuse, stream_mode=stream_mode, workload=workload,
            outcome_kw=outcome_kw, trajectory=trajectory, gov_kw=gov_kw,
            meter=meter)
    except BaseException:
        await release_shielded(_Releases([slots, ticket, reservation]), pending)
        raise
    releases = _Releases([slots if slots.held else None, ticket, reservation])
    if not releases:
        return out
    if isinstance(out, StreamingResponse):
        return _release_when_sent(out, releases, pending)
    await release_shielded(releases, pending)
    return out


async def _serve_admitted(body: ChatRequest, request: Request, *, s, request_id: str,
                          started: float, started_ns: int, tenant: str,
                          app_policy: AppPolicyView, app_langfuse, stream_mode: str | None,
                          workload: str | None, outcome_kw: dict,
                          trajectory: Trajectory, gov_kw: dict,
                          meter: dict | None = None) -> dict | Response:
    """The rest of `chat_completions` once the request is admitted (B59).
    `meter` (B82), when given, receives the request's `internals`."""
    if app_policy.max_spend_usd_per_day is not None:
        try:
            async with request.app.state.db.session() as session:
                spent = await day_spend_usd(session, tenant)
        except Exception:  # budget read must not hard-fail serving on a DB hiccup
            spent = 0.0
        if spent >= app_policy.max_spend_usd_per_day:
            try:
                async with request.app.state.db.session() as session:
                    await store.record_usage(
                        session, application_id=tenant, request_id=request_id,
                        model="-", provider="-", tier="-", prompt_tokens=0,
                        completion_tokens=0, total_tokens=0, cost_usd=0.0,
                        baseline_usd=0.0, compression_saved_usd=0.0,
                        routing_saved_usd=0.0, prompt_cache_saved_usd=0.0,
                        semantic_cache_saved_usd=0.0, latency_ms=0.0,
                        sensitivity="-",
                        onprem_only=False, status="rejected", reason="budget")
                    await session.commit()
            except Exception:
                _mark_usage_write_failed()
                logging.getLogger("serving.obs").exception(
                    "rejected-usage record failed (swallowed)")
            metrics.observe_request("-", "budget_exceeded")
            raise ApiError(429, "daily budget exceeded for this application",
                           code=CODE_INSUFFICIENT_QUOTA, type=TYPE_INSUFFICIENT_QUOTA)

    # Per-app pinned model aliases: swap the alias for its slug (after the
    # quota checks, so it is metered like any request) before anything else
    # reads `body.model`, so the rest of the request is an ordinary slug
    # pin through the same gate/residency/policy path. An app with no aliases
    # skips all of this. Never falls back to `auto`.
    if app_policy.model_aliases and body.model != "auto":
        target = app_policy.alias_target(body.model)
        if target is not None:
            outcome_kw["requested_alias"] = body.model
            body = body.model_copy(update={"model": target})
        else:
            registry = request.app.state.registry
            try:
                await registry.ensure_loaded(request.app.state.db)
            except Exception:
                pass  # `loaded` below decides; ensure_loaded normally swallows
            if not registry.loaded:
                # Never judge a name against a YAML-only slug set: same 503
                # the setup block gives (PolicyGateError's mapping).
                metrics.observe_request("-", "error")
                raise ApiError(503, "policy evaluation unavailable",
                               code=CODE_POLICY_UNAVAILABLE)
            if body.model not in registry.known_slugs():
                metrics.observe_request("-", "unknown_model_alias")
                raise ApiError(
                    400, f"model {body.model!r} is neither an alias of this "
                    "application nor a known model", code=CODE_UNKNOWN_MODEL_ALIAS)

    # Read the opaque workflow-correlation id once, up front: the streaming
    # branch below returns before the old (post-pipeline) read site, and every
    # response shape's _finalize needs it. `client_session_id` is the raw
    # client-supplied header value ONLY -- it is the memory PARTITION key
    # (threaded into every `pipeline.run`/`run_stream` call below), so memory
    # semantics must never change based on derivation. `session_id` may be
    # server-derived from the app id + opening turns when the client sent none
    # (unless the operator has switched that off): it is for TRACE/CONSOLE
    # grouping only (_finalize/_finalize_stream/_keepalive_stream/
    # _stream_unverified_response/_incremental_verify_response), so an agent
    # conversation with no header still groups into one session there as its
    # history grows -- without touching what memory partition it reads/writes.
    client_session_id = _read_session_id(request)
    # The routing outcome row carries the CLIENT-supplied id only, never the
    # server-derived one below: a content-free label, null when absent/invalid.
    outcome_kw["outcome_session"] = client_session_id
    session_id = client_session_id
    if session_id is None and s.serving.derive_session_id:
        session_id = _derive_session_id(body, tenant)

    # The pipeline's out-parameter: the values `_finalize`'s two I/O surfaces
    # need and NOTHING may serialize -- the gate's raw flattened prompt and the
    # request's own detector (`Pipeline._publish_telemetry_views`). Kept off the
    # response dict deliberately; `resp` is serialized to the client, to
    # `request_snapshots.full_json` and to the console, and raw text on it is
    # only ever one forgotten `pop` from leaking. Whichever pipeline call below
    # actually serves the request fills it before any `_finalize` runs.
    internals: dict = {}
    if meter is not None:
        meter["internals"] = internals
    # B123: the request's content-free shape, computed ONCE here (a
    # stream-fallback runs the pipeline twice) from the request as received:
    # counts and closed-set names only, a local computation that sends
    # nothing anywhere. The outcome row and the trace read it off
    # `internals`; a discarded content part is also logged.
    internals["request_shape"] = body.shape(tool_mode=_is_tool_conversation(body))
    _log_dropped_parts(request_id, internals["request_shape"])
    # B66 item 9: when the request entered RouteForge -- the handler's own
    # start (`started_ns`, the clock a failure row's `latency_ms` runs from),
    # in exact integer microseconds. A timestamp, content-free; every outcome
    # row of the request reads it off `internals`.
    internals["request_started_at"] = _EPOCH + dt.timedelta(microseconds=started_ns // 1000)
    try:
        # Per-app privacy profile (custom recognizers + sensitivity rules,
        # Task 7), now cache-aware (Task 9): app.state.profile_cache is
        # checked first; a miss loads from the DB and populates the cache so
        # subsequent requests for the same app skip the DB round trip. The
        # admin PUT (Task 10) calls cache.clear(app_id) on writes so edits
        # take effect on the next request. A profile-load failure must not
        # silently fall back to the base detector/global rules for a request
        # an app has customized -- so the setup block below is wrapped to
        # raise PolicyGateError on any failure, which the taxonomy maps to a
        # fail-closed 503 (B1). Pipeline failures downstream map to their own
        # honest statuses (422/500/502), not this 503.
        try:
            cache = request.app.state.profile_cache
            profile = cache.get(tenant)
            if profile is None:
                async with request.app.state.db.session() as session:
                    profile = await store.get_privacy_profile(session, tenant)
                cache.put(tenant, profile)
            # Merged model registry: lazily loaded once, then cheap. Refreshed
            # by the admin model-onboarding routes so onboarded/enabled
            # on-prem models appear in (or drop out of) the router's
            # candidate pool promptly.
            await request.app.state.registry.ensure_loaded(request.app.state.db)
        except Exception as e:
            raise PolicyGateError("policy setup failed") from e
        if stream_mode in ("stream_unverified", "incremental_verify"):
            # Real backend token streaming (Tasks 6-7). run_stream EAGERLY runs
            # the gate and the runtime floor before returning, so a floored
            # request (onprem_only / require_verification) raises
            # StreamFallback here -- before any token is emitted -- and we
            # transparently fall through to the verified_then_stream path
            # below. The floor is enforced ONLY in the pipeline (Global
            # Constraint 1); the route never re-implements it.
            try:
                deltas, get_meta = await request.app.state.pipeline.run_stream(
                    request_id, tenant, body, app_policy=app_policy, profile=profile,
                    session_id=client_session_id, internals=internals,
                    workload=workload, trajectory=trajectory, **gov_kw)
                if stream_mode == "stream_unverified":
                    deltas = await _prime_stream(deltas)
            except StreamFallback:
                # fall through: run the FULL verified pipeline, then chunk it.
                # B146/B147: a live stream that failed before its first item
                # may already have been billed (its prompt was sent, or a
                # role-only/reasoning chunk arrived); carry its estimate into
                # the buffered request.
                _carry_stream_estimate(internals)
            else:
                if stream_mode == "stream_unverified":
                    return _stream_unverified_response(
                        request, request_id=request_id, deltas=deltas,
                        get_meta=get_meta, body=body, tenant=tenant,
                        app_policy=app_policy, app_langfuse=app_langfuse,
                        profile=profile, session_id=session_id, s=s,
                        internals=internals, started=started, started_ns=started_ns,
                        **outcome_kw)
                # incremental_verify (Task 7): stream real tokens, but pipe each
                # delta through a hold-back StreamingVerifier so no un-redacted
                # text is ever released. Build the verifier on the request's
                # EFFECTIVE detector + ctx (exposed on get_meta by run_stream),
                # so egress redaction matches this app's intake.
                return _incremental_verify_response(
                    request, request_id=request_id, deltas=deltas,
                    get_meta=get_meta, body=body, tenant=tenant,
                    app_policy=app_policy, app_langfuse=app_langfuse,
                    profile=profile, session_id=session_id, s=s,
                    internals=internals, started=started, started_ns=started_ns,
                    **outcome_kw)
        if stream_mode is not None:
            task = asyncio.create_task(request.app.state.pipeline.run(
                request_id, tenant, body, app_policy=app_policy, profile=profile,
                session_id=client_session_id, internals=internals,
                workload=workload, trajectory=trajectory, **gov_kw))
            keepalive = s.serving.stream_keepalive_s
            done, _ = await _wait_or_cancel_on_shutdown(task, keepalive)
            if not done:
                # B149: the task is settled by the RESPONSE, not only by the
                # generator -- one that never starts never runs its `finally`.
                settlement = _keepalive_settlement(
                    request, task, request_id=request_id, body=body, tenant=tenant,
                    app_policy=app_policy, app_langfuse=app_langfuse,
                    profile=profile, session_id=session_id, s=s, started=started,
                    internals=internals, started_ns=started_ns, **outcome_kw)
                agen = _keepalive_stream(
                    request, task=task, keepalive_s=keepalive, request_id=request_id,
                    body=body, tenant=tenant, app_policy=app_policy,
                    app_langfuse=app_langfuse, profile=profile,
                    session_id=session_id, s=s, started=started,
                    internals=internals,
                    started_ns=started_ns, settlement=settlement, **outcome_kw)
                return _TaskBoundResponse(sse_response(agen), agen, settlement)
            resp = task.result()   # raises -> the except clauses below map it
        else:
            task = asyncio.create_task(request.app.state.pipeline.run(
                request_id, tenant, body, app_policy=app_policy, profile=profile,
                session_id=client_session_id, internals=internals,
                workload=workload, trajectory=trajectory, **gov_kw))
            resp = await _await_unless_disconnected(
                task, request.is_disconnected, s.serving.stream_keepalive_s)
    except HTTPException:
        raise
    except ClientDisconnected:
        await _record_cancelled(request, tenant=tenant, request_id=request_id,
                                started=started, s=s, internals=internals,
                                app_langfuse=app_langfuse, session_id=session_id,
                                started_ns=started_ns, **outcome_kw)
        return Response(status_code=499)
    except Exception as e:
        mapped = _error_status_detail(e)
        if mapped is None:
            logging.getLogger("serving.api").error(
                "unhandled error for %s", request_id, exc_info=scrubbed_exception(e))
            _log_detector_timing(current_timing(), request_id, outcome="error")
            metrics.observe_request("-", "error")
            await _record_guard_spend_usage(
                request, tenant=tenant, request_id=request_id, started=started,
                internals=internals, status="error")
            raise ApiError(500, "internal error", code=CODE_INTERNAL_ERROR)
        if mapped[0] >= 500:
            logging.getLogger("serving.api").warning(
                "request %s failed with %d: %s", request_id, mapped[0], mapped[1])
        metrics.observe_request("-", "rejected")
        _log_no_eligible(e, request_id)
        await _record_exception_outcome(
            request, e, tenant=tenant, request_id=request_id, started=started,
            s=s, internals=internals, app_langfuse=app_langfuse,
            session_id=session_id, started_ns=started_ns, **outcome_kw)
        if isinstance(e, EndpointCapacityExhausted):
            metrics.observe_admission_rejected("endpoint_capacity")
        raise ApiError(mapped[0], mapped[1], code=mapped[2], extra=_error_extra(e),
                       headers=_error_headers(e))
    await _finalize(request, resp, body=body, tenant=tenant, app_policy=app_policy,
                    app_langfuse=app_langfuse, profile=profile,
                    session_id=session_id, s=s, request_id=request_id,
                    internals=internals, started_ns=started_ns, **outcome_kw)
    if stream_mode is None:
        resp["usage"] = _wire_usage(resp.get("usage"))
        return resp
    # verified_then_stream: the pipeline already ran the FULL request above
    # and step 9 already verified it (same `pipeline.run` call as the
    # non-stream path) -- this only chunks the finished, already-verified
    # text out as SSE. Reached for `verified_then_stream`, and for
    # `stream_unverified`/`incremental_verify` requests that hit the runtime
    # floor (StreamFallback above) -- a floored request is always verified as a
    # complete response, never streamed unverified/incrementally.
    message = resp["choices"][0]["message"]
    return sse_response(chunk_text(request_id, resp["model"], message["content"] or "",
                                   tool_calls=message.get("tool_calls"),
                                   usage=_stream_usage(body, resp.get("usage")),
                                   finish_reason=resp["choices"][0].get("finish_reason")))


def _full_capture_io(body: ChatRequest, resp: dict, prompt: str, completion: str,
                     raw_completion: str, raw_tool_calls: list[dict] | None = None
                     ) -> tuple[str, str, str, str]:
    """Trace input/output for `capture_io == "full"` (the app's OWN project only;
    the caller has already applied the full-eligibility clamp).

    Input: the whole request -- every message with its tool structure, plus
    `tools` / `tool_choice` -- as JSON, whenever there is more than one message
    or tools are offered. A single plain message stays plain text.

    Output: when the model called tools, the assistant message as JSON with its
    `tool_calls` (content is the pre-verify raw text, or null). Returns (prompt,
    completion, raw_completion, display_completion).

    `completion`/`raw_completion` are for `export_trace` ONLY -- the app's own
    Langfuse project, per CLAUDE.md rule 2's `capture_io: full` exception --
    and carry the model's RAW (pre-egress-redaction) tool_calls via
    `raw_tool_calls` (Task 2), preferred over `resp`'s `message.tool_calls`
    (which by this point has already been egress-redacted). Falls back to the
    (redacted) message tool_calls when no raw copy was produced (e.g. a
    response shape that never carries `raw_tool_calls`), so this stays a
    no-op there rather than dropping output entirely.

    `display_completion` is DIFFERENT on purpose (fix round 1): it is built
    ONLY from the CLIENT-FACING (already egress-redacted) message, never from
    `raw_completion`/`raw_tool_calls`. It feeds `resp["display"]["output"]`
    (`_finalize`, below), which is not a telemetry egress but IS part of the
    dict returned to the calling client on the non-stream path, AND is what
    the admin console's `/api/requests/{id}` drilldown reads back out of
    `request_snapshots.full_json=resp` -- neither of which is the app's OWN
    Langfuse project. `display` must never show raw, even for a full-eligible
    app (see tests/test_raw_completion_capture.py's contract)."""
    if len(body.messages) > 1 or body.tools:
        request_io: dict = {"messages": [m.model_dump(exclude_none=True)
                                         for m in body.messages]}
        if body.tools:
            request_io["tools"] = body.tools
        if body.tool_choice is not None:
            request_io["tool_choice"] = body.tool_choice
        prompt = json.dumps(request_io)
    try:
        message = resp["choices"][0]["message"]
    except (KeyError, IndexError, TypeError):
        message = {}
    redacted_tool_calls = message.get("tool_calls") if isinstance(message, dict) else None
    tool_calls = raw_tool_calls or redacted_tool_calls
    display_completion = completion
    if tool_calls:
        completion = raw_completion = json.dumps({
            "role": "assistant",
            "content": raw_completion or completion or None,
            "tool_calls": tool_calls})
    if redacted_tool_calls:
        # Built from ONLY the client-facing message -- never `raw_completion`/
        # `raw_tool_calls` -- so a full-capture app's raw arguments can reach
        # its own Langfuse project (above) without ever reaching `display`.
        display_completion = json.dumps({
            "role": "assistant",
            "content": message.get("content"),
            "tool_calls": redacted_tool_calls})
    return prompt, completion, raw_completion, display_completion


def _redacted_display(*, raw_prompt: str | None, prompt: str,
                      redacted_prompt: str | None, display_completion: str,
                      detector, recognizers) -> dict:
    """The console's `display` block under `capture_io: redacted`. Each
    `redacted_copy` is a detector pass, so a Presidio-backed one runs on the
    detector executor (B118)."""
    return {
        "mode": "redacted",
        # `prepared` pairs with `raw_prompt` and only with it (the
        # gate redacted that exact string, not the `prompt` fallback).
        "input": (redacted_copy(raw_prompt, detector, recognizers,
                                prepared=redacted_prompt)
                  if raw_prompt else
                  redacted_copy(prompt, detector, recognizers)),
        # The CLIENT-facing body (never `completion`, which on the
        # `full` branch carries the model's raw tool_calls).
        "output": redacted_copy(display_completion, detector, recognizers),
    }


def _redacted_display_needs_detector(*, raw_prompt: str | None, prompt: str,
                                     redacted_prompt: str | None,
                                     display_completion: str) -> bool:
    """Whether `_redacted_display` will call the detector (B119): the same
    selection it makes, read through `redacted_copy_needs_detector`."""
    if raw_prompt:
        prompt_work = redacted_copy_needs_detector(raw_prompt, redacted_prompt)
    else:
        prompt_work = redacted_copy_needs_detector(prompt)
    return prompt_work or redacted_copy_needs_detector(display_completion)


async def _finalize(request: Request, resp: dict, *, body: ChatRequest,
                    tenant: str, app_policy: AppPolicyView,
                    app_langfuse: object | None, profile: AppPrivacyProfile,
                    session_id: str | None, s, request_id: str,
                    internals: dict | None = None,
                    started_ns: int | None = None,
                    workload: str | None = None,
                    workload_source: str = "none",
                    outcome_session: str | None = None,
                    requested_alias: str | None = None) -> None:
    """Post-model-call processing shared by every response shape (non-stream
    and every streaming mode): telemetry export, the first-party console
    snapshot, the durable per-app usage row, and the live decision-stream
    publish. Mutates `resp` in place (session id, display block, deep links)
    and performs the same side effects `chat_completions` used to inline --
    behavior is unchanged, only the call site moved so streaming responses
    can reuse it too. `body`/`profile` are the request body and the app's
    resolved privacy profile the pipeline call itself used, needed here for
    the display-redaction block and egress recognizers.

    `internals` is the dict `chat_completions` handed the pipeline call
    (`Pipeline.run`/`run_stream`), carrying the gate's raw flattened prompt and
    the request's own detector. Both I/O surfaces here -- the Langfuse trace
    and `resp["display"]` -- build their own redacted copy from those, and
    neither value is ever on `resp`."""
    # OpenAI envelope (step 10): every response shape is assembled as a dict in
    # the pipeline WITHOUT these two fields, but OpenAI-compatible clients (the
    # `openai` SDK, LangChain's ChatOpenAI, etc.) require both — the SDK's
    # ChatCompletion model rejects a response missing `created`, which killed
    # every turn before it reached a tool. Setting them here, the single
    # post-model chokepoint every shape passes through (direct, cache hit,
    # and the streaming console record), keeps them consistent.
    # `setdefault` so a shape that ever sets its own value wins.
    resp.setdefault("object", "chat.completion")
    resp.setdefault("created", int(time.time()))
    # B17: capture the client's workflow-run correlation id (opaque label).
    # Threaded onto the response dict so both history.record and the drilldown
    # (which read `resp`) carry it with no signature change, and passed to
    # export_trace below for the Langfuse session stamp.
    resp["session_id"] = session_id
    metrics.observe_request(resp["model"], "ok")
    usage = resp.get("usage", {})
    metrics.observe_tokens(resp["model"],
                           usage.get("prompt_tokens", 0),
                           usage.get("completion_tokens", 0))
    # Strip the two never-client-visible keys off `resp` BEFORE the telemetry
    # try-block runs. `raw_completion` is the pre-verify model output (may carry
    # PII step-9 masked from the client reply) and `sanitized_prompt` is the
    # gate's internal redaction — neither may reach the caller. Popping them
    # here, outside the try, makes their removal structural: even if anything in
    # the telemetry block below raised, `resp` (returned to the client) can no
    # longer carry them. They're consumed only inside the try, via these locals.
    # `sanitized_prompt` is the MODEL's view of the request. No I/O surface
    # reads it any more (that reuse WAS CE-1); it is popped purely so it cannot
    # reach the client, a snapshot or the usage row.
    resp.pop("sanitized_prompt", None)
    raw_completion = resp.pop("raw_completion", "")   # pre-verify; NEVER client-visible
    # Pre-egress-redaction tool_calls (Task 2) -- same never-client-visible
    # contract as `raw_completion` immediately above, popped at the same
    # chokepoint so it can never leak through any response shape.
    raw_tool_calls = resp.pop("raw_tool_calls", None)
    # The gate's RAW flattened scan text and the request's own detector, from
    # the pipeline's out-parameter (`Pipeline._publish_telemetry_views`) rather
    # than from `resp` -- neither may ever be serialized, and the way to
    # guarantee that is for them never to be on the dict that gets serialized.
    # Together they are what lets the two I/O surfaces below build their OWN
    # redacted copy instead of reusing the gate's model-facing view (design
    # §2.6 / CE-1). `detector is None` means nothing scanned this request, so
    # no redacted copy exists at all -- and an absent/empty `internals` (a
    # caller that supplied none) reads the same way, which is the fail-closed
    # direction.
    internals = internals or {}
    raw_prompt = internals.get("raw_prompt") or ""
    detector = internals.get("detector")
    # The gate's redaction OF `raw_prompt` with THAT detector -- the three come
    # off one frozen `Representations`, so the pairing holds. Both surfaces
    # below pass it as `prepared=` to skip re-running the detector over a
    # string it has already scanned; the regex egress pass still runs.
    redacted_prompt = internals.get("redacted_prompt")
    timing = current_timing()
    # Snapshot taken here, guarded (B119): a timing failure must never skip
    # the export below.
    timing_attrs = _detector_timing_attributes(timing, request_id)
    try:
        # Eval-capture (current capture_io
        # contract in docs/reference/per-app-config.md): when capture_io is
        # redacted|full, attach the request prompt + response completion to the
        # trace. `off` (demo default) passes empty strings and sets nothing.
        # The raw body prompt is redacted inside export_trace for `redacted`
        # mode — routes.py never decides what leaves; the exporter path does.
        # Per-app capture_io (B14) overrides the global default; null = inherit.
        # Read off the COMPILED policy, not the stored column: `compile_policy`
        # denies a `full` the app has no declared no-protection posture for to
        # `redacted` (B31), so a row saved before that rule applied at every
        # residency is served redacted -- never failed, never exported raw.
        capture_io = compile_policy(app_policy, s).protection.telemetry_io
        # NO residency clamp here any more (design §2.6, CE-1). It used to turn
        # `full` into `redacted` for ANY onprem_only app whatever its
        # policy_mode -- and the `redacted` path then re-exported the gate's
        # model-facing view, which under `passthrough` IS the raw text. A
        # placement setting silently rewrote telemetry protection, into a mode
        # that did not protect. Placement and protection are separate axes
        # (CLAUDE.md rule 2a); `residency` decides where compute may run and
        # nothing else. What `full` still requires -- the app's own Langfuse
        # project, and a declared no-protection posture (at any residency, B31)
        # -- is checked once, at write time, by `validate_effective`
        # (app/policy/compile.py), and enforced again independently at the
        # export boundary by `export_trace`/`resolve_capture_io`, which is
        # where a downgrade can be made while there is still nothing authored
        # to leak.
        prompt = (body.messages[-1].content or "") if body.messages else ""
        completion = ""
        try:
            completion = resp["choices"][0]["message"]["content"] or ""
        except (KeyError, IndexError, TypeError):
            completion = ""
        # `display_completion` is what `resp["display"]["output"]` (below) may
        # show -- client-facing (already egress-redacted) by default. `full`
        # mode is the only branch that can diverge `completion`/`raw_completion`
        # (own-project telemetry) away from it -- see `_full_capture_io`'s
        # docstring (fix round 1: display must never carry raw tool_calls).
        display_completion = completion
        # Resolve the capture BEFORE shaping anything for it: `full` needs the
        # app's own Langfuse project (CLAUDE.md rule 2) and `redacted` needs a
        # detector that actually ran, and both answers have to be known before
        # the whole-exchange `full` payload is built. Same function the export
        # boundary calls, so the two can't disagree.
        capture_io = resolve_capture_io(
            capture_io, has_own_project=app_langfuse is not None, detector=detector)
        if capture_io == "full":
            # `full` stores the WHOLE exchange in the app's own project, not
            # just the last message's text: an agentic client's earlier turns,
            # tool results, offered tools and the assistant's tool_calls are
            # the load-bearing part of its trace.
            prompt, completion, raw_completion, display_completion = _full_capture_io(
                body, resp, prompt, completion, raw_completion, raw_tool_calls)
        # B118: any capture but `off` may build a redacted copy -- a detector
        # pass over the prompt and completion. Not only `redacted`: the
        # exporter itself downgrades `full` to `redacted` when the app's own
        # tracer cannot be built (and that failure is cached, so it repeats
        # on every request). So whenever a detector is present and capture is
        # on, the export runs where that detector's work belongs: on the
        # detector executor for Presidio, inline for regex/off.
        # B119: ... but only when it WILL scan: decided after the per-app
        # tracer resolves (`export_needs_detector`), so a working `full`
        # export -- raw I/O, no detector pass -- does not queue, while B118's
        # downgrade of `full` still does.
        export_det = detector if export_needs_detector(
            capture_io, app_langfuse=app_langfuse, detector=detector,
            raw_prompt=raw_prompt, prompt=prompt, redacted_prompt=redacted_prompt,
            completion=completion) else None
        te = await run_detector_for(
            export_det,
            export_trace,
            request_id=resp["id"], tenant_id=tenant, model=resp["model"],
            cost=resp["cost"], policy=resp["policy"], trace=resp["trace"],
            application_id=tenant, app_langfuse=app_langfuse,
            capture_io=capture_io, prompt=prompt, completion=completion,
            # The gate's RAW flattened text and the request's OWN detector: the
            # exporter builds its own redacted copy from them (design §2.6) and
            # never reuses the view the model was given. `detector is None` is
            # its fail-closed signal, not an invitation to export raw.
            raw_prompt=raw_prompt, redacted_prompt=redacted_prompt,
            detector=detector, raw_completion=raw_completion,
            # Task 8: thread the app's custom recognizers (already resolved
            # above for the pipeline run, Task 7) into egress redaction so a
            # custom entity type (e.g. a hospital's MRN pattern) is masked in
            # telemetry, not just the built-in RegexDetector patterns.
            recognizers=profile.recognizers,
            session_id=session_id,
            routing_policy_version=s.routing_policy_version,
            prompt_version=s.prompt_version,
            started_ns=started_ns, usage=resp.get("usage"),
            # B104: the Switchyard advisor's content-free record, from the
            # pipeline's out-parameter (never on `resp`); None when it did
            # not run, and then nothing switchyard-shaped reaches the trace.
            switchyard=internals.get("switchyard"),
            # B123: the request's content-free shape (counts, closed sets).
            request_shape=internals.get("request_shape"),
            # B119 step 1: this request's detector timings SO FAR -- the
            # export hop's own job is not in it (it is timed after this
            # snapshot; it reaches the `detector_timing` log line below).
            detector_timing=timing_attrs,
            hop_label="export")
        # First-party console view (Phase C Part 1). Mode-appropriate bodies for
        # the admin drilldown ONLY — this is the request_snapshots cache, same
        # residency boundary as serving, NOT a telemetry egress.
        # `choices[]` stays raw for the calling client; this is additive metadata.
        #
        # It is the SECOND I/O surface, so it obeys the same two rules as the
        # first: it is keyed off what `export_trace` ACTUALLY exported
        # (`te.capture_io`, which can be one step lower than the value above if
        # the per-app tracer failed to build), and its `redacted` bodies are
        # built by the shared `redacted_copy` from the raw values, never from
        # the gate's model-facing view. Before this, `display` was fed
        # `sanitized_prompt` — which under `passthrough` is the raw prompt —
        # and so leaked exactly what telemetry now protects (CE-1).
        if te.capture_io == "full":
            resp["display"] = {"mode": "full", "input": prompt, "output": display_completion}
        elif te.capture_io == "redacted":
            # B118: detector passes -- Presidio work off the event loop.
            resp["display"] = await run_detector_for(
                detector if _redacted_display_needs_detector(
                    raw_prompt=raw_prompt, prompt=prompt,
                    redacted_prompt=redacted_prompt,
                    display_completion=display_completion) else None,
                _redacted_display, raw_prompt=raw_prompt, prompt=prompt,
                redacted_prompt=redacted_prompt,
                display_completion=display_completion, detector=detector,
                recognizers=profile.recognizers, hop_label="display")
        else:  # "off"
            resp["display"] = {"mode": "off", "input": None, "output": None}
        # Live deep-link for the UI's "Langfuse trace" button, and the raw hex
        # trace id for an external eval/RLHF consumer (F1 Phase D task 2).
        # Both None when telemetry is off → the UI hides the link. Set before
        # history.record so the inspector's full detail carries them.
        if te.url:
            resp["langfuse_url"] = te.url
        if te.trace_id:
            resp["trace_id"] = te.trace_id
    except Exception:  # export_trace already swallows; this is belt-and-suspenders
        logging.getLogger("serving.obs").exception(
            "export_trace raised before its own guard (swallowed)")
    _log_detector_timing(timing, request_id, outcome="ok")
    # Onboarded on-prem models (e.g. local-8b) live only in the registry's
    # effective pool, not the static `s.routing.model_pool` -- both lookups
    # below must consult it too, or every on-prem model's tier/provider
    # silently reports "?" once it left the static YAML pool.
    registry = getattr(request.app.state, "registry", None)
    pool = registry.effective_pool() if registry else s.routing.model_pool
    summary = None
    try:
        tier = next(
            (c.tier for c in pool if c.name == resp["model"]), "?")
        if tier == "?":  # model not in the pool — surfaces as a "?" tier bucket
            logging.getLogger("serving.obs").debug(
                "history: no tier for model %r (not in model_pool)", resp["model"])
        # Serving provider of the chosen model — lets the fleet aggregate spot a
        # genuine residency breach (an onprem_only request served off-prem), so
        # the warning flags real violations, not merely any detected entity.
        provider = next(
            (c.provider for c in pool if c.name == resp["model"]), "?")
        summary = summarize(resp, tenant, tier, provider)
    except Exception:  # snapshot summary must never break serving
        logging.getLogger("serving.obs").exception(
            "snapshot summary failed (swallowed)")
    try:
        # Durable, shared UI cache (B3): every replica writes the redaction-safe
        # summary + full response to `request_snapshots` so any pod's console
        # reads see it, not just the one that served the request. B86: handed
        # to the buffered writer (no I/O here); it reaches the table within one
        # flush interval and is flushed on graceful shutdown
        # (app/apps/snapshot_writer.py). Guarded: the snapshot cache must never
        # break serving.
        if summary is not None:
            request.app.state.snapshot_writer.enqueue(
                request_id=resp["id"], application_id=tenant,
                summary_json=summary.model_dump(), full_json=resp)
    except Exception:  # snapshot cache must never break serving
        logging.getLogger("serving.obs").exception(
            "snapshot write failed (swallowed)")
    usage_row: dict | None = None
    try:
        # Durable per-application usage row (spec 2026-07-25). The
        # `request_snapshots` write above is the UI's hot cache (full
        # response + summary, keyed by request_id); this is the separate
        # per-app aggregate that survives restarts and feeds admin
        # dashboards. Guarded: metering must never break serving.
        model = resp.get("model", "?")
        tier = next((c.tier for c in pool if c.name == model), "?")
        provider = next((c.provider for c in pool if c.name == model), "?")
        usage = resp.get("usage", {})
        cost = resp.get("cost", {})
        policy = resp.get("policy", {})
        trace = resp.get("trace") or []
        latency_ms = sum(
            float(r.get("latency_ms", 0.0)) for r in trace
            if r.get("latency_ms") is not None)
        usage_row = dict(
            application_id=tenant,
            request_id=resp["id"],
            model=model,
            provider=provider,
            tier=tier,
            prompt_tokens=int(usage.get("prompt_tokens", 0)),
            completion_tokens=int(usage.get("completion_tokens", 0)),
            total_tokens=int(usage.get("total_tokens", 0)),
            cached_prompt_tokens=_opt_int(usage.get("cached_prompt_tokens", 0)),
            cost_usd=float(cost.get("total_usd", 0.0)),
            baseline_usd=float(cost.get("baseline_usd", 0.0)),
            compression_saved_usd=float(cost.get("compression_saved_usd", 0.0)),
            routing_saved_usd=float(cost.get("routing_saved_usd", 0.0)),
            prompt_cache_saved_usd=float(cost.get("prompt_cache_saved_usd", 0.0)),
            semantic_cache_saved_usd=float(cost.get("cache_saved_usd", 0.0)),
            # Content guard spend (spec 5.7): already inside `cost_usd`; a
            # separate line item, NULL when no guard ran.
            guard_cost_usd=(float(cost["guard_cost_usd"])
                            if cost.get("guard_cost_usd") is not None else None),
            latency_ms=latency_ms,
            sensitivity=str(policy.get("sensitivity", "?")),
            onprem_only=bool(policy.get("onprem_only", False)),
            status="ok",
            quality=(resp.get("quality") or {}).get("chosen") or 0.0,
            quality_source=(resp.get("quality") or {}).get("source") or "?",
        )
        # B146: a live stream that was billed and then fell back to this
        # buffered answer (`_carry_stream_estimate`). Its cost is added here
        # -- like an escalation's replaced call, in `cost_usd` but not in the
        # answer's token counts -- and the row is flagged estimated.
        carried = (internals or {}).get("stream_fallback_usage")
        if carried:
            usage_row["cost_usd"] += float(carried.get("cost_usd") or 0.0)
            usage_row["cost_estimated"] = True
    except Exception:  # usage metering must never break serving
        _mark_usage_write_failed()
        logging.getLogger("serving.obs").exception(
            "usage record failed (swallowed)")
    # The request's routing outcome (P2b-2): content-free, built from the
    # trace and the gate's `outcome_ctx`. Every response shape reaches here --
    # a real-token stream only after `_finalize_stream` has stamped its
    # waived/incremental verify record, so `verify_mode` reads it.
    outcome: dict | None = None
    if request.app.state.settings.serving.outcomes.enabled:
        try:
            outcome = build_ok_outcome(
                resp, request_id=request_id, application_id=tenant,
                outcome_ctx=internals.get("outcome_ctx") or {},
                routing_policy_version=s.routing_policy_version,
                workload=workload, workload_source=workload_source,
                outcome_session=outcome_session,
                requested_alias=requested_alias,
                request_shape=internals.get("request_shape"),
                request_started_at=internals.get("request_started_at"))
        except Exception:
            logging.getLogger("serving.obs").warning(
                "outcome record failed request=%s", request_id, exc_info=True)
    await _record_usage_and_outcome(request, usage_row, outcome)
    try:
        # Live decision stream for the UI's flow visualizer (Phase 6a Task
        # 2). Same redaction-safe data history already stored — no raw PII,
        # no CCR contents — so this publish is safe to fan out as-is.
        # Guarded: a stalled/absent bus must never break serving.
        if summary is not None:
            bus = request.app.state.bus
            await bus.publish({"type": "request", "summary": summary.model_dump()})
            for index, record in enumerate(resp.get("trace") or []):
                await bus.publish({
                    "type": "step", "request_id": resp["id"],
                    "record": record, "index": index,
                })
            # Cross-replica fan-out (B3): other pods are NOTIFYed by the
            # snapshot writer, in the same transaction that writes this
            # request's snapshot (B86), so they never look it up early.
    except Exception:  # streaming must never break serving
        logging.getLogger("serving.obs").exception(
            "bus.publish failed (swallowed)")
    # B105: the Switchyard advisor record is OPERATOR-visible (the trace and
    # Langfuse export, the snapshot, the decision bus, routing_outcomes -- all
    # done above) and never CLIENT-visible: in shadow mode the client body
    # must be identical to `off`, and the evidence classifies the caller's
    # own history. Last thing `_finalize` does, and by REPLACEMENT -- a new
    # list of new dicts -- never in-place mutation: the bus subscribers hold
    # the original record dicts (the snapshot writer deep-copied already).
    _strip_advisor(resp)


def _strip_advisor(resp: dict) -> None:
    """Drop `advisor` from every trace record on the client-bound `resp`."""
    trace = resp.get("trace")
    if isinstance(trace, list) and any(
            isinstance(r, dict) and "advisor" in r for r in trace):
        resp["trace"] = [
            {k: v for k, v in r.items() if k != "advisor"} if isinstance(r, dict) else r
            for r in trace]


async def _keepalive_stream(request: Request, *, task: "asyncio.Task[dict]",
                            keepalive_s: float, request_id: str, body: ChatRequest,
                            tenant: str, app_policy: AppPolicyView,
                            app_langfuse: object | None, profile: AppPrivacyProfile,
                            session_id: str | None, s, started: float,
                            internals: dict | None = None,
                            started_ns: int | None = None,
                            workload: str | None = None,
                            workload_source: str = "none",
                            outcome_session: str | None = None,
                            requested_alias: str | None = None,
                            settlement: _KeepaliveSettlement | None = None,
                            ) -> AsyncIterator[str]:
    """SSE for a streamed request whose complete, verified answer is not ready
    within one keepalive interval. Sends a keepalive comment each interval until
    the pipeline task finishes, then the same frames `verified_then_stream`
    sends. A failure after the headers are out cannot change the HTTP status,
    so it goes out as one error frame (same status and detail as the HTTP path)
    followed by [DONE].

    Primary disconnect detection is an explicit `request.is_disconnected()`
    poll once per keepalive interval (the same pattern
    `_await_unless_disconnected` uses for the non-stream path): relying only
    on Starlette to cancel this generator is not safe across ASGI server
    versions. Starlette cancels a streaming response via a concurrent
    disconnect-listener task on ASGI spec_version < 2.4, or by letting
    `send()` raise OSError on spec_version >= 2.4. uvicorn 0.51.0 advertises
    2.3 today, so the listener path runs -- but uvicorn's h11 `send()`
    silently returns instead of raising once the connection is already
    closed (h11_impl.py:464), so a future uvicorn that advertises >= 2.4
    would leave this generator with no cancellation signal at all: it would
    stream into the void until the task finished and get recorded `ok`.
    Polling `is_disconnected()` directly doesn't depend on any of that.

    Wrapped in try/finally as a second line of defence (e.g. if Starlette's
    own cancellation lands first): the `finally` retrieves the task's outcome
    on every exit path -- normal completion, an error frame, or a disconnect
    -- so a still-running task is always cancelled and awaited (never leaving
    a dangling "Task exception was never retrieved" task), and a disconnect
    that happened before the answer was delivered is metered as `cancelled`,
    never `ok`. Every row goes through the `_KeepaliveSettlement`, whose
    explicit `metered` flag (never `task.done()`) keeps the paths from
    double-recording and meters a task that finished unrecorded; it is (B149)
    shared with the
    `_TaskBoundResponse` that settles the task when this generator never ran
    or never reached its `finally`. Called with no `settlement` (direct
    callers), it builds its own."""
    if settlement is None:
        settlement = _keepalive_settlement(
            request, task, request_id=request_id, body=body, tenant=tenant,
            app_policy=app_policy, app_langfuse=app_langfuse, profile=profile,
            session_id=session_id, s=s, started=started, internals=internals,
            started_ns=started_ns, workload=workload,
            workload_source=workload_source, outcome_session=outcome_session,
            requested_alias=requested_alias)
    try:
        yield SSE_KEEPALIVE  # one immediately: the route already waited one
                             # full interval before opening this stream, so
                             # waiting a second interval here would delay the
                             # first byte to ~2x keepalive_s
        while True:
            done, _ = await asyncio.wait({task}, timeout=keepalive_s)
            if done:
                break
            if await request.is_disconnected():
                task.cancel()
                # Shielded: on a real ASGI disconnect Starlette's own
                # disconnect-listener cancel scope keeps re-cancelling this
                # generator (see the `finally` below), so an unshielded await
                # here would raise CancelledError before `_record_cancelled`
                # ever ran. Only retrieving the just-cancelled task and
                # writing the cancelled row are shielded -- no long backend
                # wait happens here.
                # B151: a task that finished between the wait timeout and
                # `cancel()` is not "cancelled"; `settle()` records it as
                # served (or as its exception).
                await settlement.after_disconnect()
                return  # client is gone -- no keepalive/answer/error frame follows
            yield SSE_KEEPALIVE
        try:
            resp = task.result()
        except Exception as e:
            mapped = _observe_keepalive_failure(e, request_id)
            # Shielded for the same reason `_finalize` is below: a
            # disconnect landing mid-write must not lose the row. Same
            # recorder as the plain HTTP path (usage `error` row for a backend
            # failure; the routing outcome for every routing failure).
            # Through the settlement, so it is never metered twice (B149).
            with anyio.CancelScope(shield=True):
                await settlement.meter_exception(e)
            yield sse_error_frame(*mapped, extra=_error_extra(e))
            yield SSE_DONE
            return
        # Shielded (ledger T2, deferred minor): `_finalize` writes the `ok`
        # usage row and snapshot. A disconnect landing mid-`_finalize` would
        # otherwise deliver Starlette's re-cancelling cancel scope into one of
        # its awaited DB writes -- caught by `except Exception` there for a
        # normal error, but CancelledError is a BaseException and would skip
        # right past it, silently losing the row.
        # Through the settlement (B149): the flag is set before the write.
        with anyio.CancelScope(shield=True):
            await settlement.meter_served(resp)
        message = resp["choices"][0]["message"]
        async for frame in chunk_text(request_id, resp["model"], message["content"] or "",
                                      tool_calls=message.get("tool_calls"),
                                      usage=_stream_usage(body, resp.get("usage")),
                                      finish_reason=resp["choices"][0].get("finish_reason")):
            yield frame
    finally:
        # Cancels a still-running task and retrieves a finished one; then
        # meters whatever this generator did not (cancelled, served or
        # raised). Exactly once across this `finally` and the response
        # wrapper's (B149) -- see `_KeepaliveSettlement`.
        await settlement.settle()


class _WatchedDeltas:
    """A real-token stream's deltas, iterated once, noting whether the stream
    ended in a BACKEND failure (spec §4): any `Exception` out of the backend
    stream except `ContextWindowExceeded` (the client's request) and
    `PipelineRejected` (a pipeline outcome, e.g. no terminal result). A client
    disconnect is `GeneratorExit`/`CancelledError` in the consuming generator
    -- a `BaseException`, raised at ITS yield, never through here -- so it is
    never mistaken for one. Only the backend fetch is watched: an error in the
    caller's own loop body (e.g. the egress verifier) is not a backend
    failure.

    `failed` alone over-reports: the pipeline's `_deltas()` also runs its own
    post-stream work (`_assemble_stream_meta`) inside this iteration, after
    the backend stream has ended and the gateway has already observed it
    `ok`. Callers therefore meter `error` only when `failed` AND the pipeline
    did not flag `get_meta.backend_completed` (`_backend_failed`)."""

    def __init__(self, deltas: AsyncIterator) -> None:
        self._deltas = deltas
        self.failed = False

    async def __aiter__(self) -> AsyncIterator:
        try:
            async for delta in self._deltas:
                yield delta
        except Exception as exc:
            self.failed = not isinstance(exc, (ContextWindowExceeded, PipelineRejected))
            raise


def _backend_failed(watched: _WatchedDeltas, get_meta: Callable[[], dict]) -> bool:
    """A real-token stream is metered `error` only for a BACKEND failure: the
    watched iteration raised, and the backend stream had not already ended
    normally (`Pipeline.run_stream` sets `get_meta.backend_completed`)."""
    return watched.failed and not getattr(get_meta, "backend_completed", False)


async def _record_failed_stream(request: Request, *, tenant: str, request_id: str,
                                started: float, get_meta: Callable[[], dict],
                                s=None, internals: dict | None = None,
                                workload: str | None = None,
                                workload_source: str = "none",
                                outcome_session: str | None = None,
                                requested_alias: str | None = None,
                                app_langfuse: object | None = None,
                                session_id: str | None = None,
                                started_ns: int | None = None) -> None:
    """The `error` row for a real-token stream whose backend failed: named for
    the router's chosen model and the gate's ctx, both known eagerly on
    `get_meta` (`Pipeline.run_stream`). A real-token stream makes exactly one
    backend attempt (no gateway fallback once tokens flow), so that model is
    the outcome row's only attempt. Shielded: it runs in the generator's
    `finally`, where a disconnect's re-cancelling scope would otherwise cut
    the write short."""
    chosen = getattr(get_meta, "chosen_model", None)
    with anyio.CancelScope(shield=True):
        await _record_failed(request, tenant=tenant, request_id=request_id,
                             started=started, model=chosen or "-",
                             ctx=getattr(get_meta, "ctx", None), s=s,
                             internals=internals,
                             attempts=(chosen,) if chosen else (),
                             workload=workload, workload_source=workload_source,
                             outcome_session=outcome_session,
                             requested_alias=requested_alias,
                             app_langfuse=app_langfuse, session_id=session_id,
                             started_ns=started_ns)


async def _prime_stream(deltas: AsyncIterator) -> AsyncIterator:
    """Pull the first item off a live backend stream BEFORE the 200 and the
    role frame are committed. The backend call only starts on the first
    iteration, so an unreachable endpoint or a context overflow surfaces
    here, not as a truncated body. Any failure before the first item raises
    `StreamFallback`: the request is then served by the buffered `run()`
    path, which owns failover and the HTTP error mapping (e.g. the B36 400)."""
    done = object()
    try:
        first = await deltas.__anext__()
    except StopAsyncIteration:
        first = done
    except PipelineRejected:
        await deltas.aclose()
        raise
    except Exception as e:
        await deltas.aclose()
        logging.getLogger("serving.api").warning(
            "live stream failed before first byte (%s); serving buffered",
            scrub_secrets(str(e)))
        raise StreamFallback("backend failed before the first chunk") from e

    async def _chained() -> AsyncIterator:
        try:
            if first is not done:
                yield first
            async for d in deltas:
                yield d
        finally:
            await deltas.aclose()

    return _chained()


def _stream_unverified_response(
        request: Request, *, request_id: str,
        deltas: AsyncIterator, get_meta: Callable[[], dict],
        body: ChatRequest, tenant: str, app_policy: AppPolicyView,
        app_langfuse: object | None, profile: AppPrivacyProfile,
        session_id: str | None, s, internals: dict | None = None,
        started: float,
        started_ns: int | None = None,
        workload: str | None = None,
        workload_source: str = "none",
        outcome_session: str | None = None,
        requested_alias: str | None = None) -> StreamingResponse:
    """Live token-forwarding SSE for `stream_unverified` (real backend
    streaming). Emits an OpenAI-style role frame, forwards each `deltas` token
    as a `content` frame, then (after the stream drains) a `finish_reason`
    frame + `[DONE]`. `_finalize` runs in a `finally` so the DecisionRecord,
    usage row, and bus publish are recorded for EVERY streamed request --
    including a client that disconnects mid-stream (Global Constraint 2).
    The one exception is a backend failure (`_backend_failed`): there is
    no final metadata to finalize, so it is metered as an `error` row instead
    (spec §4) and the exception propagates as before.

    `created` is computed once and held constant across every frame (Task 4),
    and `model` uses the app's requested model string as a stable per-frame
    label; the resolved serving model lands in the durable usage row via
    `_finalize` (built from the pipeline's final metadata)."""
    created = int(time.time())
    model = body.model  # stable frame label; resolved model is in the usage row

    async def _gen() -> AsyncIterator[str]:
        meta: dict | None = None
        watched = _WatchedDeltas(deltas)
        try:
            yield sse_frame(openai_chunk(request_id, model, role="assistant",
                                         created=created))
            streamed_tool_calls = False
            async for delta in watched:
                if isinstance(delta, list):
                    # A live tool-call fragment batch (client_output=raw only;
                    # run_stream gates this): forwarded exactly as received.
                    streamed_tool_calls = True
                    yield sse_frame(openai_chunk(request_id, model, tool_calls=delta,
                                                 created=created))
                    continue
                yield sse_frame(openai_chunk(request_id, model, delta=delta,
                                             created=created))
            meta = get_meta()  # valid only now that `deltas` is fully drained
            # B113: a truncated (or filtered) turn must not read as a clean
            # one -- text or tool call alike. `get_meta.finish_reason` is the
            # backend's own reason, set once the stream drained. B116: a turn
            # that used the client's whole output cap is `length` too.
            finish = _stream_finish_reason(get_meta, meta, body, streamed_tool_calls)
            yield sse_frame(openai_chunk(request_id, model, finish_reason=finish,
                                         created=created))
            usage = _stream_usage(body, meta.get("usage") if meta else None)
            if usage is not None:   # B53: only when the client asked for it
                yield sse_frame(usage_chunk(request_id, model, usage,
                                            created=created))
            yield SSE_DONE
        except Exception as e:
            # Bytes are already on the wire: surface the failure as an OpenAI
            # error frame + [DONE] (as the keepalive path does) instead of a
            # bare connection abort. Metering happens in `finally`.
            mapped = _error_status_detail(e) or (500, "stream interrupted",
                                                 CODE_INTERNAL_ERROR)
            logging.getLogger("serving.api").warning(
                "request %s stream failed after first byte: %s", request_id,
                scrub_secrets(str(e)))
            yield sse_error_frame(*mapped, extra=_error_extra(e))
            yield SSE_DONE
        finally:
            # A backend failure has no final metadata to finalize: meter it
            # as `error` instead (spec §4). Every other exit -- normal
            # completion and a mid-stream client disconnect alike -- gets the
            # best-effort finalize. Accounting must not be lost.
            if _backend_failed(watched, get_meta):
                await _record_failed_stream(request, tenant=tenant,
                                            request_id=request_id, started=started,
                                            get_meta=get_meta, s=s,
                                            internals=internals, workload=workload,
                                            workload_source=workload_source,
                                            outcome_session=outcome_session,
                                            requested_alias=requested_alias,
                                            app_langfuse=app_langfuse,
                                            session_id=session_id,
                                            started_ns=started_ns)
            else:
                await _finalize_stream(
                    request, request_id=request_id, deltas=deltas,
                    get_meta=get_meta, meta=meta, body=body, tenant=tenant,
                    app_policy=app_policy, app_langfuse=app_langfuse,
                    profile=profile, session_id=session_id, s=s,
                    internals=internals, started=started, started_ns=started_ns,
                    workload=workload, workload_source=workload_source,
                    outcome_session=outcome_session,
                    requested_alias=requested_alias)

    return sse_response(_gen())


def _incremental_verify_response(
        request: Request, *, request_id: str,
        deltas: AsyncIterator, get_meta: Callable[[], dict],
        body: ChatRequest, tenant: str, app_policy: AppPolicyView,
        app_langfuse: object | None, profile: AppPrivacyProfile,
        session_id: str | None, s, internals: dict | None = None,
        started: float,
        started_ns: int | None = None,
        workload: str | None = None,
        workload_source: str = "none",
        outcome_session: str | None = None,
        requested_alias: str | None = None) -> StreamingResponse:
    """Live token streaming for `incremental_verify` (Task 7). Real backend
    deltas are piped through a hold-back `StreamingVerifier` before egress, so
    an entity split across chunk boundaries never leaks its raw prefix; the
    verifier's `flush()` releases the held-back tail as a final content frame.

    The verifier is built on the request's EFFECTIVE detector + ctx (the exact
    per-app detector the gate used, surfaced on `get_meta` by `run_stream`) so
    egress redaction matches intake. `_finalize` runs in a `finally` for EVERY
    exit but a backend failure (metered `error` instead, as in
    `_stream_unverified_response`) -- normal completion and a mid-stream
    disconnect alike -- and records
    step 9 as `performed=True, reason="incremental"` (a deliberately weaker
    guarantee than the complete-response verdict; see streaming_verify.py).
    The client-visible (redacted) text is threaded into `_finalize` so the
    console/usage record shows what actually left, not the raw model output."""
    created = int(time.time())
    model = body.model  # stable frame label; resolved model is in the usage row
    verifier = StreamingVerifier(get_meta.detector, get_meta.ctx)  # type: ignore[attr-defined]

    async def _gen() -> AsyncIterator[str]:
        meta: dict | None = None
        released: list[str] = []
        watched = _WatchedDeltas(deltas)
        try:
            yield sse_frame(openai_chunk(request_id, model, role="assistant",
                                         created=created))
            async for delta in watched:
                # B118: a detector pass per delta. A Presidio one runs on the
                # detector executor (a chunk may wait, the loop does not);
                # regex/off stays inline.
                # B119: on the engine's stream lane, so a delta is not stuck
                # behind another request's long gate pass.
                out = await run_detector_for(get_meta.detector,  # type: ignore[attr-defined]
                                             verifier.feed, delta,
                                             hop_label="stream_feed",
                                             stream_lane=True)
                if out:
                    released.append(out)
                    yield sse_frame(openai_chunk(request_id, model, delta=out,
                                                 created=created))
            # release the held-back window (B118: off the event loop too)
            tail = await run_detector_for(get_meta.detector,  # type: ignore[attr-defined]
                                          verifier.flush, hop_label="stream_flush",
                                          stream_lane=True)
            if tail:
                released.append(tail)
                yield sse_frame(openai_chunk(request_id, model, delta=tail,
                                             created=created))
            meta = get_meta()  # valid only now that `deltas` is fully drained
            # B113: the backend's `length`/`content_filter` reaches the client.
            # No tool calls on this path (a tool turn floors to
            # verified_then_stream), so the fallback is "stop". B116: the
            # client's output cap reached is `length` too.
            finish = _stream_finish_reason(get_meta, meta, body, False)
            yield sse_frame(openai_chunk(request_id, model, finish_reason=finish,
                                         created=created))
            usage = _stream_usage(body, meta.get("usage") if meta else None)
            if usage is not None:   # B53: only when the client asked for it
                yield sse_frame(usage_chunk(request_id, model, usage,
                                            created=created))
            yield SSE_DONE
        except Exception as e:
            # B119: bytes are already on the wire. A failure -- including a
            # delta the detector could not scan, which is therefore never
            # released (fail closed) -- ends the stream with an OpenAI error
            # frame + [DONE], as `_stream_unverified_response` does, instead
            # of a bare connection abort. Metering happens in `finally`.
            mapped = _error_status_detail(e) or (500, "stream interrupted",
                                                 CODE_INTERNAL_ERROR)
            logging.getLogger("serving.api").warning(
                "request %s stream failed after first byte: %s", request_id,
                scrub_secrets(str(e)))
            yield sse_error_frame(*mapped, extra=_error_extra(e))
            yield SSE_DONE
        finally:
            # A backend failure is metered `error` instead of finalized (no
            # final metadata exists; spec §4). Otherwise best-effort finalize
            # on EVERY exit. `client_text` is exactly what the client
            # received (redacted); on a mid-stream disconnect it is the
            # partial released prefix, which is honest.
            if _backend_failed(watched, get_meta):
                await _record_failed_stream(request, tenant=tenant,
                                            request_id=request_id, started=started,
                                            get_meta=get_meta, s=s,
                                            internals=internals, workload=workload,
                                            workload_source=workload_source,
                                            outcome_session=outcome_session,
                                            requested_alias=requested_alias,
                                            app_langfuse=app_langfuse,
                                            session_id=session_id,
                                            started_ns=started_ns)
            else:
                await _finalize_stream(
                    request, request_id=request_id, deltas=deltas,
                    get_meta=get_meta, meta=meta, body=body, tenant=tenant,
                    app_policy=app_policy, app_langfuse=app_langfuse,
                    profile=profile, session_id=session_id, s=s,
                    internals=internals,
                    verify_performed=True, verify_reason="incremental",
                    client_text="".join(released),
                    started=started, started_ns=started_ns,
                    workload=workload, workload_source=workload_source,
                    outcome_session=outcome_session,
                    requested_alias=requested_alias)

    return sse_response(_gen())


async def _finalize_stream(
        request: Request, *, request_id: str, deltas: AsyncIterator[str],
        get_meta: Callable[[], dict], meta: dict | None,
        body: ChatRequest, tenant: str, app_policy: AppPolicyView,
        app_langfuse: object | None, profile: AppPrivacyProfile,
        session_id: str | None, s, internals: dict | None = None,
        verify_performed: bool = False,
        verify_reason: str = "waived: stream_unverified",
        client_text: str | None = None,
        started: float | None = None,
        started_ns: int | None = None,
        workload: str | None = None,
        workload_source: str = "none",
        outcome_session: str | None = None,
        requested_alias: str | None = None) -> None:
    """Assemble the `resp` dict from the pipeline's final streaming metadata and
    run the shared `_finalize`. Guarded end to end: a failure here must never
    surface to the (already-streaming) client. Shared by both real-streaming
    modes; the caller supplies how step 9 is recorded:

      * `stream_unverified` (Task 6): defaults -- `performed=False`,
        `reason="waived: stream_unverified"`; the client received the RAW deltas,
        so `client_text=None` and the recorded completion is `raw_completion`.
      * `incremental_verify` (Task 7): `performed=True`, `reason="incremental"`;
        the client received the hold-back-REDACTED text, passed in as
        `client_text` so the recorded/displayed completion matches what actually
        left (the raw model output stays in `raw_completion` for eval capture,
        exactly as on the non-stream path).

    On a mid-stream disconnect `meta` is None (the generator never reached
    `get_meta`); we best-effort drain the remaining backend deltas so the final
    accounting (cost, tokens, decision) is recovered rather than silently lost.
    If the backend fails during that drain, the request is metered `cancelled`
    (B47) -- the client had already gone -- instead of writing nothing.
    run_stream only returns normally when the request is NOT onprem_only, NOT
    require_verification, and (if a tool conversation) only for the live-
    eligible shape (stream_unverified + client_output=raw), so
    recording step 9 as waived/incremental (rather than a complete-response
    verdict) is sound."""
    log = logging.getLogger("serving.obs")
    try:
        if meta is None:
            try:
                async for _delta in deltas:
                    pass
                meta = get_meta()
            except asyncio.CancelledError:
                # B146: the drain itself was cancelled (a re-cancelling
                # disconnect scope, or shutdown) before the final usage chunk.
                # The provider may still bill what it streamed, so write the
                # `cancelled` row -- from `internals["served_usage"]`, the
                # stream's running estimate -- shielded (B88), then re-raise:
                # the cancellation is not ours to swallow.
                log.warning("streaming: drain-on-disconnect cancelled for %s; "
                            "metering it cancelled", request_id)
                chosen = getattr(get_meta, "chosen_model", None)
                with anyio.CancelScope(shield=True):
                    await _record_cancelled(
                        request, tenant=tenant, request_id=request_id,
                        started=started if started is not None else time.monotonic(),
                        s=s, internals=internals,
                        attempts=(chosen,) if chosen else (),
                        workload=workload, workload_source=workload_source,
                        outcome_session=outcome_session,
                        requested_alias=requested_alias,
                        app_langfuse=app_langfuse, session_id=session_id,
                        started_ns=started_ns)
                raise
            except Exception:
                # B47: the backend failed while the drain was recovering the
                # accounting of a request whose client had ALREADY gone. That
                # is `cancelled` (B78): nobody was left to receive an error.
                # Meter it -- usage row, outcome row, failure trace -- rather
                # than only log it. Shielded like the finalize below (B88).
                log.warning("streaming: drain-on-disconnect failed for %s; "
                            "metering it cancelled", request_id, exc_info=True)
                chosen = getattr(get_meta, "chosen_model", None)
                with anyio.CancelScope(shield=True):
                    await _record_cancelled(
                        request, tenant=tenant, request_id=request_id,
                        started=started if started is not None else time.monotonic(),
                        s=s, internals=internals,
                        attempts=(chosen,) if chosen else (),
                        workload=workload, workload_source=workload_source,
                        outcome_session=outcome_session,
                        requested_alias=requested_alias,
                        app_langfuse=app_langfuse, session_id=session_id,
                        started_ns=started_ns)
                return
        resp = dict(meta)
        # The completion recorded/displayed == what the client actually
        # received: the hold-back-redacted text for incremental_verify
        # (`client_text`), else the raw streamed text (stream_unverified).
        text = client_text if client_text is not None else (
            meta.get("raw_completion") or "")
        # A live tool turn records what run() records: the assistant
        # `tool_calls` (content null when there is no text) and "tool_calls".
        # `raw_tool_calls` stays in `resp` for `_finalize` (it pops it for
        # capture_io=full); client_output is raw here, so raw == redacted.
        tool_calls = meta.get("raw_tool_calls")
        message: dict = {"role": "assistant",
                         "content": (text or None) if tool_calls else text}
        if tool_calls:
            message["tool_calls"] = tool_calls
        resp["choices"] = [{"index": 0, "message": message,
                            "finish_reason": _stream_finish_reason(
                                get_meta, meta, body, bool(tool_calls))}]
        # Make the trace's VerificationRecord say WHY (Global Constraint 2).
        # run_stream stamps a performed=False/passed=True "waived" record; name
        # the reason + performed flag for this specific mode so the console and
        # Langfuse trace read "waived: stream_unverified" vs "incremental".
        for rec in resp.get("trace", []):
            if isinstance(rec, dict) and rec.get("step") == "verify":
                rec["reason"] = verify_reason
                rec["performed"] = verify_performed
        # B96: the policy block's verdict is derived from that same record, so
        # re-derive it after the rewrite (`waived_stream` vs `incremental`).
        if isinstance(resp.get("policy"), dict):
            resp["policy"] = {**resp["policy"],
                              **response_evidence(resp.get("trace") or [])}
        # Shielded (B88): this runs in the SSE generator's `finally`. A client
        # that hangs up right after `[DONE]` makes Starlette's disconnect
        # listener cancel -- and keep re-cancelling -- this generator, which
        # cut the usage/outcome writes short. The response had completed, so
        # nothing was metered, and the cancelled write left a broken asyncpg
        # connection in the pool that 500'd the next request's key lookup.
        # Only the DB writes are shielded; the drain above is not, so a
        # mid-answer disconnect still cancels the backend generation (B78).
        with anyio.CancelScope(shield=True):
            await _finalize(request, resp, body=body, tenant=tenant,
                            app_policy=app_policy, app_langfuse=app_langfuse,
                            profile=profile, session_id=session_id, s=s,
                            internals=internals, request_id=request_id,
                            started_ns=started_ns,
                            workload=workload, workload_source=workload_source,
                            outcome_session=outcome_session,
                            requested_alias=requested_alias)
    except Exception:  # finalize must never break the (already sent) stream
        log.exception("streaming finalize failed (swallowed)")


async def _find_outcome_safe(request: Request, *, tenant: str, request_id: str | None,
                             trace_id: str | None):
    """`store.find_outcome`, best-effort like every other record on the
    serving path (`_record_outcome` above): a DB error here must never break
    feedback intake or block a Langfuse post that only needs a `trace_id`
    the caller already supplied directly -- log and return None, same as "no
    matching outcome" (P2b-2 Task 5 fix round 1)."""
    try:
        async with request.app.state.db.session() as session:
            return await store.find_outcome(
                session, application_id=tenant, request_id=request_id, trace_id=trace_id)
    except Exception:
        logging.getLogger("serving.obs").warning(
            "outcome lookup failed for feedback request=%s trace=%s",
            request_id, trace_id, exc_info=True)
        return None


async def _write_feedback_safe(request: Request, *, request_id: str, application_id: str,
                                score_name: str, value_num: float | None,
                                value_cat: str | None, source: str) -> bool:
    """`store.write_feedback` + commit, best-effort: a DB error here must
    never change the HTTP status, `stored`, or block a Langfuse post that
    hasn't happened yet (the `corrected_output` local write runs before its
    own Langfuse post) -- log and return False (P2b-2 Task 5 fix round 1)."""
    try:
        async with request.app.state.db.session() as session:
            await store.write_feedback(
                session, request_id=request_id, application_id=application_id,
                score_name=score_name, value_num=value_num, value_cat=value_cat,
                source=source)
            await session.commit()
        return True
    except Exception:
        logging.getLogger("serving.obs").warning(
            "local feedback write failed request=%s score=%s", request_id, score_name,
            exc_info=True)
        return False


class FeedbackIn(BaseModel):
    """Body for POST /v1/feedback. `value` is numeric for quality-style scores
    or a string for categorical scores (e.g. failure_type); Langfuse decides
    dataType by which of those it is (see `app.obs.scores.post_score`).

    One of `trace_id`/`request_id` is required (P2b-2 Task 5): `request_id`
    links the score to the local, app-scoped `outcome_feedback` row and, when
    `trace_id` is omitted, also supplies the Langfuse trace to post to -- the
    matching `routing_outcomes` row's own `trace_id`, if it has one."""
    trace_id: str | None = None
    request_id: str | None = None
    score_name: str
    value: float | str
    comment: str | None = None
    corrected_output: str | None = None


@router.post("/v1/feedback")
async def feedback(body: FeedbackIn, request: Request) -> dict:
    """App-token-authenticated eval/feedback intake (F1 Phase D / B16; local
    storage added P2b-2 Task 5).

    Langfuse (`stored`): posts straight to the calling app's OWN
    residency-local Langfuse project via REST — never the shared project,
    and never anywhere at all when the app has no provisioned project or no
    trace_id is known (fail-closed; `post_score` handles the no-project case
    and returns False, which becomes `stored: false` here, HTTP 200 — a
    missing project is not the caller's fault and must not surface as an
    error).

    Local (`recorded`): app-scoped by construction -- `store.find_outcome`
    only ever matches a `routing_outcomes` row owned by the AUTHENTICATED
    caller, so another app's request is indistinguishable from a request
    that doesn't exist, and both give `recorded: false` without a local
    write. `comment` and `corrected_output` TEXT are never written locally;
    a `corrected_output` submission instead writes a second, fixed
    `value_num=1.0` row under that score name. Gated on
    `serving.outcomes.enabled` -- disabled means `recorded` is always False
    and Langfuse behaviour is unchanged."""
    auth = await _authenticate(request)
    if auth is None:
        raise ApiError(401, "invalid or missing API token", code=CODE_INVALID_API_KEY)
    tenant, app_policy, app_langfuse, scope = auth
    if body.trace_id is None and body.request_id is None:
        raise ApiError(422, "one of trace_id or request_id is required",
                       code=CODE_INVALID_VALUE)
    if body.score_name not in SCORE_NAMES:
        raise ApiError(422, f"unknown score_name: {body.score_name!r}",
                       code=CODE_INVALID_VALUE)
    # Python's json accepts the non-standard NaN/Infinity literals; a
    # non-finite score must never reach Langfuse or outcome_feedback.
    if isinstance(body.value, float) and not math.isfinite(body.value):
        raise ApiError(422, "value must be a finite number", code=CODE_INVALID_VALUE)

    outcome = None
    if request.app.state.settings.serving.outcomes.enabled:
        outcome = await _find_outcome_safe(
            request, tenant=tenant, request_id=body.request_id, trace_id=body.trace_id)

    # With only request_id given, fall back to the outcome row's own
    # trace_id (None if telemetry never exported one, or if the lookup
    # itself failed) for the Langfuse post.
    trace_id = body.trace_id or (outcome.trace_id if outcome is not None else None)

    # B143: a scoped token may give feedback only on outcomes inside its scope.
    # An outcome that cannot be found (a bare trace_id included) cannot be tied
    # to the scope, so it is refused and nothing is posted to Langfuse.
    if scope.workload is not None and (outcome is None or outcome.workload != scope.workload):
        raise ApiError(403, "this token is scoped to a different workload",
                       code=CODE_WORKLOAD_MISMATCH)
    if scope.allowed_aliases is not None and (
            outcome is None or outcome.requested_alias not in scope.allowed_aliases):
        raise ApiError(403, "this token may only give feedback on its allowed model aliases",
                       code=CODE_MODEL_NOT_ALLOWED)
    if scope.workload is not None or scope.allowed_aliases is not None:
        # The scope check above verified THIS outcome only, so a scoped token's
        # Langfuse target is that outcome's own trace -- never a caller-named
        # one (it could belong to another workload or alias).
        if body.trace_id is not None and body.trace_id != outcome.trace_id:
            raise ApiError(403, "trace_id does not belong to the in-scope request",
                           code=CODE_WORKLOAD_MISMATCH)
        trace_id = outcome.trace_id

    recorded = False
    if outcome is not None:
        parsed = feedback_values(body.score_name, body.value)
        if parsed is not None:
            value_num, value_cat = parsed
            recorded = await _write_feedback_safe(
                request, request_id=outcome.request_id, application_id=tenant,
                score_name=body.score_name, value_num=value_num, value_cat=value_cat,
                source="app")

    stored = False
    if trace_id is not None:
        await ensure_score_config(app_langfuse, body.score_name)  # best-effort, never raises
        stored = await post_score(app_langfuse, trace_id, body.score_name,
                                  body.value, body.comment)
    if body.corrected_output:
        if outcome is not None:
            await _write_feedback_safe(
                request, request_id=outcome.request_id, application_id=tenant,
                score_name="corrected_output", value_num=1.0, value_cat=None,
                source="app")
        if trace_id is not None:
            await ensure_score_config(app_langfuse, "corrected_output")
            await post_score(app_langfuse, trace_id, "corrected_output", 1,
                             body.corrected_output)
    return {"stored": stored, "recorded": recorded}
