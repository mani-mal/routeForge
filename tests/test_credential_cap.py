"""B82: the per-credential spend ledger (`app/apps/credential_cap.py`) on its own.

Two `Database` instances on one SQLite file stand in for two replicas: the cap
must hold across them, concurrent reservations on one token must never
overshoot, a crashed replica's reservation must settle (at its full amount),
and a store error must fail closed.
"""
from __future__ import annotations

import asyncio
import uuid

import pytest

from app.apps import store
from app.apps.admission import AdmissionUnavailable
from app.apps.credential_cap import (
    CapExhausted, CredentialLedger, settled_cost,
)
from app.apps.db import Database


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _rid() -> str:
    return f"req-{uuid.uuid4().hex}"


async def _db(url: str) -> tuple[Database, str]:
    db = Database(url=url)
    async with db.session() as s:
        if await s.get(store.Application, "acme") is None:
            await store.create_application(s, app_id="acme", name="acme")
        tok = await store.add_token(s, application_id="acme", raw_token=f"rf_live_{uuid.uuid4().hex}",
                                    max_spend_usd=1.0)
        await s.commit()
        return db, tok.id


async def _usage(db, request_id: str, *, status="ok", reason=None, cost=0.0):
    async with db.session() as s:
        await store.record_usage(
            s, application_id="acme", request_id=request_id, model="m", provider="onprem",
            tier="cheap", prompt_tokens=1, completion_tokens=1, total_tokens=2,
            cost_usd=cost, baseline_usd=0.0, latency_ms=1.0, sensitivity="public",
            onprem_only=False, status=status, reason=reason)
        await s.commit()


@pytest.fixture
def url(tmp_path) -> str:
    return f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}"


def run(coro):
    return asyncio.run(coro)


