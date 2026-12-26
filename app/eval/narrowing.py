"""B97: forecast a narrowing policy -- "calls matching X carry narrowing Y".

Offline, operator-run, file-based (`tests/eval/test_isolation.py`). Reads the
same exports and snapshots as the policy simulator and replays every row's
first routing decision twice on the snapshot AS EXPORTED:

- `current`  = the row as recorded, including the governance hint it carried
               (`simulate.recorded_hint`);
- `proposed` = the same, with the scenario's narrowing folded in on every row
               that matches X -- raise-only, through the real `build_context`
               (`merge_hints`), so a narrowing can only tighten.

X is any of: an application id (exact or glob), a recorded
`governance_state` (exact or glob), a workload slug, and/or a declared SHARE
-- a fraction of the otherwise-matching calls chosen by a hash of the
`request_id`, for a deployment that sends no hints yet. Y is any narrowing in
the B95 vocabulary (`app/policy/governance.py::NARROWINGS`); the scenario is
validated strictly and an unknown narrowing is an error, never dropped.

**This is a fixed-feature replay.** It says which endpoint and tier each
matched call would have been routed to, what that costs, which calls would be
rejected and why, and how much load lands on each on-prem endpoint -- on the
SAME recorded requests. It does NOT predict how a harness's trajectory would
change once its calls are narrowed (more retries, longer loops, a different
state mix): replaying anchor changes over task trajectories is the calling
harness's job. Everything read and written is content-free: ids, enums,
counts and numbers; a state label is matched against, never printed.
"""
from __future__ import annotations

import hashlib
import json
from collections import Counter
from dataclasses import dataclass
from fnmatch import fnmatchcase

from app.config.schema import Settings
from app.eval.outcomes import UNTAGGED_WORKLOAD, _round6
from app.eval.scenario import build_scenario, close_scenario
from app.eval.simulate import (
    RowResult, _agreement_line, _bucket_stats, _excluded_lines, _fidelity_notes, _group_by_app,
    _move_lines, _new_rejection_lines, _metrics_table, observed_latencies, _before_since,
    observed_effort_tokens, replay_state_lines, select_rows, simulate_row, summarize,
)
from app.policy.governance import GovernanceHint, GovernanceHintError, hint_from_record

SCHEMA_IN = "routeforge.narrowing-scenario/v1"
SCHEMA_OUT = "routeforge.narrowing-forecast/v1"
LABEL = "fixed-feature replay"
#: The state label a forecast hint carries on rows that recorded none.
FORECAST_STATE = "forecast"
TOP_ENDPOINT_MOVES = 20
_SHARE_SALT = "routeforge.b97.share:"
_TOP_KEYS = {"schema", "title", "match", "narrowing"}
_MATCH_KEYS = {"app", "state", "workload", "share"}

CAVEAT = (
    "**Fixed-feature replay -- a forecast of routing, not of outcomes.** Each matched call is\n"
    "re-decided through the real eligibility and routing code, on a frozen snapshot, with the\n"
    "scenario's narrowing added to whatever hint the call recorded. It reports where those same\n"
    "calls would have gone, what they would have cost and which would be rejected. It does not\n"
    "predict how a harness's trajectory would change once its calls are narrowed (more retries,\n"
    "longer loops, a different mix of states), and it does not predict task success or answer\n"
    "quality. Nothing here has been applied."
)


class NarrowingScenarioError(ValueError):
    """A scenario that does not load or validate (CLI exit 2)."""


@dataclass(frozen=True)
class NarrowingScenario:
    title: str | None
    apps: tuple[str, ...]            # globs; () = any app
    state: str | None                # glob over the RECORDED governance_state
    workload: str | None
    share: float | None              # (0, 1]
    hint: GovernanceHint             # the narrowing Y, labelled FORECAST_STATE

    @property
    def narrowing(self) -> tuple[str, ...]:
        return self.hint.narrowing

    def as_doc(self) -> dict:
        match: dict = {}
        if self.apps:
            match["app"] = list(self.apps)
        if self.state is not None:
            match["state"] = self.state
        if self.workload is not None:
            match["workload"] = self.workload
        if self.share is not None:
            match["share"] = self.share
        return {"title": self.title, "match": match, "narrowing": list(self.narrowing)}


