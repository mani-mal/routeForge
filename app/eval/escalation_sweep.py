"""`--escalation-sweep`: a descriptive threshold table (B67 item 5, branch 2;
design §3.7, owner decision 4).

For each swept confidence-escalation threshold `t` -- every other escalation
setting at the deployment's values -- the runner re-scores the baseline
router arms over the same recorded matrix and confidences (no model call)
and hands this module what it found. This module builds
`escalation_sweep.json` / `escalation_sweep.md` from it:

- per router arm: `pass_rate`, `quality_regret`, `cost_regret`,
  `mean_chosen_cost`, `latency_regret`, `escalated_share`, `repeat_calls`,
  `escalation_skipped`, `exhausted_after_paid` and the rule-8
  `floor_violations` (any count is exit 2, as everywhere else);
- spec §9.2's operating point (`catch_rate`, `needless_rate`,
  `escalated_share`, `failing_among_escalated`) on two populations, every
  eligible endpoint's answer and the answers `router_online` served first, on
  `logprob`-sourced answers only, with the `default` (0.9, no logprobs) share
  printed beside it;
- the same operating point by tier of the answering (first-hop) endpoint and
  by the group dimensions, a group of fewer than `min_group_size` answers
  shown as `insufficient_cases` with no rate. Never by endpoint or model.

**It is a table, never a verdict.** No row is marked, no threshold is
recommended, nothing is judged and no exit code depends on it (except the
rule-8 hard check, which applies to every scoring the bench does). Every row
is computed on the same cases, so a threshold read off this table and then
checked on those cases is not a held-out result; the report says so in fixed
text. A verdict comes only from `--candidate`.

Content-free: thresholds, counts, rates, tier names and group labels.
Offline harness code only -- never imported by the serving path.
"""
from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

SCHEMA = "routeforge.escalation-sweep/v1"

#: The grid `--escalation-sweep` uses with no list: the deployment default
#: (0.6) up to 0.8 in steps of 0.05, then 0.82 to 0.98 in steps of 0.02, and
#: 0.99 -- fine where recorded logprob confidences usually sit (the first live
#: run's, at T = 4, spanned 0.83-0.99) and past 0.9, where every `default`
#: answer (no logprobs) starts to escalate.
DEFAULT_GRID = (0.6, 0.65, 0.7, 0.75, 0.8, 0.82, 0.84, 0.86, 0.88, 0.9, 0.92, 0.94,
                0.96, 0.98, 0.99)
#: The most thresholds one sweep may list.
MAX_THRESHOLDS = 201
#: `DEFAULT_CONFIDENCE` in the live backend: what a no-logprob answer reads.
DEFAULT_CONFIDENCE = 0.9

ARM_COLS = ("pass_rate", "quality_regret", "cost_regret", "mean_chosen_cost",
            "latency_regret", "escalated_share", "repeat_calls", "escalation_skipped",
            "exhausted_after_paid", "floor_violations")
OP_COLS = ("n", "catch_rate", "needless_rate", "escalated_share",
           "failing_among_escalated")
INSUFFICIENT = "insufficient_cases"

SWEEP_DESCRIPTIVE = (
    "Descriptive only: this table judges nothing, marks no row and recommends no "
    "threshold. It changes no verdict and no exit code (a rule-8 floor violation is the "
    "one hard failure, as in every bench scoring). A verdict comes only from "
    "--candidate.")
SWEEP_NOT_HELD_OUT = (
    "Every row is computed on the same cases, from one recorded live draw. A threshold "
    "picked from this table and then checked on these cases is not a held-out result: "
    "check it on a different recorded run.")
SWEEP_REPLAYED = (
    "Each row re-scores the deployment's router arms with only the escalation threshold "
    "changed (max_escalations and the temperature are the deployment's), replaying "
    "escalation over the recorded matrix and confidences: each hop's answer is that "
    "endpoint's sweep answer, and no model call is made.")
SWEEP_OPERATING_POINT = (
    "The operating point (catch_rate: failing answers below the threshold; "
    "needless_rate: passing answers below it; escalated_share: all answers below it; "
    "failing_among_escalated: answers below it that failed) is computed on "
    "logprob-sourced answers only: an answer whose provider returned no logprobs reads "
    "0.9, which says nothing about calibration. Its share is printed beside the table.")


class SweepError(ValueError):
    """A bad `--escalation-sweep` list (a usage error, exit 1)."""


