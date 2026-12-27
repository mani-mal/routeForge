"""B66 item 2: the coverage harness -- the test that matters (design §4.4).

Independent one-day streams from three known processes go through the
capacity engine and its block bootstrap; the median of each figure across
the streams is the truth, and a nominal 90% interval should cover it in
82-96% of streams (`COVERAGE_LOW`-`COVERAGE_HIGH`).

These runs are deterministic (fixed seeds): 200 streams x 200 resamples,
one stated limit. They are marked `slow` (about 5 CPU-minutes) and run with
`--run-slow` (the DGX test-pod full run); `test_smoke_*` is the fast version
in the default run. At 200 streams one coverage figure has a Monte Carlo
standard error of about 2.7 percentage points, so the bursty process --
whose coverage under the rule sits at the bottom of the band (review I-1) --
is checked on the mean of its figures, with each figure allowed
`monte_carlo_allowance` (two standard errors) below the band: a stated
relaxation of the design's per-figure criterion (reference §11.10).

The memory screen (review C-1) is calibrated here too: how often it
withholds the ranges on each process. Coverage itself is measured with the
screen off (`screen=False` in the harness), so it stays the coverage of the
ranges the screen would let through or stop.

`scripts/capacity_block_coverage.py --reference` runs the full design
harness (any stream count) and an export's own shape.
"""
from __future__ import annotations

import pytest

from app.eval.capacity_coverage import (COVERAGE_HIGH, COVERAGE_LOW, DIURNAL_NOTE, Process,
                                        adequate, coverage, monte_carlo_allowance,
                                        profile_export, shaped_process, stream, trip_share)

LIMITS = {"max_concurrency": 0.5}
CONTINUOUS = ("mean_window", "buckets_over_share", "p95")


STREAMS = 200
#: Review C-1 (c): the MMPP-10 trip share recorded at seed 0, 200 streams.
MMPP10_TRIP_SHARE = 0.26


def _run(kind: str, **kw):
    return coverage(Process(kind=kind), LIMITS, streams=STREAMS, replicates=200, seed=0, **kw)


def _cells(result) -> dict[str, float]:
    return {figure: cell["coverage"] for (_limit, figure), cell in result.figures.items()}


def test_smoke_the_harness_runs_and_blocks_beat_single_buckets():
    """The default run's fast version: 40 six-hour Poisson streams, 40
    resamples.
    The code path end to end, and on the mean figure the rule's blocks
    cover at least as often as single buckets (`L = 1`)."""
    short = Process(kind="poisson", hours=6)
    ruled = coverage(short, LIMITS, streams=40, replicates=40, seed=0)
    iid = coverage(short, LIMITS, streams=40, replicates=40, seed=0, block_buckets=1)
    assert ruled.block_buckets == 8 and ruled.blocks >= 44 and iid.block_buckets == 1
    assert set(_cells(ruled)) == set(CONTINUOUS)
    assert all(value is not None and value > 0.6 for value in _cells(ruled).values())
    assert _cells(iid)["mean_window"] <= _cells(ruled)["mean_window"]
    assert 0 <= ruled.tripped <= 0.1 and len(ruled.ratios) == 40


def test_the_allowance_is_two_standard_errors():
    assert monte_carlo_allowance(0.82, 200) == pytest.approx(2 * (0.82 * 0.18 / 200) ** 0.5)
    assert 0.054 < monte_carlo_allowance(COVERAGE_LOW, STREAMS) < 0.055


@pytest.mark.slow
@pytest.mark.parametrize("kind", ["poisson"])
def test_a_steady_stream_is_covered_at_its_level(kind):
    result = _run(kind)
    assert result.block_buckets == 12 and result.blocks == 120
    cells = _cells(result)
    assert set(cells) == set(CONTINUOUS)
    assert adequate(result), cells


