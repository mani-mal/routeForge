"""Where detector work runs: inline, or on a dedicated single-worker executor
(B118).

PII detection with Presidio is CPU-bound; on a 56k-token prompt one pass takes
~16 s. Run on the asyncio event loop it froze `/health`, so the liveness probe
killed the pod. So every request-path detector call -- the gate, the
per-message redacted view, step-9 `verify`, egress tool-call redaction, a
cache-hit re-verify, the incremental streaming verifier, telemetry/console
`redacted_copy` -- goes through `run_detector_for`, which decides:

* **Work that can reach a Presidio engine** (or any detector this module does
  not know to be cheap -- fail-safe) runs on `_EXECUTOR`, so no such call runs
  on the event-loop thread.
* **NullDetector / RegexDetector work** (optionally wrapped in the per-app
  Filtered/Effective layers) runs inline, exactly as cheap as it always was.
  Queueing it behind a 16 s Presidio pass would only add latency.

Why dedicated executors and not `asyncio.to_thread`: the default executor is
also where the loop resolves DNS (`getaddrinfo`) for httpx/LiteLLM. Presidio
work queued there -- or parked on the engine lock -- would starve outbound
connects.

**Lanes (B119).** One single-worker executor ("lane") per detector ENGINE --
the base detector under the per-app Filtered/Effective layers -- so an app's
per-mode engine never waits behind the global one, and one engine is only
ever used by one thread at a time (FIFO, in submission order;
`PresidioDetector`'s FIFO lock stays as defence in depth). An engine that
declares `supports_stream_lane` can also get a second lane (opt-in,
serving.yaml `detector_executor.stream_lane`, default off) for the short
per-delta `incremental_verify` passes (`stream_lane=True`), which uses that
engine's own replica (see `PresidioDetector._engine`), so a delta is not
stuck behind another request's 16 s gate pass. Work tied to no engine (a
cache-miss build) runs on the default lane, `_EXECUTOR`. A lane's thread is
retired when its engine is garbage-collected.

**Admission bound (B119).** A caller that passes `admit=True` -- a request's
ENTRY hop: the gate, and the build of its per-app engine just before it -- is
refused with `DetectorOverloaded` (a `PolicyGateError`, so a fail-closed 503)
when its lane already has `max_queued` jobs waiting (queued, not yet
running). Later hops of an already admitted request (tool view, verify,
egress, export, stream deltas) are never refused: refusing them would waste
the gate pass, or a backend call already paid for. The bound is per lane;
`configure()` sets it from serving.yaml `detector_executor.max_queued`.

**Cancelled work.** A job whose awaiter was cancelled while it is still
QUEUED never runs: asyncio cancels the pending concurrent future (and the
worker also skips a job marked abandoned, for the window before that cancel
lands), and its admission slot is released at once. A job already running
cannot be interrupted; it finishes ("orphaned").

**Timing (B119 step 1, measurement only).** Every call is timed against a
per-request `DetectorTiming` accumulator held in a `ContextVar`
(`start_request_timing` installs one at the top of the chat route). For an
executor job: *queue* = submission (loop) to the worker starting it, *run* =
the worker's start to finish, and the number of jobs already in flight on its lane at
submission (`queue_depth_max`). Inline (regex/off) work counts as *inline*
with no queue. The worker only writes two floats on a per-job `_JobClock`;
the accumulator itself is only ever mutated on the loop thread, when the
awaiting coroutine resumes (result, exception or cancellation). A job whose
awaiter was cancelled still counts: cancelled while queued as its wait until
the cancel, cancelled mid-run ("orphaned") as its wait plus run so far; both
also count in `jobs_cancelled`. The Prometheus histograms are observed from
the job's done callback, once its clock is final, with a bounded `outcome`
label (`done | cancelled_queued | orphaned`). With no accumulator installed
(boot warm-up, offline scripts) nothing per-request is recorded. All of this
is wrapped so a timing failure is logged and never reaches the caller.
Nothing here changes what runs where, or in what order.
"""
from __future__ import annotations

import asyncio
import contextvars
import functools
import itertools
import json
import logging
import threading
import time
import weakref
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from app.config.schema import DETECTOR_MAX_QUEUED_DEFAULT, DETECTOR_STREAM_LANE_DEFAULT
from app.errors import DetectorOverloaded
from app.obs import metrics

