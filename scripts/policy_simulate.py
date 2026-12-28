"""Offline policy-proposal simulator CLI (P3a Task 5, spec §8).

    uv run python scripts/policy_simulate.py --export outcomes.ndjson \
        --snapshot snapshot.json --proposal proposal.json --out results/sim

    uv run python scripts/policy_simulate.py --export outcomes.ndjson \
        --snapshot snapshot.json --scenarios scenarios.json --out results/cmp

Reads a `routing_outcomes` NDJSON export (`GET /admin/outcomes/export`), a
config snapshot (`GET /admin/config-snapshot`) and an operator-written policy
proposal (`routeforge.policy-proposal/v1`); replays every simulated row's
first routing decision under the snapshot as exported (`current`) and the
snapshot with the proposal applied (`proposed`); and writes a deterministic
`simulation.json` plus a human-readable `report.md` into `--out`.

With `--scenarios` (P3c-2) it instead replays every scenario of a
`routeforge.policy-scenarios/v1` file against one shared `current` arm and
writes `comparison.json` plus `report.md`. Scenarios are reported in file
order; nothing ranks or recommends one.

**Simulation only.** It never applies the proposal to a live deployment --
see `app/eval/simulate.py::REPORT_CAVEAT` and spec §2/§7 for what this does
and does not model.

File-based only: no DB, no `app.api`, no serving import
(`tests/eval/test_isolation.py`).

With `--switchyard-report` (B105) it instead reads the Switchyard advisor's shadow
columns and writes `switchyard.json` plus `switchyard.md`: agreement with the served
tier per app and workload, the role split, fallback causes, and the counterfactual
cost of following the advisor -- a fixed-feature replay (tier, model and cost; not
task success). See `app/eval/advisor_report.py` and docs/reference/policy-simulator.md.

With `--narrow` / `--match-*` or `--narrowing-scenario` (B97) it instead forecasts a
narrowing policy -- "calls matching X carry narrowing Y" -- and writes `narrowing.json`
plus `report.md`: routes moved, new rejections with their conflicting cores, on-prem load
per endpoint and cost. A **fixed-feature replay**: it does not predict how a harness's
trajectory would change. See `app/eval/narrowing.py`. Every mode now also replays each
row's recorded governance hint (B95), so a call that was narrowed live replays narrowed.

With `--uncertainty` (P3c-3) every figure also gets a range: a percentile
interval from a bootstrap over the simulated rows, written under one new
`uncertainty` key (and `shadow_prices.uncertainty`). It is sampling
variability only -- see `app/eval/uncertainty.py::UNCERTAINTY_CAVEAT`.
Without the flag every output is byte-identical to what it was before.

With a stated capacity (P3c-4) -- a `--capacity` file, or a `capacity` key in
the proposal or in any scenario -- the output also says how loaded each
endpoint would be: replayed demand per time bucket against the limits the
operator stated, under one new `capacity` key and a "Capacity" report
section. With `--shadow-prices` (B66 item 4) the shadow-prices section also
gets the load each binding non-security relaxation would put on the
endpoints; no price and no order changes. Every peak is printed with its
average over the whole window. Nothing is measured and nothing is managed -- see
`app/eval/capacity.py::CAPACITY_CAVEAT`. With no capacity stated anywhere
every output is byte-identical to what it was before.

With `--capacity-ranges` (B66 item 2; needs `--uncertainty`, a stated
capacity and `--proposal`) the capacity figures also get a range: a
percentile interval from resampling the window's time buckets in blocks
(`app/eval/capacity_ranges.py`), under `capacity.uncertainty`. A peak never
gets one. Without the flag every output is byte-identical to what it was
before. Check the ranges' coverage at the export's own shape with
`scripts/capacity_block_coverage.py` before quoting one.

Exit codes: 0 output written; 2 an input file failed to load, validate or
apply, or the flags do not combine; 3 the proposal (or any scenario)
introduces new rejections and `--fail-on-new-rejections` is set (for
CI/GitOps gating); 4 the baseline's agreement with the record -- the lower
of model agreement and outcome agreement (and, B81 step 2a, the reasoning-
effort agreement when the export records one) -- is below `--min-agreement`
(nothing is written); 5 `--switch-cost` found nothing evaluable -- no sequence
with two or more model calls and two or more eligible candidates on a later call
(it prints `not evaluable` with the reason counts; nothing is written).

With `--switch-cost` (B72 step 6, **replay only**) it instead groups the export into
sequences (`trajectory_key`, else `session`), prices each endpoint switch as the
re-processed prefix, and compares today's per-call ranking with a switch-aware pick
among each call's recorded eligible candidates; it writes `switch_cost.json` plus
`switch_cost.md`. It says nothing about live routing. See `app/eval/switch_cost.py`
and docs/reference/policy-simulator.md §14.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import sys
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from app.apps.snapshot import SERVING_POLICY_FIELDS  # noqa: E402
from app.config.lint import ConfigLintError  # noqa: E402
from app.config.loader import load_settings  # noqa: E402
from app.eval.advisor_report import advisor_report, render_advisor_report  # noqa: E402
from app.eval.capacity import (  # noqa: E402
    DEFAULT_BUCKET_SECONDS, DEFAULT_MIN_BUCKETS, MAX_BUCKET_SECONDS, CapacityError, CapacityPlan,
    LoadCache, build_plan, capacity_block, declared_limits, load_capacity, render_capacity_section, sets_volume,
    shadow_plan, states_capacity,
)
from app.eval.capacity import plan_inputs as capacity_inputs  # noqa: E402
from app.eval.capacity_ranges import ranges_block  # noqa: E402
from app.eval.narrowing import (  # noqa: E402
    NarrowingScenarioError, forecast, forecast_doc, load_scenario, parse_scenario,
    render_forecast,
)
from app.eval.outcomes import _round6, load_export  # noqa: E402
from app.eval.proposal import (  # noqa: E402
    ProposalError, apply_proposal, assumptions_block, load_proposal, normalized_edits,
)
from app.eval.scenario import (  # noqa: E402
    SnapshotError, build_scenario, close_scenario, load_snapshot,
)
from app.eval.scenarios import (  # noqa: E402
    ComparisonInvariantError, ScenarioError, compare, comparison_doc, load_scenarios,
    render_comparison,
)
from app.eval.switch_cost import (  # noqa: E402
    DEFAULT_SWITCH_LAMBDA, EXIT_NOT_EVALUABLE, render_refusal, render_switch_cost,
    switch_cost_report,
)
from app.eval.shadow import ShadowInvariantError, render_shadow_section, shadow_prices  # noqa: E402
from app.eval.simulate import (  # noqa: E402
    REPORT_CAVEAT, _excluded_lines, agreement_ok, baseline_check, parse_since, render_report,
    rows_block, select_rows, simulate, summarize,
)
from app.eval.uncertainty import (  # noqa: E402
    MAX_REPLICATES, UncertaintyPlan, app_sizes, cost_line, level_text, load_posteriors,
    min_replicates, plan_block, plan_inputs, render_uncertainty_section, results_block,
    tail_index, window_days,
)


async def _shadow_rows(records: list[dict], snapshot: dict, base, since) -> dict:
    """B63: the `rows` block for a shadow-prices-only run, which has no
    `simulate()` pass to read it from. Same selection `shadow_prices` makes
    over the baseline scenario, so the counts describe the rows it priced."""
    scn = await build_scenario(snapshot, base=base)
    try:
        rows, excluded = select_rows(records, set(scn.apps), since=since)
    finally:
        await close_scenario(scn)
    return rows_block(rows, excluded)


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="policy_simulate",
        description="Offline counterfactual simulator for a policy proposal.")
    p.add_argument("--export", required=True, help="routing_outcomes NDJSON export file")
    p.add_argument("--snapshot", required=True, help="GET /admin/config-snapshot JSON file")
    p.add_argument("--proposal", default=None,
                   help="routeforge.policy-proposal/v1 JSON file "
                        "(required unless --shadow-prices or --scenarios is given)")
    p.add_argument("--scenarios", default=None,
                   help="routeforge.policy-scenarios/v1 JSON file: compare its scenarios "
                        "side by side (P3c-2). Not combinable with --proposal or "
                        "--shadow-prices.")
    p.add_argument("--switchyard-report", action="store_true",
                   help="B105: report on the Switchyard advisor's shadow data instead of "
                        "simulating a proposal: agreement with the served tier per app and "
                        "workload, role split, fallback causes, and the counterfactual cost "
                        "of following the advisor (a fixed-feature replay: tier, model and "
                        "cost only, not task success). Writes switchyard.json and "
                        "switchyard.md. Not combinable with --proposal, --scenarios, "
                        "--shadow-prices or --fail-on-new-rejections")
    p.add_argument("--narrowing-scenario", default=None, metavar="FILE",
                   help="B97: routeforge.narrowing-scenario/v1 JSON file -- forecast "
                        "\"calls matching X carry narrowing Y\" (a fixed-feature replay: "
                        "routes, rejections, on-prem load and cost; not how a harness's "
                        "trajectory would change). Writes narrowing.json and report.md. "
                        "Not combinable with --narrow/--match-*, --proposal, --scenarios, "
                        "--shadow-prices, --switchyard-report or --capacity")
    p.add_argument("--narrow", action="append", default=None, metavar="NARROWING",
                   help="B97: a narrowing the matched calls carry, from the governance "
                        "vocabulary: placement=onprem_only, max_tier=(cheap|mid|frontier), "
                        "require_verification, no_cache. Repeatable; needs a --match-* flag")
    p.add_argument("--match-app", action="append", default=None, metavar="GLOB",
                   help="B97: match calls of this application id (glob; repeatable)")
    p.add_argument("--match-state", default=None, metavar="GLOB",
                   help="B97: match calls whose RECORDED governance_state matches (exact or "
                        "glob); a call that sent no hint never matches")
    p.add_argument("--match-workload", default=None, metavar="SLUG",
                   help="B97: match calls of this workload slug (\"(untagged)\" for none)")
    p.add_argument("--match-share", type=float, default=None, metavar="F",
                   help="B97: of the otherwise-matching calls, a deterministic fraction in "
                        "(0, 1] chosen by a hash of the request_id -- for a deployment that "
                        "records no hints yet")
    p.add_argument("--out", required=True, help="output directory")
    p.add_argument("--config-dir", default="config",
                   help="base config directory the snapshot is overlaid onto (default: config)")
    p.add_argument("--fail-on-new-rejections", action="store_true",
                   help="exit 3 if the proposal (or any scenario) newly rejects any "
                        "simulated row")
    p.add_argument("--shadow-prices", action="store_true",
                   help="price what each constraint costs (P3c-1); makes --proposal optional")
    p.add_argument("--max-relaxations", type=int, default=None,
                   help="cap on relaxations evaluated with --shadow-prices (default: 50)")
    p.add_argument("--since", default=None, metavar="TS",
                   help="ISO-8601 UTC timestamp; rows before it are excluded "
                        "(counted as before_since). Applies to every mode.")
    p.add_argument("--min-agreement", type=float, default=None, metavar="X",
                   help="0..1; exit 4 and write nothing when the baseline's agreement "
                        "with the record is below X (or not computable). The lower of two "
                        "rates is compared: model agreement (first pick vs the recorded "
                        "first attempt) and outcome agreement (routed/rejected vs the "
                        "recorded status)")
    p.add_argument("--uncertainty", action="store_true",
                   help="add a range to every figure (P3c-3): a percentile interval from "
                        "a bootstrap over the simulated rows, resampled within each "
                        "application. Sampling variability only. Applies to every mode; "
                        "off by default")
    p.add_argument("--bootstrap", type=int, default=None, metavar="N",
                   help=f"bootstrap resamples, 1..{MAX_REPLICATES} (default: 1000). "
                        "Needs --uncertainty")
    p.add_argument("--interval", type=float, default=None, metavar="P",
                   help="interval level, strictly between 0 and 1 (default: 0.90). "
                        "Needs --uncertainty")
    p.add_argument("--seed", type=int, default=None, metavar="S",
                   help="bootstrap seed, an integer >= 0 (default: 0). Needs --uncertainty")
    p.add_argument("--min-rows", type=int, default=None, metavar="K",
                   help="a bucket with fewer rows gets \"insufficient data\" instead of a "
                        "range (default: 30). Needs --uncertainty")
    p.add_argument("--quality-posteriors", action="append", default=None, metavar="FILE",
                   help="a P2b-3 recommendation.json that was applied; repeatable. Its "
                        "Beta posteriors add quality-label uncertainty for the calibrated "
                        "qualities of that set. Needs --uncertainty")
    p.add_argument("--capacity", default=None, metavar="FILE",
                   help="routeforge.capacity-assumptions/v1 JSON file (P3c-4): the limits "
                        "the operator STATES for endpoints as they are today, and optionally "
                        "a volume scale; both hold in both arms. Adds a capacity section "
                        "(with --shadow-prices, the load under each relaxation). "
                        "Needs --proposal, --scenarios or --shadow-prices")
    p.add_argument("--capacity-bucket", type=int, default=None, metavar="SECONDS",
                   help=f"time bucket for demand, 1..{MAX_BUCKET_SECONDS} "
                        f"(default: {DEFAULT_BUCKET_SECONDS}). Needs a stated capacity")
    p.add_argument("--capacity-min-buckets", type=int, default=None, metavar="K",
                   help="with fewer buckets in which a request arrived the capacity section says "
                        f"\"window too short\" instead of a utilisation (default: "
                        f"{DEFAULT_MIN_BUCKETS}). Needs a stated capacity")
    p.add_argument("--capacity-ranges", action="store_true",
                   help="add a range to the capacity figures (B66 item 2): a percentile "
                        "interval from resampling the window's time buckets in blocks. Uses "
                        "--bootstrap, --interval and --seed. Needs --uncertainty, a stated "
                        "capacity and --proposal")
    p.add_argument("--capacity-block", type=int, default=None, metavar="SECONDS",
                   help="lengthen the capacity ranges' block to at least SECONDS (never "
                        "shorter than its rule). Needs --capacity-ranges")
    p.add_argument("--switch-cost", action="store_true",
                   help="B72 step 6, replay only: group the export into sequences "
                        "(trajectory_key, else session), price each endpoint switch as the "
                        "re-processed prefix, and compare per-call ranking with a "
                        "switch-aware pick among each call's recorded eligible candidates. "
                        "Writes switch_cost.json + switch_cost.md; exit 5 (nothing "
                        "written) when nothing is evaluable. A mode of its own")
    p.add_argument("--switch-lambda", type=float, default=None, metavar="X",
                   help=f"lambda_S >= 0, the weight of the switch term on the score's cost "
                        f"scale (default: {DEFAULT_SWITCH_LAMBDA:g}). Needs --switch-cost")
    return p


def _capacity_ranges_refusal(args: argparse.Namespace, plan, capacity_plan) -> str | None:
    """Why `--capacity-ranges` / `--capacity-block` cannot run, or None.
    Nothing given that would silently do nothing (B66 item 2)."""
    if args.capacity_block is not None and not args.capacity_ranges:
        return "--capacity-block given without --capacity-ranges"
    if not args.capacity_ranges:
        return None
    if args.capacity_block is not None and args.capacity_block < 1:
        return "--capacity-block must be an integer >= 1"
    if plan is None:
        return "--capacity-ranges needs --uncertainty (it uses --bootstrap, --interval, --seed)"
    if capacity_plan is None:
        return "--capacity-ranges needs a stated capacity (--capacity, or a proposal's capacity key)"
    if not args.proposal:
        return ("--capacity-ranges needs --proposal: ranges are computed for a proposal's "
                "capacity section only")
    return None


def _capacity_plan(args: argparse.Namespace, snapshot: dict,
                   proposals: list[dict]) -> CapacityPlan | None:
    """The capacity plan (P3c-4), or None when no capacity is stated
    anywhere -- no `--capacity` file and no `capacity` key in any proposal.
    Raises `ValueError` (`CapacityError` is one) or `OSError` for a file
    that does not load, a flag out of range, and for every input that would
    otherwise silently do nothing: a tuning flag or a `volume_scale` with no
    capacity stated, or a capacity file with no proposed arm to measure."""
    tuning = [flag for flag, value in (("--capacity-bucket", args.capacity_bucket),
                                       ("--capacity-min-buckets", args.capacity_min_buckets))
              if value is not None]
    # B66: limits the snapshot's onboarded rows declare count as stated, but
    # only when there is a second arm to measure them against -- a proposal's,
    # or (B66 item 4) each shadow-price relaxation's. Any other run never fails
    # because a snapshot happens to declare one.
    declared = (bool(proposals) or args.shadow_prices) and bool(declared_limits(snapshot))
    if args.capacity is None and not declared and not any(states_capacity(p) for p in proposals):
        if tuning:
            raise ValueError(f"{', '.join(tuning)} given with no capacity stated "
                             "(--capacity, or a proposal's capacity key)")
        if any(sets_volume(p) for p in proposals):
            raise ValueError("workload.volume_scale is set but no capacity is stated "
                             "(--capacity, or a proposal's capacity key); it would change "
                             "nothing")
        return None
    if not proposals and not args.shadow_prices:
        raise ValueError("--capacity needs --proposal, --scenarios or --shadow-prices: "
                         "there is no second arm to measure")
    doc, sha256 = load_capacity(args.capacity) if args.capacity is not None else (None, None)
    return build_plan(
        doc, sha256, snapshot,
        bucket_seconds=(DEFAULT_BUCKET_SECONDS if args.capacity_bucket is None
                        else args.capacity_bucket),
        min_buckets=(DEFAULT_MIN_BUCKETS if args.capacity_min_buckets is None
                     else args.capacity_min_buckets))


def _uncertainty_plan(args: argparse.Namespace) -> UncertaintyPlan | None:
    """The `--uncertainty` plan, or None without the flag. Raises
    `ValueError` (`UncertaintyError` is one) or `OSError` for a tuning flag
    given without `--uncertainty`, a value out of range, or a posterior file
    that does not load."""
    tuning = (("--bootstrap", args.bootstrap), ("--interval", args.interval),
              ("--seed", args.seed), ("--min-rows", args.min_rows),
              ("--quality-posteriors", args.quality_posteriors))
    if not args.uncertainty:
        given = [flag for flag, value in tuning if value is not None]
        if given:
            raise ValueError(f"{', '.join(given)} given without --uncertainty")
        return None
    defaults = UncertaintyPlan()
    posteriors, files = load_posteriors(args.quality_posteriors or [])
    return UncertaintyPlan(
        replicates=defaults.replicates if args.bootstrap is None else args.bootstrap,
        interval=defaults.interval if args.interval is None else args.interval,
        seed=defaults.seed if args.seed is None else args.seed,
        min_rows=defaults.min_rows if args.min_rows is None else args.min_rows,
        posteriors=posteriors, posterior_files=files)


def _note(line: str) -> None:
    """A progress line for the operator: stderr, never stdout (stdout is the
    two output paths)."""
    print(line, file=sys.stderr, flush=True)


def _shown(rate: float | None) -> str:
    return "n/a" if rate is None else f"{rate:.6g}"


def _below_min_agreement(baseline: dict, minimum: float) -> int:
    """Print why the `--min-agreement` gate refused the run; return exit 4.
    Both rates and both outcome-disagreement counts are named, so the
    operator can tell a wrong-model replay (B55) from a wrong-outcome one
    (B60) without re-running."""
    # B81 step 2a: the effort agreement is a third term only when computed.
    effort = ("" if "effort_agreement" not in baseline else
              f", reasoning-effort agreement {_shown(baseline['effort_agreement'])} over "
              f"{baseline['effort_rows_compared']} rows that record one")
    print(f"policy_simulate: baseline agreement {_shown(baseline['agreement'])} over "
          f"{baseline['rows_compared']} compared rows, outcome agreement "
          f"{_shown(baseline['outcome_agreement'])} over "
          f"{baseline['outcome_rows_compared']} simulated rows "
          f"({baseline['recorded_rejected_but_routed']} recorded rejected but routed, "
          f"{baseline['recorded_routed_but_rejected']} recorded routed but rejected)"
          f"{effort}: below --min-agreement {minimum:g} "
          f"({'the lowest' if effort else 'the lower of the two'} is compared; n/a "
          "never passes); nothing written", file=sys.stderr)
    return 4


def _switchyard_report(args: argparse.Namespace, *, records: list[dict], warnings: list[str],
                       snapshot: dict, base, since, plan: UncertaintyPlan | None,
                       inputs: dict) -> int:
    """B105: the advisor shadow report -> `switchyard.json` + `switchyard.md`.
    Honours `--min-agreement` against the report's own baseline replay."""
    try:
        doc = asyncio.run(advisor_report(records, snapshot, base=base, inputs=inputs,
                                         since=since, plan=plan))
    except (SnapshotError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if args.min_agreement is not None and not agreement_ok(doc["baseline"], args.min_agreement):
        return _below_min_agreement(doc["baseline"], args.min_agreement)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / "switchyard.json", out / "switchyard.md"
    json_path.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_advisor_report(doc), encoding="utf-8")
    print(f"policy_simulate: switchyard report, {doc['rows']['simulated']} rows simulated "
          f"({len(warnings)} export warnings) -> {out}")
    print(str(json_path))
    print(str(md_path))
    return 0