@pytest.mark.slow
def test_a_bursty_stream_is_covered_under_the_rule_and_not_without_blocks():
    """Design §4.4 process 2: a two-state MMPP with 10-minute sojourns.
    Under the rule's blocks the coverage is in the band (on the mean of the
    figures; each within Monte Carlo error of it). With `L = 1` -- an
    i.i.d. bucket bootstrap -- it under-covers clearly: that is the
    evidence blocks are needed."""
    ruled, iid = _cells(_run("mmpp")), _cells(_run("mmpp", block_buckets=1))
    mean = sum(ruled.values()) / len(ruled)
    assert COVERAGE_LOW <= mean <= COVERAGE_HIGH, ruled
    allowance = monte_carlo_allowance(COVERAGE_LOW, STREAMS)
    assert all(COVERAGE_LOW - allowance <= value <= COVERAGE_HIGH
               for value in ruled.values()), ruled
    assert iid["mean_window"] <= 0.70 and iid["buckets_over_share"] <= 0.78, iid
    assert all(iid[figure] < ruled[figure] for figure in CONTINUOUS), (iid, ruled)


@pytest.mark.slow
def test_a_daily_pattern_over_covers():
    """Design §4.4 process 3: every stream is the same day, so the truth
    barely moves between streams, but the resampling treats the daily
    pattern as chance and the range is wider: coverage above the band.
    `DIURNAL_NOTE` is the sentence that says so."""
    cells = _cells(_run("diurnal"))
    assert cells["mean_window"] > COVERAGE_HIGH, cells
    assert DIURNAL_NOTE == (
        "On a window with a daily pattern the capacity ranges cover more often than their "
        "level says: the pattern is the same in every day the window could have been, but the "
        "resampling treats it as chance, so the range is wider than the day-to-day "
        "variability.")


@pytest.mark.slow
def test_the_memory_screen_is_calibrated():
    """Review C-1 (c): the share of streams on which the screen withholds
    the ranges. Poisson (no memory beyond a bucket) at most 5%; a 60-minute
    MMPP (memory five times the block; the rule's coverage about 0.5) at
    least 95%; the 10-minute MMPP -- where the rule is marginal -- at its
    recorded share, within three Monte Carlo standard errors."""
    assert trip_share(Process(kind="poisson"), LIMITS, streams=STREAMS) <= 0.05
    assert trip_share(Process(kind="mmpp", sojourn_minutes=60.0), LIMITS,
                      streams=STREAMS) >= 0.95
    mmpp10 = trip_share(Process(kind="mmpp"), LIMITS, streams=STREAMS)
    se = (MMPP10_TRIP_SHARE * (1 - MMPP10_TRIP_SHARE) / STREAMS) ** 0.5
    assert abs(mmpp10 - MMPP10_TRIP_SHARE) <= 3 * se, mmpp10


def test_profile_and_shape_are_content_free_and_deterministic():
    rows = [r.row for r in stream(Process(kind="mmpp", hours=6), 3)]
    profile = profile_export(rows)
    assert profile["rows"] == len(rows) and profile["minutes"] >= 359
    assert abs(sum(profile["hourly"]) / len(profile["hourly"]) - 1) < 1e-9
    shaped = shaped_process(profile)
    assert shaped.kind == "shaped" and shaped.calls == profile["calls"]
    one = [r.row["ts"] for r in stream(shaped, 4)]
    assert one == [r.row["ts"] for r in stream(shaped, 4)]
    assert abs(len(one) / profile["rows"] - 1) < 0.35
    assert set(rows[0]) <= {"request_id", "application_id", "status", "ts",
                            "request_started_at", "backend_ms", "latency_ms", "attempts",
                            "chosen", "prompt_tokens", "completion_tokens", "verify_mode"}


def test_the_hour_sojourn_is_fitted_from_the_variance_time_curve():
    """Review M-2: the shaped process's hour-level sojourn is chosen to
    match the export's variance-time growth beyond a block, and the model's
    curve is returned for the script to print beside the export's."""
    from app.eval.capacity_coverage import SOJOURN_CANDIDATES, VT_MINUTES, fit_hour_sojourn
    rows = [r.row for r in stream(Process(kind="mmpp", hours=12, sojourn_minutes=60.0), 5)]
    profile = profile_export(rows)
    assert set(profile["variance_time"]) <= set(VT_MINUTES)
    assert profile["variance_time"][1] == pytest.approx(1.0, abs=0.01)
    sojourn, model = fit_hour_sojourn(profile, streams=2)
    assert sojourn in SOJOURN_CANDIDATES and set(model) == set(VT_MINUTES)
    assert fit_hour_sojourn(profile, streams=2) == (sojourn, model)
    assert shaped_process(profile, hour_sojourn_minutes=sojourn).hour_sojourn_minutes == sojourn
