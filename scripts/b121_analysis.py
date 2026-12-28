"""B121 Switchyard vs cheap-only -- analysis (protocol: docs/research/switchyard-vs-cheap-protocol.md).

Offline only: reads files, calls nothing. Adapted from `scripts/b109_pilot_analysis.py`
(three arms, B109's four gates replaced by B121's two). Reuses `app/eval`:
`outcomes.load_export` (the NDJSON loader), `uncertainty.interval_of` (percentile
interval), `roster_advice.wilson` (Wilson 95%), and `switch_cost` (sequence grouping,
switch prefix, price book, and the `--switch-cost` report as a cross-check, §5.3).

    uv run python scripts/b121_analysis.py --mode trial \\
        --devfoundry trial-export.csv --outcomes outcomes.ndjson --out results/trial
    uv run python scripts/b121_analysis.py --mode full \\
        --devfoundry run-export.csv --outcomes outcomes.ndjson \\
        --config-snapshot snapshot.json [--advisor-latency advisor_latency.csv] --out results/run1

Modes:
  trial  §6.2. Prints ONLY A's success rate, each arm's cost and projected full-run cost,
         projected lab time, and every stop rule. D's and B's verdicts are dropped at load
         and never computed (sealed). Exit 3 if any stop rule fires.
  full   §7. Verdict (gates 1 and 2 on recorded cost), validity rules, sensitivity views
         (§5e gateway-infra as failure, warm prefix, cold on switch), secondary measures (§4)
         and the §5g cross-traffic summary. Writes report.json and report.md.

Exit codes: 0 ok; 1 input or schema error; 2 isolation column missing (refused unless
--allow-missing-isolation); 3 a trial stop rule fired; 4 full mode found a constraint
violation (§7.3: the study stops).

Deterministic: the bootstrap seed is the export's plan seed unless --seed is given; no
clock is read; JSON keys are sorted.
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import random
import re
import statistics
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import yaml  # noqa: E402

from app.eval.outcomes import _round6, load_export  # noqa: E402
from app.eval.roster_advice import wilson  # noqa: E402
from app.eval.switch_cost import (  # noqa: E402
    group_sequences, prefix_for, price_book, switch_cost_report)
from app.eval.uncertainty import interval_of  # noqa: E402

# =====================================================================================
# INPUT SCHEMA -- DevFoundry attempt export (one row per spec x arm x run label).
#
# Names follow the coordinator's note on DevFoundry's fixed export schema (2026-12-28)
# and B109's `devfoundry.b109.results/1` export. Accepted file forms: CSV, JSON
# (`{"rows": [...]}` or a list) or NDJSON. `attempt_ids` is a `;`-joined string (CSV) or
# a list; each id is a `routing_outcomes.session`. `validate_rows` fails loudly on a
# missing required column.
# =====================================================================================
REQUIRED_COLUMNS = (
    "spec_id",              # frozen spec id
    "arm",                  # A | D | B
    "attempt_ids",          # ';'-joined attempt ids == routing_outcomes.session
    "attempt1_id",          # the scored attempt; must be one of attempt_ids
    "validation_attempt1",  # "passed" | anything else
    "scripted_check",       # "passed" | anything else (hidden tests + check.py)
    "failure_class",        # none | agent | infra   (B109 §5a, with the §6.7 amendment)
    "failure_class_platform",  # none | agent | infra, platform view (§5e sensitivity)
    "started_at", "ended_at",  # ISO-8601 per attempt (§5g, lab time)
    "run_label",            # b121-trial | b121-run1 (others, e.g. calibration, ignored)
    "seed",                 # the plan seed, int(main_sha[:8], 16)
    "plan_sha256",          # sha256 of the frozen plan; one value across analysed rows
    "study",                # "b121"
)
OPTIONAL_COLUMNS = {
    "failure_category": "",   # §5a categories (agent_error, timeout, worker_lost, ...)
    "failure_reason": "",
    "failure_evidence": "",
    "final_state": "",
    "kind": "(unknown)",      # workload: issue-resolver | ci-repair
    "scripted_check_manual": "false",
    "diagnosis_attempt_ids": "",  # ci-repair step ids, joined like attempt_ids
    "repair_attempt_ids": "",
}
ISOLATION_COLUMN = "scripted_check_isolation"  # §9 item 3a (DevFoundry F-1230)
ISOLATED_VALUES = frozenset({"bwrap"})          # the only value accepted as full isolation
NOT_ISOLATED_STAMP = "NOT ISOLATED, not valid for a verdict"
# =====================================================================================

STUDY = "b121"
TRIAL_LABEL = "b121-trial"
RUN_LABEL = "b121-run1"
ARMS = ("A", "D", "B")
APP = {"A": "b121-a-cheap", "D": "b121-d-switchyard", "B": "b121-b-capable"}
CHEAP_MODELS = frozenset({"qwen38-cheap-b109", "qwen38-cheap-b121"})  # §2.1: either id
CAPABLE_MODELS = frozenset({"glm-5.3-flash"})
ARM_MODELS = {"A": CHEAP_MODELS, "B": CAPABLE_MODELS, "D": CHEAP_MODELS | CAPABLE_MODELS}
LAB_TIERS = {**{m: "cheap" for m in CHEAP_MODELS}, **{m: "mid" for m in CAPABLE_MODELS}}
TIER_RANK = {"cheap": 0, "mid": 1, "frontier": 2}
BEST_ONPREM = "mid"  # the lab's best on-prem tier; a frontier floor clamps here (rule 8)

# §4 gates and §7.3 validity (pre-registered; never tuned on data).
B_REPLICATES = 20_000
GATE1_MIN_DIFF = 0.10
VALUE_PER_SUCCESS_USD = 20.0
CI_LEVEL = 0.90
A_RATE_BAND = (0.45, 0.75)
MAX_EXCLUDED_SHARE = 0.10
MAX_D_ADVISOR_FALLBACK_SHARE = 0.05
# §5.2
CACHED_INPUT_RATIO = 0.10
# §6.2 trial stop rules and §2.4 caps
N_SPECS = 100
TOTAL_BUDGET_USD = 500.0
ARM_CAP_USD = {"A": 40.0, "D": 120.0, "B": 320.0}
MAX_LAB_HOURS = 30.0
# §5g
BIG_PROMPT = 50_000

# §5a failure-class mapping (DevFoundry dc8d70e + 7dd4d73 + c23c7f4), first match wins.
INFRA_STATE_REASONS = ("worker_lost", "lease_expired", "stale", "worker_error", "tree_not_verified")
INFRA_CATEGORIES = frozenset({"provider_unavailable", "capacity", "infrastructure", "environment",
                              "source_authorization"})
AGENT_CATEGORIES = frozenset({"agent_error", "validation_failure", "timeout", "budget_exhausted",
                              "no_change", "output_truncated"})
NONE_STATES = frozenset({"completed", "awaiting_review"})
HTTP_INFRA = re.compile(r"\b(5\d\d|429)\b")
# §6.7 amendment: a lifetime-cap 429 (`insufficient_quota`) is infra and drops the spec.
CREDENTIAL_CAP = re.compile(r"insufficient_quota")
# RouteForge statuses that make a FAILED task infra (§5a mechanical rule; 5xx statuses).
INFRA_STATUSES = frozenset({"backend_failed", "at_capacity"})


class InputError(ValueError):
    pass


class IsolationMissing(InputError):
    pass


# ------------------------------------------------------------------------- loading

def _ts(s) -> datetime:
    t = datetime.fromisoformat(str(s).strip().replace(" ", "T").replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _ids(v) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v if str(x)]
    return [x.strip() for x in str(v or "").split(";") if x.strip()]


def _truthy(v) -> bool:
    return v is True or str(v).strip().lower() in ("true", "t", "1", "yes")


def load_devfoundry(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".csv":
        return list(csv.DictReader(text.splitlines()))
    if path.suffix in (".ndjson", ".jsonl"):
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    obj = json.loads(text)
    return obj["rows"] if isinstance(obj, dict) else obj


def validate_rows(rows: list[dict], *, allow_missing_isolation: bool) -> dict:
    """Check the schema block. Raises InputError on a missing required column, an
    unknown arm, a duplicate (spec, arm, run_label), or attempt1_id outside attempt_ids.
    Returns `{"isolation_column": bool}`."""
    if not rows:
        raise InputError("DevFoundry export has no rows")
    missing = sorted({c for r in rows for c in REQUIRED_COLUMNS if c not in r})
    if missing:
        raise InputError(f"DevFoundry export is missing required column(s): {', '.join(missing)} "
                         "(see the INPUT SCHEMA block in scripts/b121_analysis.py)")
    has_iso = all(ISOLATION_COLUMN in r for r in rows)
    if not has_iso and not allow_missing_isolation:
        raise IsolationMissing(f"column {ISOLATION_COLUMN!r} is missing: scoring is refused (protocol "
                         "§9 item 3a). Pass --allow-missing-isolation to run anyway; the report is "
                         f"then stamped {NOT_ISOLATED_STAMP!r}.")
    seen = set()
    for r in rows:
        if r["arm"] not in ARMS:
            raise InputError(f"unknown arm {r['arm']!r} on spec {r['spec_id']!r}")
        key = (r["spec_id"], r["arm"], r["run_label"])
        if key in seen:
            raise InputError(f"duplicate row for spec x arm x label {key}")
        seen.add(key)
        if r["attempt1_id"] not in _ids(r["attempt_ids"]):
            raise InputError(f"attempt1_id {r['attempt1_id']!r} is not in attempt_ids "
                             f"({r['spec_id']}/{r['arm']})")
        for c, default in OPTIONAL_COLUMNS.items():
            r.setdefault(c, default)
    return {"isolation_column": has_iso}


def select_rows(rows: list[dict], labels: tuple[str, ...]) -> tuple[list[dict], dict]:
    picked = [r for r in rows if r["study"] == STUDY and r["run_label"] in labels]
    ignored = Counter((r["study"], r["run_label"]) for r in rows
                      if not (r["study"] == STUDY and r["run_label"] in labels))
    if not picked:
        raise InputError(f"no rows with study={STUDY!r} and run_label in {list(labels)}")
    for col in ("plan_sha256", "seed"):
        vals = {str(r[col]) for r in picked}
        if len(vals) != 1:
            raise InputError(f"analysed rows disagree on {col}: {sorted(vals)}")
    return picked, {"|".join(k): v for k, v in sorted(ignored.items())}


def sessions_of(r: dict) -> set[str]:
    return set(_ids(r["attempt_ids"])) | set(_ids(r.get("diagnosis_attempt_ids"))) \
        | set(_ids(r.get("repair_attempt_ids")))


def success(r: dict) -> bool:
    return r["validation_attempt1"] == "passed" and r["scripted_check"] == "passed"


def seal(rows: list[dict]) -> None:
    """Trial mode: drop D's and B's verdicts at load (§6.2, §9 item 8). Only `infra` of
    the failure class survives, because exclusion needs it; none/agent would reveal the
    verdict."""
    for r in rows:
        if r["arm"] == "A":
            continue
        for c in ("validation_attempt1", "scripted_check", "scripted_check_manual"):
            r[c] = "sealed"
        for c in ("failure_class", "failure_class_platform"):
            r[c] = "infra" if r[c] == "infra" else "sealed"
        if map_failure_class(r)[0] != "infra":
            r["failure_category"] = r["failure_reason"] = r["failure_evidence"] = "sealed"
            r["final_state"] = "sealed"


# ------------------------------------------------------------------------- §5a classes

def is_budget_no_eligible(o: dict) -> bool:
    """§6.7 amendment / routing-outcomes.md §3.3: a `no_eligible` row whose rejected
    candidates are all budget rejections (non-empty, every `code` null)."""
    rej = o.get("rejected") or []
    return o.get("status") == "no_eligible" and bool(rej) and all(
        isinstance(x, dict) and x.get("code") is None for x in rej)


def map_failure_class(r: dict) -> tuple[str, str]:
    """B109 §5a's fixed mapping from DevFoundry's attempt-1 fields, first match wins.
    Returns `(class, cause)`."""
    cat = str(r.get("failure_category") or "")
    if cat == "sealed":
        return "sealed", "sealed"
    text = " ".join(str(r.get(c) or "") for c in ("failure_reason", "failure_evidence", "final_state"))
    if CREDENTIAL_CAP.search(text) or CREDENTIAL_CAP.search(cat):
        return "infra", "credential_cap_429"
    if cat == "":
        # No category exported: DevFoundry's own class is the output of this mapping.
        fc = str(r.get("failure_class") or "")
        return (fc, "devfoundry_class") if fc in ("none", "agent", "infra") else ("infra", "unmapped")
    if cat == "agent_error" and HTTP_INFRA.search(text):
        return "infra", "agent_error_http_" + HTTP_INFRA.search(text).group(1)
    for s in INFRA_STATE_REASONS:
        if re.search(rf"\b{s}\b", text):
            return "infra", f"state:{s}"
    if "repair_not_offered: diagnosis=" in text:
        return "agent", "repair_not_offered_diagnosis"
    if "repair_not_offered: system=" in text:
        return "infra", "repair_not_offered_system"
    if cat == "policy_denied":
        return ("agent", "guard_refused") if "guard_refused" in text else ("infra", "policy_denied")
    if cat in INFRA_CATEGORIES:
        return "infra", f"category:{cat}"
    if cat in AGENT_CATEGORIES:
        return "agent", f"category:{cat}"
    if cat == "none" and (r.get("final_state") in NONE_STATES
                          or (not r.get("final_state") and r.get("failure_class") == "none")):
        return "none", "completed"
    return "infra", "unmapped"


def mechanical_class(r: dict, calls: list[dict]) -> tuple[str | None, str | None]:
    """§5a mechanical rule on RouteForge rows, with the §6.7 amendment: a FAILED task whose
    session has a backend_failed / at_capacity (5xx) row or a non-budget `no_eligible` row
    is infra. A budget `no_eligible` row is the arm's own behaviour: agent."""
    if success(r) or r["validation_attempt1"] == "sealed":
        return None, None  # sealed (trial D/B): DevFoundry's infra class stands alone
    for o in calls:
        if o.get("status") in INFRA_STATUSES:
            return "infra", f"outcome:{o['status']}"
        if o.get("status") == "no_eligible" and not is_budget_no_eligible(o):
            return "infra", "outcome:no_eligible"
    if any(is_budget_no_eligible(o) for o in calls):
        return "agent", "outcome:no_eligible_budget"
    return None, None


