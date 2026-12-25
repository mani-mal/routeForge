"""The reasoning-effort A/B report (B81 step 2a, design §9.2).

Reads a `routing_outcomes` NDJSON export (`GET /admin/outcomes/export`, via
`app/eval/outcomes.load_export`) and compares the two randomised arms of the
router-chosen reasoning effort: `treatment` (sent the chosen level) and
`control` (sent nothing; the level the router would have chosen is still
recorded as `reasoning_effort_shadow`).

**Only the hashed sample-rate arms are compared.** Under `enforce`,
`reasoning_effort_sample_rate` assigns each eligible request to an arm by a
salted hash of its `request_id` (`app/routing/effort.py::effort_sampled`),
independent of content (design §9.1). The arm is the REQUEST's: it is fixed
before any candidate is known and written on every row of the request, so a
treatment request that failed over to a cloud or undeclared model, failed, or
was served from the semantic cache is compared in its arm, never dropped. A row
with no `reasoning_effort_arm` -- written before step 2a, by an app not under
`enforce`, or by a request with a client level, a hard abstain or no level for
its workload -- is excluded and counted, never compared. Within a group the two arms draw the
same kind of request to the same model over the same period, so the
comparison is causal: the one exception to the "descriptive, not causal"
caveat of `routing-outcomes.md` §11.

**Groups are pre-treatment strata only: `(application_id, workload)`.** Both
are fixed before the arm is assigned. The served model (`chosen`) is NOT a
stratum: it is set after assignment, and a treatment row that escalated,
went effort-first or failed over to another model would otherwise leave its
group and take its loss with it. The router's first model choice does not
depend on the feature (B81 step 2a Task 3), and the arm is a hash of the
request id, so the model mix is balanced across arms by construction. The
per-served-model breakdown and the distribution of shadow levels are shown
as descriptive OUTCOMES, never as strata and never with a verdict. Arms are
never compared across groups.

**Quality is never blended.** Each signal is its own figure with its own
counts and its own verdict:

- `feedback`: the mean numeric `quality` feedback score (lower is worse);
- `verify_passed`: the step-9 pass rate where verification ran (lower is worse);
- `escalation`: the share of served rows whose `route_reason` is `escalation`
  (higher is worse);
- `length_rate`: the share of served rows that stopped on
  `finish_reason = length` (higher is worse);
- `empty_reply_rate`: the share of served rows with no text and no tool call
  (higher is worse).

**Verdicts** use the B67 machinery in `app/eval/version_check.py`. For each
metric, the two arms are resampled independently (`resamples` bootstrap
replicates, `uncertainty.draw_indices`) and each replicate's worsening --
treatment minus control in the direction that is worse -- is recorded. The
group's judged metrics are one family for `holm_regressions`, at tolerance
0.0 and the one-sided level `(1 - interval) / 2`. A metric Holm keeps is
`loss_detected`; a judged metric it does not keep is `no_loss_detected`. That
is not evidence of no loss -- it is the absence of detected loss at this
sample size. A metric with fewer than `min_per_arm` rows in either arm is
`insufficient_data` and is not judged; its counts are shown. A group with
fewer than `min_per_arm` rows in either arm has every verdict
`insufficient_data` and its saving withheld.

**Cost and latency** per arm, over served (`ok`) rows: mean `cost_usd`,
`completion_tokens` and `reasoning_tokens`, nearest-rank p50/p95
`latency_ms`. The **projected monthly saving** is an ESTIMATE, labelled as
one: `(control mean - treatment mean) x` the group's served (`ok`) requests
per 30 days over the GROUP's own span (its first to last row). It is withheld,
with the reason stated, when the group has fewer than two timestamps or a
span under one day. A saving is only ever printed next to its group's
quality verdicts.

**Multiplicity.** Holm's family is the five metrics within ONE group. There
is no correction across groups; the report states how many groups there
are.

**`answer_confidence`** is descriptive only: logprob-sourced rows alone (a
`default` figure is a stand-in, not a measurement), never a verdict.

Pure and file-based: no DB, no serving import (`tests/eval/test_isolation.py`).
Every float is rounded to 6 dp and every dict written with sorted keys, so a
re-run over the same export is byte-identical.
"""
from __future__ import annotations

from collections import defaultdict
from datetime import datetime

from app.eval.outcomes import (UNCHOSEN, UNTAGGED_WORKLOAD, _fmt, _label, _mean,
                               _nearest_rank, _round6)
