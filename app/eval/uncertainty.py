"""P3c-3: uncertainty ranges for the policy simulator (offline, operator-run).

Every simulator figure is a point estimate from one replay of one export.
This module puts a range beside it: a percentile interval from a bootstrap
over the simulated rows.

- **Rows are resampled, never re-simulated.** Replay is a deterministic
  function of a row, so each row's two `ArmResult`s are computed once
  (`app/eval/simulate.py`) and a replicate only draws row positions.
- **Stratified by application.** An app with at least `min_rows` rows is
  its own stratum: its rows are resampled to the same count, so its bucket
  never empties. All rows of the smaller apps form ONE pooled stratum,
  which feeds the totals only -- drawn each on its own, many small apps
  would add almost no variance to the totals (a one-row app none at all)
  and the totals range would be too narrow. `totals_strata` in the output
  says which strata were used and how much variance resampling within them
  still leaves out.
- **Paired.** The draw for `(seed, replicate, app)`, or for `(seed,
  replicate, pooled row count)`, depends on nothing else, so both arms,
  every scenario and every shadow-price relaxation see the same resampled
  rows. A delta's range is the range of the paired difference.
- **Flat in applications.** Strata are the outer loop: one app's replicate
  values are reduced to its leaves before the next app is drawn, so memory
  does not grow with the number of applications.
- **Deterministic.** Same rows, plan and Python minor version give the same
  numbers. Nothing here reads a clock or the global `random` state.

**Quality labels.** Where a routed row's quality is a P2b-3 calibrated
score AND the operator passed the recommendation file that set was applied
from (`--quality-posteriors`), each replicate also draws that
`(model, workload)` unit's quality from its Beta posterior -- one draw per
unit per replicate, shared by both arms and every scenario. A published or
tier-default quality has no stated uncertainty and none is invented: it
stays a point, and the block says how many rows that is.

The range is sampling variability of the recorded rows under this replay
model, and nothing else -- `UNCERTAINTY_CAVEAT` and `NOT_COVERED` say what
it leaves out, and every report prints the caveat.

RouteForge never ranks or recommends: nothing here orders scenarios or
relaxations, and no key in the output says which is better.

Never imported by serving code (`tests/eval/test_isolation.py`).
"""
from __future__ import annotations

import hashlib
import json
import math
import random
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field

from app.eval.calibration import recommendation_set_id
from app.eval.outcomes import _fmt, _round6
from app.eval.simulate import (ArmResult, RowResult, _bucket_stats, _parse_ts, _route_changed,
                               replay_tokens)

METHOD = "stratified_paired_row_bootstrap"
STRATA = "application_id"

#: What a range does NOT include, as stable ids for `uncertainty.not_covered`.
NOT_COVERED = ("replay_model_error", "admission_estimate_error", "unrecorded_inputs",
               "traffic_shift", "per_request_latency")

MAX_REPLICATES = 20000
_COUNTS = ("route_changed", "newly_rejected", "newly_served")
ARMS = ("current", "proposed")

_RECOMMENDATION_PREFIX = "routeforge.quality-recommendation/"
_RECOMMENDATION_MAJOR = "v1"

#: `(set_id, model, workload)`; workload None is the `(model, *)` unit.
PosteriorKey = tuple[str, str, str | None]


class UncertaintyError(ValueError):
    """A `--quality-posteriors` file failed to load or validate. Names the
    file and the offending location, like `SnapshotError`."""

    def __init__(self, where: str, message: str) -> None:
        self.where = where
        self.message = message
        super().__init__(f"{where}: {message}")


@dataclass(frozen=True)
class Posterior:
    """One calibrated unit's `Beta(alpha, beta)`, and the mean that was
    applied as its score."""

    alpha: float
    beta: float
    mean: float


@dataclass(frozen=True)
class UncertaintyPlan:
    """What `--uncertainty` asked for. The defaults are the CLI's."""

    replicates: int = 1000
    interval: float = 0.90
    seed: int = 0
    min_rows: int = 30
    # `load_posteriors`' two results: the units, and one `(set_id, sha256)`
    # per file. Empty when no `--quality-posteriors` file was given.
    posteriors: dict[PosteriorKey, Posterior] = field(default_factory=dict)
    posterior_files: tuple[tuple[str, str], ...] = ()

    def __post_init__(self) -> None:
        if (not isinstance(self.replicates, int) or isinstance(self.replicates, bool)
                or not 1 <= self.replicates <= MAX_REPLICATES):
            raise ValueError(f"replicates must be an int from 1 to {MAX_REPLICATES}; "
                             f"got {self.replicates!r}")
        # `not (0 < x < 1)` also refuses NaN, which compares false both ways.
        # A non-number is refused by type first: comparing it would raise
        # TypeError, and the CLI reports a ValueError as exit 2.
        if (isinstance(self.interval, bool) or not isinstance(self.interval, (int, float))
                or not 0.0 < self.interval < 1.0):
            raise ValueError(f"interval must be a number strictly between 0 and 1; "
                             f"got {self.interval!r}")
        if not isinstance(self.seed, int) or isinstance(self.seed, bool) or self.seed < 0:
            raise ValueError(f"seed must be an int >= 0; got {self.seed!r}")
        if (not isinstance(self.min_rows, int) or isinstance(self.min_rows, bool)
                or self.min_rows < 1):
            raise ValueError(f"min_rows must be an int >= 1; got {self.min_rows!r}")


@dataclass(frozen=True)
class Bootstrap:
    """Replicate values. `totals` maps a figure name to one value per
    replicate, or is None when there are fewer than `min_rows` rows.
    `by_app` maps an app id to `(row count, its samples)`: the same kind of
    map -- or whatever `run_bootstrap`'s `reduce` made of it -- for an app
    that is its own stratum, None for a pooled app, and None for every app
    under `totals_only`. `strata` is the `totals_strata` disclosure, None
    when nothing was drawn."""

    n: int
    totals: dict[str, list] | None
    by_app: dict[str, tuple[int, object]]
    strata: dict | None = None


@dataclass(frozen=True)
class _Stratum:
    app: str | None                     # None: the pooled stratum
    n: int
    cls: list[int]                      # class id per row, in row order
    cols: list[list[float]]             # the DISTINCT cost columns
    col_of: tuple[int, ...]             # column index of (current, proposed, both-current, both-proposed)


def window_days(window: dict | None) -> float | None:
    """The export window in days, or None when there is no window or it is
    shorter than one day -- the rule `simulate._per_day` and
    `shadow._window_days` apply before printing a per-day figure."""
    if window is None:
        return None
    days = (_parse_ts(window["end"]) - _parse_ts(window["start"])).total_seconds() / 86400
    return days if days >= 1 else None


def _finite(value) -> bool:
    return (isinstance(value, (int, float)) and not isinstance(value, bool)
            and math.isfinite(value))


