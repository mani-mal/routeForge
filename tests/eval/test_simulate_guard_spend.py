"""B134: the simulator compares like with like on content-guard spend.

A guarded row's recorded `cost_usd` includes its guard spend; replay prices
only the routing decision. The recorded guard spend is split out: the
`recorded` figure is routing-only, guard spend has its own line, and an old
export with no guard field is reported as unknown, never assumed 0."""
from __future__ import annotations

import pytest

from app.eval.simulate import render_report
from tests.eval.test_replay_endpoint_state import _mids, _row, _summary

PER_ROW = (900 * 0.1 + 100 * 1.0) / 1_000_000      # m1: 0.1/M in, 1.0/M out


def test_guarded_row_with_identical_routing_has_zero_routing_delta():
    guard = 0.002
    rows = [_row("g1", attempts=["m1"], chosen="m1", cost_usd=PER_ROW + guard,
                 guard_cost_usd=guard)]
    _results, sim = _summary(rows, _mids())
    c = sim["baseline"]["cost_usd"]
    assert c["recorded"] == pytest.approx(PER_ROW)          # routing-only
    assert c["recorded"] - c["replayed"] == pytest.approx(0.0)
    assert c["guard"] == pytest.approx(guard)
    assert c["recorded_total"] == pytest.approx(PER_ROW + guard)
    assert c["guard_unknown_rows"] == 0
    assert sim["baseline"]["cost_by_app"]["app-a"]["guard"] == pytest.approx(guard)


def test_guard_spend_is_its_own_report_line_overall_and_per_app():
    snap = _mids(apps=("app-a", "app-b"))
    rows = [_row("a1", "app-a", attempts=["m1"], chosen="m1", cost_usd=PER_ROW + 0.5,
                 guard_cost_usd=0.5),
            _row("b1", "app-b", attempts=["m1"], chosen="m1", cost_usd=PER_ROW,
                 guard_cost_usd=0.0)]
    _results, sim = _summary(rows, snap)
    report = render_report(sim)
    assert "Content guard spend (recorded, excluded from the cost comparison above): $0.500000" in report
    assert "app-a $0.500000" in report.split("Content guard spend")[1]
    assert "Guard spend unknown" not in report


def test_old_export_without_the_field_is_unknown_not_zero():
    rows = [_row("o1", attempts=["m1"], chosen="m1", cost_usd=0.5)]
    assert "guard_cost_usd" not in rows[0]
    _results, sim = _summary(rows, _mids())
    c = sim["baseline"]["cost_usd"]
    assert c["guard_unknown_rows"] == 1 and c["guard"] == 0.0
    assert c["recorded"] == pytest.approx(0.5)               # nothing subtracted
    report = render_report(sim)
    assert "Guard spend unknown for 1 row(s)" in report


def test_no_guard_line_when_nothing_to_say():
    rows = [_row("n1", attempts=["m1"], chosen="m1", cost_usd=0.0, guard_cost_usd=0.0)]
    _results, sim = _summary(rows, _mids())
    assert "Content guard spend" not in render_report(sim)


def test_mixed_known_and_unknown_rows():
    rows = [_row("k1", attempts=["m1"], chosen="m1", cost_usd=PER_ROW + 0.1,
                 guard_cost_usd=0.1),
            _row("u1", attempts=["m1"], chosen="m1", cost_usd=0.5)]
    _results, sim = _summary(rows, _mids())
    c = sim["baseline"]["cost_usd"]
    assert c["guard"] == pytest.approx(0.1) and c["guard_unknown_rows"] == 1
    assert c["recorded"] == pytest.approx(PER_ROW + 0.5)
    report = render_report(sim)
    assert "Content guard spend" in report and "Guard spend unknown for 1 row(s)" in report


@pytest.mark.parametrize("bad", [float("nan"), float("inf")])
def test_non_finite_guard_counts_as_unknown(bad):
    rows = [_row("n1", attempts=["m1"], chosen="m1", cost_usd=0.5, guard_cost_usd=bad)]
    _results, sim = _summary(rows, _mids())
    c = sim["baseline"]["cost_usd"]
    assert c["guard_unknown_rows"] == 1 and c["guard"] == 0.0
    assert c["recorded"] == pytest.approx(0.5)


def test_guard_above_total_clamps_and_is_counted():
    rows = [_row("x1", attempts=["m1"], chosen="m1", cost_usd=0.1, guard_cost_usd=0.3)]
    _results, sim = _summary(rows, _mids())
    c = sim["baseline"]["cost_usd"]
    assert c["recorded"] == 0.0 and c["guard_exceeds_total_rows"] == 1
    assert "Guard spend exceeds the recorded total on 1 row(s)" in render_report(sim)