def classify(r: dict, calls: list[dict]) -> dict:
    mapped, cause = map_failure_class(r)
    mech, mcause = mechanical_class(r, calls)
    if "infra" in (r["failure_class"], mapped, mech):
        final = "infra"
    elif r["validation_attempt1"] == "sealed":
        final = "sealed"
    else:
        final = "none" if success(r) else "agent"
    return {"devfoundry": r["failure_class"], "mapped": mapped, "mapped_cause": cause,
            "mechanical": mech, "mechanical_cause": mcause, "final": final,
            "credential_cap": cause == "credential_cap_429"}


# ------------------------------------------------------------------------- joining

def index_outcomes(records: list[dict]) -> dict:
    idx = defaultdict(list)
    for o in records:
        if o.get("session") and o.get("application_id") in APP.values():
            idx[(o["application_id"], o["session"])].append(o)
    for v in idx.values():
        v.sort(key=lambda o: (_ts(o["ts"]), str(o.get("request_id"))))
    return idx


def build_cells(rows: list[dict], idx: dict) -> dict:
    cells = {}
    for r in rows:
        calls = [o for s in sorted(sessions_of(r)) for o in idx.get((APP[r["arm"]], s), [])]
        cells[(r["spec_id"], r["arm"])] = {
            "row": r, "calls": calls, "success": success(r),
            "cost": sum(float(o.get("cost_usd") or 0) for o in calls),
            "tokens": sum(int(o.get("prompt_tokens") or 0) + int(o.get("completion_tokens") or 0)
                          for o in calls),
            "class": classify(r, calls),
            "isolated": str(r.get(ISOLATION_COLUMN, "")) in ISOLATED_VALUES,
        }
    return cells