def load_posteriors(paths: list[str]
                    ) -> tuple[dict[PosteriorKey, Posterior], tuple[tuple[str, str], ...]]:
    """Read `routeforge.quality-recommendation/v1` files (P2b-3's
    `recommendation.json`). Returns the `recommended` units' posteriors keyed
    `(set_id, model, workload)`, and one `(set_id, sha256 of the file)` per
    distinct file, sorted.

    A file's `set_id` must equal the hash of its own content
    (`calibration.recommendation_set_id`): that is the same check the admin
    API ran when the set was applied, so a file that passes it and whose
    `set_id` is in the snapshot IS the set the snapshot's score came from.
    Units that were not `recommended` were never applied and are skipped.
    Raises `UncertaintyError` naming the file and the location."""
    posteriors: dict[PosteriorKey, Posterior] = {}
    files: set[tuple[str, str]] = set()
    for path in paths:
        with open(path, "rb") as f:
            raw = f.read()
        try:
            rec = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise UncertaintyError(path, f"invalid JSON: {exc}") from exc
        if not isinstance(rec, dict):
            raise UncertaintyError(path, "must be an object")
        schema = rec.get("schema")
        if (not isinstance(schema, str) or not schema.startswith(_RECOMMENDATION_PREFIX)
                or schema[len(_RECOMMENDATION_PREFIX):].split(".", 1)[0]
                != _RECOMMENDATION_MAJOR):
            raise UncertaintyError(
                f"{path}: schema",
                f"must be {_RECOMMENDATION_PREFIX}{_RECOMMENDATION_MAJOR}; got {schema!r}")
        set_id = rec.get("set_id")
        if not isinstance(set_id, str) or set_id != recommendation_set_id(rec):
            raise UncertaintyError(f"{path}: set_id",
                                   "does not match the file's own content")
        units = rec.get("units")
        if not isinstance(units, list):
            raise UncertaintyError(f"{path}: units", "must be a list")
        for i, unit in enumerate(units):
            where = f"{path}: units[{i}]"
            if not isinstance(unit, dict):
                raise UncertaintyError(where, "must be an object")
            if unit.get("status") != "recommended":
                continue
            model, workload = unit.get("model"), unit.get("workload")
            if not isinstance(model, str) or not model:
                raise UncertaintyError(f"{where}.model", "must be a non-empty string")
            if workload is not None and not isinstance(workload, str):
                raise UncertaintyError(f"{where}.workload", "must be null or a string")
            for key in ("alpha", "beta"):
                if not _finite(unit.get(key)) or unit[key] <= 0:
                    raise UncertaintyError(f"{where}.{key}", "must be a finite number > 0")
            if not _finite(unit.get("mean")) or not 0.0 <= unit["mean"] <= 1.0:
                raise UncertaintyError(f"{where}.mean", "must be a finite number in [0, 1]")
            posteriors[(set_id, model, workload)] = Posterior(
                float(unit["alpha"]), float(unit["beta"]), float(unit["mean"]))
        files.add((set_id, hashlib.sha256(raw).hexdigest()))
    return posteriors, tuple(sorted(files))


def posterior_key(arm: ArmResult, row: dict,
                  posteriors: dict[PosteriorKey, Posterior]) -> PosteriorKey | None:
    """The posterior behind this arm's quality, or None when it has none: the
    arm is not routed, its quality is not `calibrated`, or no loaded unit of
    that set matches. The resolver's own order is followed -- the row's
    workload, then `(model, *)` -- and the unit's mean must be the score the
    arm carries, so a file can never attach to a score it did not produce."""
    if (arm.outcome != "routed" or arm.quality_source != "calibrated"
            or arm.quality_set_id is None or arm.quality is None):
        return None
    for workload in (row.get("workload"), None):
        key = (arm.quality_set_id, arm.model, workload)
        post = posteriors.get(key)
        if post is not None and abs(post.mean - arm.quality) <= 1e-6:
            return key
    return None


#: `(routed, on-prem, latency_ms, quality, posterior key)` -- see `_arm_sig`.
ArmSig = tuple[bool, bool, float | None, float | None, PosteriorKey | None]


def _arm_sig(arm: ArmResult, row: dict,
             posteriors: dict[PosteriorKey, Posterior]) -> ArmSig:
    """Everything a figure reads from one arm of one row EXCEPT its cost:
    `(routed, on-prem, latency_ms, quality, posterior key)`. Latency and
    quality are properties of the picked model (and workload), so rows share
    a small number of these."""
    if arm.outcome != "routed":
        return (False, False, None, None, None)
    return (True, arm.provider == "onprem", arm.latency_ms, arm.quality,
            posterior_key(arm, row, posteriors))


def _strata(results: list[RowResult], posteriors: dict[PosteriorKey, Posterior]
           ) -> tuple[list[_Stratum], list[tuple]]:
    """One stratum per application (sorted by id), plus the class table.

    A row's CLASS is `(current signature, proposed signature, route
    changed)`. Every figure except cost is a function of how many rows of
    each class a replicate drew, so a replicate counts classes instead of
    walking rows. Cost is the one per-row value: four columns per stratum,
    with equal columns stored once (an app the proposal does not touch has
    one distinct column, not four)."""
    classes: dict[tuple, int] = {}
    by_app: dict[str, list[RowResult]] = {}
    for r in results:
        by_app.setdefault(r.row["application_id"], []).append(r)
    strata: list[_Stratum] = []
    for app in sorted(by_app):
        cls: list[int] = []
        columns: tuple[list[float], ...] = ([], [], [], [])
        for r in by_app[app]:
            key = (_arm_sig(r.current, r.row, posteriors),
                   _arm_sig(r.proposed, r.row, posteriors), _route_changed(r))
            cls.append(classes.setdefault(key, len(classes)))
            current = (r.current.cost_usd or 0.0) if r.current.outcome == "routed" else 0.0
            proposed = (r.proposed.cost_usd or 0.0) if r.proposed.outcome == "routed" else 0.0
            both = r.current.outcome == "routed" and r.proposed.outcome == "routed"
            for column, value in zip(columns, (current, proposed,
                                               current if both else 0.0,
                                               proposed if both else 0.0)):
                column.append(value)
        cols: list[list[float]] = []
        col_of: list[int] = []
        for column in columns:
            for i, seen in enumerate(cols):
                if seen == column:
                    col_of.append(i)
                    break
            else:
                cols.append(column)
                col_of.append(len(cols) - 1)
        strata.append(_Stratum(app, len(cls), cls, cols, tuple(col_of)))
    return strata, list(classes)


def _weighted_rank(weights: dict[float, int], pct: float) -> float | None:
    """`outcomes._nearest_rank` over a multiset given as `{value: count}`."""
    n = sum(weights.values())
    if n == 0:
        return None
    rank = max(1, min(n, math.ceil(pct / 100 * n)))
    seen = 0
    for value in sorted(weights):
        seen += weights[value]
        if seen >= rank:
            return value
    return None