def parse_sweep(text: str | None) -> tuple[float, ...]:
    """`--escalation-sweep` -> the sorted, distinct thresholds. `None` or an
    empty string gives `DEFAULT_GRID`. Otherwise `0.4,0.5,0.6` or `A:B:STEP`
    (A, A+STEP, ... up to B inclusive), every value within [0, 1]."""
    if text is None or not text.strip():
        return DEFAULT_GRID
    text = text.strip()
    try:
        if ":" in text:
            parts = text.split(":")
            if len(parts) != 3:
                raise SweepError(f"--escalation-sweep {text!r}: a range is A:B:STEP")
            start, stop, step = (float(p) for p in parts)
            if not all(math.isfinite(v) for v in (start, stop, step)):
                raise SweepError(f"--escalation-sweep {text!r}: not a finite number")
            if not step > 0:
                raise SweepError(f"--escalation-sweep {text!r}: STEP must be > 0")
            if stop < start:
                raise SweepError(f"--escalation-sweep {text!r}: B must be >= A")
            count = int(math.floor((stop - start) / step + 1e-9)) + 1
            if count > MAX_THRESHOLDS:
                raise SweepError(f"--escalation-sweep {text!r}: {count} thresholds; at "
                                 f"most {MAX_THRESHOLDS}")
            values = [round(start + i * step, 10) for i in range(count)]
        else:
            values = [float(item) for item in text.split(",")]
    except SweepError:
        raise
    except ValueError as exc:
        raise SweepError(f"--escalation-sweep {text!r}: not a number list or "
                         f"A:B:STEP range ({exc})") from exc
    bad = [v for v in values if not (math.isfinite(v) and 0.0 <= v <= 1.0)]
    if bad:
        raise SweepError(f"--escalation-sweep {text!r}: {bad[0]!r} is outside [0, 1]")
    if len(values) > MAX_THRESHOLDS:
        raise SweepError(f"--escalation-sweep {text!r}: {len(values)} thresholds; at most "
                         f"{MAX_THRESHOLDS}")
    return tuple(sorted(set(values)))


@dataclass(frozen=True)
class Answer:
    """One answer the operating point counts: its confidence at the sweep's
    temperature, its source, whether it passed, its endpoint's tier and its
    case's group labels."""

    confidence: float
    source: str
    passed: bool
    tier: str
    keys: Mapping[str, str]


def _rate(num: int, den: int) -> float | None:
    return num / den if den else None


def operating_point(answers: Iterable[Answer], threshold: float) -> dict:
    """Spec §9.2's four figures at `threshold` (strict `<`, as the gateway
    compares), over the `logprob` answers of `answers`."""
    pop = [a for a in answers if a.source == "logprob"]
    below = [a for a in pop if a.confidence < threshold]
    failing = [a for a in pop if not a.passed]
    passing = [a for a in pop if a.passed]
    below_fail = sum(1 for a in below if not a.passed)
    below_pass = len(below) - below_fail
    return {"n": len(pop),
            "catch_rate": _rate(below_fail, len(failing)),
            "needless_rate": _rate(below_pass, len(passing)),
            "escalated_share": _rate(len(below), len(pop)),
            "failing_among_escalated": _rate(below_fail, len(below))}


def _grouped(answers: list[Answer], threshold: float, dims: tuple[str, ...],
             min_size: int) -> dict:
    """The operating point by tier and by each group dimension, sorted; a
    group of fewer than `min_size` logprob answers is `insufficient_cases`."""
    out: dict[str, dict] = {}
    for dim in ("tier", *dims):
        by: dict[str, list[Answer]] = {}
        for a in answers:
            label = a.tier if dim == "tier" else str(a.keys.get(dim))
            by.setdefault(label, []).append(a)
        groups: dict[str, dict] = {}
        for label in sorted(by):
            n = sum(1 for a in by[label] if a.source == "logprob")
            groups[label] = ({"n": n, INSUFFICIENT: True} if n < min_size
                             else operating_point(by[label], threshold))
        out[dim] = groups
    return out


def default_share(answers: Iterable[Answer]) -> float | None:
    answers = list(answers)
    return _rate(sum(1 for a in answers if a.source == "default"), len(answers))


