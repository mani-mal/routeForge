"""B66 item 3 + item 6: an export written before `backend_ms` gets exactly the
capacity figures it got before either item existed.

The expected blocks in `fixtures/capacity_pre_item3/` were written by the
capacity module of origin/main 80f0e99 -- the tree BEFORE any item-3 code
(`GENERATED_FROM`) -- from the cases below, which replay the existing
fixtures through the real `simulate()`. A file regenerated from the current
tree would only say the tree agrees with itself, so never regenerate one to
make this pass: a failure is a real change to what an older export reads.

The one addition such an export may carry is item 6's disclosure,
`output_tokens_spanning_share`, and only on an arm with a stated
`output_tokens_per_minute`. Since item 6's token spread (approach A), an arm
with that limit stated also has its output-token figures spread and three
more keys (`test_capacity_item6_regression.py` pins exactly that change
against the tree before it); every other key and figure is unchanged, byte
for byte.
"""
from __future__ import annotations

import hashlib
import json
from datetime import timedelta
from pathlib import Path

from app.eval.capacity import CapacityPlan, capacity_block
from app.eval.simulate import RowResult
from tests.eval.sim_fixtures import make_row
from tests.eval.test_capacity import (
    _DROP_MID,
    LIMITS,
    QUIET_THEN_BUSY,
    T0,
    arm_on,
    mixed_traffic,
    one_endpoint,
    replay,
    three_endpoints,
    traffic,
)

EXPECTED = Path(__file__).parent / "fixtures" / "capacity_pre_item3"

_NO_OTPM = {"local-cheap": {k: v for k, v in LIMITS["local-cheap"].items()
                            if k != "output_tokens_per_minute"}}
_MOVED = {"local-cheap": {"max_concurrency": 1.0, "output_tokens_per_minute": 500.0},
          "local-big": {"max_concurrency": 1.0, "output_tokens_per_minute": 500.0}}


def _moved() -> tuple[list[RowResult], dict]:
    """Old-style rows (no `backend_ms`): app-a served alone by `e`, app-b by
    `f`, a fifth of app-a's rows recorded as failed. The proposed arm moves
    every app-a row to `f`: the moved rows and the routed failure rows are
    what item 3 changes on a newer export, and get the mean here."""
    on_e, on_f = arm_on("e", 900.0, "observed"), arm_on("f", 2500.0, "observed")
    out = []
    for i in range(120):
        app, slug, arm = ("app-a", "e", on_e) if i % 2 else ("app-b", "f", on_f)
        latency = 400.0 + 37 * (i % 11) + (1500.0 if slug == "f" else 0.0)
        written = T0 + timedelta(seconds=20 * i, milliseconds=latency)
        extra = {"status": "backend_failed", "attempts": [slug], "chosen": None} if (
            app == "app-a" and i % 10 == 1) else {"attempts": [slug], "chosen": slug}
        row = make_row(f"m{i}", app, ts=written.isoformat(), latency_ms=latency,
                       completion_tokens=20 + 9 * (i % 13), **extra)
        out.append(RowResult(row, arm, on_f))
    return out, {}


#: name -> (rows, plan keywords, proposal body).
CASES = {
    "one_endpoint_no_output_limit": (
        lambda: replay(traffic(QUIET_THEN_BUSY), one_endpoint(), {"workload": {"volume_scale": 2}}),
        {"limits": _NO_OTPM}, {"workload": {"volume_scale": 2}}),
    "one_endpoint_all_limits": (
        lambda: replay(traffic(QUIET_THEN_BUSY), one_endpoint(), None),
        {"limits": LIMITS}, None),
    "replayed_three_endpoints": (
        lambda: replay(mixed_traffic(), three_endpoints(), _DROP_MID),
        {"limits": _MOVED, "min_buckets": 1}, _DROP_MID),
    "moved_rows_endpoint_mean": (
        _moved, {"limits": {"e": {"max_concurrency": 1.0}, "f": {
            "max_concurrency": 1.0, "output_tokens_per_minute": 300.0}}}, None),
}


def _strip_disclosure(block: dict) -> tuple[dict, list[str]]:
    """The block without item 6's key, and where it was found."""
    found = []
    for slug, entry in block["endpoints"].items():
        for arm, figures in entry.items():
            if "output_tokens_spanning_share" in figures:
                found.append(f"{slug}.{arm}")
                figures.pop("output_tokens_spanning_share")
    return block, found


def _block(name: str) -> dict:
    rows_fn, plan_kw, body = CASES[name]
    results, excluded = rows_fn()
    return capacity_block(results, CapacityPlan(**plan_kw), body, excluded=excluded)


def _expected(name: str) -> str:
    return (EXPECTED / f"{name}.json").read_text(encoding="utf-8")


def test_without_an_output_limit_the_block_is_byte_identical():
    block = _block("one_endpoint_no_output_limit")
    assert "service_fits" not in block
    assert json.dumps(block, indent=1) + "\n" == _expected("one_endpoint_no_output_limit")


def test_with_an_output_limit_only_the_disclosure_and_the_output_figures_change():
    from tests.eval.test_capacity_item6_regression import _without_output_figures
    for name in ("one_endpoint_all_limits", "replayed_three_endpoints",
                 "moved_rows_endpoint_mean"):
        block, found = _strip_disclosure(_block(name))
        assert found, name                       # beside every stated output limit
        assert "service_fits" not in block
        assert _without_output_figures(block) == _without_output_figures(
            json.loads(_expected(name))), name


def test_moved_rows_still_get_the_endpoint_mean_on_an_old_export():
    block = _block("moved_rows_endpoint_mean")
    sources = [figures["service_time_sources"] for entry in block["endpoints"].values()
               for figures in entry.values()]
    assert block["endpoints"]["f"]["proposed"]["service_time_sources"]["endpoint_mean"] == 60
    assert block["endpoints"]["e"]["current"]["service_time_sources"]["endpoint_mean"] == 12
    assert not any("endpoint_fit" in s for s in sources)


def test_the_expected_blocks_name_the_tree_they_came_from_and_are_unchanged():
    """A checksum per file, recorded when they were written from 80f0e99: a
    regenerated fixture fails here, not only in review."""
    recorded = (EXPECTED / "GENERATED_FROM").read_text(encoding="utf-8")
    assert "80f0e99" in recorded
    sums = dict(line.split("  ")[::-1] for line in recorded.splitlines()
                if len(line.split("  ")) == 2 and len(line.split("  ")[0]) == 64)
    assert set(sums) == {f"{name}.json" for name in CASES}
    for name, digest in sums.items():
        assert hashlib.sha256((EXPECTED / name).read_bytes()).hexdigest() == digest, name
