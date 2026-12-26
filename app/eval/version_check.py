"""Offline router-version check (P2 evaluation metrics, spec §7).

One bench run scores two router arms over the SAME sweep matrix: the
deployment's routing config (`router_online`) and that config with a
candidate overlay (`router_online:candidate`, `app/eval/candidate.py`). The
two arms see the same cases, the same eligible sets, the same seed and the
same per-endpoint outcomes, so every difference between them is the
candidate's.

**It applies nothing.** The result is two files and an exit code. There is
no admin call, no config write and no hook into serving: the handoff's
"promotion gate" is, here, a check an operator runs before THEY edit
`config/routing.yaml`. RouteForge has no in-process promotion path
(CLAUDE.md rule 4) and this module is not one.

**The decision rule** (`decide`, spec §7.4). `w` is the candidate's
worsening of a metric (positive = worse), `[lo, hi]` its paired-bootstrap
range, `tol` the operator's tolerance for that metric:

1. `w` undefined or not finite  -> `undefined`
2. no range                     -> `inconclusive`
3. `lo > tol`                   -> `regressed`        (the WHOLE range is beyond)
4. `hi <= tol`                  -> `within_tolerance` (the WHOLE range is within)
5. otherwise                    -> `inconclusive`

The point estimate alone decides nothing. Under the first rule this module
shipped with (`w > tol` -> `regressed`), a candidate identical in truth whose
choices merely changed was labelled `regressed` in 66-100% of synthetic
draws on a 22-case suite: five-case groups were being judged on their point
estimate. A figure whose point is beyond the tolerance while its range is
not carries `point_beyond_tolerance: true` and is `inconclusive` -- which
still exits non-zero. By default no correction is made for the number of
figures judged (`CHECK_MULTIPLICITY`); every verdict states that number
(`verdict_count_line`, B67 item 4).

**Holm** (`CheckPlan.correction = "holm"`, `--check-holm`; B67 item 4). A
`regressed` call is the union of many one-sided tests: ANY figure whose
whole range is beyond its tolerance regresses the check, so the chance that
an identical-in-truth candidate reads `regressed` grows with the number of
figures. Holm's step-down controls that family-wise, at the same one-sided
level each figure's upper end already uses (`(1 - interval) / 2`): figures
are ordered by `p` -- the share of a figure's resamples at or below its
tolerance -- and the k-th smallest of `m` is a regression only if it clears
level `alpha / (m - k + 1)` and every smaller one did (`holm_regressions`).
A call Holm does not keep becomes `inconclusive` with `holm_demoted: true`;
Holm never adds a regression. `within_tolerance` is not corrected: a `pass`
needs EVERY figure within its tolerance (an intersection of tests), which
holds its level without a correction.

A range that includes 0 decides nothing on its own: it is reported as
`change: "not_detectable"` beside whichever state the rule gave.

**Verdict and exit code** (`verdict_of`): `hard_fail` 2 (the candidate made
an ineligible choice or served a case with an empty feasible set, or the run
itself failed an integrity check -- no tolerance applies); `regressed` 3;
`inconclusive` 4; `pass` 0; `no_hard_failure` 0 when no tolerance was named.

Pure: no pipeline, registry, settings or clock. Never imported by serving
code (`tests/eval/test_isolation.py`).
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, replace

from app.eval.groups import (COMPILED_DIMENSIONS, DIMENSIONS, INSUFFICIENT,
                             bench_caveats, dimensions_of, partition)
from app.eval.oracle import _SCORE_FIELD, CaseScore, _mean, _round_value
from app.eval.uncertainty import MAX_REPLICATES, draw_indices, interval_of, tail_index

SCHEMA = "routeforge.router-version-check/v1"
METHOD = "paired_case_bootstrap"

#: The metrics a tolerance may be named for, in report order.
CHECK_METRICS = tuple(_SCORE_FIELD)
#: `pass_rate` is the one metric where a LOWER value is the worse one.
LOWER_IS_WORSE = ("pass_rate",)

EXIT_PASS, EXIT_HARD_FAIL, EXIT_REGRESSED, EXIT_INCONCLUSIVE = 0, 2, 3, 4
_EXIT = {"pass": EXIT_PASS, "no_hard_failure": EXIT_PASS, "hard_fail": EXIT_HARD_FAIL,
         "regressed": EXIT_REGRESSED, "inconclusive": EXIT_INCONCLUSIVE}

# Tolerance comparisons round to 12 dp first, like `oracle.headline`'s parity
# check: `0.92 - 0.90` is `0.020000000000000018` and must not exceed 0.02.
_DP = 12

# --- fixed text (spec §8; pinned by tests/eval/test_version_check.py) ----------

CHECK_NO_EFFECT = (
    "This check applies nothing and promotes nothing. It reads a candidate routing "
    "config, scores it offline beside the current one, and writes this report. A "
    "routing change is still made by an operator editing config/routing.yaml.")
CHECK_CONDITIONAL = (
    "The verdict is conditional on this suite, this endpoint file, the run's seed, "
    "the resampling seed and replicate count, and this case order. It is not a "
    "statement about live traffic.")
CHECK_RANGE = (
    "A range is the spread of the paired difference when the suite's cases are "
    "resampled. It says how much the difference depends on which cases are in the "
    "suite, and nothing about whether the suite resembles real traffic. A figure is "
    "judged on its whole range: its upper end is a one-sided bound at half the "
    "interval's miss rate (95% for a 90% interval).")
CHECK_MULTIPLICITY = (
    "No correction is made for the number of figures judged. Every named metric is "
    "judged overall and in every group with enough cases, each at the same level, so "
    "the more figures are judged the more likely one is inconclusive by chance alone.")
CHECK_HOLM = (
    "Regression calls are corrected for the number of figures judged (Holm's "
    "step-down, family-wise, at the one-sided level of each figure's upper end). A "
    "figure whose whole range is beyond its tolerance but whose evidence does not "
    "survive the correction is inconclusive, marked holm-demoted. Within-tolerance "
    "calls are not corrected: a pass already needs every figure within its tolerance.")
#: `CheckPlan.correction` values.
CORRECTIONS = ("none", "holm")
CHECK_CONDITIONAL_METRICS = (
    "Cost regret and latency regret are means over the cases whose served answer "
    "passed, and that set can differ between the two arms. A candidate that fails "
    "more cases can show a lower regret for that reason alone: read them beside "
    "pass_rate.")
CHECK_NO_TOLERANCE = (
    "No tolerance was named, so only the hard checks were applied: the differences "
    "below are shown, not judged.")


# B67 item 5: fixed text with `--escalation` (pinned by tests/eval/test_escalation_run.py).
CHECK_ESCALATION = (
    "Escalation was replayed from confidences recorded in one live run; each hop's "
    "answer is that endpoint's sweep answer, graded once. Both arms escalate: the "
    "baseline at its own values, the candidate at its own. No extra call was made.")
CHECK_REPEAT = (
    "Some escalations re-selected an endpoint already served on the same case (the "
    "onprem clamp). The replay reuses that endpoint's answer, its grade and its "
    "confidence, and pays its cost and latency again: it assumes a repeat call "
    "returns an answer of the same grade. That can understate the quality benefit of "
    "a re-sample and never overstates one.")
CHECK_DEFAULT_CONFIDENCE = (
    "Some answers came from a provider that returned no logprobs. The replay read the "
    "backend's default confidence (0.9) for them, as production would, so the "
    "behaviour is replayed faithfully; those answers say nothing about calibration.")
CHECK_NO_ESCALATION_CHANGE = "The candidate changes no escalation on this suite."
CHECK_CONSTANT_CONFIDENCE = (
    "constant_confidence: every first answer's confidence in both arms is the default "
    "0.9, so the comparison only restates \"escalate everything\" or \"escalate "
    "nothing\".")


def escalation_caveats(doc: dict) -> list[str]:
    """The fixed escalation texts that apply to an `escalation` block."""
    texts = [CHECK_ESCALATION]
    if doc["baseline"]["repeat_calls"] or doc["candidate"]["repeat_calls"]:
        texts.append(CHECK_REPEAT)
    if any((doc[arm]["confidence_reads"].get("default", 0)) > 0
           for arm in ("baseline", "candidate")):
        texts.append(CHECK_DEFAULT_CONFIDENCE)
    return texts


def check_caveats(mode: str, correction: str = "none") -> list[str]:
    return [CHECK_NO_EFFECT, *bench_caveats(mode), CHECK_CONDITIONAL, CHECK_RANGE,
            CHECK_HOLM if correction == "holm" else CHECK_MULTIPLICITY,
            CHECK_CONDITIONAL_METRICS]


@dataclass(frozen=True)
class CheckPlan:
    """What `--candidate` asked for. The defaults are the CLI's."""

    tolerances: dict[str, float] = field(default_factory=dict)
    replicates: int = 1000
    interval: float = 0.90
    seed: int = 0
    min_group_size: int = 5
    #: B67 item 4: "none" (default) or "holm" (`--check-holm`).
    correction: str = "none"
    #: B67 item 2: judge the compiled-policy groups too
    #: (`--judge-compiled-groups`). By default they are shown, not judged, so
    #: an existing check never changes verdict because they were added.
    judge_compiled_groups: bool = False

    def __post_init__(self) -> None:
        if self.correction not in CORRECTIONS:
            raise ValueError(f"correction must be one of {list(CORRECTIONS)}; "
                             f"got {self.correction!r}")
        for metric, tol in self.tolerances.items():
            if metric not in CHECK_METRICS:
                raise ValueError(f"tolerance for unknown metric {metric!r} "
                                 f"(metrics: {list(CHECK_METRICS)})")
            if (isinstance(tol, bool) or not isinstance(tol, (int, float))
                    or not 0.0 <= tol < float("inf")):
                raise ValueError(f"tolerance for {metric} must be a finite number "
                                 f">= 0; got {tol!r}")
        if (isinstance(self.replicates, bool) or not isinstance(self.replicates, int)
                or not 1 <= self.replicates <= MAX_REPLICATES):
            raise ValueError(f"replicates must be an int from 1 to {MAX_REPLICATES}; "
                             f"got {self.replicates!r}")
        if (isinstance(self.interval, bool) or not isinstance(self.interval, (int, float))
                or not 0.0 < self.interval < 1.0):
            raise ValueError(f"interval must be a number strictly between 0 and 1; "
                             f"got {self.interval!r}")
        if self.replicates < min_replicates(self.interval):
            raise ValueError(
                f"replicates must be at least {min_replicates(self.interval)} for a "
                f"{self.interval:g} interval (fewer and the range is the minimum and "
                f"maximum of the resamples, not an interval); got {self.replicates}")
        if isinstance(self.seed, bool) or not isinstance(self.seed, int) or self.seed < 0:
            raise ValueError(f"seed must be an int >= 0; got {self.seed!r}")
        if (isinstance(self.min_group_size, bool)
                or not isinstance(self.min_group_size, int) or self.min_group_size < 1):
            raise ValueError(f"min_group_size must be an int >= 1; "
                             f"got {self.min_group_size!r}")