from app.policy import detectors as _detectors
from app.policy.detectors import NullDetector, RegexDetector
from app.policy.effective import EffectiveDetector, FilteredDetector

#: Thread-name prefix of every detector worker (each lane's thread name
#: starts with it); tests use it to prove that detector work ran here and not
#: on the loop or in the default executor.
THREAD_NAME_PREFIX = "rf-detector"

#: B119: default per-lane bound on WAITING jobs (queued, not yet running) an
#: entry hop may join; serving.yaml `detector_executor.max_queued` overrides
#: it via `configure()`. See docs/reference/routing-observability.md §8 for
#: why 64.
DEFAULT_MAX_QUEUED = DETECTOR_MAX_QUEUED_DEFAULT

_max_queued = DEFAULT_MAX_QUEUED
_stream_lane_enabled = DETECTOR_STREAM_LANE_DEFAULT


def configure(*, max_queued: int, stream_lane: bool) -> None:
    """Apply serving.yaml's `detector_executor` block (app startup; tests).
    Takes effect for the next admission; lanes already built keep running."""
    global _max_queued, _stream_lane_enabled
    _max_queued = int(max_queued)
    _stream_lane_enabled = bool(stream_lane)


class _Lane:
    """One single-worker executor and its admission counters. `waiting` is
    jobs submitted and not yet started; `in_flight` is jobs submitted and not
    yet finished (waiting + the running one). Both under `lock`."""
    __slots__ = ("name", "executor", "stream", "lock", "waiting", "in_flight")

    def __init__(self, name: str, *, stream: bool = False,
                 executor: ThreadPoolExecutor | None = None) -> None:
        self.name = name
        self.stream = stream
        self.executor = executor or ThreadPoolExecutor(
            max_workers=1, thread_name_prefix=f"{THREAD_NAME_PREFIX}-{name}")
        self.lock = threading.Lock()
        self.waiting = 0
        self.in_flight = 0


#: The default lane: work tied to no engine (a cache-miss engine build), and
#: any engine that cannot be weak-referenced. Kept under its B118 name.
_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix=THREAD_NAME_PREFIX)
_DEFAULT_LANE = _Lane("default", executor=_EXECUTOR)

#: `(id(engine), stream) -> (weakref to engine, lane)`. The weakref both
#: guards against a recycled id and retires the lane (its thread exits) when
#: the engine is collected.
_lanes: dict[tuple[int, bool], tuple[weakref.ref, _Lane]] = {}
_lanes_lock = threading.Lock()
_lane_ids = itertools.count(1)


def _engine_of(detector: object) -> object:
    """The engine under the per-app Filtered/Effective layers."""
    while isinstance(detector, (FilteredDetector, EffectiveDetector)):
        detector = detector._base
    return detector


def _retire_lane(key: tuple[int, bool], lane: _Lane) -> None:
    with _lanes_lock:
        entry = _lanes.get(key)
        if entry is not None and entry[1] is lane:
            del _lanes[key]
    lane.executor.shutdown(wait=False)


def _lane_for(detector: object, *, stream: bool = False) -> _Lane:
    """The lane `detector`'s work runs on: its engine's own lane, or that
    engine's stream lane when `stream` is asked for, the stream lane is
    switched on, and the engine declares `supports_stream_lane` (anything
    else keeps every pass on the engine's one worker -- the fail-safe
    direction for an engine that may not be used from two threads)."""
    engine = _engine_of(detector)
    if engine is None:
        return _DEFAULT_LANE
    stream = bool(stream and _stream_lane_enabled
                  and getattr(engine, "supports_stream_lane", False) is True)
    key = (id(engine), stream)
    with _lanes_lock:
        entry = _lanes.get(key)
        if entry is not None and entry[0]() is engine:
            return entry[1]
        try:
            ref = weakref.ref(engine)
        except TypeError:
            return _DEFAULT_LANE
        lane = _Lane(f"{'stream' if stream else 'engine'}{next(_lane_ids)}",
                     stream=stream)
        _lanes[key] = (ref, lane)
    weakref.finalize(engine, _retire_lane, key, lane)
    return lane


def executor_for(detector: object, *, stream: bool = False) -> ThreadPoolExecutor:
    """The executor `detector`'s work runs on (tests occupy it)."""
    return _lane_for(detector, stream=stream).executor


