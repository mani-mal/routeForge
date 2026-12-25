"""B59: per-application admission limits, shared across replicas.

Three per-app limits, each null = no limit (`app_policies`):

- `max_rpm`        -- requests admitted in the last 60 s;
- `max_tpm`        -- every request in flight (unreleased, unexpired) counts
                      its admission estimate (prompt + a bounded output
                      estimate) for as long as it is in flight; a released one
                      counts its reconciled tokens for 60 s from its release
                      (`charged_at`), so a long stream's output lands in the
                      minute it finished. Reconciled = the metered total for a
                      served request; the larger of metered and estimate for one
                      that reached a backend and then failed, was cancelled or
                      refused; 0 for a refusal before anything was dispatched;
                      the estimate when nothing was metered at all;
- `max_concurrent` -- requests in flight.

The store is the deployment's own database -- no new infrastructure. Two
tables (`app/apps/models.py`): `admission_state`, one lock row per app, and
`admission_leases`, one row per admitted request. Every admission is one
transaction whose FIRST statement is an UPDATE of the app's lock row, so the
reads that follow are serialized per app across every replica (a row lock on
Postgres, the database write lock on SQLite) and two replicas can never both
admit the last slot. The ledger lives in the DB, so a pod restart keeps the
window and the in-flight count.

A concurrency slot is a lease: `lease_until` is pushed forward every
`renew_interval_s` by one background task per replica, for the tickets that
replica still holds. A crashed replica stops renewing, so its slots expire
within `lease_ttl_s`. A ticket dropped without `release()` (a bug) falls out
of the held set when it is garbage collected and expires the same way, and
no ticket is renewed past `max_hold_s`.

Every timestamp and comparison uses the DATABASE's clock (read once per
transaction), never a replica's, so replicas with skewed clocks share one
window. (`clock=` exists only as a test hook.)

Fail closed (CLAUDE.md rule 5): any store error at admission raises
`AdmissionUnavailable`, which the route turns into a 503. An app with no limit
set never touches the store. Content-free throughout: ids, counts, times.
"""
from __future__ import annotations

import asyncio
import logging
import math
import weakref
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import and_, delete, func, insert, or_, select, text, update
from sqlalchemy.exc import IntegrityError

from app.apps.models import AdmissionLease, AdmissionState, UsageRecord

log = logging.getLogger("serving.admission")

WINDOW_S = 60.0
LEASE_TTL_S = 60.0
RENEW_INTERVAL_S = 20.0
MAX_HOLD_S = 3600.0
# Retry-After on a concurrency refusal (no slot has a predictable release time)
# and on a fail-closed 503.
CONCURRENCY_RETRY_AFTER_S = 1
# Retry-After when only in-flight leases stand in the way of a TPM admission:
# the window cannot predict when a request ends, so a short fixed poll.
INFLIGHT_RETRY_AFTER_S = 5
UNAVAILABLE_RETRY_AFTER_S = 5

LIMIT_RPM = "rpm"
LIMIT_TPM = "tpm"
LIMIT_CONCURRENCY = "concurrency"

# The output part of the TPM admission estimate: the client's own output cap
# (`max_completion_tokens`, else `max_tokens`), bounded by this, else 0. The
# bound keeps one request that sends `max_tokens: 1000000` from reserving (or
# "never fitting") the whole minute on a cap it will not use; 8192 is above
# most real completions, so a request that does generate long output reserves
# a real share up front, and release reconciles to the metered total anyway.
ADMISSION_OUTPUT_CAP = 8192

# Usage-row reasons that mean "refused before any backend was dispatched": a
# release whose only usage rows carry one of these (and no tokens) refunds the
# TPM charge to 0. Every other non-`ok` outcome -- cancelled, error, timeout,
# verify_failed, context_overflow, an output-guard refusal -- may have used the
# backend, so it keeps max(metered, estimate).
PRE_DISPATCH_REASONS = frozenset({
    "budget", "content_blocked", "content_guard_unavailable", "pinned_model",
    "no_eligible", "rate_limited", "credential_cap", "at_capacity"})