def exclusions(cells: dict, specs: list[str], *, view: str = "primary") -> dict:
    """Spec-level exclusions, symmetric across arms. `view="s5e"` uses
    failure_class_platform instead of the primary class (gateway infra re-included)."""
    reasons: dict[str, list[str]] = defaultdict(list)
    for s in specs:
        for a in ARMS:
            c = cells.get((s, a))
            if c is None:
                reasons[s].append(f"{a}:no_attempt")
                continue
            if not c["isolated"]:
                reasons[s].append(f"{a}:not_isolated")
            if c["class"]["credential_cap"]:
                reasons[s].append(f"{a}:credential_cap_429")
            elif view == "primary" and c["class"]["final"] == "infra":
                reasons[s].append(f"{a}:infra")
            elif view == "s5e" and c["row"]["failure_class_platform"] == "infra":
                reasons[s].append(f"{a}:platform_infra")
    return {s: sorted(v) for s, v in sorted(reasons.items())}


# ------------------------------------------------------------------------- §5.2 cost views

def cost_views(cells: dict, book: dict) -> dict:
    """Per (spec, arm): recorded, warm-prefix and cold-on-switch cost, and the source
    counts of the discounted prefix (measured / estimated / unknown)."""
    out, sources = {}, {a: Counter() for a in ARMS}
    for key, c in cells.items():
        arm = key[1]
        seqs, _ = group_sequences(c["calls"])
        warm = cold = 0.0
        for seq in seqs:
            calls = seq["calls"]
            for i, cur in enumerate(calls):
                if i == 0:
                    continue
                prev = calls[i - 1]
                p_cur = int(cur.get("prompt_tokens") or 0)
                if cur.get("cached_prompt_tokens") is not None:
                    prefix, src = min(int(cur["cached_prompt_tokens"]), p_cur), "measured"
                elif int(prev.get("prompt_tokens") or 0) > 0 and p_cur >= int(prev["prompt_tokens"]):
                    prefix, src = int(prev["prompt_tokens"]), "estimated"
                else:
                    prefix, src = 0, "unknown"
                sources[arm][src] += 1
                price = (book.get(cur.get("chosen")) or {}).get("input")
                if price is None:
                    sources[arm]["unpriced"] += 1
                    continue
                disc = min(prefix * float(price) * (1 - CACHED_INPUT_RATIO) / 1e6,
                           float(cur.get("cost_usd") or 0))
                warm += disc
                if cur.get("chosen") != prev.get("chosen"):
                    sources[arm]["cold_after_switch"] += 1
                else:
                    cold += disc
        out[key] = {"recorded": c["cost"], "warm": c["cost"] - warm, "cold": c["cost"] - cold}
    return {"cells": out, "prefix_sources": {a: dict(sorted(v.items())) for a, v in sources.items()}}


# ------------------------------------------------------------------------- gates

def _stats(n, sa, sd, ca, cd):
    diff = (sd - sa) / n
    value = diff * VALUE_PER_SUCCESS_USD - (cd - ca) / n
    k = (cd / sd) / (ca / sa) if sd and sa and ca else math.inf
    return diff, value, k


def _finite(x):
    return x if isinstance(x, (int, float)) and math.isfinite(x) else None


