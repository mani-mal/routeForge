"""B82: a per-credential spend cap, enforced atomically across replicas.

A token issued with `max_spend_usd` may spend at most that much over its
lifetime. Before a request of a capped token is dispatched, the request's
WORST CASE is reserved (`app/api/routes.py::_credential_worst_case` computes
it); after it ends -- on every exit path -- the reservation is replaced by
what the meter recorded for it (`settled_cost`). A request is admitted only if
settled spend + every in-flight reservation + its own worst case fits the cap,
so concurrent requests on one token can never overshoot it together.

The store is the deployment's own database, like B59's admission ledger
(`app/apps/admission.py`), and reuses its machinery: two tables
(`app/apps/models.py`) -- `credential_spend`, one lock + settled-spend row per
token, and `credential_reservations`, one row per in-flight request -- each
reservation and settlement one transaction whose FIRST statement is an UPDATE
of the token's lock row, timestamps from the DATABASE's clock (`db_now`), and
reservations held as leases renewed by the replica's one renewal loop. A
reservation whose lease lapsed (its replica died mid-request) is settled at its
FULL amount by the next reservation on that token: nothing says it was cheaper.

Fail closed (CLAUDE.md rule 5): a store error while reserving raises
`AdmissionUnavailable` (the route's 503). A token with no cap never touches
the store. Content-free: ids, amounts, times.
"""
from __future__ import annotations

import asyncio
import logging
import math
import weakref
from typing import Callable, Iterable

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.apps.admission import (
    LEASE_TTL_S, MAX_HOLD_S, PRE_DISPATCH_REASONS, AdmissionUnavailable, db_now,
)
from app.apps.models import (
    CredentialReservation, CredentialSpend, RoutingOutcome, UsageRecord,
)

log = logging.getLogger("serving.admission")

#: Retry-After when only this token's in-flight reservations stand in the way.
INFLIGHT_RETRY_AFTER_S = 5
#: The output part of the worst case when the client sets no output cap.
CREDENTIAL_OUTPUT_BOUND = 32_768
#: The largest cap a token may be issued with (USD).
MAX_CREDENTIAL_SPEND_USD = 1_000_000.0
_EPS = 1e-12


class CapExhausted(Exception):
    """The request does not fit the credential's cap. `permanent` when
    waiting cannot help (settled spend reached the cap, or this request's
    worst case alone exceeds what is left); else `retry_after` seconds."""

    def __init__(self, message: str, *, permanent: bool,
                 retry_after: int | None = None) -> None:
        super().__init__(message)
        self.message = message
        self.permanent = permanent
        self.retry_after = retry_after


def _money(v: float) -> str:
    return f"${v:.6f}".rstrip("0").rstrip(".") if v < 1 else f"${v:.2f}"


