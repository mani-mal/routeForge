"""Measure the bootstrap's real cost on synthetic shapes (B65 item 3).

Not run in CI (timing). Prints, per (rows, apps) shape, the seconds of
`results_block` at two replicate counts, the per-resample slope and the
one-off setup. Usage: uv run python scripts/measure_bootstrap_cost.py
"""
from __future__ import annotations

import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.eval.uncertainty import UncertaintyPlan, estimate_seconds, results_block  # noqa: E402
try:
    from tests.eval.test_uncertainty import _arm, _result, REJECTED  # noqa: E402
except ImportError as exc:  # run from a checkout with the tests/ tree
    raise SystemExit(f"needs the repo's tests/eval helpers (run from a full checkout): {exc}")

GRID = [(r, a) for r in (1_000, 10_000, 50_000) for a in (1, 10, 1000)]
# Replicate counts per shape: enough that the slope is not noise.
REPS = {1_000: (100, 1000), 10_000: (50, 400), 50_000: (20, 150)}
REPEATS = 3   # best of N: the least-disturbed run


def build(rows: int, apps: int, seed: int = 0):
    rng = random.Random(seed)
    out = []
    for i in range(rows):
        cost = rng.uniform(0.001, 0.02)
        cur = _arm("local-mid", cost)
        roll = rng.random()
        prop = cur if roll >= 0.34 else (
            _arm("local-cheap", cost * 0.2, latency=300.0, quality=0.5) if roll < 0.30
            else REJECTED)
        out.append(_result(i, f"app-{i % apps}", cur, prop))
    return out


def timed(results, reps: int) -> float:
    best = float("inf")
    for _ in range(REPEATS):
        t = time.process_time()
        results_block(results, UncertaintyPlan(replicates=reps, seed=0))
        best = min(best, time.process_time() - t)
    return best


if __name__ == "__main__":
    print("rows apps  t_low  t_high  per_resample  setup  estimate_per_resample")
    for rows, apps in GRID:
        res = build(rows, apps)
        low, high = REPS[rows]
        lo, hi = timed(res, low), timed(res, high)
        slope = (hi - lo) / (high - low)
        sizes = [rows // apps + (1 if k < rows % apps else 0) for k in range(apps)]
        est = estimate_seconds(UncertaintyPlan(replicates=1), [sizes])
        print(f"{rows} {apps} {lo:.3f} {hi:.3f} {slope:.5f} {lo - low * slope:.3f} {est:.5f}",
              flush=True)
