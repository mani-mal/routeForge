#!/usr/bin/env python3
"""B66 item 2: check the capacity ranges' coverage at an export's own shape.

Before a capacity range from `policy_simulate.py --capacity-ranges` is
quoted for an export, the block bootstrap has to cover what it claims at
that export's shape of traffic (design §4.5). This script:

1. profiles the export (content-free: arrival times, served calls' backend
   time and completion tokens; `capacity_coverage.profile_export`),
2. generates `--streams` independent synthetic streams of that shape
   (`capacity_coverage.shaped_process`: a minute-level on/off chain, an
   hour-level chain over the export's own hourly multipliers, and service
   times drawn from the export's own calls),
3. runs the capacity engine and its block bootstrap on each, at the stated
   limits, and reports how often each figure's nominal interval covers the
   median across streams (`COVERAGE_LOW`-`COVERAGE_HIGH` is adequate).

It also runs the steady, bursty and daily reference processes with
`--reference`. Nothing is written but stdout; nothing leaves the machine.

    uv run python scripts/capacity_block_coverage.py --export outcomes.jsonl \\
        --exclude-app cg-lab-test --exclude-app b138-guard-test \\
        --endpoint inkling-2-mini --limit max_concurrency=8 \\
        --limit output_tokens_per_minute=20000 --streams 200 --jobs 4
"""
from __future__ import annotations

import argparse
import sys
import time
from multiprocessing import Pool
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.eval.capacity_coverage import (  # noqa: E402
    COVERAGE_HIGH, COVERAGE_LOW, Process, adequate, coverage, fit_hour_sojourn, profile_export,
    shaped_process,
)
from app.eval.outcomes import load_export  # noqa: E402

HEADER = ("| process | limit | figure | truth (median) | coverage | coverage where the screen "
          "passes | mean width | block buckets | blocks | screen trips |\n"
          "|---|---|---|---|---|---|---|---|---|---|")
#: Exit code when the export-shaped process is not adequate (review M-4), so
#: the reference §11.10 operator step can be scripted.
NOT_ADEQUATE = 3


def _limits(pairs: list[str]) -> dict[str, float]:
    out = {}
    for pair in pairs:
        name, _, value = pair.partition("=")
        out[name] = float(value)
    return out


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--export", required=False, help="outcome export (NDJSON) to profile")
    p.add_argument("--exclude-app", action="append", default=[],
                   help="application id left out of the profile; repeatable")
    p.add_argument("--endpoint", default=None, help="profile only rows served by this endpoint")
    p.add_argument("--limit", action="append", default=[], metavar="NAME=VALUE",
                   help="a stated limit for the synthetic endpoint; repeatable")
    p.add_argument("--streams", type=int, default=200)
    p.add_argument("--replicates", type=int, default=200)
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("--bucket", type=int, default=60, help="bucket seconds (default 60)")
    p.add_argument("--block-buckets", type=int, default=None,
                   help="force the block length (default: the rule)")
    p.add_argument("--jobs", type=int, default=1, help="worker processes")
    p.add_argument("--reference", action="store_true",
                   help="also run the steady, bursty (rule and L=1) and daily processes")
    args = p.parse_args(argv)
    limits = _limits(args.limit) or {"max_concurrency": 0.5, "requests_per_minute": 4}

    processes: list[tuple[str, Process, int | None]] = []
    if args.export:
        records, _warnings = load_export(args.export)
        profile = profile_export(records, exclude_apps=tuple(args.exclude_app),
                                 endpoint=args.endpoint)
        print(f"Profile: {profile['rows']} rows over {profile['minutes']} minutes; "
              f"{profile['mean_per_minute']:.3f} arrivals a minute; "
              f"{profile['zero_minute_share']:.3f} of minutes empty; on-rate "
              f"{profile['on_rate']:.3f}, P(on->off) {profile['p_on_off']:.3f}, "
              f"P(off->on) {profile['p_off_on']:.3f}; {len(profile['hourly'])} hourly "
              f"multipliers from {min(profile['hourly']):.2f} to {max(profile['hourly']):.2f}; "
              f"{len(profile['calls'])} served calls drawn from.")
        print("Arrival autocorrelation by lag (minutes): "
              + ", ".join(f"{lag}: {value:.3f}" for lag, value in profile["acf"].items()))
        sojourn, model = fit_hour_sojourn(profile, seed=args.seed)
        print(f"Hour-level sojourn fitted to the export's variance-time curve: {sojourn:g} min.")
        print("Variance-time (m minutes: export / model): " + ", ".join(
            f"{m}: {profile['variance_time'][m]:.2f} / {model.get(m, 0.0):.2f}"
            for m in sorted(profile["variance_time"])))
        processes.append(("shaped", shaped_process(profile, hour_sojourn_minutes=sojourn),
                          args.block_buckets))
    if args.reference:
        processes += [("poisson", Process(kind="poisson"), None),
                      ("mmpp", Process(kind="mmpp"), None),
                      ("mmpp 60-min", Process(kind="mmpp", sojourn_minutes=60.0), None),
                      ("mmpp L=1", Process(kind="mmpp"), 1),
                      ("diurnal", Process(kind="diurnal"), None)]
    print(f"Limits: {limits}; {args.streams} streams x {args.replicates} resamples, seed "
          f"{args.seed}, {args.bucket} s buckets. Adequate: every figure covered in "
          f"{COVERAGE_LOW:.0%}-{COVERAGE_HIGH:.0%} of streams.\n")
    print(HEADER)
    verdicts = []
    shaped_ok = True
    with Pool(args.jobs) if args.jobs > 1 else _NoPool() as pool:
        for label, process, forced in processes:
            started = time.time()
            result = coverage(process, limits, streams=args.streams,
                              replicates=args.replicates, seed=args.seed,
                              bucket_seconds=args.bucket, block_buckets=forced,
                              map_fn=pool.map)
            result.process = label
            print("\n".join(result.rows()), flush=True)
            if label == "shaped":
                shaped_ok = adequate(result)
            verdicts.append(f"{label}: {'adequate' if adequate(result) else 'NOT adequate'} "
                            f"({time.time() - started:.0f} s)")
    print("\n" + "\n".join(verdicts))
    return 0 if shaped_ok else NOT_ADEQUATE


class _NoPool:
    """`Pool`'s context-manager interface, running in this process."""

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        return None

    @staticmethod
    def map(fn, items):
        return map(fn, items)


if __name__ == "__main__":
    sys.exit(main())
