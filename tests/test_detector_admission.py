"""B119: the detector executor's admission bound and the hops around it.

`app/policy/detector_pool.py` used to be ONE shared, unbounded, single-worker
queue. These tests pin the fix:

* bounded admission -- a full queue refuses a request's entry hop fail-closed
  (`DetectorOverloaded`, a `PolicyGateError`, so a 503) instead of queueing;
* a queued job whose awaiter was cancelled never runs and frees its slot;
* `PresidioDetector`'s engine lock is FIFO;
* a per-delta streaming pass is not stuck behind another request's long
  gate pass (the stream lane);
* one executor per engine, so an app's engine does not wait behind the
  global one;
* a failing per-app Presidio build is cached briefly, still failing closed;
* hops with no detector work do not queue at all.

The stand-in for an expensive engine is a RegexDetector SUBCLASS (the pool
runs only the exact cheap types inline), as in tests/test_gate_off_event_loop.py.
"""
from __future__ import annotations

import asyncio
import sys
import threading
import time
import types

import pytest

from app.errors import DetectorOverloaded, PolicyGateError

from app.policy import detector_pool, detectors
from app.policy.detector_pool import (
    needs_detector_executor, run_detector_for, start_request_timing,
)
from app.policy.detectors import FifoLock, RegexDetector
from app.policy.effective import EffectiveDetector, FilteredDetector

_SLOW_S = 0.5


class _Engine(RegexDetector):
    """An expensive engine stand-in (its work goes to an executor)."""


class _StreamEngine(RegexDetector):
    """An expensive engine that may also be used from the stream lane."""
    supports_stream_lane = True


@pytest.fixture(autouse=True)
def _pool_defaults():
    detector_pool.configure(max_queued=detector_pool.DEFAULT_MAX_QUEUED,
                            stream_lane=True)
    yield
    detector_pool.configure(max_queued=detector_pool.DEFAULT_MAX_QUEUED,
                            stream_lane=True)


async def _until(pred, timeout: float = 2.0) -> None:
    deadline = time.monotonic() + timeout
    while not pred():
        assert time.monotonic() < deadline, "condition never became true"
        await asyncio.sleep(0.005)


def _rejections(hop: str, reason: str) -> float:
    from prometheus_client import REGISTRY
    return REGISTRY.get_sample_value(
        "routeforge_detector_rejections_total",
        {"hop": hop, "reason": reason}) or 0.0


# --- 1. bounded admission ------------------------------------------------------


def test_overloaded_is_a_policy_gate_error():
    """So every existing fail-closed path (the gate's handler, the route's
    503 mapping, the rejected-request metering) treats it as a gate failure."""
    assert issubclass(DetectorOverloaded, PolicyGateError)


def test_full_queue_refuses_entry_hop_and_admitted_work_still_runs():
    pytest.importorskip("prometheus_client")
    detector_pool.configure(max_queued=2, stream_lane=True)
    eng = _Engine()
    before = _rejections("gate", "overloaded")
    ran: list[int] = []

    async def main():
        start_request_timing()
        release = threading.Event()
        running = asyncio.create_task(run_detector_for(
            eng, release.wait, 5, hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng) == {"waiting": 0, "in_flight": 1})
        q1 = asyncio.create_task(run_detector_for(
            eng, ran.append, 1, hop_label="gate", admit=True))
        q2 = asyncio.create_task(run_detector_for(
            eng, ran.append, 2, hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng)["waiting"] == 2)
        # The bound is reached: the next entry hop is refused, and never runs.
        with pytest.raises(DetectorOverloaded):
            await run_detector_for(eng, ran.append, 3, hop_label="gate", admit=True)
        assert detector_pool.lane_stats(eng)["waiting"] == 2
        # A later hop of an already admitted request is never refused.
        later = asyncio.create_task(run_detector_for(
            eng, ran.append, 4, hop_label="verify"))
        await _until(lambda: detector_pool.lane_stats(eng)["waiting"] == 3)
        release.set()
        await asyncio.gather(running, q1, q2, later)
        # Drained: admitted again.
        await run_detector_for(eng, ran.append, 5, hop_label="gate", admit=True)

    asyncio.run(main())
    assert ran == [1, 2, 4, 5]
    assert _rejections("gate", "overloaded") == before + 1
    assert detector_pool.lane_stats(eng) == {"waiting": 0, "in_flight": 0}