def _put(out: dict, name: str, current: float | None, proposed: float | None) -> None:
    out[f"{name}.current"] = current
    out[f"{name}.proposed"] = proposed
    out[f"{name}.delta"] = (proposed - current
                            if current is not None and proposed is not None else None)


def _figures(n: int, counts: dict[int, int], costs: list[float], classes: list[tuple],
             days: float | None, qdraw: dict[PosteriorKey, float] | None = None
             ) -> dict[str, float | None]:
    """Every figure of one bucket, from its class counts and four cost sums.
    The same definitions as `simulate._bucket_stats`, stated on counts;
    `tests/eval/test_uncertainty.py` pins the two against each other.
    `qdraw` is this replicate's quality draw per posterior key; without it
    (the point estimate) every quality is the score the arm carries."""
    tally = dict.fromkeys(_COUNTS, 0)
    routed, onprem, q_n = [0, 0], [0, 0], [0, 0]
    q_sum = [0.0, 0.0]
    latency: tuple[dict, dict] = ({}, {})
    for cid, m in counts.items():
        current, proposed, changed = classes[cid]
        if changed:
            tally["route_changed"] += m
        if current[0] and not proposed[0]:
            tally["newly_rejected"] += m
        if proposed[0] and not current[0]:
            tally["newly_served"] += m
        for a, (is_routed, is_onprem, lat, quality, post) in enumerate((current, proposed)):
            if not is_routed:
                continue
            routed[a] += m
            if is_onprem:
                onprem[a] += m
            if lat is not None:
                latency[a][lat] = latency[a].get(lat, 0) + m
            if quality is not None:
                q_sum[a] += m * (quality if post is None or qdraw is None else qdraw[post])
                q_n[a] += m

    out: dict[str, float | None] = {}
    _put(out, "cost_usd", costs[0], costs[1])
    _put(out, "cost_usd_both_routed", costs[2], costs[3])
    for name in _COUNTS:
        out[name] = tally[name]
        out[f"{name}_share"] = tally[name] / n if n else None
    for label, pct in (("p50", 50), ("p95", 95)):
        _put(out, f"latency_ms.{label}",
             _weighted_rank(latency[0], pct), _weighted_rank(latency[1], pct))
    _put(out, "quality_mean",
         q_sum[0] / q_n[0] if q_n[0] else None, q_sum[1] / q_n[1] if q_n[1] else None)
    out["onprem_share.current"] = onprem[0] / routed[0] if routed[0] else None
    out["onprem_share.proposed"] = onprem[1] / routed[1] if routed[1] else None
    if days is not None:
        _put(out, "per_day.cost_usd", costs[0] / days, costs[1] / days)
        # The comparison table's own arithmetic (`scenarios._table_row` divides
        # the ROUNDED like-for-like delta), so this leaf's point is that cell.
        out["per_day.cost_usd_both_routed.delta"] = round(costs[3] - costs[2], 6) / days
    return out


def draw_indices(seed: int, replicate: int, app: str, n: int) -> list[int]:
    """The row positions replicate `replicate` draws for one app: `n` draws
    with replacement from `range(n)`. A function of its four arguments and
    nothing else -- that is the pairing (module docstring)."""
    return random.Random(f"{seed}:{replicate}:app:{app}").choices(range(n), k=n)


def draw_pool(seed: int, replicate: int, n: int) -> list[int]:
    """The positions replicate `replicate` draws from the pooled stratum of
    `n` rows (the rows of every app below `min_rows`, in app order then row
    order). A function of its three arguments alone, so every arm, scenario
    and all-rows relaxation over the same export sees the same draw."""
    return random.Random(f"{seed}:{replicate}:pool").choices(range(n), k=n)


def _pooled(small: list[_Stratum]) -> _Stratum:
    """ONE stratum holding the rows of every stratum in `small`, in the
    order given (sorted app id, each app's rows in the caller's order)."""
    cls = [c for s in small for c in s.cls]
    cols: list[list[float]] = []
    col_of: list[int] = []
    for j in range(4):
        column = [v for s in small for v in s.cols[s.col_of[j]]]
        for i, seen in enumerate(cols):
            if seen == column:
                col_of.append(i)
                break
        else:
            cols.append(column)
            col_of.append(len(cols) - 1)
    return _Stratum(None, len(cls), cls, cols, tuple(col_of))


def _strata_block(units: list[_Stratum], n_total: int, pooled_apps: int) -> dict:
    """The `totals_strata` disclosure (spec §4.2): how many apps are their
    own stratum, how many apps and rows are pooled, the smallest stratum,
    and `variance_factor = (n - S) / n` for `S` strata.

    `variance_factor` is ANALYTIC, not measured. A bootstrap of `n_s` rows
    reproduces `(n_s - 1) / n_s` of that stratum's unbiased variance, so
    with the same variance in every stratum the totals keep `(n - S) / n`
    of theirs. The ranges are NOT corrected for it."""
    pooled_rows = sum(s.n for s in units if s.app is None)
    return {"own": sum(1 for s in units if s.app is not None),
            "pooled_apps": pooled_apps, "pooled_rows": pooled_rows,
            "smallest": min(s.n for s in units),
            "variance_factor": (n_total - len(units)) / n_total}


def draw_quality(seed: int, replicate: int, key: PosteriorKey, post: Posterior) -> float:
    """Replicate `replicate`'s quality for one calibrated unit: one draw from
    its `Beta(alpha, beta)`, a function of the arguments alone, so both arms
    and every scenario use the same value in the same replicate."""
    set_id, model, workload = key
    rng = random.Random(f"{seed}:{replicate}:quality:{set_id}:{model}:{workload or '*'}")
    return rng.betavariate(post.alpha, post.beta)


def _record(samples: dict[str, list], figures: dict[str, float | None]) -> None:
    for name, value in figures.items():
        samples.setdefault(name, []).append(value)


