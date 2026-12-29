"""Async data-access functions for the application layer.

Every function takes an `AsyncSession`; the caller owns the transaction
(commit/rollback), which keeps these composable and easy to test.
"""
from __future__ import annotations

import datetime as dt
import logging
import os
import re
import uuid

from sqlalchemy import (
    String, and_, case, cast, delete, exists, func, insert, or_, select, update,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.apps.db import AUTH_STAMP_OPTION
from app.apps.models import (
    Application, AppPolicy, AppRecognizer, AppSensitivityRule, AppToken,
    EndpointObservation, ModelQuality, ModelQualityBound, OnboardedModel, OutcomeFeedback,
    RequestSnapshot, RoutingOutcome, ServiceCredential, TOKEN_SELF_READ_TEXT_MAX, TokenSelfRead,
    USAGE_REASONS, UsageRecord, utcnow,
)
from app.api.history import _LOCAL_PROVIDERS
from app.apps.privacy import AppPrivacyProfile, SensitivityRuleView
from app.apps.tokens import hash_token, token_prefix
from app.apps.cache_miss import classify_miss
from app.policy.recognizers import CustomRecognizer
from app.routing.observations import Observation


# Providers whose OK rows count as "served on-prem" (a positive claim): the
# real on-prem provider and the in-process mock. Unknown markers ("?", "-", "")
# are deliberately excluded, unlike the violation check's _LOCAL_PROVIDERS.
_SERVED_ONPREM_PROVIDERS = ("onprem", "mock")


async def resolve_token(session: AsyncSession, raw_token: str | None,
                        session_id: str | None = None) -> AppToken | None:
    """Resolve a bearer token to its active `AppToken` (application and policy
    eager-loaded), or None. **Fail closed:** returns None for an
    empty/unknown/revoked/expired token, a token bound to a session other than
    `session_id` (the call's sanitized `x-routeforge-session`; a missing header
    never matches a binding), or a disabled application -- the caller rejects
    with 401. Never falls back to a default tenant. No side effects: the
    caller decides whether to stamp `last_used_at` (B86 throttles it)."""
    if not raw_token:
        return None
    token_hash = hash_token(raw_token)
    stmt = (
        select(AppToken)
        .where(AppToken.token_hash == token_hash, AppToken.status == "active")
        # eager-load the application AND its policy so callers can build an
        # AppPolicyView after the session closes (no lazy load in async).
        .options(selectinload(AppToken.application).selectinload(Application.policy))
    )
    token = (await session.execute(stmt)).scalar_one_or_none()
    if token is None or token.application is None:
        return None
    if token_expired(token):
        return None
    if token.session_binding is not None and session_id != token.session_binding:
        return None
    if token.application.status != "active":
        return None
    return token


async def resolve_application(session: AsyncSession, raw_token: str | None,
                              session_id: str | None = None
                              ) -> Application | None:
    """`resolve_token`'s application, or None (same fail-closed rules).

    Side effect: stamps the token's `last_used_at` (caller commits)."""
    token = await resolve_token(session, raw_token, session_id=session_id)
    if token is None:
        return None
    token.last_used_at = utcnow()
    return token.application


async def stamp_token_used(session: AsyncSession, token_id: str) -> None:
    """Set one token's `last_used_at` to now with a single UPDATE (caller
    commits). Marked so it does not clear the auth cache (app/apps/db.py)."""
    await session.execute(
        update(AppToken).where(AppToken.id == token_id)
        .values(last_used_at=utcnow())
        .execution_options(**{AUTH_STAMP_OPTION: True}))


def expired_at(expires_at: dt.datetime | None, now: dt.datetime | None = None) -> bool:
    """True once `expires_at` (if any) has been reached. Reads `utcnow` at call
    time, so the auth cache's per-hit expiry check uses the same clock."""
    if expires_at is None:
        return False
    return (now or utcnow()) >= _to_utc(expires_at)


def token_expired(token: AppToken, now: dt.datetime | None = None) -> bool:
    """True once a token with an `expires_at` has reached it."""
    return expired_at(token.expires_at, now)


async def resolve_service_credential(session: AsyncSession, raw: str | None
                                     ) -> ServiceCredential | None:
    """Resolve a bearer service credential, or None (fail closed): empty,
    unknown or revoked credential, or one whose application is not active.
    Stamps `last_used_at` (caller commits)."""
    if not raw:
        return None
    stmt = select(ServiceCredential).where(
        ServiceCredential.token_hash == hash_token(raw),
        ServiceCredential.status == "active")
    cred = (await session.execute(stmt)).scalar_one_or_none()
    if cred is None:
        return None
    app = await session.get(Application, cred.application_id)
    if app is None or app.status != "active":
        return None
    cred.last_used_at = utcnow()
    return cred


async def add_service_credential(session: AsyncSession, *, application_id: str,
                                 raw: str, name: str = "default",
                                 workload: str | None = None,
                                 allowed_aliases: list[str] | None = None
                                 ) -> ServiceCredential:
    """Store the hash of a new service credential (caller commits)."""
    cred = ServiceCredential(
        id=uuid.uuid4().hex, application_id=application_id,
        token_hash=hash_token(raw), prefix=token_prefix(raw), name=name,
        status="active", workload=workload, allowed_aliases=allowed_aliases)
    session.add(cred)
    return cred


async def list_service_credentials(session: AsyncSession, application_id: str
                                   ) -> list[ServiceCredential]:
    stmt = (select(ServiceCredential)
            .where(ServiceCredential.application_id == application_id)
            .order_by(ServiceCredential.created_at))
    return list((await session.execute(stmt)).scalars().all())


async def revoke_service_credential(session: AsyncSession, cred_id: str
                                    ) -> ServiceCredential | None:
    cred = await session.get(ServiceCredential, cred_id)
    if cred is None:
        return None
    cred.status = "revoked"
    cred.revoked_at = utcnow()
    # Revoking the credential also revokes every token it issued: a leaked
    # credential's tokens must not outlive it.
    issued = await session.execute(
        select(AppToken).where(AppToken.issued_by == cred_id,
                               AppToken.status == "active"))
    for token in issued.scalars():
        token.status = "revoked"
        token.revoked_at = cred.revoked_at
    return cred


async def record_usage(
    session: AsyncSession,
    *,
    application_id: str,
    request_id: str,
    model: str,
    provider: str,
    tier: str,
    prompt_tokens: int,
    completion_tokens: int,
    total_tokens: int,
    cached_prompt_tokens: int | None = 0,
    cost_usd: float,
    baseline_usd: float,
    latency_ms: float,
    sensitivity: str,
    onprem_only: bool,
    status: str = "ok",
    quality: float = 0.0,
    quality_source: str = "?",
    compression_saved_usd: float | None = None,
    routing_saved_usd: float | None = None,
    prompt_cache_saved_usd: float | None = None,
    semantic_cache_saved_usd: float | None = None,
    guard_cost_usd: float | None = None,
    reason: str | None = None,
    cost_estimated: bool | None = None,
) -> UsageRecord:
    """Persist one usage row (caller commits). `reason` (B135) is a closed
    enum (`USAGE_REASONS`); anything else is stored as NULL and logged by
    name only -- the row itself is still written, because metering must
    never fail on a label, and a free-text value must never reach the table."""
    if reason is not None and reason not in USAGE_REASONS:
        logging.getLogger("serving.obs").warning(
            "usage reason outside the closed enum dropped request=%s", request_id)
        reason = None
    row = UsageRecord(
        id=uuid.uuid4().hex,
        application_id=application_id,
        request_id=request_id,
        model=model,
        provider=provider,
        tier=tier,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=total_tokens,
        cached_prompt_tokens=cached_prompt_tokens,
        cost_usd=cost_usd,
        baseline_usd=baseline_usd,
        latency_ms=latency_ms,
        sensitivity=sensitivity,
        onprem_only=onprem_only,
        status=status,
        quality=quality,
        quality_source=quality_source,
        compression_saved_usd=compression_saved_usd,
        routing_saved_usd=routing_saved_usd,
        prompt_cache_saved_usd=prompt_cache_saved_usd,
        semantic_cache_saved_usd=semantic_cache_saved_usd,
        guard_cost_usd=guard_cost_usd,
        reason=reason,
        cost_estimated=cost_estimated,
    )
    session.add(row)
    return row


async def list_usage(session: AsyncSession, *, application_id: str | None = None,
                     limit: int = 100) -> list[UsageRecord]:
    """Newest-first usage rows, optionally scoped to one application."""
    stmt = select(UsageRecord).order_by(UsageRecord.ts.desc()).limit(limit)
    if application_id is not None:
        stmt = stmt.where(UsageRecord.application_id == application_id)
    return list((await session.execute(stmt)).scalars().all())


async def list_rejections(
    session: AsyncSession, *, application_id: str | None = None,
    reason: str | None = None, since: dt.datetime | None = None,
    until: dt.datetime | None = None, include_errors: bool = False,
    limit: int = 100, offset: int = 0,
) -> dict:
    """B128: refused requests from `usage_records` (+ the matching
    `routing_outcomes` status), newest first. Content-free: only columns those
    tables already hold. `counts_by_reason` covers the whole window (app /
    time / status filters) but NOT the `reason` filter, so a summary can still
    be used to pick another reason; a NULL reason counts as `unknown`."""
    statuses = ["rejected", "error"] if include_errors else ["rejected"]
    window = [UsageRecord.status.in_(statuses)]
    if application_id is not None:
        window.append(UsageRecord.application_id == application_id)
    if since is not None:
        window.append(UsageRecord.ts >= since)
    if until is not None:
        window.append(UsageRecord.ts <= until)

    counts: dict[str, int] = {}
    for rsn, n in (await session.execute(
            select(UsageRecord.reason, func.count()).where(*window)
            .group_by(UsageRecord.reason))).all():
        key = rsn or "unknown"
        counts[key] = counts.get(key, 0) + n

    listed = list(window)
    if reason == "unknown":
        listed.append(UsageRecord.reason.is_(None))
    elif reason is not None:
        listed.append(UsageRecord.reason == reason)
    total = (await session.execute(
        select(func.count()).select_from(UsageRecord).where(*listed))).scalar_one()
    rows = list((await session.execute(
        select(UsageRecord).where(*listed)
        .order_by(UsageRecord.ts.desc(), UsageRecord.id.desc())
        .limit(limit).offset(offset))).scalars().all())

    outcome_status: dict[tuple[str, str], str] = {}
    guard_blocks: dict[tuple[str, str], dict | None] = {}
    names: dict[str, str] = {}
    if rows:
        for o in (await session.execute(
                select(RoutingOutcome.application_id, RoutingOutcome.request_id,
                       RoutingOutcome.status, RoutingOutcome.guard_block).where(
                    RoutingOutcome.request_id.in_({r.request_id for r in rows}))
        )).all():
            outcome_status[(o[0], o[1])] = o[2]
            guard_blocks[(o[0], o[1])] = o[3]
        for a in (await session.execute(
                select(Application.id, Application.name).where(
                    Application.id.in_({r.application_id for r in rows})))).all():
            names[a[0]] = a[1]
    return {"rows": rows, "total": total, "counts": counts,
            "outcome_status": outcome_status, "guard_blocks": guard_blocks,
            "names": names}


async def cache_reporting_status(session: AsyncSession, models: list[str], *,
                                 window: int = 200, min_rows: int = 20,
                                 lookback_days: int = 30,
                                 now: dt.datetime | None = None) -> dict[str, str]:
    """Per model: does its endpoint report cached tokens? (B75 item 3)

    Derived from served traffic (the onboarding probe is GET /models and sees
    no usage). Looks at each model's most recent `window` status="ok" rows:
    "reported" if any has non-null cached_prompt_tokens, "not_reported" if at
    least `min_rows` rows exist and all are NULL, else "unknown". One query,
    bounded to the last `lookback_days` (uses the `ts` index) so it never scans
    the whole history. Semantic-cache hits record NULL, like any call whose
    provider reported nothing.
    """
    out = {m: "unknown" for m in models}
    if not models:
        return out
    since = (now or dt.datetime.now(dt.timezone.utc)) - dt.timedelta(days=lookback_days)
    rn = func.row_number().over(partition_by=UsageRecord.model,
                                order_by=UsageRecord.ts.desc()).label("rn")
    ranked = (select(UsageRecord.model.label("model"),
                     UsageRecord.cached_prompt_tokens.label("cached"), rn)
              .where(UsageRecord.status == "ok", UsageRecord.model.in_(models),
                     UsageRecord.ts >= since)
              .subquery())
    stmt = (select(ranked.c.model, func.count().label("n"),
                   func.count(ranked.c.cached).label("n_reported"))
            .where(ranked.c.rn <= window).group_by(ranked.c.model))
    for model, n, n_reported in (await session.execute(stmt)).all():
        if n_reported > 0:
            out[model] = "reported"
        elif n >= min_rows:
            out[model] = "not_reported"
    return out


def _to_utc(ts: dt.datetime) -> dt.datetime:
    """SQLite may hand back a naive datetime for a `DateTime(timezone=True)`
    column; treat naive as UTC (it was written as UTC by
    `write_observations` below) rather than the local zone."""
    return ts if ts.tzinfo is not None else ts.replace(tzinfo=dt.timezone.utc)


def _to_observation(row: EndpointObservation) -> Observation:
    return Observation(_to_utc(row.ts).timestamp(), row.model, row.outcome,
                       row.latency_ms, row.streamed, row.ttft_ms,
                       row.completion_tokens)


async def write_observations(session: AsyncSession,
                             observations: list[Observation]) -> None:
    """Persist a batch of endpoint observations (caller commits)."""
    for o in observations:
        session.add(EndpointObservation(
            ts=dt.datetime.fromtimestamp(o.ts, dt.timezone.utc),
            model=o.model, outcome=o.outcome, latency_ms=o.latency_ms,
            streamed=o.streamed, ttft_ms=o.ttft_ms,
            completion_tokens=o.completion_tokens))


async def load_seed_observations(session: AsyncSession, *, since_hours: float,
                                 per_model_cap: int) -> list[Observation]:
    """The replay set for `SignalStore.replay` (spec §3.4): per model, the
    most recent `per_model_cap` rows within the window, concatenated and
    sorted ascending by `ts` (tie-break `id`) -- `replay` requires ascending
    order. Two queries per model (distinct models, then a capped desc select
    per model) rather than a window function, to stay portable across
    SQLite/Postgres."""
    cutoff = utcnow() - dt.timedelta(hours=since_hours)
    models = (await session.execute(
        select(EndpointObservation.model).distinct()
        .where(EndpointObservation.ts >= cutoff))).scalars().all()
    rows: list[EndpointObservation] = []
    for model in models:
        stmt = (
            select(EndpointObservation)
            .where(EndpointObservation.model == model,
                  EndpointObservation.ts >= cutoff)
            .order_by(EndpointObservation.ts.desc(), EndpointObservation.id.desc())
            .limit(per_model_cap)
        )
        rows.extend((await session.execute(stmt)).scalars().all())
    rows.sort(key=lambda r: (r.ts, r.id))
    return [_to_observation(r) for r in rows]


async def prune_observations(session: AsyncSession, *,
                             older_than_hours: float) -> int:
    """Delete observation rows older than the window (caller commits).
    Returns the number of rows deleted."""
    cutoff = utcnow() - dt.timedelta(hours=older_than_hours)
    result = await session.execute(
        delete(EndpointObservation).where(EndpointObservation.ts < cutoff))
    return result.rowcount


# --- token self-reads (B155: token_self_reads) -------------------------------
#
# Content-free: token id, application id, instant, and the caller's
# User-Agent / x-routeforge-session values cut to TOKEN_SELF_READ_TEXT_MAX.
# Never the token value or hash, never an IP.


# Any RouteForge credential (app token or service credential), not only the
# caller's own: a header must never carry one into the table.
_CREDENTIAL_RE = re.compile(r"rf_[a-z]+_[A-Za-z0-9_-]{16,}")


def _self_read_text(value: str | None, bearer: str | None) -> str | None:
    """A header value as stored: the caller's own bearer (whole, and its
    secret part without the `rf_<env>_` prefix) and any other
    `rf_<env>_…`-shaped credential replaced by `[token]`, then cut to
    TOKEN_SELF_READ_TEXT_MAX. Empty -> NULL."""
    if not value:
        return None
    if bearer:
        value = value.replace(bearer, "[token]")
        parts = bearer.split("_", 2)
        if len(parts) == 3 and parts[0] == "rf" and len(parts[2]) >= 16:
            value = value.replace(parts[2], "[token]")
    value = _CREDENTIAL_RE.sub("[token]", value)
    return value[:TOKEN_SELF_READ_TEXT_MAX]


async def record_token_self_read(session: AsyncSession, *, token_id: str,
                                 application_id: str, user_agent: str | None,
                                 session_header: str | None,
                                 bearer: str | None = None,
                                 at: dt.datetime | None = None) -> None:
    """Add one `token_self_reads` row (caller commits). `bearer` is used
    only to scrub itself from the header values; it is never stored."""
    session.add(TokenSelfRead(
        token_id=token_id, application_id=application_id, at=at or utcnow(),
        user_agent=_self_read_text(user_agent, bearer),
        session=_self_read_text(session_header, bearer)))


async def list_token_self_reads(session: AsyncSession, *,
                                application_ids: list[str] | None,
                                since: dt.datetime | None, until: dt.datetime | None,
                                limit: int,
                                after: tuple[dt.datetime, int] | None = None
                                ) -> list[TokenSelfRead]:
    """Self-reads in [since, until] (either bound optional), optionally for
    these applications only, ordered by (at, id), at most `limit` rows.
    `after` is the last (at, id) of the previous page: keyset paging, so
    every row is returned exactly once across pages."""
    stmt = select(TokenSelfRead)
    if application_ids:
        stmt = stmt.where(TokenSelfRead.application_id.in_(application_ids))
    if since is not None:
        stmt = stmt.where(TokenSelfRead.at >= since)
    if until is not None:
        stmt = stmt.where(TokenSelfRead.at <= until)
    if after is not None:
        after_at, after_id = after
        stmt = stmt.where(or_(
            TokenSelfRead.at > after_at,
            and_(TokenSelfRead.at == after_at, TokenSelfRead.id > after_id)))
    stmt = stmt.order_by(TokenSelfRead.at, TokenSelfRead.id).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def prune_token_self_reads(session: AsyncSession, *,
                                 older_than_days: float) -> int:
    """Delete self-read rows older than the retention window (caller
    commits). Returns the number of rows deleted."""
    cutoff = utcnow() - dt.timedelta(days=older_than_days)
    result = await session.execute(
        delete(TokenSelfRead).where(TokenSelfRead.at < cutoff))
    return result.rowcount


# --- routing outcomes (P2b-2: routing_outcomes + outcome_feedback) ---------
#
# CONTENT-FREE BY CONTRACT (spec §4.3): `row` and the feedback fields below
# are ids, enums, numbers, entity TYPES and version hashes only -- never
# prompt/completion text, reason strings or upstream error text. Callers
# (later P2b-2 tasks) are responsible for only ever passing content-free
# values; these functions do not re-validate that (RoutingOutcome/
# OutcomeFeedback's own column set is the enforcement point -- see
# tests/test_outcome_store.py's schema test).


_CACHE_ROW_COLUMNS = ("status", "cache_hit", "cached_prompt_tokens", "prompt_tokens",
                      "chosen", "eligible", "attempts", "endpoint_registry_version",
                      "routing_policy_version", "ts")


async def _previous_cache_row(session: AsyncSession, row: dict) -> dict | None:
    """B82: the request's predecessor for prompt-cache classification -- the
    latest earlier served, non-semantic-cache-hit row of the same app with the
    same trajectory key (else the same client session label). One indexed
    SELECT; None when there is none."""
    if row.get("trajectory_key"):
        key = RoutingOutcome.trajectory_key == row["trajectory_key"]
    else:
        key = RoutingOutcome.session == row["session"]
    stmt = (select(*(getattr(RoutingOutcome, c) for c in _CACHE_ROW_COLUMNS))
            .where(RoutingOutcome.application_id == row["application_id"], key,
                   RoutingOutcome.status == "ok",
                   or_(RoutingOutcome.cache_hit.is_(False),
                       RoutingOutcome.cache_hit.is_(None)),
                   RoutingOutcome.request_id != row["request_id"]))
    if row.get("ts") is not None:
        stmt = stmt.where(RoutingOutcome.ts < row["ts"])
    found = (await session.execute(
        stmt.order_by(RoutingOutcome.ts.desc()).limit(1))).first()
    return dict(zip(_CACHE_ROW_COLUMNS, found)) if found is not None else None


async def write_outcome(session: AsyncSession, row: dict) -> None:
    """Persist one routing outcome row (caller commits). `row` is a plain
    dict of RoutingOutcome column values, keyed by column name.

    B82: a served row with a trajectory key or session label gets its
    `cache_miss_cause` (`app/apps/cache_miss.py`) from its predecessor, in
    this same session. Best effort: a classification failure leaves it null
    and never costs the row."""
    if (row.get("status") == "ok" and not row.get("cache_hit")
            and row.get("cached_prompt_tokens") is not None
            and (row.get("trajectory_key") or row.get("session"))
            and "cache_miss_cause" not in row):
        row = {**row, "ts": row.get("ts") or utcnow()}
        try:
            # A SAVEPOINT: on Postgres a failed statement aborts the whole
            # transaction, which would cost the outcome row (and anything else
            # the caller has pending). Rolled back on its own instead.
            async with session.begin_nested():
                prev = await _previous_cache_row(session, row)
            row["cache_miss_cause"] = classify_miss(row, prev)
        except Exception:
            logging.getLogger("serving.obs").warning(
                "cache-miss classification failed request=%s", row.get("request_id"),
                exc_info=True)
    session.add(RoutingOutcome(**row))


async def get_outcome(session: AsyncSession, request_id: str, *,
                      application_id: str) -> RoutingOutcome | None:
    """Fetch one outcome by primary key, scoped to `application_id` -- a
    request_id that belongs to another app returns None (fail closed, same
    posture as `resolve_application`)."""
    row = await session.get(RoutingOutcome, request_id)
    if row is None or row.application_id != application_id:
        return None
    return row


async def find_outcome(session: AsyncSession, *, application_id: str,
                       request_id: str | None,
                       trace_id: str | None) -> RoutingOutcome | None:
    """App-scoped lookup by request_id when given, else by trace_id. Both
    None returns None rather than an unscoped "any row for this app" query."""
    stmt = select(RoutingOutcome).where(RoutingOutcome.application_id == application_id)
    if request_id is not None:
        stmt = stmt.where(RoutingOutcome.request_id == request_id)
    elif trace_id is not None:
        stmt = stmt.where(RoutingOutcome.trace_id == trace_id)
    else:
        return None
    return (await session.execute(stmt)).scalars().first()


async def write_feedback(session: AsyncSession, *, request_id: str,
                         application_id: str, score_name: str,
                         value_num: float | None, value_cat: str | None,
                         source: str) -> None:
    """Persist one feedback score (caller commits). `request_id` is a
    LOGICAL link to routing_outcomes, not an FK (see OutcomeFeedback
    docstring) -- this never validates the outcome row exists."""
    session.add(OutcomeFeedback(
        request_id=request_id, application_id=application_id,
        score_name=score_name, value_num=value_num, value_cat=value_cat,
        source=source))


async def feedback_for(session: AsyncSession, request_ids: list[str], *,
                       application_id: str | None = None
                       ) -> dict[str, list[OutcomeFeedback]]:
    """All feedback rows for the given request ids, grouped by request_id.
    A request_id with no feedback is simply absent from the result. With
    `application_id`, only that app's rows -- the export joins feedback by
    (application_id, request_id), never by request_id alone."""
    if not request_ids:
        return {}
    stmt = select(OutcomeFeedback).where(OutcomeFeedback.request_id.in_(request_ids))
    if application_id is not None:
        stmt = stmt.where(OutcomeFeedback.application_id == application_id)
    rows = (await session.execute(stmt)).scalars().all()
    out: dict[str, list[OutcomeFeedback]] = {}
    for row in rows:
        out.setdefault(row.request_id, []).append(row)
    return out


async def prune_outcomes(session: AsyncSession, *, older_than_days: float) -> int:
    """Delete outcome AND feedback rows older than the retention window
    (caller commits). Returns the number of routing_outcomes rows deleted."""
    cutoff = utcnow() - dt.timedelta(days=older_than_days)
    await session.execute(delete(OutcomeFeedback).where(OutcomeFeedback.ts < cutoff))
    result = await session.execute(
        delete(RoutingOutcome).where(RoutingOutcome.ts < cutoff))
    return result.rowcount


async def iter_outcomes(session: AsyncSession, *, since: dt.datetime,
                        until: dt.datetime, application_id: str | None = None,
                        after: tuple[dt.datetime, str] | None = None,
                        page: int = 1000) -> list[RoutingOutcome]:
    """One page of outcomes in [since, until], ordered by (ts, request_id).
    `after` is the last (ts, request_id) of the previous page (keyset
    pagination -- stable under concurrent writes, unlike OFFSET)."""
    stmt = select(RoutingOutcome).where(
        RoutingOutcome.ts >= since, RoutingOutcome.ts <= until)
    if application_id is not None:
        stmt = stmt.where(RoutingOutcome.application_id == application_id)
    if after is not None:
        after_ts, after_id = after
        stmt = stmt.where(or_(
            RoutingOutcome.ts > after_ts,
            and_(RoutingOutcome.ts == after_ts, RoutingOutcome.request_id > after_id)))
    stmt = stmt.order_by(RoutingOutcome.ts, RoutingOutcome.request_id).limit(page)
    return list((await session.execute(stmt)).scalars().all())


# --- request snapshots (B3: shared dashboard state across API replicas) ---

# Bounded size of the shared `request_snapshots` cache (console hot set), env-
# overridable. Defined once here (not in routes.py/ui_routes.py) to avoid a
# circular import between those two sibling modules — both already import
# this module as `store` and reference it as `store.SNAPSHOT_CAPACITY`.
SNAPSHOT_CAPACITY = int(os.environ.get("SP_SNAPSHOT_CAPACITY", "500"))


async def record_snapshot(session: AsyncSession, *, request_id: str,
                          application_id: str, summary_json: dict,
                          full_json: dict,
                          ts: dt.datetime | None = None) -> RequestSnapshot:
    """Upsert-by-write one request snapshot (caller commits). Newer writes for
    the same request_id replace the row (merge on PK). `ts` is when the request
    was served; the buffered writer (B86) passes it so a batch written later
    keeps each request's own time and order. None = now."""
    row = RequestSnapshot(
        request_id=request_id, application_id=application_id,
        summary_json=summary_json, full_json=full_json,
        ts=ts or utcnow())
    await session.merge(row)
    return row


async def record_snapshots(session: AsyncSession, rows: list[dict]) -> None:
    """Batch form of `record_snapshot` for the buffered writer (B86), same
    replace-by-request_id semantics in two statements instead of a SELECT +
    INSERT per row: delete any existing rows for these ids, then one
    multi-row INSERT (caller commits). Within the batch the last write for a
    request_id wins. Each row: request_id, application_id, summary_json,
    full_json, ts."""
    if not rows:
        return
    latest: dict[str, dict] = {}
    for row in rows:
        latest[row["request_id"]] = {**row, "ts": row.get("ts") or utcnow()}
    await session.execute(
        delete(RequestSnapshot).where(RequestSnapshot.request_id.in_(list(latest))))
    await session.execute(insert(RequestSnapshot), list(latest.values()))


async def get_snapshot_full(session: AsyncSession, request_id: str) -> dict | None:
    """Retrieve the full_json for a single snapshot, or None."""
    row = await session.get(RequestSnapshot, request_id)
    return row.full_json if row is not None else None


async def list_snapshot_summaries(session: AsyncSession, *,
                                  application_id: str | None = None,
                                  limit: int = 100) -> list[dict]:
    """Newest-first (ts desc) summary dicts, optionally scoped to one app."""
    if limit <= 0:
        return []
    stmt = (select(RequestSnapshot.summary_json, RequestSnapshot.ts)
            .order_by(RequestSnapshot.ts.desc(), RequestSnapshot.request_id.desc())
            .limit(limit))
    if application_id is not None:
        stmt = stmt.where(RequestSnapshot.application_id == application_id)
    rows = (await session.execute(stmt)).all()
    return [{**summary_json, "ts": ts.isoformat() if ts is not None else None}
            for summary_json, ts in rows]


async def all_snapshot_summaries(session: AsyncSession, *,
                                 limit: int = 500) -> list[dict]:
    """The current bounded snapshot set as summary dicts, for stats/fleet."""
    return await list_snapshot_summaries(session, limit=limit)


async def prune_snapshots(session: AsyncSession, *, capacity: int = 500) -> None:
    """Keep only the newest `capacity` snapshots (bounded UI cache). Ordering by
    (ts desc, request_id desc) matches the read path; under identical timestamps
    the tie-break keeps prune and list consistent."""
    keep = (select(RequestSnapshot.request_id)
            .order_by(RequestSnapshot.ts.desc(), RequestSnapshot.request_id.desc())
            .limit(capacity)).scalar_subquery()
    await session.execute(
        delete(RequestSnapshot).where(RequestSnapshot.request_id.not_in(keep)))


# --- application / token management (used by seeding now; admin API in Phase 3) ---

async def get_application(session: AsyncSession, app_id: str) -> Application | None:
    return await session.get(Application, app_id)


async def list_content_guard_configs(session: AsyncSession) -> list[tuple[str, dict]]:
    """B131: `(application_id, content_guard)` for every policy row that has a
    guard config -- the startup preset-reference check reads only this."""
    stmt = select(AppPolicy.application_id, AppPolicy.content_guard).where(
        AppPolicy.content_guard.is_not(None))
    return [(a, g) for a, g in (await session.execute(stmt)).all()]


async def list_applications(session: AsyncSession) -> list[Application]:
    stmt = select(Application).order_by(Application.created_at.asc())
    return list((await session.execute(stmt)).scalars().all())


async def create_application(
    session: AsyncSession,
    *,
    app_id: str,
    name: str,
    owner_email: str | None = None,
    default_residency: str = "any",
    status: str = "active",
) -> Application:
    app = Application(
        id=app_id,
        name=name,
        owner_email=owner_email,
        default_residency=default_residency,
        status=status,
    )
    session.add(app)
    return app


async def add_token(session: AsyncSession, *, application_id: str, raw_token: str,
                    name: str = "default", expires_at: dt.datetime | None = None,
                    session_binding: str | None = None,
                    issued_by: str | None = None,
                    workload: str | None = None,
                    allowed_aliases: list[str] | None = None,
                    max_spend_usd: float | None = None) -> AppToken:
    """Store the hash of `raw_token` for an application (caller commits).
    The plaintext is the caller's to hand to the app owner — never persisted.
    `expires_at` / `session_binding` are optional limits (see
    `resolve_application`); `issued_by` names the creating service credential."""
    token = AppToken(
        id=uuid.uuid4().hex,
        application_id=application_id,
        token_hash=hash_token(raw_token),
        prefix=token_prefix(raw_token),
        name=name,
        status="active",
        expires_at=expires_at,
        session_binding=session_binding,
        issued_by=issued_by,
        workload=workload,
        allowed_aliases=allowed_aliases,
        max_spend_usd=max_spend_usd,
    )
    session.add(token)
    return token


async def get_application_with_policy(session: AsyncSession, app_id: str
                                      ) -> Application | None:
    stmt = (select(Application).where(Application.id == app_id)
            .options(selectinload(Application.policy),
                     selectinload(Application.tokens)))
    return (await session.execute(stmt)).scalar_one_or_none()


async def update_application(session: AsyncSession, app_id: str, **fields
                             ) -> Application | None:
    """Patch mutable Application columns (name, owner_email, status,
    default_residency, langfuse_*). Unknown keys are ignored."""
    app = await session.get(Application, app_id)
    if app is None:
        return None
    allowed = {"name", "owner_email", "status", "default_residency",
               "langfuse_project_id", "langfuse_public_key",
               "langfuse_secret_key_enc", "langfuse_host"}
    for k, v in fields.items():
        if k in allowed:
            setattr(app, k, v)
    return app


async def set_langfuse_creds_if_empty(session: AsyncSession, app_id: str, *,
                                     host: str, project_id: str, public_key: str,
                                     secret_key_enc: bytes) -> bool:
    """Store a provisioned Langfuse credential set only while the app has none
    (B15(c)). One conditional UPDATE, so a manual PUT or another provision
    that commits first is never overwritten -- on SQLite and Postgres alike.
    True when exactly one row changed; the caller commits."""
    from sqlalchemy import update
    stmt = (update(Application)
            .where(Application.id == app_id,
                   Application.langfuse_project_id.is_(None),
                   Application.langfuse_public_key.is_(None),
                   Application.langfuse_secret_key_enc.is_(None),
                   Application.langfuse_host.is_(None))
            .values(langfuse_host=host, langfuse_project_id=project_id,
                    langfuse_public_key=public_key,
                    langfuse_secret_key_enc=secret_key_enc)
            .execution_options(synchronize_session=False))
    result = await session.execute(stmt)
    return result.rowcount == 1


# The writable per-app policy columns — the single authority for "is this a
# legal policy field name?". `upsert_policy` filters writes through it, and the
# admin API validates `PolicyIn.reset` names against it (a name outside this set
# is a 422, never a silent no-op). Anything added here must also get a field on
# `PolicyIn`; tests/test_admin_api.py asserts the two stay in step.
POLICY_FIELDS: frozenset[str] = frozenset({
    "allowed_tiers", "allowed_providers", "allowed_models",
    "residency", "max_spend_usd_per_day", "monthly_budget_usd",
    "max_cost_usd_per_request", "max_rpm", "max_tpm", "max_concurrent",
    "cost_estimate_stance",
    "compression_enabled", "capture_io",
    "policy_mode", "pii_detection", "stream_mode",
    "pii_entity_denylist", "pii_score_threshold", "pii_exempt_patterns",
    "model_input", "client_output", "content_integrity",
    "escalate_residency_on_detection",
    "allowed_regions", "require_no_retention", "trajectory_mode",
    "tool_args_min_score", "risk_min_score", "model_aliases", "quality_floors", "quality_floor_mode",
    "adaptive_routing", "adaptive_routing_sample_rate", "content_guard",
    "governance_narrowings",
    "reasoning_effort_routing", "reasoning_effort_sample_rate", "reasoning_effort_workloads"})


async def upsert_policy(session: AsyncSession, app_id: str, **fields) -> AppPolicy:
    """Create or update an application's policy row (caller commits).

    An explicit `None` value here DOES write NULL — it is how a field is put
    back to "inherit the deployment default". The merge/omit semantics live one
    level up in the admin API (`exclude_none=True` on the request body), so a
    caller that wants a NULL has to ask for it by name (`PolicyIn.reset`).
    """
    policy = await session.get(AppPolicy, app_id)
    if policy is None:
        policy = AppPolicy(application_id=app_id)
        session.add(policy)
    for k, v in fields.items():
        if k in POLICY_FIELDS:
            setattr(policy, k, v)
    return policy


async def list_tokens(session: AsyncSession, app_id: str) -> list[AppToken]:
    stmt = (select(AppToken).where(AppToken.application_id == app_id)
            .order_by(AppToken.created_at.asc()))
    return list((await session.execute(stmt)).scalars().all())


async def revoke_token(session: AsyncSession, token_id: str) -> AppToken | None:
    token = await session.get(AppToken, token_id)
    if token is None:
        return None
    token.status = "revoked"
    token.revoked_at = utcnow()
    return token


def _pctile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    idx = min(len(sorted_vals) - 1, int(round(pct * (len(sorted_vals) - 1))))
    return sorted_vals[idx]


def _count_reason(dist: dict[str, int], r: UsageRecord) -> None:
    """B135: tally one `rejected` row under its `reason`; NULL (a row written
    before the column existed, or an exit with no enum value) is `unknown`."""
    if r.status == "rejected":
        key = r.reason or "unknown"
        dist[key] = dist.get(key, 0) + 1


def _guard_usd(r: UsageRecord) -> float:
    """A usage row's content guard spend; NULL (no guard ran, or a row older
    than the column) reads as 0."""
    return float(r.guard_cost_usd or 0.0)


async def usage_summary(session: AsyncSession, *, application_id: str | None = None,
                        since: dt.datetime | None = None) -> dict:
    """Aggregate usage for the admin dashboard, optionally scoped to one
    application and/or a start time. Computed in Python (portable across
    SQLite/Postgres) over the selected rows.

    Every spend, token, latency and distribution figure is over `ok` rows
    only. `rejected_count` and `error_count` count their statuses beside them:
    `error` rows are requests that failed on the backend (spec §4, B38) --
    shown so an outage is visible, never counted as served work.

    The one exception is spend a request incurred without being served:
    `total_usd` is `cost_usd` summed over EVERY row -- real total spend, the
    same sum the daily budget (`day_spend_usd`) enforces. A non-`ok` row's
    `cost_usd` is the content guard spend it paid (spec 5.7) plus, when a
    model had already answered before the request was refused or abandoned,
    that model's cost (B139); 0 when nothing was spent. `guard_cost_usd` is
    the guard spend summed over all rows (NULL read as 0), so a savings
    figure can exclude it from both sides:
    `baseline_usd - (total_usd - guard_cost_usd)`."""
    stmt = select(UsageRecord)
    if application_id is not None:
        stmt = stmt.where(UsageRecord.application_id == application_id)
    if since is not None:
        stmt = stmt.where(UsageRecord.ts >= since)
    rows = list((await session.execute(stmt)).scalars().all())

    ok = [r for r in rows if r.status == "ok"]
    tier_dist: dict[str, int] = {}
    model_dist: dict[str, int] = {}
    app_dist: dict[str, int] = {}
    # Provenance of the `quality` numerator below — a tier proxy by default
    # (see app/routing/quality.py's customer > calibrated > published >
    # tier_default ladder), never presented as measured accuracy.
    quality_source_dist: dict[str, int] = {}
    rejected_by_reason: dict[str, int] = {}
    for r in rows:
        _count_reason(rejected_by_reason, r)
    for r in ok:
        tier_dist[r.tier] = tier_dist.get(r.tier, 0) + 1
        model_dist[r.model] = model_dist.get(r.model, 0) + 1
        app_dist[r.application_id] = app_dist.get(r.application_id, 0) + 1
        if r.quality_source:
            quality_source_dist[r.quality_source] = (
                quality_source_dist.get(r.quality_source, 0) + 1)
    latencies = sorted(r.latency_ms for r in ok)
    total_tokens = sum(r.total_tokens for r in ok)
    guard_usd = sum(_guard_usd(r) for r in rows)
    total_usd = sum(float(r.cost_usd or 0.0) for r in rows)
    # Same numerator/formula as app/api/history.py:145-146 (stats_over):
    # quality summed across calls, over tokens (x1000) or over USD spend.
    quality_sum = sum(r.quality for r in ok)
    return {
        "count": len(ok),
        "rejected_count": sum(1 for r in rows if r.status == "rejected"),
        # B135: `rejected_count` split by the row's content-free reason.
        "rejected_by_reason": rejected_by_reason,
        "error_count": sum(1 for r in rows if r.status == "error"),
        "total_usd": total_usd,
        # B146: the part of `total_usd` that is RouteForge's ESTIMATE (a
        # real-token stream that ended before its final usage chunk), not a
        # provider-reported figure.
        "estimated_usd": sum(float(r.cost_usd or 0.0) for r in rows
                             if r.cost_estimated),
        "guard_cost_usd": guard_usd,
        "baseline_usd": sum(r.baseline_usd for r in ok),
        "total_tokens": total_tokens,
        "prompt_tokens": sum(r.prompt_tokens for r in ok),
        "completion_tokens": sum(r.completion_tokens for r in ok),
        "onprem_count": sum(1 for r in ok if r.onprem_only),
        "tier_distribution": tier_dist,
        "model_distribution": model_dist,
        "application_distribution": app_dist,
        "latency_p50_ms": _pctile(latencies, 0.50),
        "latency_p95_ms": _pctile(latencies, 0.95),
        "token_intelligence_density": (
            quality_sum / total_tokens * 1000.0) if total_tokens > 0 else 0.0,
        "cost_intelligence_density": (
            quality_sum / total_usd) if total_usd > 0 else 0.0,
        "quality_source_distribution": quality_source_dist,
    }


_log = logging.getLogger(__name__)


async def placement_raised_by_type(session: AsyncSession, *,
                                   since: dt.datetime | None = None) -> dict[str, dict[str, int]]:
    """B71 item 7: per application, how many requests had placement tightened
    by a detection-fired sensitivity rule, keyed by the entity TYPE that fired
    it. Read off `routing_outcomes.placement_raised_by` (types only, never
    values). A request matching two types counts once under each, so the
    per-type counts can sum to more than the request count. Every outcome
    status counts: the placement cost is paid whether or not the call served."""
    O = RoutingOutcome
    # The column is JSON with none_as_null=False, so "no raise" is stored as
    # the JSON text 'null', not SQL NULL: filter on the text form too (same
    # approach as fleet_from_usage's PII filter) or every row is pulled.
    stmt = select(O.application_id, O.placement_raised_by).where(
        O.placement_raised_by.is_not(None),
        cast(O.placement_raised_by, String).notin_(("[]", "null", "")))
    if since is not None:
        stmt = stmt.where(O.ts >= since)
    out: dict[str, dict[str, int]] = {}
    for app_id, types in (await session.execute(stmt)).all():
        for t in set(types or ()):
            by_type = out.setdefault(app_id, {})
            by_type[t] = by_type.get(t, 0) + 1
    return out


async def usage_by_application(session: AsyncSession, *,
                               since: dt.datetime | None = None) -> list[dict]:
    """App-wise rollup over UsageRecord (durable store; portable Python
    aggregation across SQLite/Postgres — mirrors `usage_summary`'s style).
    Sorted by total_usd descending. As there, everything but `rejected_count`
    and `error_count` (backend failures, spec §4) is over `ok` rows only --
    except `total_usd` (every row's `cost_usd`) and `guard_cost_usd` (every
    row's guard spend) -- see `usage_summary`."""
    stmt = select(UsageRecord)
    if since is not None:
        stmt = stmt.where(UsageRecord.ts >= since)
    rows = (await session.execute(stmt)).scalars().all()
    agg: dict[str, dict] = {}
    for r in rows:
        a = agg.setdefault(r.application_id, {
            "application_id": r.application_id, "count": 0, "rejected_count": 0,
            "rejected_by_reason": {},
            "error_count": 0, "total_usd": 0.0, "guard_cost_usd": 0.0,
            "baseline_usd": 0.0, "total_tokens": 0, "onprem_count": 0,
            "tier_distribution": {}, "model_distribution": {}, "sensitivity_distribution": {},
            "quality_source_distribution": {}, "placement_raised_by_type": {},
        })
        if r.status == "rejected":
            a["rejected_count"] += 1
            _count_reason(a["rejected_by_reason"], r)
        if r.status == "error":
            a["error_count"] += 1
        a["guard_cost_usd"] += _guard_usd(r)
        if r.status != "ok":
            # What a refused/failed request spent (guard, and a model that
            # answered before the refusal -- B139) is real spend.
            a["total_usd"] += float(r.cost_usd or 0.0)
            continue
        a["count"] += 1
        a["total_usd"] += float(r.cost_usd or 0.0)
        a["baseline_usd"] += float(r.baseline_usd or 0.0)
        a["total_tokens"] += int(r.total_tokens or 0)
        # Internal-only running sum, same numerator history.py uses; popped
        # below before the rollup is returned (aggregate-only, no leakage).
        a["_quality_sum"] = a.get("_quality_sum", 0.0) + float(r.quality or 0.0)
        if r.onprem_only:
            a["onprem_count"] += 1
        for key, val in (("tier_distribution", r.tier), ("model_distribution", r.model),
                         ("sensitivity_distribution", r.sensitivity),
                         ("quality_source_distribution", r.quality_source)):
            if val:
                a[key][val] = a[key].get(val, 0) + 1

    # The new column may be missing on a DB that has not had the B71 item 7
    # ALTERs yet; that must never take down the spend/tier rollup.
    try:
        raised = await placement_raised_by_type(session, since=since)
    except Exception:
        await session.rollback()
        _log.warning("placement_raised_by_type unavailable (routing_outcomes."
                     "placement_raised_by missing? run scripts/migrate_app_policies.py)",
                     exc_info=True)
        raised = {}
    for app_id, by_type in raised.items():
        if app_id in agg:
            agg[app_id]["placement_raised_by_type"] = by_type

    # Same formula as usage_summary/app/api/history.py:145-146, computed once
    # the per-app sums are final. `quality` here is a tier-quality proxy (or
    # calibrated/customer when set) — not measured accuracy.
    for a in agg.values():
        quality_sum = a.pop("_quality_sum", 0.0)
        tok_sum = a["total_tokens"]
        usd_sum = a["total_usd"]
        a["token_intelligence_density"] = (
            quality_sum / tok_sum * 1000.0) if tok_sum > 0 else 0.0
        a["cost_intelligence_density"] = (
            quality_sum / usd_sum) if usd_sum > 0 else 0.0

    return sorted(agg.values(), key=lambda d: d["total_usd"], reverse=True)


async def fleet_from_usage(session: AsyncSession, *,
                           since: dt.datetime | None = None) -> list[dict]:
    """Console Overview rows, one per application, from the durable
    `usage_records` table over an optional window (B76). Replaces the
    500-row snapshot ring for the Overview.

    Spend, tokens, latency and tiers are over `ok` rows only (same rule as
    `usage_summary`); error/cancelled/rejected are counted beside them.
    `served_onprem_count` (the chosen endpoint's provider is local) and
    `required_onprem_count` (policy forced `onprem_only`) are different facts
    (B77); `onprem_count` is kept equal to the latter for compatibility.
    `pii_count` joins `routing_outcomes` on request_id; outcome rows exist
    only since P2b-2, so older rows count as no PII. Routing/compression
    savings are not durable columns and are deliberately absent.
    `total_usd` is every row's `cost_usd` and `guard_cost_usd` every row's
    guard spend, as in `usage_summary`."""
    U = UsageRecord

    def _w(stmt):
        return stmt.where(U.ts >= since) if since is not None else stmt

    def _sum(cond, val=1):
        return func.coalesce(func.sum(case((cond, val), else_=0)), 0)

    agg: dict[str, dict] = {}

    def _row(app_id: str) -> dict:
        return agg.setdefault(app_id, {
            "app": app_id, "count": 0, "total_usd": 0.0, "guard_cost_usd": 0.0,
            "baseline_usd": 0.0, "onprem_count": 0, "required_onprem_count": 0,
            "served_onprem_count": 0, "pii_count": 0, "onprem_violations": 0,
            "error_count": 0, "cancelled_count": 0, "rejected_count": 0,
            "tier_distribution": {},
        })

    # Status counts (every status) -- SQL GROUP BY, no ORM rows.
    for app_id, status, n in (await session.execute(_w(
            select(U.application_id, U.status, func.count())
            .group_by(U.application_id, U.status)))).all():
        a = _row(app_id)
        if status == "ok":
            a["count"] = int(n)
        elif f"{status}_count" in ("error_count", "cancelled_count", "rejected_count"):
            a[f"{status}_count"] += int(n)

    # ok-row sums and on-prem counters.
    local = U.provider.in_(_LOCAL_PROVIDERS)
    served = U.provider.in_(_SERVED_ONPREM_PROVIDERS)
    ok_sums = _w(select(
        U.application_id,
        func.coalesce(func.sum(U.cost_usd), 0.0),
        func.coalesce(func.sum(U.baseline_usd), 0.0),
        func.coalesce(func.sum(U.total_tokens), 0),
        func.coalesce(func.sum(U.quality), 0.0),
        _sum(served),
        _sum(U.onprem_only.is_(True)),
        _sum(and_(U.onprem_only.is_(True), ~local)),
    ).where(U.status == "ok").group_by(U.application_id))
    quality: dict[str, float] = {}
    tokens: dict[str, int] = {}
    for app_id, usd, base, tok, q, srv, req, viol in (
            await session.execute(ok_sums)).all():
        a = _row(app_id)
        a["total_usd"] = float(usd or 0.0)
        a["baseline_usd"] = float(base or 0.0)
        a["served_onprem_count"] = int(srv)
        a["required_onprem_count"] = a["onprem_count"] = int(req)
        a["onprem_violations"] = int(viol)
        quality[app_id], tokens[app_id] = float(q or 0.0), int(tok or 0)

    # Content guard spend (spec 5.7), every status, into `guard_cost_usd`;
    # and what every non-`ok` row spent (its `cost_usd`: guard spend, plus a
    # model that answered before the refusal -- B139) into `total_usd` (an
    # `ok` row's guard spend is already inside its `cost_usd`).
    guard = func.coalesce(U.guard_cost_usd, 0.0)
    for app_id, all_guard, other_cost in (await session.execute(_w(
            select(U.application_id,
                   func.coalesce(func.sum(guard), 0.0),
                   _sum(U.status != "ok", func.coalesce(U.cost_usd, 0.0)))
            .group_by(U.application_id)))).all():
        a = _row(app_id)
        a["guard_cost_usd"] = float(all_guard or 0.0)
        a["total_usd"] += float(other_cost or 0.0)

    for app_id, tier, n in (await session.execute(_w(
            select(U.application_id, U.tier, func.count())
            .where(U.status == "ok").group_by(U.application_id, U.tier)))).all():
        _row(app_id)["tier_distribution"][tier] = int(n)

    # PII: ok usage rows whose routing_outcome has a non-empty entity list.
    # JSON emptiness is tested on its text form ('[]' / 'null') -- portable
    # across SQLite and Postgres.
    O = RoutingOutcome
    has_pii = exists().where(
        O.request_id == U.request_id,
        cast(O.detected_entity_types, String).notin_(("[]", "null", "")),
        O.detected_entity_types.is_not(None))
    for app_id, n in (await session.execute(_w(
            select(U.application_id, func.count())
            .where(U.status == "ok", has_pii)
            .group_by(U.application_id)))).all():
        _row(app_id)["pii_count"] = int(n)

    # p50 latency: a latency-only select, never whole rows.
    lats: dict[str, list[float]] = {}
    for app_id, lat in (await session.execute(_w(
            select(U.application_id, U.latency_ms).where(U.status == "ok")))).all():
        lats.setdefault(app_id, []).append(float(lat or 0.0))

    for app_id, a in agg.items():
        a["latency_p50_ms"] = _pctile(sorted(lats.get(app_id, [])), 0.50)
        q, tok, usd = quality.get(app_id, 0.0), tokens.get(app_id, 0), a["total_usd"]
        a["token_intelligence_density"] = q / tok * 1000.0 if tok > 0 else 0.0
        a["cost_intelligence_density"] = q / usd if usd > 0 else 0.0
    return sorted(agg.values(), key=lambda d: d["count"], reverse=True)


# --- per-app privacy profile (recognizers + sensitivity rules) ---

async def get_privacy_profile(session: AsyncSession, app_id: str) -> AppPrivacyProfile:
    """Load an application's enabled recognizers and ordered sensitivity rules.
    Empty `rules` (no rows) signals "fall back to global" — see effective_rules."""
    recs = (await session.execute(
        select(AppRecognizer).where(
            AppRecognizer.application_id == app_id,
            AppRecognizer.enabled.is_(True)))).scalars().all()
    rules = (await session.execute(
        select(AppSensitivityRule).where(
            AppSensitivityRule.application_id == app_id)
        .order_by(AppSensitivityRule.position))).scalars().all()
    return AppPrivacyProfile(
        recognizers=tuple(CustomRecognizer(r.name, r.regex, r.score) for r in recs),
        rules=tuple(SensitivityRuleView(
            frozenset(r.entities), r.sensitivity, r.risk_class,
            r.residency, r.require_verification) for r in rules))


async def replace_privacy_profile(session: AsyncSession, app_id: str,
                                  recognizers: list[dict], rules: list[dict]) -> None:
    """Replace an application's recognizers and sensitivity rules wholesale:
    delete existing rows, insert the new set (caller commits). Caller is
    responsible for validating `recognizers`/`rules` before calling this
    (e.g. via validate_recognizer) — this function trusts its input."""
    await session.execute(
        delete(AppRecognizer).where(AppRecognizer.application_id == app_id))
    await session.execute(
        delete(AppSensitivityRule).where(AppSensitivityRule.application_id == app_id))
    for r in recognizers:
        session.add(AppRecognizer(
            application_id=app_id, name=r["name"], regex=r["regex"],
            score=r.get("score", 0.85), enabled=r.get("enabled", True)))
    for i, r in enumerate(rules):
        session.add(AppSensitivityRule(
            application_id=app_id, position=i, entities=r["entities"],
            sensitivity=r["sensitivity"], risk_class=r["risk_class"],
            residency=r["residency"],
            require_verification=r.get("require_verification", False)))


# --- model quality (routing quality ladder; Stage 2 calibration harness) ---

async def upsert_model_quality(
    session: AsyncSession,
    *,
    model_name: str,
    task_class: str | None = None,
    score: float,
    source: str = "customer",
    notes: str | None = None,
) -> ModelQuality:
    """Insert-or-replace an operator's `customer` quality declaration for
    `(model_name, task_class)` (caller commits).

    Customer rows only: `calibrated` rows are written exclusively by
    `write_calibration_set` (one set per `eval_run_id`, revertible as a unit),
    so a stray upsert can never create a calibrated row no set owns. Any other
    `source` raises `ValueError`."""
    if source != "customer":
        raise ValueError(
            f"upsert_model_quality writes customer rows only, got source={source!r} "
            f"(calibrated rows come from write_calibration_set)")
    stmt = select(ModelQuality).where(
        ModelQuality.model_name == model_name,
        ModelQuality.task_class.is_(task_class) if task_class is None
        else ModelQuality.task_class == task_class,
        ModelQuality.source == source,
    )
    row = (await session.execute(stmt)).scalar_one_or_none()
    if row is None:
        row = ModelQuality(id=uuid.uuid4().hex, model_name=model_name,
                           task_class=task_class, source=source, score=score)
        session.add(row)
    row.score = score
    row.calibrated_at = utcnow()
    row.eval_run_id = None
    row.notes = notes
    return row


# The DB-sourced quality provenances the routing ladder reads (see
# app/routing/quality.py::OVERRIDE_SOURCES). Rows with any other source are
# ignored.
_OVERRIDE_SOURCES = ("customer", "calibrated")


async def load_quality_overrides(
    session: AsyncSession,
) -> dict[tuple[str, str | None], dict[str, tuple[float, str | None]]]:
    """Keyed quality overrides for the routing quality ladder (P2b-3 §7).

    Maps `(model_name, task_class)` to `{source: (score, set_id)}` with at
    most one entry per source in `("customer", "calibrated")`. Customer and
    calibrated candidates are kept SEPARATE per key: precedence runs ACROSS
    keys (customer (m, wl) -> customer (m, None) -> calibrated (m, wl) ->
    calibrated (m, None)), so collapsing to one winner per key here would let
    a per-workload calibrated row beat a model-wide customer declaration.
    `QualityResolver.resolve` applies the order.

    `set_id` is the row's `eval_run_id` for a `calibrated` row and always
    `None` for a `customer` row. Among `calibrated` rows for the same key the
    newest `calibrated_at` wins (a later set supersedes an earlier one). Ids,
    enums and numbers only -- content-free.

    Selects over ALL rows (no `task_class IS NULL` filter) -- the table is
    small, so scanning both the scalar and per-workload rows in one query is
    fine.
    """
    rows = (await session.execute(select(ModelQuality))).scalars().all()
    best: dict[tuple[str, str | None, str], tuple[dt.datetime, float, str | None]] = {}
    for r in rows:
        if r.source not in _OVERRIDE_SOURCES:
            continue
        key = (r.model_name, r.task_class, r.source)
        set_id = r.eval_run_id if r.source == "calibrated" else None
        cur = best.get(key)
        if cur is None or r.calibrated_at > cur[0]:
            best[key] = (r.calibrated_at, r.score, set_id)
    out: dict[tuple[str, str | None], dict[str, tuple[float, str | None]]] = {}
    for (model, task_class, source), (_at, score, set_id) in best.items():
        out.setdefault((model, task_class), {})[source] = (score, set_id)
    return out


async def load_quality_bounds(
    session: AsyncSession,
) -> dict[tuple[str, str | None], tuple[float, str]]:
    """`(model, task_class)` -> `(lower, set_id)` from the calibrated lower
    bounds; among rows for one key the newest `calibrated_at` wins. Ids and
    numbers only -- content-free."""
    rows = (await session.execute(select(ModelQualityBound))).scalars().all()
    best: dict[tuple[str, str | None], tuple[dt.datetime, float, str]] = {}
    for r in rows:
        key = (r.model_name, r.task_class)
        cur = best.get(key)
        if cur is None or r.calibrated_at > cur[0]:
            best[key] = (r.calibrated_at, r.lower, r.set_id)
    return {k: (lower, set_id) for k, (_at, lower, set_id) in best.items()}


async def write_calibration_set(
    session: AsyncSession, *, set_id: str, units: list[dict],
    bounds: list[dict] = (),
) -> int:
    """Write one `model_quality` row per unit for a new calibration set
    (P2b-3 §6). Each unit dict has `model`, `workload` (`None` for the `(model,
    *)` unit) and `score`. Every row is written with `source="calibrated"`,
    `eval_run_id=set_id` and `notes="P2b-3 set"`. Each `bounds` dict (`model`,
    `workload`, `lower`, `ci_level`) becomes a `model_quality_bounds` row under
    the same `set_id` (B80). Returns the score-row count.

    Raises `ValueError` if `set_id` already exists in either table (idempotent
    apply is the admin route's job, not this function's -- see spec §6).
    Caller commits.
    """
    existing = (await session.execute(
        select(ModelQuality.id).where(ModelQuality.eval_run_id == set_id).limit(1)
    )).scalar_one_or_none()
    if existing is None:
        existing = (await session.execute(
            select(ModelQualityBound.id).where(ModelQualityBound.set_id == set_id).limit(1)
        )).scalar_one_or_none()
    if existing is not None:
        raise ValueError(f"calibration set already exists: {set_id}")
    count = 0
    for u in units:
        session.add(ModelQuality(
            id=uuid.uuid4().hex,
            model_name=u["model"],
            task_class=u.get("workload"),
            score=u["score"],
            source="calibrated",
            eval_run_id=set_id,
            notes="P2b-3 set",
        ))
        count += 1
    for b in bounds:
        session.add(ModelQualityBound(
            id=uuid.uuid4().hex,
            model_name=b["model"],
            task_class=b.get("workload"),
            lower=b["lower"],
            ci_level=b["ci_level"],
            set_id=set_id,
        ))
    return count


async def list_calibration_sets(session: AsyncSession) -> list[dict]:
    """Applied calibration sets, newest first: `{set_id, applied_at, units,
    bounds}` grouped by `eval_run_id` over the `calibrated` score rows and by
    `set_id` over the lower-bound rows (P2b-3 §6, B80). `units` counts score
    rows, `bounds` bound rows; a bounds-only set is listed too."""
    stmt = (
        select(ModelQuality)
        .where(ModelQuality.source == "calibrated", ModelQuality.eval_run_id.is_not(None))
    )
    rows = (await session.execute(stmt)).scalars().all()
    bound_rows = (await session.execute(select(ModelQualityBound))).scalars().all()
    groups: dict[str, dict] = {}

    def touch(set_id: str, at: dt.datetime, kind: str) -> None:
        g = groups.get(set_id)
        if g is None:
            g = groups[set_id] = {
                "set_id": set_id, "applied_at": at, "units": 0, "bounds": 0}
        g[kind] += 1
        if at > g["applied_at"]:
            g["applied_at"] = at

    for r in rows:
        touch(r.eval_run_id, r.calibrated_at, "units")
    for b in bound_rows:
        touch(b.set_id, b.calibrated_at, "bounds")
    return sorted(groups.values(), key=lambda g: g["applied_at"], reverse=True)


async def delete_calibration_set(session: AsyncSession, set_id: str) -> int:
    """Delete every `calibrated` score row and every lower-bound row belonging
    to `set_id`. Returns the total number of rows deleted (0 if the set does
    not exist). Customer rows and other calibration sets are untouched (P2b-3
    §6). Caller commits."""
    ids = (await session.execute(
        select(ModelQuality.id).where(
            ModelQuality.eval_run_id == set_id, ModelQuality.source == "calibrated")
    )).scalars().all()
    bound_ids = (await session.execute(
        select(ModelQualityBound.id).where(ModelQualityBound.set_id == set_id)
    )).scalars().all()
    if ids:
        await session.execute(delete(ModelQuality).where(ModelQuality.id.in_(ids)))
    if bound_ids:
        await session.execute(
            delete(ModelQualityBound).where(ModelQualityBound.id.in_(bound_ids)))
    return len(ids) + len(bound_ids)


# --- onboarded models (runtime model registry; replaces infra_models/infra_settings) ---

_ONBOARDED_FIELDS = {
    "display_name", "provider", "tier", "quality", "price_input",
    "price_output", "price_cached_input", "endpoint", "api_key_env", "api_key_enc",
    "context_window", "context_window_source", "enabled", "allowed_app_ids",
    "probe_status", "probe_error", "notes",
    "region", "prompt_retention", "accepts_raw_sensitive",
    "role", "guard_protocol", "max_concurrent",
    "declared_requests_per_minute", "declared_tokens_per_minute", "declared_output_tokens_per_minute",
    "reasoning_efforts"}


async def list_onboarded(session: AsyncSession) -> list[OnboardedModel]:
    return list((await session.execute(select(OnboardedModel))).scalars().all())


async def get_onboarded(session: AsyncSession, slug: str) -> OnboardedModel | None:
    return await session.get(OnboardedModel, slug)


async def upsert_onboarded(session: AsyncSession, slug: str, **fields) -> OnboardedModel:
    """Create or update one onboarded model's routing/pricing/endpoint metadata
    (caller commits)."""
    row = await session.get(OnboardedModel, slug)
    clean = {k: v for k, v in fields.items() if k in _ONBOARDED_FIELDS}
    if row is None:
        row = OnboardedModel(slug=slug, **clean)
        session.add(row)
    else:
        for k, v in clean.items():
            setattr(row, k, v)
    return row


async def delete_onboarded(session: AsyncSession, slug: str) -> bool:
    row = await session.get(OnboardedModel, slug)
    if row is None:
        return False
    await session.delete(row)
    return True


# --- B64: RouteForge's token count vs the backend's, per (app, endpoint) ---

async def load_token_count_records(session: AsyncSession,
                                   *, now: dt.datetime | None = None) -> list[dict]:
    """The served rows the token-count calibration is built from: for each
    (application, `chosen` endpoint), its most recent `CALIBRATION_MAX_ROWS`
    `ok`, non-cache-hit rows of the last `CALIBRATION_WINDOW_DAYS` that carry
    both `routing_tokens` and the backend's `prompt_tokens`. A NULL
    `cache_hit` is not a hit. Content-free: ids, the status and two counts."""
    from app.routing.calibration import CALIBRATION_MAX_ROWS, CALIBRATION_WINDOW_DAYS
    since = (now or utcnow()) - dt.timedelta(days=CALIBRATION_WINDOW_DAYS)
    base = (RoutingOutcome.status == "ok", RoutingOutcome.ts >= since,
            RoutingOutcome.chosen.is_not(None), RoutingOutcome.cache_hit.is_not(True),
            RoutingOutcome.routing_tokens > 0, RoutingOutcome.prompt_tokens > 0)
    keys = (await session.execute(
        select(RoutingOutcome.application_id, RoutingOutcome.chosen)
        .where(*base).distinct())).all()
    records: list[dict] = []
    for app_id, slug in sorted(keys):
        rows = (await session.execute(
            select(RoutingOutcome.routing_tokens, RoutingOutcome.prompt_tokens)
            .where(*base, RoutingOutcome.application_id == app_id,
                   RoutingOutcome.chosen == slug)
            .order_by(RoutingOutcome.ts.desc()).limit(CALIBRATION_MAX_ROWS))).all()
        records += [{"status": "ok", "cache_hit": False, "application_id": app_id,
                     "chosen": slug, "routing_tokens": int(rf), "prompt_tokens": int(be)}
                    for rf, be in rows]
    return records