def parse_scenario(doc) -> NarrowingScenario:
    """Strict validation of a `routeforge.narrowing-scenario/v1` document."""
    if not isinstance(doc, dict):
        raise NarrowingScenarioError("narrowing scenario must be a JSON object")
    if doc.get("schema") != SCHEMA_IN:
        raise NarrowingScenarioError(f"narrowing scenario schema must be {SCHEMA_IN!r}")
    unknown = sorted(set(doc) - _TOP_KEYS)
    if unknown:
        raise NarrowingScenarioError(f"unknown scenario key(s): {', '.join(unknown)}")
    title = doc.get("title")
    if title is not None and not isinstance(title, str):
        raise NarrowingScenarioError("title must be a string")
    match = doc.get("match")
    if not isinstance(match, dict):
        raise NarrowingScenarioError("match must be an object")
    unknown = sorted(set(match) - _MATCH_KEYS)
    if unknown:
        raise NarrowingScenarioError(
            f"unknown match key(s): {', '.join(unknown)}; allowed: {', '.join(sorted(_MATCH_KEYS))}")
    apps = match.get("app")
    if apps is None:
        apps = []
    elif isinstance(apps, str):
        apps = [apps]
    if not (isinstance(apps, list) and all(isinstance(a, str) and a for a in apps)):
        raise NarrowingScenarioError("match.app must be a non-empty string or a list of them")
    for key in ("state", "workload"):
        v = match.get(key)
        if v is not None and not (isinstance(v, str) and v):
            raise NarrowingScenarioError(f"match.{key} must be a non-empty string")
    share = match.get("share")
    if share is not None and (isinstance(share, bool) or not isinstance(share, (int, float))
                              or not 0.0 < float(share) <= 1.0):
        raise NarrowingScenarioError("match.share must be a number in (0, 1]")
    if not apps and match.get("state") is None and match.get("workload") is None and share is None:
        raise NarrowingScenarioError(
            "match is empty: name an app, a state, a workload or a share (use app \"*\" "
            "to mean every call)")
    narrowing = doc.get("narrowing")
    if not isinstance(narrowing, list) or not narrowing:
        raise NarrowingScenarioError("narrowing must be a non-empty list, e.g. "
                                     "[\"placement=onprem_only\"]")
    try:
        hint = hint_from_record(FORECAST_STATE, narrowing)
    except GovernanceHintError as exc:
        raise NarrowingScenarioError(f"narrowing: {exc}") from exc
    if not hint.narrowing:
        raise NarrowingScenarioError("narrowing names no narrowing")
    return NarrowingScenario(title, tuple(apps), match.get("state"), match.get("workload"),
                             float(share) if share is not None else None, hint)


def load_scenario(path: str) -> tuple[NarrowingScenario, str]:
    """`(scenario, sha256 of the file)`."""
    try:
        raw = open(path, "rb").read()
        doc = json.loads(raw)
    except (OSError, ValueError) as exc:
        raise NarrowingScenarioError(f"{path}: {exc}") from exc
    return parse_scenario(doc), hashlib.sha256(raw).hexdigest()


def share_hit(request_id: str, share: float) -> bool:
    """Deterministic sampling: True for the same `request_id`s on every run and
    machine. Nested -- every call chosen at a share is also chosen at a larger
    one."""
    digest = hashlib.sha256((_SHARE_SALT + request_id).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big") / 2 ** 64 < share


def matches(scn: NarrowingScenario, row: dict) -> bool:
    """Does X match this row? Every stated criterion must hold."""
    if scn.apps and not any(fnmatchcase(row["application_id"], g) for g in scn.apps):
        return False
    if scn.state is not None:
        state = row.get("governance_state")
        if state is None or not fnmatchcase(state, scn.state):
            return False
    if scn.workload is not None and (row.get("workload") or UNTAGGED_WORKLOAD) != scn.workload:
        return False
    return scn.share is None or share_hit(row["request_id"], scn.share)


async def forecast(records: list[dict], snapshot: dict, scn: NarrowingScenario, *,
                   base: Settings, since=None
                   ) -> tuple[list[RowResult], dict[str, int], set[str]]:
    """Replay every selectable row under both arms. Returns the results, the
    exclusion counts and the `request_id`s that matched X."""
    scenario = await build_scenario(snapshot, base=base)
    try:
        window = [r for r in records if not _before_since(r, since)]
        observed = observed_latencies(window)
        # B81 step 2a: a row whose replayed effort differs from the record is
        # priced from the window's observed (model, level) completion tokens;
        # the counts reach the report through `summarize` -> `rows_block`.
        effort_tokens = observed_effort_tokens(window)
        rows, excluded = select_rows(records, set(scenario.apps), since=since)
        matched = {r["request_id"] for r in rows if matches(scn, r)}
        results = [RowResult(row,
                             simulate_row(scenario, row, observed,
                                          effort_tokens=effort_tokens),
                             simulate_row(scenario, row, observed,
                                          extra_hint=scn.hint if row["request_id"] in matched
                                          else None, effort_tokens=effort_tokens))
                   for row in rows]
    finally:
        await close_scenario(scenario)
    return results, excluded, matched


def _moved(r: RowResult) -> bool:
    return r.current.model != r.proposed.model


def _pairs(results: list[RowResult], field: str) -> list[dict]:
    """from -> to counts of `field` (model or tier) over the rows whose
    ENDPOINT moved -- so a mid-tier cloud call moving to a mid-tier on-prem
    endpoint shows as mid -> mid under "by tier"."""
    counts: Counter = Counter()
    for r in results:
        if _moved(r):
            counts[(getattr(r.current, field) or "(rejected)",
                    getattr(r.proposed, field) or "(rejected)")] += 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))
    return [{"from": f, "to": t, "count": n} for (f, t), n in ranked]


