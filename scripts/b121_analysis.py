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
        --config-snapshot snapshot.json --seed <plan seed> [--advisor-latency advisor_latency.csv] \
        [--usage-export usage.csv] [--token-spend spend.json] --out results/run1
    # Study prices (owner decision 2026-12-29), either mode, repeatable, USD per 1M tokens:
    uv run python scripts/b121_analysis.py --mode full ... \
        --study-price qwen38-cheap-b109=1,1 --study-price glm-5.3-flash=IN,OUT[,CACHED] \
        [--study-prices prices.json] [--override-study-prices] [--allow-recorded-price-for MODEL] \\
        [--live-price MODEL=IN,OUT[,CACHED]] [--recorded-cost-primary]

Modes:
  trial  §6.2. Prints ONLY A's success rate, each arm's cost and projected full-run cost,
         projected lab time, and every stop rule. D's and B's verdicts are dropped at load
         and never computed (sealed). Exit 3 if any stop rule fires.
  full   §7. Verdict (gates 1 and 2 at the §5.1 study prices), validity rules, sensitivity
         views (recorded cost, §5e gateway-infra as failure, warm prefix, cold on switch),
         secondary measures (§4)
         and the §5g cross-traffic summary. Writes report.json and report.md.

Exit codes: 0 ok; 1 input or schema error (a missing column, a value outside its set,
a spec under two labels, a session shared by two attempts, no --seed in full mode, a
malformed or contradictory price option); 2 scoring refused: the isolation column is
missing (unless --allow-missing-isolation), a pinned study price is changed without
--override-study-prices, or study prices cannot be applied (see below); 3 a trial stop
rule fired; 4 full mode found a constraint violation (§7.3: the study stops).

Study prices (protocol §5.1, owner decisions 2026-12-29 and 2027-01-01). They were added
when the capable model was inkling-2-mini, whose live price equalled the cheap model's.
Since the 2027-01-01 amendment the capable model is glm-5.3-flash again, whose recorded lab
price ($10/$10) equals its study price, so for glm (and for qwen at $1/$1) the study basis
reproduces recorded cost and every correction below is an identity (ratio 1). The
machinery is kept because it is general: it still applies if a live price ever differs.
The protocol's study prices are pinned in PINNED_STUDY_PRICES (glm-5.3-flash $10/$10,
qwen38-cheap-b109 $1/$1 per 1M; no cached-input price, so cached input follows §5.2):
  - full mode uses them by default. `--recorded-cost-primary` gives the verdict on recorded
    cost instead, labelled "recorded-cost primary (protocol deviation)";
  - `--study-price MODEL=IN,OUT[,CACHED]` (repeatable) and/or `--study-prices prices.json`
    (`{"MODEL": {"input": IN, "output": OUT, "cached_input": CACHED}}` or
    `{"MODEL": [IN, OUT, CACHED?]}`) add prices; changing a pinned one needs
    `--override-study-prices` and is stamped as a protocol deviation. Trial mode prices
    only when one of these is given (the figure is informational there);
  - each call's cost is recomputed from its recorded tokens, keyed on the record's
    `chosen`, with RouteForge's own rule (`app/routing/pricing.py::price_call`):
    `cached_prompt_tokens` billed at CACHED when declared, otherwise every prompt token at
    IN; plus the call's recorded `guard_cost_usd` (guard spend is not a chosen-model
    price). A call with no `chosen` (refused, failed) keeps its recorded `cost_usd`;
  - a multi-hop call (an escalation, a same-model re-issue included: `cost_usd` covers
    every hop, the tokens only the served hop) is corrected exactly as
    r x (cost_usd - guard - live(served tokens)) + study(served tokens) + guard, where r is
    the earlier hops' study/live ratio. Earlier hops come from `attempts`, less failed hops
    in `backend_errors`. Live prices come from --config-snapshot, else `--live-price
    MODEL=IN,OUT[,CACHED]` (required then). Exit 2, naming slugs only, when an earlier-hop
    model's study price is not one uniform multiple of its live price, when earlier hops
    mix models with different ratios, or when a live price does not reproduce the
    recorded cost;
  - every served model, earlier hops included, needs a study price: otherwise exit 2,
    listing the slugs. `--allow-recorded-price-for MODEL` (repeatable) keeps that model's
    recorded `cost_usd` (on a pinned model, a deviation needing --override-study-prices);
  - a priced call with no `prompt_tokens` / `completion_tokens` refuses (exit 2), naming
    the model slug only;
  - full mode: the warm-prefix and cold-on-switch views (§5.2, at the 10% ratio of the
    study input price) also use study prices; the same gates at recorded cost are a
    labelled sensitivity view (`recorded_cost`, and the recorded warm and cold views when
    --config-snapshot is given);
  - trial mode: the projection and the stop rules stay on RECORDED cost (caps are
    enforced on recorded cost); study-price cost per arm is reported beside it. The seal
    is unchanged: no cost figure reads a D or B verdict field, and the trial's `pricing`
    block carries prices only, no call counts;
  - the §5.1 cross-check always compares RECORDED cost.
  - ambiguous-hop calls (a failed hop's model also served on the call; the record has no
    hop index, so name-cancelling may drop a served hop) are counted in
    `pricing.ambiguous_hop_calls` (a count only, never per arm). In full mode, if any
    exist, V's lower bound is computed again with each at its larger plausible study cost
    (`v_lb_ambiguous_upper_cost`); gate 2 passes only if both bounds pass.
Both reports carry a `pricing` block: the basis used, each model's price and any deviation.

Full mode requires --seed, the pre-registered plan seed (§3). Deterministic: no clock is
read, JSON keys are sorted, and report.json records the Python version (random.Random's
stream is fixed only within one version).

Optional §5.1 inputs: --usage-export (usage_records CSV) and --token-spend (JSON). Without
them the report says the cross-check was not done.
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
from app.config.schema import PriceCfg  # noqa: E402
from app.routing.pricing import price_call  # noqa: E402

# =====================================================================================
# INPUT SCHEMA -- DevFoundry attempt export (one row per spec x arm x run label).
#
# Names follow DevFoundry's stated export schema (2026-12-28, DevFoundry main 69595d716, with
# the later manual-review and isolation columns, all confirmed; DevFoundry's
# backend/src/devfoundry/client/b109.py COLUMNS is the source of truth). Accepted file
# forms: CSV (lists joined with `;`, booleans `true`/`false`), JSON (`{"rows": [...]}` or a
# list) or NDJSON. Each id in `attempt_ids` is a `routing_outcomes.session`; for ci-repair it
# already includes the diagnosis's and the repair's attempts. `validate_rows` fails loudly
# (exit 1) on a missing required column or a value outside the sets below.
# =====================================================================================
REQUIRED_COLUMNS = (
    "spec_id", "kind", "arm",          # arm: A | D | B; kind: issue-resolver | ci-repair
    "attempt_ids",                     # ';'-joined attempt ids == routing_outcomes.session
    "attempt1_id",                     # the scored attempt; must be one of attempt_ids
    "attempt_count",                   # integer >= 1; > 1 breaks the one-attempt rule (§3)
    "validation_attempt1",             # VALIDATION_VALUES
    "scripted_check",                  # SCRIPTED_CHECK_VALUES (hidden tests + check.py)
    "final_state",
    "failure_category", "failure_reason", "failure_evidence",
    "failure_class",                   # CLASS_VALUES (B109 §5a + the §6.7 amendment)
    "failure_class_platform",          # CLASS_VALUES, the view without gateway infra (§5e)
    "started_at", "ended_at",          # UTC ISO-8601 (§5g, lab time)
    "run_label",                       # t1 (trial) | r1 (full run); others, e.g. calibration, ignored
    "seed",                            # an integer; NOT assumed to be the plan seed (see --seed)
    "plan_sha256",                     # one value across analysed rows
    "study",                           # "b121"
)
OPTIONAL_COLUMNS = {  # present in the schema, not needed for scoring
    "diagnosis_attempt_ids": "", "repair_attempt_ids": "",
}
VALIDATION_VALUES = frozenset({"passed", "failed", ""})
SCRIPTED_CHECK_VALUES = frozenset({"passed", "failed", ""})  # exactly these (Update 4)
CLASS_VALUES = frozenset({"none", "agent", "infra"})
# The three columns after plan_sha256 (Update 2). If the isolation column is absent the
# export predates them: refused (exit 2) unless --allow-missing-isolation, which stamps the
# report and treats both manual columns as "" (not flagged). Otherwise all three are required.
ISOLATION_COLUMN = "scripted_check_isolation"  # §9 item 3a (DevFoundry F-1230)
ISOLATED_PREFIX = "bwrap"  # Update 4: free text; isolated iff it starts with "bwrap" (stripped,
                           # case-sensitive). "in-process: ..." or anything else is not isolated.
NOT_ISOLATED_STAMP = "NOT ISOLATED, not valid for a verdict"
MANUAL_REVIEW_COLUMN = "manual_review"    # check.py's flag REASONS; "" = not flagged
MANUAL_VERDICT_COLUMN = "manual_verdict"  # the blind manual verdict of a flagged row
MANUAL_VERDICT_VALUES = frozenset({"passed", "failed", ""})  # on a FLAGGED row; else refused
# Update 3 (mirrors DevFoundry's scorer): on an unflagged row a stray manual_verdict is ignored.
# =====================================================================================

STUDY = "b121"
# Run labels are neutral because DevFoundry appends them to the task title the agent sees
# (protocol §6.2). Overridable with --trial-label / --run-label.
TRIAL_LABEL = "t1"
RUN_LABEL = "r1"
ARMS = ("A", "D", "B")
APP = {"A": "b121-a-cheap", "D": "b121-d-switchyard", "B": "b121-b-capable"}
# §2.1 as amended (2027-01-01): the capable model is glm-5.3-flash again (redeployed
# 2026-12-31); the 2026-12-29 inkling-2-mini amendment is superseded. No inkling alias: an
# inkling call (like any model outside the arm sets) is a constraint violation.
CHEAP_MODELS = frozenset({"qwen38-cheap-b109"})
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
# I1 (protocol §6.8; the owner chose all-sessions for the verdict, 2026-12-28): which sessions the §5a mechanical rule
# reads. all-sessions: every session; failed-only: only sessions of a failed task (B109 §5a's
# last bullet). Trial mode always uses all-sessions: failed-only would let D's outcome move
# the excluded total.
MECHANICAL_RULES = ("all-sessions", "failed-only")
TRIAL_MECHANICAL_RULE_NOTE = ("all-sessions (always, in trial mode: failed-only would let D's and "
                              "B's outcomes move the excluded total)")