def settled_cost(reserved: float, floor: float, usage_rows, *,
                 failed_attempts: int = 0, refused_attempts: int = 0,
                 attempt: float | None = None, semantic_hit: bool = False,
                 dispatched: bool = True, stream_failed_attempts: int = 0,
                 stream_estimate_usd: float = 0.0, guard_unknown: bool = False,
                 guard_reserved: float = 0.0, guard_metered_usd: float = 0.0,
                 usage_write_failed: bool = False) -> float:
    """What a finished request keeps against its credential, from its usage
    rows (`(status, reason, cost_usd, total_tokens, semantic_cache_saved_usd)`)
    and its backend calls the meter never saw (the gateway meters only calls
    that return):

    - `failed_attempts`: calls dispatched and then cancelled, or that failed
      after sending -- output cost unknown, so each keeps `attempt`, one
      call's full worst case (prompt + output cap at the highest reachable
      prices; the whole reservation when unknown);
    - `refused_attempts`: calls whose failure shows no output was generated
      (B147's `prompt_may_have_been_billed` false: never connected, a 4xx
      refusal) -- each keeps `floor`, one call's prompt at the highest
      reachable input price.

    - `stream_failed_attempts`: real-token streams that ended without their
      terminal chunk. Each keeps one `attempt` IN PLACE OF its partial
      estimate (`stream_estimate_usd`, already in the metered cost), never
      both -- or the estimate, if it is higher.

    - `guard_unknown`: a content-guard call was dispatched and then timed
      out, was cancelled, or failed after it may have been billed. On every
      branch the metered guard spend (rows' 6th field, `guard_cost_usd`) is
      replaced by the whole guard part of the reservation (`guard_reserved`);
      a branch that already keeps the full reservation is unchanged.
    - `guard_metered_usd`: the guard spend the request metered (from its
      settlement box, not a row). With no usage row and no model call it is
      what is kept -- or the whole guard part when the guard's cost is
      unknown or `usage_write_failed` (a swallowed usage-row write: the row
      that would have carried the spend is missing).

    Then, by usage rows:

    - none: the full reservation (the meter failed: nothing says it was
      cheaper) -- unless no backend call was ever started (`dispatched`
      False: a pinned-model or policy-gate refusal writes no row), then 0;
    - a served (`ok`) row with tokens: the metered cost, even if $0 (a
      zero-priced endpoint), plus the unmetered calls;
    - a served row with 0 tokens: the meter's stash failed (B59's finding) --
      the full reservation, unless the request was a semantic-cache hit
      (`semantic_hit`, or a row with `semantic_cache_saved_usd > 0`), which
      made no model call and keeps its metered cost;
    - only refusal reasons from `PRE_DISPATCH_REASONS`: the metered cost plus
      the unmetered calls -- normally 0; a content-guard call that ran, or a
      call that failed before an output-guard block, is kept;
    - anything else (an error, a timeout, a cancellation, a refusal after a
      backend call): max(metered + the unmetered calls, `floor`).
    """
    rows = list(usage_rows)
    guard_metered = sum(float((r[5] if len(r) > 5 else 0.0) or 0.0) for r in rows)

    def guarded(x: float) -> float:
        if not guard_unknown:
            return x
        # Never below what was metered: max(metered guard, reserved guard).
        return x - min(guard_metered, x) + max(guard_metered, float(guard_reserved))

    if not rows:
        if dispatched:
            return float(reserved)
        # No model call and no usage row. The guard's metered spend is owed;
        # when its cost is unknown, or the row carrying it failed to write,
        # the guard part of the reservation -- never below what was metered.
        metered_guard = max(0.0, float(guard_metered_usd or 0.0))
        if guard_unknown or usage_write_failed:
            return max(metered_guard, float(guard_reserved))
        return metered_guard
    per_call = float(reserved) if attempt is None else float(attempt)
    metered = sum(float(r[2] or 0.0) for r in rows)
    if stream_failed_attempts > 0:
        est = min(max(0.0, float(stream_estimate_usd)), metered)
        metered = metered - est + max(est, int(stream_failed_attempts) * per_call)
    unmetered = (max(0, int(failed_attempts)) * per_call
                 + max(0, int(refused_attempts)) * float(floor))
    served = [r for r in rows if r[0] == "ok"]
    if served:
        hit = semantic_hit or any(float((r[4] if len(r) > 4 else 0.0) or 0.0) > 0
                                  for r in served)
        tokens = sum(int((r[3] if len(r) > 3 else 0) or 0) for r in served)
        if tokens <= 0 and not hit:
            return float(reserved)
        return guarded(metered + unmetered)
    if all(r[0] == "rejected" and r[1] in PRE_DISPATCH_REASONS for r in rows):
        # Normally 0 + 0. But a refusal can follow unmetered calls (a call
        # timed out after sending, the failover was served, then the output
        # guard blocked it): those calls are still kept.
        return guarded(metered + unmetered)
    return guarded(max(metered + unmetered, float(floor)))


