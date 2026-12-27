"""B66 item 2, fix round 1 (review C-1): the memory screen.

Before any capacity range is printed, the engine compares the overlapping-
block-means variance of each ranged series at the longest block that still
keeps 20 blocks (`M = N // 20`) with that at the rule's block `L`:
`R = sqrt(V(M) / V(L))`. Above `MEMORY_RATIO_LIMIT` (1.2) the window's load
still varies more over `M`-bucket stretches than over `L`-bucket blocks, so
blocks of `L` would understate the range: no range is printed and the block
says `insufficient` with `reason: "memory_longer_than_block"`.

It is a screen, not a guarantee: at 20 long blocks it has limited power,
and it trips on some steady streams (see the calibration in
`test_capacity_ranges_coverage.py` and reference §11.10). Rows are
synthetic (`app/eval/capacity_coverage.py::stream`).
"""
from __future__ import annotations

import json
import math
import random
from fractions import Fraction

import pytest

from app.eval.capacity import (NO_RANGE_NOTE, CapacityPlan, LoadCache, capacity_block,
                               render_capacity_section)
from app.eval.capacity_coverage import ENDPOINT, Process, coverage, shaped_process, stream
from app.eval.capacity_ranges import (INSUFFICIENT_REASONS, MEMORY_RATIO_LIMIT, MIN_BLOCKS,
                                      Series, memory_text, range_lines, ranges_block)
from app.eval.outcomes import _round6
from app.eval.uncertainty import UncertaintyPlan
from tests.eval.test_capacity import CAPACITY_BANNED, keys_of

LIMITS = {"max_concurrency": 0.5, "output_tokens_per_minute": 2000}
UPLAN = UncertaintyPlan(replicates=40, seed=7)


def _run(process: Process, seed: int = 1):
    rows = stream(process, seed)
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)})
    cache = LoadCache()
    block = _round6(capacity_block(rows, plan, None, reuse=cache))
    head = ranges_block(rows, plan, None, block, cache, UPLAN)
    block["uncertainty"] = head
    return block, head, render_capacity_section(block, ranged=True)


# --- (a) the screen passes steady traffic and stops long memory ----------------------

def test_steady_traffic_passes_and_records_the_check():
    block, head, text = _run(Process(kind="poisson"))
    check = head["memory_check"]
    assert head["insufficient"] is False and "reason" not in head
    assert check["block_buckets"] == head["block_buckets"] == 12
    assert check["long_block_buckets"] == head["buckets"] // MIN_BLOCKS
    assert check["threshold"] == 1.2 and check["exceeded"] is False
    assert 0.8 < check["width_ratio"] <= 1.2
    ratios = check["series"][ENDPOINT]["current"]
    assert set(ratios) == set(LIMITS) and all(0.7 < r < 1.3 for r in ratios.values())
    assert check["width_ratio"] == max(r for arm in check["series"][ENDPOINT].values()
                                       for r in arm.values())
    assert "[" in text and NO_RANGE_NOTE not in text
    assert f"is {check['width_ratio']:.2f}; above 1.2 no range is printed." in text


@pytest.mark.parametrize("process", [Process(kind="mmpp", sojourn_minutes=60.0),
                                     Process(kind="diurnal")],
                         ids=["mmpp-60", "slow-daily-pattern"])
def test_memory_longer_than_the_block_prints_no_range(process):
    block, head, text = _run(process)
    check = head["memory_check"]
    assert head["insufficient"] is True
    assert head["reason"] == "memory_longer_than_block" in INSUFFICIENT_REASONS
    assert check["exceeded"] is True and check["width_ratio"] > 1.2
    assert "endpoints" not in head and "peak" not in head
    sentence = memory_text(check)
    assert range_lines(head) == [sentence, ""]
    assert sentence in text
    assert "[" not in text and "]" not in text
    assert NO_RANGE_NOTE not in text
    assert "Ranges from resampling" not in text