# §5.1 reconciliation tolerance: a gap above max(1 cent, 0.1%) is reported as a mismatch.
RECONCILE_ABS_USD = 0.01
RECONCILE_REL = 0.001

# §5a failure-class mapping (DevFoundry dc8d70e + 7dd4d73 + c23c7f4), first match wins.
INFRA_STATE_REASONS = ("worker_lost", "lease_expired", "stale", "worker_error", "tree_not_verified")
INFRA_CATEGORIES = frozenset({"provider_unavailable", "capacity", "infrastructure", "environment",
                              "source_authorization"})
AGENT_CATEGORIES = frozenset({"agent_error", "validation_failure", "timeout", "budget_exhausted",
                              "no_change", "output_truncated"})
NONE_STATES = frozenset({"completed", "awaiting_review"})
HTTP_INFRA = re.compile(r"HTTP\s*(5\d\d|429)\b")  # matched in failure_reason only (§5a)
# §6.7 amendment: a lifetime-cap 429 (`insufficient_quota`) is infra and drops the spec.
CREDENTIAL_CAP = re.compile(r"insufficient_quota")
# RouteForge statuses that make a session infra (§5a mechanical rule; 5xx statuses).
INFRA_STATUSES = frozenset({"backend_failed", "at_capacity"})


class InputError(ValueError):
    pass


class IsolationMissing(InputError):
    pass


class PricingRefused(InputError):
    """Study prices were given but cannot be applied to the input (exit 2)."""


# ------------------------------------------------------------------------- loading