def test_reserve_then_settle_to_the_metered_cost(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        rid = _rid()
        res = await led.reserve(tok, rid, cap=1.0, amount=0.4, floor=0.01)
        assert await led.spend([tok]) == {tok: (0.0, 0.4)}
        await _usage(db, rid, cost=0.07)
        await res.release()
        assert await led.spend([tok]) == {tok: (pytest.approx(0.07), 0.0)}
        await res.release()   # idempotent: never charged twice
        assert (await led.spend([tok]))[tok][0] == pytest.approx(0.07)
    run(go())


def test_in_flight_reservations_block_until_they_settle(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        held = await led.reserve(tok, _rid(), cap=1.0, amount=0.7, floor=0.0)
        with pytest.raises(CapExhausted) as ei:
            await led.reserve(tok, _rid(), cap=1.0, amount=0.4, floor=0.0)
        assert ei.value.permanent is False and ei.value.retry_after == 5
        await _usage(db, held.request_id, cost=0.1)
        await held.release()
        assert await led.reserve(tok, _rid(), cap=1.0, amount=0.4, floor=0.0)
    run(go())


def test_spent_at_cap_is_permanent(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        res = await led.reserve(tok, _rid(), cap=1.0, amount=1.0, floor=0.0)
        await _usage(db, res.request_id, cost=1.0)
        await res.release()
        with pytest.raises(CapExhausted) as ei:
            await led.reserve(tok, _rid(), cap=1.0, amount=0.0001, floor=0.0)
        assert ei.value.permanent is True and ei.value.retry_after is None
        assert "max_spend_usd" in ei.value.message
    run(go())


def test_a_worst_case_larger_than_what_is_left_is_permanent(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        with pytest.raises(CapExhausted) as ei:
            await led.reserve(tok, _rid(), cap=1.0, amount=1.5, floor=0.0)
        assert ei.value.permanent is True
        assert "max_tokens" in ei.value.message
    run(go())


def test_shared_across_two_replicas(url):
    async def go():
        db_a, tok = await _db(url)
        db_b = Database(url=url)
        a, b = CredentialLedger(db_a, "ra"), CredentialLedger(db_b, "rb")
        await a.reserve(tok, _rid(), cap=1.0, amount=0.6, floor=0.0)
        with pytest.raises(CapExhausted):
            await b.reserve(tok, _rid(), cap=1.0, amount=0.6, floor=0.0)
    run(go())


def test_concurrent_reservations_never_overshoot(url):
    async def go():
        db_a, tok = await _db(url)
        db_b = Database(url=url)
        leds = [CredentialLedger(db_a, "ra"), CredentialLedger(db_b, "rb")]

        async def one(i):
            try:
                return await leds[i % 2].reserve(tok, _rid(), cap=1.0, amount=0.3, floor=0.0)
            except CapExhausted:
                return None
        got = await asyncio.gather(*(one(i) for i in range(10)))
        assert sum(1 for g in got if g is not None) == 3
    run(go())


# Usage rows as `_settle` reads them: (status, reason, cost_usd, total_tokens,
# semantic_cache_saved_usd).
@pytest.mark.parametrize("rows,expected", [
    ([], 0.5),                                                # nothing metered: worst case
    ([("ok", None, 0.02, 30, 0.0)], 0.02),                    # served: the meter
    ([("ok", None, 0.0, 30, 0.0)], 0.0),                      # a zero-priced endpoint is free
    ([("ok", None, 0.0, 0, 0.0)], 0.5),                       # 0 tokens: the stash failed
    ([("ok", None, 0.0, 0, 0.01)], 0.0),                      # a semantic-cache hit is free
    ([("rejected", "budget", 0.0, 0, 0.0)], 0.0),             # refused before dispatch
    ([("rejected", "no_eligible", 0.03, 0, 0.0)], 0.03),      # guard spend kept
    ([("error", None, 0.0, 0, 0.0)], 0.05),                   # failed after dispatch: floor
    ([("error", None, 0.2, 10, 0.0)], 0.2),                   # ... or the meter if higher
    ([("cancelled", None, 0.01, 5, 0.0)], 0.05),
    ([("rejected", "verify_failed", 0.08, 9, 0.0)], 0.08),
])
def test_settled_cost_follows_what_was_dispatched(rows, expected):
    assert settled_cost(0.5, 0.05, rows) == pytest.approx(expected)


def test_no_usage_row_and_nothing_dispatched_settles_to_zero():
    """A refusal that writes no usage row (a pinned-model or policy-gate
    refusal) and never reached a backend keeps nothing; with an attempt
    started, a missing row means the meter failed: the full reservation."""
    assert settled_cost(0.5, 0.05, [], dispatched=False) == 0.0
    assert settled_cost(0.5, 0.05, [], dispatched=True) == 0.5


def test_failed_attempts_before_a_served_one_keep_their_full_attempt_worst_case():
    """Two attempts reached a backend and failed after sending (unmetered,
    output unknown) before the third served: each keeps one attempt's full
    worst case -- prompt plus output cap -- on top of the meter."""
    rows = [("ok", None, 0.02, 30, 0.0)]
    assert settled_cost(0.5, 0.05, rows, failed_attempts=2, attempt=0.1) == pytest.approx(0.22)


def test_refused_attempts_keep_only_the_prompt_floor():
    """A failure that shows no output was generated (a connect error, a 4xx
    refusal: B147's `prompt_may_have_been_billed` false) keeps the prompt-only
    floor."""
    rows = [("ok", None, 0.02, 30, 0.0)]
    assert settled_cost(0.5, 0.05, rows, refused_attempts=2, attempt=0.1) == pytest.approx(0.12)


def test_failed_attempts_on_an_errored_request_add_up():
    rows = [("error", None, 0.0, 0, 0.0)]
    assert settled_cost(0.5, 0.05, rows, failed_attempts=3, attempt=0.1) == pytest.approx(0.3)
    assert settled_cost(0.5, 0.05, rows, refused_attempts=3, attempt=0.1) == pytest.approx(0.15)


def test_a_cancelled_dispatched_call_keeps_its_output_part():
    """A call dispatched and then cancelled (client disconnect): its output
    cost is unknown, so it keeps the full attempt, not the prompt floor."""
    rows = [("cancelled", None, 0.0, 0, 0.0)]
    assert settled_cost(0.5, 0.05, rows, failed_attempts=1, attempt=0.125) == pytest.approx(0.125)


def test_an_unknown_attempt_cost_defaults_to_the_reservation():
    rows = [("error", None, 0.0, 0, 0.0)]
    assert settled_cost(0.5, 0.05, rows, failed_attempts=1) == pytest.approx(0.5)


def test_settlement_reads_the_attempt_hooks(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        res = await led.reserve(tok, _rid(), cap=1.0, amount=0.5, floor=0.05, attempt=0.1)
        res.failed_attempts = lambda: 2
        res.refused_attempts = lambda: 1
        await _usage(db, res.request_id, cost=0.02)
        await res.release()
        assert (await led.spend([tok]))[tok][0] == pytest.approx(0.02 + 0.2 + 0.05)
    run(go())


def test_an_ok_row_with_zero_tokens_keeps_the_reservation(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        res = await led.reserve(tok, _rid(), cap=1.0, amount=0.5, floor=0.05)
        async with db.session() as s:
            await store.record_usage(
                s, application_id="acme", request_id=res.request_id, model="m",
                provider="onprem", tier="cheap", prompt_tokens=0, completion_tokens=0,
                total_tokens=0, cost_usd=0.0, baseline_usd=0.0, latency_ms=1.0,
                sensitivity="public", onprem_only=False)
            await s.commit()
        await res.release()
        assert (await led.spend([tok]))[tok][0] == pytest.approx(0.5)
    run(go())


def test_a_crashed_replicas_reservation_settles_at_its_full_amount(url):
    async def go():
        db, tok = await _db(url)
        clock = Clock()
        dead = CredentialLedger(db, "dead", clock=clock)
        await dead.reserve(tok, _rid(), cap=1.0, amount=0.4, floor=0.0)
        clock.t += 61   # its lease lapses: nobody renewed it
        live = CredentialLedger(db, "live", clock=clock)
        await live.reserve(tok, _rid(), cap=1.0, amount=0.1, floor=0.0)
        spent, reserved = (await live.spend([tok]))[tok]
        assert spent == pytest.approx(0.4) and reserved == pytest.approx(0.1)
    run(go())


def test_a_late_settlement_of_a_lapsed_reservation_adds_nothing(url):
    async def go():
        db, tok = await _db(url)
        clock = Clock()
        slow = CredentialLedger(db, "slow", clock=clock)
        res = await slow.reserve(tok, _rid(), cap=1.0, amount=0.4, floor=0.0)
        clock.t += 61
        other = CredentialLedger(db, "other", clock=clock)
        await other.reserve(tok, _rid(), cap=1.0, amount=0.1, floor=0.0)   # settles it at 0.4
        await _usage(db, res.request_id, cost=0.05)
        await res.release()
        assert (await other.spend([tok]))[tok][0] == pytest.approx(0.4)
    run(go())


def test_renewal_keeps_a_live_reservation(url):
    async def go():
        db, tok = await _db(url)
        clock = Clock()
        led = CredentialLedger(db, "r1", clock=clock)
        held = await led.reserve(tok, _rid(), cap=1.0, amount=0.4, floor=0.0)
        clock.t += 40
        assert await led.renew() == 1
        clock.t += 40   # 80 s after admission, 40 after renewal: still live
        other = CredentialLedger(db, "r2", clock=clock)
        await other.reserve(tok, _rid(), cap=1.0, amount=0.1, floor=0.0)
        spent, reserved = (await other.spend([tok]))[tok]
        assert spent == 0.0 and reserved == pytest.approx(0.5)
        assert not held.released
    run(go())


def test_store_error_fails_closed(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        led._db = Broken()
        with pytest.raises(AdmissionUnavailable):
            await led.reserve(tok, _rid(), cap=1.0, amount=0.1, floor=0.0)
    run(go())


def test_settle_error_is_swallowed(url):
    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        res = await led.reserve(tok, _rid(), cap=1.0, amount=0.1, floor=0.0)

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        led._db = Broken()
        await res.release()   # never raises
        assert res.released
    run(go())


# --- fix wave ---------------------------------------------------------------------

def test_unmetered_attempts_are_kept_when_every_row_is_a_pre_dispatch_reason():
    """Attempt 1 timed out after sending; the failover was served and then
    output-blocked (B130, reason `content_blocked`): the first call is still
    charged on top of the meter."""
    rows = [("rejected", "content_blocked", 0.01, 0, 0.0)]
    assert settled_cost(0.5, 0.05, rows, failed_attempts=1, attempt=0.1) == pytest.approx(0.11)
    assert settled_cost(0.5, 0.05, rows, refused_attempts=1, attempt=0.1) == pytest.approx(0.06)
    assert settled_cost(0.5, 0.05, rows) == pytest.approx(0.01)


class _CommitGate:
    """Makes the next commit wait until released, so a test can cancel the
    caller between the commit and the in-memory registration."""

    def __init__(self, monkeypatch):
        from sqlalchemy.ext.asyncio import AsyncSession
        self.armed = False
        self.entered = asyncio.Event()
        self.go = asyncio.Event()
        real = AsyncSession.commit
        gate = self

        async def commit(sess):
            out = await real(sess)
            if gate.armed:          # committed; the caller is still awaiting
                gate.armed = False
                gate.entered.set()
                await gate.go.wait()
            return out
        monkeypatch.setattr(AsyncSession, "commit", commit)


def test_a_cancel_during_the_reserve_commit_leaves_nothing_behind(url, monkeypatch):
    from sqlalchemy import select
    from app.apps.models import CredentialReservation, CredentialSpend

    async def go():
        db, tok = await _db(url)
        led = CredentialLedger(db, "r1")
        gate = _CommitGate(monkeypatch)
        await led.reserve(tok, _rid(), cap=1.0, amount=0.01, floor=0.0)   # lock row
        gate.armed = True
        task = asyncio.create_task(led.reserve(tok, _rid(), cap=1.0, amount=0.3, floor=0.0))
        await gate.entered.wait()
        task.cancel()
        gate.go.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.sleep(0.05)
        async with db.session() as s:
            rows = (await s.execute(select(CredentialReservation))).scalars().all()
            spent = (await s.execute(select(CredentialSpend.spent_usd))).scalar_one()
        assert [r.reserved_usd for r in rows] == [0.01]   # only the first one
        assert spent == 0.0                               # the cancelled one cost nothing
        assert all(r.reserved == 0.01 for r in led._held)
    run(go())


def test_renewal_does_not_touch_the_db_when_nothing_is_held(url):
    async def go():
        db, _tok = await _db(url)
        led = CredentialLedger(db, "r1")

        opened = []

        def boom():
            opened.append(True)
            raise AssertionError("opened a session with nothing held")
        db.session = boom
        assert await led.renew() == 0
        assert opened == []
    run(go())


def test_displayed_spend_includes_lapsed_reservations(url):
    async def go():
        db, tok = await _db(url)
        clock = Clock()
        dead = CredentialLedger(db, "dead", lease_ttl_s=60, clock=clock)
        await dead.reserve(tok, _rid(), cap=1.0, amount=0.4, floor=0.0)
        dead._held.clear()                 # the replica died
        clock.t += 61
        reader = CredentialLedger(db, "reader", clock=clock)
        assert (await reader.spend([tok]))[tok] == (pytest.approx(0.4), 0.0)
    run(go())