def _switch_cost(args: argparse.Namespace, *, records: list[dict], warnings: list[str],
                 snapshot: dict, since, inputs: dict) -> int:
    """B72 step 6 (offline): `switch_cost.json` + `switch_cost.md`, or
    `not evaluable` and exit 5 with nothing written."""
    lam = DEFAULT_SWITCH_LAMBDA if args.switch_lambda is None else args.switch_lambda
    try:
        doc = switch_cost_report(records, snapshot, lam=lam, since=since, inputs=inputs)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if not doc["evaluable"]:
        sys.stdout.write(render_refusal(doc))
        return EXIT_NOT_EVALUABLE
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / "switch_cost.json", out / "switch_cost.md"
    json_path.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_switch_cost(doc), encoding="utf-8")
    print(f"policy_simulate: switch-cost replay, {doc['sequences']['evaluated']} sequences "
          f"evaluated ({len(warnings)} export warnings) -> {out}")
    print(str(json_path))
    print(str(md_path))
    return 0


def _narrowing_scenario(args: argparse.Namespace):
    """B97: the narrowing scenario from `--narrowing-scenario FILE` or the
    inline `--narrow` / `--match-*` flags, or `(None, None)` when neither is
    given. Raises `NarrowingScenarioError` for anything invalid."""
    inline = {"app": args.match_app, "state": args.match_state,
              "workload": args.match_workload, "share": args.match_share}
    inline = {k: v for k, v in inline.items() if v is not None}
    if args.narrowing_scenario is not None:
        if inline or args.narrow:
            raise NarrowingScenarioError(
                "--narrowing-scenario cannot be combined with --narrow or --match-*")
        return load_scenario(args.narrowing_scenario)
    if not inline and not args.narrow:
        return None, None
    doc = {"schema": "routeforge.narrowing-scenario/v1", "match": inline,
           "narrowing": args.narrow or []}
    return parse_scenario(doc), hashlib.sha256(
        json.dumps(doc, sort_keys=True).encode("utf-8")).hexdigest()