def _ts(s) -> datetime:
    t = datetime.fromisoformat(str(s).strip().replace(" ", "T").replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def _ids(v) -> list[str]:
    if isinstance(v, list):
        return [str(x) for x in v if str(x)]
    return [x.strip() for x in str(v or "").split(";") if x.strip()]


def load_devfoundry(path: Path) -> list[dict]:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".csv":
        return list(csv.DictReader(text.splitlines()))
    if path.suffix in (".ndjson", ".jsonl"):
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    obj = json.loads(text)
    return obj["rows"] if isinstance(obj, dict) else obj


def _locator(mode: str):
    """Where a refusal points (review N1). Never a value, a spec id or an arm: in trial mode
    those could reveal a sealed D or B verdict. Full mode adds the 1-based data-row index."""
    if mode == "full":
        return lambda i: f"data row {i + 1}"
    return lambda i: "a row (location withheld in trial mode)"


def validate_rows(rows: list[dict], *, allow_missing_isolation: bool, mode: str = "full") -> dict:
    """Check the schema block. Raises InputError on a missing required column, a value
    outside its documented set, a duplicate (spec, arm, run_label), or attempt1_id outside
    attempt_ids. Returns which optional-but-coming columns are present."""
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
    if has_iso:
        miss = sorted({c for r in rows for c in (MANUAL_REVIEW_COLUMN, MANUAL_VERDICT_COLUMN) if c not in r})
        if miss:
            raise InputError(f"DevFoundry export has {ISOLATION_COLUMN} but is missing {', '.join(miss)} "
                             "(Update 2: the three columns come together)")
    has_manual = all(MANUAL_REVIEW_COLUMN in r and MANUAL_VERDICT_COLUMN in r for r in rows)
    seen = set()
    loc = _locator(mode)
    for i, r in enumerate(rows):
        where = loc(i)
        if r["arm"] not in ARMS:
            raise InputError(f"arm: value outside {list(ARMS)} on {where}; file refused")
        for col, allowed in (("validation_attempt1", VALIDATION_VALUES),
                             ("scripted_check", SCRIPTED_CHECK_VALUES),
                             ("failure_class", CLASS_VALUES), ("failure_class_platform", CLASS_VALUES)):
            v = "" if r.get(col) is None else str(r[col])
            if col in r and v not in allowed:
                raise InputError(f"{col}: value outside {sorted(allowed)} on {where}; file refused")
        for col in ("attempt_count", "seed"):
            try:
                int(str(r[col]))
            except ValueError:
                raise InputError(f"{col}: not an integer on {where}; file refused") from None
        if flagged(r) and str(r.get(MANUAL_VERDICT_COLUMN) or "") not in MANUAL_VERDICT_VALUES:
            raise InputError(f"manual_verdict: value outside {sorted(MANUAL_VERDICT_VALUES)} on a flagged "
                             f"row, {where}; file refused (Update 3)")
        if int(str(r["attempt_count"])) < 1:
            raise InputError(f"attempt_count: below 1 on {where}; file refused")
        key = (r["spec_id"], r["arm"], r["run_label"])
        if key in seen:
            raise InputError(f"spec_id/arm/run_label: duplicate row at {where}; file refused")
        seen.add(key)
        if r["attempt1_id"] not in _ids(r["attempt_ids"]):
            raise InputError(f"attempt1_id: not one of attempt_ids on {where}; file refused")
        for c, default in OPTIONAL_COLUMNS.items():
            r.setdefault(c, default)
        for c in (MANUAL_REVIEW_COLUMN, MANUAL_VERDICT_COLUMN):
            r[c] = "" if r.get(c) is None else str(r[c])
    return {"isolation_column": has_iso, "manual_columns": has_manual}


def select_rows(rows: list[dict], labels: tuple[str, ...], mode: str = "full"
                ) -> tuple[list[dict], dict]:
    picked = [r for r in rows if r["study"] == STUDY and r["run_label"] in labels]
    seen: set[tuple] = set()
    loc = _locator(mode)
    for i, r in enumerate(picked):  # build_cells keys on (spec, arm): a spec under two labels fails
        key = (r["spec_id"], r["arm"])
        if key in seen:
            raise InputError(f"spec_id/arm: repeated across run labels at analysed {loc(i)}; pass "
                             "--exclude-trial if the trial was void")
        seen.add(key)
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


def flagged(r: dict) -> bool:
    """check.py flagged the patch for blind manual review: `manual_review` holds reasons.
    Flagged = non-empty (Update 3), so a whitespace-only value is flagged too (review N2)."""
    return str(r.get(MANUAL_REVIEW_COLUMN) or "") != ""


def manual_pending(r: dict) -> bool:
    """A flagged row with an empty manual verdict: not evaluable (Update 3), so the spec is
    excluded from every arm, like infra, and counted separately."""
    return flagged(r) and str(r.get(MANUAL_VERDICT_COLUMN) or "") == ""


def success(r: dict) -> bool:
    """DevFoundry's scorer (Update 3). Every row: validation_attempt1 passed AND
    scripted_check passed. A flagged row also needs manual_verdict == passed (`failed`
    fails it; "" makes it not evaluable, see manual_pending). An unflagged row's stray
    manual_verdict is ignored."""
    if r["validation_attempt1"] != "passed" or r["scripted_check"] != "passed":
        return False
    return r.get(MANUAL_VERDICT_COLUMN) == "passed" if flagged(r) else True


#: Trial mode keeps ONLY these columns of D's and B's rows (§6.2, §9 item 8): ids, times,
#: the isolation field and the workload. Everything else is rebuilt, never copied. Two
#: booleans survive because they exclude the spec from every arm (paired): infra, and a
#: flagged row with no manual verdict. Trial output reports exclusions only as one
#: unlabelled total, so neither reveals which arm or spec caused it.
SEAL_KEEP = ("spec_id", "arm", "kind", "attempt_ids", "diagnosis_attempt_ids", "repair_attempt_ids",
             "attempt1_id", "attempt_count", "started_at", "ended_at", "run_label", "seed",
             "plan_sha256", "study", ISOLATION_COLUMN)
SEALED = "sealed"


def seal(rows: list[dict]) -> list[dict]:
    """Trial mode: rebuild D's and B's rows from a whitelist, BEFORE any classification.
    The only verdict-adjacent fact kept is whether the row is infra by DevFoundry's own
    class or a credential-cap 429 (both exclude the spec, §5a/§6.7); the recomputed §5a
    mapping, manual review and every verdict field are dropped."""
    out = []
    for r in rows:
        if r["arm"] == "A":
            out.append(r)
            continue
        cap = any(CREDENTIAL_CAP.search(str(r.get(c) or "")) for c in
                  ("failure_category", "failure_reason", "failure_evidence", "final_state"))
        infra = r["failure_class"] == "infra" or cap
        new = {k: r[k] for k in SEAL_KEEP if k in r}
        new.update({c: SEALED for c in ("validation_attempt1", "scripted_check", "final_state",
                                        "failure_category", "failure_reason", "failure_evidence")})
        new["failure_class"] = new["failure_class_platform"] = "infra" if infra else SEALED
        new["_sealed"] = {"infra": infra, "credential_cap": cap, "manual_pending": manual_pending(r)}
        out.append(new)
    return out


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
    if "_sealed" in r:
        raise AssertionError("map_failure_class must never read a sealed row")
    cat = str(r.get("failure_category") or "")
    reason = str(r.get("failure_reason") or "")
    text = " ".join(str(r.get(c) or "") for c in ("failure_reason", "failure_evidence", "final_state"))
    if CREDENTIAL_CAP.search(text) or CREDENTIAL_CAP.search(cat):
        return "infra", "credential_cap_429"
    if cat == "":
        # No category exported (a pass, typically): DevFoundry's own class is the output of
        # this mapping. validate_rows has already checked it is none | agent | infra.
        return str(r["failure_class"]), "devfoundry_class"
    if cat == "agent_error" and HTTP_INFRA.search(reason):
        return "infra", "agent_error_http_" + HTTP_INFRA.search(reason).group(1)
    state_text = f"{reason} {r.get('final_state') or ''}"
    for s in INFRA_STATE_REASONS:
        if re.search(rf"\b{s}\b", state_text):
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


def mechanical_class(calls: list[dict]) -> tuple[str | None, str | None]:
    """§5a mechanical rule on RouteForge rows, with the §6.7 amendment: a session with a
    backend_failed / at_capacity (5xx) row or a non-budget `no_eligible` row is infra,
    WHATEVER the task's outcome (review I1: gating on the outcome makes exclusion depend on
    it). A budget `no_eligible` row is the arm's own behaviour: agent. Reads only RouteForge
    rows, so it is the same in trial mode for sealed arms."""
    for o in calls:
        if o.get("status") in INFRA_STATUSES:
            return "infra", f"outcome:{o['status']}"
        if o.get("status") == "no_eligible" and not is_budget_no_eligible(o):
            return "infra", "outcome:no_eligible"
    if any(is_budget_no_eligible(o) for o in calls):
        return "agent", "outcome:no_eligible_budget"
    return None, None


def classify(r: dict, calls: list[dict]) -> dict:
    mech, mcause = mechanical_class(calls)
    if "_sealed" in r:  # trial D/B: no verdict-derived input at all
        sealed = r["_sealed"]
        final = "infra" if sealed["infra"] or mech == "infra" else SEALED
        return {"devfoundry": SEALED, "mapped": SEALED, "mapped_cause": SEALED,
                "mechanical": mech, "mechanical_cause": mcause, "final": final,
                "final_failed_only": final,  # never used: trial mode is always all-sessions
                "credential_cap": sealed["credential_cap"], "passed": None, "flags": []}
    mapped, cause = map_failure_class(r)
    passed = success(r)
    flags = []
    if mapped == "infra" and passed and cause != "credential_cap_429":
        # Review I2: the recomputed mapping never turns a passed row into infra.
        flags.append(f"mapped_infra_on_passed_row:{cause}")
        mapped = "none"
    if cause == "unmapped":
        flags.append("unmapped_category_or_state")
    if r["failure_class"] == "infra" and mech == "agent" and mapped != "infra":
        flags.append("devfoundry_infra_over_budget_no_eligible")  # review M5: §6.7 not applied
    if "infra" in (r["failure_class"], mapped, mech):
        final = "infra"
    else:
        final = "none" if passed else "agent"
    # Infra ONLY because the mechanical rule read a passed session: not infra under failed-only.
    mech_only_on_pass = (final == "infra" and passed and mech == "infra"
                         and r["failure_class"] != "infra" and mapped != "infra")
    return {"devfoundry": r["failure_class"], "mapped": mapped, "mapped_cause": cause,
            "mechanical": mech, "mechanical_cause": mcause, "final": final,
            "final_failed_only": ("none" if mech_only_on_pass else final),
            "credential_cap": cause == "credential_cap_429", "passed": passed, "flags": flags}


# ------------------------------------------------------------------------- joining

def index_outcomes(records: list[dict]) -> dict:
    idx = defaultdict(list)
    for o in records:
        if o.get("session") and o.get("application_id") in APP.values():
            idx[(o["application_id"], o["session"])].append(o)
    for v in idx.values():
        v.sort(key=lambda o: (_ts(o["ts"]), str(o.get("request_id"))))
    return idx


def is_isolated(r: dict) -> bool:
    """§9 item 3a, DevFoundry Update 4: `scripted_check_isolation` is free text, never
    validated against a set; a row is isolated iff the stripped value starts with "bwrap"."""
    return str(r.get(ISOLATION_COLUMN) or "").strip().startswith(ISOLATED_PREFIX)


def build_cells(rows: list[dict], idx: dict, mode: str = "full") -> dict:
    cells, owner = {}, set()
    loc = _locator(mode)
    for i, r in enumerate(rows):
        for s in sessions_of(r):  # review I5: one session id, one cell
            key = (APP[r["arm"]], s)
            if key in owner:
                raise InputError(f"attempt_ids: a session id belongs to two attempts (second at analysed "
                                 f"{loc(i)}); file refused")
            owner.add(key)
        calls = sorted((o for s in sessions_of(r) for o in idx.get((APP[r["arm"]], s), [])),
                       key=lambda o: (_ts(o["ts"]), str(o.get("request_id"))))  # time order (M4)
        cells[(r["spec_id"], r["arm"])] = {
            "row": r, "calls": calls, "success": "_sealed" not in r and success(r),
            "cost": sum(float(o.get("cost_usd") or 0) for o in calls),
            "tokens": sum(int(o.get("prompt_tokens") or 0) + int(o.get("completion_tokens") or 0)
                          for o in calls),
            "class": classify(r, calls),
            "isolated": is_isolated(r),
        }
    return cells


def is_infra(c: dict, rule: str) -> bool:
    return c["class"]["final" if rule == "all-sessions" else "final_failed_only"] == "infra"


def exclusions(cells: dict, specs: list[str], *, view: str = "primary",
               rule: str = "all-sessions") -> dict:
    """Spec-level exclusions, symmetric across arms. `view="s5e"` uses
    failure_class_platform instead of the primary class (gateway infra re-included);
    `rule` picks the §5a mechanical-rule variant (I1)."""
    reasons: dict[str, list[str]] = defaultdict(list)
    for s in specs:
        for a in ARMS:
            c = cells.get((s, a))
            if c is None:
                reasons[s].append(f"{a}:no_attempt")
                continue
            if not c["isolated"]:
                reasons[s].append(f"{a}:not_isolated")
            pending = (c["row"]["_sealed"]["manual_pending"] if "_sealed" in c["row"]
                       else manual_pending(c["row"]))
            if pending:
                reasons[s].append(f"{a}:manual_review_pending")
            if c["class"]["credential_cap"]:
                reasons[s].append(f"{a}:credential_cap_429")
            elif view == "primary" and is_infra(c, rule):
                reasons[s].append(f"{a}:infra")
            elif view == "s5e" and c["row"]["failure_class_platform"] == "infra":
                reasons[s].append(f"{a}:platform_infra")
    return {s: sorted(v) for s, v in sorted(reasons.items())}


# ------------------------------------------------------------------------- §5.2 cost views

def cost_views(cells: dict, book: dict, included: list[str], prices: dict | None = None) -> dict:
    """Per (spec, arm): base, warm-prefix and cold-on-switch cost, and the source
    counts of the discounted prefix (measured / estimated / unknown), over included specs.
    Base is recorded cost, or the study-price cost when `prices` is given. Warm ignores
    switch cost (§5.2): on a call that switched endpoint, the new server's measured cache
    (about 0) is not used; the prefix is estimated from growth instead. A study-priced
    call's discounted prefix is priced at CACHED_INPUT_RATIO of its study input price; a
    call is never dearer in a discounted view than in the base."""
    out, sources = {}, {a: Counter() for a in ARMS}
    inc = set(included)
    for key, c in cells.items():
        arm = key[1]
        if key[0] not in inc:
            continue
        base = c["study_cost"] if prices else c["cost"]
        seqs, _ = group_sequences(c["calls"])
        warm = cold = 0.0
        for seq in seqs:
            calls = seq["calls"]
            for i, cur in enumerate(calls):
                if i == 0:
                    continue
                prev = calls[i - 1]
                p_cur = int(cur.get("prompt_tokens") or 0)
                switched = cur.get("chosen") != prev.get("chosen")
                if cur.get("cached_prompt_tokens") is not None and not switched:
                    prefix, src = min(int(cur["cached_prompt_tokens"]), p_cur), "measured"
                elif int(prev.get("prompt_tokens") or 0) > 0 and p_cur >= int(prev["prompt_tokens"]):
                    prefix, src = int(prev["prompt_tokens"]), "estimated"
                else:
                    prefix, src = 0, "unknown"
                sources[arm][src] += 1
                if prices and cur.get("chosen") in prices:
                    sp = prices[cur["chosen"]]
                    # The served hop's tokens only: earlier hops and guard spend (inside the
                    # corrected base) are never discounted.
                    served = study_token_cost(cur, sp)
                    warm_call = _price(sp, cached_rate=sp["input"] * CACHED_INPUT_RATIO, prompt=p_cur,
                                       completion=int(cur["completion_tokens"]), cached=min(prefix, p_cur))
                    disc = max(0.0, served - warm_call)
                else:
                    price = (book.get(cur.get("chosen")) or {}).get("input")
                    if price is None:
                        sources[arm]["unpriced"] += 1
                        continue
                    disc = min(prefix * float(price) * (1 - CACHED_INPUT_RATIO) / 1e6,
                               float(cur.get("cost_usd") or 0))
                warm += disc
                if switched:
                    sources[arm]["cold_after_switch"] += 1
                else:
                    cold += disc
        out[key] = {"base": base, "warm": base - warm, "cold": base - cold}
    return {"cells": out, "prefix_sources": {a: dict(sorted(v.items())) for a, v in sources.items()}}


# ------------------------------------------------------------------------- study prices

STUDY_PRICE_RULE = ("study price: prompt_tokens x IN + completion_tokens x OUT per 1M, "
                    "cached_prompt_tokens at CACHED when declared (else at IN), plus the call's "
                    "recorded guard_cost_usd (app/routing/pricing.py::price_call); a call with no "
                    "chosen model keeps its recorded cost_usd")
RECORDED_BASIS_NOTE = ("recorded cost_usd: budget caps are enforced on recorded cost (§2.4), so the "
                       "trial projection and stop rules never use study prices")
#: Protocol §5.1 study prices (owner, 2026-12-29; capable model re-amended 2027-01-01), USD
#: per 1M tokens. Pre-registered like the $20 and B = 20 000: full mode applies them by
#: default. Both equal the models' recorded lab prices, so study cost = recorded cost unless a
#: lab row declares a cached-input price. No cached-input price is declared, so cached input
#: follows §5.2: billed at the input rate in the primary view, at CACHED_INPUT_RATIO of it in
#: the warm-prefix and cold-on-switch views.
PINNED_STUDY_PRICES = {
    "glm-5.3-flash": {"input": 10.0, "output": 10.0, "cached_input": None},
    "qwen38-cheap-b109": {"input": 1.0, "output": 1.0, "cached_input": None},
}
RECORDED_PRIMARY_LABEL = "recorded-cost primary (protocol deviation)"
AMBIGUOUS_VIEW = "ambiguous_hop_upper_cost"  # review M-2: part of gate 2, not a sensitivity view


def _price_values(model: str, vals) -> dict:
    if not model or not isinstance(vals, (list, tuple)) or len(vals) not in (2, 3):
        raise InputError(f"study price for {model!r}: expected IN,OUT[,CACHED] (USD per 1M tokens)")
    try:
        nums = [float(v) for v in vals]
    except (TypeError, ValueError):
        raise InputError(f"study price for {model!r}: not a number") from None
    if any(not math.isfinite(v) or v < 0 for v in nums):
        raise InputError(f"study price for {model!r}: prices must be finite and >= 0")
    return {"input": nums[0], "output": nums[1], "cached_input": nums[2] if len(nums) == 3 else None}


def parse_study_price(text: str, flag: str = "--study-price") -> tuple[str, dict]:
    """`MODEL=IN,OUT[,CACHED]` (USD per 1M tokens)."""
    model, sep, nums = text.partition("=")
    if not sep:
        raise InputError(f"{flag} {text!r}: expected MODEL=IN,OUT[,CACHED]")
    return model.strip(), _price_values(model.strip(), [x.strip() for x in nums.split(",")])


def _given_study_prices(args) -> dict:
    prices: dict[str, dict] = {}

    def add(model: str, p: dict) -> None:
        if model in prices and prices[model] != p:
            raise InputError(f"study price for {model!r} given twice with different values")
        prices[model] = p

    if args.study_prices:
        raw = json.loads(Path(args.study_prices).read_text())
        if not isinstance(raw, dict) or not raw:
            raise InputError("--study-prices: expected a non-empty JSON object {model: price}")
        for m, v in raw.items():
            if isinstance(v, dict):
                extra = set(v) - {"input", "output", "cached_input"}
                if extra or not {"input", "output"} <= set(v):
                    raise InputError(f"--study-prices {m!r}: keys must be input, output[, cached_input]")
                v = [v["input"], v["output"]] + ([v["cached_input"]] if v.get("cached_input") is not None else [])
            add(str(m), _price_values(str(m), v))
    for text in args.study_price or []:
        add(*parse_study_price(text))
    return prices


def load_study_prices(args) -> dict:
    """`{"prices", "allow", "deviations", "added"}`.

    Full mode prices at PINNED_STUDY_PRICES unless `--recorded-cost-primary` (a stamped
    deviation). Trial mode prices only when a price is given (the figure is informational).
    A given price that differs from a pinned one, or `--allow-recorded-price-for` on a
    pinned model, needs `--override-study-prices` and is a stamped deviation; otherwise
    exit 2. A price for a model outside the pinned book is noted (`added`)."""
    given = _given_study_prices(args)
    allow = sorted(set(args.allow_recorded_price_for or []))
    if args.recorded_cost_primary:
        if args.mode != "full":
            raise InputError("--recorded-cost-primary applies to full mode only")
        if given or allow or args.override_study_prices:
            raise InputError("--recorded-cost-primary cannot be combined with study-price options")
        return {"prices": None, "allow": [], "added": [],
                "deviations": [f"{RECORDED_PRIMARY_LABEL}: the verdict is on recorded cost, not the "
                               "§5.1 study prices"]}
    if args.mode != "full" and not given:
        if allow or args.override_study_prices:
            raise InputError("--allow-recorded-price-for / --override-study-prices need study prices "
                             "in trial mode (--study-price or --study-prices)")
        return {"prices": None, "allow": [], "added": [], "deviations": []}
    both = sorted(set(allow) & set(given))
    if both:
        raise InputError(f"model(s) both study-priced and allowed recorded cost: {', '.join(both)}")
    changed = sorted(m for m in given if m in PINNED_STUDY_PRICES and given[m] != PINNED_STUDY_PRICES[m])
    unpinned = sorted(m for m in allow if m in PINNED_STUDY_PRICES)
    if (changed or unpinned) and not args.override_study_prices:
        raise PricingRefused(
            "the protocol pins the study price of: " + ", ".join(changed + unpinned)
            + " (§5.1). Pass --override-study-prices to run with a different price or with its "
            "recorded cost; the report is then stamped as a protocol deviation")
    deviations = [f"study price of {m} overridden: {given[m]} (pinned {PINNED_STUDY_PRICES[m]})"
                  for m in changed]
    deviations += [f"{m} at recorded cost (pinned study price {PINNED_STUDY_PRICES[m]} dropped)"
                   for m in unpinned]
    prices = {**{m: p for m, p in PINNED_STUDY_PRICES.items() if m not in allow}, **given}
    return {"prices": dict(sorted(prices.items())), "allow": allow, "deviations": deviations,
            "added": sorted(set(given) - set(PINNED_STUDY_PRICES))}


def _price(sp: dict, *, cached_rate: float | None, prompt: int, completion: int, cached: int | None) -> float:
    cfg = PriceCfg(input=sp["input"], output=sp["output"], tier="study", provider="study",
                   cached_input=cached_rate)
    return price_call(cfg, prompt_tokens=prompt, completion_tokens=completion, cached_prompt_tokens=cached)


def study_token_cost(o: dict, sp: dict) -> float:
    """The record's own (served-hop) tokens at price `sp`, by `price_call`'s rule."""
    return _price(sp, cached_rate=sp["cached_input"], prompt=int(o["prompt_tokens"]),
                  completion=int(o["completion_tokens"]), cached=o.get("cached_prompt_tokens"))


def study_call_cost(o: dict, sp: dict) -> float:
    """A single-hop call at its study price (STUDY_PRICE_RULE)."""
    return study_token_cost(o, sp) + float(o.get("guard_cost_usd") or 0)


def earlier_served_hops(o: dict) -> list[str]:
    """Models of the hops before the served one whose cost is inside `cost_usd` but whose
    tokens are not on the record. From `attempts` (hop order, failed hops included): drop
    one occurrence of `chosen` (the served hop) and one per `backend_errors` entry (a failed
    hop bills nothing). An empty list is a single-hop call. A same-model re-issue (an
    escalation clamped to the arm's one model) is `[M]`."""
    hops = [str(m) for m in (o.get("attempts") or []) if m]
    if o.get("chosen") in hops:
        del hops[len(hops) - 1 - hops[::-1].index(o["chosen"])]
    for e in o.get("backend_errors") or []:
        m = e.get("model") if isinstance(e, dict) else None
        if m in hops:
            hops.remove(m)
    return hops


def ambiguous_hop_models(o: dict) -> list[str]:
    """Review M-2. The record lists a failed hop in `attempts` only when it carried scoring,
    but in `backend_errors` always, and carries no hop index; so when a failed hop's model
    also appears as a served hop (in `attempts` other than the one `chosen` occurrence),
    cancelling by name may remove a SERVED hop instead. Returns those models (an effort
    re-send entry, marked `effort_escalation`, is unambiguous and skipped)."""
    hops = [str(m) for m in (o.get("attempts") or []) if m]
    if o.get("chosen") in hops:
        del hops[len(hops) - 1 - hops[::-1].index(o["chosen"])]
    failed = {e.get("model") for e in (o.get("backend_errors") or [])
              if isinstance(e, dict) and not e.get("effort_escalation")}
    return sorted(m for m in failed if m in hops)


def _uncancelled_hops(o: dict) -> list[str]:
    """`attempts` less the served `chosen` only: every listed hop read as served (the larger
    plausible cost of an ambiguous call)."""
    hops = [str(m) for m in (o.get("attempts") or []) if m]
    if o.get("chosen") in hops:
        del hops[len(hops) - 1 - hops[::-1].index(o["chosen"])]
    return hops


def _effective(p: dict) -> tuple:
    """A price as billed: an undeclared cached rate bills at the input rate (price_call)."""
    return (float(p["input"]), float(p["output"]),
            float(p["input"] if p.get("cached_input") is None else p["cached_input"]))


def uniform_ratio(study: dict, live: dict) -> float | None:
    """`r` when study = r x live for input, output and cached input (as billed), else None.
    A zero live rate admits only a zero study rate; all-zero is r = 1."""
    ratios = []
    for s, lv in zip(_effective(study), _effective(live)):
        if lv == 0:
            if s != 0:
                return None
            continue
        ratios.append(s / lv)
    if not ratios:
        return 1.0
    r = ratios[0]
    return r if all(math.isclose(x, r, rel_tol=1e-9) for x in ratios) else None


def live_prices(snapshot: dict | None, flags: dict) -> tuple[dict, list[str]]:
    """`({model: {"input", "output", "cached_input", "source"}}, conflicts)`: the config
    snapshot's price when complete (input and output), else `--live-price`. A `--live-price`
    the snapshot overrides with a different value is returned in `conflicts` (reported)."""
    out = {m: {**v, "source": "--live-price"} for m, v in flags.items()}
    conflicts = []
    for m, v in recorded_prices(snapshot).items():
        if v.get("input") is not None and v.get("output") is not None:
            if m in flags and _effective(flags[m]) != _effective(v):
                conflicts.append(m)
            out[m] = {**v, "source": "--config-snapshot"}
    return dict(sorted(out.items())), sorted(conflicts)


def _has_tokens(o: dict) -> bool:
    try:
        return int(o["prompt_tokens"]) >= 0 and int(o["completion_tokens"]) >= 0
    except (KeyError, TypeError, ValueError):
        return False


#: A multi-hop correction whose earlier-hop live cost is below -this is refused: the live
#: price does not reproduce the recorded cost (cost_usd is rounded to 1e-6 per call).
RESIDUAL_TOLERANCE_USD = 1e-5


def _live_matches(o: dict, lp: dict) -> bool:
    """Single-hop identity: cost_usd == live(tokens) + guard, within rounding."""
    want = float(o.get("cost_usd") or 0)
    got = study_token_cost(o, lp) + float(o.get("guard_cost_usd") or 0)
    return abs(want - got) <= max(RESIDUAL_TOLERANCE_USD, 1e-3 * abs(want))


def apply_study_prices(cells: dict, prices: dict | None, allow: list[str], live: dict, *,
                       bound_ambiguous: bool = True) -> dict:
    """Refuse (PricingRefused, exit 2) when a served model has no study price and is not
    allowed its recorded cost, or a priced call lacks token counts; otherwise set each
    cell's `study_cost` (and `study_call_cost`, by id of the record).

    Multi-hop calls (`earlier_served_hops` non-empty): `cost_usd` covers every hop but the
    tokens are the served hop's. With guard spend g and the served hop's live cost L:
    earlier-hop live cost E = cost_usd - g - L, and the study cost is
    `r x E + study(served tokens) + g`, where r is the study/live ratio of the earlier hops'
    model(s). That is exact when every earlier-hop model's study price is one uniform
    multiple r of its live price (input, output and cached input) and all of them share r;
    a model at recorded cost has r = 1. Anything else refuses, as does a missing live price,
    E below -RESIDUAL_TOLERANCE_USD, or a live price its own single-hop calls contradict.
    Messages carry model slugs only: never a count, a spec, an arm or a request id (trial
    mode seals D and B). With `bound_ambiguous` (full mode), each ambiguous-hop call
    (`ambiguous_hop_models`, review M-2) also gets `study_cost_upper`: the correction with
    every listed hop read as served, else recorded cost x the failed hop model's r, never
    below the primary figure. Returns the summary for the report."""
    info = {"multi_hop_calls_corrected": 0, "earlier_hop_live_cost_usd": 0.0,
            "outside_lab_models_at_recorded_cost": [], "ambiguous_upper_cost_usd_added": 0.0,
            "earlier_hop_study_cost_usd": 0.0, "live_prices_used": {}, "earlier_hop_models": [],
            "live_price_check": {}}
    if not prices:
        return info
    calls = [o for c in cells.values() for o in c["calls"]]
    served_models = {o["chosen"] for o in calls if o.get("chosen")}
    earlier_models = {m for o in calls if o.get("chosen") for m in earlier_served_hops(o)}
    # A model outside the lab's endpoints is a constraint violation (§7.3), which outranks a
    # pricing refusal: it keeps its recorded cost so the violation is reported (exit 4 / stop).
    outside = sorted((served_models | earlier_models) - set(LAB_TIERS) - set(prices))
    info["outside_lab_models_at_recorded_cost"] = outside
    allow = sorted(set(allow) | set(outside))
    missing = sorted((served_models | earlier_models) - set(prices) - set(allow))
    if missing:
        raise PricingRefused(
            f"study prices are in use, but served model(s) have none: {', '.join(missing)}. Give "
            "each a --study-price, or pass --allow-recorded-price-for MODEL to keep its recorded "
            "cost_usd (stated in the report)")
    bad = sorted({o["chosen"] for o in calls if o.get("chosen") in prices and not _has_tokens(o)})
    if bad:
        raise PricingRefused(
            f"call(s) served by study-priced model(s) {', '.join(bad)} have no "
            "prompt_tokens/completion_tokens: their study cost cannot be computed; refused")
    multi = [o for o in calls if o.get("chosen") in prices and earlier_served_hops(o)]
    need = sorted({o["chosen"] for o in multi} | {m for o in multi for m in earlier_served_hops(o)
                                                  if m in prices})
    no_live = [m for m in need if m not in live]
    if no_live:
        raise PricingRefused(
            f"multi-hop call(s) need the live price of {', '.join(no_live)} to correct their "
            "recorded cost: give --config-snapshot (with input and output prices) or "
            "--live-price MODEL=IN,OUT[,CACHED]")
    # M-1: a live price must reproduce its model's single-hop calls exactly. Review N-1: only
    # calls single-hop without doubt are checked (one attempt, no backend error, so never an
    # M-2 ambiguous call, whose cost_usd may hold a served hop that name-cancelling dropped).
    checked, off = Counter(), Counter()
    for o in calls:
        m = o.get("chosen")
        if (m in prices and m in live and len(o.get("attempts") or []) <= 1
                and not o.get("backend_errors") and not ambiguous_hop_models(o)):
            checked[m] += 1
            off[m] += not _live_matches(o, live[m])
    info["live_price_check"] = {m: {"single_hop_calls_checked": checked[m], "mismatched": off[m]}
                                for m in sorted(checked)}
    contradicted = sorted(m for m in need if off[m])
    if contradicted:
        raise PricingRefused(
            f"the live price of {', '.join(contradicted)} does not reproduce the recorded cost of "
            "its single-hop calls, so multi-hop calls cannot be corrected with it; refused")
    ratio = {m: uniform_ratio(prices[m], live[m]) for m in need if m in prices}
    ratio.update({m: 1.0 for m in earlier_models if m not in prices})  # recorded cost: r = 1
    nonuniform = sorted({m for o in multi for m in earlier_served_hops(o) if ratio[m] is None})
    if nonuniform:
        raise PricingRefused(
            f"multi-hop call(s) have an earlier hop on model(s) whose study price is not one "
            f"uniform multiple of the live price (input, output, cached input): "
            f"{', '.join(nonuniform)}; the earlier-hop cost cannot be repriced exactly; refused")
    mixed = set()
    for o in multi:
        hops = set(earlier_served_hops(o))
        if len({ratio[m] for m in hops}) > 1:
            mixed |= hops
    if mixed:
        raise PricingRefused(
            f"multi-hop call(s) have earlier hops on models with different study/live ratios: "
            f"{', '.join(sorted(mixed))}; their recorded cost cannot be split by model; refused")
    per_call: dict[int, float] = {}
    for o in calls:
        if o.get("chosen") not in prices:
            per_call[id(o)] = float(o.get("cost_usd") or 0)
            continue
        hops = earlier_served_hops(o)
        if not hops:
            per_call[id(o)] = study_call_cost(o, prices[o["chosen"]])
            continue
        guard = float(o.get("guard_cost_usd") or 0)
        earlier_live = float(o.get("cost_usd") or 0) - guard - study_token_cost(o, live[o["chosen"]])
        if earlier_live < -RESIDUAL_TOLERANCE_USD:
            raise PricingRefused(
                f"a multi-hop call served by {o['chosen']} costs less than its live price on its "
                "own tokens: the live price does not reproduce the recorded cost; refused")
        earlier_study = ratio[hops[0]] * earlier_live
        per_call[id(o)] = earlier_study + study_token_cost(o, prices[o["chosen"]]) + guard
        info["multi_hop_calls_corrected"] += 1
        info["earlier_hop_live_cost_usd"] += earlier_live
        info["earlier_hop_study_cost_usd"] += earlier_study
    # Review M-2: each ambiguous call at its larger plausible study cost, for a second V bound.
    def r_of(m: str) -> float | None:
        if m not in prices:
            return 1.0
        return uniform_ratio(prices[m], live[m]) if m in live else None

    upper: dict[int, float] = {}
    for o in calls:
        amb = ambiguous_hop_models(o) if bound_ambiguous and o.get("chosen") in prices else []
        if not amb:
            continue
        hops = _uncancelled_hops(o)
        rs = {r_of(m) for m in hops}
        guard = float(o.get("guard_cost_usd") or 0)
        cand = None
        if None not in rs and len(rs) == 1 and o["chosen"] in live:
            e = float(o.get("cost_usd") or 0) - guard - study_token_cost(o, live[o["chosen"]])
            if e >= -RESIDUAL_TOLERANCE_USD:
                cand = rs.pop() * e + study_token_cost(o, prices[o["chosen"]]) + guard
        if cand is None:  # the correction refuses: recorded cost x the failed hop's model's r
            ramb = [r_of(m) for m in amb]
            if None in ramb:
                raise PricingRefused(
                    f"ambiguous multi-hop call(s) (a failed hop's model also served) need a uniform "
                    f"study/live ratio for {', '.join(m for m, r in zip(amb, ramb) if r is None)} to "
                    "bound their cost: give its live price; refused")
            cand = float(o.get("cost_usd") or 0) * max(ramb)
        upper[id(o)] = max(cand, per_call[id(o)])
        info["ambiguous_upper_cost_usd_added"] += upper[id(o)] - per_call[id(o)]
    for c in cells.values():
        c["study_call_cost"] = {id(o): per_call[id(o)] for o in c["calls"]}
        c["study_cost"] = sum(c["study_call_cost"].values())
        c["study_cost_upper"] = sum(upper.get(id(o), per_call[id(o)]) for o in c["calls"])
    info["live_prices_used"] = {m: {**live[m], "study_over_live": ratio.get(m)} for m in need}
    info["earlier_hop_models"] = sorted(earlier_models)
    return info


def recorded_prices(snapshot: dict | None) -> dict:
    """Live per-model prices from the config snapshot (recorded cost is what RouteForge
    metered; this says at what price)."""
    out = {}
    if not snapshot:
        return out
    for name, p in (((snapshot.get("settings") or {}).get("pricing") or {}).get("models") or {}).items():
        out[name] = {"input": p.get("input"), "output": p.get("output"), "cached_input": p.get("cached_input")}
    for o in snapshot.get("onboarded") or []:
        out[o["slug"]] = {"input": o.get("price_input"), "output": o.get("price_output"),
                          "cached_input": o.get("price_cached_input")}
    return out


def pricing_report(cells: dict, ps: dict, snapshot: dict | None, hop_info: dict, live_conflicts: list,
                   *, trial: bool = False) -> dict:
    """Which prices were used, with each model's price. Content-free: slugs, prices and (full
    mode only) counts over every analysed call, no arm split. Trial mode (review M-3) gives
    only the basis, the rule, the prices and the deviations: no call counts, which in a
    trial could approximate D's escalations."""
    prices, allow = ps["prices"], ps["allow"]
    calls = [o for c in cells.values() for o in c["calls"]]
    served = Counter(o["chosen"] for o in calls if o.get("chosen"))
    earlier = Counter(m for o in calls if o.get("chosen") for m in earlier_served_hops(o))
    live = recorded_prices(snapshot)
    models = {}
    for m in sorted(set(served) | set(earlier)):
        if prices and m in prices:
            models[m] = {"basis": "study", "study_usd_per_1m": prices[m], "recorded_usd_per_1m": live.get(m)}
        else:
            models[m] = {"basis": "recorded", "recorded_usd_per_1m": live.get(m)}
            if m in (hop_info.get("outside_lab_models_at_recorded_cost") or []):
                models[m]["constraint_violation"] = "not a lab endpoint (§7.3); kept at recorded cost"
            elif prices:
                models[m]["allowed_by"] = "--allow-recorded-price-for"
        if not trial:
            models[m].update({"calls": served[m], "earlier_hop_calls": earlier[m]})
    out = {"basis": "study" if prices else "recorded",
           "rule": STUDY_PRICE_RULE if prices else "recorded cost_usd, as RouteForge metered it",
           "models": models, "pinned_study_prices": PINNED_STUDY_PRICES,
           "protocol_deviations": ps["deviations"],
           "recorded_prices_source": "--config-snapshot" if snapshot else "none given"}
    if prices:
        out["study_prices_added"] = ps["added"]
        out["study_prices_unused"] = sorted(set(prices) - set(served) - set(earlier))
        out["allowed_recorded_price_for"] = allow
        out["multi_hop_rule"] = ("study = r x (cost_usd - guard - live(served model, served tokens)) "
                                 "+ study(served model, served tokens) + guard, r = the earlier hops' "
                                 "uniform study/live ratio (1 at recorded cost)")
        out["live_price_conflicts"] = live_conflicts
    # Review M-2: a count only, never per arm (trial mode included).
    out["ambiguous_hop_calls"] = sum(bool(ambiguous_hop_models(o)) for o in calls if o.get("chosen"))
    if trial:
        return out
    no_model = [o for o in calls if not o.get("chosen")]
    out["calls_without_chosen_model"] = {"calls": len(no_model), "recorded_cost_usd": sum(
        float(o.get("cost_usd") or 0) for o in no_model)}
    out["multi_hop_calls"] = sum(bool(earlier_served_hops(o)) for o in calls if o.get("chosen"))
    if prices:
        out["guard_cost_usd_kept_recorded"] = sum(float(o.get("guard_cost_usd") or 0) for o in calls
                                                  if o.get("chosen") in prices)
        out.update(hop_info)
    return out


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
    if any(len(u) != n for u in units.values()):
        raise ValueError("every view must cover the same specs (paired)")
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
    under its floor. A call's models are its `attempts`, its `chosen` and the model of each
    `backend_errors` entry (a failed hop reached a model too); each distinct model outside
    the arm's set is one violation per call, however often the record lists it."""
    v, n = [], 0
    for (spec, arm), c in sorted(cells.items()):
        for o in c["calls"]:
            n += 1
            rid = o.get("request_id")
            failed = [e.get("model") for e in (o.get("backend_errors") or []) if isinstance(e, dict)]
            listed = [*(o.get("attempts") or []), o.get("chosen"), *failed]
            for m in dict.fromkeys(str(x) for x in listed if x):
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


def per_arm(cells: dict, specs: list[str], cost_key: str = "cost") -> dict:
    res = {}
    for a in ARMS:
        cs = [cells[(s, a)] for s in specs]
        k, n = sum(c["success"] for c in cs), len(cs)
        cost = sum(c[cost_key] for c in cs)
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
        if cost_key != "cost":
            rec = sum(c["cost"] for c in cs)
            res[a].update({"cost_basis": "study", "recorded_total_cost_usd": rec,
                           "recorded_cost_per_task_usd": rec / n if n else None,
                           "recorded_cost_per_success_usd": rec / k if k else None})
    if res["A"]["n"]:
        res["B_lead_over_A_pp"] = 100 * (res["B"]["success_rate"] - res["A"]["success_rate"])
        a_fail = [s for s in specs if not cells[(s, "A")]["success"]]
        a_pass = [s for s in specs if cells[(s, "A")]["success"]]
        res["escalation_precision"] = (sum(cells[(s, "D")]["success"] for s in a_fail) / len(a_fail)
                                       if a_fail else None)
        res["escalation_harm"] = (sum(not cells[(s, "D")]["success"] for s in a_pass) / len(a_pass)
                                  if a_pass else None)
    return res


def secondary(cells, specs, tiers, snapshot, adv_rows, cost_key: str = "cost") -> dict:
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
        "overall": per_arm(cells, specs, cost_key),
        "by_workload": {k: per_arm(cells, v, cost_key) for k, v in sorted(by_kind.items())},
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
        "manual_review_rows_per_arm": {a: sum(flagged(cells[(s, a)]["row"]) for s in specs)
                                       for a in ARMS},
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


# ------------------------------------------------------------------------- §5.1 reconciliation

def _within(a: float, b: float) -> bool:
    return abs(a - b) <= max(RECONCILE_ABS_USD, RECONCILE_REL * max(abs(a), abs(b)))


def orphans(records: list[dict], cells: dict, all_rows: list[dict], window: tuple) -> dict:
    """Study-app outcome rows that join no analysed attempt (review I5): never dropped
    silently. `other_label` rows belong to an attempt of a label not analysed here (e.g.
    calibration); the rest have no session or an unknown one, split by the run window."""
    owned = {(APP[c["row"]["arm"]], s) for c in cells.values() for s in sessions_of(c["row"])}
    other = {(APP[r["arm"]], s) for r in all_rows if r.get("arm") in APP for s in sessions_of(r)}
    w0, w1 = window
    out = {a: {"in_window": {"rows": 0, "cost_usd": 0.0}, "outside_window": {"rows": 0, "cost_usd": 0.0},
               "other_label": {"rows": 0, "cost_usd": 0.0}, "no_session_rows": 0}
           for a in APP.values()}
    for o in records:
        app = o.get("application_id")
        if app not in out:
            continue
        key = (app, o.get("session"))
        if key in owned:
            continue
        cost = float(o.get("cost_usd") or 0)
        if key in other:
            bucket = "other_label"
        else:
            bucket = "in_window" if w0 <= _ts(o["ts"]) <= w1 else "outside_window"
            out[app]["no_session_rows"] += not o.get("session")
        out[app][bucket]["rows"] += 1
        out[app][bucket]["cost_usd"] += cost
    flagged = sorted(a for a, v in out.items() if v["in_window"]["cost_usd"] > RECONCILE_ABS_USD)
    return {"by_app": out, "flagged_apps": flagged,
            "tolerance_usd": RECONCILE_ABS_USD,
            "note": "in-window orphan cost above the tolerance means some of an arm's cost is not "
                    "attributed to any attempt (attempt_ids incomplete, or a missing session header)"}


def load_usage(path: str) -> dict[str, float]:
    """`--usage-export`: a CSV dump of `usage_records` for the run window, with at least
    `application_id` and `cost_usd` columns (RouteForge has no usage export endpoint)."""
    rows = list(csv.DictReader(Path(path).read_text().splitlines()))
    if rows and not {"application_id", "cost_usd"} <= set(rows[0]):
        raise InputError("--usage-export needs application_id and cost_usd columns")
    tot: dict[str, float] = defaultdict(float)
    for r in rows:
        tot[r["application_id"]] += float(r["cost_usd"] or 0)
    return dict(tot)


def load_token_spend(path: str) -> dict[str, float]:
    """`--token-spend`: JSON `{app_id or arm: spent_usd}`, each study token's `spent_usd`
    from `GET /admin/applications/{id}`."""
    raw = json.loads(Path(path).read_text())
    return {APP.get(k, k): float(v) for k, v in raw.items()}


def reconcile(records: list[dict], usage: dict | None, spend: dict | None) -> dict:
    """§5.1: per study app, the outcome rows' total cost against `usage_records` and the
    token's `spent_usd`. All three must agree within max($0.01, 0.1%)."""
    if usage is None and spend is None:
        return {"checked": False,
                "note": "§5.1 cross-check NOT done: no --usage-export or --token-spend given"}
    out = {}
    for arm, app in APP.items():
        rec = sum(float(o.get("cost_usd") or 0) for o in records if o.get("application_id") == app)
        entry = {"outcome_rows_usd": rec}
        for name, src in (("usage_records_usd", usage), ("token_spent_usd", spend)):
            if src is not None:
                entry[name] = src.get(app, 0.0)
                entry[name.replace("_usd", "_agrees")] = _within(rec, entry[name])
        out[arm] = entry
    mism = sorted(a for a, e in out.items() if not all(v for k, v in e.items() if k.endswith("_agrees")))
    return {"checked": True, "by_arm": out, "mismatched_arms": mism, "cost_basis": "recorded",
            "tolerance": f"max(${RECONCILE_ABS_USD}, {RECONCILE_REL:.1%})",
            "note": "outcome rows = every row of the app in the outcome export given (the run "
                    "window), at RECORDED cost_usd (study prices never enter this check); a gap "
                    "is reported, never corrected"}


def _window(rows: list[dict]) -> tuple:
    return min(_ts(r["started_at"]) for r in rows), max(_ts(r["ended_at"]) for r in rows)


# ------------------------------------------------------------------------- modes

def _load_config(policy: Path, routing: Path) -> tuple[list[dict], dict]:
    rules = (yaml.safe_load(policy.read_text()) or {}).get("sensitivity_rules") or []
    floors = (yaml.safe_load(routing.read_text()) or {}).get("risk_floors") or {}
    if not rules or not floors:
        raise InputError("sensitivity_rules or risk_floors missing from the config files")
    return rules, floors


def run_trial(args, rows, records, meta) -> tuple[dict, int]:
    rows = seal(rows)  # first, before anything reads a D or B row
    idx = index_outcomes(records)
    cells = build_cells(rows, idx, mode="trial")
    ps = meta["pricing"]
    prices, allow = ps["prices"], ps["allow"]
    snap = load_snapshot(args)
    live, conflicts = live_prices(snap, meta["live_flags"])
    # RouteForge rows only: no sealed field. The trial only counts ambiguous-hop calls (M-2);
    # their second V bound is a full-mode figure.
    hop_info = apply_study_prices(cells, prices, allow, live, bound_ambiguous=False)
    specs = sorted({r["spec_id"] for r in rows})
    excl = exclusions(cells, specs, rule="all-sessions")  # never --mechanical-rule (I1, seal)
    included = [s for s in specs if s not in excl]
    a_succ = sum(cells[(s, "A")]["success"] for s in included)
    a_rate = a_succ / len(included) if included else None
    cost = {}
    for a in ARMS:
        spent = sum(cells[(s, a)]["cost"] for s in specs if (s, a) in cells)
        mean = spent / len(specs)
        cost[a] = {"trial_cost_usd": spent, "mean_cost_per_spec_usd": mean,
                   "projected_study_token_usd": mean * args.n_specs, "cap_usd": ARM_CAP_USD[a]}
        if prices:  # reported beside the recorded projection; no stop rule reads it
            sp = sum(cells[(s, a)]["study_cost"] for s in specs if (s, a) in cells)
            cost[a].update({"study_price_cost_usd": sp, "study_price_mean_cost_per_spec_usd": sp / len(specs),
                            "study_price_projected_usd": sp / len(specs) * args.n_specs})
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
        "credential_cap_429": {"count": len(caps), "fires": bool(caps),
                               "note": "§6.7: a lifetime-cap 429 pauses the run"},
        "not_isolated": {"fires": bool(meta.get("stamp")),
                         "note": "§9 item 3a: no trial spec is scored without F-1230 isolation"},
    }
    stops["arm_projection_over_cap"]["fires"] = bool(stops["arm_projection_over_cap"]["arms"])
    fired = [k for k, v in stops.items() if v["fires"]]
    report = {
        "schema": "routeforge.b121-trial/v1", "mode": "trial",
        "sealed": "D and B verdicts are dropped at load and never computed (§6.2, §9 item 8)",
        "plan_sha256": meta["plan_sha256"], "trial_specs": len(specs),
        # Only an unlabelled total: an arm or spec id would reveal D's and B's flags.
        "excluded_specs_total": len(excl), "A_success": {"successes": a_succ, "n": len(included), "rate": a_rate},
        "cost": cost, "cost_basis": RECORDED_BASIS_NOTE,
        "pricing": pricing_report(cells, ps, snap, hop_info, conflicts, trial=True),
        "calibration_spent_usd": args.calibration_spent,
        "projected_total_usd": total, "n_specs_projected": args.n_specs,
        "projected_lab_hours": lab_h, "constraint_violations": viol["violations"],
        "stop_rules": stops, "stop_rules_fired": fired,
        "decision": "STOP: return to the owner" if fired else "GO: the full run may proceed",
        "ignored_rows": meta["ignored"],
        "orphan_outcome_rows": orphans(records, cells, meta["all_rows"], _window(rows)),
        "s5_1_reconciliation": reconcile(records, meta["usage"], meta["spend"]),
        "manual_columns_present": meta["manual_columns"],
        "mechanical_rule": TRIAL_MECHANICAL_RULE_NOTE,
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
    cells = build_cells(rows, idx, mode="full")
    ps = meta["pricing"]
    prices, allow = ps["prices"], ps["allow"]
    live, conflicts = live_prices(load_snapshot(args), meta["live_flags"])
    hop_info = apply_study_prices(cells, prices, allow, live)
    ck = "study_cost" if prices else "cost"  # the verdict's cost basis
    primary_key = "primary_study_price" if prices else "primary_recorded"
    specs = sorted({r["spec_id"] for r in rows})
    rule = args.mechanical_rule
    other_rule = next(x for x in MECHANICAL_RULES if x != rule)
    excl = exclusions(cells, specs, rule=rule)
    included = [s for s in specs if s not in excl]
    book = load_book(args)
    tiers = tier_map(book)
    rules, floors = _load_config(args.policy_yaml, args.routing_yaml)
    viol = constraint_violations(cells, floors, tiers)
    seed = args.seed  # required in full mode: the pre-registered plan seed (review I3)

    d_calls = [o for s in specs if (s, "D") in cells for o in cells[(s, "D")]["calls"]]
    d_fb = sum(o.get("switchyard_fallback_cause") in ("timeout", "error") for o in d_calls)
    d_fb_share = d_fb / len(d_calls) if d_calls else 0.0
    a_rate = (sum(cells[(s, "A")]["success"] for s in included) / len(included)) if included else None
    excl_share = len(excl) / len(specs)

    def unit(cost_of):
        return [(cells[(s, "A")]["success"], cells[(s, "D")]["success"], cost_of(s, "A"), cost_of(s, "D"))
                for s in included]

    units = {primary_key: unit(lambda s, a: cells[(s, a)][ck])}
    cv = cost_views(cells, book, included, prices) if (book or prices) else None
    if cv:
        for name, view in (("warm_prefix", "warm"), ("cold_on_switch", "cold")):
            units[name] = unit(lambda s, a, v=view: cv["cells"][(s, a)][v])
    cv_rec = None
    if prices:  # the same gates at recorded cost, a labelled sensitivity view (same draws)
        units["recorded_cost"] = unit(lambda s, a: cells[(s, a)]["cost"])
        n_amb = sum(bool(ambiguous_hop_models(o)) for c in cells.values() for o in c["calls"]
                    if o.get("chosen") in prices)
        if n_amb:  # review M-2: the same draws, each ambiguous call at its larger plausible cost
            units[AMBIGUOUS_VIEW] = unit(lambda s, a: cells[(s, a)]["study_cost_upper"])
        cv_rec = cost_views(cells, book, included) if book else None
        if cv_rec:
            for name, view in (("recorded_warm_prefix", "warm"), ("recorded_cold_on_switch", "cold")):
                units[name] = unit(lambda s, a, v=view: cv_rec["cells"][(s, a)][v])
    g = gates(units, seed, args.replicates)
    excl_e = exclusions(cells, specs, view="s5e")
    inc_e = [s for s in specs if s not in excl_e]

    def s5e_success(s, a):
        c = cells[(s, a)]
        return False if is_infra(c, rule) else c["success"]
    g_e = gates({"s5e_gateway_infra_as_failure": [
        (s5e_success(s, "A"), s5e_success(s, "D"), cells[(s, "A")][ck], cells[(s, "D")][ck])
        for s in inc_e]}, seed, args.replicates)
    # I1: the other mechanical-rule variant as a sensitivity view, built like §5e: a second
    # exclusions pass and its own gates() call with the same seed (its specs differ).
    excl_m = exclusions(cells, specs, rule=other_rule)
    inc_m = [s for s in specs if s not in excl_m]
    g_m = gates({f"mechanical_rule_{other_rule}": [
        (cells[(s, "A")]["success"], cells[(s, "D")]["success"], cells[(s, "A")][ck],
         cells[(s, "D")][ck]) for s in inc_m]}, seed, args.replicates)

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
    multi = sorted(f"{s}/{a}" for (s, a), c in cells.items() if int(str(c["row"]["attempt_count"])) > 1)
    if multi:
        validity.append(f"one-attempt rule broken (§3): {len(multi)} row(s) with attempt_count > 1")
    if args.replicates != B_REPLICATES:
        validity.append(f"bootstrap B={args.replicates}, not the pre-registered {B_REPLICATES}")
    primary = g[primary_key]
    amb_view = g.pop(AMBIGUOUS_VIEW, None)
    v_lb_upper = amb_view["gate2"]["ci90_usd"][0] if amb_view and amb_view.get("specs") else None
    if amb_view:  # gate 2 passes only if both lower bounds pass
        primary["gate2"]["pass_primary_bound"] = primary["gate2"]["pass"]
        primary["gate2"]["v_lb_ambiguous_upper_cost"] = v_lb_upper
        primary["gate2"]["pass"] = bool(primary["gate2"]["pass"] and v_lb_upper is not None and v_lb_upper > 0)
    verdict = verdict_of(primary, validity)
    if not validity and verdict == "INCONCLUSIVE":
        validity_note = "the gates fall in neither the pass nor the fail region (§4)"
    else:
        validity_note = None
    sens = {k: v for k, v in g.items() if k != primary_key}
    sens.update(g_e)
    sens.update(g_m)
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
        "manual_review_excluded_specs": sorted(s for s, r in excl.items()
                                               if any(x.endswith(":manual_review_pending") for x in r)),
        "manual_columns_present": meta["manual_columns"],
        "multi_attempt_rows": multi,
        "failure_classes": classes,
        "classification_flags": {k: c["flags"] for k, c in classes.items() if c["flags"]},
        "unmapped_rows": sorted(k for k, c in classes.items() if "unmapped_category_or_state" in c["flags"]),
        "mechanical_rule": {"verdict": rule, "sensitivity_view": other_rule,
                            "view_excluded_specs": excl_m,
                            "note": "the owner chose all-sessions for the verdict (protocol §6.8); the specs where "
                                    "the two rules differ are passed_sessions_with_infra_evidence"},
        "passed_sessions_with_infra_evidence": sorted(
            k for k, c in classes.items() if c["passed"] and c["mechanical"] == "infra"),
        "class_disagreements": sorted(k for k, c in classes.items()
                                      if c["devfoundry"] != "infra" and c["final"] == "infra"),
        "constraint_violations": viol,
        "D_timeout_error_fallback_share": d_fb_share,
        "validity_rules_fired": validity,
        "verdict": verdict, "verdict_note": validity_note,
        "gates": primary, "verdict_cost_basis": "study" if prices else "recorded",
        "pricing": pricing_report(cells, ps, load_snapshot(args), hop_info, conflicts),
        "protocol_deviations": ps["deviations"],
        "v_lb_ambiguous_upper_cost": v_lb_upper,
        "verdict_label": None if prices else RECORDED_PRIMARY_LABEL,
        # Review N-4: any deviation (--override-study-prices, --recorded-cost-primary) sits
        # beside the verdict, not only under the prices.
        "verdict_protocol_deviation": "; ".join(ps["deviations"]) or None,
        "sensitivity": {"views": sens, "verdict_if_used": changes,
                        "would_change_verdict": sorted(k for k, v in changes.items() if v != verdict),
                        "s5e_still_excluded": excl_e,
                        "cost_views": "not computed (no --config-snapshot)" if not cv else {
                            "cached_input_ratio": CACHED_INPUT_RATIO,
                            "basis": "study" if prices else "recorded",
                            "prefix_sources_by_arm": cv["prefix_sources"],
                            **({"recorded_views": "computed" if cv_rec else
                                "not computed (no --config-snapshot)"} if prices else {})},
                        "view_cost_basis": {k: ("recorded" if k.startswith("recorded_") or not prices
                                                else "study") for k in sens}},
        "secondary": secondary(cells, included, tiers, load_snapshot(args), load_adv(args), ck),
        "counterfactual_production_floors": counterfactual_floors(cells, included, rules, floors, tiers),
        "s5g_cross_traffic": cross_traffic(rows, records, cells),
        "ignored_rows": meta["ignored"],
        "orphan_outcome_rows": orphans(records, cells, meta["all_rows"], _window(rows)),
        "s5_1_reconciliation": reconcile(records, meta["usage"], meta["spend"]),
        "python_version": sys.version.split()[0],
    }
    if meta.get("seed_note"):
        report["seed_note"] = meta["seed_note"]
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
    lines.append(f"costs and projection: {r['cost_basis']}")
    for a in ARMS:
        c = r["cost"][a]
        lines.append(f"arm {a}: recorded trial cost ${_f(c['trial_cost_usd'])}, projected "
                     f"${_f(c['projected_study_token_usd'], 2)} (cap ${c['cap_usd']:.0f})"
                     + (f"; at study prices ${_f(c['study_price_cost_usd'])}, projected "
                        f"${_f(c['study_price_projected_usd'], 2)} (informational)"
                        if "study_price_cost_usd" in c else ""))
    lines += _render_prices(r["pricing"])
    lines.append(f"projected total ${_f(r['projected_total_usd'], 2)}; projected lab time "
                 f"{_f(r['projected_lab_hours'], 1)} h")
    for k, v in r["stop_rules"].items():
        lines.append(f"  stop rule {k}: {'FIRES' if v['fires'] else 'ok'}")
    if r.get("stamp"):
        lines.append(f"** {r['stamp']} **")
    lines.append(r["decision"])
    return "\n".join(lines) + "\n"


