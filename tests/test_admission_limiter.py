"""B59: the DB-backed admission limiter (`app/apps/admission.py`) on its own.

Two `Database` instances on one SQLite file stand in for two replicas: every
limit must hold across them, a crashed replica's concurrency slots must
expire, and a store error must fail closed.
"""
from __future__ import annotations

import asyncio
import gc
import uuid

import pytest

from app.apps import store
from app.apps.admission import (
    AdmissionLimiter, AdmissionLimits, AdmissionRejected, AdmissionUnavailable,
)
from app.apps.db import Database


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rid() -> str:
    return f"req-{uuid.uuid4().hex}"


async def _db(url: str, app_ids=("acme",)) -> Database:
    db = Database(url=url)
    async with db.session() as s:
        for a in app_ids:
            if await s.get(store.Application, a) is None:
                await store.create_application(s, app_id=a, name=a)
        await s.commit()
    return db


@pytest.fixture
def url(tmp_path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"


def run(coro):
    return asyncio.run(coro)


def test_no_limits_never_touches_the_store(url):
    async def go():
        db = await _db(url)
        lim = AdmissionLimiter(db, "r1")
        await db.dispose()   # any DB access now would raise
        assert await lim.admit("acme", _rid(), AdmissionLimits(), tokens=10) is None
    run(go())


def test_rpm_is_shared_across_two_replicas(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock)
        b = AdmissionLimiter(await _db(url), "r2", clock=clock)
        lim = AdmissionLimits(max_rpm=2)
        t1 = await a.admit("acme", _rid(), lim, tokens=1)
        t2 = await b.admit("acme", _rid(), lim, tokens=1)
        await t1.release(); await t2.release()
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=1)
        assert ei.value.limit == "rpm"
        # The oldest row leaves the window 60 s after it was admitted.
        clock.t += 15
        with pytest.raises(AdmissionRejected) as ei:
            await b.admit("acme", _rid(), lim, tokens=1)
        assert ei.value.retry_after == 45
        clock.t += 46
        assert await b.admit("acme", _rid(), lim, tokens=1) is not None
    run(go())


def test_rpm_survives_a_restart(url):
    async def go():
        clock = Clock()
        lim = AdmissionLimits(max_rpm=1)
        a = AdmissionLimiter(await _db(url), "r1", clock=clock)
        await (await a.admit("acme", _rid(), lim, tokens=1)).release()
        fresh = AdmissionLimiter(await _db(url), "r1-restarted", clock=clock)
        with pytest.raises(AdmissionRejected):
            await fresh.admit("acme", _rid(), lim, tokens=1)
    run(go())


def test_concurrency_is_shared_and_released(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock)
        b = AdmissionLimiter(await _db(url), "r2", clock=clock)
        lim = AdmissionLimits(max_concurrent=1)
        held = await a.admit("acme", _rid(), lim, tokens=1)
        with pytest.raises(AdmissionRejected) as ei:
            await b.admit("acme", _rid(), lim, tokens=1)
        assert ei.value.limit == "concurrency" and ei.value.retry_after == 1
        assert await b.in_flight("acme") == 1
        await held.release()
        await held.release()   # idempotent
        assert await b.in_flight("acme") == 0
        assert await b.admit("acme", _rid(), lim, tokens=1) is not None
    run(go())


def test_concurrent_admissions_never_over_admit(url):
    """Eight admissions race across two replicas for three slots."""
    async def go():
        a = AdmissionLimiter(await _db(url), "r1")
        b = AdmissionLimiter(await _db(url), "r2")
        lim = AdmissionLimits(max_concurrent=3)

        async def one(lim_obj):
            try:
                return await lim_obj.admit("acme", _rid(), lim, tokens=1)
            except AdmissionRejected:
                return None
        got = await asyncio.gather(*[one(a if i % 2 else b) for i in range(8)])
        assert sum(t is not None for t in got) == 3
        assert await a.in_flight("acme") == 3
    run(go())


def test_crashed_replica_slots_expire_with_the_lease(url):
    async def go():
        clock = Clock()
        crashed = AdmissionLimiter(await _db(url), "r1", clock=clock, lease_ttl_s=60)
        alive = AdmissionLimiter(await _db(url), "r2", clock=clock, lease_ttl_s=60)
        lim = AdmissionLimits(max_concurrent=1)
        await crashed.admit("acme", _rid(), lim, tokens=1)   # never released
        clock.t += 59
        with pytest.raises(AdmissionRejected):
            await alive.admit("acme", _rid(), lim, tokens=1)
        clock.t += 2
        assert await alive.admit("acme", _rid(), lim, tokens=1) is not None
    run(go())