def _onprem_load(results: list[RowResult]) -> dict:
    """Calls and tokens each ON-PREM endpoint would carry, per arm, over every
    simulated row (an endpoint's load is everything routed to it, matched or
    not)."""
    out: dict[str, dict] = {}
    for arm in ("current", "proposed"):
        load: dict[str, dict] = {}
        for r in results:
            a = getattr(r, arm)
            if a.outcome != "routed" or a.provider != "onprem":
                continue
            slot = load.setdefault(a.model, {"calls": 0, "tokens": 0})
            slot["calls"] += 1
            slot["tokens"] += (a.prompt_tokens or 0) + (a.completion_tokens or 0)
        out[arm] = dict(sorted(load.items()))
    return out


def forecast_doc(results: list[RowResult], excluded: dict[str, int], matched: set[str],
                 scn: NarrowingScenario, *, inputs: dict) -> dict:
    """The deterministic `narrowing.json` document."""
    full = {**inputs, "scenario": scn.as_doc()}
    doc = summarize(results, excluded, inputs=full, edits={"narrowing_scenario": scn.as_doc()})
    doc["forecast_id"] = doc.pop("simulation_id")
    sub = [r for r in results if r.row["request_id"] in matched]
    by_endpoint = _pairs(results, "model")
    extra = {
        "schema": SCHEMA_OUT,
        "label": LABEL,
        "scenario": scn.as_doc(),
        "matched": {"rows": len(sub),
                    "by_app": {a: len(rs) for a, rs in sorted(_group_by_app(sub).items())},
                    "totals": _bucket_stats(sub)},
        "routes_moved": {"count": sum(1 for r in results if _moved(r)),
                         "by_endpoint": by_endpoint[:TOP_ENDPOINT_MOVES],
                         "by_endpoint_truncated": len(by_endpoint) > TOP_ENDPOINT_MOVES,
                         "by_tier": _pairs(results, "tier")},
        "onprem_load": _onprem_load(results),
    }
    doc.update(_round6(extra))
    return doc


def _load_lines(load: dict) -> list[str]:
    names = sorted(set(load["current"]) | set(load["proposed"]))
    if not names:
        return ["No on-prem endpoint carries a routed call in either arm."]
    lines = ["| endpoint | calls (current) | calls (proposed) | tokens (current) "
             "| tokens (proposed) |", "|---|---|---|---|---|"]
    zero = {"calls": 0, "tokens": 0}
    for n in names:
        c, p = load["current"].get(n, zero), load["proposed"].get(n, zero)
        lines.append(f"| {n} | {c['calls']} | {p['calls']} | {c['tokens']} | {p['tokens']} |")
    return lines


def render_forecast(doc: dict) -> str:
    """The `report.md` document: caveat first, then what was asked, what
    moved, what is newly rejected (with its conflicting core), on-prem load
    and cost."""
    scn = doc["scenario"]
    lines = ["> " + line for line in CAVEAT.split("\n")]
    lines.append("")
    title = f" ({scn['title']})" if scn.get("title") else ""
    lines += [f"# Narrowing forecast{title} -- {LABEL}", ""]
    lines.append("**Scenario.** Calls matching "
                 + (", ".join(f"{k}={','.join(v) if isinstance(v, list) else v}"
                             for k, v in sorted(scn["match"].items())) or "(all)")
                 + " carry: " + ", ".join(scn["narrowing"]) + ".")
    m = doc["matched"]
    lines += ["", f"matched {m['rows']} of {doc['rows']['simulated']} simulated rows"
              + (" (" + ", ".join(f"{a}: {n}" for a, n in m["by_app"].items()) + ")"
                 if m["by_app"] else "") + ".", ""]
    if m["rows"] == 0:
        lines += ["> **Note:** no row matched, so nothing moved. Check the match against what "
                  "the export records (`governance_state` is null on a call that sent no hint "
                  "-- use a declared share or an app/workload match for those).", ""]
    baseline = doc["baseline"]
    lines += [_agreement_line(baseline), ""]
    for line in replay_state_lines(baseline):
        lines += [line, ""]
    for note in _fidelity_notes(baseline, doc["rows"]):
        lines += [f"> **Note:** {note}", ""]

    lines += ["## Routes moved", "",
              f"{doc['routes_moved']['count']} of {doc['rows']['simulated']} rows changed "
              "endpoint (including to or from a rejection).", "", "**By endpoint**"
              + (f" (top {TOP_ENDPOINT_MOVES} of the moved pairs; the table sums to less than "
                 "the count)" if doc["routes_moved"].get("by_endpoint_truncated") else ""), ""]
    lines += _move_lines(doc["routes_moved"]["by_endpoint"])
    lines += ["", "**By tier**", ""] + _move_lines(doc["routes_moved"]["by_tier"])
    lines += ["", "## New rejections", ""] + _new_rejection_lines(doc["new_rejections"])
    lines += ["", "## On-prem load per endpoint", ""] + _load_lines(doc["onprem_load"])
    lines += ["", "## Cost and headline -- matched calls", ""]
    lines += _metrics_table(m["totals"])
    lines += ["", "## Cost and headline -- every simulated call", ""]
    lines += _metrics_table(doc["totals"])
    lines += ["", "## Excluded rows", ""] + _excluded_lines(doc["rows"]["excluded"])
    return "\n".join(lines) + "\n"
