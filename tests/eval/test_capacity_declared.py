"""B66 (part): capacity declared on the snapshot's onboarded rows is the base
the capacity model reads (an explicit `--capacity` file wins per slug), and a
p95 of bucket averages is reported beside every peak."""
from __future__ import annotations

import json

import pytest

from app.eval.capacity import (CapacityError, CapacityPlan, SCHEMA, build_plan,
                               declared_limits, peak_text, render_capacity_section, too_short_text)
from tests.eval.sim_fixtures import app_entry, make_snapshot, onboarded_row
from tests.eval.test_capacity import block_for, one_endpoint, traffic


def _snap(**decl) -> dict:
    return make_snapshot(onboarded=[onboarded_row("local-cheap", "cheap", **decl)],
                         apps=[app_entry("app-a"), app_entry("app-b")])


def test_declarations_become_limits_and_max_concurrent_is_max_concurrency():
    snap = _snap(max_concurrent=4, declared_requests_per_minute=600.0, declared_tokens_per_minute=None)
    assert declared_limits(snap) == {
        "local-cheap": {"max_concurrency": 4.0, "requests_per_minute": 600.0}}
    plan = build_plan(None, None, snap)
    assert plan.limits == declared_limits(snap)
    assert plan.sources == {"local-cheap": "snapshot_declaration"}


def test_an_old_snapshot_without_the_keys_loads_and_declares_nothing():
    snap = one_endpoint()                       # rows carry none of the four keys
    assert declared_limits(snap) == {}
    assert build_plan(None, None, snap) == CapacityPlan()


def test_a_capacity_file_wins_per_slug_not_per_limit():
    snap = _snap(max_concurrent=4, declared_requests_per_minute=600.0)
    doc = {"schema": SCHEMA, "endpoints": {"local-cheap": {"tokens_per_minute": 90000}}}
    plan = build_plan(doc, "0" * 64, snap)
    assert plan.limits == {"local-cheap": {"tokens_per_minute": 90000.0}}
    assert plan.sources == {"local-cheap": "capacity_file"}


def test_a_slug_the_file_does_not_name_keeps_its_declaration():
    snap = make_snapshot(
        onboarded=[onboarded_row("local-cheap", "cheap", declared_requests_per_minute=60.0),
                   onboarded_row("local-mid", "mid", declared_requests_per_minute=30.0)])
    doc = {"schema": SCHEMA, "endpoints": {"local-mid": {"requests_per_minute": 99}}}
    plan = build_plan(doc, None, snap)
    assert plan.limits == {"local-cheap": {"requests_per_minute": 60.0},
                           "local-mid": {"requests_per_minute": 99.0}}
    assert plan.sources == {"local-cheap": "snapshot_declaration", "local-mid": "capacity_file"}


def test_a_bad_declaration_in_a_snapshot_is_refused_naming_it():
    snap = _snap(declared_requests_per_minute=0)
    with pytest.raises(CapacityError) as err:
        build_plan(None, None, snap)
    assert err.value.where == "onboarded.local-cheap.declared_requests_per_minute"


def test_the_block_and_report_say_where_each_limit_came_from():
    snap = _snap(declared_requests_per_minute=10.0)
    block = block_for(traffic([2] * 12), snap, limits={"local-cheap": {"requests_per_minute": 10.0}},
                      sources={"local-cheap": "snapshot_declaration"})
    assert block["limit_sources"] == {"local-cheap": "snapshot_declaration"}
    text = render_capacity_section(block)
    assert "local-cheap: snapshot_declaration" in text
    assert "an explicit `--capacity` file wins per endpoint" in text


# --- p95 of bucket averages (item 7) -----------------------------------------------

def _p95_block(pattern, limits):
    return block_for(traffic(pattern), one_endpoint(), min_buckets=1,
                     limits={"local-cheap": limits})


def test_p95_is_the_nearest_rank_of_the_windows_bucket_values():
    """100 one-minute buckets: 90 at 2 req/min, 9 at 4, 1 at 12. Nearest rank
    k = ceil(0.95 * 100) = 95 of the ascending values: 90 twos, then nine
    fours (ranks 91-99) -> p95 = 4 req/min = 40% of a 10 req/min limit; the
    peak is 12 (120%)."""
    block = _p95_block([2] * 90 + [4] * 9 + [12], {"requests_per_minute": 10.0})
    arm = block["endpoints"]["local-cheap"]["current"]
    assert arm["demand"]["requests_per_minute"]["p95"] == pytest.approx(4.0)
    stated = arm["limits"]["requests_per_minute"]
    assert (stated["peak"], stated["p95"]) == (pytest.approx(1.2), pytest.approx(0.4))
    assert block["peak"]["current"]["p95"] == pytest.approx(0.4)
    assert "p95 40.0%" in peak_text(block, "current")


def test_p95_counts_empty_buckets_of_the_window():
    """99 buckets with nothing arriving between a 1 req/min bucket and a
    10 req/min one: N = 101 values, 99 zeros; rank ceil(95.95) = 96 -> 0."""
    block = _p95_block([1] + [0] * 99 + [10], {"requests_per_minute": 10.0})
    assert block["window"]["buckets"] == 101
    stated = block["endpoints"]["local-cheap"]["current"]["limits"]["requests_per_minute"]
    assert stated["p95"] == 0.0 and stated["peak"] == pytest.approx(1.0)


def test_p95_of_a_steady_stream_is_the_steady_value_and_never_above_the_peak():
    block = _p95_block([3] * 40, {"requests_per_minute": 6.0})
    stated = block["endpoints"]["local-cheap"]["current"]["limits"]["requests_per_minute"]
    assert stated["p95"] == pytest.approx(0.5) == pytest.approx(stated["peak"])


def test_p95_is_repeatable():
    pattern = [2] * 90 + [4] * 9 + [12]
    assert _p95_block(pattern, {"requests_per_minute": 10.0}) == _p95_block(
        pattern, {"requests_per_minute": 10.0})


def test_p95_is_absent_from_a_window_too_short_block():
    block = block_for(traffic([2] * 3), one_endpoint(),
                      limits={"local-cheap": {"requests_per_minute": 10.0}})   # 3 < 10 buckets
    assert block["window_too_short"] is True
    assert block["endpoints"] == {} and block["peak"] == {"current": None, "proposed": None}
    assert "p95" not in json.dumps(block)
    assert "p95" not in too_short_text(block)
