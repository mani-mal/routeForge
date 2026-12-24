"""B59: per-application admission limits, shared across replicas.

Three per-app limits, each null = no limit (`app_policies`):

- `max_rpm`        -- requests admitted in the last 60 s;
- `max_tpm`        -- tokens charged in the last 60 s: the admission estimate
                      of the prompt, reconciled on release to what the meter
                      recorded for the request (`usage_records.total_tokens`);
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

Fail closed (CLAUDE.md rule 5): any store error at admission raises
`AdmissionUnavailable`, which the route turns into a 503. An app with no limit
set never touches the store. Content-free throughout: ids, counts, times.
"""
from __future__ import annotations

import asyncio
import logging
import math
import time
import weakref
from dataclasses import dataclass
from typing import Callable

from sqlalchemy import delete, func, insert, select, update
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
UNAVAILABLE_RETRY_AFTER_S = 5

LIMIT_RPM = "rpm"
LIMIT_TPM = "tpm"
LIMIT_CONCURRENCY = "concurrency"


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
                 admitted_at: float, reconcile: bool) -> None:
        self._limiter = limiter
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
                 clock: Callable[[], float] = time.time) -> None:
        self._db = db
        self._replica = replica_id[:32]
        self._window = window_s
        self._ttl = lease_ttl_s
        self._renew_every = renew_interval_s
        self._max_hold = max_hold_s
        self._clock = clock
        self._held: "weakref.WeakSet[AdmissionTicket]" = weakref.WeakSet()
        self._task: asyncio.Task | None = None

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
                f"estimated {tokens} prompt tokens, max_tpm {limits.max_tpm}. "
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
            now = self._clock()
            since = now - self._window
            await s.execute(delete(AdmissionLease).where(
                AdmissionLease.application_id == app_id,
                AdmissionLease.admitted_at < since,
                (AdmissionLease.released_at.is_not(None))
                | (AdmissionLease.lease_until < now)))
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
            if limits.max_rpm is not None or limits.max_tpm is not None:
                rows = (await s.execute(
                    select(AdmissionLease.admitted_at, AdmissionLease.tokens)
                    .where(AdmissionLease.application_id == app_id,
                           AdmissionLease.admitted_at >= since)
                    .order_by(AdmissionLease.admitted_at.asc()))).all()
                if limits.max_rpm is not None and len(rows) >= limits.max_rpm:
                    oldest = rows[len(rows) - limits.max_rpm].admitted_at
                    raise AdmissionRejected(
                        LIMIT_RPM, _ceil_s(oldest + self._window - now),
                        f"rate limit exceeded for this application "
                        f"(max_rpm {limits.max_rpm})")
                if limits.max_tpm is not None:
                    used = sum(int(r.tokens or 0) for r in rows)
                    if used + tokens > limits.max_tpm:
                        need = used + tokens - limits.max_tpm
                        freed, at = 0, now + self._window
                        for r in rows:
                            freed += int(r.tokens or 0)
                            if freed >= need:
                                at = r.admitted_at + self._window
                                break
                        raise AdmissionRejected(
                            LIMIT_TPM, _ceil_s(at - now),
                            f"token rate limit exceeded for this application "
                            f"(max_tpm {limits.max_tpm}; {used} used in the last "
                            f"minute, this request estimated at {tokens})")
            await s.execute(insert(AdmissionLease).values(
                request_id=request_id, application_id=app_id, admitted_at=now,
                tokens=tokens, lease_until=now + self._ttl, released_at=None,
                replica_id=self._replica))
            await s.commit()
        ticket = AdmissionTicket(self, app_id, request_id, now,
                                 reconcile=limits.max_tpm is not None)
        self._held.add(ticket)
        return ticket

    # --- release / renewal -------------------------------------------------

    async def _release(self, ticket: AdmissionTicket) -> None:
        self._held.discard(ticket)
        values: dict = {"released_at": self._clock()}
        if ticket.reconcile:
            metered = (select(func.sum(UsageRecord.total_tokens))
                       .where(UsageRecord.application_id == ticket.app_id,
                              UsageRecord.request_id == ticket.request_id)
                       .scalar_subquery())
            values["tokens"] = func.coalesce(metered, AdmissionLease.tokens)
        try:
            async with self._db.session() as s:
                await s.execute(update(AdmissionLease)
                                .where(AdmissionLease.request_id == ticket.request_id)
                                .values(**values))
                await s.commit()
        except Exception:
            # The ticket has left the held set, so its lease is no longer
            # renewed and the slot expires within one lease TTL.
            log.warning("admission release failed for %s (lease expires in %ss)",
                        ticket.request_id, int(self._ttl), exc_info=True)

    async def renew(self) -> int:
        """Push the lease of every ticket this replica holds (and has held
        for less than `max_hold_s`) one TTL forward; prune dead rows. Returns
        the number renewed. Never raises."""
        now = self._clock()
        ids = [t.request_id for t in list(self._held)
               if not t.released and now - t.admitted_at < self._max_hold]
        try:
            async with self._db.session() as s:
                if ids:
                    await s.execute(update(AdmissionLease)
                                    .where(AdmissionLease.request_id.in_(ids),
                                           AdmissionLease.released_at.is_(None))
                                    .values(lease_until=now + self._ttl))
                await s.execute(delete(AdmissionLease).where(
                    AdmissionLease.admitted_at < now - 2 * self._window,
                    (AdmissionLease.released_at.is_not(None))
                    | (AdmissionLease.lease_until < now)))
                await s.commit()
        except Exception:
            log.warning("admission lease renewal failed", exc_info=True)
            return 0
        return len(ids)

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

    # --- reads (tests, admin) ---------------------------------------------

    async def in_flight(self, app_id: str) -> int:
        now = self._clock()
        async with self._db.session() as s:
            return int((await s.execute(select(func.count()).where(
                AdmissionLease.application_id == app_id,
                AdmissionLease.released_at.is_(None),
                AdmissionLease.lease_until > now))).scalar_one())

    async def window_tokens(self, app_id: str) -> int:
        since = self._clock() - self._window
        async with self._db.session() as s:
            return int((await s.execute(select(
                func.coalesce(func.sum(AdmissionLease.tokens), 0)).where(
                AdmissionLease.application_id == app_id,
                AdmissionLease.admitted_at >= since))).scalar_one())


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