def run_bootstrap(results: list[RowResult], plan: UncertaintyPlan, *,
                  days: float | None = None, totals_only: bool = False,
                  reduce: Callable[[str, dict[str, list]], object] | None = None) -> Bootstrap:
    """`plan.replicates` stratified resamples of `results`.

    **Strata** (spec §4.2). An app with at least `plan.min_rows` rows is its
    own stratum, drawn by `draw_indices`; that one draw feeds both the app's
    samples and the totals. The rows of every smaller app form one pooled
    stratum, drawn by `draw_pool`, which feeds the totals only: a pooled app
    has no samples of its own. With fewer than `min_rows` rows in all,
    nothing is drawn.

    `days` (the export window, fixed, never resampled) adds the `per_day.*`
    figures to the totals. `totals_only` skips the per-app figures, for a
    caller that reads the totals alone (`app/eval/shadow.py`).

    **Memory.** Strata are the outer loop and replicates the inner one. The
    totals are accumulated per replicate (class counts and four cost sums),
    and each app's samples are handed to `reduce(app, samples)` as soon as
    that app is done; `by_app` keeps what it returns. Without `reduce` the
    raw samples are kept, which grows with the number of apps -- for tests.

    Strata are added to the totals in app order, the pool last, so for an
    export with no pooled app every replicate's float sums are made in the
    order they always were."""
    strata, classes = _strata(results, plan.posteriors)
    n_total = len(results)
    by_app: dict[str, tuple[int, object]] = {s.app: (s.n, None) for s in strata}
    if n_total < plan.min_rows:
        return Bootstrap(n_total, None, by_app)
    units = [s for s in strata if s.n >= plan.min_rows]
    small = [s for s in strata if s.n < plan.min_rows]
    if small:
        units.append(_pooled(small))
    used = sorted({sig[4] for cls in classes for sig in cls[:2] if sig[4] is not None},
                  key=lambda k: (k[0], k[1], k[2] or ""))
    replicates = range(plan.replicates)
    qdraws = [{key: draw_quality(plan.seed, b, key, plan.posteriors[key]) for key in used}
              for b in replicates]
    total_counts: list[Counter] = [Counter() for _ in replicates]
    total_costs = [[0.0, 0.0, 0.0, 0.0] for _ in replicates]
    for s in units:
        samples: dict[str, list] | None = (
            {} if s.app is not None and not totals_only else None)
        for b in replicates:
            idx = (draw_pool(plan.seed, b, s.n) if s.app is None
                   else draw_indices(plan.seed, b, s.app, s.n))
            counts = Counter(map(s.cls.__getitem__, idx))
            sums = [sum(map(col.__getitem__, idx)) for col in s.cols]
            costs = [sums[i] for i in s.col_of]
            if samples is not None:
                _record(samples, _figures(s.n, counts, costs, classes, None, qdraws[b]))
            total_counts[b].update(counts)
            row = total_costs[b]
            for j, value in enumerate(costs):
                row[j] += value
        if samples is not None:
            by_app[s.app] = (s.n, samples if reduce is None else reduce(s.app, samples))
    totals: dict[str, list] = {}
    for b in replicates:
        _record(totals, _figures(n_total, total_counts[b], total_costs[b], classes, days,
                                 qdraws[b]))
    return Bootstrap(n_total, totals, by_app, _strata_block(units, n_total, len(small)))


# --- what a bootstrap will cost (spec §11) -------------------------------------------

#: Three ROUGH unit costs of one bootstrap pass, in seconds, for the line the
#: CLI prints before it starts, fitted to the grid in docs/reference/
#: policy-simulator.md §10.9 (`scripts/measure_bootstrap_cost.py`). Pure Python on
#: one laptop core; another machine can be several times faster or slower. They
#: are an order of magnitude, never a promise -- which is why the line prints a
#: RANGE, `estimate / RANGE_FACTOR` to `estimate x RANGE_FACTOR`.
ROW_SECONDS = 0.2e-6          # per replicate, per row drawn
STRATUM_SECONDS = 24e-6       # per replicate, per stratum drawn: a seeded generator and its figures
SETUP_ROW_SECONDS = 12e-6     # once per pass, per row: building the strata and the class table
#: Worst `actual / estimate` over the measured grid is 1.19 (and 0.81 the other
#: way); 1.5 leaves room for run-to-run noise (the same shape varied by about 1.5x).
RANGE_FACTOR = 1.5


def _strata_count(sizes: list[int], min_rows: int) -> int:
    """How many strata `run_bootstrap` draws for apps of these row counts:
    one per app at or above `min_rows`, one more for all the rest together,
    none when the whole export is below `min_rows`."""
    if sum(sizes) < min_rows:
        return 0
    own = sum(1 for n in sizes if n >= min_rows)
    return own + (1 if own < len(sizes) else 0)


def estimate_seconds(plan: UncertaintyPlan, passes: list[list[int]]) -> float:
    """A rough duration for bootstrapping each of `passes` -- one list of
    per-app row counts per pass (a proposal, a scenario, a relaxation's rows
    in scope). Per pass: `rows x SETUP_ROW_SECONDS + replicates x (rows x
    ROW_SECONDS + strata x STRATUM_SECONDS)`, summed: the cost is linear in
    replicates x rows, has a term per application that is its own stratum,
    and a one-off setup per row."""
    total = 0.0
    for sizes in passes:
        strata = _strata_count(sizes, plan.min_rows)
        if strata:
            rows = sum(sizes)
            total += rows * SETUP_ROW_SECONDS + plan.replicates * (
                rows * ROW_SECONDS + strata * STRATUM_SECONDS)
    return total


def estimate_range(plan: UncertaintyPlan, passes: list[list[int]]) -> tuple[float, float]:
    """`estimate_seconds` as the range the line prints: `/ RANGE_FACTOR` to
    `x RANGE_FACTOR`."""
    seconds = estimate_seconds(plan, passes)
    return seconds / RANGE_FACTOR, seconds * RANGE_FACTOR


def _duration(low: float, high: float) -> str:
    """`low`-`high` seconds in words: "under 1 s" when even `high` is, else
    "about A-B s", or minutes from 120 s up -- the unit is chosen from the
    point estimate (the geometric mean of the ends), so 80 s reads "55-120 s".
    When both rounded ends are equal the single value is printed."""
    if high < 1:
        return "under 1 s"
    minutes = (low * high) ** 0.5 >= 120
    div, unit = (60, "min") if minutes else (1, "s")
    a, b = round(low / div), round(high / div)
    return f"about {a} {unit}" if a == b else f"about {a}\u2013{b} {unit}"


def cost_line(plan: UncertaintyPlan, passes: list[list[int]], *,
              upper_bound: bool = False) -> str:
    """One line for stderr before a bootstrap starts: replicates x rows x
    passes, and `estimate_seconds` in words. `upper_bound` is for passes
    that may be skipped (only a BINDING relaxation is resampled)."""
    rows = [sum(sizes) for sizes in passes]
    count = f"{len(passes)} pass" + ("" if len(passes) == 1 else "es")
    if upper_bound or len(set(rows)) > 1:
        work = (f"{'up to ' if upper_bound else ''}{count} ({sum(rows)} rows in all)")
    else:
        work = f"{rows[0] if rows else 0} rows x {count}"
    return (f"policy_simulate: uncertainty: {plan.replicates} resamples x {work}: "
            f"{_duration(*estimate_range(plan, passes))} (a rough estimate from three unit "
            f"costs measured on one laptop core: {ROW_SECONDS * 1e6:g} microseconds per "
            f"resample per row, {STRATUM_SECONDS * 1e6:g} per resample per stratum and "
            f"{SETUP_ROW_SECONDS * 1e6:g} per row once)")


def app_sizes(results: list[RowResult]) -> list[int]:
    """Each application's row count, for `cost_line`."""
    return list(Counter(r.row["application_id"] for r in results).values())