def gates(units: dict[str, list[tuple]], seed: int, replicates: int) -> dict:
    """Paired bootstrap over specs: every view in `units` sees the same draws.
    `units[view]` is a per-spec list of `(s_A, s_D, c_A, c_D)`."""
    views = list(units)
    n = len(next(iter(units.values())))
    out = {}
    if n == 0:
        return {v: {"specs": 0, "pass_gate1": False, "pass_gate2": False} for v in views}
    rng = random.Random(seed)
    samples = {v: ([], [], []) for v in views}
    for _ in range(replicates):
        idx = [rng.randrange(n) for _ in range(n)]
        for v in views:
            u = units[v]
            sa = sum(u[i][0] for i in idx)
            sd = sum(u[i][1] for i in idx)
            ca = sum(u[i][2] for i in idx)
            cd = sum(u[i][3] for i in idx)
            d, val, k = _stats(n, sa, sd, ca, cd)
            samples[v][0].append(d)
            samples[v][1].append(val)
            samples[v][2].append(k)
    for v in views:
        u = units[v]
        sa, sd = sum(x[0] for x in u), sum(x[1] for x in u)
        ca, cd = sum(x[2] for x in u), sum(x[3] for x in u)
        d, val, k = _stats(n, sa, sd, ca, cd)
        dlo, dhi = interval_of(samples[v][0], CI_LEVEL)
        vlo, vhi = interval_of(samples[v][1], CI_LEVEL)
        klo, khi = interval_of(samples[v][2], CI_LEVEL)
        out[v] = {
            "specs": n, "s_A": sa / n, "s_D": sd / n, "c_A_usd": ca / n, "c_D_usd": cd / n,
            "gate1": {"D_minus_A_pp": 100 * d, "ci90_pp": [100 * dlo, 100 * dhi],
                      "threshold_pp": 100 * GATE1_MIN_DIFF,
                      "pass": d >= GATE1_MIN_DIFF - 1e-12 and dlo > 0},
            "gate2": {"V_usd_per_task": val, "ci90_usd": [vlo, vhi],
                      "value_per_success_usd": VALUE_PER_SUCCESS_USD, "pass": vlo > 0},
            "implied_k": {"point": _finite(k), "ci90": [_finite(klo), _finite(khi)]},
            "break_even_value_usd": ((cd - ca) / n) / d if d > 0 else None,
            "fail_region": dhi < GATE1_MIN_DIFF or vhi < 0,
        }
    return out


def verdict_of(g: dict, validity: list[str]) -> str:
    if validity:
        return "INCONCLUSIVE"
    if g.get("gate1", {}).get("pass") and g.get("gate2", {}).get("pass"):
        return "ESCALATION PAYS"
    if g.get("fail_region"):
        return "CHEAP-ONLY"
    return "INCONCLUSIVE"


# ------------------------------------------------------------------------- checks

def tier_map(book: dict) -> dict:
    m = dict(LAB_TIERS)
    m.update({k: v["tier"] for k, v in book.items() if v.get("tier")})
    return m


def constraint_violations(cells: dict, risk_floors: dict, tiers: dict) -> dict:
    """§7.3: a call served outside the arm's feasible set, by a non-on-prem endpoint, or
    under its floor."""
    v, n = [], 0
    for (spec, arm), c in sorted(cells.items()):
        for o in c["calls"]:
            n += 1
            rid = o.get("request_id")
            served = [m for m in (o.get("attempts") or []) if m] + ([o["chosen"]] if o.get("chosen") else [])
            for m in served:
                if m not in ARM_MODELS[arm]:
                    v.append({"request_id": rid, "arm": arm, "why": f"{m} outside arm {arm}'s models"})
                elif m not in LAB_TIERS:
                    v.append({"request_id": rid, "arm": arm, "why": f"{m} not a lab on-prem endpoint"})
            if o.get("onprem_only") is not True and str(o.get("onprem_only")).lower() not in ("t", "true"):
                v.append({"request_id": rid, "arm": arm, "why": "row not onprem_only"})
            rc = o.get("floor_risk_class") or o.get("risk_class")
            if o.get("chosen") and rc in risk_floors and o["chosen"] in tiers:
                floor = risk_floors[rc]
                if TIER_RANK.get(floor, 0) > TIER_RANK[BEST_ONPREM]:
                    floor = BEST_ONPREM
                if TIER_RANK[tiers[o["chosen"]]] < TIER_RANK[floor]:
                    v.append({"request_id": rid, "arm": arm, "why": f"served below floor {floor}"})
    return {"rows_checked": n, "violations": v, "pass": not v}


def counterfactual_floors(cells: dict, specs: list[str], rules: list[dict],
                          risk_floors: dict, tiers: dict) -> dict:
    """§2.3: the floor the GLOBAL rules and risk_floors would have set on each call, from
    `detected_entity_types` (first overlapping rule, else the last; mirrors
    `app/policy/context.py::_match_rule`), clamped to the best on-prem tier."""
    out = {}
    for a in ARMS:
        n = floored = served_below = 0
        for s in specs:
            for o in cells[(s, a)]["calls"]:
                if not o.get("chosen"):
                    continue
                n += 1
                types = set(o.get("detected_entity_types") or [])
                rule = next((r for r in rules if r.get("entities") and types & set(r["entities"])),
                            rules[-1])
                floor = risk_floors.get(rule.get("risk_class"), "cheap")
                if TIER_RANK.get(floor, 0) > TIER_RANK[BEST_ONPREM]:
                    floor = BEST_ONPREM
                if floor != "cheap":
                    floored += 1
                    if TIER_RANK.get(tiers.get(o["chosen"], "cheap"), 0) < TIER_RANK[floor]:
                        served_below += 1
        out[a] = {"calls": n, "floored_to_mid": floored,
                  "floored_share": floored / n if n else None,
                  "served_below_counterfactual_floor": served_below}
    return out


# ------------------------------------------------------------------------- secondary

def _pct(xs, q):
    xs = sorted(xs)
    if not xs:
        return None
    i = q * (len(xs) - 1)
    lo, hi = math.floor(i), math.ceil(i)
    return xs[lo] + (xs[hi] - xs[lo]) * (i - lo)