def lane_stats(detector: object, *, stream: bool = False) -> dict[str, int]:
    """`{"waiting", "in_flight"}` of `detector`'s lane (tests)."""
    lane = _lane_for(detector, stream=stream)
    with lane.lock:
        return {"waiting": lane.waiting, "in_flight": lane.in_flight}


def lane_count() -> int:
    """Live per-engine lanes (tests)."""
    with _lanes_lock:
        return len(_lanes)

log = logging.getLogger("serving.detector_pool")

#: Hop label used when a caller names none.
UNLABELLED = "other"


# --- per-request timing (B119 step 1) ----------------------------------------


@dataclass
class DetectorTiming:
    """One request's detector timings, summed. Milliseconds, floats until
    `attributes()` rounds them. `by_hop[label]` is
    `[executor_jobs, queue_ms, run_ms, inline_ms]`. Content-free: counts,
    durations and fixed hop labels only."""
    jobs: int = 0
    jobs_cancelled: int = 0
    queue_ms: float = 0.0
    run_ms: float = 0.0
    inline_calls: int = 0
    inline_ms: float = 0.0
    queue_depth_max: int = 0
    by_hop: dict[str, list[float]] = field(default_factory=dict)

    def _hop(self, label: str) -> list[float]:
        return self.by_hop.setdefault(label, [0, 0.0, 0.0, 0.0])

    def add_job(self, label: str, queue_ms: float, run_ms: float, depth: int,
                *, cancelled: bool = False) -> None:
        self.jobs += 1
        self.jobs_cancelled += int(cancelled)
        self.queue_ms += queue_ms
        self.run_ms += run_ms
        self.queue_depth_max = max(self.queue_depth_max, depth)
        hop = self._hop(label)
        hop[0] += 1
        hop[1] += queue_ms
        hop[2] += run_ms

    def add_inline(self, label: str, run_ms: float) -> None:
        self.inline_calls += 1
        self.inline_ms += run_ms
        self._hop(label)[3] += run_ms

    @property
    def empty(self) -> bool:
        return self.jobs == 0 and self.inline_calls == 0

    def by_hop_json(self) -> str:
        """`{label: [jobs, queue_ms, run_ms, inline_ms]}`, rounded ms ints."""
        return json.dumps({label: [int(v[0]), round(v[1]), round(v[2]), round(v[3])]
                           for label, v in sorted(self.by_hop.items())},
                          separators=(",", ":"))

    def attributes(self) -> dict[str, int | str]:
        """The `sp.detector_*` trace attributes (rounded ms ints)."""
        return {
            "sp.detector_queue_ms": round(self.queue_ms),
            "sp.detector_run_ms": round(self.run_ms),
            "sp.detector_inline_ms": round(self.inline_ms),
            "sp.detector_jobs": self.jobs,
            "sp.detector_jobs_cancelled": self.jobs_cancelled,
            "sp.detector_queue_depth_max": self.queue_depth_max,
            "sp.detector_by_hop": self.by_hop_json(),
        }


_TIMING: contextvars.ContextVar[DetectorTiming | None] = contextvars.ContextVar(
    "routeforge_detector_timing", default=None)


def start_request_timing() -> DetectorTiming:
    """Install a fresh accumulator for the current request and return it.
    Call it in the request's own task before the pipeline task is created
    (a task copies the context) and before a streaming response is returned
    (its generator runs in a task that inherits this context), so every hop
    of the request sees this object."""
    timing = DetectorTiming()
    _TIMING.set(timing)
    return timing


def current_timing() -> DetectorTiming | None:
    """The current request's accumulator, or None outside a request."""
    return _TIMING.get()


class JobAbandoned(Exception):
    """Raised on the worker for a job whose awaiter was cancelled before it
    started; nobody awaits it, so it only ends the job without running it."""


class _JobClock:
    """`started`/`ended` are written once each by the worker; `orphaned` and
    `abandoned` by the loop when the awaiter is cancelled (while the job runs,
    or before it starts); `skipped` by the worker when it drops an abandoned
    job. Plain attribute stores, read by the loop after the await returns and
    by the done callback once the job is finished (or cancelled unstarted)."""
    __slots__ = ("hop", "submitted", "started", "ended", "orphaned",
                 "abandoned", "skipped")

    def __init__(self, hop: str) -> None:
        self.hop = hop
        self.submitted = time.perf_counter()
        self.started: float | None = None
        self.ended: float | None = None
        self.orphaned = False
        self.abandoned = False
        self.skipped = False


