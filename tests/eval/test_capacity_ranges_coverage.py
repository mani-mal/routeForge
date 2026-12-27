"""B66 item 2: the coverage harness -- the test that matters (design §4.4).

Independent one-day streams from three known processes go through the
capacity engine and its block bootstrap; the median of each figure across
the streams is the truth, and a nominal 90% interval should cover it in
82-96% of streams (`COVERAGE_LOW`-`COVERAGE_HIGH`).

These runs are deterministic (fixed seeds) and sized for the test suite:
200 streams x 200 resamples, one stated limit. At 200 streams one coverage
figure has a Monte Carlo standard error of about 2.5 percentage points, so
the bursty process -- whose coverage under the rule sits near the bottom of
the band (0.83-0.88 at 400 streams, recorded in the item 2 report) -- is
checked on the mean of its figures, with each figure allowed 4 points below
the band. `scripts/capacity_block_coverage.py --reference` runs the full
design harness (any stream count) and an export's own shape.
"""
from __future__ import annotations

import pytest

from app.eval.capacity_coverage import (COVERAGE_HIGH, COVERAGE_LOW, DIURNAL_NOTE, Process,
                                        adequate, coverage, profile_export, shaped_process,
                                        stream)

LIMITS = {"max_concurrency": 0.5}
CONTINUOUS = ("mean_window", "buckets_over_share", "p95")


def _run(kind: str, **kw):
    return coverage(Process(kind=kind), LIMITS, streams=200, replicates=200, seed=0, **kw)


def _cells(result) -> dict[str, float]:
    return {figure: cell["coverage"] for (_limit, figure), cell in result.figures.items()}


@pytest.mark.parametrize("kind", ["poisson"])
def test_a_steady_stream_is_covered_at_its_level(kind):
    result = _run(kind)
    assert result.block_buckets == 12 and result.blocks == 120
    cells = _cells(result)
    assert set(cells) == set(CONTINUOUS)
    assert adequate(result), cells


def test_a_bursty_stream_is_covered_under_the_rule_and_not_without_blocks():
    """Design §4.4 process 2: a two-state MMPP with 10-minute sojourns.
    Under the rule's blocks the coverage is in the band (on the mean of the
    figures; each within Monte Carlo error of it). With `L = 1` -- an
    i.i.d. bucket bootstrap -- it under-covers clearly: that is the
    evidence blocks are needed."""
    ruled, iid = _cells(_run("mmpp")), _cells(_run("mmpp", block_buckets=1))
    mean = sum(ruled.values()) / len(ruled)
    assert COVERAGE_LOW <= mean <= COVERAGE_HIGH, ruled
    assert all(COVERAGE_LOW - 0.04 <= value <= COVERAGE_HIGH for value in ruled.values()), ruled
    assert iid["mean_window"] <= 0.70 and iid["buckets_over_share"] <= 0.78, iid
    assert all(iid[figure] < ruled[figure] for figure in CONTINUOUS), (iid, ruled)


def test_a_daily_pattern_over_covers():
    """Design §4.4 process 3: every stream is the same day, so the truth
    barely moves between streams, but the resampling treats the daily
    pattern as chance and the range is wider: coverage above the band.
    `DIURNAL_NOTE` is the sentence that says so."""
    cells = _cells(_run("diurnal"))
    assert cells["mean_window"] > COVERAGE_HIGH, cells
    assert "daily pattern" in DIURNAL_NOTE and "wider" in DIURNAL_NOTE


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
