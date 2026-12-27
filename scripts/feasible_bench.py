#!/usr/bin/env python3
"""FeasibleRouteBench CLI -- score routing strategies against the feasible
oracle (FeasibleRouteBench design spec).

    uv run python scripts/feasible_bench.py \\
        --suite eval/suites/starter.jsonl \\
        --endpoints eval/endpoints/healthcare-sim.yaml \\
        --variants eval/variants/b45.yaml --seed 0 --seconds-per-case 30

Simulated by default: no network call is made. `--live` calls the real
endpoints in the endpoint file (every eligible endpoint, for every case) and
first prints the call budget and asks for confirmation (`--yes` skips the
prompt for non-interactive use).

Writes `matrix.jsonl`, `choices.jsonl`, `metrics.json`, `report.md` and
`run.json` into `--out` (default `results/<utc timestamp>`). `--group-report`
adds `groups.json` and `groups.md`: every metric by placement, protection,
application and workload.

`--floor-bounds FILE` adds the `router_floor` arm (B80): the router with
quality floors on `enforce` and the lower bounds `scripts/floor_fit.py`
fitted on the calibration half of the suite; `--floor-split heldout` scores
every arm on the other half only (required, unless
`--floor-allow-unsplit` deliberately scores the calibration cases too). The
bounds must have been fitted on this suite (`suite_hash`). Its comparison lands in `metrics.json`'s
`router_floor` section and report.md -- a negative result included.

`--candidate FILE` is the offline router-version check: it scores a candidate
routing overlay beside the current routing config over the same sweep and
writes `check.json` and `check.md`. It applies nothing and promotes nothing --
an operator still edits `config/routing.yaml` by hand. The verdict line is
followed by the number of figures judged. `--check-holm` corrects the
regression calls for that number (Holm, family-wise). `--check-seeds A-B`
runs the check at every simulation seed from A to B (each into
`seed-<seed>/`, exactly the single run at that seed) and writes `seeds.json` /
`seeds.md`: when the seeds disagree the verdict is inconclusive (exit 4),
never a pass; a hard failure at any seed exits 2. Not with `--seed` or `--live`.
`--baseline-candidate FILE` compares the candidate with a second candidate
instead of the loaded config: FILE is laid over the loaded config in a scratch
config directory that must pass the boot config lint (deleted after; the real
config is never written), and every output names it as an overlay.

`--efforts low,medium,high` (B81 step 2a) also sweeps every case x endpoint
once per reasoning-effort level, sent as the client's own `reasoning_effort`,
single-shot (escalation 0, caches off), on a separate pipeline: it writes
`efforts.jsonl` and `efforts.json` (per endpoint x level: graded quality,
pass rate, completion tokens, cost) and changes no other output. An endpoint
that declares `reasoning_efforts` is swept only at the requested levels it
declares (the rest are listed as skipped); an undeclared one at every level. Simulated,
every level gets the same answer -- the simulated backend has no effort
model. An unknown level exits 2, like any other argument error, naming it.

Every `--live` run also writes `confidences.jsonl` (B67 item 5): each successful
sweep answer's recorded confidence and its source (`logprob` | `default`),
content-free, at no extra call. `--escalation` (needs `--live`) makes every router
arm replay the gateway's confidence escalation over the sweep matrix from those
confidences -- each hop's answer is that endpoint's sweep answer, so it costs 0
extra calls -- and lets a candidate state `confidence_escalation_threshold`,
`max_escalations` and `confidence_logprob_temperature`. A hop below its rule-8
floor exits 2. Not with `--check-seeds`.

`--from-run DIR` (B67 item 5, branch 2) replays a recorded `--live` run instead of
sweeping: it loads DIR's `matrix.jsonl`, `confidences.jsonl`, `run.json` and
`metrics.json` and makes NO model call (the backend is a tripwire: any call is exit 2).
`--suite`, `--endpoints` and `--seconds-per-case` must be the run's (digests checked),
and each case's re-derived eligible set must equal the endpoints the run swept; any
mismatch exits 1, naming it. With the run's own flags it reproduces its `metrics.json`
byte for byte. Not with `--live`, `--seed`, `--efforts`, `--keep-text` or `--check-seeds`.
`--escalation-sweep [LIST]` (needs `--escalation`) writes `escalation_sweep.json` /
`.md`: the baseline router arms at every threshold in LIST (`0.8,0.9` or `A:B:STEP`;
default 0.6 to 0.99), a descriptive table -- no verdict, no exit code, except that a
rule-8 floor violation at any threshold exits 2.

Exit codes: 0 ok; 1 load/usage error (or a declined live run); 2 policy
violation, empty-set mismatch, post-gate widening or pinned-served mismatch
(with `--candidate`: also any ineligible choice by the candidate, whatever the
tolerances). With `--candidate` only: 3 a named metric regressed beyond its
tolerance; 4 inconclusive.
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

# BEFORE any `app.*` import: litellm (imported transitively) fetches its model
# cost map over the network at import time unless this is set -- an
# air-gapped run would hang there, and "no network call in simulated mode"
# would be false. setdefault: an operator's explicit value still wins.
os.environ.setdefault("LITELLM_LOCAL_MODEL_COST_MAP", "True")

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.config.loader import load_settings  # noqa: E402
from app.eval.cases import SuiteError, load_suite  # noqa: E402
from app.eval.endpoints import EndpointFileError, load_endpoints  # noqa: E402
from app.eval.escalation_sweep import DEFAULT_GRID, SweepError, parse_sweep  # noqa: E402
from app.eval.groups import DEFAULT_MIN_GROUP_SIZE  # noqa: E402
from app.eval.runner import run_bench, run_check_seeds  # noqa: E402
from app.eval.strategies import DEFAULT_SECONDS_PER_CASE  # noqa: E402
from app.models import REASONING_EFFORTS  # noqa: E402
from app.eval.version_check import (  # noqa: E402
    CHECK_METRICS,
    CheckPlan,
    baseline_label,
    parse_seed_range,
    parse_tolerances,
    seeds_text,
    verdict_count_line,
)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="feasible_bench",
        description="Score routing strategies against the feasible oracle.")
    p.add_argument("--suite", required=True, help="case suite (JSONL)")
    p.add_argument("--endpoints", required=True, help="endpoint file (YAML)")
    p.add_argument("--out", default=None,
                   help="output directory (default: results/<utc timestamp>)")
    p.add_argument("--seed", type=int, default=None, help="simulation seed (default 0)")
    p.add_argument("--live", action="store_true",
                   help="call the real endpoints (costs money; asks first)")
    p.add_argument("--yes", action="store_true",
                   help="with --live: skip the confirmation prompt")
    p.add_argument("--keep-text", action="store_true",
                   help="persist completion text in matrix.jsonl")
    p.add_argument("--variants", default=None,
                   help="YAML mapping of variant name -> routing weights")
    p.add_argument("--fixed", default=None,
                   help="also score fixed:<slug> (falls back to cheapest when ineligible)")
    p.add_argument("--parity-tol", type=float, default=0.02,
                   help="max pass-rate gap for the headline cost claim (default 0.02)")
    p.add_argument("--seconds-per-case", type=float,
                   default=DEFAULT_SECONDS_PER_CASE,
                   help="synthetic case-clock spacing: case k is scored at "
                        "k x this many seconds; drives signal decay "
                        f"(default {DEFAULT_SECONDS_PER_CASE:g}; must be > 0)")
    p.add_argument("--group-report", action="store_true",
                   help="also write groups.json and groups.md: every metric by "
                        "placement, protection, application and workload")
    p.add_argument("--min-group-size", type=int, default=None,
                   help="fewest cases behind a printed group rate "
                        f"(default {DEFAULT_MIN_GROUP_SIZE}; needs --group-report "
                        "or --candidate)")
    p.add_argument("--candidate", default=None,
                   help="offline router-version check: a routeforge.router-candidate/v1 "
                        "file, scored beside the current routing config; writes "
                        "check.json and check.md and applies nothing")
    p.add_argument("--tolerance", action="append", default=None, metavar="METRIC=VALUE",
                   help="with --candidate: the most a metric may worsen, in its own "
                        f"units; repeatable (metrics: {', '.join(CHECK_METRICS)})")
    p.add_argument("--check-replicates", type=int, default=None,
                   help="with --candidate: resamples behind each range (default 1000)")
    p.add_argument("--check-interval", type=float, default=None,
                   help="with --candidate: the range's level (default 0.90)")
    p.add_argument("--check-seed", type=int, default=None,
                   help="with --candidate: the resampling seed (default 0)")
    p.add_argument("--check-holm", action="store_true",
                   help="with --candidate: correct the regression calls for the number "
                        "of figures judged (Holm's step-down, family-wise)")
    p.add_argument("--judge-compiled-groups", action="store_true",
                   help="with --candidate: also judge the compiled-policy groups "
                        "(compiled_placement, compiled_protection); by default they are "
                        "shown, not judged")
    p.add_argument("--baseline-candidate", default=None, metavar="FILE",
                   help="with --candidate: compare the candidate with this one instead "
                        "of with the routing config as loaded -- a second "
                        "routeforge.router-candidate/v1 file, laid over the loaded "
                        "config in a scratch config directory that must pass the boot "
                        "config lint; the real config is never written")
    p.add_argument("--check-seeds", default=None, metavar="A-B",
                   help="with --candidate: run the check at every simulation seed from "
                        "A to B and report the spread of verdicts; seeds that disagree "
                        "are inconclusive (exit 4), never a pass. Not with --seed/--live")
    p.add_argument("--floor-bounds", default=None,
                   help="a routeforge.floor-bounds/v1 file (scripts/floor_fit.py): "
                        "adds the router_floor arm -- the router with quality floors "
                        "on enforce and these lower bounds")
    p.add_argument("--floor-split", default=None, choices=("heldout",),
                   help="with --floor-bounds: score only the held-out half of the "
                        "seeded workload-stratified split (every arm)")
    p.add_argument("--floor-allow-unsplit", action="store_true",
                   help="with --floor-bounds and no --floor-split: score the arm on "
                        "every case, calibration half included (flagged as not a "
                        "held-out result)")
    p.add_argument("--split-seed", type=int, default=None,
                   help="with --floor-split: the split seed (default and required "
                        "value: the bounds file's seed)")
    p.add_argument("--efforts", default=None, metavar="L1,L2,...",
                   help="B81: also sweep each case x endpoint once per reasoning-effort "
                        "level, sent as the client's reasoning_effort (levels: "
                        f"{','.join(REASONING_EFFORTS)}); writes efforts.jsonl and "
                        "efforts.json and changes no other output")
    p.add_argument("--escalation", action="store_true",
                   help="B67 item 5, needs --live: every router arm replays confidence "
                        "escalation from the confidences recorded in this run (0 extra "
                        "calls); a candidate may then state confidence_escalation_"
                        "threshold, max_escalations and confidence_logprob_temperature")
    p.add_argument("--from-run", default=None, metavar="DIR",
                   help="B67 item 5: replay a recorded --live run's directory instead of "
                        "sweeping -- no model call; --suite, --endpoints and "
                        "--seconds-per-case must be the run's")
    p.add_argument("--escalation-sweep", nargs="?", const="", default=None,
                   metavar="LIST",
                   help="with --escalation: a descriptive table of the router arms at "
                        "each threshold in LIST (0.8,0.9 or A:B:STEP within [0, 1]; "
                        f"default {','.join(f'{t:g}' for t in DEFAULT_GRID)}); judges "
                        "nothing")
    return p


def parse_efforts(text: str) -> tuple[str, ...]:
    """`--efforts low,medium,high` -> `("low", "medium", "high")`, in the
    order given. An unknown level, an empty item or a repeat is a
    `ValueError` naming it."""
    levels = tuple(item.strip() for item in text.split(","))
    for level in levels:
        if level not in REASONING_EFFORTS:
            raise ValueError(f"--efforts: unknown reasoning effort level {level!r} "
                             f"(levels: {', '.join(REASONING_EFFORTS)})")
    repeated = sorted({lv for lv in levels if levels.count(lv) > 1})
    if repeated:
        raise ValueError(f"--efforts: level(s) given twice: {', '.join(repeated)}")
    return levels


def _confirm_live(suite: str, endpoints: str, assume_yes: bool, n_efforts: int = 0,
                  escalation: bool = False) -> bool:
    """Print the live call budget and endpoint list; ask unless `--yes`.
    Load errors here raise, exactly as they would inside the run."""
    cases, _ = load_suite(suite)
    specs, _ = load_endpoints(endpoints, live=True, tiers=load_settings().routing.tiers)
    n, m = len(cases), len(specs)
    k = 1 + n_efforts
    per = f" × {k} (default + {n_efforts} effort level(s))" if n_efforts else ""
    print(f"LIVE run: {n} cases × {m} endpoints{per} ≤ {n * m * k} calls")
    if escalation:
        print("  escalation replay: 0 extra calls")
    for spec in specs:
        print(f"  - {spec.slug} ({spec.provider}/{spec.tier}) -> {spec.live.endpoint}")
    if assume_yes:
        return True
    try:
        answer = input("Proceed? [y/N] ")
    except EOFError:
        answer = ""
    return answer.strip().lower() in ("y", "yes")


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    efforts: tuple[str, ...] = ()
    if args.efforts is not None:
        try:
            efforts = parse_efforts(args.efforts)
        except ValueError as exc:
            print(f"feasible_bench: usage error: {exc}", file=sys.stderr)
            return 2
    # A flag that would silently do nothing is a usage error.
    if args.min_group_size is not None and not (args.group_report or args.candidate):
        print("feasible_bench: load error: --min-group-size needs --group-report "
              "or --candidate", file=sys.stderr)
        return 1
    check_flags = {"--tolerance": args.tolerance, "--check-replicates": args.check_replicates,
                   "--check-interval": args.check_interval, "--check-seed": args.check_seed,
                   "--check-holm": args.check_holm or None,
                   "--judge-compiled-groups": args.judge_compiled_groups or None,
                   "--check-seeds": args.check_seeds,
                   "--baseline-candidate": args.baseline_candidate}
    given = [flag for flag, value in check_flags.items() if value is not None]
    if given and args.candidate is None:
        print(f"feasible_bench: load error: {', '.join(given)} needs --candidate",
              file=sys.stderr)
        return 1
    if args.escalation and args.check_seeds is not None:
        print("feasible_bench: load error: --check-seeds cannot be used with "
              "--escalation: the confidences and answers come from one recorded live "
              "draw; --check-seeds varies a simulated draw", file=sys.stderr)
        return 1
    if args.from_run is not None:
        clash = [flag for flag, on in (("--live", args.live), ("--seed", args.seed is not None),
                                       ("--efforts", args.efforts is not None),
                                       ("--keep-text", args.keep_text),
                                       ("--check-seeds", args.check_seeds is not None))
                 if on]
        if clash:
            print(f"feasible_bench: load error: --from-run replays a recorded run and "
                  f"makes no model call; it cannot be used with {', '.join(clash)}",
                  file=sys.stderr)
            return 1
    if args.escalation and not args.live and args.from_run is None:
        print("feasible_bench: load error: --escalation needs --live or --from-run: the "
              "simulated backend's confidence is a constant 1.0, so no threshold could "
              "fire and the flag would silently do nothing", file=sys.stderr)
        return 1
    sweep: tuple[float, ...] | None = None
    if args.escalation_sweep is not None:
        if not args.escalation:
            print("feasible_bench: load error: --escalation-sweep needs --escalation",
                  file=sys.stderr)
            return 1
        try:
            sweep = parse_sweep(args.escalation_sweep)
        except SweepError as exc:
            print(f"feasible_bench: load error: {exc}", file=sys.stderr)
            return 1
    seeds: list[int] | None = None
    if args.check_seeds is not None:
        if args.seed is not None:
            print("feasible_bench: load error: --check-seeds and --seed are exclusive "
                  "(the range names the seeds)", file=sys.stderr)
            return 1
        if args.live:
            print("feasible_bench: load error: --check-seeds varies the simulated draw "
                  "and cannot be used with --live", file=sys.stderr)
            return 1
        try:
            seeds = parse_seed_range(args.check_seeds)
        except ValueError as exc:
            print(f"feasible_bench: load error: {exc}", file=sys.stderr)
            return 1
    check_plan: CheckPlan | None = None
    if args.candidate is not None:
        defaults = CheckPlan()
        try:
            check_plan = CheckPlan(
                tolerances=parse_tolerances(args.tolerance or []),
                replicates=(defaults.replicates if args.check_replicates is None
                            else args.check_replicates),
                interval=(defaults.interval if args.check_interval is None
                          else args.check_interval),
                seed=defaults.seed if args.check_seed is None else args.check_seed,
                correction="holm" if args.check_holm else defaults.correction,
                judge_compiled_groups=args.judge_compiled_groups)
        except ValueError as exc:
            print(f"feasible_bench: load error: {exc}", file=sys.stderr)
            return 1
    out = args.out or str(
        REPO_ROOT / "results" / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ"))

    if args.live:
        try:
            if not _confirm_live(args.suite, args.endpoints, args.yes, len(efforts),
                                 escalation=args.escalation):
                print("feasible_bench: live run declined; no calls made", file=sys.stderr)
                return 1
        except (SuiteError, EndpointFileError, OSError, ValueError) as exc:
            print(f"feasible_bench: load error: {exc}", file=sys.stderr)
            return 1

    common = dict(
        live=args.live,
        keep_text=args.keep_text, variants_path=args.variants,
        parity_tol=args.parity_tol, fixed=args.fixed,
        seconds_per_case=args.seconds_per_case,
        group_report=args.group_report,
        min_group_size=(DEFAULT_MIN_GROUP_SIZE if args.min_group_size is None
                        else args.min_group_size),
        candidate_path=args.candidate, check_plan=check_plan,
        baseline_candidate_path=args.baseline_candidate,
        floor_bounds_path=args.floor_bounds, floor_split=args.floor_split,
        split_seed=args.split_seed, floor_allow_unsplit=args.floor_allow_unsplit,
        efforts=efforts)
    if args.escalation:   # only then: run_bench keeps its default call
        common["escalation"] = True
    if args.from_run is not None:   # only then: run_bench keeps its default call
        common["from_run"] = args.from_run
        print(f"REPLAY of {args.from_run}: makes no model call")
    if sweep is not None:
        common["escalation_sweep"] = sweep
    if seeds is not None:
        result = asyncio.run(run_check_seeds(
            args.suite, args.endpoints, out_dir=out, seeds=seeds, **common))
    else:
        result = asyncio.run(run_bench(
            args.suite, args.endpoints, out_dir=out,
            seed=args.seed, **common))
    if result.exit_code != 1:
        print(f"feasible_bench: results in {result.out_dir} (exit {result.exit_code})")
    if args.from_run is not None and result.exit_code in (0, 3, 4):
        print("feasible_bench: replay made 0 model calls")
    if result.check is not None and "baseline" in result.check:   # B67 item 6
        name = (result.check.get("candidate") or {}).get("name")
        print(f"feasible_bench: baseline: {baseline_label(result.check['baseline'])}, "
              f"candidate: {f'`{name}`' if name else 'the --candidate file'}")
    if result.check is not None and seeds is not None:
        doc = result.check
        spread = ", ".join(f"{v} {n}" for v, n in doc["spread"].items())
        print(f"feasible_bench: router-version check over seeds {seeds_text(doc)}: "
              f"{doc['verdict']} (seeds {'agree' if doc['agree'] else 'disagree'}: "
              f"{spread}) (nothing was applied)")
        figures = sorted({r["figures_judged"] for r in doc["per_seed"]})
        counts = (str(figures[0]) if len(figures) == 1
                  else f"{figures[0]} to {figures[-1]}")
        print(f"feasible_bench: figures judged per seed: {counts}")
    elif result.check is not None:
        print(f"feasible_bench: router-version check: {result.check['verdict']} "
              "(nothing was applied)")
        print(f"feasible_bench: {verdict_count_line(result.check)}")
    return result.exit_code


if __name__ == "__main__":
    sys.exit(main())