def per_arm(cells: dict, specs: list[str]) -> dict:
    res = {}
    for a in ARMS:
        cs = [cells[(s, a)] for s in specs]
        k, n = sum(c["success"] for c in cs), len(cs)
        cost = sum(c["cost"] for c in cs)
        cats = Counter(c["row"]["failure_category"] for c in cs if not c["success"])
        res[a] = {
            "n": n, "successes": k, "success_rate": k / n if n else None,
            "wilson95": list(wilson(k, n)) if n else None,
            "total_cost_usd": cost, "cost_per_task_usd": cost / n if n else None,
            "cost_per_success_usd": cost / k if k else None,
            "calls_per_task": statistics.mean(len(c["calls"]) for c in cs) if n else None,
            "tokens_per_task": statistics.mean(c["tokens"] for c in cs) if n else None,
            "timeouts": cats.get("timeout", 0), "output_truncated": cats.get("output_truncated", 0),
        }
    if res["A"]["n"]:
        res["B_lead_over_A_pp"] = 100 * (res["B"]["success_rate"] - res["A"]["success_rate"])
        a_fail = [s for s in specs if not cells[(s, "A")]["success"]]
        a_pass = [s for s in specs if cells[(s, "A")]["success"]]
        res["escalation_precision"] = (sum(cells[(s, "D")]["success"] for s in a_fail) / len(a_fail)
                                       if a_fail else None)
        res["escalation_harm"] = (sum(not cells[(s, "D")]["success"] for s in a_pass) / len(a_pass)
                                  if a_pass else None)
    return res


def secondary(cells, specs, tiers, snapshot, adv_rows) -> dict:
    by_kind = defaultdict(list)
    for s in specs:
        by_kind[cells[(s, "A")]["row"]["kind"]].append(s)
    d_calls = [o for s in specs for o in cells[(s, "D")]["calls"]]
    served = [o for o in d_calls if o.get("chosen")]
    by_role = defaultdict(lambda: [0, 0])
    for o in served:
        role = o.get("switchyard_role") or "(none)"
        by_role[role][0] += 1
        by_role[role][1] += tiers.get(o["chosen"]) == "mid"
    switches, switch_tokens = [], 0
    for s in specs:
        seqs, _ = group_sequences(cells[(s, "D")]["calls"])
        n_sw = 0
        for seq in seqs:
            for prev, cur in zip(seq["calls"], seq["calls"][1:]):
                if cur.get("chosen") != prev.get("chosen"):
                    n_sw += 1
                    switch_tokens += prefix_for(prev, cur)[0] or 0
        switches.append(n_sw)
    sw = {"per_task_mean": statistics.mean(switches) if switches else None,
          "total": sum(switches), "re_sent_prefix_tokens": switch_tokens}
    if snapshot:
        doc = switch_cost_report(d_calls, snapshot, inputs={"source": "b121_analysis"})
        pc = (doc.get("strategies") or {}).get("per_call") or {}
        sw["policy_simulate_cross_check"] = {
            "switches": pc.get("switches"), "switch_tokens": pc.get("switch_tokens"),
            "agrees": pc.get("switches") == sw["total"] and pc.get("switch_tokens") == switch_tokens,
            "note": "policy_simulate --switch-cost counts over evaluable sequences of its own "
                    "per-call replay; it should equal the recorded count (§5.3)"}
    d_sessions = {sess for s in specs for sess in sessions_of(cells[(s, "D")]["row"])}
    lat = [float(a["latency_ms"]) for a in adv_rows if a.get("session") in d_sessions]
    refusals = {a: sum(is_budget_no_eligible(o) for s in specs for o in cells[(s, a)]["calls"])
                for a in ARMS}
    d_budget_fallbacks = sum(
        1 for o in served if tiers.get(o["chosen"]) == "cheap" and any(
            isinstance(x, dict) and x.get("code") is None and x.get("name") in CAPABLE_MODELS
            for x in (o.get("rejected") or [])))
    return {
        "overall": per_arm(cells, specs),
        "by_workload": {k: per_arm(cells, v) for k, v in sorted(by_kind.items())},
        "D_mid_share_by_switchyard_role": {
            r: {"calls": n, "mid": m, "mid_share": m / n if n else None}
            for r, (n, m) in sorted(by_role.items())},
        "D_mid_share": (sum(tiers.get(o["chosen"]) == "mid" for o in served) / len(served)
                        if served else None),
        "D_tier_switches": sw,
        "D_advisor_fallback_causes": dict(sorted(Counter(
            o.get("switchyard_fallback_cause") for o in d_calls
            if o.get("switchyard_fallback_cause")).items())),
        "D_advisor_latency_ms": {"calls": len(lat), "p50": _pct(lat, .5), "p99": _pct(lat, .99)}
        if adv_rows else "not computed (no --advisor-latency)",
        "per_request_cap_refusals": refusals,
        "D_budget_fallbacks_to_cheap": d_budget_fallbacks,
        "manual_rows_per_arm": {a: sum(_truthy(cells[(s, a)]["row"]["scripted_check_manual"])
                                       for s in specs) for a in ARMS},
    }


def cross_traffic(rows: list[dict], records: list[dict], cells: dict) -> dict:
    """§5g, as B109: non-study calls overlapping the window; per-arm inter-call overhead
    (gap minus the next call's latency; ts is at completion); timed-out sessions
    overlapping >= 50k-prompt non-study calls are flagged, never reclassified."""
    study_apps = set(APP.values())
    w0 = min(_ts(r["started_at"]) for r in rows)
    w1 = max(_ts(r["ended_at"]) for r in rows)
    ext = []
    for o in records:
        if o.get("application_id") in study_apps:
            continue
        end = _ts(o["ts"])
        start = end - timedelta(milliseconds=float(o.get("latency_ms") or 0))
        if end < w0 or start > w1:
            continue
        p = max(int(o.get("prompt_tokens") or 0), int(o.get("routing_tokens") or 0))
        ext.append((start, end, p, o.get("application_id")))
    overhead, timed_out, flagged = defaultdict(list), [], []
    for (spec, arm), c in sorted(cells.items()):
        cs = c["calls"]
        ovh = [(_ts(n["ts"]) - _ts(p["ts"])).total_seconds() - float(n.get("latency_ms") or 0) / 1000
               for p, n in zip(cs, cs[1:])]
        overhead[arm].extend(ovh)
        if c["row"]["failure_category"] != "timeout" or not cs:
            continue
        s0 = _ts(cs[0]["ts"]) - timedelta(milliseconds=float(cs[0].get("latency_ms") or 0))
        s1 = _ts(cs[-1]["ts"])
        big = [p for a, b, p, _ in ext if a < s1 and b > s0 and p >= BIG_PROMPT]
        timed_out.append({"spec": spec, "arm": arm, "calls": len(cs),
                          "overlapping_nonstudy_calls_ge50k": len(big),
                          "max_overlapping_prompt_tokens": max(big, default=0)})
        if big:
            flagged.append([spec, arm])
    return {
        "window": [w0.isoformat(), w1.isoformat()],
        "nonstudy_calls_in_window": len(ext),
        "nonstudy_calls_ge50k": sum(p >= BIG_PROMPT for _, _, p, _ in ext),
        "nonstudy_apps": dict(sorted(Counter(a for *_, a in ext).items())),
        "overhead_s_by_arm": {a: {"n": len(v), "p50": _pct(v, .5), "p90": _pct(v, .9),
                                  "p99": _pct(v, .99), "negative": sum(x < 0 for x in v)}
                              for a, v in sorted(overhead.items()) if v},
        "timed_out_sessions": timed_out,
        "flagged_spec_arm": flagged,
    }