def min_replicates(interval: float) -> int:
    """The fewest resamples at which each tail of a percentile interval at
    `interval` drops at least one of them: `ceil(2 / (1 - interval))`."""
    return max(1, math.ceil(round(2.0 / (1.0 - interval), 9)))


def parse_tolerances(items: list[str]) -> dict[str, float]:
    """`["pass_rate=0.02", ...]` -> `{"pass_rate": 0.02}`. Raises `ValueError`
    on a malformed item, a repeated metric, or a value that is not a number."""
    out: dict[str, float] = {}
    for item in items:
        metric, sep, raw = item.partition("=")
        metric = metric.strip()
        if not sep or not metric:
            raise ValueError(f"tolerance {item!r} is not METRIC=VALUE")
        if metric in out:
            raise ValueError(f"tolerance for {metric} given twice")
        try:
            out[metric] = float(raw)
        except ValueError:
            raise ValueError(f"tolerance {item!r}: {raw!r} is not a number") from None
    return out


# --- one figure ----------------------------------------------------------------

def _column(scores: list[CaseScore], metric: str) -> list[float | None]:
    field_name = _SCORE_FIELD[metric]
    return [getattr(s, field_name) for s in scores]


def _mean_at(column: list[float | None], idx: list[int]) -> float | None:
    return _mean([v for v in (column[i] for i in idx) if v is not None])