def test_renewal_keeps_a_live_slot_and_stops_after_max_hold(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock, lease_ttl_s=60,
                             max_hold_s=300)
        lim = AdmissionLimits(max_concurrent=1)
        held = await a.admit("acme", _rid(), lim, tokens=1)
        for _ in range(4):           # 4 x 50 s, renewed each time
            clock.t += 50
            await a.renew()
            assert await a.in_flight("acme") == 1
        clock.t += 50                # 250 s held
        await a.renew()
        clock.t += 61                # past max_hold: renewal stopped, lease lapses
        await a.renew()
        assert await a.in_flight("acme") == 0
        await held.release()
    run(go())


def test_a_dropped_ticket_stops_renewing(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock, lease_ttl_s=60)
        lim = AdmissionLimits(max_concurrent=1)
        await a.admit("acme", _rid(), lim, tokens=1)   # reference dropped (a bug)
        gc.collect()
        clock.t += 50
        await a.renew()
        clock.t += 11
        assert await a.in_flight("acme") == 0
    run(go())


def test_tpm_charges_the_estimate_and_reconciles_to_the_usage_row(url):
    async def go():
        clock = Clock()
        db = await _db(url)
        a = AdmissionLimiter(db, "r1", clock=clock)
        lim = AdmissionLimits(max_tpm=1000)
        rid = _rid()
        t = await a.admit("acme", rid, lim, tokens=900)
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=200)
        assert ei.value.limit == "tpm" and ei.value.retry_after == 5   # blocked by an in-flight lease
        # The backend billed 300 tokens in all: reconcile frees 600.
        async with db.session() as s:
            await store.record_usage(
                s, application_id="acme", request_id=rid, model="m", provider="onprem",
                tier="cheap", prompt_tokens=250, completion_tokens=50, total_tokens=300,
                cost_usd=0.0, baseline_usd=0.0, latency_ms=1.0, sensitivity="public",
                onprem_only=False)
            await s.commit()
        await t.release()
        assert await a.window_tokens("acme") == 300
        assert await a.admit("acme", _rid(), lim, tokens=700) is not None
    run(go())


def test_tpm_with_no_usage_row_keeps_the_estimate(url):
    async def go():
        a = AdmissionLimiter(await _db(url), "r1")
        t = await a.admit("acme", _rid(), AdmissionLimits(max_tpm=1000), tokens=400)
        await t.release()
        assert await a.window_tokens("acme") == 400
    run(go())


def test_a_request_larger_than_max_tpm_can_never_fit(url):
    async def go():
        a = AdmissionLimiter(await _db(url), "r1")
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), AdmissionLimits(max_tpm=100), tokens=101)
        return ei
    ei = run(go())
    assert ei.value.limit == "tpm" and ei.value.retry_after == 60
    assert "101" in ei.value.message and "100" in ei.value.message


def test_tpm_retry_after_is_when_enough_tokens_leave_the_window(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock)
        lim = AdmissionLimits(max_tpm=100)
        await (await a.admit("acme", _rid(), lim, tokens=40)).release()
        clock.t += 10
        await (await a.admit("acme", _rid(), lim, tokens=40)).release()
        clock.t += 10
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=50)   # needs 30 freed: the first row
        assert ei.value.retry_after == 40
    run(go())


def test_limits_are_per_application(url):
    async def go():
        a = AdmissionLimiter(await _db(url, ("acme", "other")), "r1")
        lim = AdmissionLimits(max_concurrent=1)
        await a.admit("acme", _rid(), lim, tokens=1)
        assert await a.admit("other", _rid(), lim, tokens=1) is not None
    run(go())


def test_store_error_fails_closed(url):
    async def go():
        db = await _db(url)
        a = AdmissionLimiter(db, "r1")
        await db.engine.dispose()

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        a._db = Broken()
        with pytest.raises(AdmissionUnavailable):
            await a.admit("acme", _rid(), AdmissionLimits(max_rpm=5), tokens=1)
    run(go())


def test_release_error_is_swallowed_and_the_lease_stops_renewing(url):
    async def go():
        clock = Clock()
        db = await _db(url)
        a = AdmissionLimiter(db, "r1", clock=clock, lease_ttl_s=60)
        t = await a.admit("acme", _rid(), AdmissionLimits(max_concurrent=1), tokens=1)
        real = a._db

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        a._db = Broken()
        await t.release()            # must not raise
        a._db = real
        clock.t += 50
        await a.renew()              # the ticket is no longer held: not renewed
        clock.t += 11
        assert await a.in_flight("acme") == 0
    run(go())


# --- fix wave: refund rule, charge time, DB clock, renew/prune split --------

