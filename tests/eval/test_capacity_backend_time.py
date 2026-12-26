"""B66 item 9 in the capacity model: a row that records `backend_ms` and
`request_started_at` is placed by them.

- arrival is `request_started_at` (recorded), not `ts - latency_ms` (estimated);
- the service time of a row served where it was recorded is `backend_ms`, the
  served call's own duration -- also after a failover, because `backend_ms`
  is the served attempt's alone;
- every row written before the columns (both null) is placed exactly as
  before, and the block and the report carry nothing new for them.
"""
from __future__ import annotations

from datetime import timedelta

import pytest

from app.eval.capacity import (REQUESTS, CapacityPlan, arm_load, arrival_ms, capacity_block, endpoint_means,
                               render_capacity_section, served_alone_by, service_ms_recorded,
                               service_time, written_ms)
from app.eval.simulate import RowResult
from tests.eval.sim_fixtures import make_row
from tests.eval.test_capacity import T0, arm_on, synthetic

ARM = arm_on("e", 6000.0, "observed")


def _row(i: int, *, start_s: float, latency_s: float, backend_s: float | None,
         started: bool = True, **over) -> RowResult:
    """A row whose request started `start_s` after T0 and took `latency_s` end
    to end, `backend_s` of it in the served backend call."""
    begin = T0 + timedelta(milliseconds=round(start_s * 1000))
    written = begin + timedelta(milliseconds=round(latency_s * 1000))
    fields = {"attempts": ["e"], "chosen": "e", **over}
    if backend_s is not None:
        fields["backend_ms"] = round(backend_s * 1000)
    if started:
        fields["request_started_at"] = begin.isoformat()
    row = make_row(f"b{i}", "app-a", ts=written.isoformat(), latency_ms=latency_s * 1000.0,
                   **fields)
    return RowResult(row, ARM, ARM)


def _ms(seconds: float) -> int:
    return written_ms({"ts": (T0 + timedelta(seconds=seconds)).isoformat()})


def test_a_recorded_start_is_the_arrival():
    """`latency_ms` on an `ok` row is a sum of trace latencies, not wall-clock
    time, so `ts - latency_ms` can miss the real start. Here the request ran
    4 s wall-clock but recorded 1 s: the start says 10 s, the estimate 13 s."""
    r = _row(0, start_s=10.0, latency_s=4.0, backend_s=0.5)
    r.row["latency_ms"] = 1000.0
    assert arrival_ms(r.row) == _ms(10.0)
    # Without the column, arrival is estimated from the recorded latency.
    r.row.pop("request_started_at")
    assert arrival_ms(r.row) == _ms(13.0)


@pytest.mark.parametrize("bad", ["not a time", 17, None])
def test_an_unusable_start_falls_back_to_the_estimate(bad):
    r = _row(0, start_s=10.0, latency_s=4.0, backend_s=3.0)
    r.row["request_started_at"] = bad
    r.row["latency_ms"] = 2000.0
    assert arrival_ms(r.row) == _ms(12.0)


def test_a_start_after_the_row_was_written_is_not_used():
    r = _row(0, start_s=10.0, latency_s=4.0, backend_s=3.0)
    r.row["request_started_at"] = (T0 + timedelta(seconds=20)).isoformat()
    assert arrival_ms(r.row) == _ms(10.0)          # ts - latency_ms


def test_the_served_calls_own_time_is_the_service_time():
    r = _row(0, start_s=10.0, latency_s=4.0, backend_s=3.0)
    assert service_ms_recorded(r.row) == 3000
    assert service_time(r, "current", {}) == (3000, "recorded")
    assert endpoint_means([r, _row(1, start_s=50, latency_s=9.0, backend_s=1.0)]) == {"e": 2000}


@pytest.mark.parametrize("bad", [-1, float("nan"), 86_400_001, "812", True])
def test_an_unusable_backend_time_falls_back_to_the_recorded_latency(bad):
    r = _row(0, start_s=10.0, latency_s=4.0, backend_s=None, backend_ms=bad)
    assert service_ms_recorded(r.row) == 4000


def test_a_failed_over_row_with_a_backend_time_is_served_by_the_endpoint_that_answered():
    """`backend_ms` is the served attempt's alone, so a failed-over row now
    has a service time on `chosen`. Without it, the row still lends nothing."""
    r = _row(0, start_s=10.0, latency_s=9.0, backend_s=2.0, attempts=["gone", "e"])
    assert served_alone_by(r.row) == "e"
    assert service_time(r, "current", {}) == (2000, "recorded")
    r.row.pop("backend_ms")
    assert served_alone_by(r.row) is None


