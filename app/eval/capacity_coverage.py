"""B66 item 2: the coverage harness for the capacity ranges (offline).

A range is worth printing only if it covers what it claims to, at the
shape of traffic it is printed for. This harness checks that with known
truth: it generates many independent synthetic streams from one process,
runs the capacity engine and its block bootstrap (`capacity_ranges`) on
each, takes the median of each figure across the streams as the truth, and
counts how often one stream's interval covers it.

Processes (`Process.kind`):

- `poisson`: a steady stream, Poisson arrivals at a constant rate;
- `mmpp`: bursty, a two-state Markov-modulated Poisson process with a
  geometric sojourn per state (design §4.4: 10-minute sojourns);
- `diurnal`: a sinusoidal daily rate. Every stream sees the same cycle, so
  the across-stream spread is small and the bootstrap, which treats the
  pattern as chance, over-covers (`DIURNAL_NOTE`);
- `shaped`: an export's own shape (`profile_export`): a minute-level on/off
  chain times an hour-level chain over the export's own hourly multipliers,
  with service times and completions drawn from the export's own calls.

Every stream is one endpoint `e`, one application, a no-op proposal: both
arms are the recorded route. Rows are content-free (times and counts only).
Deterministic given the seed; nothing reads a clock or the global `random`.

Never imported by serving code (`tests/eval/test_isolation.py`).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from functools import partial

from app.eval.capacity import CapacityPlan, LoadCache, capacity_block
from app.eval.capacity_ranges import ranges_block
from app.eval.outcomes import _round6
from app.eval.simulate import ArmResult, RowResult
from app.eval.uncertainty import UncertaintyPlan

#: Design §4.4: the nominal 90% interval must cover the truth in 82-96% of
#: streams.
COVERAGE_LOW, COVERAGE_HIGH = 0.82, 0.96
FIGURES = ("mean_window", "buckets_over_share", "p95")
ENDPOINT = "e"
_T0 = datetime(2026, 1, 5, tzinfo=timezone.utc)

#: The sentence the coverage result for a daily pattern pins (design §4.4).
DIURNAL_NOTE = (
    "On a window with a daily pattern the capacity ranges cover more often than their level "
    "says: the pattern is the same in every day the window could have been, but the "
    "resampling treats it as chance, so the range is wider than the day-to-day variability."
)


@dataclass(frozen=True)
class Process:
    """One synthetic traffic process. Rates are requests per minute."""

    kind: str
    rate: float = 2.0
    hours: float = 24.0
    # mmpp: the two states' rates and the mean sojourn in minutes.
    high: float = 4.0
    low: float = 0.5
    sojourn_minutes: float = 10.0
    # diurnal: rate * (1 + amplitude * sin(2 pi t / day)).
    amplitude: float = 0.6
    # shaped: on/off at minute level (`on_rate` while on), then the hourly
    # multipliers, each held for a geometric time with this mean.
    on_rate: float = 0.0
    p_on_off: float = 0.0
    p_off_on: float = 0.0
    hourly: tuple[float, ...] = ()
    hour_sojourn_minutes: float = 60.0
    # Service: lognormal (median ms, sigma), unless `calls` (service ms,
    # completion tokens) pairs are given to draw from.
    service_median_ms: float = 4000.0
    service_sigma: float = 1.0
    calls: tuple[tuple[int, int], ...] = field(default=(), repr=False)


def _poisson(rng: random.Random, lam: float) -> int:
    """A Poisson draw by multiplication (split above 30, so `exp(-lam)`
    never underflows)."""
    if lam <= 0:
        return 0
    if lam > 30:
        half = lam / 2
        return _poisson(rng, half) + _poisson(rng, half)
    limit, k, product = math.exp(-lam), 0, rng.random()
    while product > limit:
        k += 1
        product *= rng.random()
    return k


def rate_path(process: Process, rng: random.Random, minutes: int) -> list[float]:
    """The per-minute arrival rate of one stream."""
    if process.kind == "poisson":
        return [process.rate] * minutes
    if process.kind == "diurnal":
        return [process.rate * (1 + process.amplitude * math.sin(2 * math.pi * t / 1440))
                for t in range(minutes)]
    if process.kind == "mmpp":
        switch = 1 / process.sojourn_minutes
        high = rng.random() < 0.5
        path = []
        for _ in range(minutes):
            path.append(process.high if high else process.low)
            if rng.random() < switch:
                high = not high
        return path
    if process.kind == "shaped":
        stay_on = process.p_off_on / (process.p_on_off + process.p_off_on)
        on = rng.random() < stay_on
        multiplier = rng.choice(process.hourly)
        switch_hour = 1 / process.hour_sojourn_minutes
        path = []
        for _ in range(minutes):
            path.append(process.on_rate * multiplier if on else 0.0)
            if rng.random() < (process.p_on_off if on else process.p_off_on):
                on = not on
            if rng.random() < switch_hour:
                multiplier = rng.choice(process.hourly)
        return path
    raise ValueError(f"unknown process {process.kind!r}")


def stream(process: Process, seed: int) -> list[RowResult]:
    """One synthetic export as replayed rows: arrivals from `rate_path`,
    each served alone by `ENDPOINT` with a recorded backend time, both arms
    the recorded route."""
    rng = random.Random(f"capacity-coverage:{process.kind}:{seed}")
    minutes = round(process.hours * 60)
    rows = []
    for minute, lam in enumerate(rate_path(process, rng, minutes)):
        for _ in range(_poisson(rng, lam)):
            start_ms = minute * 60_000 + rng.randrange(60_000)
            if process.calls:
                service, completion = rng.choice(process.calls)
            else:
                service = max(1, round(rng.lognormvariate(math.log(process.service_median_ms),
                                                          process.service_sigma)))
                completion = max(1, service // 20)
            started = _T0 + timedelta(milliseconds=start_ms)
            written = started + timedelta(milliseconds=service + 5)
            row = {"request_id": f"r{len(rows):07d}", "application_id": "app", "status": "ok",
                   "ts": written.isoformat(), "request_started_at": started.isoformat(),
                   "backend_ms": service, "latency_ms": float(service + 5),
                   "attempts": [ENDPOINT], "chosen": ENDPOINT, "prompt_tokens": 500,
                   "completion_tokens": completion, "verify_mode": "verified"}
            arm = ArmResult("routed", ENDPOINT, "onprem", "cheap", (ENDPOINT,), (), 0.0,
                            float(service), "observed", None, None, prompt_tokens=500,
                            completion_tokens=completion)
            rows.append(RowResult(row, arm, arm))
    return rows


def run_stream(rows: list[RowResult], limits: dict[str, float], uplan: UncertaintyPlan, *,
               bucket_seconds: int = 60, block_buckets: int | None = None) -> dict:
    """The engine on one stream: the capacity block (points) and its ranges."""
    plan = CapacityPlan(bucket_seconds=bucket_seconds, min_buckets=1,
                        limits={ENDPOINT: dict(limits)})
    cache = LoadCache()
    block = _round6(capacity_block(rows, plan, None, reuse=cache))
    return {"block": block,
            "ranges": ranges_block(rows, plan, None, block, cache, uplan,
                                   block_buckets=block_buckets, screen=False)}


@dataclass
class Coverage:
    """One process's coverage: per `(limit, figure)`, the truth (median of
    the points across streams), the share of streams whose interval covers
    it, and the mean interval width."""

    process: str
    streams: int
    block_buckets: int
    blocks: int
    buckets: int
    figures: dict[tuple[str, str], dict[str, float]]
    #: Fix round 1: the share of streams whose memory screen trips (the
    #: engine would print no range for them), and the coverage over the
    #: streams it lets through (None when it trips on every stream).
    tripped: float = 0.0
    ratios: tuple[float, ...] = ()

    def rows(self) -> list[str]:
        return [f"| {self.process} | {limit} | {figure} | {cell['truth']:.6g} | "
                + ("n/a (the same in every stream)" if cell["coverage"] is None
                   else f"{cell['coverage']:.3f}")
                + " | " + ("n/a" if cell.get("coverage_passed") is None
                           else f"{cell['coverage_passed']:.3f}")
                + f" | {cell['width']:.6g} | {self.block_buckets} | "
                f"{self.blocks} | {self.tripped:.3f} |"
                for (limit, figure), cell in sorted(self.figures.items())]


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    n = len(ordered)
    return ordered[n // 2] if n % 2 else (ordered[n // 2 - 1] + ordered[n // 2]) / 2


def one_stream(index: int, *, process: Process, limits: dict[str, float],
               uplan: UncertaintyPlan, bucket_seconds: int = 60,
               block_buckets: int | None = None) -> dict:
    """Stream `index` of `process` through the engine: the ranges block's
    head and, per `(limit, figure)`, `(point, lo, hi)` of the current arm.
    A top-level function so a caller may map it over a process pool."""
    out = run_stream(stream(process, uplan.seed * 100_003 + index), limits, uplan,
                     bucket_seconds=bucket_seconds, block_buckets=block_buckets)
    ranges = out["ranges"]
    if ranges["insufficient"]:
        raise ValueError(f"stream {index} of {process.kind}: insufficient "
                         f"({ranges['blocks']} blocks of {ranges['block_buckets']})")
    node = ranges["endpoints"][ENDPOINT]["current"]
    cells = {}
    for limit in limits:
        for figure in FIGURES:
            if figure in node[limit] and node[limit][figure]["lo"] is not None:
                leaf = node[limit][figure]
                cells[(limit, figure)] = (leaf["point"], leaf["lo"], leaf["hi"])
    check = ranges["memory_check"]
    return {"block_buckets": ranges["block_buckets"], "blocks": ranges["blocks"],
            "buckets": ranges["buckets"], "cells": cells,
            "width_ratio": check["width_ratio"], "tripped": check["exceeded"]}


def coverage(process: Process, limits: dict[str, float], *, streams: int = 200,
             replicates: int = 200, interval: float = 0.90, seed: int = 0,
             bucket_seconds: int = 60, block_buckets: int | None = None,
             map_fn=map) -> Coverage:
    """Run `streams` independent streams of `process` and measure coverage
    of the current arm's ranges for every stated limit and `FIGURES`.
    `map_fn` maps `one_stream` over the stream indices (a pool's `map` to
    run them in parallel; the result does not depend on it)."""
    uplan = UncertaintyPlan(replicates=replicates, interval=interval, seed=seed)
    points: dict[tuple[str, str], list[float]] = {}
    bounds: dict[tuple[str, str], list[tuple[float, float]]] = {}
    work = partial(one_stream, process=process, limits=limits, uplan=uplan,
                   bucket_seconds=bucket_seconds, block_buckets=block_buckets)
    head = None
    tripped: list[bool] = []
    ratios: list[float] = []
    for head in map_fn(work, range(streams)):
        tripped.append(head["tripped"])
        ratios.append(head["width_ratio"] or 0.0)
        for key, (point, lo, hi) in head["cells"].items():
            points.setdefault(key, []).append(point)
            bounds.setdefault(key, []).append((lo, hi))
    figures = {}
    for key, values in points.items():
        truth = _median(values)
        pairs = bounds[key]
        # A figure that is the same in every stream and every resample (a
        # share of 0 when nothing ever goes over) covers trivially: no
        # coverage is claimed for it.
        degenerate = all(lo == hi == truth for lo, hi in pairs)
        passed = [pair for pair, trip in zip(pairs, tripped) if not trip]
        figures[key] = {"truth": truth,
                        "coverage": (None if degenerate else
                                     sum(1 for lo, hi in pairs if lo <= truth <= hi)
                                     / len(pairs)),
                        "coverage_passed": (None if degenerate or not passed else
                                            sum(1 for lo, hi in passed if lo <= truth <= hi)
                                            / len(passed)),
                        "width": sum(hi - lo for lo, hi in pairs) / len(pairs)}
    return Coverage(process.kind, streams, head["block_buckets"], head["blocks"], head["buckets"],
                    figures, tripped=sum(tripped) / len(tripped), ratios=tuple(ratios))


def trip_share(process: Process, limits: dict[str, float], *, streams: int = 200,
               seed: int = 0, bucket_seconds: int = 60, map_fn=map) -> float:
    """The share of `streams` streams of `process` on which the memory
    screen withholds the ranges. One resample each: the screen runs before
    any resampling and does not depend on it."""
    return coverage(process, limits, streams=streams, replicates=1, seed=seed,
                    bucket_seconds=bucket_seconds, map_fn=map_fn).tripped


def monte_carlo_allowance(coverage_level: float, streams: int, *, k: float = 2.0) -> float:
    """Review I-4: `k` Monte Carlo standard errors of a coverage share
    measured on `streams` streams, `k * sqrt(p (1 - p) / streams)`. The
    bursty-process test allows each figure this far below `COVERAGE_LOW`
    (0.054 at p = 0.82, 200 streams): a stated relaxation of the design's
    per-figure criterion, which the mean of the figures still meets."""
    return k * math.sqrt(coverage_level * (1 - coverage_level) / streams)


def adequate(result: Coverage, figures: tuple[str, ...] = FIGURES) -> bool:
    """True when every listed figure's coverage is within 82-96% (a figure
    the same in every stream claims none and is not counted)."""
    return all(COVERAGE_LOW <= cell["coverage"] <= COVERAGE_HIGH
               for (_limit, figure), cell in result.figures.items()
               if figure in figures and cell["coverage"] is not None)


# --- an export's own shape ------------------------------------------------------------

def profile_export(outcomes: list[dict], *, exclude_apps: tuple[str, ...] = (),
                   endpoint: str | None = None) -> dict:
    """The content-free shape of an export for `shaped_process`: per-minute
    arrival counts, the hourly multipliers, the minute-level on/off chain
    and the served calls' (backend ms, completion tokens). Reads only
    `application_id`, `ts`, `request_started_at`, `status`, `chosen`,
    `backend_ms` and `completion_tokens`."""
    from app.eval.capacity import arrival_ms, backend_ms
    rows = [o for o in outcomes if o.get("application_id") not in exclude_apps]
    if endpoint is not None:
        rows = [o for o in rows if o.get("chosen") == endpoint]
    stamps = [arrival_ms(o) for o in rows]
    stamps = [s for s in stamps if s is not None]
    first = min(stamps)
    minutes = (max(stamps) - first) // 60_000 + 1
    counts = [0] * minutes
    for s in stamps:
        counts[(s - first) // 60_000] += 1
    calls = tuple(sorted((backend_ms(o), int(o["completion_tokens"])) for o in rows
                         if o.get("status") == "ok" and backend_ms(o) is not None
                         and isinstance(o.get("completion_tokens"), int)))
    on = [c > 0 for c in counts]
    on_minutes = sum(on)
    on_to_off = sum(1 for a, b in zip(on, on[1:]) if a and not b)
    off_to_on = sum(1 for a, b in zip(on, on[1:]) if not a and b)
    off_minutes = minutes - on_minutes
    hours = [sum(counts[h * 60:(h + 1) * 60]) for h in range(minutes // 60)]
    mean_hour = sum(hours) / len(hours) if hours else 0.0
    mean = sum(counts) / minutes
    variance = sum((c - mean) ** 2 for c in counts) / minutes
    acf = {lag: (sum((counts[i] - mean) * (counts[i + lag] - mean)
                     for i in range(minutes - lag)) / minutes / variance if variance else 0.0)
           for lag in (1, 2, 5, 10, 20, 30, 60, 120)}
    return {"rows": len(rows), "minutes": minutes, "mean_per_minute": mean,
            "variance_time": variance_time(counts),
            "zero_minute_share": off_minutes / minutes,
            "on_rate": sum(counts) / on_minutes if on_minutes else 0.0,
            "p_on_off": on_to_off / max(on_minutes, 1),
            "p_off_on": off_to_on / max(off_minutes, 1),
            "hourly": tuple(h / mean_hour for h in hours) if mean_hour else (1.0,),
            "acf": acf, "calls": calls}


#: The stretches (minutes) the variance-time curve is read at.
VT_MINUTES = (1, 5, 13, 30, 60, 120, 240)
#: The hour-level sojourns `fit_hour_sojourn` chooses between, in minutes.
SOJOURN_CANDIDATES = (15.0, 30.0, 60.0, 120.0, 240.0, 480.0)


def variance_time(counts: list[int]) -> dict[int, float]:
    """The variance-time curve of per-minute counts: for each `m`, the
    variance of `m`-minute means times `m`, over the variance of one
    minute. Flat at about 1 for independent minutes; still rising at `m`
    means memory longer than `m` minutes. Non-overlapping stretches; a
    stretch count below 2 is left out."""
    n = len(counts)
    mean = sum(counts) / n if n else 0.0
    base = sum((c - mean) ** 2 for c in counts) / n if n else 0.0
    out = {}
    for m in VT_MINUTES:
        k = n // m
        if k < 2 or not base:
            continue
        means = [sum(counts[i * m:(i + 1) * m]) / m for i in range(k)]
        centre = sum(means) / k
        out[m] = sum((x - centre) ** 2 for x in means) / (k - 1) * m / base
    return out


def stream_counts(rows: list[RowResult]) -> list[int]:
    """Arrivals per minute of a synthetic stream."""
    from app.eval.capacity import arrival_ms
    stamps = [arrival_ms(r.row) for r in rows]
    first = min(stamps)
    counts = [0] * ((max(stamps) - first) // 60_000 + 1)
    for stamp in stamps:
        counts[(stamp - first) // 60_000] += 1
    return counts


#: The stretch the fit normalises at: about the rule's block on a day of
#: one-minute buckets. What a block bootstrap misses is the growth of the
#: curve BEYOND its block, so that growth is what the fit matches.
VT_BASE = 13


def _vt_error(model: dict[int, float], target: dict[int, float]) -> float:
    """Squared log distance of two variance-time curves' growth beyond
    `VT_BASE` minutes (each curve divided by its own value there)."""
    if not model.get(VT_BASE) or not target.get(VT_BASE):
        return math.inf
    return sum((math.log(model[m] / model[VT_BASE])
                - math.log(target[m] / target[VT_BASE])) ** 2
               for m in target if m > VT_BASE and model.get(m, 0) > 0 and target[m] > 0)


def fit_hour_sojourn(profile: dict, *, streams: int = 4, seed: int = 0) -> tuple[float, dict]:
    """Review M-2: the hour-level sojourn of `shaped_process`, chosen from
    `SOJOURN_CANDIDATES` as the one whose mean variance-time curve (over
    `streams` synthetic streams) is nearest the export's own. Returns the
    sojourn and the model's mean curve, which the script prints beside the
    export's so an operator can see whether the model matches."""
    best: tuple[float, float, dict] | None = None
    for sojourn in SOJOURN_CANDIDATES:
        process = shaped_process(profile, hour_sojourn_minutes=sojourn)
        curves = [variance_time(stream_counts(stream(process, seed * 1_000 + k)))
                  for k in range(streams)]
        mean = {m: sum(c.get(m, 0.0) for c in curves) / len(curves) for m in VT_MINUTES}
        error = _vt_error(mean, profile["variance_time"])
        if best is None or error < best[0]:
            best = (error, sojourn, mean)
    return best[1], best[2]


def shaped_process(profile: dict, *, hours: float | None = None,
                   hour_sojourn_minutes: float = 60.0) -> Process:
    """A `shaped` process with an export's profile. The on-state rate is
    raised so that zero-count minutes inside an "on" spell (a Poisson zero)
    do not lower the mean: the chain alone sets which minutes are off.

    The hour-level multipliers are the export's own hourly ratios, drawn in
    random order (the daily ORDER is not kept: it becomes Markov memory of
    about `hour_sojourn_minutes`). The sojourn is an assumption unless
    fitted (`fit_hour_sojourn`)."""
    on_share = profile["p_off_on"] / (profile["p_on_off"] + profile["p_off_on"])
    target = profile["mean_per_minute"] / on_share if on_share else 0.0
    return Process(kind="shaped", hours=hours or profile["minutes"] / 60,
                   on_rate=target, p_on_off=profile["p_on_off"], p_off_on=profile["p_off_on"],
                   hourly=profile["hourly"], hour_sojourn_minutes=hour_sojourn_minutes,
                   calls=profile["calls"])