async def _usage(db, rid, *, status="ok", reason=None, total=0):
    async with db.session() as s:
        await store.record_usage(
            s, application_id="acme", request_id=rid, model="m", provider="onprem",
            tier="cheap", prompt_tokens=total, completion_tokens=0, total_tokens=total,
            cost_usd=0.0, baseline_usd=0.0, latency_ms=1.0, sensitivity="public",
            onprem_only=False, status=status, reason=reason)
        await s.commit()


async def _lease_tokens(db, rid):
    from app.apps.models import AdmissionLease
    async with db.session() as s:
        return (await s.get(AdmissionLease, rid)).tokens


@pytest.mark.parametrize("status,reason,total,expected", [
    ("cancelled", None, 10, 400),        # cancel after dispatch keeps the estimate
    ("error", None, 0, 400),             # a 504 / backend failure keeps the estimate
    ("rejected", "verify_failed", 900, 900),   # served then refused: the larger
    ("rejected", "content_blocked", 0, 0),     # guard refusal before dispatch refunds
    ("rejected", "budget", 0, 0),              # budget refusal before dispatch refunds
    ("rejected", "no_eligible", 0, 0),         # router refusal before dispatch refunds
    ("ok", None, 120, 120),                    # served: the metered total
    ("ok", None, 0, 400),                      # served, meter stash failed: estimate
])
def test_release_reconciles_by_what_was_dispatched(url, status, reason, total, expected):
    async def go():
        db = await _db(url)
        a = AdmissionLimiter(db, "r1")
        rid = _rid()
        t = await a.admit("acme", rid, AdmissionLimits(max_tpm=1000), tokens=400)
        await _usage(db, rid, status=status, reason=reason, total=total)
        await t.release()
        return await _lease_tokens(db, rid)
    assert run(go()) == expected


def test_a_long_streams_tokens_count_in_the_minute_it_finished(url):
    """Admitted at t0 with a small estimate, finished at t0+90 having used
    900 tokens: those 900 count against the minute after t0+90, not t0's."""
    async def go():
        clock = Clock()
        db = await _db(url)
        a = AdmissionLimiter(db, "r1", clock=clock, lease_ttl_s=600)
        lim = AdmissionLimits(max_tpm=1000)
        rid = _rid()
        t = await a.admit("acme", rid, lim, tokens=100)
        clock.t += 90
        await _usage(db, rid, total=900)
        await t.release()
        clock.t += 1
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=200)
        assert ei.value.limit == "tpm" and ei.value.retry_after == 59
        clock.t += 60
        assert await a.admit("acme", _rid(), lim, tokens=200) is not None
    run(go())


def test_an_in_flight_lease_counts_its_estimate_for_as_long_as_it_is_in_flight(url):
    """In flight = unreleased and unexpired: its estimate counts whatever its
    `admitted_at`; Retry-After is the fixed in-flight value, since the window
    cannot predict a release."""
    from app.apps.admission import INFLIGHT_RETRY_AFTER_S

    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock, lease_ttl_s=600)
        lim = AdmissionLimits(max_tpm=1000)
        held = await a.admit("acme", _rid(), lim, tokens=900)
        clock.t += 61
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=200)
        assert ei.value.limit == "tpm" and ei.value.retry_after == INFLIGHT_RETRY_AFTER_S
        await held.release()                 # no usage row: keeps 900, at release
        clock.t += 61
        assert await a.admit("acme", _rid(), lim, tokens=200) is not None
    run(go())


def test_three_long_streams_block_a_fourth_request_while_they_run(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock, lease_ttl_s=600)
        lim = AdmissionLimits(max_tpm=1000)
        start, streams = clock.t, []
        for _ in range(3):
            streams.append(await a.admit("acme", _rid(), lim, tokens=300))
            clock.t += 1
        clock.t = start + 70                 # all three still running
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=200)
        assert ei.value.limit == "tpm"
        for t in streams:
            await t.release()
    run(go())


def test_retry_after_uses_the_window_when_released_charges_suffice(url):
    """Blocked by a mix: if released charges leaving the window free enough,
    Retry-After is when they leave; in-flight leases are never counted on."""
    async def go():
        clock = Clock()
        db = await _db(url)
        a = AdmissionLimiter(db, "r1", clock=clock, lease_ttl_s=600)
        lim = AdmissionLimits(max_tpm=1000)
        await a.admit("acme", _rid(), lim, tokens=300)          # stays in flight
        rid = _rid()
        done = await a.admit("acme", rid, lim, tokens=600)
        await _usage(db, rid, total=600)
        await done.release()                                    # charged at t0
        clock.t += 10
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), lim, tokens=200)
        assert ei.value.retry_after == 50
    run(go())