def sweep_doc(*, thresholds: tuple[float, ...], points: list[dict],
              eligible: list[Answer], params: Mapping, deployment_threshold: float,
              dims: tuple[str, ...], min_group_size: int, source: str) -> dict:
    """`escalation_sweep.json`. `points[i]` (for `thresholds[i]`) holds the
    runner's `arms` (arm -> figures) and `routed` (router_online's first
    answers, a list of `Answer`). `eligible` is every successful sweep
    answer. `source` names where the rows came from (`live` / `replay`)."""
    flip = next((t for t in thresholds if DEFAULT_CONFIDENCE < t), None)
    n_default = sum(1 for a in eligible if a.source == "default")
    rows = []
    for t, point in zip(thresholds, points, strict=True):
        routed = point["routed"]
        rows.append({
            "threshold": t,
            "arms": point["arms"],
            "operating_point": {"every_eligible": operating_point(eligible, t),
                                "as_routed": operating_point(routed, t)},
            "groups": {"every_eligible": _grouped(eligible, t, dims, min_group_size),
                       "as_routed": _grouped(routed, t, dims, min_group_size)},
            "as_routed_default_confidence_share": default_share(routed),
        })
    return {
        "schema": SCHEMA,
        "descriptive": True,
        "source": source,
        "thresholds_shown": len(thresholds),
        "thresholds_judged": 0,
        "thresholds": list(thresholds),
        "deployment_threshold": deployment_threshold,
        "params": dict(params),
        "answers": {"every_eligible": len(eligible), "default": n_default,
                    "logprob": sum(1 for a in eligible if a.source == "logprob")},
        "default_confidence_share": default_share(eligible),
        # The first swept threshold above 0.9: from it on, every answer with no
        # logprobs (read as 0.9) escalates. None when no swept threshold is.
        "default_flip_threshold": flip if n_default else None,
        "min_group_size": min_group_size,
        "floor_violations": sum(arm["floor_violations"] for row in rows
                                for arm in row["arms"].values()),
        "notes": [SWEEP_DESCRIPTIVE, SWEEP_NOT_HELD_OUT, SWEEP_REPLAYED,
                  SWEEP_OPERATING_POINT],
        "rows": rows,
    }


def _fmt(value) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def render_sweep(doc: dict) -> str:
    """`escalation_sweep.md`: the fixed texts, the arm table, the operating
    point and the by-tier operating point (the other groups are in the JSON)."""
    p = doc["params"]
    share = doc["default_confidence_share"]
    lines = ["# Escalation threshold sweep (descriptive)", ""]
    lines += [f"**{doc['thresholds_shown']} thresholds shown, none judged.**", ""]
    lines += [f"- {text}" for text in doc["notes"]]
    lines += ["",
              f"- **source**: {doc['source']}",
              f"- **max_escalations**: {p['max_escalations']}; **temperature**: "
              f"{_fmt(p['confidence_logprob_temperature'])} (confidences recorded at "
              f"{_fmt(p['recorded_temperature'])})",
              f"- **deployment threshold**: {_fmt(doc['deployment_threshold'])}",
              f"- **answers**: {doc['answers']['every_eligible']} "
              f"(logprob {doc['answers']['logprob']}, default {doc['answers']['default']})",
              f"- **default (0.9, no logprobs) confidence share**: {_fmt(share)}"]
    if doc["default_flip_threshold"] is not None:
        lines.append(f"- every default (0.9) answer escalates from threshold "
                     f"{_fmt(doc['default_flip_threshold'])} on (0.9 < 0.9 is false)")
    lines += [f"- **floor_violations (rule 8, every row and arm)**: "
              f"{doc['floor_violations']}", ""]

    lines += ["## Router arms", "",
              "| threshold | strategy | " + " | ".join(ARM_COLS) + " |",
              "|---|---|" + "---|" * len(ARM_COLS)]
    for row in doc["rows"]:
        for name, arm in row["arms"].items():
            lines.append(f"| {_fmt(row['threshold'])} | {name} | "
                         + " | ".join(_fmt(arm[c]) for c in ARM_COLS) + " |")
    lines.append("")

    lines += ["## Operating point (logprob answers only)", "",
              "| threshold | population | " + " | ".join(OP_COLS) + " |",
              "|---|---|" + "---|" * len(OP_COLS)]
    for row in doc["rows"]:
        for pop, op in row["operating_point"].items():
            lines.append(f"| {_fmt(row['threshold'])} | {pop} | "
                         + " | ".join(_fmt(op[c]) for c in OP_COLS) + " |")
    lines.append("")

    lines += ["## Operating point by tier of the answering endpoint", "",
              "As routed: the tier of `router_online`'s first answer. A group of fewer "
              f"than {doc['min_group_size']} logprob answers shows its count only. The "
              "other group dimensions are in escalation_sweep.json.", "",
              "| threshold | population | tier | " + " | ".join(OP_COLS) + " |",
              "|---|---|---|" + "---|" * len(OP_COLS)]
    for row in doc["rows"]:
        for pop, groups in row["groups"].items():
            for tier, op in groups["tier"].items():
                cells = ([_fmt(op["n"])] + [INSUFFICIENT] * (len(OP_COLS) - 1)
                         if op.get(INSUFFICIENT) else [_fmt(op[c]) for c in OP_COLS])
                lines.append(f"| {_fmt(row['threshold'])} | {pop} | {tier} | "
                             + " | ".join(cells) + " |")
    lines.append("")
    return "\n".join(lines)
