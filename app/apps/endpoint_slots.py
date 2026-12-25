"""B82: per-endpoint concurrency admission, shared across apps and replicas.

An onboarded endpoint with `max_concurrent` accepts at most that many backend
calls in flight at once, counted across every application and every replica.
The gateway acquires a slot right before it dispatches to such an endpoint and
releases it when the call ends (`app/gateway/gateway.py`); a full endpoint is
endpoint STATE for that request -- the router moves to the next eligible
candidate, never relaxing eligibility.

Same shared-DB machinery as B59 (`app/apps/admission.py`): two tables
(`endpoint_slot_state`, one lock row per endpoint; `endpoint_slots`, one row
per held slot), each acquisition one transaction whose first statement is an
UPDATE of the endpoint's lock row, the DATABASE's clock, and 60 s leases
renewed by the replica's one renewal loop, so a crashed replica's slots lapse.
Releasing deletes the row.

Fail closed: a store error while acquiring raises `AdmissionUnavailable`; the
gateway treats that endpoint as at capacity. An endpoint with no limit never
touches the store. Content-free: slugs, ids, times.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Callable

from sqlalchemy import delete, func, insert, select, update
from sqlalchemy.exc import IntegrityError

from app.apps.admission import LEASE_TTL_S, MAX_HOLD_S, AdmissionUnavailable, db_now
from app.apps.models import EndpointSlot, EndpointSlotState

log = logging.getLogger("serving.admission")

#: Retry-After on a request no endpoint had capacity for.
CAPACITY_RETRY_AFTER_S = 1


class Slot:
    def __init__(self, slots: "EndpointSlots", slug: str, request_id: str,
                 slot_id: str, acquired_at: float) -> None:
        self._slots = slots
        self.slug = slug
        self.request_id = request_id
        self.slot_id = slot_id
        self.acquired_at = acquired_at
        self.released = False

    async def release(self) -> None:
        await self._slots.release(self)


class RequestSlots:
    """Every slot one request holds, released together -- the route's
    backstop on every exit path (a stream body that was never iterated never
    runs the gateway's own release)."""

    def __init__(self, slots: "EndpointSlots", request_id: str) -> None:
        self._slots = slots
        self.request_id = request_id
        self.released = False

    @property
    def held(self) -> bool:
        return bool(self._slots._by_request.get(self.request_id))

    async def release(self) -> None:
        for slot in list(self._slots._by_request.get(self.request_id, ())):
            await self._slots.release(slot)


class EndpointSlots:
    def __init__(self, db, replica_id: str, *, lease_ttl_s: float = LEASE_TTL_S,
                 max_hold_s: float = MAX_HOLD_S,
                 clock: Callable[[], float] | None = None) -> None:
        self._db = db
        self._replica = replica_id[:32]
        self._ttl = lease_ttl_s
        self._max_hold = max_hold_s
        self._clock = clock
        self._by_request: dict[str, set[Slot]] = {}
        self._pending: set = set()   # cancelled acquisitions being undone

    def request_handle(self, request_id: str) -> RequestSlots:
        return RequestSlots(self, request_id)

    async def acquire(self, slug: str, request_id: str, limit: int) -> Slot | None:
        """A slot on `slug`, or None when it already has `limit` in flight.
        Raises `AdmissionUnavailable` on a store error (fail closed).

        Shielded: a cancel between the commit and the in-memory registration
        would leave a slot row nothing renews or releases (it would block the
        endpoint for a lease TTL). The work finishes and its slot is released."""
        task = asyncio.ensure_future(self._acquire_retrying(slug, request_id, limit))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            task.add_done_callback(self._undo_cancelled)
            raise

    def _undo_cancelled(self, task: "asyncio.Future") -> None:
        if task.cancelled() or task.exception() is not None or task.result() is None:
            return
        undo = asyncio.ensure_future(self.release(task.result()))
        self._pending.add(undo)
        undo.add_done_callback(self._pending.discard)

    async def _acquire_retrying(self, slug: str, request_id: str, limit: int) -> Slot | None:
        for attempt in (1, 2):
            try:
                return await self._acquire_once(slug, request_id, int(limit))
            except IntegrityError:
                if attempt == 2:
                    raise AdmissionUnavailable("endpoint lock row contention")
            except Exception as e:
                raise AdmissionUnavailable(type(e).__name__) from e
        raise AdmissionUnavailable("unreachable")  # pragma: no cover

    async def _acquire_once(self, slug: str, request_id: str, limit: int) -> Slot | None:
        async with self._db.session() as s:
            locked = await s.execute(
                update(EndpointSlotState).where(EndpointSlotState.slug == slug)
                .values(seq=EndpointSlotState.seq + 1))
            if locked.rowcount == 0:
                await s.execute(insert(EndpointSlotState).values(slug=slug, seq=1))
            now = await db_now(s, self._clock)
            await s.execute(delete(EndpointSlot).where(
                EndpointSlot.slug == slug, EndpointSlot.lease_until <= now))
            live = (await s.execute(select(func.count()).where(
                EndpointSlot.slug == slug))).scalar_one()
            if live >= limit:
                await s.commit()
                return None
            slot_id = uuid.uuid4().hex
            await s.execute(insert(EndpointSlot).values(
                slot_id=slot_id, slug=slug, request_id=request_id, acquired_at=now,
                lease_until=now + self._ttl, replica_id=self._replica))
            await s.commit()
        slot = Slot(self, slug, request_id, slot_id, now)
        self._by_request.setdefault(request_id, set()).add(slot)
        return slot

    async def release(self, slot: Slot | None) -> None:
        """Idempotent, never raises. A failed delete leaves the row to lapse
        within one lease TTL (it is no longer renewed)."""
        if slot is None or slot.released:
            return
        slot.released = True
        held = self._by_request.get(slot.request_id)
        if held is not None:
            held.discard(slot)
            if not held:
                self._by_request.pop(slot.request_id, None)
        try:
            async with self._db.session() as s:
                await s.execute(delete(EndpointSlot).where(
                    EndpointSlot.slot_id == slot.slot_id))
                await s.commit()
        except Exception:
            log.warning("endpoint slot release failed for %s on %s (lapses in %ss)",
                        slot.request_id, slot.slug, int(self._ttl), exc_info=True)

    async def renew(self) -> int:
        """Push every held slot's lease one TTL forward. Never raises."""
        if not self._by_request:
            return 0
        try:
            async with self._db.session() as s:
                now = await db_now(s, self._clock)
                ids = [sl.slot_id for held in list(self._by_request.values())
                       for sl in list(held)
                       if not sl.released and now - sl.acquired_at < self._max_hold]
                if ids:
                    await s.execute(update(EndpointSlot)
                                    .where(EndpointSlot.slot_id.in_(ids))
                                    .values(lease_until=now + self._ttl))
                    await s.commit()
                return len(ids)
        except Exception:
            log.warning("endpoint slot renewal failed", exc_info=True)
            return 0

    async def release_all(self) -> None:
        for held in list(self._by_request.values()):
            for sl in list(held):
                await self.release(sl)

    async def in_use(self, slug: str) -> int:
        async with self._db.session() as s:
            now = await db_now(s, self._clock)
            return int((await s.execute(select(func.count()).where(
                EndpointSlot.slug == slug, EndpointSlot.lease_until > now))).scalar_one())