def worsening(metric: str, baseline: float | None, candidate: float | None
              ) -> float | None:
    """The candidate's change in the direction that is WORSE for `metric`:
    `candidate - baseline`, or `baseline - candidate` for `pass_rate`. `None`
    when either side is undefined."""
    if baseline is None or candidate is None:
        return None
    return baseline - candidate if metric in LOWER_IS_WORSE else candidate - baseline


def _finite(value: float | None) -> bool:
    return value is not None and math.isfinite(value)


def decide(w: float | None, lo: float | None, hi: float | None, tol: float) -> str:
    """The decision rule (module docstring, spec §7.4). A figure is judged
    on its whole range; anything that is not a finite number never passes."""
    if not _finite(w):
        return "undefined"
    if not _finite(lo) or not _finite(hi):
        return "inconclusive"
    if round(lo, _DP) > tol:
        return "regressed"
    if round(hi, _DP) <= tol:
        return "within_tolerance"
    return "inconclusive"


def change_of(identical: bool, lo: float | None, hi: float | None) -> str:
    """What the range says, independent of any tolerance: `none` (every
    case has the same value in both arms), `undefined` (no range),
    `not_detectable` (the range includes 0), `worse` or `better`."""
    if identical:
        return "none"
    if lo is None or hi is None:
        return "undefined"
    if lo > 0:
        return "worse"
    if hi < 0:
        return "better"
    return "not_detectable"


def compare(baseline: list[CaseScore], candidate: list[CaseScore], scope: str,
            plan: CheckPlan, samples_out: dict | None = None) -> dict[str, dict]:
    """Every `CHECK_METRICS` figure for one scope (`"overall"` or
    `"<dimension>=<group>"`), keyed by metric.

    `baseline` and `candidate` are the two arms' scores for the SAME cases.
    Both are sorted by case id here, so the result does not depend on the
    order they are given in. Replicate `b` draws case positions with
    `uncertainty.draw_indices(plan.seed, b, scope, n)` -- one draw, used for
    both arms and every metric: that is the pairing.

    A figure whose denominator is below `plan.min_group_size` in either arm
    is `{"state": "insufficient_cases", ...}`: it keeps its `support` and
    carries no value, no worsening and no range.

    `samples_out`, when given, receives each figure's resampled worsenings
    under `(scope, metric)` -- only for a figure that has a finite value and
    range (what `holm_regressions` reads)."""
    base = sorted(baseline, key=lambda s: s.case_id)
    cand = sorted(candidate, key=lambda s: s.case_id)
    if [s.case_id for s in base] != [s.case_id for s in cand]:
        raise ValueError(f"{scope}: the two arms do not cover the same cases")
    n = len(base)
    columns = {m: (_column(base, m), _column(cand, m)) for m in CHECK_METRICS}
    samples: dict[str, list[float | None]] = {m: [] for m in CHECK_METRICS}
    everything = list(range(n))
    if n:
        for b in range(plan.replicates):
            idx = draw_indices(plan.seed, b, scope, n)
            for metric, (bcol, ccol) in columns.items():
                samples[metric].append(
                    worsening(metric, _mean_at(bcol, idx), _mean_at(ccol, idx)))
    out: dict[str, dict] = {}
    for metric, (bcol, ccol) in columns.items():
        b_value, c_value = _mean_at(bcol, everything), _mean_at(ccol, everything)
        support = {"baseline": sum(1 for v in bcol if v is not None),
                   "candidate": sum(1 for v in ccol if v is not None)}
        tol = plan.tolerances.get(metric)
        figure: dict = {"baseline": b_value, "candidate": c_value, "support": support,
                        "tolerance": tol}
        if min(support.values()) < plan.min_group_size:
            # Too few cases: the counts, and no figure at all (spec §4.3).
            figure.update(baseline=None, candidate=None, worsening=None, lo=None,
                          hi=None, change="undefined", state=INSUFFICIENT)
        else:
            w = worsening(metric, b_value, c_value)
            values = samples[metric]
            lo = hi = None
            if values and all(_finite(v) for v in values):
                lo, hi = interval_of(values, plan.interval)
            if not _finite(w):
                # A non-finite score (a NaN or infinite price) is not a figure.
                w = lo = hi = None
                figure.update({k: v if _finite(v) else None
                               for k, v in (("baseline", b_value),
                                            ("candidate", c_value))})
            if samples_out is not None and lo is not None and w is not None:
                samples_out[(scope, metric)] = list(values)
            figure.update(
                worsening=w, lo=lo, hi=hi,
                change=change_of(bcol == ccol, lo, hi),
                state="not_checked" if tol is None else decide(w, lo, hi, tol))
            if (tol is not None and w is not None
                    and figure["state"] == "inconclusive" and round(w, _DP) > tol):
                figure["point_beyond_tolerance"] = True
        out[metric] = figure
    return out


