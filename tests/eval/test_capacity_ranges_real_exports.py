"""B66 item 2, fix round 1 (review I-3; design §4.4): the four committed lab
runs are too short to resample, and say so.

The exports under `docs/research/data/live-dgx-lab-2026-10-0{8,9}*/` are
committed research fixtures (traffic-generator personas, not lab training
data). Each is replayed on its recorded route -- both arms the endpoint the
row records, as `capacity_coverage.stream` builds them -- with a stated
concurrency limit on every endpoint it used. Only the times, the recorded
endpoint, backend milliseconds and token counts are read. Every run must come
back `insufficient` with its bucket and block counts: that is the honest
answer for 15 and 30 minutes of traffic.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from app.eval.capacity import CapacityPlan, LoadCache, backend_ms, capacity_block
from app.eval.capacity_ranges import MIN_BLOCKS, insufficient_text, range_lines, ranges_block
from app.eval.outcomes import _round6, load_export
from app.eval.simulate import ArmResult, RowResult
from app.eval.uncertainty import UncertaintyPlan

DATA = Path(__file__).resolve().parents[2] / "docs" / "research" / "data"
#: Design §4.4's table: one-minute buckets and 5-bucket blocks.
RUNS = {"live-dgx-lab-2026-10-08": (17, 3),
        "live-dgx-lab-2026-10-08-run2": (17, 3),
        "live-dgx-lab-2026-10-09-run3": (31, 6),
        "live-dgx-lab-2026-10-09-run4": (31, 6)}


def _replay(records: list[dict]) -> list[RowResult]:
    out = []
    for record in records:
        chosen = record.get("chosen")
        if record.get("status") != "ok" or not chosen:
            continue
        service = backend_ms(record)
        arm = ArmResult("routed", chosen, "onprem", record.get("tier_target") or "cheap",
                        (chosen,), (), 0.0, None if service is None else float(service),
                        "observed", None, None,
                        prompt_tokens=record.get("prompt_tokens"),
                        completion_tokens=record.get("completion_tokens"))
        out.append(RowResult(record, arm, arm))
    return out


@pytest.mark.parametrize("run", sorted(RUNS))
def test_each_lab_run_is_too_short_for_a_range(run):
    path = DATA / run / "outcomes.ndjson"
    if not path.exists():
        pytest.skip(f"{run}: export not in this checkout")
    records, _warnings = load_export(str(path))
    rows = _replay(records)
    assert rows
    plan = CapacityPlan(bucket_seconds=60, min_buckets=1,
                        limits={r.current.model: {"max_concurrency": 2} for r in rows})
    cache = LoadCache()
    block = _round6(capacity_block(rows, plan, None, reuse=cache))
    head = ranges_block(rows, plan, None, block, cache, UncertaintyPlan(replicates=10, seed=1))
    buckets, blocks = RUNS[run]
    assert head["insufficient"] is True and head["reason"] == "too_few_blocks"
    assert head["block_buckets"] == 5
    assert head["buckets"] == buckets and head["blocks"] == blocks and head["blocks_needed"] == MIN_BLOCKS
    assert "memory_check" not in head and "endpoints" not in head
    assert range_lines(head) == [insufficient_text(head), ""]