# ------------------------------------------------------------------------- modes

def _load_config(policy: Path, routing: Path) -> tuple[list[dict], dict]:
    rules = (yaml.safe_load(policy.read_text()) or {}).get("sensitivity_rules") or []
    floors = (yaml.safe_load(routing.read_text()) or {}).get("risk_floors") or {}
    if not rules or not floors:
        raise InputError("sensitivity_rules or risk_floors missing from the config files")
    return rules, floors


def run_trial(args, rows, records, meta) -> tuple[dict, int]:
    seal(rows)
    idx = index_outcomes(records)
    cells = build_cells(rows, idx)
    specs = sorted({r["spec_id"] for r in rows})
    excl = exclusions(cells, specs)
    included = [s for s in specs if s not in excl]
    a_succ = sum(cells[(s, "A")]["success"] for s in included)
    a_rate = a_succ / len(included) if included else None
    cost = {}
    for a in ARMS:
        spent = sum(cells[(s, a)]["cost"] for s in specs if (s, a) in cells)
        mean = spent / len(specs)
        cost[a] = {"trial_cost_usd": spent, "mean_cost_per_spec_usd": mean,
                   "projected_study_token_usd": mean * args.n_specs, "cap_usd": ARM_CAP_USD[a]}
    total = sum(c["projected_study_token_usd"] for c in cost.values()) + args.calibration_spent
    spans = []
    for s in specs:
        rs = [r for r in rows if r["spec_id"] == s]
        spans.append((max(_ts(r["ended_at"]) for r in rs)
                      - min(_ts(r["started_at"]) for r in rs)).total_seconds())
    lab_h = sum(spans) / len(specs) * args.n_specs / 3600
    _, floors = _load_config(args.policy_yaml, args.routing_yaml)
    viol = constraint_violations(cells, floors, tier_map(load_book(args)))
    caps = sorted({f"{s}/{a}" for (s, a), c in cells.items() if c["class"]["credential_cap"]})
    lo, hi = A_RATE_BAND
    stops = {
        "projected_total_over_500": {"value_usd": total, "limit_usd": TOTAL_BUDGET_USD,
                                     "fires": total > TOTAL_BUDGET_USD},
        "arm_projection_over_cap": {"arms": [a for a in ARMS if cost[a]["projected_study_token_usd"]
                                             > ARM_CAP_USD[a]]},
        "A_success_outside_45_75": {"value": a_rate, "band": [lo, hi],
                                    "fires": a_rate is None or not (lo <= a_rate <= hi)},
        "projected_lab_time_over_30h": {"value_h": lab_h, "limit_h": MAX_LAB_HOURS,
                                        "fires": lab_h > MAX_LAB_HOURS},
        "constraint_violation": {"count": len(viol["violations"]), "fires": not viol["pass"]},
        "credential_cap_429": {"attempts": caps, "fires": bool(caps),
                               "note": "§6.7: a lifetime-cap 429 pauses the run"},
    }
    stops["arm_projection_over_cap"]["fires"] = bool(stops["arm_projection_over_cap"]["arms"])
    fired = [k for k, v in stops.items() if v["fires"]]
    report = {
        "schema": "routeforge.b121-trial/v1", "mode": "trial",
        "sealed": "D and B verdicts are dropped at load and never computed (§6.2, §9 item 8)",
        "plan_sha256": meta["plan_sha256"], "trial_specs": len(specs),
        "excluded_specs": excl, "A_success": {"successes": a_succ, "n": len(included), "rate": a_rate},
        "cost": cost, "calibration_spent_usd": args.calibration_spent,
        "projected_total_usd": total, "n_specs_projected": args.n_specs,
        "projected_lab_hours": lab_h, "constraint_violations": viol["violations"],
        "stop_rules": stops, "stop_rules_fired": fired,
        "decision": "STOP: return to the owner" if fired else "GO: the full run may proceed",
        "ignored_rows": meta["ignored"],
    }
    if meta.get("stamp"):
        report["stamp"] = meta["stamp"]
    return _round6(report), (3 if fired else 0)


def load_snapshot(args) -> dict | None:
    return json.loads(Path(args.config_snapshot).read_text()) if args.config_snapshot else None


def load_book(args) -> dict:
    snap = load_snapshot(args)
    return price_book(snap) if snap else {}