def test_a_slow_step_series_trips_and_white_noise_does_not():
    """Directly on `Series`: a level that moves to a new random value every
    180 of 1,440 buckets has memory far beyond a 12-bucket block;
    independent values do not."""
    rng = random.Random(3)
    levels = [rng.random() for _ in range(8)]
    step = [levels[i // 180] + rng.random() * 0.1 for i in range(1440)]
    noise = [rng.random() for _ in range(1440)]
    long_block = 1440 // MIN_BLOCKS
    assert Series(step, [1.0] * 1440, 1.0, 12).width_ratio_squared(long_block) \
        > MEMORY_RATIO_LIMIT ** 2
    assert Series(noise, [1.0] * 1440, 1.0, 12).width_ratio_squared(long_block) \
        < MEMORY_RATIO_LIMIT ** 2


def test_a_constant_series_has_no_ratio():
    assert Series([0.5] * 200, [1.0] * 200, 1.0, 5).width_ratio_squared(10) is None


def test_forced_block_and_screen_off_still_record_the_check():
    rows = stream(Process(kind="mmpp", sojourn_minutes=60.0), 1)
    plan = CapacityPlan(min_buckets=1, limits={ENDPOINT: dict(LIMITS)})
    cache = LoadCache()
    block = _round6(capacity_block(rows, plan, None, reuse=cache))
    head = ranges_block(rows, plan, None, block, cache, UPLAN, screen=False)
    assert head["insufficient"] is False and head["memory_check"]["exceeded"] is True
    assert "endpoints" in head


# --- (b) the prefix-sum ratio equals a direct overlapping-block-means ------------------

def _direct_obm(values: list[float], m: int) -> float:
    n = len(values)
    mean = sum(values) / n
    ring = values + values[:m]
    means = [sum(ring[i:i + m]) / m for i in range(n)]
    return m * sum((x - mean) ** 2 for x in means) / n


@pytest.mark.parametrize("seed", range(6))
def test_the_ratio_equals_a_direct_overlapping_block_means(seed):
    rng = random.Random(seed)
    n = rng.randrange(60, 700)
    block = rng.randrange(1, 14)
    values = [rng.choice([0.0, 0.0, rng.random() * 3, round(rng.random(), 3)])
              for _ in range(n)]
    long_block = max(n // MIN_BLOCKS, block)
    series = Series(values, [1.0] * n, 1.0, block)
    for m in (block, long_block):
        assert math.isclose(float(series.obm(m)) / series._denominator ** 2,
                            _direct_obm(values, m), rel_tol=1e-9, abs_tol=1e-12)
    expected = _direct_obm(values, long_block) / _direct_obm(values, block)
    assert math.isclose(float(series.width_ratio_squared(long_block)), expected, rel_tol=1e-9)


def test_the_decision_is_exact_at_the_threshold():
    """The comparison is on the exact `R ** 2` (`Fraction`), not a float."""
    assert MEMORY_RATIO_LIMIT == Fraction(6, 5)
    assert MEMORY_RATIO_LIMIT ** 2 == Fraction(36, 25)


# --- (d) content-free and banned-word clean --------------------------------------------

def test_the_new_key_reason_and_sentence_are_clean():
    _block, head, text = _run(Process(kind="mmpp", sojourn_minutes=60.0))
    _b, passed, passed_text = _run(Process(kind="poisson"))
    words = (list(keys_of(head["memory_check"])) + [head["reason"], memory_text(
        head["memory_check"])] + text.split() + passed_text.split()
             + list(keys_of(passed["memory_check"])))
    bad = [w for w in words for b in CAPACITY_BANNED if b in str(w).lower()]
    assert not bad
    assert "app" not in json.dumps(keys_of(head))


def test_pinned_memory_sentence():
    check = {"block_buckets": 13, "long_block_buckets": 108, "width_ratio": 1.341234,
             "threshold": 1.2}
    assert memory_text(check) == (
        "Capacity figures are points: the window's load still varies more over 108-bucket "
        "stretches than over 13-bucket blocks (ratio 1.34, above 1.2), so blocks of 13 "
        "buckets would understate the range.")


# --- (f) an export-shaped process trips: a screen, not a guarantee ---------------------

@pytest.mark.slow
def test_a_shaped_process_from_a_synthetic_profile_trips():
    """A synthetic profile shaped like a day and a half of interactive
    traffic -- an on/off minute chain and hour-level multipliers between
    0.4 and 1.8 held for about an hour -- trips the screen in at least 80%
    of 36-hour streams. A screen, not a guarantee: the rest print ranges
    that under-cover (reference §11.10)."""
    rng = random.Random(5)
    profile = {"minutes": 2160, "mean_per_minute": 7.4, "p_on_off": 0.12, "p_off_on": 0.3,
               "hourly": tuple(round(rng.uniform(0.4, 1.8), 2) for _ in range(36)),
               "calls": tuple((int(rng.lognormvariate(8.3, 1.0)),
                               int(rng.lognormvariate(5.5, 0.8))) for _ in range(400))}
    result = coverage(shaped_process(profile), {"max_concurrency": 8,
                                                "output_tokens_per_minute": 20000},
                      streams=60, replicates=1, seed=0)
    assert result.tripped >= 0.80, result.tripped