def _timed_call[T](clock: _JobClock, call: Callable[[], T], lane: _Lane) -> T:
    clock.started = time.perf_counter()
    with lane.lock:
        lane.waiting -= 1
    try:
        if clock.abandoned:
            clock.skipped = True
            raise JobAbandoned()
        return call()
    finally:
        clock.ended = time.perf_counter()


#: Jobs submitted through `run_detector` and not yet finished (queued or
#: running), over every lane. Incremented on submission, decremented by the
#: future's done callback -- which also fires for a job cancelled while still
#: queued.
_in_flight = 0
_in_flight_lock = threading.Lock()


def _admit(lane: _Lane, hop: str, admit: bool) -> int:
    """Count a new job in on `lane`; return how many were in flight on it
    ahead of this one. With `admit`, refuse (`DetectorOverloaded`) when the
    lane already has its bound of waiting jobs -- before anything is counted
    or submitted, so a refused job never runs and holds no slot."""
    global _in_flight
    with lane.lock:
        if admit and lane.waiting >= _max_queued:
            refused = True
        else:
            refused = False
            ahead = lane.in_flight
            lane.in_flight += 1
            lane.waiting += 1
    if refused:
        try:
            metrics.observe_detector_rejection(hop, "overloaded")
        except Exception:
            log.warning("detector rejection metric failed (ignored)", exc_info=True)
        # Content-free: a fixed hop label and a count, never request data.
        raise DetectorOverloaded(
            f"detector queue full ({_max_queued} waiting; hop={hop})")
    with _in_flight_lock:
        _in_flight += 1
    return ahead


def _release(lane: _Lane, clock: _JobClock) -> None:
    global _in_flight
    with lane.lock:
        lane.in_flight -= 1
        if clock.started is None:        # cancelled before the worker took it
            lane.waiting -= 1
    with _in_flight_lock:
        _in_flight -= 1


def _on_job_done(clock: _JobClock, lane: _Lane, _future: Future) -> None:
    """The concurrent future's done callback: release the in-flight slot and
    observe the histograms. Runs on the worker when the job finishes, or on
    the cancelling thread (the loop) when it is cancelled while queued -- in
    both cases the clock is final."""
    _release(lane, clock)
    try:
        if clock.started is None or clock.skipped:   # never ran
            end = clock.started if clock.started is not None else time.perf_counter()
            metrics.observe_detector_job(
                clock.hop, "cancelled_queued", end - clock.submitted, None)
            return
        ended = clock.ended if clock.ended is not None else time.perf_counter()
        metrics.observe_detector_job(
            clock.hop, "orphaned" if clock.orphaned else "done",
            clock.started - clock.submitted, ended - clock.started)
    except Exception:
        log.warning("detector job metrics failed (ignored)", exc_info=True)


def _record_job(clock: _JobClock, depth: int) -> None:
    """On the loop, when the awaiting coroutine resumes. Completed jobs count
    their queue + run. A job cancelled while queued counts its wait up to the
    cancel; one cancelled mid-run (orphaned: it keeps running on the worker)
    counts its wait plus its run so far. Both are flagged as cancelled."""
    timing = _TIMING.get()
    if timing is None:
        return
    now = time.perf_counter()
    started, ended = clock.started, clock.ended
    if started is None:
        timing.add_job(clock.hop, (now - clock.submitted) * 1000.0, 0.0, depth,
                       cancelled=True)
        return
    queue_ms = max(0.0, started - clock.submitted) * 1000.0
    if ended is None:
        timing.add_job(clock.hop, queue_ms, (now - started) * 1000.0, depth,
                       cancelled=True)
        return
    timing.add_job(clock.hop, queue_ms, max(0.0, ended - started) * 1000.0, depth)


def _on_stream_lane[T](fn: Callable[..., T], /, *args: Any, **kwargs: Any) -> T:
    """Run `fn` with `ENGINE_LANE` = `stream` -- inside the job's own copied
    context, so nothing outside this one call sees it."""
    _detectors.ENGINE_LANE.set("stream")
    return fn(*args, **kwargs)