_DB_NOW_SQL = {
    # julianday('now') has millisecond resolution and is stable within a
    # statement; clock_timestamp() is Postgres's wall clock (now() would be the
    # transaction start, i.e. before the lock wait).
    "sqlite": "SELECT (julianday('now') - 2440587.5) * 86400.0",
    "postgresql": "SELECT EXTRACT(EPOCH FROM clock_timestamp())",
}


async def db_now(session, clock: Callable[[], float] | None = None) -> float:
    """Epoch seconds from the DATABASE's clock, read inside `session`'s
    transaction, so replicas with skewed clocks share one timeline. `clock`
    is a test hook that replaces the read. Shared by every DB-held ledger
    (B59 admission, B82 credential spend and endpoint slots)."""
    if clock is not None:
        return clock()
    dialect = session.get_bind().dialect.name
    sql = _DB_NOW_SQL.get(dialect, "SELECT EXTRACT(EPOCH FROM CURRENT_TIMESTAMP)")
    return float((await session.execute(text(sql))).scalar_one())


@dataclass(frozen=True)
class AdmissionLimits:
    max_rpm: int | None = None
    max_tpm: int | None = None
    max_concurrent: int | None = None

    @property
    def active(self) -> bool:
        return any(v is not None for v in (self.max_rpm, self.max_tpm, self.max_concurrent))

    @classmethod
    def from_view(cls, view) -> "AdmissionLimits":
        return cls(max_rpm=getattr(view, "max_rpm", None),
                   max_tpm=getattr(view, "max_tpm", None),
                   max_concurrent=getattr(view, "max_concurrent", None))


class AdmissionRejected(Exception):
    """Over a limit. `limit` is one of `LIMIT_*`; `retry_after` whole seconds."""

    def __init__(self, limit: str, retry_after: int, message: str) -> None:
        super().__init__(message)
        self.limit = limit
        self.retry_after = int(retry_after)
        self.message = message


class AdmissionUnavailable(Exception):
    """The limiter store failed: the request must be refused (fail closed)."""


def _ceil_s(seconds: float) -> int:
    return max(1, math.ceil(seconds - 1e-9))


class AdmissionTicket:
    """One admitted request. `release()` is idempotent and never raises."""

    def __init__(self, limiter: "AdmissionLimiter", app_id: str, request_id: str,
                 admitted_at: float, reconcile: bool, tokens: int = 0) -> None:
        self._limiter = limiter
        self.tokens = tokens          # the admission estimate (survives a pruned row)
        self.app_id = app_id
        self.request_id = request_id
        self.admitted_at = admitted_at
        self.reconcile = reconcile
        self.released = False

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        await self._limiter._release(self)


