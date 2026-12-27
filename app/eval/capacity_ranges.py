"""B66 item 2: ranges for the capacity figures, from a time-block bootstrap.

Capacity figures are computed per time bucket (`app/eval/capacity.py`), so
a range has to keep time: `--uncertainty` resamples ROWS, which reshuffles
how many requests land in each bucket and says nothing about load
(`capacity.NO_RANGE_NOTE`). This module resamples the window's BUCKETS
instead, in blocks of consecutive buckets, so the correlation that bursts
and agent loops create between neighbouring buckets is kept.

- **Circular block bootstrap** (Politis and Romano, 1992). The window's `N`
  buckets are treated as a circle. A replicate draws `ceil(N / L)` block
  starts uniformly from `range(N)`, takes `L` consecutive buckets from each
  (wrapping at the end), and truncates to `N` buckets.
- **Block length** (`block_length`): the largest of the cube root of `N`,
  the 99th-percentile service time in buckets plus one, and five minutes;
  `--capacity-block` may lengthen it, never shorten it.
- **A minimum.** Fewer than `MIN_BLOCKS` whole blocks in the window and no
  range is computed: the block says `insufficient` and the report says so.
- **A memory check** (review C-1, `memory_check`). If any ranged series'
  overlapping-block-means variance at `M = N // MIN_BLOCKS` is more than
  `MEMORY_RATIO_LIMIT ** 2` times that at `L`, the load has memory longer
  than a block and no range is computed either (`reason:
  "memory_longer_than_block"`). A screen, not a guarantee.
- **Paired and deterministic.** The draw for `(seed, replicate, N, L)`
  depends on nothing else, so both arms, every endpoint and every limit see
  the same resampled buckets, and a delta's range is the range of the paired
  difference. Nothing reads a clock or the global `random` state.
- **Exact reducers.** A series' per-bucket values are written as integers
  over one common denominator, and prefix sums over the circle give a
  replicate's total in O(blocks). Only a `p95` that qualifies is built
  bucket by bucket.

Which figures get a range, and why a peak never does: `RANGE_FIGURES`,
`PEAK_NO_RANGE_NOTE`. What a range means: `range_meaning`.

Never ranks, never proposes a remedy, offline only (`tests/eval/
test_isolation.py`).
"""
from __future__ import annotations

import heapq
import math
import random
from dataclasses import dataclass
from fractions import Fraction

from app.eval import capacity
from app.eval.capacity import (ARMS, CAPACITY_LIMITS, DEMAND_FOR, OUTPUT_TOKENS, REQUESTS,
                               CapacityPlan, EndpointLoad, LoadCache, arrival_bucket,
                               endpoint_spreads, service_time, volume_for)
from app.eval.proposal import volume_scale_block
from app.eval.simulate import RowResult
from app.eval.uncertainty import UncertaintyPlan, leaf, level_text, tail_index

METHOD = "circular_block_bootstrap"
#: The fewest whole blocks the window must hold for a range (design D5).
MIN_BLOCKS = 20
#: The shortest block, in seconds, whatever the bucket length (design D5).
MIN_BLOCK_SECONDS = 300
#: A `p95` gets a range only with at least this many window buckets above
#: its rank: a high quantile is estimable only with buckets above it.
P95_MIN_ABOVE = 10
#: Why a `p95` carries no range (`limits.<limit>.p95_range`).
P95_TOO_FEW_ABOVE = "too_few_buckets_above"
#: B66 item 2, fix round 1: the memory screen. With the longest block that
#: keeps `MIN_BLOCKS` blocks, `M = N // MIN_BLOCKS`, the width ratio
#: `R = sqrt(V(M) / V(L))` of the overlapping-block-means variance (`Series.
#: obm`) above this withholds every range: the window's load still varies more
#: over `M`-bucket stretches than over the rule's blocks, so blocks of `L`
#: would understate the range. By a normal approximation a 90% interval whose
#: variance is understated by `R**2` covers `2 Phi(1.645 / R) - 1`: 0.83 at
#: 1.2, the bottom of the harness's 82-96% band. A screen with little power
#: at 20 long blocks, not a guarantee (reference §11.10).
MEMORY_RATIO_LIMIT = Fraction(6, 5)
#: Why a ranges block is `insufficient` (`reason`).
INSUFFICIENT_REASONS = ("window_too_short", "too_few_blocks", "memory_longer_than_block")
#: What a capacity range leaves out, as stable ids.
NOT_COVERED = ("other_periods", "service_time_model", "traffic_shift", "non_stationarity")
#: The figures of one stated limit that carry a range. `peak`, `peak_bucket`
#: and `mean_active` never do (`PEAK_NO_RANGE_NOTE`; `mean_active`'s
#: denominator moves with the resample).
RANGE_FIGURES = ("mean_window", "buckets_over_share", "requests_over_share", "p95")
#: The figures whose proposed-minus-current difference carries a range.
DELTA_FIGURES = ("mean_window", "buckets_over_share")