# --- multiplicity (B67 item 4) ---------------------------------------------------

def holm_regressions(samples: dict[tuple[str, str], list[float] | None],
                     tolerances: dict[tuple[str, str], float], *,
                     interval: float) -> set[tuple[str, str]]:
    """The figures Holm's step-down keeps as regressions. `samples` holds
    every JUDGED figure (the family; `m = len(samples)`), each its resampled
    worsenings or `None` (no range: it counts in `m` and is never rejected).

    With `alpha = (1 - interval) / 2` and `c` a figure's count of resamples
    at or below its tolerance (rounded to 12 dp, as `decide` rounds), figures
    are taken in order of `c / N` (ties by key), and the k-th of `m` (1-based)
    is rejected iff `c <= tail_index(N, 1 - 2 * alpha / (m - k + 1))` --
    exactly the uncorrected `lo > tol` at that level; the first figure that
    is not rejected stops the procedure. With `m = 1` it is the uncorrected
    rule."""
    alpha = (1.0 - interval) / 2.0
    m = len(samples)
    ordered: list[tuple[float, tuple[str, str], int, int]] = []
    for key, values in samples.items():
        if not values:
            ordered.append((1.0, key, 0, 0))
            continue
        tol = tolerances[key]
        count = sum(1 for v in values if round(v, _DP) <= tol)
        ordered.append((count / len(values), key, count, len(values)))
    ordered.sort(key=lambda item: (item[0], item[1]))
    kept: set[tuple[str, str]] = set()
    for k, (_, key, count, n) in enumerate(ordered):
        if n == 0:
            break
        level = 1.0 - 2.0 * alpha / (m - k)
        if count > tail_index(n, level):
            break
        kept.add(key)
    return kept


def verdict_count_line(doc: dict) -> str:
    """The line stated beside every verdict: how many figures were judged
    and at what level, and whether a correction was made for that number."""
    plan = doc["plan"]
    n = doc["judged"]["figures"]
    if plan.get("correction") == "holm":
        alpha = (1.0 - plan["interval"]) / 2.0
        return (f"figures judged: {n}; Holm family-wise correction across them at "
                f"{alpha:g} one-sided")
    return (f"figures judged: {n}, each at the {plan['interval']:g} level; "
            "no multiplicity correction")


# --- the whole check -----------------------------------------------------------

def verdict_of(hard_failed: bool, states: list[str], tolerances_named: bool) -> str:
    """The verdict from the hard checks and every JUDGED figure's state
    (the overall figures, and each sufficiently large group's)."""
    if hard_failed:
        return "hard_fail"
    if "regressed" in states:
        return "regressed"
    if any(s in ("inconclusive", "undefined", INSUFFICIENT) for s in states):
        return "inconclusive"
    if tolerances_named and not states:
        return "inconclusive"                      # nothing was judged: not a pass
    return "pass" if tolerances_named else "no_hard_failure"