class Reservation:
    """One reserved request. `release()` settles it; idempotent, never raises."""

    def __init__(self, ledger: "CredentialLedger", token_id: str, request_id: str,
                 reserved: float, floor: float, admitted_at: float,
                 attempt: float | None = None) -> None:
        self._ledger = ledger
        self.token_id = token_id
        self.request_id = request_id
        self.reserved = reserved
        self.floor = floor
        self.admitted_at = admitted_at
        self.released = False
        # Set by the route: how many backend calls failed after they may have
        # been billed (read at settlement, so a stream's late failures count).
        # One backend call's full worst case (prompt + output cap): what a
        # call with unknown output keeps. None = unknown: the reservation.
        self.attempt = attempt
        self.failed_attempts: Callable[[], int] = lambda: 0
        # Set by the route: calls whose failure shows nothing was generated
        # (each keeps `floor`).
        self.refused_attempts: Callable[[], int] = lambda: 0
        # Set by the route: (streams that ended without a terminal chunk,
        # their estimate already metered).
        self.failed_streams: Callable[[], tuple[int, float]] = lambda: (0, 0.0)
        # The content guard's part of `reserved`, and (set by the route) did
        # a guard call end with an unknown cost?
        self.guard_reserved = 0.0
        self.guard_unknown: Callable[[], bool] = lambda: False
        self.guard_metered: Callable[[], float] = lambda: 0.0
        self.usage_write_failed: Callable[[], bool] = lambda: False
        # Set by the route: did any backend call start? Defaults to True
        # (unknown counts as dispatched: the safe side for a cap).
        self.dispatched: Callable[[], bool] = lambda: True

    async def release(self) -> None:
        if self.released:
            return
        self.released = True
        await self._ledger._settle(self)