def run_full(args, rows, records, meta) -> tuple[dict, int]:
    idx = index_outcomes(records)
    cells = build_cells(rows, idx)
    specs = sorted({r["spec_id"] for r in rows})
    excl = exclusions(cells, specs)
    included = [s for s in specs if s not in excl]
    book = load_book(args)
    tiers = tier_map(book)
    rules, floors = _load_config(args.policy_yaml, args.routing_yaml)
    viol = constraint_violations(cells, floors, tiers)
    seed = args.seed if args.seed is not None else int(meta["seed"])

    d_calls = [o for s in specs if (s, "D") in cells for o in cells[(s, "D")]["calls"]]
    d_fb = sum(o.get("switchyard_fallback_cause") in ("timeout", "error") for o in d_calls)
    d_fb_share = d_fb / len(d_calls) if d_calls else 0.0
    a_rate = (sum(cells[(s, "A")]["success"] for s in included) / len(included)) if included else None
    excl_share = len(excl) / len(specs)

    units = {"primary_recorded": [(cells[(s, "A")]["success"], cells[(s, "D")]["success"],
                                   cells[(s, "A")]["cost"], cells[(s, "D")]["cost"]) for s in included]}
    cv = cost_views(cells, book) if book else None
    if cv:
        for name, view in (("warm_prefix", "warm"), ("cold_on_switch", "cold")):
            units[name] = [(cells[(s, "A")]["success"], cells[(s, "D")]["success"],
                            cv["cells"][(s, "A")][view], cv["cells"][(s, "D")][view])
                           for s in included]
    g = gates(units, seed, args.replicates)
    excl_e = exclusions(cells, specs, view="s5e")
    inc_e = [s for s in specs if s not in excl_e]

    def s5e_success(s, a):
        c = cells[(s, a)]
        return False if c["class"]["final"] == "infra" else c["success"]
    g_e = gates({"s5e_gateway_infra_as_failure": [
        (s5e_success(s, "A"), s5e_success(s, "D"), cells[(s, "A")]["cost"], cells[(s, "D")]["cost"])
        for s in inc_e]}, seed, args.replicates)

    lo, hi = A_RATE_BAND
    validity = []
    if a_rate is None or not (lo <= a_rate <= hi):
        validity.append(f"A success {a_rate} outside {lo:.0%}-{hi:.0%}")
    if excl_share > MAX_EXCLUDED_SHARE:
        validity.append(f"excluded share {excl_share:.4f} > {MAX_EXCLUDED_SHARE}")
    if d_fb_share > MAX_D_ADVISOR_FALLBACK_SHARE:
        validity.append(f"D advisor timeout/error fallback share {d_fb_share:.4f} > "
                        f"{MAX_D_ADVISOR_FALLBACK_SHARE}")
    if args.stopped_early_on_budget:
        validity.append("the owner stopped the run early on budget (partial run)")
    if not viol["pass"]:
        validity.append("constraint violation: the study stops (§7.3)")
    if meta.get("stamp"):
        validity.append(NOT_ISOLATED_STAMP)
    if args.replicates != B_REPLICATES:
        validity.append(f"bootstrap B={args.replicates}, not the pre-registered {B_REPLICATES}")
    primary = g["primary_recorded"]
    verdict = verdict_of(primary, validity)
    if not validity and verdict == "INCONCLUSIVE":
        validity_note = "the gates fall in neither the pass nor the fail region (§4)"
    else:
        validity_note = None
    sens = {k: v for k, v in g.items() if k != "primary_recorded"}
    sens.update(g_e)
    changes = {k: verdict_of(v, validity) for k, v in sens.items()}
    classes = {f"{s}/{a}": c["class"] for (s, a), c in sorted(cells.items())}
    report = {
        "schema": "routeforge.b121-report/v1", "mode": "full",
        "plan_sha256": meta["plan_sha256"], "bootstrap": {"B": args.replicates, "seed": seed,
                                                          "level": CI_LEVEL, "export_seed": meta["seed"]},
        "labels": meta["labels"], "partial": bool(args.stopped_early_on_budget),
        "specs": len(specs), "included_specs": len(included),
        "excluded_specs": excl, "excluded_share": excl_share,
        "isolation_excluded_specs": sorted(s for s, r in excl.items()
                                           if any(x.endswith(":not_isolated") for x in r)),
        "credential_cap_dropped_specs": sorted(s for s, r in excl.items()
                                               if any(x.endswith(":credential_cap_429") for x in r)),
        "failure_classes": classes,
        "class_disagreements": sorted(k for k, c in classes.items()
                                      if c["devfoundry"] != "infra" and c["final"] == "infra"),
        "constraint_violations": viol,
        "D_timeout_error_fallback_share": d_fb_share,
        "validity_rules_fired": validity,
        "verdict": verdict, "verdict_note": validity_note,
        "gates": primary,
        "sensitivity": {"views": sens, "verdict_if_used": changes,
                        "would_change_verdict": sorted(k for k, v in changes.items() if v != verdict),
                        "s5e_still_excluded": excl_e,
                        "cost_views": "not computed (no --config-snapshot)" if not cv else {
                            "cached_input_ratio": CACHED_INPUT_RATIO,
                            "prefix_sources_by_arm": cv["prefix_sources"]}},
        "secondary": secondary(cells, included, tiers, load_snapshot(args), load_adv(args)),
        "counterfactual_production_floors": counterfactual_floors(cells, included, rules, floors, tiers),
        "s5g_cross_traffic": cross_traffic(rows, records, cells),
        "ignored_rows": meta["ignored"],
    }
    if meta.get("stamp"):
        report["stamp"] = meta["stamp"]
    return _round6(report), (4 if not viol["pass"] else 0)


def load_adv(args) -> list[dict]:
    if not args.advisor_latency:
        return []
    return list(csv.DictReader(Path(args.advisor_latency).read_text().splitlines()))


# ------------------------------------------------------------------------- rendering

def _f(x, nd=4):
    if x is None:
        return "-"
    if isinstance(x, float):
        return f"{x:.{nd}f}"
    return str(x)


def render_trial(r: dict) -> str:
    lines = [f"B121 trial slice ({r['trial_specs']} specs) -- D and B verdicts sealed",
             f"A success: {r['A_success']['successes']}/{r['A_success']['n']} = {_f(r['A_success']['rate'])}"]
    for a in ARMS:
        c = r["cost"][a]
        lines.append(f"arm {a}: trial cost ${_f(c['trial_cost_usd'])}, projected "
                     f"${_f(c['projected_study_token_usd'], 2)} (cap ${c['cap_usd']:.0f})")
    lines.append(f"projected total ${_f(r['projected_total_usd'], 2)}; projected lab time "
                 f"{_f(r['projected_lab_hours'], 1)} h")
    for k, v in r["stop_rules"].items():
        lines.append(f"  stop rule {k}: {'FIRES' if v['fires'] else 'ok'}")
    if r.get("stamp"):
        lines.append(f"** {r['stamp']} **")
    lines.append(r["decision"])
    return "\n".join(lines) + "\n"


