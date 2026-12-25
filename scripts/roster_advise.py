"""Offline model-roster advisor CLI (B84). Recommends; never changes anything.

    uv run python scripts/roster_advise.py --export outcomes.ndjson \
        --snapshot snapshot.json --out results/roster \
        [--observations observations.ndjson] [--candidates candidates.json]

Reads an outcome export (`GET /admin/outcomes/export`), a config snapshot
(`GET /admin/config-snapshot`), optionally a dump of the `endpoint_observations`
table and an operator-written candidates file, and writes `roster_advice.json`
plus `report.md` into `--out`. File-based only: no DB, no network, no admin
call, no serving import. See docs/reference/roster-advisor.md.

Exit codes: 0 output written; 2 an input failed to load or validate.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.eval import roster_advice as ra  # noqa: E402


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--export", required=True, help="routing_outcomes NDJSON export")
    p.add_argument("--snapshot", required=True, help="config snapshot JSON")
    p.add_argument("--out", required=True, help="directory to write the report into")
    p.add_argument("--observations", help="endpoint_observations dump (NDJSON or JSON array)")
    p.add_argument("--candidates", help="routeforge.roster-candidates/v1 file")
    p.add_argument("--min-samples", type=int, default=50)
    p.add_argument("--now", help="reference date YYYY-MM-DD (default: the snapshot's generated_at)")
    p.add_argument("--skip-malformed", action="store_true",
                   help="count and skip malformed export/observation records instead of failing")
    p.add_argument("--seed", type=int, default=0)
    args = p.parse_args(argv)
    try:
        if args.min_samples < 1:
            raise ra.AdvisorError("--min-samples must be >= 1")
        now = dt.date.fromisoformat(args.now) if args.now else None
        records, skipped_o = ra.load_export(args.export, skip_malformed=args.skip_malformed)
        snapshot = ra.load_snapshot(args.snapshot)
        obs, skipped_b = (ra.load_observations(args.observations, skip_malformed=args.skip_malformed)
                          if args.observations else (None, 0))
        cands = ra.load_candidates(args.candidates) if args.candidates else None
        cfg = ra.AdviceConfig(min_samples=args.min_samples, seed=args.seed)
        report = ra.advise(records, snapshot, observations=obs, candidates=cands,
                           now=now, config=cfg,
                           skipped={"outcomes": skipped_o, "observations": skipped_b})
    except (ra.AdvisorError, ValueError) as exc:
        print(f"roster_advise: {exc}", file=sys.stderr)
        return 2
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "roster_advice.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    (out / "report.md").write_text(ra.render_markdown(report), encoding="utf-8")
    print(f"roster_advise: wrote {out / 'roster_advice.json'} and {out / 'report.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
