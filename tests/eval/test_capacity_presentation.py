"""B66 item 10: presentation edge cases from the fix-wave re-review
(2026-10-07), one test each.

- `_num` printed a non-zero value below 5e-13 as `0.`;
- `_seconds` printed a remainder under 50 ms as `0 s`;
- with concurrency withheld (a tier default), `active_buckets` counted
  buckets touched only by the tier-default service time;
- the hint named `endpoints.<slug>.latency_ms`, not a literal proposal path;
- `peak_text`'s docstring example said 10082 buckets (measured 10081).
"""
from __future__ import annotations

import pytest

from app.eval import capacity
from app.eval.capacity import (CapacityPlan, _arm_notes, _num, _seconds, capacity_block,
                               render_capacity_section)
from tests.eval.test_capacity import arm_on, synthetic


@pytest.mark.parametrize("value", [1e-13, 4.9e-13, 1.234567e-20, -3e-14])
def test_num_never_prints_a_tiny_non_zero_value_as_zero(value):
    text = _num(value)
    assert text not in ("0.", "-0.", "0", "-0") and "e" not in text
    assert float(text) != 0.0
    assert float(text) == pytest.approx(float(f"{value:.6g}"))


@pytest.mark.parametrize("value, text", [
    (0.0, "0"), (12.5, "12.5"), (1.5e-05, "0.000015"), (8.64e7, "86,400,000"),
    (1.234567e-05, "0.00001234567"), (None, "n/a")])
def test_num_is_unchanged_everywhere_else(value, text):
    assert _num(value) == text


@pytest.mark.parametrize("ms", [1, 30, 49.9])
def test_seconds_never_prints_a_non_zero_remainder_as_zero(ms):
    assert _seconds(ms) == "less than 0.1 s"


@pytest.mark.parametrize("ms, text", [(50, "0.1 s"), (400, "0.4 s"), (17_760_000, "17,760 s"),
                                      (1000, "1 s")])
def test_seconds_is_unchanged_from_50_ms(ms, text):
    assert _seconds(ms) == text


def test_a_tiny_after_window_remainder_reads_less_than_a_tenth_of_a_second():
    figures = {"replay_share": None, "service_ms_after_window": 20.0,
               "service_after_window_share": 0.001, "estimated_token_rows": 0,
               "demand": {"concurrency": {"peak": 1.0}}}
    text = " ".join(_arm_notes("current", figures))
    assert "(less than 0.1 s)" in text and "(0 s)" not in text


def test_active_buckets_with_concurrency_withheld_count_arrivals_not_tier_default_service():
    """180 rows ten seconds apart, moved to `new`, whose only latency is a
    90 s tier default: concurrency is withheld there, so the 90 s are not a
    service time and the buckets they alone reach are not active."""
    rows = synthetic([(600 * i + 1, 10.0) for i in range(30)], endpoint_ms=10_000.0,
                     proposed=arm_on("new", 90_000.0, "tier_default"))
    block = capacity_block(rows, CapacityPlan(min_buckets=1))
    new = block["endpoints"]["new"]["proposed"]
    assert new["demand"]["concurrency"]["peak"] is None
    assert new["active_buckets"] == 30                    # one arrival bucket per row
    # mean_active is over those buckets: one request a minute in each.
    assert new["demand"]["requests_per_minute"]["mean_active"] == pytest.approx(1.0)
    # Service time is still conserved: it is placed, only not counted as activity.
    assert new["service_time_sources"]["replay"] == 30
    # An endpoint with a real service time still counts its in-service buckets.
    current = block["endpoints"]["e"]["current"]
    assert current["active_buckets"] == 30
    moved = capacity_block(synthetic([(600 * i + 1, 90.0) for i in range(30)],
                                     endpoint_ms=10_000.0), CapacityPlan(min_buckets=1))
    assert moved["endpoints"]["e"]["current"]["active_buckets"] == 60


def test_the_hint_names_literal_proposal_paths():
    rows = synthetic([(10 * i + 1, 10.0) for i in range(180)], endpoint_ms=10_000.0,
                     proposed=arm_on("new", 200.0, "tier_default"))
    block = capacity_block(rows, CapacityPlan(limits={"new": {"max_concurrency": 1.0}}))
    text = render_capacity_section(block)
    assert ("n/a (no service time: state endpoints.update.new.latency_ms, or latency_ms on "
            "its endpoints.add entry)") in text
    assert "state endpoints.new.latency_ms" not in text


def test_peak_text_docstring_example_is_the_measured_bucket_count():
    doc = capacity.peak_text.__doc__
    assert "10081 buckets" in doc and "10082" not in doc