from app.eval.uncertainty import draw_indices, interval_of
from app.eval.version_check import holm_regressions

SCHEMA = "routeforge.effort-report/v1"
ARMS = ("treatment", "control")
VERDICTS = ("no_loss_detected", "loss_detected", "insufficient_data")
TOLERANCE = 0.0
DAYS_PER_MONTH = 30.0
MIN_SPAN_DAYS = 1.0
FEEDBACK_SCORE = "quality"

#: metric -> True when a LOWER value is worse.
QUALITY_METRICS: dict[str, bool] = {
    "feedback": True,
    "verify_passed": True,
    "escalation": False,
    "length_rate": False,
    "empty_reply_rate": False,
}

CAVEAT = (
    "**Treatment vs control, randomised arms only.** Each eligible request was assigned to an\n"
    "arm by a hash of its request id, independent of its content, so within one group the\n"
    "comparison is causal. Rows with no arm are excluded and counted. Quality signals are\n"
    "judged one at a time and never combined; `no_loss_detected` means no loss was detected\n"
    "at this sample size, not that there is none. The projected saving is an estimate."
)


# --- per-row values --------------------------------------------------------------

def _num(v: object) -> float | None:
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def _served(r: dict) -> bool:
    return r.get("status") == "ok"


def _feedback_value(r: dict) -> float | None:
    vals = [float(fb["value"]) for fb in r.get("feedback") or []
            if fb.get("score_name") == FEEDBACK_SCORE and _num(fb.get("value")) is not None]
    return sum(vals) / len(vals) if vals else None


def _metric_value(metric: str, r: dict) -> float | None:
    """One row's value for `metric`, or None when the row does not count
    towards it (e.g. step 9 did not run, or the row was not served)."""
    if metric == "feedback":
        return _feedback_value(r)
    if metric == "verify_passed":
        if r.get("verify_performed") is not True:
            return None
        return 1.0 if r.get("verify_passed") is True else 0.0
    if not _served(r):
        return None
    if metric == "escalation":
        return 1.0 if r.get("route_reason") == "escalation" else 0.0
    if metric == "length_rate":
        if r.get("finish_reason") is None:
            return None
        return 1.0 if r.get("finish_reason") == "length" else 0.0
    if metric == "empty_reply_rate":
        if r.get("reply_has_text") is None:
            return None
        empty = r.get("reply_has_text") is False and not (r.get("reply_tool_calls") or 0)
        return 1.0 if empty else 0.0
    raise KeyError(metric)


def _parse_ts(v: object) -> datetime | None:
    if not isinstance(v, str):
        return None
    try:
        return datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None


# --- one arm ---------------------------------------------------------------------

def _arm_figures(rows: list[dict]) -> dict:
    ok = [r for r in rows if _served(r)]
    lat = sorted(v for v in (_num(r.get("latency_ms")) for r in ok) if v is not None)
    reasoning = [v for v in (_num(r.get("reasoning_tokens")) for r in ok) if v is not None]
    return {
        "n": len(rows),
        "served": len(ok),
        "cost_mean_usd": _mean([v for v in (_num(r.get("cost_usd")) for r in ok)
                                if v is not None]),
        "completion_tokens_mean": _mean([v for v in (_num(r.get("completion_tokens"))
                                                     for r in ok) if v is not None]),
        "reasoning_tokens_mean": _mean(reasoning),
        "reasoning_tokens_n": len(reasoning),
        "latency_p50_ms": _nearest_rank(lat, 50),
        "latency_p95_ms": _nearest_rank(lat, 95),
    }


def _confidence(arms: dict[str, list[dict]]) -> dict:
    out: dict = {"descriptive": True, "source": "logprob",
                 "excluded_not_logprob": {}}
    for arm in ARMS:
        vals, excluded = [], 0
        for r in arms[arm]:
            v = _num(r.get("answer_confidence"))
            if v is None:
                continue
            if r.get("answer_confidence_source") == "logprob":
                vals.append(v)
            else:
                excluded += 1
        vals.sort()
        out[arm] = {"n": len(vals), "mean": _mean(vals),
                    "p10": _nearest_rank(vals, 10), "p50": _nearest_rank(vals, 50),
                    "p90": _nearest_rank(vals, 90)}
        out["excluded_not_logprob"][arm] = excluded
    return out


# --- one group -------------------------------------------------------------------

def _worse(metric: str, treatment: float | None, control: float | None) -> float | None:
    if treatment is None or control is None:
        return None
    return control - treatment if QUALITY_METRICS[metric] else treatment - control