class CredentialLedger:
    def __init__(self, db, replica_id: str, *, lease_ttl_s: float = LEASE_TTL_S,
                 max_hold_s: float = MAX_HOLD_S,
                 clock: Callable[[], float] | None = None) -> None:
        self._db = db
        self._replica = replica_id[:32]
        self._ttl = lease_ttl_s
        self._max_hold = max_hold_s
        self._clock = clock
        self._held: "weakref.WeakSet[Reservation]" = weakref.WeakSet()
        self._pending: set = set()   # cancelled reservations being undone

    async def _lock(self, s, token_id: str) -> None:
        locked = await s.execute(
            update(CredentialSpend).where(CredentialSpend.token_id == token_id)
            .values(seq=CredentialSpend.seq + 1))
        if locked.rowcount == 0:
            await s.execute(insert(CredentialSpend).values(
                token_id=token_id, spent_usd=0.0, seq=1))

    async def reserve(self, token_id: str, request_id: str, *, cap: float,
                      amount: float, floor: float,
                      attempt: float | None = None,
                      guard: float = 0.0) -> Reservation:
        """Reserve `amount` USD of `token_id`'s `cap` for `request_id`, or
        raise `CapExhausted` (over the cap) / `AdmissionUnavailable` (store
        error: fail closed)."""
        amount, floor = max(0.0, float(amount)), max(0.0, float(floor))
        per_call = None if attempt is None else min(max(0.0, float(attempt)), amount)
        # Shielded: a cancel landing between the commit and the in-memory
        # registration would leave a reservation row nothing renews or
        # settles. The work finishes; whatever it reserved is released at 0.
        task = asyncio.ensure_future(self._reserve_retrying(
            token_id, request_id, cap, amount, floor, per_call, guard))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(self._undo_cancelled)
            raise

    def _undo_cancelled(self, task: "asyncio.Future") -> None:
        if task.cancelled() or task.exception() is not None:
            return
        res = task.result()
        res.dispatched = lambda: False      # nothing was sent: settles at 0
        undo = asyncio.ensure_future(res.release())
        self._pending.add(undo)
        undo.add_done_callback(self._pending.discard)

    async def _reserve_retrying(self, token_id: str, request_id: str, cap: float,
                                amount: float, floor: float,
                                per_call: float | None,
                                guard: float = 0.0) -> Reservation:
        for try_no in (1, 2):
            try:
                res = await self._reserve_once(token_id, request_id, cap, amount, floor)
                res.attempt = per_call
                res.guard_reserved = min(max(0.0, float(guard)), amount)
                return res
            except CapExhausted:
                raise
            except IntegrityError:
                if try_no == 2:   # lost the race to create the lock row twice
                    raise AdmissionUnavailable("credential lock row contention")
            except Exception as e:
                raise AdmissionUnavailable(type(e).__name__) from e
        raise AdmissionUnavailable("unreachable")  # pragma: no cover

    async def _reserve_once(self, token_id: str, request_id: str, cap: float,
                            amount: float, floor: float) -> Reservation:
        async with self._db.session() as s:
            await self._lock(s, token_id)
            now = await db_now(s, self._clock)
            # A lapsed lease: its replica stopped renewing it mid-request.
            # Settle it at its full worst case and drop it.
            lapsed = (await s.execute(
                select(func.coalesce(func.sum(CredentialReservation.reserved_usd), 0.0))
                .where(CredentialReservation.token_id == token_id,
                       CredentialReservation.lease_until <= now))).scalar_one()
            if lapsed:
                await s.execute(update(CredentialSpend)
                                .where(CredentialSpend.token_id == token_id)
                                .values(spent_usd=CredentialSpend.spent_usd + float(lapsed)))
            await s.execute(delete(CredentialReservation).where(
                CredentialReservation.token_id == token_id,
                CredentialReservation.lease_until <= now))
            spent = float((await s.execute(
                select(CredentialSpend.spent_usd)
                .where(CredentialSpend.token_id == token_id))).scalar_one() or 0.0)
            held = float((await s.execute(
                select(func.coalesce(func.sum(CredentialReservation.reserved_usd), 0.0))
                .where(CredentialReservation.token_id == token_id))).scalar_one() or 0.0)
            refusal = None
            if spent + _EPS >= cap:
                refusal = CapExhausted(
                    f"this API token has reached its spend cap (max_spend_usd "
                    f"{_money(cap)}; {_money(spent)} spent). Issue a new token.",
                    permanent=True)
            elif spent + amount > cap + _EPS:
                refusal = CapExhausted(
                    f"this request's worst-case cost ({_money(amount)}: every "
                    f"failover attempt at the highest reachable price and the "
                    f"full output cap) exceeds what is left of this API token's "
                    f"spend cap ({_money(cap - spent)} of max_spend_usd "
                    f"{_money(cap)}). Send a smaller max_tokens, or issue a new token.",
                    permanent=True)
            elif spent + held + amount > cap + _EPS:
                refusal = CapExhausted(
                    f"this API token's spend cap is held by requests in flight "
                    f"(max_spend_usd {_money(cap)}; {_money(spent)} spent, "
                    f"{_money(held)} reserved, this request's worst case "
                    f"{_money(amount)}). Retry when they finish.",
                    permanent=False, retry_after=INFLIGHT_RETRY_AFTER_S)
            if refusal is not None:
                await s.commit()   # keep the lapsed-lease settlement
                raise refusal
            await s.execute(insert(CredentialReservation).values(
                request_id=request_id, token_id=token_id, reserved_usd=amount,
                floor_usd=min(floor, amount), admitted_at=now,
                lease_until=now + self._ttl, replica_id=self._replica))
            await s.commit()
        res = Reservation(self, token_id, request_id, amount, min(floor, amount), now)
        self._held.add(res)
        return res

    async def _settle(self, res: Reservation) -> None:
        self._held.discard(res)
        try:
            async with self._db.session() as s:
                await self._lock(s, res.token_id)
                usage = (await s.execute(
                    select(UsageRecord.status, UsageRecord.reason, UsageRecord.cost_usd,
                           UsageRecord.total_tokens, UsageRecord.semantic_cache_saved_usd,
                           UsageRecord.guard_cost_usd)
                    .where(UsageRecord.request_id == res.request_id))).all()
                hit = bool((await s.execute(
                    select(RoutingOutcome.cache_hit)
                    .where(RoutingOutcome.request_id == res.request_id))
                ).scalar_one_or_none())
                try:
                    failed = int(res.failed_attempts() or 0)
                    refused = int(res.refused_attempts() or 0)
                    streams, stream_est = res.failed_streams()
                    guard_unknown = bool(res.guard_unknown())
                    guard_metered = float(res.guard_metered() or 0.0)
                    write_failed = bool(res.usage_write_failed())
                except Exception:
                    # Unknown: settle at the reservation (the safe side).
                    failed, refused, res.attempt = 1, 0, None
                    streams, stream_est, guard_unknown = 0, 0.0, True
                    guard_metered, write_failed = 0.0, True
                try:
                    dispatched = bool(res.dispatched())
                except Exception:
                    dispatched = True
                gone = await s.execute(delete(CredentialReservation).where(
                    CredentialReservation.request_id == res.request_id))
                if gone.rowcount:
                    # rowcount 0: the lease lapsed and another reservation
                    # already settled it at its full amount -- add nothing.
                    charge = settled_cost(res.reserved, res.floor, usage,
                                          failed_attempts=failed,
                                          refused_attempts=refused,
                                          attempt=res.attempt, semantic_hit=hit,
                                          stream_failed_attempts=int(streams or 0),
                                          stream_estimate_usd=float(stream_est or 0.0),
                                          guard_unknown=guard_unknown,
                                          guard_reserved=res.guard_reserved,
                                          guard_metered_usd=guard_metered,
                                          usage_write_failed=write_failed,
                                          dispatched=dispatched)
                    await s.execute(update(CredentialSpend)
                                    .where(CredentialSpend.token_id == res.token_id)
                                    .values(spent_usd=CredentialSpend.spent_usd + charge))
                await s.commit()
        except Exception:
            # Out of the held set: no longer renewed, so the reservation lapses
            # within one lease TTL and is then settled at its full amount.
            log.warning("credential settlement failed for %s (settles at its "
                        "reservation within %ss)", res.request_id, int(self._ttl),
                        exc_info=True)

    async def renew(self) -> int:
        """Push the lease of every reservation this replica holds (for less
        than `max_hold_s`) one TTL forward. Never raises."""
        if not any(not r.released for r in list(self._held)):
            return 0
        try:
            async with self._db.session() as s:
                now = await db_now(s, self._clock)
                ids = [r.request_id for r in list(self._held)
                       if not r.released and now - r.admitted_at < self._max_hold]
                if ids:
                    await s.execute(update(CredentialReservation)
                                    .where(CredentialReservation.request_id.in_(ids))
                                    .values(lease_until=now + self._ttl))
                    await s.commit()
                return len(ids)
        except Exception:
            log.warning("credential reservation renewal failed", exc_info=True)
            return 0

    async def release_all(self) -> None:
        for r in list(self._held):
            await r.release()

    async def spend(self, token_ids: Iterable[str]) -> dict[str, tuple[float, float]]:
        """token id -> (settled spend, live reserved) for display. Tokens with
        no ledger row read (0, 0)."""
        ids = list(token_ids)
        out = {t: (0.0, 0.0) for t in ids}
        if not ids:
            return out
        async with self._db.session() as s:
            now = await db_now(s, self._clock)
            spent = dict((await s.execute(
                select(CredentialSpend.token_id, CredentialSpend.spent_usd)
                .where(CredentialSpend.token_id.in_(ids)))).all())
            reserved = dict((await s.execute(
                select(CredentialReservation.token_id,
                       func.sum(CredentialReservation.reserved_usd))
                .where(CredentialReservation.token_id.in_(ids),
                       CredentialReservation.lease_until > now)
                .group_by(CredentialReservation.token_id))).all())
            # A lapsed reservation is already owed at its full amount (the
            # next admission on the token settles it): show it as spent.
            lapsed = dict((await s.execute(
                select(CredentialReservation.token_id,
                       func.sum(CredentialReservation.reserved_usd))
                .where(CredentialReservation.token_id.in_(ids),
                       CredentialReservation.lease_until <= now)
                .group_by(CredentialReservation.token_id))).all())
        for t in ids:
            out[t] = (float(spent.get(t) or 0.0) + float(lapsed.get(t) or 0.0),
                      float(reserved.get(t) or 0.0))
        return out


def valid_cap(v: float | None) -> float | None:
    """The validator `TokenIn.max_spend_usd` uses: None, or a finite positive
    amount no larger than `MAX_CREDENTIAL_SPEND_USD`."""
    if v is None:
        return None
    v = float(v)
    if not math.isfinite(v) or v <= 0 or v > MAX_CREDENTIAL_SPEND_USD:
        raise ValueError(f"max_spend_usd must be a finite amount in (0, "
                         f"{MAX_CREDENTIAL_SPEND_USD:.0f}] USD")
    return v