async def run_detector[T](fn: Callable[..., T], /, *args: Any,
                          hop_label: str = UNLABELLED,
                          lane: _Lane | None = None, admit: bool = False,
                          **kwargs: Any) -> T:
    """Run `fn(*args, **kwargs)` on a detector lane (`lane`, default: the
    default lane) and await its result.

    Same semantics as `asyncio.to_thread`: the caller's contextvars travel with
    the call, and an exception raised by `fn` is re-raised here unchanged, so
    a caller's fail-closed handler sees exactly what it saw before.

    `admit=True` marks a request's entry hop: refused with
    `DetectorOverloaded` when the lane is at its bound (module docstring).

    `hop_label` names the call site for the timing breakdown (B119); it is
    never passed to `fn`. `executor.submit` + `wrap_future` is exactly what
    `loop.run_in_executor` does, spelled out so the job's concurrent future
    can carry the in-flight counter's done callback."""
    lane = lane or _DEFAULT_LANE
    loop = asyncio.get_running_loop()
    if lane.stream:
        call = functools.partial(contextvars.copy_context().run,
                                 _on_stream_lane, fn, *args, **kwargs)
    else:
        call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    depth = _admit(lane, hop_label, admit)
    clock = _JobClock(hop_label)
    try:
        future = lane.executor.submit(_timed_call, clock, call, lane)
    except BaseException:
        _release(lane, clock)
        raise
    future.add_done_callback(functools.partial(_on_job_done, clock, lane))
    try:
        return await asyncio.wrap_future(future, loop=loop)
    except asyncio.CancelledError:
        if clock.started is None:
            clock.abandoned = True      # the worker must not start it
        raise
    finally:
        try:
            if clock.started is not None and clock.ended is None:
                clock.orphaned = True   # awaiter cancelled; job still running
            _record_job(clock, depth)
        except Exception:
            log.warning("detector job timing failed (ignored)", exc_info=True)


#: Detector types known to be cheap enough to run inline on the loop. Matched
#: by EXACT type: a subclass, Presidio, or anything unrecognised is treated as
#: expensive and goes to the executor (the fail-safe direction).
_INLINE_TYPES = (NullDetector, RegexDetector)


def needs_detector_executor(detector: object) -> bool:
    """True when work with `detector` can reach an expensive (Presidio or
    unknown) engine. Unwraps the per-app Filtered/Effective layers -- their own
    work is regex-cheap; what matters is the base underneath. `None` (no
    detector ran) is cheap."""
    detector = _engine_of(detector)
    return detector is not None and type(detector) not in _INLINE_TYPES


async def run_detector_for[T](detector: object, fn: Callable[..., T], /,
                              *args: Any, hop_label: str = UNLABELLED,
                              admit: bool = False, stream_lane: bool = False,
                              **kwargs: Any) -> T:
    """`fn(*args, **kwargs)` on the lane of `detector`'s engine when it needs
    an executor (`needs_detector_executor`), inline otherwise. Exceptions
    propagate unchanged either way.

    `detector` decides the HOP, so pass the detector whose work `fn` will
    actually do -- or None when `fn` will do no detector work at all (B119:
    a hop with nothing to scan must not queue behind other requests' passes).

    `admit=True` marks the request's entry hop (bounded admission, module
    docstring); `stream_lane=True` a short per-delta streaming pass (the
    engine's stream lane, when it has one). Inline work ignores both.

    `hop_label` (never passed to `fn`) names the call site for the B119
    timing breakdown. Inline work is timed as the whole inline call; with
    `detector is None` no detector runs at all and nothing is recorded."""
    if needs_detector_executor(detector):
        return await run_detector(fn, *args, hop_label=hop_label,
                                  lane=_lane_for(detector, stream=stream_lane),
                                  admit=admit, **kwargs)
    timing = _TIMING.get() if detector is not None else None
    if timing is None:
        return fn(*args, **kwargs)
    started = time.perf_counter()
    try:
        return fn(*args, **kwargs)
    finally:
        try:
            timing.add_inline(hop_label, (time.perf_counter() - started) * 1000.0)
        except Exception:
            log.warning("inline detector timing failed (ignored)", exc_info=True)