def _span_days(rows: list[dict]) -> tuple[float | None, int]:
    stamps = sorted(t for t in (_parse_ts(r.get("ts")) for r in rows) if t is not None)
    if len(stamps) < 2:
        return None, len(stamps)
    return (stamps[-1] - stamps[0]).total_seconds() / 86400.0, len(stamps)


def _saving(arms: dict[str, list[dict]], figures: dict) -> dict | None:
    t_cost = figures["treatment"]["cost_mean_usd"]
    c_cost = figures["control"]["cost_mean_usd"]
    if t_cost is None or c_cost is None:
        return None
    rows = arms["treatment"] + arms["control"]
    span, n_stamps = _span_days(rows)
    served = sum(1 for r in rows if _served(r))
    out = {"estimate": True, "per_request_usd": c_cost - t_cost, "span_days": span,
           "served_requests": served, "monthly_requests": None,
           "projected_monthly_usd": None, "projection_withheld": None}
    if n_stamps < 2:
        out["projection_withheld"] = (f"fewer than 2 timestamps in the group "
                                      f"({n_stamps})")
    elif span < MIN_SPAN_DAYS:
        out["projection_withheld"] = (f"the group spans {span:.3g} day(s), under "
                                      f"{MIN_SPAN_DAYS:g} day")
    else:
        monthly = served / span * DAYS_PER_MONTH
        out["monthly_requests"] = monthly
        out["projected_monthly_usd"] = out["per_request_usd"] * monthly
    return out


def _outcomes(arms: dict[str, list[dict]]) -> dict:
    """Descriptive only: where each arm's rows were served, and the shadow
    level the router chose. Outcomes of the treatment, not strata; no verdict."""
    models: dict[str, dict[str, dict]] = defaultdict(dict)
    levels: dict[str, dict[str, int]] = {arm: {} for arm in ARMS}
    for arm in ARMS:
        by_model: dict[str, list[dict]] = defaultdict(list)
        for r in arms[arm]:
            by_model[_label(r.get("chosen"), UNCHOSEN)].append(r)
            lv = _label(r.get("reasoning_effort_shadow"), "(none)")
            levels[arm][lv] = levels[arm].get(lv, 0) + 1
        for model, rows in by_model.items():
            ok = [r for r in rows if _served(r)]
            models[model][arm] = {
                "n": len(rows),
                "cost_mean_usd": _mean([v for v in (_num(r.get("cost_usd")) for r in ok)
                                        if v is not None])}
    return {"descriptive": True, "label": "outcome, not a stratum",
            "by_served_model": {m: {arm: v.get(arm, {"n": 0, "cost_mean_usd": None})
                                    for arm in ARMS} for m, v in models.items()},
            "shadow_levels": levels}


def _group(scope: str, arms: dict[str, list[dict]], *, min_per_arm: int, interval: float,
           resamples: int, seed: int) -> dict:
    figures = {arm: _arm_figures(arms[arm]) for arm in ARMS}
    sufficient = all(len(arms[arm]) >= min_per_arm for arm in ARMS)
    columns = {m: {arm: [_metric_value(m, r) for r in arms[arm]] for arm in ARMS}
               for m in QUALITY_METRICS}
    quality: dict[str, dict] = {}
    samples: dict[tuple[str, str], list[float] | None] = {}
    for metric, cols in columns.items():
        support = {arm: sum(1 for v in cols[arm] if v is not None) for arm in ARMS}
        point = {arm: _mean([v for v in cols[arm] if v is not None]) for arm in ARMS}
        fig = {**point, "support": support, "worsening": None, "lo": None, "hi": None,
               "lower_is_worse": QUALITY_METRICS[metric], "verdict": "insufficient_data"}
        if sufficient and min(support.values()) >= min_per_arm:
            values: list[float] | None = []
            for b in range(resamples):
                means = {}
                for arm in ARMS:
                    col = cols[arm]
                    idx = draw_indices(seed, b, f"{scope}|{arm}", len(col))
                    means[arm] = _mean([col[i] for i in idx if col[i] is not None])
                w = _worse(metric, means["treatment"], means["control"])
                if w is None:
                    values = None
                    break
                values.append(w)
            fig["worsening"] = _worse(metric, point["treatment"], point["control"])
            if values:
                fig["lo"], fig["hi"] = interval_of(values, interval)
            samples[(scope, metric)] = values
            fig["verdict"] = "no_loss_detected"   # settled below by Holm
        quality[metric] = fig
    kept = (holm_regressions(samples, {k: TOLERANCE for k in samples}, interval=interval)
            if samples else set())
    for (_scope, metric) in kept:
        quality[metric]["verdict"] = "loss_detected"
    for (_scope, metric), values in samples.items():
        if not values:   # judged, but no range: counted in the family, never a call
            quality[metric]["verdict"] = "insufficient_data"

    return {"arms": figures, "sufficient": sufficient, "quality": quality,
            "holm": {"family": len(samples), "tolerance": TOLERANCE,
                     "one_sided_level": (1.0 - interval) / 2.0},
            "saving": _saving(arms, figures) if sufficient else None,
            "answer_confidence": _confidence(arms), "outcomes": _outcomes(arms)}


