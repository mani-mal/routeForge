"""B66 item 6 (approach A): what the token spread may and may not change.

The expected files in `fixtures/capacity_pre_item6/` were written by the
capacity and shadow modules of origin/main 2d777a7 -- the tree BEFORE the
spread (`GENERATED_FROM`) -- from the CASES below (`generate()`, run in an
export of that tree). A file regenerated from the current tree would only
say the tree agrees with itself, so never regenerate one to make this pass.

- No `output_tokens_per_minute` stated: the block is byte-identical.
- One stated: by design, only the output-token figures change (the stated
  limit's utilisation, the output-token demand, and a headline peak that is
  on that limit), and four disclosure keys are added. Every other figure
  -- concurrency, requests, `tokens_per_minute`, service time -- is
  byte-identical.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sys
from datetime import timedelta
from pathlib import Path

from app.eval.capacity import CapacityPlan, capacity_block
from app.eval.shadow import shadow_prices
from app.eval.simulate import ArmResult, RowResult
from tests.eval.sim_fixtures import BASE_SETTINGS, make_row
from tests.eval.test_capacity import (
    _DROP_MID,
    LIMITS,
    QUIET_THEN_BUSY,
    T0,
    mixed_traffic,
    one_endpoint,
    replay,
    three_endpoints,
    traffic,
)
from tests.eval.test_capacity_service_fit import _moved_world
from tests.eval.test_shadow_capacity import LIMITS as SHADOW_LIMITS
from tests.eval.test_shadow_capacity import rows as shadow_rows
from tests.eval.test_shadow_capacity import world as shadow_world

EXPECTED = Path(__file__).parent / "fixtures" / "capacity_pre_item6"
BASE = "2d777a7"
#: Keys item 6 adds beside a stated output-token limit.
ADDED = ("output_tokens_moved_share", "output_tokens_after_window", "output_tokens_spread",
         "output_tokens_after_window_share")
OTPM = "output_tokens_per_minute"

_NO_OTPM = {"local-cheap": {k: v for k, v in LIMITS["local-cheap"].items() if k != OTPM}}
_MOVED = {"local-cheap": {"max_concurrency": 1.0, OTPM: 500.0},
          "local-big": {"max_concurrency": 1.0, OTPM: 500.0}}


def _arm(model: str, completion: int) -> ArmResult:
    return ArmResult("routed", model, "onprem", "cheap", (model,), (), 0.0, None, "observed",
                     None, None, prompt_tokens=900, completion_tokens=completion)


def _long_generations() -> tuple[list[RowResult], dict]:
    """Agent-loop-like rows on one endpoint: 10 s to 4 min generations, one
    every 23 s, written with `backend_ms` and `request_started_at`."""
    out = []
    for i in range(120):
        service = 10_000 + (37_000 * i) % 230_000
        begin = T0 + timedelta(milliseconds=23_000 * i)
        written = begin + timedelta(milliseconds=service + 40)
        c = 40 + service // 25
        row = make_row(f"g{i:04d}", "app-a", ts=written.isoformat(),
                       latency_ms=float(service + 40), completion_tokens=c, attempts=["e"],
                       chosen="e", backend_ms=service, request_started_at=begin.isoformat(),
                       verify_mode="verified")
        out.append(RowResult(row, _arm("e", c), _arm("e", c)))
    return out, {}


def _fitted() -> tuple[list[RowResult], dict]:
    return _moved_world(), {}


#: name -> (rows, plan keywords, proposal body). Plain capacity blocks.
CASES = {
    "one_endpoint_no_output_limit": (
        lambda: replay(traffic(QUIET_THEN_BUSY), one_endpoint(), {"workload": {"volume_scale": 2}}),
        {"limits": _NO_OTPM}, {"workload": {"volume_scale": 2}}),
    "one_endpoint_all_limits": (
        lambda: replay(traffic(QUIET_THEN_BUSY), one_endpoint(), None), {"limits": LIMITS}, None),
    "replayed_three_endpoints": (
        lambda: replay(mixed_traffic(), three_endpoints(), _DROP_MID),
        {"limits": _MOVED, "min_buckets": 1}, _DROP_MID),
    "fitted_moved_no_output_limit": (
        _fitted, {"limits": {"e": {"max_concurrency": 1.0}}, "min_buckets": 1}, None),
    "fitted_moved_output_limit": (
        _fitted, {"limits": {"e": {"max_concurrency": 1.0, OTPM: 300.0}}, "min_buckets": 1},
        None),
    "long_generations_no_output_limit": (
        _long_generations, {"limits": {"e": {"max_concurrency": 4.0, "tokens_per_minute": 1e4}},
                            "min_buckets": 1}, None),
    "long_generations_output_limit": (
        _long_generations, {"limits": {"e": {"max_concurrency": 4.0, "tokens_per_minute": 1e4,
                                             OTPM: 1000.0}}, "min_buckets": 1}, None),
}
#: name -> shadow-price capacity limits (item 4's world).
SHADOW_CASES = {
    "shadow_no_output_limit": SHADOW_LIMITS,
    "shadow_output_limit": {**SHADOW_LIMITS,
                            "local-cheap": {**SHADOW_LIMITS["local-cheap"], OTPM: 2000.0}},
}


def _block(name: str) -> dict:
    if name in SHADOW_CASES:
        block = asyncio.run(shadow_prices(shadow_rows(), shadow_world(), base=BASE_SETTINGS,
                                          capacity=CapacityPlan(limits=SHADOW_CASES[name])))
        return block
    rows_fn, plan_kw, body = CASES[name]
    results, excluded = rows_fn()
    return capacity_block(results, CapacityPlan(**plan_kw), body, excluded=excluded)


def _dump(block: dict) -> str:
    return json.dumps(block, indent=1) + "\n"


def generate(out_dir: Path) -> None:
    """Write every expected file. Run ONLY in an export of the base tree."""
    out_dir.mkdir(parents=True, exist_ok=True)
    lines = [f"Written by app/eval/capacity.py and app/eval/shadow.py of origin/main {BASE}",
             "(before B66 item 6's token spread), from the CASES and SHADOW_CASES of",
             "tests/eval/test_capacity_item6_regression.py (`generate`).",
             "Never regenerate from a tree with item 6 in it.",
             "sha256 of each file as written (verified by the test):"]
    for name in sorted({*CASES, *SHADOW_CASES}):
        data = _dump(_block(name)).encode("utf-8")
        (out_dir / f"{name}.json").write_bytes(data)
        lines.append(f"{hashlib.sha256(data).hexdigest()}  {name}.json")
    (out_dir / "GENERATED_FROM").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _expected(name: str) -> dict:
    return json.loads((EXPECTED / f"{name}.json").read_text(encoding="utf-8"))


def _without_output_figures(node):
    """Everything but what item 6 changes by design: any figure keyed
    `output_tokens_per_minute` (a stated limit's utilisation, the demand),
    a peak object on that limit, `output_tokens_spanning_share`'s
    neighbours `ADDED`, and the shadow load cells of that limit."""
    if isinstance(node, dict):
        if node.get("limit") == OTPM:
            return "peak on output_tokens_per_minute"
        return {key: _without_output_figures(value) for key, value in node.items()
                if key != OTPM and key not in ADDED}
    if isinstance(node, list):
        return [_without_output_figures(value) for value in node]
    return node


def test_without_an_output_limit_the_block_is_byte_identical():
    for name in ("one_endpoint_no_output_limit", "fitted_moved_no_output_limit",
                 "long_generations_no_output_limit", "shadow_no_output_limit"):
        assert _dump(_block(name)) == (EXPECTED / f"{name}.json").read_text(encoding="utf-8"), \
            name


def test_with_an_output_limit_only_the_output_token_figures_change():
    changed = []
    for name in ("one_endpoint_all_limits", "replayed_three_endpoints",
                 "fitted_moved_output_limit", "long_generations_output_limit",
                 "shadow_output_limit"):
        now, before = _block(name), _expected(name)
        assert _without_output_figures(now) == _without_output_figures(before), name
        if now != before:
            changed.append(name)
    # The long generations are the case the spread is for: its figures move.
    assert "long_generations_output_limit" in changed


def test_the_long_generations_peak_falls_and_tokens_are_conserved():
    now = _block("long_generations_output_limit")["endpoints"]["e"]["current"]
    before = _expected("long_generations_output_limit")["endpoints"]["e"]["current"]
    assert now["demand"][OTPM]["peak"] < before["demand"][OTPM]["peak"]
    assert now["output_tokens_moved_share"] > 0.3
    # Nothing past the window in the current arm, so the window mean is unchanged.
    assert now["output_tokens_after_window"] == 0
    assert abs(now["demand"][OTPM]["mean_window"] - before["demand"][OTPM]["mean_window"]) \
        < 1e-9 * before["demand"][OTPM]["mean_window"]


def test_the_expected_files_name_the_tree_they_came_from_and_are_unchanged():
    recorded = (EXPECTED / "GENERATED_FROM").read_text(encoding="utf-8")
    assert BASE in recorded
    sums = dict(line.split("  ")[::-1] for line in recorded.splitlines()
                if len(line.split("  ")) == 2 and len(line.split("  ")[0]) == 64)
    assert set(sums) == {f"{name}.json" for name in {*CASES, *SHADOW_CASES}}
    for name, digest in sums.items():
        assert hashlib.sha256((EXPECTED / name).read_bytes()).hexdigest() == digest, name


if __name__ == "__main__":                       # run in an export of the base tree only
    generate(Path(sys.argv[1]))