# --- block length -------------------------------------------------------------------

@dataclass(frozen=True)
class BlockRule:
    """The block length `block_length` chose, and each of its terms, all in
    buckets. `requested` is `--capacity-block` in buckets (0 without it)."""

    buckets: int
    cube_root: int
    service_span: int
    five_minutes: int
    requested: int
    service_p99_ms: int

    def to_block(self, bucket_seconds: int) -> dict:
        return {"buckets": self.buckets, "seconds": self.buckets * bucket_seconds,
                "terms": {"cube_root": self.cube_root, "service_span": self.service_span,
                          "five_minutes": self.five_minutes, "requested": self.requested},
                "service_p99_ms": self.service_p99_ms}


def _ceil_cube_root(n: int) -> int:
    """The smallest integer `k` with `k ** 3 >= n`, exactly (no float root)."""
    k = max(1, round(n ** (1 / 3)))
    while k ** 3 < n:
        k += 1
    while k > 1 and (k - 1) ** 3 >= n:
        k -= 1
    return k


def block_length(window_buckets: int, bucket_seconds: int, service_p99_ms: int, *,
                 requested_seconds: int | None = None) -> BlockRule:
    """`L`, in buckets, for a window of `window_buckets` buckets of
    `bucket_seconds` seconds:

        L = max( ceil(N ** (1/3)),                 the usual order for a mean
                 ceil(S99 / (1000 T)) + 1,         longer than nearly every
                                                   request's service span
                 ceil(300 / T),                    at least five minutes
                 ceil(requested / T) )             `--capacity-block`, if any

    Integer arithmetic throughout."""
    t_ms = bucket_seconds * 1000
    rule = BlockRule(
        buckets=0,
        cube_root=_ceil_cube_root(max(window_buckets, 1)),
        service_span=-(-max(service_p99_ms, 0) // t_ms) + 1,
        five_minutes=-(-MIN_BLOCK_SECONDS // bucket_seconds),
        requested=(-(-requested_seconds // bucket_seconds) if requested_seconds else 0),
        service_p99_ms=service_p99_ms)
    return BlockRule(max(rule.cube_root, rule.service_span, rule.five_minutes, rule.requested),
                     rule.cube_root, rule.service_span, rule.five_minutes, rule.requested,
                     service_p99_ms)


def service_p99(results: list[RowResult], means: dict[str, int],
                fits: dict) -> int:
    """The 99th percentile, by nearest rank, of the service times placed in
    EITHER arm on every endpoint (`capacity.service_time`, the time each
    routed row with a `ts` is placed for). 0 when nothing is placed."""
    times = []
    for r in results:
        if capacity.arrival_ms(r.row) is None:
            continue
        for arm in ARMS:
            if getattr(r, arm).outcome == "routed":
                times.append(service_time(r, arm, means, fits)[0])
    if not times:
        return 0
    times.sort()
    return times[(99 * len(times) + 99) // 100 - 1]


# --- the draw -------------------------------------------------------------------------

def block_starts(seed: int, replicate: int, n: int, block: int) -> list[int]:
    """The `ceil(n / block)` block starts replicate `replicate` draws,
    uniformly from `range(n)` (circular). A function of its four arguments
    and nothing else: that is the pairing across arms, endpoints, limits and
    demands."""
    rng = random.Random(f"{seed}:{replicate}:capacity-blocks:{n}:{block}")
    return [rng.randrange(n) for _ in range(-(-n // block))]


# --- one series -----------------------------------------------------------------------

class Series:
    """One stated limit's per-bucket demand over the window, in one arm:
    `values[i]` is the demand rate of window bucket `i` in the limit's unit
    (0 for an empty bucket), `over[i]` is 1 when it is above the limit, and
    `requests[i]` the (volume-scaled) requests arriving in it. Prefix sums
    over the circle (the window followed by its first `block` buckets) make
    a block's total one subtraction."""

    def __init__(self, values: list[float], requests: list[float], cap: float,
                 block: int) -> None:
        self.n = len(values)
        self.cap = cap
        self.values = values
        self.over = [1 if value > cap * (1 + capacity._OVER) else 0 for value in values]
        self.block = block
        self._denominator = _common_denominator(values)
        self._exact = [int(Fraction(v) * self._denominator) for v in values]
        self._request_denominator = _common_denominator(requests)
        self._value_sums = _circular_prefix(self._exact, block)
        self._over_sums = _circular_prefix(self.over, block)
        exact_requests = [int(Fraction(v) * self._request_denominator) for v in requests]
        self._request_sums = _circular_prefix(exact_requests, block)
        self._request_over_sums = _circular_prefix(
            [q * o for q, o in zip(exact_requests, self.over)], block)
        self._ring = values + values[:block]
        self.zero = not any(values)

    def obm(self, m: int) -> Fraction:
        """The overlapping-block-means long-run variance at block length
        `m`, over all `n` circular starts, in the series' exact integer
        units: `V(m) = m * mean_i (S_i / m - T / n) ** 2` with `S_i` the sum
        of the `m` buckets from `i` and `T` the total -- the variance the
        circular block bootstrap's mean has at that block length, in closed
        form. Exact (`Fraction`), O(n)."""
        n = self.n
        sums = _circular_prefix(self._exact, m)
        total = sums[n]
        squares = sum((n * (sums[i + m] - sums[i]) - m * total) ** 2 for i in range(n))
        return Fraction(squares, m * n ** 3)

    def width_ratio_squared(self, long_block: int) -> Fraction | None:
        """`R ** 2 = V(long_block) / V(block)`, or None when the series does
        not vary over blocks (`V(block) == 0`): nothing to understate."""
        short = self.obm(self.block)
        if short == 0:
            return None
        return self.obm(long_block) / short

    def _total(self, sums: list[int], starts: list[int]) -> int:
        """The total of one replicate's resampled series: whole blocks from
        every start but the last, and the first `n - (k - 1) * block`
        buckets of the last block (truncated to `n`)."""
        block, last = self.block, self.n - (len(starts) - 1) * self.block
        total = 0
        for start in starts[:-1]:
            total += sums[start + block] - sums[start]
        return total + sums[starts[-1] + last] - sums[starts[-1]]

    def figures(self, starts: list[int], *, p95: bool) -> dict[str, float | None]:
        """The replicate's four figures, as utilisation of the limit (the
        `capacity._arm_block` definitions on the resampled buckets)."""
        n = self.n
        total = Fraction(self._total(self._value_sums, starts), self._denominator * n)
        requests = self._total(self._request_sums, starts)
        out = {"mean_window": float(total / Fraction(self.cap)),
               "buckets_over_share": self._total(self._over_sums, starts) / n,
               "requests_over_share": (self._total(self._request_over_sums, starts) / requests
                                       if requests else None)}
        if p95:
            out["p95"] = self._p95(starts) / self.cap
        return out

    def _p95(self, starts: list[int]) -> float:
        """The nearest-rank 95th percentile of the resampled buckets
        (`capacity.window_p95`'s rule): the `(n - rank + 1)`-th largest."""
        if self.zero:
            return 0.0
        block, last, ring = self.block, self.n - (len(starts) - 1) * self.block, self._ring
        resampled: list[float] = []
        for start in starts[:-1]:
            resampled.extend(ring[start:start + block])
        resampled.extend(ring[starts[-1]:starts[-1] + last])
        rank = (capacity.P95 * self.n + 99) // 100
        return heapq.nlargest(self.n - rank + 1, resampled)[-1]


def _common_denominator(values: list[float]) -> int:
    """One denominator every value is a whole multiple of: floats are
    dyadic, so the largest of their denominators."""
    return max((Fraction(v).denominator for v in values), default=1)


def _circular_prefix(values: list[int], block: int) -> list[int]:
    """Prefix sums of `values` followed by its first `block` values again
    (blocks wrap at the end): `sums[j]` is the total of the first `j`."""
    ring = values + values[:block]
    sums = [0] * (len(ring) + 1)
    running = 0
    for i, value in enumerate(ring):
        running += value
        sums[i + 1] = running
    return sums


def p95_has_range(window_buckets: int) -> bool:
    """True when at least `P95_MIN_ABOVE` window buckets lie above the p95's
    rank: `N - ceil(0.95 N) >= 10`, so `N >= 200`."""
    rank = (capacity.P95 * window_buckets + 99) // 100
    return window_buckets - rank >= P95_MIN_ABOVE


def _volumes(plan: CapacityPlan, proposal: dict | None) -> dict:
    """Each arm's volume function, exactly as `capacity.capacity_block`'s."""
    proposal_volume = volume_scale_block((proposal or {}).get("workload"))
    return {"current": lambda app_id: volume_for(plan.volume, app_id),
            "proposed": lambda app_id: (volume_for(plan.volume, app_id)
                                        * volume_for(proposal_volume, app_id))}


def bucket_rates(load: EndpointLoad | None, volume, bucket_seconds: int,
                 spread: bool) -> tuple[dict[int, dict[str, float]], dict[int, float]]:
    """`(rates, requests)` per bucket index for one endpoint in one arm: the
    same per-bucket demand `capacity._arm_block` takes its peak, `p95` and
    buckets over from, and the volume-scaled requests arriving in each."""
    load = load or EndpointLoad()
    scaled = {index: capacity._scaled(per_app, volume)
              for index, per_app in sorted(load.cells.items())}
    if spread:
        for index, values in scaled.items():
            values[OUTPUT_TOKENS] = capacity._scaled_sum(load.output_spread.get(index, {}),
                                                         volume)
    return ({index: capacity._rates(values, bucket_seconds) for index, values in scaled.items()},
            {index: values[REQUESTS] for index, values in scaled.items()})


# --- the block ------------------------------------------------------------------------

def ranges_block(results: list[RowResult], plan: CapacityPlan, proposal: dict | None,
                 block: dict, cache: LoadCache, uplan: UncertaintyPlan, *,
                 requested_seconds: int | None = None,
                 block_buckets: int | None = None,
                 screen: bool = True,
                 notify=None) -> dict:
    """The `capacity.uncertainty` block for a capacity block computed with
    `reuse=cache` over the same `results`, `plan` and `proposal`.

    `requested_seconds` is `--capacity-block`. `block_buckets` FORCES the
    block length, bypassing the rule and its minimum: for the coverage
    harness and the tests (`L = 1` is the i.i.d. bucket bootstrap). The CLI
    never passes it. `screen=False` computes the memory check (`memory_check`)
    but does not withhold the ranges on it: for the coverage harness, which
    measures the ranges' coverage with and without the screen. `notify`, if
    given, is called once with `cost_line` before the resampling starts."""
    bucket_seconds = plan.bucket_seconds
    window = block["window"]["buckets"]
    means, fits = cache.means or {}, cache.fits or {}
    rule = block_length(window, bucket_seconds, service_p99(results, means, fits),
                        requested_seconds=requested_seconds)
    length = rule.buckets if block_buckets is None else block_buckets
    blocks = window // length if length else 0
    head = {"method": METHOD, "replicates": uplan.replicates, "interval": uplan.interval,
            "seed": uplan.seed,
            "interval_is_min_max": tail_index(uplan.replicates, uplan.interval) == 0,
            "bucket_seconds": bucket_seconds, "buckets": window,
            "block_buckets": length, "block_rule": rule.to_block(bucket_seconds),
            "blocks": blocks, "blocks_needed": MIN_BLOCKS,
            "not_covered": list(NOT_COVERED)}
    if block_buckets is not None:
        head["block_forced"] = True
    reason = ("window_too_short" if block["window_too_short"] else
              "too_few_blocks" if block_buckets is None and blocks < MIN_BLOCKS else None)
    head["insufficient"] = reason is not None
    if reason is not None:
        head["reason"] = reason
        return head

    first = min(index for index in (arrival_bucket(r.row, bucket_seconds) for r in results)
                if index is not None)
    volumes = _volumes(plan, proposal)
    loads = {"current": cache.current, "proposed": cache.proposed}
    with_p95 = p95_has_range(window)
    series: dict[tuple[str, str, str], Series] = {}
    for slug in sorted(block["endpoints"]):
        spread = endpoint_spreads(block, slug)
        for arm in ARMS:
            stated = block["endpoints"][slug][arm]["limits"]
            if not any(entry["not_computed"] is None for entry in stated.values()):
                continue
            rates, requests = bucket_rates(loads[arm].get(slug), volumes[arm], bucket_seconds,
                                           spread)
            reqs = [requests.get(first + i, 0.0) for i in range(window)]
            for limit in CAPACITY_LIMITS:
                entry = stated.get(limit)
                if entry is None or entry["not_computed"] is not None:
                    continue
                name = DEMAND_FOR[limit]
                values = [rates[first + i][name] if first + i in rates else 0.0
                          for i in range(window)]
                series[(slug, arm, limit)] = Series(values, reqs, entry["limit"], length)

    head["memory_check"] = memory_check(series, window, length)
    if screen and head["memory_check"]["exceeded"]:
        head["insufficient"] = True
        head["reason"] = "memory_longer_than_block"
        return head
    if notify is not None:
        notify(cost_line(uplan, len(series), window, length))
    samples: dict[tuple[str, str, str], dict[str, list]] = {
        key: {name: [] for name in RANGE_FIGURES} for key in series}
    for replicate in range(uplan.replicates):
        starts = block_starts(uplan.seed, replicate, window, length)
        for key, one in series.items():
            for name, value in one.figures(starts, p95=with_p95).items():
                samples[key][name].append(value)

    endpoints: dict = {}
    for (slug, arm, limit), figs in samples.items():
        point = block["endpoints"][slug][arm]["limits"][limit]
        node = {name: leaf(point[name], figs[name], uplan)
                for name in ("mean_window", "buckets_over_share", "requests_over_share")}
        if with_p95:
            node["p95"] = leaf(point["p95"], figs["p95"], uplan)
        else:
            node["p95_range"] = P95_TOO_FEW_ABOVE
        endpoints.setdefault(slug, {}).setdefault(arm, {})[limit] = node
    for slug, entry in endpoints.items():
        for limit in CAPACITY_LIMITS:
            if (slug, "current", limit) not in samples or (slug, "proposed", limit) not in samples:
                continue
            cur, prop = samples[(slug, "current", limit)], samples[(slug, "proposed", limit)]
            points = {arm: block["endpoints"][slug][arm]["limits"][limit] for arm in ARMS}
            entry.setdefault("delta", {})[limit] = {
                name: leaf(round(points["proposed"][name] - points["current"][name], 6),
                           [p - c for p, c in zip(prop[name], cur[name])], uplan)
                for name in DELTA_FIGURES}
    head["endpoints"] = endpoints
    head["peak"] = {arm: _peak_ranges(block["peak"][arm], endpoints.get(
        (block["peak"][arm] or {}).get("endpoint"), {}).get(arm, {})) for arm in ARMS}
    head["points_outside_interval"] = _count_outside(endpoints)
    return head


def memory_check(series: dict[tuple[str, str, str], Series], window: int,
                 block: int) -> dict:
    """The memory screen over every ranged series: each series' width ratio
    `R = sqrt(V(M) / V(L))`, `M = window // MIN_BLOCKS` (at least `L`), the
    largest, and whether it is above `MEMORY_RATIO_LIMIT` (decided on the
    exact `R ** 2`, never a float). Series that do not vary carry null."""
    long_block = max(window // MIN_BLOCKS, block)
    ratios: dict = {}
    largest: Fraction | None = None
    for (slug, arm, limit), one in sorted(series.items()):
        squared = one.width_ratio_squared(long_block)
        ratios.setdefault(slug, {}).setdefault(arm, {})[limit] = (
            None if squared is None else round(math.sqrt(squared), 6))
        if squared is not None and (largest is None or squared > largest):
            largest = squared
    return {"block_buckets": block, "long_block_buckets": long_block,
            "threshold": float(MEMORY_RATIO_LIMIT),
            "width_ratio": None if largest is None else round(math.sqrt(largest), 6),
            "exceeded": largest is not None and largest > MEMORY_RATIO_LIMIT ** 2,
            "series": ratios}


def _peak_ranges(peak: dict | None, by_limit: dict) -> dict | None:
    """The headline's ranges: the figures beside the peak, from the series
    the peak is on. The peak itself carries none."""
    if peak is None:
        return None
    node = by_limit.get(peak["limit"])
    if node is None:
        return None
    out = {"endpoint": peak["endpoint"], "limit": peak["limit"],
           "mean_window": node["mean_window"],
           "buckets_over_share": node["buckets_over_share"]}
    if "p95" in node:
        out["p95"] = node["p95"]
    else:
        out["p95_range"] = node["p95_range"]
    return out


def _count_outside(node: object) -> int:
    if isinstance(node, dict):
        if node.get("point_outside"):
            return 1
        return sum(_count_outside(value) for value in node.values())
    return 0


# --- cost -----------------------------------------------------------------------------

#: Rough unit costs of one replicate, in seconds, for the line printed before
#: the bootstrap starts (measured on one laptop core; another machine can be
#: several times faster or slower): per series per block for the means and
#: shares, and per series per bucket for a `p95` that qualifies.
BLOCK_SECONDS = 1.5e-6
P95_BUCKET_SECONDS = 0.06e-6


def cost_line(uplan: UncertaintyPlan, series: int, window: int, block: int) -> str:
    """One stderr line before the capacity bootstrap: its size and a rough
    duration (`uncertainty.cost_line`'s convention)."""
    blocks = -(-window // block) if block else 0
    seconds = uplan.replicates * series * (
        blocks * BLOCK_SECONDS + (window * P95_BUCKET_SECONDS if p95_has_range(window) else 0))
    from app.eval.uncertainty import RANGE_FACTOR, _duration
    return (f"policy_simulate: capacity ranges: {uplan.replicates} resamples x {series} "
            f"series x {blocks} blocks of {block} bucket(s): "
            f"{_duration(seconds / RANGE_FACTOR, seconds * RANGE_FACTOR)} (a rough estimate)")


def series_count(block: dict) -> int:
    """How many (endpoint, arm, stated limit) series carry a figure."""
    return sum(1 for entry in block["endpoints"].values() for arm in ARMS
               for stated in entry[arm]["limits"].values() if stated["not_computed"] is None)


# --- report text ----------------------------------------------------------------------

#: Printed whenever ranges are shown (design §4.3), verbatim.
PEAK_NO_RANGE_NOTE = (
    "A peak carries no range: every resample is built from the window's own buckets, so none "
    "can exceed the busiest of them; a range would only ever point downward."
)


def range_meaning(block_buckets: int, bucket_seconds: int) -> str:
    """What a capacity range means (design §4.3), with the block length."""
    return (f"Each capacity range is a percentile interval from resampling the window in blocks "
            f"of {block_buckets} consecutive buckets ({block_buckets * bucket_seconds} seconds). "
            "It is the variability of these figures if the window's traffic were one stretch of "
            "a steady process with memory no longer than a block. It does not include traffic "
            "at other times of day or week than the window covers, the service-time fit or "
            "mean, future traffic shift, or anything in the capacity caveat. A window with a "
            "daily pattern gets a wider range than a steady one, because the pattern is "
            "treated as chance.")


def insufficient_text(head: dict) -> str:
    """The sentence that replaces `NO_RANGE_NOTE` when no range is computed:
    below the minimum, or (fix round 1) when the memory screen trips."""
    if head.get("reason") == "memory_longer_than_block":
        return memory_text(head["memory_check"])
    return (f"Capacity figures are points: the window holds {head['blocks']} blocks of "
            f"{head['block_buckets']} buckets, and a range needs {head['blocks_needed']}.")


def memory_text(check: dict) -> str:
    """The pinned sentence printed instead of any range when the memory
    screen trips."""
    return (f"Capacity figures are points: the window's load still varies more over "
            f"{check['long_block_buckets']}-bucket stretches than over "
            f"{check['block_buckets']}-bucket blocks (ratio {check['width_ratio']:.2f}, above "
            f"{check['threshold']:g}), so blocks of {check['block_buckets']} buckets would "
            "understate the range.")


def memory_line(check: dict) -> str:
    """The memory screen's result, on the method line whenever ranges print."""
    ratio = check["width_ratio"]
    shown = "n/a (no figure varies)" if ratio is None else f"{ratio:.2f}"
    return (f"Memory check: the largest ratio of the spread over "
            f"{check['long_block_buckets']}-bucket stretches to that over "
            f"{check['block_buckets']}-bucket blocks is {shown}; above "
            f"{check['threshold']:g} no range is printed. It is a screen, not a guarantee: "
            "with 20 long blocks it misses some traffic whose memory is longer than a block.")


def method_text(head: dict) -> str:
    """How the ranges were made, from the block's head: the level, the
    resamples, the seed, the block length and each of its terms."""
    terms = head["block_rule"]["terms"]
    requested = (f", `--capacity-block` {terms['requested']}" if terms["requested"] else "")
    return (f"{level_text(head['interval'])} percentile intervals from {head['replicates']} "
            f"resamples of the window's {head['buckets']} buckets in circular blocks of "
            f"{head['block_buckets']} buckets ({head['blocks']} whole blocks in the window; a "
            f"range needs {head['blocks_needed']}) (seed {head['seed']}). The block length is "
            f"the largest of: the cube root of the bucket count, {terms['cube_root']}; the "
            f"99th-percentile service time ({head['block_rule']['service_p99_ms']} ms) in "
            f"buckets plus one, {terms['service_span']}; five minutes, "
            f"{terms['five_minutes']}{requested}. Both arms, every endpoint and every limit "
            "use the same resampled buckets."
            + (" " + memory_line(head["memory_check"]) if "memory_check" in head else ""))


def range_lines(head: dict) -> list[str]:
    """The lines that replace `NO_RANGE_NOTE` in a capacity section."""
    if head["insufficient"]:
        return [insufficient_text(head), ""]
    lines = [method_text(head), "", range_meaning(head["block_buckets"], head["bucket_seconds"]),
             "", PEAK_NO_RANGE_NOTE, ""]
    if head.get("interval_is_min_max"):
        lines += [f"With {head['replicates']} resamples each capacity range is the smallest and "
                  "the largest resample value.", ""]
    if not p95_has_range(head["buckets"]):
        lines += [f"A `p95` carries no range here: fewer than {P95_MIN_ABOVE} of the window's "
                  "buckets lie above it.", ""]
    if _has_zero_range(head.get("endpoints") or {}):
        from app.eval.uncertainty import ZERO_RANGE_NOTE
        lines += [ZERO_RANGE_NOTE, ""]
    if head.get("points_outside_interval"):
        from app.eval.uncertainty import OUTSIDE_FOOTNOTE
        lines += [OUTSIDE_FOOTNOTE, ""]
    return lines


def _has_zero_range(node: object) -> bool:
    if isinstance(node, dict):
        if "lo" in node and "point" in node:
            return node["point"] == 0 and node["lo"] == 0 and node["hi"] == 0
        return any(_has_zero_range(value) for value in node.values())
    return False


def bracket(node: dict | None) -> str:
    """` [lo%, hi%]` for a utilisation or share leaf, `*` when the point is
    outside it; ` [n/a]` when undefined in some resample; empty without a
    leaf."""
    if node is None:
        return ""
    if node.get("lo") is None:
        return " [n/a]"
    mark = "*" if node.get("point_outside") else ""
    return f" [{capacity._pct(node['lo'])}, {capacity._pct(node['hi'])}]{mark}"


def p95_bracket(node: dict) -> str:
    """A `p95`'s bracket, or why it has none."""
    if "p95" in node:
        return bracket(node["p95"])
    return " (no range: too few buckets above it)"