def run_check(baseline: list[CaseScore], candidate: list[CaseScore],
              keys: dict[str, dict[str, str]],
              chains: tuple[dict[str, tuple[str, ...]], dict[str, tuple[str, ...]]],
              plan: CheckPlan, *, arms: tuple[str, str], candidate_doc: dict,
              run_exit_code: int, mode: str,
              mismatches: list[dict] | None = None,
              baseline_doc: dict | None = None,
              escalation_doc: dict | None = None) -> dict:
    """The `check.json` document.

    `baseline_doc` (B67 item 6) names a baseline overlay: the baseline arm
    ran on the loaded config with another candidate laid over it. Only then
    does the document carry a `baseline` key.

    `chains` is `(baseline, candidate)`: each arm's attempt chain per case
    id. `run_exit_code` is the bench run's own code (`runner._exit_code`): 2
    there is a hard failure here whichever arm caused it.

    `escalation_doc` (B67 item 5, `escalation.check_escalation_doc`) marks a
    check whose arms replayed confidence escalation. It adds an `escalation`
    block with descriptive lines (never judged, never counted), its fixed
    texts, and one more hard check: any candidate hop below its rule-8 floor
    (`floor_violations`) is a hard failure whatever the tolerances."""
    ids = sorted(s.case_id for s in baseline)
    by_base = {s.case_id: s for s in baseline}
    by_cand = {s.case_id: s for s in candidate}
    violations = sum(1 for s in candidate if s.violation)
    served_on_empty = sum(1 for s in candidate if s.empty and s.violation)
    floor_violations = (escalation_doc["candidate"]["floor_violations"]
                        if escalation_doc is not None else 0)
    hard_failed = violations > 0 or run_exit_code != 0 or floor_violations > 0
    changed = sum(1 for i in ids if tuple(chains[0].get(i, ())) != tuple(chains[1].get(i, ())))

    samples: dict | None = {} if plan.correction == "holm" else None
    overall = compare(baseline, candidate, "overall", plan, samples)
    # Overall: every named metric is judged; one that cannot be is inconclusive.
    # Each entry keeps its figure, so a Holm demotion below updates both.
    judged_figs: list[tuple[str, str, dict]] = [
        ("overall", m, f) for m, f in overall.items() if f["tolerance"] is not None]
    groups: dict[str, dict[str, dict]] = {}
    # B67 item 2: a compiled group holding exactly the cases of a group listed
    # before it is not judged again -- same cases, same figures, no information.
    seen: dict[tuple[str, ...], str] = {}
    for dim in dimensions_of(keys):
        groups[dim] = {}
        for label, members in partition(ids, keys, dim).items():
            scope = f"{dim}={label}"
            block: dict = {"n_cases": len(members)}
            same = seen.get(tuple(members))
            if dim in COMPILED_DIMENSIONS and same is not None:
                block["same_cases_as"] = same
            elif len(members) < plan.min_group_size:
                block["state"] = INSUFFICIENT
            elif dim in COMPILED_DIMENSIONS and not plan.judge_compiled_groups:
                # Shown, not judged: the figures with no tolerance applied.
                block["metrics"] = compare([by_base[i] for i in members],
                                           [by_cand[i] for i in members], scope,
                                           replace(plan, tolerances={}))
                block["judged"] = False
            else:
                block["metrics"] = compare([by_base[i] for i in members],
                                           [by_cand[i] for i in members], scope, plan,
                                           samples)
                # A group: a figure with too few BASELINE cases behind it is
                # listed, not judged ("any sufficiently large group"). One the
                # candidate thinned below the minimum is judged, and is
                # inconclusive: the candidate caused the shortfall.
                judged_figs += [(scope, m, f) for m, f in block["metrics"].items()
                                if f["tolerance"] is not None
                                and not (f["state"] == INSUFFICIENT
                                         and f["support"]["baseline"] < plan.min_group_size)]
            seen.setdefault(tuple(members), scope)
            groups[dim][label] = block

    demoted = 0
    if samples is not None:
        family = {(scope, m): samples.get((scope, m)) for scope, m, _ in judged_figs}
        kept = holm_regressions(family, {(scope, m): f["tolerance"]
                                         for scope, m, f in judged_figs},
                                interval=plan.interval)
        for scope, m, f in judged_figs:
            if f["state"] == "regressed" and (scope, m) not in kept:
                f["state"] = "inconclusive"
                f["holm_demoted"] = True
                if f["worsening"] is not None and round(f["worsening"], _DP) > f["tolerance"]:
                    f["point_beyond_tolerance"] = True
                demoted += 1
    judged = [(scope, m, f["state"]) for scope, m, f in judged_figs]

    verdict = verdict_of(hard_failed, [state for _, _, state in judged],
                         bool(plan.tolerances))
    if not ids and verdict in ("pass", "no_hard_failure"):
        verdict = "inconclusive"                   # an empty suite shows nothing
    notes = []
    for regret in ("cost_regret", "latency_regret"):
        if regret in plan.tolerances and "pass_rate" not in plan.tolerances:
            notes.append(f"{regret} has a tolerance and pass_rate does not: {regret} is "
                         "over passing cases only, so it cannot see a candidate that "
                         "fails more cases.")

    def named(*states: str) -> list[dict]:
        return [{"scope": scope, "metric": metric, "state": state}
                for scope, metric, state in judged if state in states]

    caveats = check_caveats(mode, plan.correction)
    if not plan.tolerances:
        caveats.append(CHECK_NO_TOLERANCE)
    hard_doc = {"failed": hard_failed, "candidate_violations": violations,
                "candidate_served_on_empty": served_on_empty,
                "run_exit_code": run_exit_code}
    plan_doc = {"method": METHOD, "tolerances": dict(sorted(plan.tolerances.items())),
                "replicates": plan.replicates, "interval": plan.interval,
                "seed": plan.seed, "min_group_size": plan.min_group_size}
    judged_doc = {"figures": len(judged), "metrics_named": len(plan.tolerances),
                  "metrics_available": len(CHECK_METRICS)}
    extra: dict = {}
    if dimensions_of(keys) != DIMENSIONS:   # B67 item 2: compiled groups present
        extra["label_mismatches"] = list(mismatches or [])
    if baseline_doc is not None:   # the default document keeps its keys
        extra["baseline"] = baseline_doc
        notes.append(BASELINE_OVERLAY_TEXT)
    if escalation_doc is not None:   # the default document keeps its keys
        extra["escalation"] = escalation_doc
        caveats += escalation_caveats(escalation_doc)
        hard_doc["candidate_floor_violations"] = floor_violations
        if escalation_doc["cases_changed"] == 0:
            notes.append(CHECK_NO_ESCALATION_CHANGE)
        if escalation_doc["constant_confidence"]:
            notes.append(CHECK_CONSTANT_CONFIDENCE)
    if plan.judge_compiled_groups:
        plan_doc["judge_compiled_groups"] = True
    if plan.correction != "none":      # the default document keeps its keys
        plan_doc["correction"] = plan.correction
        judged_doc["holm_demoted"] = demoted
    return _round_value({
        "schema": SCHEMA,
        "verdict": verdict,
        "exit_code": _EXIT[verdict],
        "effect": "none",
        "arms": {"baseline": arms[0], "candidate": arms[1]},
        "candidate": candidate_doc,
        "plan": plan_doc,
        "hard": hard_doc,
        "changed": {"n_cases": len(ids), "choice_changed": changed,
                    "share": changed / len(ids) if ids else None},
        "overall": overall,
        "groups": groups,
        "judged": judged_doc,
        "notes": notes,
        "regressed": named("regressed"),
        "inconclusive": named("inconclusive", "undefined", INSUFFICIENT),
        "caveats": caveats,
        **extra,
    })