def summarize_effort(records: list[dict], *, min_per_arm: int = 30,
                     interval: float = 0.95, resamples: int = 2000,
                     seed: int = 0) -> dict:
    """The deterministic `summary.json` document (module docstring)."""
    if min_per_arm < 1:
        raise ValueError(f"min_per_arm must be >= 1; got {min_per_arm!r}")
    if not 0.0 < interval < 1.0:
        raise ValueError(f"interval must be in (0, 1); got {interval!r}")
    if resamples < 1:
        raise ValueError(f"resamples must be >= 1; got {resamples!r}")
    armed = [r for r in records if r.get("reasoning_effort_arm") in ARMS]
    by_key: dict[tuple, dict[str, list[dict]]] = defaultdict(lambda: {a: [] for a in ARMS})
    for r in sorted(armed, key=lambda r: str(r.get("request_id"))):
        # Pre-treatment properties only (module docstring): never `chosen`.
        key = (_label(r.get("application_id"), "(unknown)"),
               _label(r.get("workload"), UNTAGGED_WORKLOAD))
        by_key[key][r["reasoning_effort_arm"]].append(r)
    groups, warnings = [], []
    for key in sorted(by_key):
        app, workload = key
        scope = "|".join(key)
        g = _group(scope, by_key[key], min_per_arm=min_per_arm, interval=interval,
                   resamples=resamples, seed=seed)
        if not g["sufficient"]:
            warnings.append(
                f"{app} / {workload}: too few rows per arm "
                f"(treatment n = {g['arms']['treatment']['n']}, control n = "
                f"{g['arms']['control']['n']}; need {min_per_arm} per arm) -- every "
                "verdict is insufficient_data and the saving is withheld")
        groups.append({"application_id": app, "workload": workload, **g})
    if not armed:
        warnings.append("no row carries a reasoning_effort_arm: nothing to compare "
                        "(is any app on enforce with a sample rate below 1.0?)")
    excluded = len(records) - len(armed)
    summary = {
        "schema": SCHEMA,
        "n_records": len(records),
        "n_armed": len(armed),
        "excluded": {"no_arm": excluded} if excluded else {},
        "n_groups": len(groups),
        "plan": {"min_per_arm": min_per_arm, "interval": interval,
                 "resamples": resamples, "seed": seed, "tolerance": TOLERANCE,
                 "correction": "holm", "feedback_score": FEEDBACK_SCORE,
                 "days_per_month": DAYS_PER_MONTH, "min_span_days": MIN_SPAN_DAYS,
                 "holm_family": "the quality metrics within one group",
                 "across_groups": "no correction"},
        "groups": groups,
        "warnings": warnings,
    }
    return _round6(summary)


# --- render ----------------------------------------------------------------------

def _money(v: float | None) -> str:
    return "n/a" if v is None else f"${v:.6g}"