def _narrowing_forecast(args: argparse.Namespace, *, records: list[dict], warnings: list[str],
                        snapshot: dict, scn, base, since, plan: UncertaintyPlan | None,
                        inputs: dict) -> int:
    """B97: replay the scenario, write `narrowing.json` + `report.md`."""
    try:
        results, excluded, matched = asyncio.run(
            forecast(records, snapshot, scn, base=base, since=since))
    except (SnapshotError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    doc = forecast_doc(results, excluded, matched, scn, inputs=inputs)
    if args.min_agreement is not None and not agreement_ok(doc["baseline"], args.min_agreement):
        return _below_min_agreement(doc["baseline"], args.min_agreement)
    report = render_forecast(doc)
    if plan is not None:
        block = plan_block(plan)
        _note(cost_line(plan, [app_sizes(results)]))
        block.update(results_block(results, plan, days=window_days(doc["inputs"]["window"])))
        doc["uncertainty"] = block
        report += "\n" + render_uncertainty_section(block)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    json_path, md_path = out / "narrowing.json", out / "report.md"
    json_path.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    md_path.write_text(report, encoding="utf-8")
    print(f"policy_simulate: narrowing forecast (fixed-feature replay), "
          f"{doc['matched']['rows']} of {doc['rows']['simulated']} rows matched "
          f"({len(warnings)} export warnings) -> {out}")
    print(str(json_path))
    print(str(md_path))
    if args.fail_on_new_rejections and doc["totals"]["newly_rejected"] > 0:
        return 3
    return 0


def _compare_scenarios(args: argparse.Namespace, *, records: list[dict], warnings: list[str],
                       snapshot: dict, scenarios_doc: dict, inputs: dict, base,
                       since, plan: UncertaintyPlan | None,
                       capacity: CapacityPlan | None = None) -> int:
    """`--scenarios` mode (P3c-2): replay every scenario against one shared
    `current` arm, then write `comparison.json` and `report.md`."""
    try:
        if (plan is not None or capacity is not None) and args.min_agreement is not None:
            # `compare` returns the baseline the gate reads only after it has
            # bootstrapped every scenario (P3c-3) and built every scenario's
            # capacity block (P3c-4), which can itself refuse the run (exit
            # 2). One extra replay of the snapshot keeps a run the gate
            # refuses from paying for the bootstraps, and makes the gate the
            # first to refuse, as it is in `--proposal` mode.
            early = asyncio.run(baseline_check(records, snapshot, base=base, since=since))
            if not agreement_ok(early, args.min_agreement):
                return _below_min_agreement(early, args.min_agreement)
        comparison = asyncio.run(compare(records, snapshot, scenarios_doc, base=base,
                                         since=since, uncertainty=plan, notify=_note,
                                         capacity=capacity))
    except CapacityError as exc:
        # P3c-4: something a scenario asserts cannot be placed (a latency
        # above 24 hours). Named, exit 2, nothing written.
        print(f"error: capacity: {exc}", file=sys.stderr)
        return 2
    except (SnapshotError, ProposalError, ScenarioError) as exc:
        # All-or-nothing (spec §3): one invalid scenario fails the whole
        # file, named `scenarios[<i>](<name>).proposal.<path>`.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ComparisonInvariantError as exc:
        print(f"error: internal invariant: {exc}", file=sys.stderr)
        return 2

    if args.min_agreement is not None and not agreement_ok(comparison.baseline,
                                                           args.min_agreement):
        return _below_min_agreement(comparison.baseline, args.min_agreement)

    doc = comparison_doc(comparison, inputs=inputs)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    comparison_path = out / "comparison.json"
    report_path = out / "report.md"
    comparison_path.write_text(json.dumps(doc, sort_keys=True, indent=2) + "\n",
                               encoding="utf-8")
    report_path.write_text(render_comparison(doc), encoding="utf-8")

    print(f"policy_simulate: {doc['rows']['simulated']} rows simulated under "
          f"{len(doc['scenarios'])} scenario(s) ({len(warnings)} export warnings) -> {out}")
    print(str(comparison_path))
    print(str(report_path))

    if args.fail_on_new_rejections and any(row["newly_rejected"] > 0 for row in doc["table"]):
        return 3
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)

    if args.switch_lambda is not None and not args.switch_cost:
        parser.error("--switch-lambda needs --switch-cost")
    if args.switch_cost:
        others = [f for f, on in (
            ("--proposal", args.proposal), ("--scenarios", args.scenarios),
            ("--shadow-prices", args.shadow_prices),
            ("--switchyard-report", args.switchyard_report),
            ("--narrowing-scenario", args.narrowing_scenario), ("--narrow", args.narrow),
            ("--match-*", args.match_app or args.match_state is not None
             or args.match_workload is not None or args.match_share is not None),
            ("--capacity", args.capacity is not None or args.capacity_ranges),
            ("--uncertainty", args.uncertainty), ("--min-agreement",
                                                  args.min_agreement is not None),
            ("--fail-on-new-rejections", args.fail_on_new_rejections),
            ("--max-relaxations", args.max_relaxations is not None)) if on]
        if others:
            parser.error(f"--switch-cost (the switch-cost replay) cannot be combined with "
                         f"{', '.join(others)}")

    narrowing_flags = [f for f, v in (
        ("--narrowing-scenario", args.narrowing_scenario), ("--narrow", args.narrow),
        ("--match-app", args.match_app), ("--match-state", args.match_state),
        ("--match-workload", args.match_workload), ("--match-share", args.match_share))
        if v is not None]
    if narrowing_flags and (args.proposal or args.scenarios or args.shadow_prices
                            or args.switchyard_report or args.capacity is not None
                            or args.capacity_bucket is not None
                            or args.capacity_min_buckets is not None):
        parser.error(f"{', '.join(narrowing_flags)} (the narrowing forecast) cannot be combined "
                     "with --proposal, --scenarios, --shadow-prices, --switchyard-report or "
                     "--capacity")
    if args.switchyard_report and (args.proposal or args.scenarios or args.shadow_prices
                                   or args.fail_on_new_rejections):
        parser.error("--switchyard-report cannot be combined with --proposal, --scenarios, "
                     "--shadow-prices or --fail-on-new-rejections")
    if args.scenarios and (args.proposal or args.shadow_prices):
        # Shadow prices of N scenarios is out of scope (P3c-2 spec §6).
        parser.error("--scenarios cannot be combined with --proposal or --shadow-prices")
    if not (args.shadow_prices or args.proposal or args.scenarios or args.switchyard_report
            or narrowing_flags or args.switch_cost):
        parser.error("--proposal is required unless --shadow-prices, --scenarios, "
                     "--switchyard-report or a narrowing forecast (--narrowing-scenario, "
                     "--narrow with --match-*) is given")
    try:
        narrowing, narrowing_sha256 = _narrowing_scenario(args)
    except (NarrowingScenarioError, ValueError, OSError) as exc:
        print(f"error: narrowing scenario: {exc}", file=sys.stderr)
        return 2

    if args.max_relaxations is None:
        args.max_relaxations = 50  # the documented default; None only to detect it was given
    if args.max_relaxations < 1:
        print("error: --max-relaxations must be >= 1", file=sys.stderr)
        return 2

    # `not (0 <= x <= 1)` also refuses NaN, which compares false both ways.
    if args.min_agreement is not None and not (0.0 <= args.min_agreement <= 1.0):
        print("error: --min-agreement must be between 0 and 1", file=sys.stderr)
        return 2

    since = None
    if args.since is not None:
        try:
            since = parse_since(args.since)
        except ValueError:
            print(f"error: --since {args.since!r}: not an ISO-8601 timestamp",
                  file=sys.stderr)
            return 2

    try:
        plan = _uncertainty_plan(args)
    except (ValueError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    if plan is not None and tail_index(plan.replicates, plan.interval) == 0:
        # Not an error: the run is still reproducible and says what it did
        # (`uncertainty.interval_is_min_max`). But nobody should find out
        # from the JSON that their "90% range" left nothing out.
        level = level_text(plan.interval)
        print(f"policy_simulate: warning: --bootstrap {plan.replicates} is too few for a "
              f"{level} interval (it needs at least {min_replicates(plan.interval)}): every "
              "range is the smallest and the largest resample value", file=sys.stderr)

    try:
        records, warnings = load_export(args.export)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    # Printed right after `load_export` succeeds, not after every load, so
    # they still surface if a later file (snapshot/proposal) fails to load.
    for w in warnings:
        print(f"policy_simulate: warning: {w}", file=sys.stderr)

    try:
        export_sha256 = hashlib.sha256(Path(args.export).read_bytes()).hexdigest()
        snapshot, snapshot_sha256 = load_snapshot(args.snapshot)
        proposal, proposal_sha256 = (None, None)
        if args.proposal:
            proposal, proposal_sha256 = load_proposal(args.proposal)
        scenarios_doc, scenarios_sha256 = (None, None)
        if args.scenarios:
            scenarios_doc, scenarios_sha256 = load_scenarios(args.scenarios)
    except (SnapshotError, ProposalError, ScenarioError, ValueError, OSError,
            json.JSONDecodeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.switch_cost:
        return _switch_cost(args, records=records, warnings=warnings, snapshot=snapshot,
                            since=since, inputs={"export_sha256": export_sha256,
                                                 "snapshot_sha256": snapshot_sha256,
                                                 "since": args.since})

    # P3c-4: after the snapshot and the proposals, which say whether any
    # capacity is stated and which endpoints and applications exist.
    proposals = ([proposal] if proposal is not None
                 else [entry["proposal"] for entry in scenarios_doc["scenarios"]]
                 if scenarios_doc is not None else [])
    try:
        capacity_plan = _capacity_plan(args, snapshot, proposals)
    except (ValueError, OSError) as exc:
        print(f"error: capacity: {exc}", file=sys.stderr)
        return 2
    # Only when a capacity is stated: without one `inputs`, and so the
    # document's id, are exactly what they were before P3c-4.
    capacity_in = ({} if capacity_plan is None
                   else {"capacity": capacity_inputs(capacity_plan)})
    refusal = _capacity_ranges_refusal(args, plan, capacity_plan)
    if refusal is not None:
        print(f"error: capacity: {refusal}", file=sys.stderr)
        return 2
    if args.capacity_ranges:
        # Only with the flag: without it `inputs`, and so the document's id,
        # are exactly what they were before B66 item 2.
        capacity_in["capacity"]["ranges"] = {"block_seconds": args.capacity_block}

    # The base config is an input too: a directory that fails the boot lint
    # (`ConfigLintError`, not a ValueError), has a missing key or bad YAML is
    # exit 2 naming it, never a traceback.
    try:
        base = load_settings(args.config_dir)
    except (ConfigLintError, ValueError, KeyError, OSError, yaml.YAMLError) as exc:
        print(f"error: --config-dir {args.config_dir}: {exc}", file=sys.stderr)
        return 2

    uncertainty_inputs = {}
    if plan is not None:
        # Only with the flag: without it `inputs`, and so the document's id,
        # are exactly what they were before P3c-3.
        uncertainty_inputs = {"uncertainty": plan_inputs(plan)}
        # A posterior file for a set the snapshot does not use is probably
        # the wrong file: it loads, matches nothing, and the report's coverage
        # line will say 0 rows. Say so now.
        applied = {entry["set_id"] for entry in snapshot["quality"]["calibrated"]}
        for set_id, _sha in plan.posterior_files:
            if set_id not in applied:
                print(f"policy_simulate: warning: --quality-posteriors set {set_id} is not "
                      "a calibration set in the snapshot; it adds no quality uncertainty",
                      file=sys.stderr)

    # The deployment posture every app was compiled under -- the SNAPSHOT's
    # values, never this machine's local config.
    serving_policy = {k: snapshot["settings"]["serving_policy"][k]
                      for k in SERVING_POLICY_FIELDS
                      if k in snapshot["settings"]["serving_policy"]}
    if narrowing is not None:
        return _narrowing_forecast(
            args, records=records, warnings=warnings, snapshot=snapshot, scn=narrowing,
            base=base, since=since, plan=plan,
            inputs={
                "export_sha256": export_sha256,
                "snapshot_sha256": snapshot_sha256,
                "narrowing_scenario_sha256": narrowing_sha256,
                "routing_policy_version": snapshot["routing_policy_version"],
                "registry_version": snapshot["registry_version"],
                "snapshot_generated_at": snapshot["generated_at"],
                "serving_policy": serving_policy,
                "since": since.isoformat() if since is not None else None,
                **uncertainty_inputs,
            })
    if args.switchyard_report:
        return _switchyard_report(
            args, records=records, warnings=warnings, snapshot=snapshot, base=base,
            since=since, plan=plan,
            inputs={
                "export_sha256": export_sha256,
                "snapshot_sha256": snapshot_sha256,
                "routing_policy_version": snapshot["routing_policy_version"],
                "registry_version": snapshot["registry_version"],
                "snapshot_generated_at": snapshot["generated_at"],
                "serving_policy": serving_policy,
                "since": since.isoformat() if since is not None else None,
                **uncertainty_inputs,
            })
    if args.scenarios:
        return _compare_scenarios(
            args, records=records, warnings=warnings, snapshot=snapshot,
            scenarios_doc=scenarios_doc, base=base, since=since, plan=plan,
            capacity=capacity_plan,
            inputs={
                "export_sha256": export_sha256,
                "snapshot_sha256": snapshot_sha256,
                "scenarios_sha256": scenarios_sha256,
                "title": scenarios_doc.get("title"),
                "routing_policy_version": snapshot["routing_policy_version"],
                "registry_version": snapshot["registry_version"],
                "snapshot_generated_at": snapshot["generated_at"],
                "serving_policy": serving_policy,
                "since": since.isoformat() if since is not None else None,
                **uncertainty_inputs,
                **capacity_in,
            })

    inputs = {
        "export_sha256": export_sha256,
        "snapshot_sha256": snapshot_sha256,
        "proposal_sha256": proposal_sha256,
        "proposal_title": proposal.get("title") if proposal else None,
        "routing_policy_version": snapshot["routing_policy_version"],
        "registry_version": snapshot["registry_version"],
        "snapshot_generated_at": snapshot["generated_at"],
        "serving_policy": serving_policy,
        "since": since.isoformat() if since is not None else None,
        **uncertainty_inputs,
        **capacity_in,
    }

    try:
        sim = baseline = capacity_out = None
        if args.proposal:
            results, excluded = asyncio.run(simulate(records, snapshot, proposal, base=base,
                                                     since=since))
            sim = summarize(results, excluded, inputs=inputs, edits=normalized_edits(proposal),
                            assumptions=assumptions_block(proposal))
            baseline = sim["baseline"]
        elif args.min_agreement is not None:
            # `--shadow-prices` alone has no `summarize()` output to read the
            # fidelity block from, so the gate replays the snapshot once.
            baseline = asyncio.run(baseline_check(records, snapshot, base=base, since=since))

        # The gate runs before the (expensive) shadow pass and before any
        # output directory or file exists (P3c-2 spec §6).
        if args.min_agreement is not None and not agreement_ok(baseline, args.min_agreement):
            return _below_min_agreement(baseline, args.min_agreement)

        # P3c-4: from the rows `summarize` just read; nothing is re-simulated.
        # Here a plan implies `--proposal` or `--shadow-prices` (`_capacity_plan`).
        if capacity_plan is not None and args.proposal:
            cache = LoadCache() if args.capacity_ranges else None
            capacity_out = _round6(capacity_block(results, capacity_plan, proposal,
                                                  excluded=excluded, reuse=cache))
            if args.capacity_ranges:
                # B66 item 2: from the loads the block was just computed from.
                capacity_out["uncertainty"] = ranges_block(
                    results, capacity_plan, proposal, capacity_out, cache, plan,
                    requested_seconds=args.capacity_block, notify=_note)

        # P3c-3: after the gate, so a refused run never pays for a bootstrap.
        # `results` are the rows `summarize` just read; nothing is re-simulated.
        uncertainty_block = None
        if plan is not None:
            uncertainty_block = plan_block(plan)
            if args.proposal:
                # Said before it starts: a large export at the default 1000
                # resamples is minutes, and nothing else is printed meanwhile.
                _note(cost_line(plan, [app_sizes(results)]))
                uncertainty_block.update(results_block(
                    results, plan, days=window_days(sim["inputs"]["window"])))

        shadow_block = shadow_rows = None
        if args.shadow_prices:
            # P3c-1: the CALLER applies any proposal first -- shadow_prices
            # itself never sees a proposal, only the (possibly proposal-
            # applied) baseline doc, and is told which in `baseline_label`.
            if args.proposal:
                baseline_doc = apply_proposal(snapshot, proposal, base=base)
                baseline_label = "snapshot+proposal"
            else:
                baseline_doc = snapshot
                baseline_label = "snapshot"
            if not args.proposal:
                shadow_rows = asyncio.run(_shadow_rows(records, snapshot, base, since))
            # B66 item 4: with a stated capacity, the load each relaxation puts
            # on the endpoints, at the BASELINE world's limits and volume in
            # both arms -- with a proposal, its proposed arm's.
            shadow_capacity = (None if capacity_plan is None
                               else shadow_plan(capacity_plan, proposal))
            shadow_block = asyncio.run(shadow_prices(
                records, baseline_doc, base=base, cap=args.max_relaxations,
                baseline_label=baseline_label, since=since, uncertainty=plan,
                notify=_note, capacity=shadow_capacity))
    except CapacityError as exc:
        # P3c-4: something the proposal asserts cannot be placed (a latency
        # above 24 hours). Named, exit 2, nothing written.
        print(f"error: capacity: {exc}", file=sys.stderr)
        return 2
    except (SnapshotError, ProposalError) as exc:
        # Spec §8 governs over the narrower "catch ProposalError" reading:
        # exit 2 is "an input file failed to load OR VALIDATE" -- a
        # snapshot that passes `load_snapshot`'s shallow structural check
        # but fails `build_settings`'s deep validation (e.g. an undeclared
        # provider) is exactly that, and `apply_proposal`/`build_scenario`
        # inside `simulate()`/`shadow_prices()` can raise either error type.
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except ShadowInvariantError as exc:
        # A relaxation narrowed eligibility or rejected a baseline-routed row
        # -- never a reportable result (spec §3 invariant); exit 2, not a
        # traceback.
        print(f"error: internal invariant: {exc}", file=sys.stderr)
        return 2

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    sim_path = out / "simulation.json"
    report_path = out / "report.md"

    if args.proposal:
        report_text = render_report(sim)
        if capacity_out is not None:
            sim["capacity"] = capacity_out
            report_text += "\n" + render_capacity_section(
                capacity_out, ranged=uncertainty_block is not None)
        if uncertainty_block is not None:
            sim["uncertainty"] = uncertainty_block
            report_text += "\n" + render_uncertainty_section(uncertainty_block)
        if shadow_block is not None:
            sim["shadow_prices"] = shadow_block
            # The `## Capacity` section above already opens with the caveat.
            report_text += "\n" + render_shadow_section(
                shadow_block, capacity_caveat=capacity_out is None,
                capacity_ranges=args.capacity_ranges)
        newly_rejected = sim["totals"]["newly_rejected"]
        print(f"policy_simulate: {sim['rows']['simulated']} rows simulated "
              f"({len(warnings)} export warnings) -> {out}")
    else:
        # `--shadow-prices` with no `--proposal`: the P3a baseline-vs-
        # proposal sections do not exist (spec §5), so `simulation.json` is
        # just the inputs (proposal fields null) plus the shadow block, and
        # `report.md` is the P3a caveat followed by the shadow section.
        sim = {"schema": "routeforge.simulation/v1", "inputs": inputs,
              "rows": shadow_rows, "shadow_prices": shadow_block}
        caveat = "\n".join("> " + line for line in REPORT_CAVEAT.split("\n"))
        report_text = caveat + "\n\n"
        if uncertainty_block is not None:
            sim["uncertainty"] = uncertainty_block
            report_text += render_uncertainty_section(uncertainty_block) + "\n"
        report_text += render_shadow_section(shadow_block)
        report_text += ("\n## Excluded rows\n\n"
                        f"simulated: {shadow_rows['simulated']} &middot; "
                        f"estimated_tokens: {shadow_rows['estimated_tokens']}\n\n"
                        + "\n".join(_excluded_lines(shadow_rows["excluded"])) + "\n")
        newly_rejected = 0
        print(f"policy_simulate: shadow prices only "
              f"({len(warnings)} export warnings) -> {out}")

    sim_path.write_text(json.dumps(sim, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    report_path.write_text(report_text, encoding="utf-8")

    print(str(sim_path))
    print(str(report_path))

    if args.fail_on_new_rejections and newly_rejected > 0:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