def test_a_row_without_a_served_call_is_never_served_by_anyone():
    r = _row(0, start_s=10.0, latency_s=9.0, backend_s=2.0, status="backend_failed",
             chosen=None)
    assert served_alone_by(r.row) is None


def test_the_block_places_requests_by_their_recorded_start_and_backend_time():
    """Twelve requests, one a minute: each spends 30 s in RouteForge's queue
    and its own steps, then 20 s in the backend. Concurrency is the backend's
    20 s, starting where the request really started."""
    rows = [_row(i, start_s=60 * i + 5, latency_s=50.0, backend_s=20.0) for i in range(12)]
    for r in rows:
        r.row["latency_ms"] = 20_000.0        # the trace sum missed 30 s of wall-clock
    block = capacity_block(rows, CapacityPlan(min_buckets=1,
                                              limits={"e": {"max_concurrency": 1.0}}))
    arm = block["endpoints"]["e"]["current"]
    assert arm["service_time_ms"] == {"mean": 20000.0, "max": 20000}
    assert arm["demand"]["concurrency"]["peak"] == pytest.approx(20 / 60)
    assert block["window"]["first_bucket"] == T0.isoformat()
    # In 10 s buckets: each request arrives in the minute's first bucket
    # (:05, its recorded start), not its fourth (:35, `ts - latency_ms`).
    load = arm_load(rows, "current", bucket_seconds=10)["e"]
    starts = sorted(b for b, per in load.cells.items() if any(c[REQUESTS] for c in per.values()))
    assert [b % 6 for b in starts] == [0] * 12
    assert block["rows"]["backend_ms"] == 12 and block["rows"]["request_started_at"] == 12
    text = render_capacity_section(block)
    assert ("**Note:** 12 simulated row(s) record the served backend call's own duration "
            "(`backend_ms`)") in text
    assert "12 simulated row(s) record when the request started (`request_started_at`)" in text


def test_rows_from_before_the_columns_give_the_same_block_and_no_new_key_or_note():
    old = synthetic([(60 * i + 5, 50.0) for i in range(12)])
    block = capacity_block(old, CapacityPlan(min_buckets=1,
                                             limits={"e": {"max_concurrency": 1.0}}))
    assert set(block["rows"]) == {"simulated", "without_ts", "unusable_latency",
                                  "excluded_not_counted"}
    text = render_capacity_section(block)
    assert "backend_ms" not in text and "request_started_at" not in text
    # The same rows with both columns null are the same rows.
    nulls = [RowResult({**r.row, "backend_ms": None, "request_started_at": None},
                       r.current, r.proposed) for r in old]
    assert capacity_block(nulls, CapacityPlan(min_buckets=1,
                                              limits={"e": {"max_concurrency": 1.0}})) == block


def test_a_row_with_a_start_and_an_unusable_latency_is_not_counted_as_placed_at_ts():
    r = _row(0, start_s=10.0, latency_s=4.0, backend_s=3.0)
    r.row["latency_ms"] = -1.0
    others = [_row(i, start_s=60 * i, latency_s=1.0, backend_s=0.5) for i in range(1, 12)]
    block = capacity_block([r, *others], CapacityPlan(min_buckets=1))
    assert block["rows"]["unusable_latency"] == 0


def test_a_mixed_export_pools_backend_time_with_whole_request_latency():
    """An export spanning the upgrade: rows written before the columns carry
    only `latency_ms` (the whole request), newer ones `backend_ms`. The
    endpoint's mean pools the two kinds as they are -- documented in
    policy-simulator.md §11.5, not corrected."""
    new = [_row(i, start_s=60 * i, latency_s=9.0, backend_s=1.0) for i in range(2)]
    old = [_row(10 + i, start_s=600 + 60 * i, latency_s=5.0, backend_s=None, started=False)
           for i in range(2)]
    # (1000 + 1000 + 5000 + 5000) / 4
    assert endpoint_means([*new, *old]) == {"e": 3000}
    block = capacity_block([*new, *old], CapacityPlan(min_buckets=1))
    assert block["rows"]["backend_ms"] == 2 and block["rows"]["request_started_at"] == 2
    assert block["endpoints"]["e"]["current"]["service_time_ms"] == {"mean": 3000.0,
                                                                     "max": 5000}