def _group_lines(g: dict, min_per_arm: int) -> list[str]:
    t, c = g["arms"]["treatment"], g["arms"]["control"]
    lines = [f"## {g['application_id']} / {g['workload']}", "",
             f"treatment n = {t['n']}, control n = {c['n']}", "",
             "| arm | n | served | cost/request | completion tokens | reasoning tokens "
             "| p50 ms | p95 ms |", "|---|---|---|---|---|---|---|---|"]
    for arm, f in (("treatment", t), ("control", c)):
        lines.append(f"| {arm} | {f['n']} | {f['served']} | {_money(f['cost_mean_usd'])} | "
                     f"{_fmt(f['completion_tokens_mean'])} | "
                     f"{_fmt(f['reasoning_tokens_mean'])} | {_fmt(f['latency_p50_ms'])} | "
                     f"{_fmt(f['latency_p95_ms'])} |")
    lines.append("")
    s = g["saving"]
    if s is None:
        lines.append(f"Saving withheld: need {min_per_arm} rows per arm (treatment n = "
                     f"{t['n']}, control n = {c['n']}).")
    elif s["projected_monthly_usd"] is None:
        lines.append(f"Projected monthly saving (estimate): projection withheld -- "
                     f"{s['projection_withheld']}; {_money(s['per_request_usd'])}/request "
                     "over served rows, next to its quality verdicts:")
    else:
        lines.append(f"Projected monthly saving (estimate): "
                     f"{_money(s['projected_monthly_usd'])} "
                     f"({_money(s['per_request_usd'])}/request x "
                     f"{_fmt(s['monthly_requests'])} served requests/month over the "
                     f"group's {_fmt(s['span_days'])}-day span), next to its quality "
                     "verdicts:")
    lines += ["", "| metric | treatment | control | worsening | range | support (t / c) "
              "| verdict |", "|---|---|---|---|---|---|---|"]
    for metric, q in g["quality"].items():
        rng = "n/a" if q["lo"] is None else f"[{_fmt(q['lo'])}, {_fmt(q['hi'])}]"
        lines.append(f"| {metric} | {_fmt(q['treatment'])} | {_fmt(q['control'])} | "
                     f"{_fmt(q['worsening'])} | {rng} | {q['support']['treatment']} / "
                     f"{q['support']['control']} | {q['verdict']} |")
    lines.append("")
    conf = g["answer_confidence"]
    ct, cc = conf["treatment"], conf["control"]
    lines += [f"answer_confidence (descriptive, logprob-sourced only, not a verdict): "
              f"treatment mean {_fmt(ct['mean'])} p50 {_fmt(ct['p50'])} (n = {ct['n']}); "
              f"control mean {_fmt(cc['mean'])} p50 {_fmt(cc['p50'])} (n = {cc['n']}); "
              f"excluded non-logprob rows: treatment "
              f"{conf['excluded_not_logprob']['treatment']}, control "
              f"{conf['excluded_not_logprob']['control']}.", ""]
    out = g["outcomes"]
    lines += ["Served model and shadow level (descriptive: outcome, not a stratum; no "
              "verdict):", "",
              "| served model | treatment n | control n | treatment cost/request "
              "| control cost/request |", "|---|---|---|---|---|"]
    for model in sorted(out["by_served_model"]):
        m = out["by_served_model"][model]
        lines.append(f"| {model} | {m['treatment']['n']} | {m['control']['n']} | "
                     f"{_money(m['treatment']['cost_mean_usd'])} | "
                     f"{_money(m['control']['cost_mean_usd'])} |")
    for arm in ARMS:
        dist = ", ".join(f"{lv} {n}" for lv, n in sorted(out["shadow_levels"][arm].items()))
        lines.append("")
        lines.append(f"Shadow level, {arm}: {dist or 'none'}.")
    lines.append("")
    return lines


def render_effort_report(summary: dict) -> str:
    """The `report.md` document: caveat first, then the counts, the
    warnings, and one section per group."""
    plan = summary["plan"]
    lines = ["> " + line for line in CAVEAT.split("\n")]
    lines += ["", "# Reasoning effort: treatment vs control", "",
              f"{summary['n_armed']} armed row(s) of {summary['n_records']}.", ""]
    no_arm = summary["excluded"].get("no_arm", 0)
    if no_arm:
        lines += [f"Excluded: {no_arm} row(s) with no reasoning_effort_arm (written before "
                  "step 2a, not under enforce, or abstained before the sample split).", ""]
    lines += [f"Verdicts: bootstrap ({plan['resamples']} resamples per arm, seed "
              f"{plan['seed']}), worsening tolerance {_fmt(plan['tolerance'])}, Holm's "
              f"step-down over each group's judged metrics at one-sided level "
              f"{_fmt((1 - plan['interval']) / 2)}; a metric needs {plan['min_per_arm']} "
              "rows per arm to be judged. The Holm family is the "
              f"{len(QUALITY_METRICS)} quality metrics within one group, with no correction "
              f"across the {summary['n_groups']} group(s).", ""]
    for w in summary["warnings"]:
        lines += [f"> **Warning:** {w}", ""]
    for g in summary["groups"]:
        lines += _group_lines(g, plan["min_per_arm"])
    return "\n".join(lines) + "\n"