class AdmissionLimiter:
    def __init__(self, db, replica_id: str, *, window_s: float = WINDOW_S,
                 lease_ttl_s: float = LEASE_TTL_S,
                 renew_interval_s: float = RENEW_INTERVAL_S,
                 max_hold_s: float = MAX_HOLD_S,
                 clock: Callable[[], float] | None = None) -> None:
        self._db = db
        self._replica = replica_id[:32]
        self._window = window_s
        self._ttl = lease_ttl_s
        self._renew_every = renew_interval_s
        self._max_hold = max_hold_s
        self._clock = clock
        self._held: "weakref.WeakSet[AdmissionTicket]" = weakref.WeakSet()
        self._task: asyncio.Task | None = None
        # B82: other DB-held lease ledgers (credential reservations, endpoint
        # slots) renewed by this replica's one loop. Each never raises.
        self._renewers: list[Callable[[], object]] = []

    def add_renewer(self, renew: Callable[[], object]) -> None:
        """Renew another lease ledger on this limiter's schedule."""
        self._renewers.append(renew)

    async def _now(self, session) -> float:
        """Epoch seconds from the database's clock (the test hook overrides)."""
        return await db_now(session, self._clock)

    @staticmethod
    def _tpm_charges(app_id: str, now: float, since: float):
        """Every TPM charge: each in-flight row (unreleased, unexpired) with
        its estimate, whatever its `admitted_at`; each released row whose
        charge (`charged_at`, else `admitted_at` for a pre-column row) is in
        the window, with its reconciled tokens."""
        released = AdmissionLease.released_at.is_not(None)
        when = func.coalesce(AdmissionLease.charged_at, AdmissionLease.admitted_at)
        return (select(AdmissionLease.released_at, AdmissionLease.charged_at,
                       AdmissionLease.admitted_at, AdmissionLease.tokens)
                .where(AdmissionLease.application_id == app_id,
                       or_(and_(~released, AdmissionLease.lease_until > now),
                           and_(released, when >= since))))

    # --- admission -------------------------------------------------------

    async def admit(self, app_id: str, request_id: str, limits: AdmissionLimits,
                    *, tokens: int) -> AdmissionTicket | None:
        """Admit one request or raise. None when the app has no limit (no
        store access at all). `tokens` is the admission estimate charged
        against `max_tpm`."""
        if not limits.active:
            return None
        tokens = max(0, int(tokens))
        if limits.max_tpm is not None and tokens > limits.max_tpm:
            raise AdmissionRejected(
                LIMIT_TPM, int(self._window),
                f"request too large for this application's token rate limit: "
                f"estimated {tokens} tokens (prompt + output estimate), "
                f"max_tpm {limits.max_tpm}. "
                "It can never fit; raise max_tpm or send a smaller request.")
        for attempt in (1, 2):
            try:
                return await self._admit_once(app_id, request_id, limits, tokens)
            except AdmissionRejected:
                raise
            except IntegrityError:
                # Lost the race to create the app's lock row: retry once.
                if attempt == 2:
                    raise AdmissionUnavailable("admission lock row contention")
            except Exception as e:
                raise AdmissionUnavailable(type(e).__name__) from e
        raise AdmissionUnavailable("unreachable")  # pragma: no cover

    async def _admit_once(self, app_id: str, request_id: str,
                          limits: AdmissionLimits, tokens: int) -> AdmissionTicket:
        async with self._db.session() as s:
            locked = await s.execute(
                update(AdmissionState).where(AdmissionState.application_id == app_id)
                .values(seq=AdmissionState.seq + 1))
            if locked.rowcount == 0:
                await s.execute(insert(AdmissionState).values(
                    application_id=app_id, seq=1))
            now = await self._now(s)
            since = now - self._window
            await s.execute(delete(AdmissionLease).where(
                AdmissionLease.application_id == app_id, *self._dead(now)))
            if limits.max_concurrent is not None:
                live = (await s.execute(select(func.count()).where(
                    AdmissionLease.application_id == app_id,
                    AdmissionLease.released_at.is_(None),
                    AdmissionLease.lease_until > now))).scalar_one()
                if live >= limits.max_concurrent:
                    raise AdmissionRejected(
                        LIMIT_CONCURRENCY, CONCURRENCY_RETRY_AFTER_S,
                        f"too many requests in flight for this application "
                        f"(max_concurrent {limits.max_concurrent})")
            if limits.max_rpm is not None:
                times = (await s.execute(
                    select(AdmissionLease.admitted_at)
                    .where(AdmissionLease.application_id == app_id,
                           AdmissionLease.admitted_at >= since)
                    .order_by(AdmissionLease.admitted_at.asc()))).scalars().all()
                if len(times) >= limits.max_rpm:
                    oldest = times[len(times) - limits.max_rpm]
                    raise AdmissionRejected(
                        LIMIT_RPM, _ceil_s(oldest + self._window - now),
                        f"rate limit exceeded for this application "
                        f"(max_rpm {limits.max_rpm})")
            if limits.max_tpm is not None:
                rows = (await s.execute(self._tpm_charges(app_id, now, since))).all()
                in_flight = sum(int(r.tokens or 0) for r in rows if r.released_at is None)
                charged = sorted(
                    (r.charged_at if r.charged_at is not None else r.admitted_at,
                     int(r.tokens or 0))
                    for r in rows if r.released_at is not None)
                used = in_flight + sum(t for _, t in charged)
                if used + tokens > limits.max_tpm:
                    # Only released charges leave the window on a schedule; if
                    # they cannot free enough, the wait is on in-flight leases.
                    need = used + tokens - limits.max_tpm
                    retry, freed = INFLIGHT_RETRY_AFTER_S, 0
                    for ts, t in charged:
                        freed += t
                        if freed >= need:
                            retry = _ceil_s(ts + self._window - now)
                            break
                    raise AdmissionRejected(
                        LIMIT_TPM, retry,
                        f"token rate limit exceeded for this application "
                        f"(max_tpm {limits.max_tpm}; {used} charged in the last "
                        f"minute or in flight, this request estimated at {tokens})")
            await s.execute(insert(AdmissionLease).values(
                request_id=request_id, application_id=app_id, admitted_at=now,
                tokens=tokens, lease_until=now + self._ttl, released_at=None,
                charged_at=None, replica_id=self._replica))
            await s.commit()
        ticket = AdmissionTicket(self, app_id, request_id, now,
                                 reconcile=limits.max_tpm is not None, tokens=tokens)
        self._held.add(ticket)
        return ticket

    # --- release / renewal -------------------------------------------------

    async def _release(self, ticket: AdmissionTicket) -> None:
        self._held.discard(ticket)
        try:
            async with self._db.session() as s:
                now = await self._now(s)
                values: dict = {"released_at": now, "charged_at": now}
                if ticket.reconcile:
                    estimate = (await s.execute(
                        select(AdmissionLease.tokens)
                        .where(AdmissionLease.request_id == ticket.request_id))
                    ).scalar_one_or_none()
                    if estimate is None:          # row already pruned
                        estimate = ticket.tokens
                    usage = (await s.execute(
                        select(UsageRecord.status, UsageRecord.reason,
                               UsageRecord.total_tokens)
                        .where(UsageRecord.application_id == ticket.app_id,
                               UsageRecord.request_id == ticket.request_id))).all()
                    values["tokens"] = reconciled_tokens(int(estimate or 0), usage)
                res = await s.execute(update(AdmissionLease)
                                      .where(AdmissionLease.request_id == ticket.request_id)
                                      .values(**values))
                if res.rowcount == 0 and values.get("tokens", 0) > 0:
                    # A late release: the lease lapsed and was pruned while the
                    # request ran (e.g. this replica stalled past the TTL).
                    # Re-insert it released, so its tokens still count.
                    await s.execute(insert(AdmissionLease).values(
                        request_id=ticket.request_id, application_id=ticket.app_id,
                        admitted_at=ticket.admitted_at, tokens=values["tokens"],
                        lease_until=now, released_at=now, charged_at=now,
                        replica_id=self._replica))
                await s.commit()
        except Exception:
            # The ticket has left the held set, so its lease is no longer
            # renewed and the slot expires within one lease TTL.
            log.warning("admission release failed for %s (lease expires in %ss)",
                        ticket.request_id, int(self._ttl), exc_info=True)

    def _dead(self, now: float) -> tuple:
        return self._dead_at(now, self._window)

    @staticmethod
    def _dead_at(now: float, window: float) -> tuple:
        """Rows nothing counts any more: out of the RPM window, and either
        released with their charge out of the TPM window, or a lapsed lease."""
        since = now - window
        released = AdmissionLease.released_at.is_not(None)
        return (AdmissionLease.admitted_at < since,
                or_(and_(released, or_(AdmissionLease.charged_at.is_(None),
                                       AdmissionLease.charged_at < since)),
                    and_(~released, AdmissionLease.lease_until < now)))

    async def renew(self) -> int:
        """Push the lease of every ticket this replica holds (and has held
        for less than `max_hold_s`) one TTL forward, then -- in a separate
        transaction, so a failed prune never loses a renewal -- prune dead
        rows. Returns the number renewed. Never raises."""
        renewed = 0
        try:
            async with self._db.session() as s:
                now = await self._now(s)
                ids = [t.request_id for t in list(self._held)
                       if not t.released and now - t.admitted_at < self._max_hold]
                if ids:
                    await s.execute(update(AdmissionLease)
                                    .where(AdmissionLease.request_id.in_(ids),
                                           AdmissionLease.released_at.is_(None))
                                    .values(lease_until=now + self._ttl))
                    await s.commit()
                renewed = len(ids)
        except Exception:
            log.warning("admission lease renewal failed", exc_info=True)
            return 0
        try:
            await self._prune(now)
        except Exception:
            log.warning("admission ledger prune failed", exc_info=True)
        return renewed

    @classmethod
    def _prune_stmt(cls, now: float, window: float, dialect: str):
        """Delete dead rows across apps. On Postgres the rows are chosen with
        `FOR UPDATE SKIP LOCKED`: the prune never waits on a row an admit's
        per-app delete holds, so the two cannot deadlock (a skipped row goes
        next round). SQLite serializes writers, so it needs nothing."""
        dead = cls._dead_at(now, window)
        if dialect != "postgresql":
            return delete(AdmissionLease).where(*dead)
        victims = (select(AdmissionLease.request_id).where(*dead)
                   .with_for_update(skip_locked=True).scalar_subquery())
        return delete(AdmissionLease).where(AdmissionLease.request_id.in_(victims))

    async def _prune(self, now: float) -> None:
        async with self._db.session() as s:
            dialect = s.get_bind().dialect.name
            await s.execute(self._prune_stmt(now, self._window, dialect))
            await s.commit()

    async def release_all(self) -> None:
        """Shutdown: release every ticket this replica still holds."""
        for t in list(self._held):
            await t.release()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
            self._task = None
        await self.release_all()

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self._renew_every)
            await self.renew()
            for renew in list(self._renewers):
                try:
                    await renew()
                except Exception:
                    log.warning("lease renewal hook failed", exc_info=True)

    # --- reads (tests, admin) ---------------------------------------------

    async def in_flight(self, app_id: str) -> int:
        async with self._db.session() as s:
            now = await self._now(s)
            return int((await s.execute(select(func.count()).where(
                AdmissionLease.application_id == app_id,
                AdmissionLease.released_at.is_(None),
                AdmissionLease.lease_until > now))).scalar_one())

    async def window_tokens(self, app_id: str) -> int:
        """What `max_tpm` currently counts for the app (see the module doc)."""
        async with self._db.session() as s:
            now = await self._now(s)
            rows = (await s.execute(
                self._tpm_charges(app_id, now, now - self._window))).all()
            return sum(int(r.tokens or 0) for r in rows)