def _render_prices(p: dict) -> list[str]:
    out = [f"prices used: {p['basis']} ({p['rule']})"]
    for m, x in p["models"].items():
        pr = x.get("study_usd_per_1m") if x["basis"] == "study" else x.get("recorded_usd_per_1m")
        txt = (f"in {_f(pr['input'])}, out {_f(pr['output'])}, cached {_f(pr['cached_input'])} USD/1M"
               if pr else "price not in the inputs (recorded cost_usd as metered)")
        out.append(f"  {m}: {x['basis']}, {txt}"
                   + (f"; {x['calls']} call(s), {x['earlier_hop_calls']} earlier hop(s)" if "calls" in x else "")
                   + (" [--allow-recorded-price-for]" if x.get("allowed_by") else ""))
    for d in p.get("protocol_deviations") or []:
        out.append(f"  PROTOCOL DEVIATION: {d}")
    return out


def render_full(r: dict) -> str:
    g = r["gates"]
    L = ["# B121 analysis report", ""]
    if r.get("stamp"):
        L += [f"**{r['stamp']}**", ""]
    L += [f"**Verdict: {r['verdict']}**" + (f" -- {r['verdict_label']}" if r.get("verdict_label") else "")
          + (f" -- PROTOCOL DEVIATION: {r['verdict_protocol_deviation']}"
             if r.get("verdict_protocol_deviation") else "")
          + (f" ({r['verdict_note']})" if r["verdict_note"] else ""), "",
          f"- Plan sha256: `{r['plan_sha256']}`; bootstrap B={r['bootstrap']['B']}, seed "
          f"{r['bootstrap']['seed']}, {int(CI_LEVEL * 100)}% percentile intervals.",
          f"- Specs: {r['specs']}; included {r['included_specs']}; excluded {len(r['excluded_specs'])} "
          f"({_f(100 * r['excluded_share'], 1)}%), of which not isolated "
          f"{len(r['isolation_excluded_specs'])}, credential-cap 429 {len(r['credential_cap_dropped_specs'])}.",
          f"- Manual review pending (flagged, no manual verdict; excluded): "
          f"{len(r['manual_review_excluded_specs'])} spec(s)"
          + ("" if r["manual_columns_present"] else " -- manual_review/manual_verdict absent") + ".",
          f"- Unmapped failure rows: {len(r['unmapped_rows'])}; passed sessions with infra evidence "
          f"(excluded under all-sessions): {len(r['passed_sessions_with_infra_evidence'])}.",
          f"- §5a mechanical rule: verdict under `{r['mechanical_rule']['verdict']}`; "
          f"`{r['mechanical_rule']['sensitivity_view']}` is a sensitivity view (owner decision, §6.8).",
          f"- Orphan outcome rows in the window: flagged apps {r['orphan_outcome_rows']['flagged_apps'] or 'none'}; "
          f"§5.1 cross-check: " + ("mismatched arms " + str(r['s5_1_reconciliation']['mismatched_arms'])
                                  if r['s5_1_reconciliation']['checked'] else "not done (no input given)") + ".",
          f"- Validity rules fired: {', '.join(r['validity_rules_fired']) or 'none'}.",
          f"- Constraint violations: {len(r['constraint_violations']['violations'])}.", "",
          "## Prices used", "", "```", *_render_prices(r["pricing"]), "```", "",
          f"## Gates ({'study prices' if r['verdict_cost_basis'] == 'study' else 'recorded cost'})", "",
          "| | point | 90% interval | pass |", "|---|---|---|---|"]
    if g.get("specs"):
        L += [f"| Gate 1: s_D - s_A (pp) | {_f(g['gate1']['D_minus_A_pp'], 2)} | "
              f"{_f(g['gate1']['ci90_pp'][0], 2)} .. {_f(g['gate1']['ci90_pp'][1], 2)} | {g['gate1']['pass']} |",
              f"| Gate 2: V (USD/task) | {_f(g['gate2']['V_usd_per_task'])} | "
              f"{_f(g['gate2']['ci90_usd'][0])} .. {_f(g['gate2']['ci90_usd'][1])} | {g['gate2']['pass']} |",
              f"| implied k | {_f(g['implied_k']['point'])} | {_f(g['implied_k']['ci90'][0])} .. "
              f"{_f(g['implied_k']['ci90'][1])} | reported |",
              "", f"Break-even value of a success: {_f(g['break_even_value_usd'])} USD."]
        if r.get("v_lb_ambiguous_upper_cost") is not None or "v_lb_ambiguous_upper_cost" in g["gate2"]:
            L += ["", f"Gate 2 counts as passed only if BOTH V lower bounds are above 0: primary "
                  f"{_f(g['gate2']['ci90_usd'][0])}, and {_f(r['v_lb_ambiguous_upper_cost'])} with each of the "
                  f"{r['pricing']['ambiguous_hop_calls']} ambiguous-hop call(s) (a failed hop's model also "
                  "served; review M-2) at its larger plausible study cost."]
    L += ["", "## Sensitivity views (do not change the verdict)", "",
          "| view | s_D - s_A (pp) | V lower | verdict if used |", "|---|---|---|---|"]
    for k, v in r["sensitivity"]["views"].items():
        if v.get("specs"):
            L.append(f"| {k} ({r['sensitivity']['view_cost_basis'][k]} cost) | "
                     f"{_f(v['gate1']['D_minus_A_pp'], 2)} | {_f(v['gate2']['ci90_usd'][0])} | "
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
    p.add_argument("--seed", type=int,
                   help="the pre-registered plan seed, int(main_sha[:8], 16) at the freeze; required "
                        "in full mode (the export's `seed` column is not assumed to be it)")
    p.add_argument("--expect-plan-sha256", help="fail unless the export's plan_sha256 equals this")
    p.add_argument("--usage-export", help="§5.1: usage_records CSV (application_id, cost_usd)")
    p.add_argument("--token-spend", help="§5.1: JSON {app_id or arm: spent_usd} per study token")
    p.add_argument("--replicates", type=int, default=B_REPLICATES, help=argparse.SUPPRESS)
    p.add_argument("--n-specs", type=int, default=N_SPECS, help="frozen spec count to project to")
    p.add_argument("--calibration-spent", type=float, default=0.0,
                   help="USD already spent on calibration tokens (trial projection)")
    p.add_argument("--exclude-trial", action="store_true",
                   help="full mode: do not pool the trial label (the trial was void, §6.2)")
    p.add_argument("--trial-label", default=TRIAL_LABEL, help=f"trial run label (default {TRIAL_LABEL})")
    p.add_argument("--run-label", default=RUN_LABEL, help=f"full-run label (default {RUN_LABEL})")
    p.add_argument("--stopped-early-on-budget", action="store_true",
                   help="full mode: the owner stopped the run on budget; analyse as partial")
    p.add_argument("--mechanical-rule", choices=MECHANICAL_RULES, default="all-sessions",
                   help="full mode: which sessions the §5a mechanical rule reads (protocol §6.8, "
                        "the owner chose all-sessions, the default). The chosen rule gives the verdict; the other is a "
                        "sensitivity view. IGNORED in trial mode, which always uses all-sessions: "
                        "failed-only would let D's and B's outcomes move the excluded total.")
    p.add_argument("--study-price", action="append", metavar="MODEL=IN,OUT[,CACHED]",
                   help="declared study price, USD per 1M tokens (repeatable); with any given, every "
                        "cost the views and gates use is recomputed from recorded tokens")
    p.add_argument("--study-prices", metavar="prices.json",
                   help='study prices as JSON {"MODEL": {"input": IN, "output": OUT, "cached_input": C}}')
    p.add_argument("--allow-recorded-price-for", action="append", metavar="MODEL",
                   help="keep this served model's recorded cost_usd when study prices are given "
                        "(repeatable); without it an unpriced served model refuses (exit 2)")
    p.add_argument("--override-study-prices", action="store_true",
                   help="allow a --study-price (or --allow-recorded-price-for) that departs from the "
                        "protocol's pinned price; stamped as a protocol deviation")
    p.add_argument("--recorded-cost-primary", action="store_true",
                   help="full mode: give the verdict on recorded cost instead of the pinned study "
                        f"prices; the report labels it {RECORDED_PRIMARY_LABEL!r}")
    p.add_argument("--live-price", action="append", metavar="MODEL=IN,OUT[,CACHED]",
                   help="the live price a model was metered at, USD per 1M (repeatable); used for the "
                        "multi-hop correction where --config-snapshot lacks a complete price, and "
                        "required then")
    p.add_argument("--allow-missing-isolation", action="store_true",
                   help=f"score without the {ISOLATION_COLUMN} column; stamps the report")
    return p


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    try:
        rows = load_devfoundry(args.devfoundry)
        info = validate_rows(rows, allow_missing_isolation=args.allow_missing_isolation, mode=args.mode)
        labels = (args.trial_label,) if args.mode == "trial" else (
            (args.run_label,) if args.exclude_trial else (args.trial_label, args.run_label))
        all_rows = rows
        rows, ignored = select_rows(rows, labels, mode=args.mode)
        if args.expect_plan_sha256 and rows[0]["plan_sha256"] != args.expect_plan_sha256:
            raise InputError(f"plan_sha256 {rows[0]['plan_sha256']!r} != expected "
                             f"{args.expect_plan_sha256!r}")
        if args.mode == "full" and args.seed is None:
            raise InputError("--seed is required in full mode: the pre-registered plan seed "
                             "(int(main_sha[:8], 16) at the freeze, protocol §3)")
        records, warnings = load_export(args.outcomes)
        usage = load_usage(args.usage_export) if args.usage_export else None
        spend = load_token_spend(args.token_spend) if args.token_spend else None
        pricing = load_study_prices(args)
        live_flags: dict[str, dict] = {}
        for text in args.live_price or []:
            m, lp = parse_study_price(text, flag="--live-price")
            if m in live_flags and live_flags[m] != lp:
                raise InputError(f"live price for {m!r} given twice with different values")
            live_flags[m] = lp
    except (IsolationMissing, PricingRefused) as exc:
        print(f"b121_analysis: {exc}", file=sys.stderr)
        return 2
    except InputError as exc:
        print(f"b121_analysis: {exc}", file=sys.stderr)
        return 1
    except (OSError, ValueError, KeyError) as exc:
        print(f"b121_analysis: input error: {exc}", file=sys.stderr)
        return 1
    meta = {"plan_sha256": rows[0]["plan_sha256"], "seed": rows[0]["seed"], "ignored": ignored,
            "labels": list(labels), "all_rows": all_rows, "usage": usage, "spend": spend,
            "manual_columns": info["manual_columns"],
            "pricing": pricing, "live_flags": live_flags}
    if args.seed is not None and str(args.seed) != str(rows[0]["seed"]):
        meta["seed_note"] = (f"--seed {args.seed} differs from the export's seed column "
                             f"{rows[0]['seed']} (which may be DevFoundry's generator seed)")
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
    except PricingRefused as exc:
        print(f"b121_analysis: {exc}", file=sys.stderr)
        return 2
    except (InputError, KeyError, ValueError) as exc:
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