# --- check.md ------------------------------------------------------------------

_VERDICT_LINE = {
    "hard_fail": "**HARD FAIL** (exit 2). The candidate made an ineligible choice, "
                 "served a case whose feasible set is empty, or the run failed an "
                 "integrity check. No tolerance applies to this.",
    "regressed": "**REGRESSED** (exit 3). At least one named metric is worse than its "
                 "tolerance allows across its whole range, overall or in a group with "
                 "enough cases.",
    "inconclusive": "**INCONCLUSIVE** (exit 4). No named metric is beyond its "
                    "tolerance across its whole range, but at least one could not be "
                    "shown to be within it. A figure marked `point beyond tolerance` "
                    "is worse than its tolerance on these cases; resampling the cases "
                    "does not separate it from one that is within.",
    "pass": "**PASS** (exit 0). No hard failure, and every named metric is within its "
            "tolerance, range included, overall and in every group with enough cases.",
    "no_hard_failure": "**NO HARD FAILURE** (exit 0). No tolerance was named, so no "
                       "metric was judged.",
}


def _num(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.6g}"


def _figure_row(scope: str, metric: str, f: dict) -> str:
    if f["state"] == INSUFFICIENT:
        n = min(f["support"].values())
        return (f"| {scope} | {metric} | {_num(f['baseline'])} | {_num(f['candidate'])} | "
                f"insufficient cases (n = {n}) | n/a | n/a | {_num(f['tolerance'])} | "
                f"{INSUFFICIENT} |")
    rng = ("n/a" if f["lo"] is None
           else f"[{_num(f['lo'])}, {_num(f['hi'])}]")
    return (f"| {scope} | {metric} | {_num(f['baseline'])} | {_num(f['candidate'])} | "
            f"{_num(f['worsening'])} | {rng} | {f['change']} | {_num(f['tolerance'])} | "
            f"{f['state']}"
            + (" (point beyond tolerance)" if f.get("point_beyond_tolerance") else "")
            + (" (holm-demoted)" if f.get("holm_demoted") else "")
            + " |")


#: `check.json` `notes` with a baseline overlay (B67 item 6): the fixed
#: caveats say "the current one"; here the baseline is not.
BASELINE_OVERLAY_TEXT = (
    "The baseline here is a candidate overlay, not the current routing config: where this "
    "report says the current config, read the baseline overlay named below.")


def baseline_label(baseline: dict) -> str:
    """How a report names a baseline overlay (B67 item 6): `candidate `<name>`
    (overlay)`, or the id when the file gave no name."""
    who = baseline.get("name") or baseline["id"]
    return f"candidate `{who}` (overlay)"


def _baseline_phrase(baseline: dict) -> str:
    return (f"baseline: {baseline_label(baseline)}, laid over the loaded config in a "
            "scratch config directory, not the routing config as loaded")