def test_timestamps_come_from_the_database_clock(url):
    """No clock injected: lease times are the DB's own `now` (read in the
    admission transaction), not the replica's wall clock."""
    import time as _time

    from app.apps.models import AdmissionLease

    async def go():
        db = await _db(url)
        a = AdmissionLimiter(db, "r1")
        assert a._clock is None            # the injectable clock is a test hook only
        rid = _rid()
        t = await a.admit("acme", rid, AdmissionLimits(max_concurrent=1), tokens=1)
        await t.release()
        async with db.session() as s:
            row = await s.get(AdmissionLease, rid)
            from sqlalchemy import text
            db_now = (await s.execute(text(
                "SELECT (julianday('now') - 2440587.5) * 86400.0"))).scalar_one()
        return row, db_now
    row, db_now = run(go())
    assert abs(row.admitted_at - db_now) < 5 and abs(db_now - _time.time()) < 5
    assert row.released_at >= row.admitted_at and row.charged_at == row.released_at


def test_renewal_commits_even_if_the_prune_fails(url):
    async def go():
        clock = Clock()
        a = AdmissionLimiter(await _db(url), "r1", clock=clock, lease_ttl_s=60)
        held = await a.admit("acme", _rid(), AdmissionLimits(max_concurrent=1), tokens=1)

        async def boom(now):
            raise RuntimeError("prune failed")
        a._prune = boom
        clock.t += 50
        assert await a.renew() == 1
        clock.t += 50
        assert await a.in_flight("acme") == 1   # renewed despite the prune error
        await held.release()
    run(go())


def test_a_late_release_after_prune_still_charges_its_tokens(url):
    """The lease expired and was pruned before the request ended: release
    re-inserts a released row so the reconciled tokens still count."""
    async def go():
        clock = Clock()
        db = await _db(url)
        a = AdmissionLimiter(db, "r1", clock=clock, lease_ttl_s=60)
        lim = AdmissionLimits(max_tpm=1000)
        rid = _rid()
        t = await a.admit("acme", rid, lim, tokens=100)
        a._held.discard(t)                    # stop renewing: let it lapse
        clock.t += 200
        await a._prune(clock())
        assert await a.window_tokens("acme") == 0
        await _usage(db, rid, total=800)
        await t.release()
        assert await a.window_tokens("acme") == 800
        with pytest.raises(AdmissionRejected):
            await a.admit("acme", _rid(), lim, tokens=300)
    run(go())


def test_a_late_release_with_nothing_to_charge_inserts_nothing(url):
    from app.apps.models import AdmissionLease

    async def go():
        clock = Clock()
        db = await _db(url)
        a = AdmissionLimiter(db, "r1", clock=clock, lease_ttl_s=60)
        rid = _rid()
        t = await a.admit("acme", rid, AdmissionLimits(max_tpm=1000), tokens=100)
        a._held.discard(t)
        clock.t += 200
        await a._prune(clock())
        await _usage(db, rid, status="rejected", reason="budget", total=0)
        await t.release()
        async with db.session() as s:
            return await s.get(AdmissionLease, rid)
    assert run(go()) is None


def test_prune_skips_rows_locked_by_an_admit_on_postgres():
    """Cross-app prune must never wait on (and so never deadlock with) an
    admit's per-app delete: on Postgres it deletes only the rows it could lock
    without waiting."""
    from sqlalchemy.dialects import postgresql, sqlite

    stmt = AdmissionLimiter._prune_stmt(1000.0, 60.0, "postgresql")
    sql = str(stmt.compile(dialect=postgresql.dialect()))
    assert "FOR UPDATE SKIP LOCKED" in sql
    lite = str(AdmissionLimiter._prune_stmt(1000.0, 60.0, "sqlite")
               .compile(dialect=sqlite.dialect()))
    assert "FOR UPDATE" not in lite


def test_a_prune_failure_never_fails_an_admit(url):
    async def go():
        a = AdmissionLimiter(await _db(url), "r1")

        async def boom(now):
            raise RuntimeError("deadlock detected")
        a._prune = boom
        await a.renew()
        assert await a.admit("acme", _rid(), AdmissionLimits(max_tpm=1000),
                             tokens=10) is not None
    run(go())


def test_never_fit_message_names_the_whole_estimate(url):
    async def go():
        a = AdmissionLimiter(await _db(url), "r1")
        with pytest.raises(AdmissionRejected) as ei:
            await a.admit("acme", _rid(), AdmissionLimits(max_tpm=100), tokens=500)
        return ei.value.message
    msg = run(go())
    assert "estimated 500 tokens (prompt + output estimate)" in msg