def test_bound_counts_waiting_jobs_only_not_the_running_one():
    detector_pool.configure(max_queued=1, stream_lane=True)
    eng = _Engine()

    async def main():
        release = threading.Event()
        running = asyncio.create_task(run_detector_for(
            eng, release.wait, 5, hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng)["in_flight"] == 1
                     and detector_pool.lane_stats(eng)["waiting"] == 0)
        queued = asyncio.create_task(run_detector_for(
            eng, lambda: "q", hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng)["waiting"] == 1)
        with pytest.raises(DetectorOverloaded):
            await run_detector_for(eng, lambda: "x", hop_label="gate", admit=True)
        release.set()
        return await running, await queued

    assert asyncio.run(main()) == (True, "q")


# --- 2. cancelled queued work is skipped ----------------------------------------


def test_cancelled_queued_job_never_runs_and_frees_its_slot_at_once():
    detector_pool.configure(max_queued=1, stream_lane=True)
    eng = _Engine()
    ran: list[str] = []

    async def main():
        release = threading.Event()
        running = asyncio.create_task(run_detector_for(
            eng, release.wait, 5, hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng)["in_flight"] == 1)
        queued = asyncio.create_task(run_detector_for(
            eng, ran.append, "cancelled", hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng)["waiting"] == 1)
        queued.cancel()
        with pytest.raises(asyncio.CancelledError):
            await queued
        # The slot is free before the running pass ends: a new request is
        # admitted instead of being refused behind work nobody awaits.
        assert detector_pool.lane_stats(eng)["waiting"] == 0
        nxt = asyncio.create_task(run_detector_for(
            eng, ran.append, "admitted", hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(eng)["waiting"] == 1)
        release.set()
        await asyncio.gather(running, nxt)

    asyncio.run(main())
    assert ran == ["admitted"]


def test_abandoned_job_is_skipped_by_the_worker():
    """Belt and braces for the window between the awaiter's cancellation and
    the pending future's cancel: a job marked abandoned before the worker
    starts it does not run its function."""
    ran: list[int] = []
    clock = detector_pool._JobClock("gate")
    clock.abandoned = True
    with pytest.raises(detector_pool.JobAbandoned):
        detector_pool._timed_call(clock, lambda: ran.append(1),
                                  detector_pool._DEFAULT_LANE)
    assert ran == []
    assert clock.skipped is True


# --- 3. FIFO engine lock --------------------------------------------------------


def test_fifo_lock_grants_in_arrival_order():
    lock = FifoLock()
    order: list[int] = []
    lock.acquire()
    threads = []
    for i in range(6):
        th = threading.Thread(target=lambda i=i: (lock.acquire(), order.append(i),
                                                  lock.release()))
        th.start()
        threads.append(th)
        deadline = time.monotonic() + 2
        while lock.waiting() < i + 1:      # thread i has taken its ticket
            assert time.monotonic() < deadline
            time.sleep(0.001)
    lock.release()
    for th in threads:
        th.join(2)
    assert order == list(range(6))


def test_fifo_lock_context_manager_releases_on_error():
    lock = FifoLock()
    with pytest.raises(ValueError):
        with lock:
            raise ValueError("x")
    got = threading.Event()
    th = threading.Thread(target=lambda: (lock.acquire(), got.set(), lock.release()))
    th.start()
    assert got.wait(1), "the lock was not released by the context manager"
    th.join(1)


# --- fake Presidio: lock type and the stream-lane replica ------------------------


class _FakeAnalyzerEngine:
    instances: list["_FakeAnalyzerEngine"] = []

    def __init__(self) -> None:
        self.calls: list[str] = []
        type(self).instances.append(self)

    def analyze(self, text: str, language: str):
        self.calls.append(text)
        return []


@pytest.fixture
def fake_presidio(monkeypatch):
    _FakeAnalyzerEngine.instances = []
    mod = types.ModuleType("presidio_analyzer")
    mod.AnalyzerEngine = _FakeAnalyzerEngine
    monkeypatch.setitem(sys.modules, "presidio_analyzer", mod)
    return _FakeAnalyzerEngine


def test_presidio_detector_uses_a_fifo_lock(fake_presidio):
    det = detectors.PresidioDetector()
    assert isinstance(det._lock, FifoLock)
    assert det.supports_stream_lane is True


def test_presidio_stream_lane_uses_its_own_replica_engine(fake_presidio):
    det = detectors.PresidioDetector()
    wrapped = EffectiveDetector(FilteredDetector(det, ["PERSON"]), [])

    async def main():
        await run_detector_for(wrapped, wrapped.analyze, "gate text", hop_label="gate")
        await run_detector_for(wrapped, wrapped.analyze, "delta one",
                               hop_label="stream_feed", stream_lane=True)
        await run_detector_for(wrapped, wrapped.analyze, "delta two",
                               hop_label="stream_feed", stream_lane=True)
        await run_detector_for(wrapped, wrapped.analyze, "verify text", hop_label="verify")

    asyncio.run(main())
    main_engine, *rest = fake_presidio.instances
    assert len(rest) == 1, "the stream replica was built more than once (or never)"
    replica = rest[0]
    assert main_engine.calls == ["gate text", "verify text"]
    # The replica is warmed once, then serves every delta.
    assert replica.calls[1:] == ["delta one", "delta two"]


def test_presidio_stream_lane_off_uses_the_main_engine(fake_presidio):
    detector_pool.configure(max_queued=64, stream_lane=False)
    det = detectors.PresidioDetector()

    async def main():
        await run_detector_for(det, det.analyze, "delta", hop_label="stream_feed",
                               stream_lane=True)

    asyncio.run(main())
    assert len(fake_presidio.instances) == 1
    assert fake_presidio.instances[0].calls == ["delta"]


# --- 4. streaming deltas do not wait behind a long gate pass --------------------


def _delta_wait(engine, *, stream_lane: bool = True) -> float:
    wrapped = EffectiveDetector(FilteredDetector(engine, ["PERSON"]), [])

    async def main():
        release = threading.Event()
        gate = asyncio.create_task(run_detector_for(
            wrapped, lambda: (release.wait(_SLOW_S * 4), time.sleep(0))[0],
            hop_label="gate"))
        await _until(lambda: detector_pool.lane_stats(engine)["in_flight"] == 1)
        timer = threading.Timer(_SLOW_S, release.set)
        timer.start()
        t0 = time.monotonic()
        lane: list[str] = []
        await run_detector_for(wrapped, lambda: lane.append(detectors.ENGINE_LANE.get()),
                               hop_label="stream_feed", stream_lane=stream_lane)
        elapsed = time.monotonic() - t0
        await gate
        timer.join()
        return elapsed, lane

    elapsed, lane = asyncio.run(main())
    return elapsed, lane[0]


def test_stream_delta_is_not_blocked_by_a_running_gate_pass():
    elapsed, lane = _delta_wait(_StreamEngine())
    assert lane == "stream"
    assert elapsed < _SLOW_S * 0.5, f"delta waited behind the gate pass: {elapsed:.3f}s"


def test_stream_delta_waits_when_the_engine_is_not_stream_capable():
    """Fail-safe: an engine that does not declare it may be used from a
    second thread keeps every pass on its one worker."""
    elapsed, lane = _delta_wait(_Engine())
    assert lane == "main"
    assert elapsed >= _SLOW_S * 0.8


def test_stream_delta_waits_when_the_stream_lane_is_switched_off():
    detector_pool.configure(max_queued=64, stream_lane=False)
    elapsed, lane = _delta_wait(_StreamEngine())
    assert lane == "main"
    assert elapsed >= _SLOW_S * 0.8


# --- 5. per-engine executors ----------------------------------------------------


def test_an_apps_engine_does_not_wait_behind_the_global_engine():
    global_engine, app_engine = _Engine(), _Engine()
    app_view = FilteredDetector(app_engine, ["PERSON"])

    async def main():
        busy = asyncio.create_task(run_detector_for(
            global_engine, time.sleep, _SLOW_S, hop_label="gate"))
        await _until(lambda: detector_pool.lane_stats(global_engine)["in_flight"] == 1)
        t0 = time.monotonic()
        await run_detector_for(app_view, lambda: None, hop_label="gate")
        elapsed = time.monotonic() - t0
        await busy
        return elapsed

    assert asyncio.run(main()) < _SLOW_S * 0.5


def test_one_engine_is_still_serialised_behind_its_own_work():
    eng = _Engine()
    a, b = FilteredDetector(eng, ["PERSON"]), EffectiveDetector(eng, [])
    threads: set[str] = set()

    async def main():
        first = asyncio.create_task(run_detector_for(
            a, lambda: (threads.add(threading.current_thread().name),
                        time.sleep(_SLOW_S)), hop_label="gate"))
        await _until(lambda: detector_pool.lane_stats(eng)["in_flight"] == 1)
        t0 = time.monotonic()
        await run_detector_for(
            b, lambda: threads.add(threading.current_thread().name), hop_label="gate")
        elapsed = time.monotonic() - t0
        await first
        return elapsed

    assert asyncio.run(main()) >= _SLOW_S * 0.8
    assert len(threads) == 1, f"one engine ran on two threads: {threads}"


def test_bound_applies_per_executor():
    detector_pool.configure(max_queued=1, stream_lane=True)
    e1, e2 = _Engine(), _Engine()

    async def main():
        release = threading.Event()
        r1 = asyncio.create_task(run_detector_for(e1, release.wait, 5, hop_label="gate"))
        await _until(lambda: detector_pool.lane_stats(e1)["in_flight"] == 1)
        q1 = asyncio.create_task(run_detector_for(
            e1, lambda: 1, hop_label="gate", admit=True))
        await _until(lambda: detector_pool.lane_stats(e1)["waiting"] == 1)
        with pytest.raises(DetectorOverloaded):
            await run_detector_for(e1, lambda: 0, hop_label="gate", admit=True)
        # e1's full queue does not refuse e2's work.
        assert await run_detector_for(e2, lambda: 2, hop_label="gate", admit=True) == 2
        release.set()
        await asyncio.gather(r1, q1)

    asyncio.run(main())


def test_lane_is_retired_when_its_engine_is_collected():
    import gc
    eng = _Engine()

    async def main(engine):
        await run_detector_for(engine, lambda: None, hop_label="gate")

    asyncio.run(main(eng))
    gc.collect()                         # retire other tests' lanes first
    lanes_before = detector_pool.lane_count()
    executor = detector_pool.executor_for(eng)
    del eng
    gc.collect()
    assert detector_pool.lane_count() == lanes_before - 1
    assert executor._shutdown, "the retired lane's executor was not shut down"


# --- 7. the test gap: wrapped Presidio-like engines -----------------------------


def test_needs_detector_executor_unwraps_filtered_and_effective_layers(fake_presidio):
    presidio = detectors.PresidioDetector()
    assert needs_detector_executor(presidio)
    assert needs_detector_executor(FilteredDetector(presidio, ["PERSON"]))
    assert needs_detector_executor(EffectiveDetector(presidio, []))
    assert needs_detector_executor(
        EffectiveDetector(FilteredDetector(presidio, None, 0.5), []))
    # The same wrappers over a cheap base stay inline.
    assert not needs_detector_executor(EffectiveDetector(FilteredDetector(RegexDetector()), []))
    assert not needs_detector_executor(FilteredDetector(detectors.NullDetector()))
    assert not needs_detector_executor(None)



# --- fix wave ------------------------------------------------------------------


def test_stream_lane_is_off_by_default_and_then_no_replica_is_built(fake_presidio):
    from app.config.schema import DETECTOR_STREAM_LANE_DEFAULT
    assert DETECTOR_STREAM_LANE_DEFAULT is False
    detector_pool.configure(max_queued=detector_pool.DEFAULT_MAX_QUEUED,
                            stream_lane=DETECTOR_STREAM_LANE_DEFAULT)
    det = detectors.PresidioDetector()

    async def main():
        for text in ("one", "two", "three"):
            await run_detector_for(det, det.analyze, text, hop_label="stream_feed",
                                   stream_lane=True)
        await run_detector_for(det, det.analyze, "tail", hop_label="stream_flush",
                               stream_lane=True)

    asyncio.run(main())
    assert len(fake_presidio.instances) == 1, "a stream replica was built"
    assert det._stream_engine is None


def test_failed_replica_build_is_cached_and_fails_closed(monkeypatch, fake_presidio):
    det = detectors.PresidioDetector()          # main engine builds fine
    builds: list[int] = []

    class _Broken:
        def __init__(self):
            builds.append(1)
            raise OSError("no memory for a second spaCy model")

    monkeypatch.setattr(sys.modules["presidio_analyzer"], "AnalyzerEngine", _Broken)
    now = [100.0]
    monkeypatch.setattr(detectors, "_monotonic", lambda: now[0])

    async def delta():
        return await run_detector_for(det, det.analyze, "d", hop_label="stream_feed",
                                      stream_lane=True)

    with pytest.raises(OSError):
        asyncio.run(delta())
    now[0] += detectors.STREAM_REPLICA_FAILURE_TTL_S - 1
    with pytest.raises(detectors.StreamReplicaUnavailable):
        asyncio.run(delta())                    # inside the window: no rebuild
    assert len(builds) == 1
    now[0] += 2
    with pytest.raises(OSError):
        asyncio.run(delta())                    # window over: one retry
    assert len(builds) == 2
    assert detectors.STREAM_REPLICA_FAILURE_TTL_S == 30.0


def test_fifo_lock_hands_the_ticket_on_when_a_waiter_is_interrupted():
    lock = FifoLock()
    real_wait_for = lock._cond.wait_for

    def interrupted(pred, timeout=None):
        if threading.current_thread().name == "victim":
            raise RuntimeError("interrupted while waiting")
        return real_wait_for(pred, timeout)

    lock._cond.wait_for = interrupted
    lock.acquire()                               # main holds ticket 0
    errors: list[BaseException] = []

    def victim():
        try:
            lock.acquire()
        except RuntimeError as e:
            errors.append(e)

    v = threading.Thread(target=victim, name="victim", daemon=True)
    v.start()
    v.join(2)
    assert errors, "the victim's wait was not interrupted"
    got = threading.Event()
    later = threading.Thread(target=lambda: (lock.acquire(), got.set(), lock.release()),
                             daemon=True)
    later.start()
    lock.release()                               # ticket 1 was abandoned: skip to 2
    assert got.wait(2), "a later waiter blocked forever behind an abandoned ticket"
    later.join(2)
    assert lock.waiting() == 0


def test_fifo_lock_interrupted_after_being_served_passes_the_lock_on():
    lock = FifoLock()
    real_wait_for = lock._cond.wait_for
    calls = []

    def served_then_raise(pred, timeout=None):
        real_wait_for(pred, timeout)             # our turn came ...
        calls.append(1)
        raise RuntimeError("... but we were interrupted")

    lock._cond.wait_for = served_then_raise
    with pytest.raises(RuntimeError):
        lock.acquire()
    lock._cond.wait_for = real_wait_for
    got = threading.Event()
    th = threading.Thread(target=lambda: (lock.acquire(), got.set(), lock.release()),
                          daemon=True)
    th.start()
    assert got.wait(2), "the served-but-interrupted ticket kept the lock"
    th.join(2)