def _flatten(stats: dict, n: int, days: float | None) -> dict[str, float | None]:
    """A `_bucket_stats` block as the engine's flat figure names -- the
    POINT of every leaf, taken from the code that writes the figure itself."""
    out: dict[str, float | None] = {}
    for name in ("cost_usd", "cost_usd_both_routed", "quality_mean"):
        for key in ("current", "proposed", "delta"):
            out[f"{name}.{key}"] = stats[name][key]
    for label in ("p50", "p95"):
        for key in ("current", "proposed", "delta"):
            out[f"latency_ms.{label}.{key}"] = stats["latency_ms"][label][key]
    for name in _COUNTS:
        out[name] = stats[name]
        out[f"{name}_share"] = stats[name] / n if n else None
    out["onprem_share.current"] = stats["onprem_share"]["current"]
    out["onprem_share.proposed"] = stats["onprem_share"]["proposed"]
    if days is not None:
        for key in ("current", "proposed", "delta"):
            value = stats["cost_usd"][key]
            out[f"per_day.cost_usd.{key}"] = value / days if value is not None else None
        both = stats["cost_usd_both_routed"]["delta"]
        out["per_day.cost_usd_both_routed.delta"] = (round(both, 6) / days
                                                     if both is not None else None)
    return out


def tail_index(n: int, level: float) -> int:
    """How many of `n` sorted replicate values the percentile interval at
    `level` leaves out on EACH side: `k = floor((1 - level) / 2 * n)`.

    - The `1e-9` added before the floor guards against a product that should
      be a whole number landing just below it in floating point
      (`(1 - 0.9) / 2 * 20` is `0.9999999999999998`, and must give 1).
    - `k` is clamped to `(n - 1) // 2`, the most that can be left out on
      both sides without the two ends crossing: a level so small that both
      tails pass the middle gives the middle value(s), never `lo > hi`.
    - `k == 0` means nothing is left out: the "interval" is the replicates'
      minimum and maximum (`plan_block`'s `interval_is_min_max`)."""
    return min(int(math.floor((1.0 - level) / 2 * n + 1e-9)), (n - 1) // 2)


def min_replicates(level: float) -> int:
    """The fewest replicates at which the interval at `level` leaves at
    least one value out on each side (`tail_index >= 1`): about
    `2 / (1 - level)`, and never fewer than 3."""
    n = max(3, int(2.0 / (1.0 - level)) - 1)
    while tail_index(n, level) < 1:
        n += 1
    return n


def interval_of(values: list[float], level: float) -> tuple[float, float]:
    """The equal-tailed percentile interval of `values` at `level`: with
    `k = tail_index(N, level)` -- `floor((1 - level) / 2 * N)`, computed with
    a `1e-9` guard against floating-point undershoot and clamped so the ends
    never cross -- the `(k+1)`-th smallest and the `(k+1)`-th largest. One
    replicate gives `lo == hi`; `k == 0` gives the minimum and the maximum."""
    ordered = sorted(values)
    k = tail_index(len(ordered), level)
    return ordered[k], ordered[len(ordered) - 1 - k]


def zero_bound(n: int, level: float) -> float:
    """For a count that is 0 in all `n` rows: the largest per-row rate that
    would still show no such row in `n` independent draws with probability
    `1 - level`, i.e. `1 - (1 - level) ** (1 / n)`. At the default 0.90 it
    is about `2.3 / n` (the "rule of three" is the same formula at 0.95).

    It is ONE-SIDED (an upper limit at `level`; there is no lower one to
    pair it with), and it bounds the rate under THIS REPLAY, not the live
    rate: a replay that wrongly routes rows the live system would reject
    shows 0 however many rows there are. It assumes independent rows;
    correlated rows make the true bound larger."""
    return 1.0 - (1.0 - level) ** (1.0 / n)


def one_bound(n: int, level: float) -> float:
    """The mirror of `zero_bound`, for a share that is 1 in all `n` rows:
    the smallest per-row rate at which `n` independent draws would still all
    show the event with probability `1 - level`, i.e. `(1 - level) ** (1 /
    n)`. One-sided (a lower limit), about the replayed rate, and about
    sampling only: it says nothing about a share a policy fixes by
    construction (an `onprem_only` application's on-prem share)."""
    return (1.0 - level) ** (1.0 / n)


def leaf(point: float | None, values: list, plan: UncertaintyPlan, *,
         zero_n: int | None = None, one_n: int | None = None) -> dict:
    """One figure's `{"point", "lo", "hi"}`, rounded to 6 dp.

    - A figure undefined (None) in ANY replicate has no range: `lo`/`hi` are
      null and `undefined_replicates` says in how many. An interval over the
      defined replicates only would be conditional on the figure existing.
    - `point_outside: true` when the point is not inside its own range. A
      percentile interval does not promise that; it is reported, not hidden
      by widening the range.
    - `zero_n` (a share whose count is 0 in all `zero_n` rows) adds
      `zero_bound`; `one_n` (a share that is 1 in all `one_n` rows) adds
      `one_bound`."""
    out: dict = {"point": point, "lo": None, "hi": None}
    undefined = sum(1 for v in values if v is None)
    if undefined:
        out["undefined_replicates"] = undefined
        return _round6(out)
    out["lo"], out["hi"] = interval_of(values, plan.interval)
    if zero_n:
        out["zero_bound"] = zero_bound(zero_n, plan.interval)
    if one_n:
        out["one_bound"] = one_bound(one_n, plan.interval)
    out = _round6(out)
    if out["point"] is not None and not out["lo"] <= out["point"] <= out["hi"]:
        out["point_outside"] = True
    return out


def _nest(flat: dict[str, dict]) -> dict:
    out: dict = {}
    for name, value in flat.items():
        node = out
        *parents, last = name.split(".")
        for part in parents:
            node = node.setdefault(part, {})
        node[last] = value
    return out


#: The figures computed over an arm's ROUTED rows only (`_bucket_stats`): a
#: mean, a share or a percentile of however many rows that arm routed.
_CONDITIONAL = frozenset({"latency_ms.p50", "latency_ms.p95", "quality_mean", "onprem_share"})


def _routed_behind(name: str, routed: dict[str, int],
                   carrying: dict[str, dict[str, int]] | None = None) -> int | None:
    """How many rows the figure `name` is computed over: that arm's routed
    count (for latency and quality, its routed rows that carry the figure),
    the smaller of the two for a delta -- or None for a figure over every
    row of the bucket (a cost sum, a count, a count's share). Replay gives
    every routed row both a latency and a quality, so the two counts agree
    there; they differ only for an `ArmResult` built without one (B65 item 5)."""
    head, _, last = name.rpartition(".")
    if head not in _CONDITIONAL:
        return None
    counts = routed
    if carrying is not None:
        counts = carrying.get(head.split(".")[0], routed)
    return min(counts.values()) if last == "delta" else counts[last]


def estimated_token_rows(rows: list[RowResult]) -> int:
    """Rows with no backend token count (`simulate.replay_tokens`): rejected,
    failed before a response, or served by a backend that reported no usage.
    Replay sizes and prices them from RouteForge's own count, the same in
    every replicate -- the `admission_estimate_error` no range includes. A
    hand-built row that records no sizes at all counts as not estimated."""
    return sum(1 for r in rows if "prompt_tokens" in r.row and replay_tokens(r.row)[2])


def _bucket(rows: list[RowResult], samples: dict[str, list], plan: UncertaintyPlan,
            days: float | None) -> dict:
    """One bucket that has ranges: `{"n", "routed", "estimated_token_rows",
    <figure tree of leaves>}`. Points come from `simulate._bucket_stats`. A
    share whose point is exactly 0 or 1 carries `zero_bound` / `one_bound`.

    `routed` is each arm's routed row count. A figure over an arm's routed
    rows (`_CONDITIONAL`) rests on that count, not on `n`: below
    `plan.min_rows` its leaf, and the delta it enters, gets no range --
    `lo`/`hi` null, `insufficient_data: true` and `n` = the routed count --
    for the reason a bucket of that many rows gets none."""
    n = len(rows)
    points = _flatten(_bucket_stats(rows), n, days)
    routed = {name: sum(1 for r in rows if getattr(r, name).outcome == "routed")
              for name in ARMS}
    carrying = {
        "latency_ms": {name: sum(1 for r in rows if getattr(r, name).outcome == "routed"
                                 and getattr(r, name).latency_ms is not None) for name in ARMS},
        "quality_mean": {name: sum(1 for r in rows if getattr(r, name).outcome == "routed"
                                   and getattr(r, name).quality is not None) for name in ARMS},
    }
    flat = {}
    for name, values in samples.items():
        behind = _routed_behind(name, routed, carrying)
        if behind is not None and behind < plan.min_rows:
            flat[name] = _round6({"point": points[name], "lo": None, "hi": None,
                                  "insufficient_data": True, "n": behind})
            continue
        # A share of exactly 0 or 1 has a one-value range at any sample
        # size, so it carries the one-sided bound for the rows it is a
        # share OF: the bucket's rows for a count's share, the arm's routed
        # rows for its on-prem share.
        of = n if name.endswith("_share") else behind if "onprem_share" in name else None
        flat[name] = leaf(points[name], values, plan,
                          zero_n=of if of and points[name] == 0 else None,
                          one_n=of if of and points[name] == 1 else None)
    return {"n": n, "routed": routed, "estimated_token_rows": estimated_token_rows(rows),
            **_nest(flat)}


def _insufficient(n: int) -> dict:
    """A bucket below `plan.min_rows`: no range, and how many rows it has."""
    return {"insufficient_data": True, "n": n}


def _count_outside(node: object) -> int:
    """How many leaves under `node` (dicts and lists, any depth) carry
    `point_outside`."""
    if isinstance(node, list):
        return sum(_count_outside(v) for v in node)
    if isinstance(node, dict):
        return (1 if node.get("point_outside") else 0) + sum(
            _count_outside(v) for v in node.values())
    return 0


def quality_coverage(results: list[RowResult], plan: UncertaintyPlan) -> dict:
    """Per arm: `routed` rows that carry a quality, how many of those have a
    `calibrated` quality, and how many of THOSE have a loaded posterior. The
    quality range carries label uncertainty for `posterior` rows only; the
    rest contribute a point."""
    out = {}
    for name in ARMS:
        arms = [(getattr(r, name), r.row) for r in results]
        routed = [(a, row) for a, row in arms if a.outcome == "routed" and a.quality is not None]
        out[name] = {
            "routed": len(routed),
            "calibrated": sum(1 for a, _row in routed if a.quality_source == "calibrated"),
            "posterior": sum(1 for a, row in routed
                             if posterior_key(a, row, plan.posteriors) is not None)}
    return out


def results_block(results: list[RowResult], plan: UncertaintyPlan, *,
                  days: float | None = None) -> dict:
    """The ranges for ONE proposal's rows: `totals`, `by_app` (sorted),
    `per_day` (None without a window of at least a day), `totals_strata`
    (`_strata_block`; None when nothing was drawn), `quality_posterior`
    (`quality_coverage`) and `points_outside_interval`. Points come from
    `simulate._bucket_stats`, so a leaf's `point` is the figure the document
    already carries. Each app's bucket is built as soon as that app has been
    resampled, so no app's replicate values outlive it."""
    rows_of: dict[str, list[RowResult]] = {}
    for r in results:
        rows_of.setdefault(r.row["application_id"], []).append(r)

    def reduce(app: str, samples: dict[str, list]) -> dict:
        return _bucket(rows_of[app], samples, plan, None)

    boot = run_bootstrap(results, plan, days=days, reduce=reduce)
    totals = (_insufficient(boot.n) if boot.totals is None
              else _bucket(results, boot.totals, plan, days))
    per_day = totals.pop("per_day", None)
    by_app = {app: bucket if bucket is not None else _insufficient(n)
              for app, (n, bucket) in boot.by_app.items()}
    block = {"totals": totals, "by_app": by_app, "per_day": per_day}
    block["points_outside_interval"] = _count_outside(block)
    block["totals_strata"] = _round6(boot.strata)
    block["quality_posterior"] = quality_coverage(results, plan)
    return block


def table_ranges(block: dict) -> dict:
    """The leaves behind one scenario's comparison-table row, under the
    table's own column keys (`scenarios._table_row`): the like-for-like cost
    deltas, the three counts, the latency and quality deltas and the two
    on-prem shares. `{"insufficient_data": true, "n"}` when the totals have
    no ranges. `overflow_hops` and `affected_apps` have no range."""
    totals = block["totals"]
    if totals.get("insufficient_data"):
        return dict(totals)
    per_day = block["per_day"]
    return {
        "cost_per_day_delta_usd": (per_day["cost_usd_both_routed"]["delta"]
                                   if per_day is not None else None),
        "cost_delta_usd": totals["cost_usd_both_routed"]["delta"],
        "route_changed": totals["route_changed"],
        "newly_rejected": totals["newly_rejected"],
        "newly_served": totals["newly_served"],
        "latency_p50_delta_ms": totals["latency_ms"]["p50"]["delta"],
        "latency_p95_delta_ms": totals["latency_ms"]["p95"]["delta"],
        "quality_mean_delta": totals["quality_mean"]["delta"],
        "onprem_share_current": totals["onprem_share"]["current"],
        "onprem_share_proposed": totals["onprem_share"]["proposed"],
    }


def plan_inputs(plan: UncertaintyPlan) -> dict:
    """What enters a document's `inputs` (and so its id) with `--uncertainty`."""
    return {"replicates": plan.replicates, "interval": plan.interval, "seed": plan.seed,
            "min_rows": plan.min_rows,
            "quality_posteriors_sha256": [sha for _set_id, sha in plan.posterior_files]}


def plan_block(plan: UncertaintyPlan) -> dict:
    """The head of every `uncertainty` block: how the ranges were made and
    what they leave out."""
    return {"method": METHOD, "strata": STRATA, "replicates": plan.replicates,
            "interval": plan.interval, "seed": plan.seed, "min_rows": plan.min_rows,
            # True when there are too few replicates for the level to leave
            # any value out: every range is then a minimum and a maximum.
            "interval_is_min_max": tail_index(plan.replicates, plan.interval) == 0,
            "quality_posterior_sets": [set_id for set_id, _sha in plan.posterior_files],
            "not_covered": list(NOT_COVERED)}


# --- report text (spec §10) ---------------------------------------------------

#: Printed in every report that shows a range, verbatim (spec §8), one string
#: per source line without the leading "> " -- the same convention as
#: `simulate.REPORT_CAVEAT`. Pinned by tests/eval/test_uncertainty_report.py.
UNCERTAINTY_CAVEAT = (
    "**Ranges show sampling variability only.** Each range is a percentile interval from\n"
    "resampling the recorded rows with replacement, within each application (applications with\n"
    "fewer than `--min-rows` rows are resampled together for the totals), under this replay\n"
    "model. It does not include replay model error (first-decision replay, frozen signals,\n"
    "predicted overflow), the error of the admission estimate for rows with no backend token\n"
    "count, inputs that were not recorded, or future traffic shift. Replay gives each endpoint\n"
    "one latency, so a latency range reflects only which endpoints the resampled rows used. A\n"
    "narrow range on a biased replay is still biased."
)

#: Why a zero count is not "no risk" (spec §7.2). `{}` fields: n, level, bound, one_in.
ZERO_COUNT_NOTE = (
    "newly_rejected is 0 in all {n} rows. That is not zero risk: at the {level} level these "
    "rows are consistent with a replayed newly-rejected rate of up to {bound} (about 1 "
    "request in {one_in}), if the rows are independent draws from the same traffic. The "
    "bound is one-sided, and it is a bound of the rate under this replay, not of the live "
    "rate. Correlated rows, such as the calls of one agent loop, make the true bound larger."
)

#: Under every table that prints a count as `point [lo, hi]` (spec §7.2).
ZERO_RANGE_NOTE = (
    "A count that is the same in every resample shows one value as its range (`[0, 0]` for a "
    "count of 0) at any sample size; that is not certainty, and a count of 0 is not zero risk."
)

#: Under a bucket's table when a share other than `newly_rejected_share` (which has
#: `ZERO_COUNT_NOTE`) is exactly 0.
ZERO_SHARE_NOTE = (
    "A share of exactly 0 shows `0 to 0` at any sample size; that is not zero risk: "
    "`zero_bound` in the JSON is the one-sided upper limit these rows are consistent with if "
    "they are independent draws, and it says nothing about a share a policy fixes by "
    "construction."
)

#: How many insufficient-data applications a report names.
SMALL_APPS_SHOWN = 10

#: Under a bucket's table when a share in it is exactly 1 (spec §7.2).
SATURATED_SHARE_NOTE = (
    "A share of exactly 1 shows `1 to 1` at any sample size; that is not certainty: "
    "`one_bound` in the JSON is the one-sided lower limit these rows are consistent with if "
    "they are independent draws, and it says nothing about a share a policy fixes by "
    "construction."
)

#: Under a table whose cells are `point [lo, hi]`, when a cell is marked (spec §7.3).
OUTSIDE_FOOTNOTE = (
    "`*` the point estimate is outside its own range. A percentile interval does not "
    "guarantee otherwise; nothing was widened."
)

# (label, path into a bucket) for the range table. The figures it shares with
# `simulate._metrics_table` (cost, latency, quality, on-prem share) are in
# that table's order; the three counts and their shares, which
# `_metrics_table` prints on its first line or not at all, sit between the
# costs and the latencies.
_FIGURE_ROWS = tuple(
    [(f"cost_usd {k}", ("cost_usd", k)) for k in ("current", "proposed", "delta")]
    + [(f"cost_usd (both routed) {k}", ("cost_usd_both_routed", k))
       for k in ("current", "proposed", "delta")]
    + [(name, (name,)) for count in _COUNTS for name in (count, f"{count}_share")]
    + [(f"latency_ms {p} {k}", ("latency_ms", p, k))
       for p in ("p50", "p95") for k in ("current", "proposed", "delta")]
    + [(f"quality_mean {k}", ("quality_mean", k)) for k in ("current", "proposed", "delta")]
    + [(f"onprem_share {k}", ("onprem_share", k)) for k in ARMS])

_PER_DAY_ROWS = (
    ("cost_usd/day current", ("cost_usd", "current")),
    ("cost_usd/day proposed", ("cost_usd", "proposed")),
    ("cost_usd/day delta", ("cost_usd", "delta")),
    ("cost_usd/day (both routed) delta", ("cost_usd_both_routed", "delta")),
)


def level_text(level: float) -> str:
    """`0.9` as `90%`."""
    return f"{level * 100:g}%"


def caveat_lines() -> list[str]:
    return ["> " + line for line in UNCERTAINTY_CAVEAT.split("\n")]


def method_line(block: dict) -> str:
    """One sentence saying how the ranges were made, from the block's head."""
    return (f"{level_text(block['interval'])} percentile intervals from {block['replicates']} "
            "bootstrap resamples of the simulated rows, drawn with replacement within each "
            f"application (applications with fewer than {block['min_rows']} rows are "
            f"resampled together for the totals) (seed {block['seed']}). Both arms, and every "
            "scenario or relaxation, use the same resampled rows. A bucket with fewer than "
            f"{block['min_rows']} rows gets no range.")


def strata_line(strata: dict, min_rows: int) -> str:
    """The `totals_strata` disclosure as one sentence pair (spec §4.2)."""
    return (f"Totals strata: {strata['own']} application(s) resampled on their own and "
            f"{strata['pooled_apps']} with fewer than {min_rows} rows resampled together "
            f"({strata['pooled_rows']} rows); the smallest stratum has {strata['smallest']} "
            "rows. Resampling within strata leaves the totals about "
            f"{_fmt(strata['variance_factor'])} of their variance (analytic, equal variance "
            "assumed, not measured); ranges are not corrected for it.")


def min_max_line(block: dict) -> str | None:
    """What to say when the block's `interval_is_min_max` is set, else None."""
    if not block["interval_is_min_max"]:
        return None
    level = level_text(block["interval"])
    return (f"With {block['replicates']} resamples each range is the smallest and the largest "
            f"resample value, not a {level} interval: a {level} interval needs at least "
            f"{min_replicates(block['interval'])} resamples.")


def quality_line(coverage: dict) -> str:
    """How much of the quality range is label uncertainty (spec §6)."""
    cur, prop = coverage["current"], coverage["proposed"]
    text = (f"Quality uncertainty covers {cur['posterior']} of {cur['routed']} routed rows in "
            f"the current arm and {prop['posterior']} of {prop['routed']} in the proposed arm; "
            "the rest use a point prior.")
    missing = max(cur["calibrated"] - cur["posterior"], prop["calibrated"] - prop["posterior"])
    if missing:
        text += (f" Up to {missing} row(s) per arm have a calibrated quality with no posterior "
                 "loaded: pass the file that set was applied from with --quality-posteriors.")
    return text


def insufficient_text(bucket: dict) -> str:
    return f"insufficient data (n = {bucket['n']})"


def token_estimate_line(estimated: int, n: int) -> str:
    """How many of a bucket's rows the `admission_estimate_error` exclusion
    is about, printed beside the caveat that names it."""
    return (f"{estimated} of {n} simulated rows have no backend token count "
            "(`estimated_token_rows`): replay sizes and prices them from RouteForge's own "
            "estimate, the same in every resample.")


def range_text(node: dict) -> str:
    """A leaf's range for a table cell: `lo to hi`, with what is unusual
    about it said in words."""
    if node.get("insufficient_data"):
        return f"insufficient data (n = {node['n']} routed)"
    if node["lo"] is None:
        return f"n/a (undefined in {node.get('undefined_replicates', 0)} resamples)"
    text = f"{_fmt(node['lo'])} to {_fmt(node['hi'])}"
    if node.get("point_outside"):
        text += " (point outside range)"
    return text


def with_range(text: str, node: dict | None) -> str:
    """`text [lo, hi]` for a cell of a table that already shows the point;
    `text` unchanged when there is no leaf for it. A point outside its own
    range is marked `*` (`OUTSIDE_FOOTNOTE` explains the mark)."""
    if node is None:
        return text
    if node.get("insufficient_data"):
        return f"{text} [insufficient data, n = {node['n']} routed]"
    if node["lo"] is None:
        return f"{text} [n/a]"
    mark = "*" if node.get("point_outside") else ""
    return f"{text} [{_fmt(node['lo'])}, {_fmt(node['hi'])}]{mark}"


def _dig(bucket: dict, path: tuple[str, ...]) -> dict:
    node = bucket
    for part in path:
        node = node[part]
    return node


def _table(bucket: dict, rows: tuple, level: float) -> list[str]:
    lines = [f"| figure | point | {level_text(level)} range |", "|---|---|---|"]
    for label, path in rows:
        node = _dig(bucket, path)
        lines.append(f"| {label} | {_fmt(node['point'])} | {range_text(node)} |")
    return lines


def zero_count_note(bucket: dict, level: float) -> str | None:
    """`ZERO_COUNT_NOTE` for a bucket whose `newly_rejected` is 0, else None."""
    if bucket.get("insufficient_data"):
        return None
    bound = bucket["newly_rejected_share"].get("zero_bound")
    if bound is None:
        return None
    return ZERO_COUNT_NOTE.format(n=bucket["n"], level=level_text(level),
                                  bound=f"{bound * 100:.3g}%",
                                  one_in=f"{max(1, round(1 / bound)):,}")


def bucket_lines(bucket: dict, level: float) -> list[str]:
    """One bucket for a report: its range table and, when `newly_rejected`
    is 0, the zero-count note -- or the insufficient-data line alone."""
    if bucket.get("insufficient_data"):
        return [insufficient_text(bucket)]
    lines = _table(bucket, _FIGURE_ROWS, level)
    note = zero_count_note(bucket, level)
    if note:
        lines += ["", note]
    if any("zero_bound" in _dig(bucket, path) for _label, path in _FIGURE_ROWS
           if path != ("newly_rejected_share",)):
        lines += ["", ZERO_SHARE_NOTE]
    if any("one_bound" in _dig(bucket, path) for _label, path in _FIGURE_ROWS):
        lines += ["", SATURATED_SHARE_NOTE]
    return lines


def insufficient_apps_text(by_app: dict) -> str | None:
    """`15 app(s), the first 10: a (n = 2), ...` for the applications of
    `by_app` with insufficient data, or None when there are none. An export
    can hold thousands of small applications: the count and at most ten
    names; the rest are in the JSON."""
    small = [f"{app_id} (n = {bucket['n']})" for app_id, bucket in sorted(by_app.items())
             if bucket.get("insufficient_data")]
    if not small:
        return None
    shown = small[:SMALL_APPS_SHOWN]
    head = (f"{len(small)} app(s), the first {len(shown)}: "
            if len(small) > len(shown) else f"{len(small)} app(s): ")
    return head + ", ".join(shown) + "."


def outside_line(count: int) -> str | None:
    if not count:
        return None
    return (f"{count} figure(s) have a point estimate outside their own range (marked). A "
            "percentile interval does not guarantee otherwise; nothing was widened.")


def render_uncertainty_section(block: dict) -> str:
    """The "Uncertainty ranges" section of a single-proposal `report.md`,
    from `simulation.json`'s `uncertainty` block alone: caveat, method, then
    (when the block has them -- a shadow-prices-only run does not) the
    quality coverage, the totals, the per-day figures and each app."""
    lines: list[str] = ["## Uncertainty ranges", ""]
    lines += caveat_lines()
    lines += ["", method_line(block), ""]
    min_max = min_max_line(block)
    if min_max:
        lines += [min_max, ""]
    if "totals" not in block:
        return "\n".join(lines)
    level = block["interval"]
    totals = block["totals"]
    if not totals.get("insufficient_data"):
        lines += [token_estimate_line(totals["estimated_token_rows"], totals["n"]), ""]
    if block["totals_strata"] is not None:
        lines += [strata_line(block["totals_strata"], block["min_rows"]), ""]
    lines += [quality_line(block["quality_posterior"]), ""]
    outside = outside_line(block["points_outside_interval"])
    if outside:
        lines += [outside, ""]
    lines += [f"### Totals (n = {block['totals']['n']})", ""]
    lines += bucket_lines(block["totals"], level)
    lines.append("")
    if block["per_day"] is not None:
        lines += ["### Per day", ""]
        lines += _table(block["per_day"], _PER_DAY_ROWS, level)
        lines.append("")
    lines += ["### By app", ""]
    for app_id in sorted(block["by_app"]):
        bucket = block["by_app"][app_id]
        if bucket.get("insufficient_data"):
            continue
        lines += [f"#### {app_id} (n = {bucket['n']})", ""]
        lines += bucket_lines(bucket, level)
        lines.append("")
    small = insufficient_apps_text(block["by_app"])
    if small:
        lines += ["Insufficient data: " + small, ""]
    return "\n".join(lines)
