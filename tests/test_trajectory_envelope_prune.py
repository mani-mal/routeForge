"""B72: pruning expired trajectory-envelope rows.

The claim: pruning removes only rows whose TTL (plus a grace) has passed, and
such a row already has no effect -- reads and the write-skip check ignore any
row with `expires_at <= now` -- so pruning cannot change a live decision."""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest
from hypothesis import HealthCheck, given, settings as hsettings, strategies as st
from sqlalchemy import delete, func, select

from app.apps.db import Database
from app.apps.models import TrajectoryEnvelope
from app.policy.trajectory import (
    DbTrajectoryStore, prune_envelopes, prune_expired_envelopes, prune_grace_from_env)

T0 = dt.datetime(2026, 12, 1, tzinfo=dt.timezone.utc)
APPS = ("a", "b")
KEYS = ("k1", "k2", "-")
TYPES = ("US_SSN", "EMAIL_ADDRESS", "PERSON")


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture(scope="module")
def db(tmp_path_factory):
    d = Database(url=f"sqlite+aiosqlite:///{tmp_path_factory.mktemp('prune')}/p.db")
    _run(d.ensure_ready())
    yield d
    _run(d.dispose())


async def _insert(db, rows):
    async with db.session() as s:
        await s.execute(delete(TrajectoryEnvelope))
        for app_id, key, types, expires in rows:
            s.add(TrajectoryEnvelope(application_id=app_id, trajectory_key=key,
                                     entity_types=sorted(types), updated_at=T0,
                                     expires_at=expires))
        await s.commit()


async def _reads(store, at):
    return {(a, k, t): await store.read(a, k, t)
            for a in APPS for k in (*KEYS, None) for t in at}


async def _count(db, where=None):
    async with db.session() as s:
        q = select(func.count()).select_from(TrajectoryEnvelope)
        if where is not None:
            q = q.where(where)
        return (await s.execute(q)).scalar()


_row = st.tuples(st.sampled_from(APPS), st.sampled_from(KEYS),
                 st.frozensets(st.sampled_from(TYPES), min_size=1),
                 st.integers(-48 * 60, 48 * 60).map(lambda m: T0 + dt.timedelta(minutes=m)))


@hsettings(max_examples=40, deadline=None,
           suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(rows=st.lists(_row, max_size=12),
       grace_min=st.integers(0, 180),
       later_min=st.lists(st.integers(0, 72 * 60), max_size=3),
       batch=st.integers(1, 5))
def test_pruning_cannot_change_any_live_decision(db, rows, grace_min, later_min, batch):
    """Every read the gate could make at `now` or later is identical before
    and after the prune, and no row with `expires_at > now - grace` goes."""
    grace = dt.timedelta(minutes=grace_min)
    at = [T0, *(T0 + dt.timedelta(minutes=m) for m in later_min)]
    store = DbTrajectoryStore(db, ttl_seconds=3600)

    async def go():
        await _insert(db, rows)
        before = await _reads(store, at)
        kept_before = await _count(db, TrajectoryEnvelope.expires_at > T0 - grace)
        n = await prune_expired_envelopes(db, now=T0, grace=grace, batch=batch)
        after = await _reads(store, at)
        kept_after = await _count(db, TrajectoryEnvelope.expires_at > T0 - grace)
        stale_left = await _count(db, TrajectoryEnvelope.expires_at <= T0 - grace)
        return before, after, kept_before, kept_after, stale_left, n
    before, after, kept_before, kept_after, stale_left, n = _run(go())
    assert before == after
    assert kept_before == kept_after
    assert stale_left == 0
    assert n == sum(1 for *_x, e in rows if e <= T0 - grace)


def test_write_skip_decision_is_unchanged_by_pruning(db):
    """`add` skips a write when a live row already covers the types: that
    check reads live rows only, so pruning dead ones never changes it."""
    store = DbTrajectoryStore(db, ttl_seconds=3600)

    async def go():
        # a dead row (would cover) and a live one with half its life left
        await _insert(db, [("a", "k1", {"US_SSN"}, T0 - dt.timedelta(hours=3)),
                           ("a", "k1", {"US_SSN"}, T0 + dt.timedelta(minutes=40))])
        await prune_expired_envelopes(db, now=T0, grace=dt.timedelta(0))
        await store.add("a", "k1", frozenset({"US_SSN"}), T0)   # covered: no row
        return await _count(db)
    assert _run(go()) == 1


def test_grace_keeps_a_just_expired_row(db):
    async def go():
        await _insert(db, [("a", "k1", {"US_SSN"}, T0 - dt.timedelta(minutes=30)),
                           ("a", "k1", {"US_SSN"}, T0 - dt.timedelta(hours=2))])
        n = await prune_expired_envelopes(db, now=T0, grace=dt.timedelta(hours=1))
        return n, await _count(db)
    assert _run(go()) == (1, 1)


def test_batches_are_bounded_and_resume(db):
    async def go():
        await _insert(db, [("a", "k1", {"US_SSN"}, T0 - dt.timedelta(hours=2))] * 7)
        first = await prune_expired_envelopes(db, now=T0, grace=dt.timedelta(0),
                                              batch=2, max_batches=2)
        left = await _count(db)
        rest = await prune_expired_envelopes(db, now=T0, grace=dt.timedelta(0), batch=2)
        return first, left, rest, await _count(db)
    assert _run(go()) == (4, 3, 3, 0)


def test_negative_grace_is_refused(db):
    async def go():
        async with db.session() as s:
            await prune_envelopes(s, T0, grace=dt.timedelta(seconds=-1))
    with pytest.raises(ValueError):
        _run(go())


@pytest.mark.parametrize("raw,hours", [
    (None, 1.0), ("", 1.0), ("2", 2.0), ("0.5", 0.5),
    ("-3", 1.0), ("nan", 1.0), ("bogus", 1.0), ("inf", 1.0)])
def test_grace_from_env_never_goes_negative(raw, hours):
    assert prune_grace_from_env(raw) == dt.timedelta(hours=hours)


@pytest.mark.parametrize("raw", ["0", "0.01"])
def test_grace_from_env_has_a_floor(raw):
    """Fix round 1 (M3): a grace too small to absorb replica clock skew is
    raised to five minutes."""
    assert prune_grace_from_env(raw) == dt.timedelta(minutes=5)


class _App:
    class state:  # noqa: N801 -- stands in for FastAPI's app.state
        db = None


def test_beat_logs_counts_only_and_swallows_failure(db, caplog, monkeypatch):
    """The in-process run (`app/main.py`) logs a count and nothing else, and
    a failing prune is logged, never raised into the flusher."""
    import logging
    from app import main

    async def go():
        await _insert(db, [("a", "secretkey", {"US_SSN"}, T0 - dt.timedelta(days=3))])
        app = _App()
        app.state.db = db
        return await main.prune_trajectory_envelopes(app)
    monkeypatch.delenv("SP_TRAJECTORY_PRUNE_GRACE_HOURS", raising=False)
    with caplog.at_level(logging.INFO, logger="serving.policy"):
        assert _run(go()) == 1
    text = caplog.text
    assert "trajectory envelopes pruned rows=1" in text
    assert "secretkey" not in text and "US_SSN" not in text

    class _Broken:
        def session(self):
            raise RuntimeError("db down")
    app = _App()
    app.state.db = _Broken()
    with caplog.at_level(logging.WARNING, logger="serving.policy"):
        assert _run(main.prune_trajectory_envelopes(app)) == 0
    assert "trajectory envelope prune failed" in caplog.text