def render_check(doc: dict) -> str:
    """`check.md`: the fixed text, the verdict, the hard checks, every
    overall figure, then each group's figures for the metrics a tolerance was
    named for. Rows follow the document's dimension, label and `CHECK_METRICS` order;
    nothing is sorted by size."""
    plan = doc["plan"]
    level = plan["interval"]
    cand = doc["candidate"]
    lines = ["# Router-version check (offline)", ""]
    lines += [f"> {text}" for text in doc["caveats"]]
    judged = doc["judged"]
    lines += ["", "## Verdict", "", _VERDICT_LINE[doc["verdict"]], "",
              f"Figures judged: {judged['figures']} ({judged['metrics_named']} of "
              f"{judged['metrics_available']} metrics have a tolerance; the rest are "
              "shown, not judged)."
              + (f" Holm correction across them: {judged['holm_demoted']} regression "
                 "call(s) demoted to inconclusive." if "holm_demoted" in judged else ""),
              ""]
    lines += [f"Note: {note}" for note in doc["notes"]]
    lines += [""] if doc["notes"] else []
    if "baseline" in doc:   # B67 item 6: a baseline overlay, named as one
        base = doc["baseline"]
        lines += [(f"- **baseline arm**: `{doc['arms']['baseline']}` -- baseline: "
                   f"{baseline_label(base)} (id `{base['id']}`), laid over the loaded "
                   "config in a scratch config directory: not the routing config as "
                   "loaded"),
                  (f"- **baseline overlay**: `{json.dumps(base['routing'], sort_keys=True)}`"
                   f" (routing_policy_version `{base['routing_policy_version']}`)")]
    else:
        lines += [f"- **baseline arm**: `{doc['arms']['baseline']}` (the routing config "
                  "as loaded)"]
    lines += [f"- **candidate arm**: `{doc['arms']['candidate']}` (id `{cand['id']}`"
              + (f", name `{cand['name']}`" if cand.get("name") else "") + ")"
              + (", laid over the loaded config, not over the baseline overlay"
                 if "baseline" in doc else ""),
              f"- **candidate overlay**: "
              f"`{json.dumps(cand['routing'], sort_keys=True)}`",
              f"- **cases whose attempt chain changed**: "
              f"{doc['changed']['choice_changed']} of {doc['changed']['n_cases']}",
              f"- **tolerances**: "
              + (", ".join(f"{m} {_num(t)}" for m, t in plan["tolerances"].items())
                 or "none named"),
              f"- **range**: {level * 100:g}% percentile interval of the paired difference, "
              f"{plan['replicates']} resamples of the cases, seed {plan['seed']}",
              f"- **minimum cases behind a judged figure**: {plan['min_group_size']}", ""]
    hard = doc["hard"]
    lines += ["## Hard checks (no tolerance)", "",
              f"- **candidate attempts outside the eligible set (cases)**: "
              f"{hard['candidate_violations']}",
              f"- **of those, on a case whose feasible set is empty**: "
              f"{hard['candidate_served_on_empty']}",
              f"- **bench run exit code**: {hard['run_exit_code']}"]
    if "candidate_floor_violations" in hard:   # B67 item 5
        lines.append(f"- **candidate hops below their rule-8 floor**: "
                     f"{hard['candidate_floor_violations']}")
    lines.append("")
    if "escalation" in doc:   # B67 item 5: descriptive, neither judged nor counted
        lines += _escalation_lines(doc["escalation"])
    header = ["| scope | metric | baseline | candidate | worsening | range | change | "
              "tolerance | state |", "|---|---|---|---|---|---|---|---|---|"]
    if "label_mismatches" in doc:
        lines += [f"- **cases whose placement/protection tag disagrees with the compiled "
                  f"policy**: {len(doc['label_mismatches'])} (listed in `check.json`; the "
                  "compiled_* groups below group by the compiled value)", ""]
    lines += ["## Overall", "",
              "`worsening` is candidate minus baseline in the direction that is worse "
              "for that metric (for `pass_rate`, baseline minus candidate). Positive "
              "is worse.", "", *header]
    lines += [_figure_row("overall", m, doc["overall"][m]) for m in CHECK_METRICS]
    named = [m for m in CHECK_METRICS if m in plan["tolerances"]]
    compiled_shown = any(b.get("judged") is False for blocks in doc["groups"].values()
                         for b in blocks.values())
    lines += ["", "## Groups", "",
              "Only the metrics a tolerance was named for; `check.json` holds every "
              "metric for every group."
              + (" The compiled_* groups are shown, not judged (`not_checked`): "
                 "`--judge-compiled-groups` judges them." if compiled_shown else ""),
              "", *header]
    for dim, blocks in doc["groups"].items():
        for label, block in blocks.items():
            scope = f"{dim}={label}"
            if "same_cases_as" in block:
                lines.append(f"| {scope} | all | n/a | n/a | same cases as "
                             f"{block['same_cases_as']} (n = {block['n_cases']}) | n/a | "
                             "n/a | n/a | not judged again |")
                continue
            if "metrics" not in block:
                lines.append(f"| {scope} | all | n/a | n/a | insufficient cases "
                             f"(n = {block['n_cases']}) | n/a | n/a | n/a | "
                             f"{INSUFFICIENT} |")
                continue
            lines += [_figure_row(scope, m, block["metrics"][m]) for m in named]
    lines.append("")
    return "\n".join(lines)


def _escalation_lines(esc: dict) -> list[str]:
    """check.md's escalation block (B67 item 5): shown, not judged."""
    def arm(key: str) -> str:
        a, p = esc[key], esc["params"][key]
        return (f"- **{key}** (`{esc['arms'][key]}`): threshold "
                f"{_num(p['confidence_escalation_threshold'])}, max_escalations "
                f"{p['max_escalations']}, temperature "
                f"{_num(p['confidence_logprob_temperature'])} (recorded at "
                f"{_num(p['recorded_temperature'])}); escalated cases "
                f"{a['escalated_cases']} of {a['cases']}, repeat_calls "
                f"{a['repeat_calls']}, escalation_skipped {a['escalation_skipped']}, "
                f"exhausted_after_paid {a['exhausted_after_paid']}, "
                f"default_confidence_share {_num(a['default_confidence_share'])}")
    return ["## Escalation (shown, not judged)", "",
            f"- **cases_changed** (cases whose escalation path -- the number of "
            f"escalations, whether one was skipped, and the tier of every hop from "
            f"the first escalation on -- differs between the arms): "
            f"{esc['cases_changed']}",
            arm("baseline"), arm("candidate"),
            f"- **constant_confidence**: {'yes' if esc['constant_confidence'] else 'no'}",
            ""]


