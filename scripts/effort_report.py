"""Offline reasoning-effort A/B report CLI (B81 step 2a, design §9.2).

    uv run python scripts/effort_report.py --export outcomes.ndjson --out results/effort

Reads an admin NDJSON export (`GET /admin/outcomes/export`) and compares the
randomised `treatment` and `control` arms of the router-chosen reasoning
effort, per (app, workload) -- pre-treatment strata only; the served model is
shown as a descriptive outcome -- see `app/eval/effort_report.py`.
Writes a deterministic `summary.json` and a `report.md` into `--out`.
File-based only: no DB, no `app.api`, no serving import
(`tests/eval/test_isolation.py`). It applies nothing.

Exit codes: 0 ok (a group with too few rows per arm is warned about on
stderr and reported as `insufficient_data`); 1 load or usage error.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.eval.effort_report import render_effort_report, summarize_effort  # noqa: E402
from app.eval.outcomes import load_export  # noqa: E402


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="effort_report",
        description="Treatment vs control report for router-chosen reasoning effort.")
    p.add_argument("--export", required=True, help="NDJSON export file")
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument("--min-per-arm", type=int, default=30,
                   help="fewest rows per arm before a metric is judged (default 30)")
    p.add_argument("--interval", type=float, default=0.95,
                   help="bootstrap interval level (default 0.95)")
    p.add_argument("--resamples", type=int, default=2000,
                   help="bootstrap resamples per arm (default 2000)")
    p.add_argument("--seed", type=int, default=0, help="resampling seed (default 0)")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        records, warnings = load_export(args.export)
    except (OSError, ValueError) as exc:
        print(f"effort_report: load error: {exc}", file=sys.stderr)
        return 1
    for w in warnings:
        print(f"effort_report: warning: {w}", file=sys.stderr)
    try:
        summary = summarize_effort(records, min_per_arm=args.min_per_arm,
                                   interval=args.interval, resamples=args.resamples,
                                   seed=args.seed)
    except ValueError as exc:
        print(f"effort_report: usage error: {exc}", file=sys.stderr)
        return 1
    for w in summary["warnings"]:
        print(f"effort_report: warning: {w}", file=sys.stderr)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "summary.json").write_text(
        json.dumps(summary, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    (out / "report.md").write_text(render_effort_report(summary), encoding="utf-8")
    excluded = summary["excluded"].get("no_arm", 0)
    print(f"effort_report: {summary['n_armed']} armed rows, {excluded} excluded "
          f"(no arm), {len(summary['groups'])} group(s) -> {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
