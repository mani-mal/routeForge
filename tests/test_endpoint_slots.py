"""B82: per-endpoint concurrency slots (`app/apps/endpoint_slots.py`) on their own.

Two `Database` instances on one SQLite file stand in for two replicas: an
endpoint's limit holds across every app and replica, concurrent acquisitions
never over-admit, a crashed replica's slots lapse with their lease, a
request's slots are released by its handle, and a store error fails closed.
"""
from __future__ import annotations

import asyncio

import pytest

from app.apps.admission import AdmissionUnavailable
from app.apps.db import Database
from app.apps.endpoint_slots import EndpointSlots


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


@pytest.fixture
def url(tmp_path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"


def run(coro):
    return asyncio.run(coro)


def test_limit_is_shared_across_replicas_and_released(url):
    async def go():
        a, b = EndpointSlots(Database(url=url), "ra"), EndpointSlots(Database(url=url), "rb")
        s1 = await a.acquire("m", "req-1", 2)
        s2 = await b.acquire("m", "req-2", 2)
        assert s1 and s2
        assert await a.acquire("m", "req-3", 2) is None
        assert await b.in_use("m") == 2
        await a.release(s1)
        assert await b.acquire("m", "req-3", 2) is not None
    run(go())


def test_limits_are_per_endpoint(url):
    async def go():
        slots = EndpointSlots(Database(url=url), "r")
        assert await slots.acquire("m1", "req-1", 1)
        assert await slots.acquire("m2", "req-1", 1)
        assert await slots.acquire("m1", "req-2", 1) is None
    run(go())


def test_concurrent_acquisitions_never_over_admit(url):
    async def go():
        dbs = [Database(url=url), Database(url=url)]
        for db in dbs:
            await db.ensure_ready()   # schema first; then race on the ledger
        reps = [EndpointSlots(db, f"r{i}") for i, db in enumerate(dbs)]
        got = await asyncio.gather(*(reps[i % 2].acquire("m", f"req-{i}", 3)
                                     for i in range(10)))
        assert sum(1 for g in got if g is not None) == 3
    run(go())


def test_a_crashed_replicas_slots_lapse_with_the_lease(url):
    async def go():
        clock = Clock()
        dead = EndpointSlots(Database(url=url), "dead", clock=clock)
        assert await dead.acquire("m", "req-1", 1)
        live = EndpointSlots(Database(url=url), "live", clock=clock)
        assert await live.acquire("m", "req-2", 1) is None
        clock.t += 61
        assert await live.acquire("m", "req-2", 1) is not None
    run(go())


def test_renewal_keeps_a_held_slot(url):
    async def go():
        clock = Clock()
        slots = EndpointSlots(Database(url=url), "r", clock=clock)
        held = await slots.acquire("m", "req-1", 1)
        clock.t += 40
        assert await slots.renew() == 1
        clock.t += 40
        other = EndpointSlots(Database(url=url), "o", clock=clock)
        assert await other.acquire("m", "req-2", 1) is None
        assert held
    run(go())


def test_the_request_handle_releases_every_slot_it_holds(url):
    async def go():
        slots = EndpointSlots(Database(url=url), "r")
        h = slots.request_handle("req-1")
        assert not h.held
        await slots.acquire("m1", "req-1", 1)
        await slots.acquire("m2", "req-1", 1)
        assert h.held
        await h.release()
        assert not h.held
        assert await slots.in_use("m1") == 0 and await slots.in_use("m2") == 0
        await h.release()   # idempotent
    run(go())


def test_release_is_idempotent_and_never_raises(url):
    async def go():
        slots = EndpointSlots(Database(url=url), "r")
        s = await slots.acquire("m", "req-1", 1)
        await slots.release(s)
        await slots.release(s)

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        s2 = await slots.acquire("m", "req-2", 1)
        slots._db = Broken()
        await slots.release(s2)     # swallowed: the lease lapses
    run(go())


def test_store_error_fails_closed(url):
    async def go():
        slots = EndpointSlots(Database(url=url), "r")

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        slots._db = Broken()
        with pytest.raises(AdmissionUnavailable):
            await slots.acquire("m", "req-1", 1)
    run(go())


# --- fix wave ---------------------------------------------------------------------

def test_a_cancel_during_the_acquire_commit_leaves_no_untracked_slot(url, monkeypatch):
    from sqlalchemy.ext.asyncio import AsyncSession
    state = {"armed": False}
    entered, go_on = None, None
    real = AsyncSession.commit

    async def commit(sess):
        out = await real(sess)
        if state["armed"]:          # committed; the caller is still awaiting
            state["armed"] = False
            entered.set()
            await go_on.wait()
        return out
    monkeypatch.setattr(AsyncSession, "commit", commit)

    async def go():
        nonlocal entered, go_on
        entered, go_on = asyncio.Event(), asyncio.Event()
        db = Database(url=url)
        await db.ensure_ready()
        slots = EndpointSlots(db, "r1")
        await slots.release(await slots.acquire("m", "req-0", 5))   # lock row
        state["armed"] = True
        task = asyncio.create_task(slots.acquire("m", "req-1", 5))
        await entered.wait()
        task.cancel()
        go_on.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        assert await slots.in_use("m") == 0
        assert slots._by_request == {}
    run(go())


def test_renewal_does_not_touch_the_db_when_nothing_is_held(url):
    async def go():
        db = Database(url=url)
        slots = EndpointSlots(db, "r1")

        opened = []

        def boom():
            opened.append(True)
            raise AssertionError("opened a session with nothing held")
        db.session = boom
        assert await slots.renew() == 0
        assert opened == []
    run(go())