# --- a check over several seeds (B67 item 3) -------------------------------------

SEEDS_SCHEMA = "routeforge.router-version-check-seeds/v1"
#: The most seeds one `--check-seeds` run may name (each is a full sweep).
MAX_SEEDS = 100

CHECK_SEEDS = (
    "Each seed is one draw of the simulated outcomes, and each seed's check is exactly "
    "the single check at that seed (its own directory). The verdict over the seeds is "
    "theirs when they all agree; when they disagree it is inconclusive, never a pass; "
    "a hard failure at any seed is a hard failure. The spread says how much the "
    "verdict rests on the draw, and nothing about live traffic.")


def parse_seed_range(text: str) -> list[int]:
    """`"A-B"` (inclusive) or `"A"` -> the seeds, in order. Raises
    `ValueError` on anything else, on `B < A`, a negative seed, or more than
    `MAX_SEEDS` seeds."""
    parts = [p.strip() for p in str(text).split("-")]
    if len(parts) not in (1, 2) or not all(p.isdigit() for p in parts):
        raise ValueError(f"seed range {text!r} is not A-B (two seeds >= 0) or A")
    lo, hi = int(parts[0]), int(parts[-1])
    if hi < lo:
        raise ValueError(f"seed range {text!r}: the last seed is below the first")
    if hi - lo + 1 > MAX_SEEDS:
        raise ValueError(f"seed range {text!r} names {hi - lo + 1} seeds; "
                         f"at most {MAX_SEEDS}")
    return list(range(lo, hi + 1))


def seed_spread(results: list[tuple[int, dict]]) -> dict:
    """The `seeds.json` document from `(seed, check.json document)` pairs.

    Verdict: `hard_fail` (exit 2) if any seed hard-failed; else the seeds'
    verdict when every seed agrees; else `inconclusive` (exit 4) -- a check
    whose verdict changes with the draw has not shown a pass."""
    per_seed = [{"seed": seed, "verdict": doc["verdict"], "exit_code": doc["exit_code"],
                 "figures_judged": doc["judged"]["figures"],
                 "regressed": len(doc["regressed"]),
                 "inconclusive": len(doc["inconclusive"])}
                for seed, doc in sorted(results, key=lambda r: r[0])]
    verdicts = [r["verdict"] for r in per_seed]
    spread: dict[str, int] = {}
    for v in verdicts:
        spread[v] = spread.get(v, 0) + 1
    agree = len(spread) == 1
    if "hard_fail" in spread:
        verdict = "hard_fail"
    elif agree:
        verdict = verdicts[0]
    else:
        verdict = "inconclusive"
    first = results[0][1] if results else {}
    # B67 item 6: a baseline overlay is named here too -- only then.
    extra = {"baseline": first["baseline"]} if "baseline" in first else {}
    return {
        "schema": SEEDS_SCHEMA,
        "verdict": verdict,
        "exit_code": _EXIT[verdict],
        "effect": "none",
        "agree": agree,
        "seeds": [r["seed"] for r in per_seed],
        "spread": dict(sorted(spread.items())),
        "per_seed": per_seed,
        "plan": first.get("plan"),
        "caveats": [CHECK_NO_EFFECT, CHECK_SEEDS],
        **extra,
    }


def seeds_text(doc: dict) -> str:
    """`A-B` for a contiguous run of seeds (always, from `parse_seed_range`)."""
    seeds = doc["seeds"]
    return str(seeds[0]) if len(seeds) == 1 else f"{seeds[0]}-{seeds[-1]}"


def render_seed_spread(doc: dict) -> str:
    """`seeds.md`: the fixed text, the verdict and its spread, one row per seed."""
    lines = ["# Router-version check over seeds (offline)", ""]
    lines += [f"> {text}" for text in doc["caveats"]]
    spread = ", ".join(f"{v} {n}" for v, n in doc["spread"].items())
    agreement = "the seeds agree" if doc["agree"] else "the seeds DISAGREE"
    lines += ["", "## Verdict", "",
              f"**{doc['verdict'].upper()}** (exit {doc['exit_code']}) over seeds "
              f"{seeds_text(doc)}: {agreement} ({spread}).", ""]
    if "baseline" in doc:   # B67 item 6
        lines += [f"The baseline is {_baseline_phrase(doc['baseline'])}.", ""]
    lines += ["| seed | verdict | exit | figures judged | regressed | inconclusive |",
              "|---|---|---|---|---|---|"]
    lines += [f"| {r['seed']} | {r['verdict']} | {r['exit_code']} | {r['figures_judged']} | "
              f"{r['regressed']} | {r['inconclusive']} |" for r in doc["per_seed"]]
    lines += ["", "Each seed's own `check.json` / `check.md` is in `seed-<seed>/`.", ""]
    return "\n".join(lines)