def reconciled_tokens(estimate: int, usage_rows) -> int:
    """The TPM charge a released request keeps, from its usage rows
    (`(status, reason, total_tokens)`):

    - no usage row: the estimate (nothing says it was cheaper);
    - a served (`ok`) row: the metered total, or the estimate if that is 0
      (the meter's stash failed);
    - only pre-dispatch refusals with no tokens: 0 (nothing reached a backend);
    - anything else (cancelled, error/timeout, refused after a backend call):
      max(metered, estimate) -- a backend may have done the work.
    """
    if not usage_rows:
        return estimate
    metered = sum(int(r[2] or 0) for r in usage_rows)
    if any(r[0] == "ok" for r in usage_rows):
        # A served row with 0 tokens means the meter's stash failed, not that
        # the call was free: keep the estimate.
        return metered if metered > 0 else estimate
    if all(r[0] == "rejected" and r[1] in PRE_DISPATCH_REASONS and not r[2]
           for r in usage_rows):
        return 0
    return max(metered, estimate)


async def release_shielded(ticket: AdmissionTicket | None,
                           pending: set | None = None) -> None:
    """Release `ticket` even if the caller is being cancelled: the release
    runs as its own task, and a cancellation of the caller leaves it running
    to completion. `pending` keeps a reference until it finishes."""
    if ticket is None or ticket.released:
        return
    task = asyncio.ensure_future(ticket.release())
    if pending is not None:
        pending.add(task)
        task.add_done_callback(pending.discard)
    await asyncio.shield(task)