def render_full(r: dict) -> str:
    g = r["gates"]
    L = ["# B121 analysis report", ""]
    if r.get("stamp"):
        L += [f"**{r['stamp']}**", ""]
    L += [f"**Verdict: {r['verdict']}**" + (f" ({r['verdict_note']})" if r["verdict_note"] else ""), "",
          f"- Plan sha256: `{r['plan_sha256']}`; bootstrap B={r['bootstrap']['B']}, seed "
          f"{r['bootstrap']['seed']}, {int(CI_LEVEL * 100)}% percentile intervals.",
          f"- Specs: {r['specs']}; included {r['included_specs']}; excluded {len(r['excluded_specs'])} "
          f"({_f(100 * r['excluded_share'], 1)}%), of which not isolated "
          f"{len(r['isolation_excluded_specs'])}, credential-cap 429 {len(r['credential_cap_dropped_specs'])}.",
          f"- Validity rules fired: {', '.join(r['validity_rules_fired']) or 'none'}.",
          f"- Constraint violations: {len(r['constraint_violations']['violations'])}.", "",
          "## Gates (recorded cost)", "",
          "| | point | 90% interval | pass |", "|---|---|---|---|"]
    if g.get("specs"):
        L += [f"| Gate 1: s_D - s_A (pp) | {_f(g['gate1']['D_minus_A_pp'], 2)} | "
              f"{_f(g['gate1']['ci90_pp'][0], 2)} .. {_f(g['gate1']['ci90_pp'][1], 2)} | {g['gate1']['pass']} |",
              f"| Gate 2: V (USD/task) | {_f(g['gate2']['V_usd_per_task'])} | "
              f"{_f(g['gate2']['ci90_usd'][0])} .. {_f(g['gate2']['ci90_usd'][1])} | {g['gate2']['pass']} |",
              f"| implied k | {_f(g['implied_k']['point'])} | {_f(g['implied_k']['ci90'][0])} .. "
              f"{_f(g['implied_k']['ci90'][1])} | reported |",
              "", f"Break-even value of a success: {_f(g['break_even_value_usd'])} USD."]
    L += ["", "## Sensitivity views (do not change the verdict)", "",
          "| view | s_D - s_A (pp) | V lower | verdict if used |", "|---|---|---|---|"]
    for k, v in r["sensitivity"]["views"].items():
        if v.get("specs"):
            L.append(f"| {k} | {_f(v['gate1']['D_minus_A_pp'], 2)} | {_f(v['gate2']['ci90_usd'][0])} | "
                     f"{r['sensitivity']['verdict_if_used'][k]} |")
    if r["sensitivity"]["would_change_verdict"]:
        L.append(f"\nWould change the verdict: {', '.join(r['sensitivity']['would_change_verdict'])}.")
    L += ["", "## Per arm", "", "| arm | n | success | Wilson 95% | cost/task | cost/success |",
          "|---|---|---|---|---|---|"]
    ov = r["secondary"]["overall"]
    for a in ARMS:
        x = ov[a]
        w = x["wilson95"] or [None, None]
        L.append(f"| {a} | {x['n']} | {_f(x['success_rate'])} | {_f(w[0])} .. {_f(w[1])} | "
                 f"{_f(x['cost_per_task_usd'])} | {_f(x['cost_per_success_usd'])} |")
    L += ["", f"Escalation precision {_f(ov.get('escalation_precision'))}, harm "
          f"{_f(ov.get('escalation_harm'))}; B's lead over A {_f(ov.get('B_lead_over_A_pp'), 2)} pp.",
          "", "## Cross-traffic (§5g)", "",
          f"Non-study calls in window: {r['s5g_cross_traffic']['nonstudy_calls_in_window']} "
          f"(>=50k prompt: {r['s5g_cross_traffic']['nonstudy_calls_ge50k']}); flagged timed-out "
          f"spec/arm: {r['s5g_cross_traffic']['flagged_spec_arm'] or 'none'}.",
          "", "Full figures: `report.json`.", ""]
    return "\n".join(L)


# ------------------------------------------------------------------------- CLI

def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="b121_analysis", description=__doc__.split("\n")[0])
    p.add_argument("--mode", choices=("trial", "full"), required=True)
    p.add_argument("--devfoundry", required=True, type=Path, help="DevFoundry attempt export")
    p.add_argument("--outcomes", required=True, help="RouteForge /admin/outcomes/export NDJSON")
    p.add_argument("--config-snapshot", help="GET /admin/config-snapshot JSON (prices, tiers)")
    p.add_argument("--advisor-latency", help="advisor_latency.csv (session, latency_ms, ...)")
    p.add_argument("--policy-yaml", type=Path, default=REPO_ROOT / "config" / "policy.yaml",
                   help="frozen global policy.yaml (counterfactual floors)")
    p.add_argument("--routing-yaml", type=Path, default=REPO_ROOT / "config" / "routing.yaml",
                   help="frozen routing.yaml (risk_floors)")
    p.add_argument("--out", type=Path, help="output directory")
    p.add_argument("--seed", type=int, help="bootstrap seed (default: the export's plan seed)")
    p.add_argument("--replicates", type=int, default=B_REPLICATES, help=argparse.SUPPRESS)
    p.add_argument("--n-specs", type=int, default=N_SPECS, help="frozen spec count to project to")
    p.add_argument("--calibration-spent", type=float, default=0.0,
                   help="USD already spent on calibration tokens (trial projection)")
    p.add_argument("--exclude-trial", action="store_true",
                   help="full mode: do not pool b121-trial (the trial was void, §6.2)")
    p.add_argument("--stopped-early-on-budget", action="store_true",
                   help="full mode: the owner stopped the run on budget; analyse as partial")
    p.add_argument("--allow-missing-isolation", action="store_true",
                   help=f"score without the {ISOLATION_COLUMN} column; stamps the report")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        rows = load_devfoundry(args.devfoundry)
        info = validate_rows(rows, allow_missing_isolation=args.allow_missing_isolation)
        labels = (TRIAL_LABEL,) if args.mode == "trial" else (
            (RUN_LABEL,) if args.exclude_trial else (TRIAL_LABEL, RUN_LABEL))
        rows, ignored = select_rows(rows, labels)
        records, warnings = load_export(args.outcomes)
    except IsolationMissing as exc:
        print(f"b121_analysis: {exc}", file=sys.stderr)
        return 2
    except InputError as exc:
        print(f"b121_analysis: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"b121_analysis: input error: {exc}", file=sys.stderr)
        return 1
    meta = {"plan_sha256": rows[0]["plan_sha256"], "seed": rows[0]["seed"], "ignored": ignored,
            "labels": list(labels)}
    if not info["isolation_column"]:
        meta["stamp"] = NOT_ISOLATED_STAMP
        for r in rows:  # a row with no isolation value is let through only under the flag
            r.setdefault(ISOLATION_COLUMN, "bwrap")
    try:
        if args.mode == "trial":
            report, code = run_trial(args, rows, records, meta)
            text = render_trial(report)
        else:
            report, code = run_full(args, rows, records, meta)
            text = render_full(report)
    except (InputError, KeyError) as exc:
        print(f"b121_analysis: {exc}", file=sys.stderr)
        return 1
    if warnings:
        report["load_warnings"] = warnings
    body = json.dumps(report, indent=1, sort_keys=True, default=str, allow_nan=False) + "\n"
    if args.out:
        args.out.mkdir(parents=True, exist_ok=True)
        if args.mode == "trial":
            (args.out / "trial.json").write_text(body)
        else:
            (args.out / "report.json").write_text(body)
            (args.out / "report.md").write_text(text)
    sys.stdout.write(text if args.mode == "trial" else body)
    return code


if __name__ == "__main__":
    sys.exit(main())
