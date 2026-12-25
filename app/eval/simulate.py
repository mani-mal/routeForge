"""Policy simulator replay engine (P3a, spec §7): offline, operator-run.

Replays each recorded P2b-2 outcome row's **first routing decision** through
the real serving code -- `build_context` -> `feasible_set` ->
`Router.select` -- plus the gateway's deterministic context-window overflow
re-selection (P3c-2), under **both** arms:

- `current`  = the config snapshot as exported;
- `proposed` = the snapshot with a policy proposal applied.

Both arms are simulated, so the headline diff is always simulated-vs-simulated
and drift since the export window affects both sides equally. Nothing here
touches the network or a deployment database: each scenario owns a scratch
in-memory SQLite registry (`app/eval/scenario.py`) and a frozen signal
reading shared by both arms.

Deliberate non-goals (spec §2):
- no live dry-run of an admin write;
- no explanation of why a proposal rejects (P3b), no shadow prices or
  uncertainty ranges (P3c);
- no re-running PII detection -- recorded entity TYPES are replayed as-is;
- no daily-spend / RPM admission simulation;
- no confidence-escalation replay, and no failover beyond what the row
  itself records -- the first decision, the overflow re-selection that is a
  pure function of declared data, and (B70 item 5 / B71 item 3) the row's
  RECORDED endpoint state: the circuits its first decision recorded open
  (`recorded_open_circuits`) and the endpoints its attempt chain records as
  failed (`recorded_failures`). Both are honoured identically in both arms,
  per row; nothing is inferred for an endpoint the row says nothing about.

Only `NoEligibleCandidate` and `ContextWindowExceeded` are recorded as
rejections. Any other exception propagates: a simulator bug must surface,
never be recorded as a rejected request.
"""
from __future__ import annotations

import hashlib
import json
import math
import statistics
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone

from app.config.schema import Settings
from app.errors import ContextWindowExceeded, NoEligibleCandidate
from app.eval.outcomes import UNTAGGED_WORKLOAD, _fmt, _mean, _nearest_rank, _round6
from app.eval.proposal import apply_proposal
from app.eval.scenario import Scenario, build_scenario, close_scenario
from app.models import REASONING_EFFORTS, Entity
from app.policy.context import build_context
from app.policy.feasible import CIRCUIT_OPEN, feasible_set
from app.policy.governance import (
    GovernanceHint, GovernanceHintError, hint_from_record, merge_hints,
)
from app.routing.pricing import price_call
from app.routing.router import complexity_tier, expected_output_tokens

SIMULATED_STATUSES = frozenset({"ok", "backend_failed", "verify_failed",
                                "no_eligible", "context_overflow"})

#: Statuses serving writes that replay deliberately skips (B78). A `cancelled`
#: row has no routing decision to compare (the client left mid-request), so it
#: is counted under `unknown_status` and never simulated: replay agreement and
#: every arm's figures keep their meaning.
#: The content guard's two statuses are refused in step 2, before any routing
#: decision, so there is nothing for an arm to reproduce either.
#: `at_capacity` (B82) is transient endpoint load, which replay does not model.
NOT_REPLAYED_STATUSES = frozenset({"cancelled", "content_blocked",
                                   "content_guard_unavailable", "at_capacity"})

#: The outcome each status's FIRST routing decision had (B60), which is what an
#: arm's `outcome` is compared with. `verify_failed` and `backend_failed` were
#: routed -- a model was chosen, and step 9 or the backend failed afterwards.
#: `no_eligible` is always a first-decision rejection. `context_overflow` was
#: refused for size on every attempt; replay models that as a `context_window`
#: rejection. tests/eval/test_replay_rejections.py pins this table to
#: `app/apps/outcomes.py::STATUSES`, so a new status must be given a class.
RECORDED_OUTCOME = {"ok": "routed", "verify_failed": "routed", "backend_failed": "routed",
                    "no_eligible": "rejected", "context_overflow": "rejected"}

# `before_since` is checked first, so a row older than `--since` never reaches
# the other checks (P3c-2 spec §6). `missing_routing_tokens` (B60) is checked
# last: only a well-formed row of a known app can be "well-formed but unsized".
EXCLUSION_REASONS = ("before_since", "cache_hit", "unknown_status", "unknown_app",
                     "missing_features", "missing_routing_tokens")


@dataclass(frozen=True)
class ArmResult:
    outcome: str                  # "routed" | "rejected"
    model: str | None
    provider: str | None
    tier: str | None
    eligible: tuple[str, ...]     # policy-eligible names (feasible_set), sorted
    reject_codes: tuple[str, ...] # sorted, empty when routed
    cost_usd: float | None
    latency_ms: float | None
    latency_source: str | None    # "proposal" | "observed" | "signal" | "tier_default"
    quality: float | None
    quality_source: str | None
    core: tuple[str, ...] = ()       # P3b: NoEligibleCandidate.core.ids(), () when routed
    core_state: tuple[str, ...] = () # P3b: NoEligibleCandidate.core.state_ids(), () when routed
    # P3c-2: True when `workload.token_scale` shrank a row whose recorded
    # complexity was saturated, so its new complexity is an estimate.
    complexity_estimated: bool = False
    # P3c-2 spec §5: every model this arm selected, in order -- the picks
    # that overflowed their declared context window or (B71 item 3) failed as
    # the row records, then (when routed) the one served. `attempted[0]` is
    # the first routing decision.
    attempted: tuple[str, ...] = ()
    # P3c-3: the calibration set a `calibrated` quality came from
    # (`QualityScore.set_id`), None for every other source. It lets
    # `app/eval/uncertainty.py` find that score's posterior.
    quality_set_id: str | None = None
    # P3c-4: the token counts this arm priced the routed call at -- the
    # (scaled) prompt count and the completion count handed to `price_call`.
    # None when the arm rejected the row. `app/eval/capacity.py` sums them
    # into an endpoint's token demand. Serialised nowhere.
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # B71 item 3: the picks in `attempted` that the row's own attempt chain
    # records as FAILED (`recorded_failures`), in order. Each was excluded
    # and the router re-selected, as the live gateway's failover does. Never
    # costed: a failed call bills nothing.
    failed: tuple[str, ...] = ()
    # B81 step 2a: the reasoning effort the arm's served decision chose
    # (`RoutingDecision.effort`): `effort_sent` is the level on the wire (a
    # client's or the router's), None when nothing is sent; `effort_source`
    # is `client | router | none`, None when the arm rejected the row.
    # `effort_estimated`: the replayed level differs from the recorded one and
    # the completion count is the observed p50 of (model, level) -- an
    # estimate. `effort_unpriced`: it differs, but too few rows recorded that
    # pair, so the recorded count stands. Never both.
    effort_sent: str | None = None
    effort_source: str | None = None
    effort_estimated: bool = False
    effort_unpriced: bool = False
    # The decision's effort reason code (`EFFORT_REASONS`), None when the arm
    # rejected the row or the ceiling is off; and whether the arm's level
    # differs from `recorded_effort(row)` (False when the arm rejected).
    effort_reason: str | None = None
    effort_changed: bool = False

    @property
    def overflow_hops(self) -> int:
        """Picks excluded because prompt + output exceeded their window."""
        served = 1 if self.outcome == "routed" else 0
        return max(0, len(self.attempted) - served - len(self.failed))

    @property
    def first_decision_routed(self) -> bool:
        """True when the arm's FIRST routing decision picked a model: it was
        served, or (B71 item 3) every pick failed as recorded and the chain
        ran out -- the live `backend_failed` shape, whose first decision was
        routed too (`RECORDED_OUTCOME`)."""
        return self.outcome == "routed" or (self.reject_codes == (BACKEND_FAILED,)
                                            and bool(self.attempted))


@dataclass(frozen=True)
class RowResult:
    row: dict
    current: ArmResult
    proposed: ArmResult


def recorded_hint(row: dict) -> GovernanceHint | None:
    """The governance hint a row RECORDS (B95: `governance_state` +
    `governance_narrowing`), rebuilt through the same strict parser the
    header goes through; None when the call sent no hint. A state with a null
    narrowing (never written, but tolerated) is a state-only hint. Raises
    `GovernanceHintError` for a malformed record -- `_has_features` turns that
    into a counted `missing_features` exclusion, so replay never sees one."""
    state = row.get("governance_state")
    if state is None:
        return None
    return hint_from_record(state, row.get("governance_narrowing") or [])


def _valid_hint(row: dict) -> bool:
    state = row.get("governance_state")
    if state is not None and not (isinstance(state, str) and state):
        return False
    narrowing = row.get("governance_narrowing")
    if narrowing is not None and not _is_str_list(narrowing):
        return False
    if state is None and narrowing:
        return False                    # a narrowing with no hint to carry it
    try:
        recorded_hint(row)
    except GovernanceHintError:
        return False
    return True


def _is_str_list(value) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _valid_ts(ts) -> bool:
    if ts is None:
        return True
    if not isinstance(ts, str):
        return False
    try:
        _parse_ts(ts)
    except ValueError:
        return False
    return True


def _has_features(row: dict) -> bool:
    """Every field replay and the summary read is present and well-typed:
    a malformed export row is counted under `missing_features`, never a
    `KeyError`/`ValueError` traceback (spec §8: bad input is exit 2 or a
    counted exclusion, not a crash)."""
    return (isinstance(row.get("request_id"), str) and bool(row["request_id"])
            and _is_number(row.get("complexity"))
            and _is_number(row.get("prompt_tokens"))
            and (row.get("completion_tokens") is None or _is_number(row["completion_tokens"]))
            and (row.get("detected_entity_types", ...) is None
                 or _is_str_list(row.get("detected_entity_types")))
            and (row.get("workload") is None or isinstance(row["workload"], str))
            and (row.get("attempts") is None or _is_str_list(row["attempts"]))
            # B55: absent (an export from before the columns existed) or null
            # means unpinned / no client cap.
            and (row.get("requested_model") is None
                 or (isinstance(row["requested_model"], str) and bool(row["requested_model"])))
            and (row.get("max_tokens") is None
                 or (isinstance(row["max_tokens"], int)
                     and not isinstance(row["max_tokens"], bool)
                     and row["max_tokens"] > 0))
            # B60: absent (an export from before the column existed) or null
            # (a cache hit) means "not recorded"; a recorded count is an int.
            and (row.get("routing_tokens") is None
                 or (isinstance(row["routing_tokens"], int)
                     and not isinstance(row["routing_tokens"], bool)
                     and row["routing_tokens"] >= 0))
            # B81: absent (an export from before B81) or null means no
            # effort was sent; otherwise one of the SDK's levels.
            and (row.get("reasoning_effort") is None
                 or (isinstance(row["reasoning_effort"], str)
                     and row["reasoning_effort"] in REASONING_EFFORTS))
            # B97: absent (an export from before B95) or null means no hint.
            and _valid_hint(row)
            and _valid_ts(row.get("ts")))


def _unsized(row: dict) -> bool:
    """True for a well-formed row that records no size at all (B60): it was
    not served (`status != "ok"`), it has no `routing_tokens`, and its
    `prompt_tokens` is 0 because no backend answered. That is a rejected or
    failed row written before `routing_tokens` existed. Replaying it would
    replay an EMPTY prompt -- which fits any budget and any context window --
    so it is excluded and counted instead. Call only after `_has_features`."""
    return (row["status"] != "ok" and row.get("routing_tokens") is None
            and row["prompt_tokens"] == 0)


def parse_since(text: str) -> datetime:
    """A `--since` value as an aware UTC datetime. Accepts what
    `datetime.fromisoformat` accepts plus a trailing `Z`; a value with no
    offset is read as UTC. Raises `ValueError` on anything else."""
    return _utc(_parse_ts(text))


def _utc(ts: datetime) -> datetime:
    """`ts` as an aware UTC datetime; a naive value is read as UTC."""
    if ts.tzinfo is None:
        return ts.replace(tzinfo=timezone.utc)
    return ts.astimezone(timezone.utc)


def _before_since(row: dict, since: datetime | None) -> bool:
    """True when `row` carries a parseable `ts` strictly before `since`. A
    row with no usable `ts` is never `before_since` -- `select_rows` counts
    it under `missing_features` instead when a cut was asked for."""
    ts = row.get("ts")
    if since is None or not isinstance(ts, str):
        return False
    try:
        return _utc(_parse_ts(ts)) < since
    except ValueError:
        return False


def select_rows(records: list[dict], app_ids: set[str], *,
                since: datetime | None = None) -> tuple[list[dict], dict[str, int]]:
    """The rows to simulate, sorted by `(ts, request_id)`, plus a count per
    exclusion reason. Every excluded row is counted under exactly one reason
    (first match, in `EXCLUSION_REASONS` order) -- never silently dropped.
    `before_since` (P3c-2) is a row whose `ts` is strictly before `since`;
    with a `since`, a row that has no `ts` cannot be placed in the window and
    is counted under `missing_features`.
    `missing_features` covers a missing or mistyped `request_id`,
    `complexity`, `prompt_tokens`, `completion_tokens`, `workload`,
    `attempts`, `ts`, or `detected_entity_types` (list of strings, or null
    -- but the key must be present), and a mistyped `requested_model`
    (non-empty string or null) or `max_tokens` (int > 0 or null). Those two
    (B55) may be ABSENT: an export from before they were recorded replays
    unpinned at the default output estimate. A mistyped `routing_tokens`
    (B60: int >= 0, null or absent) is `missing_features` too.
    `missing_routing_tokens` (B60) is a well-formed row that records no size
    (`_unsized`): never simulated as an empty prompt."""
    excluded = {reason: 0 for reason in EXCLUSION_REASONS}
    kept: list[dict] = []
    for row in records:
        status = row.get("status")
        app_id = row.get("application_id")
        if _before_since(row, since):
            excluded["before_since"] += 1
        elif row.get("cache_hit"):
            excluded["cache_hit"] += 1
        elif not isinstance(status, str) or status not in SIMULATED_STATUSES:
            excluded["unknown_status"] += 1
        elif not isinstance(app_id, str) or app_id not in app_ids:
            excluded["unknown_app"] += 1
        elif not _has_features(row) or (since is not None and row.get("ts") is None):
            excluded["missing_features"] += 1
        elif _unsized(row):
            excluded["missing_routing_tokens"] += 1
        else:
            kept.append(row)
    kept.sort(key=lambda r: (r.get("ts") or "", r["request_id"]))
    return kept, excluded


def _is_number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def observed_latencies(records: list[dict]) -> dict[str, float]:
    """Median observed `latency_ms` per model, over `ok` rows the model served
    on a single, first attempt -- the only rows whose latency is that one
    model's alone (a failover row's latency includes the failed attempts)."""
    samples: dict[str, list[float]] = {}
    for row in records:
        attempts = row.get("attempts") or []
        if row.get("status") != "ok" or not _is_str_list(attempts) or len(attempts) != 1:
            continue
        if row.get("chosen") != attempts[0] or not _is_number(row.get("latency_ms")):
            continue
        samples.setdefault(attempts[0], []).append(float(row["latency_ms"]))
    return {model: float(statistics.median(vals)) for model, vals in samples.items()}


#: B81 step 2a: the fewest recorded rows of one (model, effort) pair whose p50
#: completion count replay will price a changed effort at. Fewer, and the row
#: keeps its recorded count and is counted `effort_unpriced` (plan ruling).
EFFORT_MIN_SAMPLES = 20


def recorded_effort(row: dict) -> str | None:
    """The reasoning effort the row's served call was SENT (B81 step 2a). A
    client's own value (`reasoning_effort`) is always what was sent -- it is
    never changed, and a deployment with the ceiling off records it nowhere
    else -- so it wins. Otherwise the router's `reasoning_effort_sent`. A row
    from before step 2a has neither column and reads None: the model's
    default, which is what such a request was sent."""
    client = row.get("reasoning_effort")
    if client is not None:
        return client
    sent = row.get("reasoning_effort_sent")
    return sent if isinstance(sent, str) else None


def observed_effort_tokens(records: list[dict], *, min_samples: int = EFFORT_MIN_SAMPLES
                           ) -> dict[tuple[str, str | None], int]:
    """The p50 (`median_low`, a recorded value) `completion_tokens` per
    `(chosen, effort sent)`, over `ok` rows the model served on a single,
    first attempt -- the only rows whose completion count is that one call's
    (an escalated row sums two calls). The effort is `recorded_effort`; None
    is the model's default. Only pairs with at least `min_samples` rows."""
    samples: dict[tuple[str, str | None], list[int]] = {}
    for row in records:
        attempts = row.get("attempts") or []
        if row.get("status") != "ok" or row.get("cache_hit"):
            continue
        if not _is_str_list(attempts) or len(attempts) != 1 or row.get("chosen") != attempts[0]:
            continue
        tokens = row.get("completion_tokens")
        if not _is_number(tokens):
            continue
        samples.setdefault((attempts[0], recorded_effort(row)), []).append(int(tokens))
    return {key: int(statistics.median_low(vals)) for key, vals in samples.items()
            if len(vals) >= min_samples}


def _rejected(eligible: tuple[str, ...], codes: tuple[str, ...], *,
              core: tuple[str, ...] = (), core_state: tuple[str, ...] = (),
              complexity_estimated: bool = False,
              attempted: tuple[str, ...] = (),
              failed: tuple[str, ...] = ()) -> ArmResult:
    return ArmResult("rejected", None, None, None, eligible, codes,
                     None, None, None, None, None, core, core_state,
                     complexity_estimated=complexity_estimated, attempted=attempted,
                     failed=failed)


#: The reject code of an arm whose every pick failed as the row records
#: (B71 item 3) -- live, the exhausted 502 (`backend_failed`).
BACKEND_FAILED = "backend_failed"


def recorded_open_circuits(row: dict) -> frozenset[str]:
    """The endpoints the row's FIRST routing decision excluded because the
    step-7 breaker held their circuit open (B70 item 5): every `rejected`
    entry with code `circuit_open`. That is all a row records of breaker
    state -- the open candidates of the tier the router served from (or
    stepped down from); an open circuit elsewhere, or a bypassed one
    (`circuit_bypass`), is not named. A malformed `rejected` reads as none."""
    rejected = row.get("rejected")
    if not isinstance(rejected, list):
        return frozenset()
    return frozenset(r["name"] for r in rejected
                     if isinstance(r, dict) and r.get("code") == CIRCUIT_OPEN
                     and isinstance(r.get("name"), str) and r["name"])


def recorded_failures(row: dict) -> frozenset[str]:
    """The endpoints the row's attempt chain records as FAILED on this
    request (B71 item 3), which replay then treats as failing on this row in
    both arms.

    - A row with `backend_errors` (B117): every entry's `model`, except a
      `context_overflow` one -- a size refusal depends on the request's size,
      which a `token_scale` assumption changes; replay keeps predicting it
      from the declared `context_window` (docs/reference/policy-simulator.md
      §6) instead of replaying it.
    - A row from before B117 that is `backend_failed`: nothing was served,
      so every attempt is read as failed. `backend_errors` is then null or
      absent -- the admin export writes every column, so a pre-B117 row
      exports it as null. (Rare over-read: the gateway can exhaust on the
      failover cap after a served answer when a later escalation hop keeps
      failing, so one of those attempts may have answered.) A post-B117
      `backend_failed` row always carries its list.
    - Anything else -- a pre-B117 `ok` row included, whose extra attempts may
      be confidence escalations rather than failures -- reads as no failure.
      Only a failure the row states is honoured; none is inferred."""
    errors = row.get("backend_errors")
    if isinstance(errors, list):
        # B81 step 2a: an entry marked `effort_escalation` is the failed
        # effort-first re-send to the model that had just served -- whose
        # answer was kept. It is no failover, and that model did serve: never
        # replayed as failing. Only the explicit marker counts; an unmarked
        # entry (every row from before step 2a) is honoured as before.
        return frozenset(e["model"] for e in errors
                         if isinstance(e, dict) and isinstance(e.get("model"), str)
                         and e["model"] and e.get("kind") != "context_overflow"
                         and e.get("effort_escalation") is not True)
    if errors is None and row.get("status") == "backend_failed":
        attempts = row.get("attempts")
        return frozenset(attempts) if _is_str_list(attempts) else frozenset()
    return frozenset()


# app/pipeline.py: `complexity = min(1.0, comp.tokens_after / 2000)`. The
# literal has no name there to import; tests/eval/test_proposal_workload.py
# pins it against the pipeline source so the two cannot drift apart.
_COMPLEXITY_SATURATION_TOKENS = 2000


def _scale_tokens(tokens: int, scale: float) -> int:
    """A token count under `workload.token_scale`: `max(1, round(tokens *
    scale))`, the identity at exactly 1.0. A count of 0 stays 0: flooring it
    to 1 would make cost fall as the scale rises."""
    if scale == 1.0:
        return tokens
    return max(1, round(tokens * scale)) if tokens > 0 else 0


def replay_tokens(row: dict) -> tuple[int, int, bool]:
    """`(routing_tokens, prompt_tokens, estimated)` for one selected row (B60).

    Two different counts, used for two different things:

    - `routing_tokens` is what `Router.select` is given -- the per-request
      budget check and the cost term of the score. It is the row's recorded
      `routing_tokens` (RouteForge's own count, the number the live router
      was given), else the row's `prompt_tokens` as before the column
      existed.
    - `prompt_tokens` is what the routed call is priced at and what the
      context-window check adds the output estimate to. It is the backend's
      billed count when the row has one (`prompt_tokens > 0`), else the
      routing count.

    `estimated` is True when the row has a recorded `routing_tokens` but no
    backend usage: a request that was rejected, failed before any response,
    or was served by a backend that reported no usage (a stream whose
    endpoint sent no usage block). Its replayed size and cost are then
    RouteForge's estimate, not a bill, and the caller says so."""
    billed = int(row["prompt_tokens"])
    recorded = row.get("routing_tokens")
    routing = billed if recorded is None else int(recorded)
    if billed > 0:
        return routing, billed, False
    return routing, routing, recorded is not None


def scaled_request(prompt_tokens: int, complexity: float,
                   scale: float) -> tuple[int, float, bool]:
    """`(prompt_tokens', complexity', estimated)` for one row under
    `workload.token_scale` (P3c-2 spec §4.1).

    - `scale == 1.0` is the identity, exactly.
    - Tokens: `_scale_tokens`. A row that recorded no
      prompt tokens (a legacy zero-token row) stays at 0: its size is
      unknown, and flooring it to 1 would make cost fall as the scale rises.
    - Complexity below 1 is linear in the token count, so `complexity *
      scale` (capped at 1) is exact.
    - A saturated complexity (>= 1) hides the real token count, which was at
      least the saturation point. So the scaled complexity is at least
      `scale`, and otherwise estimated from the scaled prompt tokens.
      Scaling UP therefore keeps it at exactly 1 (known, not an estimate);
      scaling DOWN is an estimate, and `estimated` says so."""
    if scale == 1.0:
        return prompt_tokens, complexity, False
    scaled = _scale_tokens(prompt_tokens, scale)
    if complexity < 1.0:
        return scaled, min(1.0, complexity * scale), False
    estimate = max(scale, scaled / _COMPLEXITY_SATURATION_TOKENS)
    return scaled, min(1.0, estimate), scale < 1.0


def advisor_complexity(thresholds: dict, tier: str) -> float:
    """A complexity value whose `complexity_tier` is `tier` (B105 report).

    The Switchyard advisor replaces exactly one element of the router's tier
    target, `complexity_tier(complexity)` (docs/architecture/
    switchyard-advisor-design.md §2); the risk floor, `min_tier` and the
    best-allowed clamp are applied to it unchanged. Replay therefore hands
    `Router.select` a synthetic complexity that lands on the advisor's tier
    and lets the real router do the rest. Nothing in `Router.select` reads
    `complexity` except that call, so no router change is needed. Raises
    `ValueError` if the thresholds cannot express `tier`."""
    cheap_max, mid_max = thresholds["cheap_max"], thresholds["mid_max"]
    value = {"cheap": 0.0, "mid": (cheap_max + mid_max) / 2.0,
             "frontier": (mid_max + 1.0) / 2.0 if mid_max < 1.0 else 1.0}.get(tier)
    if value is None or complexity_tier(value, thresholds) != tier:
        raise ValueError(f"complexity thresholds {thresholds!r} cannot express tier {tier!r}")
    return value


_RISK_RANK = {"low": 0, "medium": 1, "high": 2}


def recorded_floor_class(row: dict, rebuilt_class: str) -> str | None:
    """B150: the risk class the router's tier floor USED on this row, when the
    row records one and it can still be honoured -- else None (replay reads
    `rebuilt_class`, exactly as before the column existed).

    The recorded value is the app's `risk_min_score` result (weak spans of a
    noisy type ignored for the floor only). Replay never has the detector
    scores, so it takes the recording as given -- but only while the policy
    under replay did not RAISE the row's class: it applies when the rebuilt
    class is not above the row's recorded `risk_class`. A proposal that raises
    a rule (PERSON -> high) replays the rebuilt class, the conservative
    choice, so a high floor is never masked as low (rule 8). Also lower-only:
    a recorded floor at or above the rebuilt class applies nothing. A missing
    or unknown recorded `risk_class` or floor means do not apply. A proposal
    cannot edit `risk_min_score` today (`app/eval/proposal.py` has no such
    key), so the recording stands in both arms otherwise."""
    recorded = row.get("floor_risk_class")
    original = row.get("risk_class")
    if (recorded not in _RISK_RANK or original not in _RISK_RANK
            or rebuilt_class not in _RISK_RANK
            or _RISK_RANK[rebuilt_class] > _RISK_RANK[original]
            or _RISK_RANK[recorded] >= _RISK_RANK[rebuilt_class]):
        return None
    return recorded


def simulate_row(scn: Scenario, row: dict, observed: dict[str, float], *,
                 advisor_tier: str | None = None,
                 extra_hint: GovernanceHint | None = None,
                 effort_tokens: dict[tuple[str, str | None], int] | None = None
                 ) -> ArmResult:
    """One row's routing decision under one scenario: the first decision,
    then -- only when the pick's declared context window is too small -- the
    same exclude-and-reselect the live gateway does (P3c-2 spec §5).

    `advisor_tier` (B105 counterfactual, replay only) replaces the
    length-derived tier target with the advisor's tier, via
    `advisor_complexity`; the live router is untouched. None (the default,
    and every existing caller) replays the row as recorded.

    B97: the row's RECORDED governance hint (`recorded_hint`) is folded in at
    step 3 through `build_context`, as live -- in every arm of every mode, so a
    row narrowed on-prem or tier-capped live replays narrowed. `extra_hint` is
    the forecast scenario's hypothetical narrowing, merged raise-only on top
    of it (`merge_hints`); None (every other caller) adds nothing.

    B81 step 2a: the router's effort choice is replayed with the row's
    recorded client cap as `output_capped` (no recorded cap replays uncapped,
    clamped to `medium`, as live). It never moves the pick. When the served
    decision's level differs from `recorded_effort(row)` on a row with
    recorded tokens, the completion count is `effort_tokens[(model, level)]`
    (`effort_estimated`) or, with no such entry, the recorded count
    (`effort_unpriced`). `effort_tokens` None (callers that do not price
    effort) prices every such row as `effort_unpriced`."""
    app = scn.apps[row["application_id"]]
    # Placeholder entities: only `.type` is read on the context path.
    entities = [Entity(type=t, start=0, end=0, value="")
                for t in row["detected_entity_types"] or []]
    ctx = build_context(
        scn.settings, row["request_id"], row["application_id"], entities, None,
        app_policy=app.view, app_rules=app.rules, registry=scn.registry,
        escalate_residency=app.eff.escalate_residency_on_detection,
        content_integrity=app.eff.protection.content_integrity,
        model_input=app.eff.protection.model_input,
        workload=row.get("workload"),
        governance=(recorded_hint(row) if extra_hint is None
                    else merge_hints(recorded_hint(row), extra_hint)))
    # B55: re-apply the client's recorded pin exactly as the gate does
    # (app/policy/gate.py: `model: "auto"` -> None). A null or absent pin
    # replays unpinned. feasible_set and the router then admit only the
    # pinned model, so a proposal that drops it rejects the row.
    # B81: likewise the recorded reasoning effort -- feasible-set stage 6b
    # then excludes a model whose declared levels leave it out, as live.
    ctx = ctx.model_copy(update={"requested_model": row.get("requested_model"),
                                 "reasoning_effort": row.get("reasoning_effort")})
    # B150: the floor the live router read, when the row recorded it.
    floor_class = recorded_floor_class(row, ctx.risk_class)
    if floor_class is not None:
        ctx = ctx.model_copy(update={"floor_risk_class": floor_class})
    eligible = tuple(sorted(
        c.name for c in feasible_set(scn.settings, scn.registry, ctx,
                                     tenant_id=row["application_id"]).eligible))
    # B60: the count the ROUTER is given and the count the call is PRICED and
    # sized at are two numbers (`replay_tokens`). On a row from before
    # `routing_tokens` was recorded they are the same number, as before.
    routing_base, prompt_base, estimated_tokens = replay_tokens(row)
    # P3c-2: the scenario's workload assumptions, applied before routing and
    # pricing. A scenario built from a plain snapshot has none (scale 1.0,
    # share 0.0), so the `current` arm replays the row as recorded.
    scale = scn.assumptions.scale_for(row["application_id"])
    routing_tokens, complexity, estimated = scaled_request(
        routing_base, float(row["complexity"]), scale)
    prompt_tokens = _scale_tokens(prompt_base, scale)
    if advisor_tier is not None:
        complexity = advisor_complexity(
            scn.settings.routing.complexity_thresholds, advisor_tier)
    # B55: price at the client's recorded output cap, as the live gateway
    # does (`expected_output_tokens(settings, params)`); no cap recorded ->
    # the deployment's default estimate.
    output_tokens = expected_output_tokens(
        scn.settings, {"max_tokens": row["max_tokens"]} if row.get("max_tokens") else None)

    # P3c-2 spec §5: mirror `Gateway.run`'s overflow handling. A pick whose
    # DECLARED window cannot hold prompt + output is excluded and the router
    # re-selects, at most `max_failover_attempts` extra times -- the live
    # bound. An undeclared window (None) never overflows: replay cannot
    # invent a limit.
    #
    # B70 item 5 / B71 item 3: the row's RECORDED endpoint state, honoured
    # the same way in both arms. Its recorded open circuits go to the router
    # as `open_circuits` -- the real breaker logic (drop, step down, or
    # bypass within the tier) decides. A pick the row records as failed
    # fails here too: it is excluded and the router re-selects, exactly as
    # the live gateway's failover does, sharing the overflow bound. Only
    # those named endpoints are affected; any other endpoint -- one a
    # proposal adds included -- is assumed to answer.
    open_circuits = recorded_open_circuits(row)
    failures = recorded_failures(row)
    max_failover = int(scn.settings.routing.max_failover_attempts)
    failed: list[str] = []              # picks that failed as recorded, in order
    picks: list[str] = []               # every excluded pick (overflow or failure), in order

    def exhausted() -> ArmResult:
        # Live `_exhausted`: all refusals were for size -> 400
        # (`context_window`); any other failure in the mix -> 502.
        code = BACKEND_FAILED if failed else "context_window"
        return _rejected(eligible, (code,), complexity_estimated=estimated,
                         attempted=tuple(picks), failed=tuple(failed))

    while True:
        try:
            decision = scn.router.select(ctx, tokens_after=routing_tokens,
                                         complexity=complexity,
                                         output_tokens=output_tokens,
                                         exclude=frozenset(picks),
                                         open_circuits=open_circuits,
                                         output_capped=bool(row.get("max_tokens")))
        except NoEligibleCandidate as exc:
            if picks:
                # Every reachable candidate overflowed or failed. The live
                # gateway reports that as ContextWindowExceeded (400) or the
                # exhausted 502, never as a 422.
                return exhausted()
            # P3b: the router attaches the minimal conflicting core to every
            # NoEligibleCandidate it raises (None only if computing the core
            # itself failed) -- carry it through so the summary can group
            # rejections by why, not just by code.
            core = exc.core.ids() if exc.core else ()
            core_state = exc.core.state_ids() if exc.core else ()
            if not exc.rejected:
                return _rejected(eligible, ("empty_pool",), core=core, core_state=core_state,
                                 complexity_estimated=estimated)
            fallback = "over_budget" if "budget filter" in str(exc) else "unspecified"
            codes = tuple(sorted({code or fallback for _name, code in exc.rejected}))
            return _rejected(eligible, codes, core=core, core_state=core_state,
                            complexity_estimated=estimated)
        except ContextWindowExceeded:
            if failed:
                return exhausted()
            return _rejected(eligible, ("context_window",), complexity_estimated=estimated,
                             attempted=tuple(picks))
        pick = decision.chosen
        overflows = (pick.context_window is not None
                     and prompt_tokens + output_tokens > pick.context_window)
        if not overflows:
            if pick.name not in failures:
                break
            failed.append(pick.name)
        picks.append(pick.name)
        if len(picks) > max_failover:
            return exhausted()

    # P3c-2: `workload.cached_share` of the (scaled) prompt is billed at the
    # endpoint's cached-input price. The ROUTER still estimates at zero
    # cached tokens, as it does live, so the share moves cost and never a
    # route. `price_call` bills cached tokens at the input price when the
    # endpoint declares no cached price.
    cached_tokens = round(prompt_tokens * scn.assumptions.cached_for(row["application_id"]))
    # B60: a row with no backend token count (rejected, failed before a
    # response, or served with no reported usage) has no completion count
    # either. It is priced at the router's own output estimate -- with
    # `prompt_tokens` above, the same pair the live per-request budget check
    # priced it at -- so such a row costs its admission estimate, not its
    # prompt alone.
    completion_tokens = (output_tokens if estimated_tokens
                         else int(row.get("completion_tokens") or 0))
    # B81 step 2a: a different reasoning effort than the record's changes the
    # completion count, not the route. Price it at the observed p50 for the
    # pair when there is one; otherwise keep the recorded figure and say so.
    # A row with no backend count is already an estimate at the output
    # estimate above, and is left alone.
    effort = getattr(decision, "effort", None)
    effort_sent = effort.sent if effort is not None else None
    effort_source = effort.source if effort is not None else None
    effort_reason = effort.reason if effort is not None else None
    effort_changed = effort_sent != recorded_effort(row)
    effort_estimated = effort_unpriced = False
    if not estimated_tokens and effort_changed:
        observed_tokens = (effort_tokens or {}).get((pick.name, effort_sent))
        if observed_tokens is not None:
            completion_tokens, effort_estimated = observed_tokens, True
        else:
            effort_unpriced = True
    cost = price_call(scn.registry.price_for(pick.name),
                      prompt_tokens=prompt_tokens,
                      completion_tokens=completion_tokens,
                      cached_prompt_tokens=cached_tokens)
    asserted = scn.signals.proposed_latency(pick.name)
    if asserted is not None:
        # P3c-2 spec §4.2: the proposal's asserted latency wins every rung.
        latency, latency_source = asserted, "proposal"
    elif pick.name in observed:
        latency, latency_source = observed[pick.name], "observed"
    else:
        snap = scn.signals.snapshot_latency(pick.name)
        if snap is not None:
            latency, latency_source = snap, "signal"
        else:
            latency = scn.signals.latency(pick.name, pick.tier).value
            latency_source = "tier_default"
    q = scn.quality.resolve(pick.name, row.get("workload"))
    # The endpoint served AFTER any overflow or recorded-failure hops is the
    # one costed.
    return ArmResult("routed", pick.name, pick.provider, pick.tier, eligible, (),
                     cost, latency, latency_source, q.score, q.source,
                     complexity_estimated=estimated,
                     attempted=(*picks, pick.name),
                     quality_set_id=q.set_id,
                     prompt_tokens=prompt_tokens, completion_tokens=completion_tokens,
                     failed=tuple(failed),
                     effort_sent=effort_sent, effort_source=effort_source,
                     effort_estimated=effort_estimated, effort_unpriced=effort_unpriced,
                     effort_reason=effort_reason, effort_changed=effort_changed)


def arm_results(records: list[dict], scn: Scenario, *,
                since: datetime | None = None) -> dict[str, ArmResult]:
    """One scenario's `ArmResult` for every selectable row, keyed by
    `request_id` -- the `current` arm, computed once and handed to
    `run_rows(current_results=...)` when several proposals are replayed
    against the same snapshot (P3c-2 spec §7). Rows that repeat a
    `request_id` (two overlapping exports concatenated) are the same
    recorded request, so they share one entry."""
    window = [r for r in records if not _before_since(r, since)]
    observed = observed_latencies(window)
    effort_tokens = observed_effort_tokens(window)
    rows, _excluded = select_rows(records, set(scn.apps), since=since)
    return {row["request_id"]: simulate_row(scn, row, observed, effort_tokens=effort_tokens)
            for row in rows}


def run_rows(records: list[dict], current: Scenario, proposed: Scenario, *,
             since: datetime | None = None,
             current_results: dict[str, ArmResult] | None = None
             ) -> tuple[list[RowResult], dict[str, int]]:
    """Simulate every selectable row under both scenarios. Observed latencies
    come from every record in the window (not only the selected ones) and
    are shared by both arms; only apps present in both scenarios are
    simulated. `since` cuts the export first: a row before it is counted
    `before_since` and feeds nothing, so the result equals a run over an
    export that never held those rows. `current_results` is an optional
    precomputed `current` arm (`arm_results(records, current, since=since)`);
    without it the arm is simulated here, row by row, as before."""
    window = [r for r in records if not _before_since(r, since)]
    observed = observed_latencies(window)
    effort_tokens = observed_effort_tokens(window)
    app_ids = set(current.apps) & set(proposed.apps)
    rows, excluded = select_rows(records, app_ids, since=since)
    results = [RowResult(row,
                         (current_results[row["request_id"]] if current_results is not None
                          else simulate_row(current, row, observed,
                                            effort_tokens=effort_tokens)),
                         simulate_row(proposed, row, observed, effort_tokens=effort_tokens))
               for row in rows]
    return results, excluded


async def simulate(records: list[dict], snapshot: dict, proposal: dict, *,
                   base: Settings, since: datetime | None = None
                   ) -> tuple[list[RowResult], dict[str, int]]:
    """Build both scenarios from one base `Settings`, replay, close both."""
    proposed_doc = apply_proposal(snapshot, proposal, base=base)
    current = await build_scenario(snapshot, base=base)
    try:
        proposed = await build_scenario(proposed_doc, base=base)
        try:
            return run_rows(records, current, proposed, since=since)
        finally:
            await close_scenario(proposed)
    finally:
        await close_scenario(current)


async def baseline_check(records: list[dict], snapshot: dict, *, base: Settings,
                         since: datetime | None = None) -> dict:
    """The fidelity block (`_baseline`) for the snapshot AS EXPORTED, with no
    proposal: build the one scenario, replay each selectable row once, close.
    For a caller that has no `summarize()` output to read the block from
    (`--shadow-prices` without `--proposal`) but still has to gate on
    agreement (P3c-2 spec §6, `--min-agreement`)."""
    current = await build_scenario(snapshot, base=base)
    try:
        window = [r for r in records if not _before_since(r, since)]
        observed = observed_latencies(window)
        effort_tokens = observed_effort_tokens(window)
        rows, _excluded = select_rows(records, set(current.apps), since=since)
        arms = [simulate_row(current, row, observed, effort_tokens=effort_tokens)
                for row in rows]
    finally:
        await close_scenario(current)
    return _round6(_baseline([RowResult(row, arm, arm) for row, arm in zip(rows, arms)]))


def gate_agreement(baseline: dict) -> float | None:
    """The one rate `--min-agreement` is compared with: the LOWER of model
    agreement and outcome agreement (B60). They catch different defects --
    replay picked a different model (B55) / replay served a request the
    record says was rejected (B60) -- and a replay is fit to use only if it
    reproduces both, so neither may hide behind the other. None when either
    is not computable: with no served row nothing vouches for the model
    replay picks, however well the outcomes agree. B81 step 2a: the effort
    agreement, when the window has one, is a third term of the minimum."""
    agreement, outcome = baseline["agreement"], baseline["outcome_agreement"]
    if agreement is None or outcome is None:
        return None
    # B81 step 2a: the effort agreement joins the minimum when it was
    # computed (a window with effort records); a window with none is gated
    # exactly as before.
    effort = baseline.get("effort_agreement")
    return min(agreement, outcome) if effort is None else min(agreement, outcome, effort)


def agreement_ok(baseline: dict, minimum: float) -> bool:
    """The `--min-agreement` gate: False when `gate_agreement` is None
    (nothing vouches for the replay) or below `minimum`."""
    rate = gate_agreement(baseline)
    return rate is not None and rate >= minimum


# --- summary and report (spec §8) -------------------------------------------

#: The report's opening blockquote, verbatim from spec §8, one string per
#: source line (without the leading "> " -- `render_report` adds that on
#: every line so a multi-line quote stays a single blockquote).
REPORT_CAVEAT = (
    "**Simulation only.** Nothing in this report has been applied. It predicts the first routing\n"
    "decision of recorded requests under the proposal, plus deterministic context-window overflow\n"
    "re-selection predicted from each endpoint's declared context window, using the real\n"
    "eligibility and routing code and a frozen snapshot of signals. Each row's recorded open\n"
    "circuits and recorded failed attempts are replayed as recorded, in both arms. It does not\n"
    "model other failover, escalation, breaker state or caching."
)


def _parse_ts(ts: str) -> datetime:
    return datetime.fromisoformat(ts.replace("Z", "+00:00"))


def _route_changed(r: RowResult) -> bool:
    return (r.current.outcome == "routed" and r.proposed.outcome == "routed"
            and r.current.model != r.proposed.model)


def _newly_rejected(r: RowResult) -> bool:
    return r.current.outcome == "routed" and r.proposed.outcome == "rejected"


def _newly_served(r: RowResult) -> bool:
    return r.current.outcome == "rejected" and r.proposed.outcome == "routed"


def _delta(current: float | None, proposed: float | None) -> dict:
    delta = proposed - current if current is not None and proposed is not None else None
    return {"current": current, "proposed": proposed, "delta": delta}


def _bucket_stats(rows: list[RowResult]) -> dict:
    """The `{requests, route_changed, newly_rejected, newly_served, cost_usd,
    cost_usd_both_routed, latency_ms, quality_mean, onprem_share, overflow_hops}` block shared by `totals`,
    `by_app.<app>` and `by_workload.<workload>` (spec §8)."""
    cost = {}
    lat_p50 = {}
    lat_p95 = {}
    quality = {}
    onprem_share = {}
    overflow_hops = {}
    for arm in ("current", "proposed"):
        routed = [getattr(r, arm) for r in rows if getattr(r, arm).outcome == "routed"]
        cost[arm] = sum(a.cost_usd or 0.0 for a in routed)
        latencies = sorted(a.latency_ms for a in routed if a.latency_ms is not None)
        lat_p50[arm] = _nearest_rank(latencies, 50)
        lat_p95[arm] = _nearest_rank(latencies, 95)
        q_vals = [a.quality for a in routed if a.quality is not None]
        quality[arm] = _mean(q_vals)
        onprem_share[arm] = ((sum(1 for a in routed if a.provider == "onprem") / len(routed))
                              if routed else None)
        # Over every row, routed or not: a row rejected for overflowing every
        # reachable endpoint spent hops too.
        overflow_hops[arm] = sum(getattr(r, arm).overflow_hops for r in rows)

    # Like-for-like cost: only rows routed in BOTH arms. `cost_usd` above
    # sums each arm's routed rows, so a newly rejected row simply drops out
    # of the proposed sum and reads as a saving (P3a final review, M1).
    both = [r for r in rows
            if r.current.outcome == "routed" and r.proposed.outcome == "routed"]
    both_current = sum(r.current.cost_usd or 0.0 for r in both)
    both_proposed = sum(r.proposed.cost_usd or 0.0 for r in both)

    return {
        "requests": len(rows),
        "route_changed": sum(1 for r in rows if _route_changed(r)),
        "newly_rejected": sum(1 for r in rows if _newly_rejected(r)),
        "newly_served": sum(1 for r in rows if _newly_served(r)),
        "cost_usd": _delta(cost["current"], cost["proposed"]),
        "cost_usd_both_routed": _delta(both_current, both_proposed),
        "latency_ms": {"p50": _delta(lat_p50["current"], lat_p50["proposed"]),
                       "p95": _delta(lat_p95["current"], lat_p95["proposed"])},
        "quality_mean": _delta(quality["current"], quality["proposed"]),
        "onprem_share": {"current": onprem_share["current"], "proposed": onprem_share["proposed"]},
        "overflow_hops": {"current": overflow_hops["current"],
                          "proposed": overflow_hops["proposed"]},
    }


def _first_pick(arm: ArmResult) -> str | None:
    """The model the arm's FIRST select chose, before any overflow or
    recorded-failure re-selection; None when the arm's first decision
    rejected the row. An `ArmResult` built without `attempted` (older
    callers) reads as its served model."""
    if not arm.first_decision_routed:
        return None
    return arm.attempted[0] if arm.attempted else arm.model


def _overflow_contradicted(r: RowResult) -> bool:
    """True when the record proves this row's single recorded attempt alone
    SERVED it, live (`chosen == attempts[0]`, exactly one recorded attempt),
    but the `current` arm excludes that same pick as a predicted
    context-window overflow (`overflow_hops > 0` -- also true of an
    all-overflow rejection). The FIRST pick can still equal the recorded one
    here: the contradiction is about whether that pick could have served the
    row at all, not about which model was tried first (final review; docs/
    reference/policy-simulator.md §6). A near-miss case for how this could
    legitimately happen: the row's `max_tokens` was not recorded, so replay
    prices it at the deployment's default output estimate, which may be
    larger than what the client actually asked for and the endpoint
    actually served (§6)."""
    attempts = r.row.get("attempts") or []
    if len(attempts) != 1 or r.row.get("chosen") != attempts[0]:
        return False
    return r.current.overflow_hops > 0


def _breaker_diverted(r: RowResult) -> bool:
    """B70 item 5: the row's recorded first decision excluded at least one
    endpoint because its circuit was open (`recorded_open_circuits`). Replay
    hands those circuits to the router, so such a row is modelled, and it
    stays in model agreement like any other; `_baseline` only counts these
    rows separately, for visibility."""
    return bool(recorded_open_circuits(r.row))


def _agrees(r: RowResult) -> bool:
    """True when the `current` arm backs up the record's first attempt: the
    first pick must match it, AND -- unless the record itself is
    contradicted by a predicted overflow (`_overflow_contradicted`) -- that
    is enough. A reproduced failover (the record's own first attempt differs
    from what was chosen, and replay reproduces that exact hop) still
    agrees; only a contradicted row is forced to disagree regardless of the
    first-pick match."""
    if _overflow_contradicted(r):
        return False
    return _first_pick(r.current) == r.row["attempts"][0]


def _outcome_stats(rows: list[RowResult]) -> dict:
    """Outcome-level agreement over `rows` (B60): does the `current` arm's
    OUTCOME -- routed or rejected -- match the recorded status's class
    (`RECORDED_OUTCOME`)? Over every simulated row, served or not.

    `recorded_rejected_but_routed` is the B60 signature: replay serves a
    request the record says was rejected, so a proposal can show nothing to
    rescue. It is reported next to `recorded_rejected`, its denominator,
    because rejections are usually a small share of traffic and `agreement`
    alone would dilute them."""
    recorded = [RECORDED_OUTCOME[r.row["status"]] for r in rows]
    # The FIRST decision's outcome on both sides: an arm whose picks all
    # failed as recorded (B71 item 3) was routed first, like `backend_failed`.
    replayed = ["routed" if r.current.first_decision_routed else "rejected" for r in rows]
    rejected_but_routed = sum(1 for rec, rep in zip(recorded, replayed)
                              if rec == "rejected" and rep == "routed")
    routed_but_rejected = sum(1 for rec, rep in zip(recorded, replayed)
                              if rec == "routed" and rep == "rejected")
    n = len(rows)
    return {
        "rows": n,
        "agreement": (n - rejected_but_routed - routed_but_rejected) / n if n else None,
        "recorded_rejected": sum(1 for rec in recorded if rec == "rejected"),
        "recorded_rejected_but_routed": rejected_but_routed,
        "recorded_routed_but_rejected": routed_but_rejected,
    }


def _recorded_cost(row: dict) -> float:
    """The row's recorded `cost_usd`; a missing or non-numeric value reads
    as 0 (a failed or rejected row records 0.0)."""
    value = row.get("cost_usd")
    return float(value) if _is_number(value) else 0.0


def _recorded_guard(row: dict) -> float | None:
    """B134: the content guard spend inside the row's recorded `cost_usd`;
    None when the export does not carry it (an older row or export, or a
    refusal row) -- unknown, which is not the same as 0."""
    value = row.get("guard_cost_usd")
    return float(value) if _is_number(value) and math.isfinite(value) else None


def _recorded_vs_replayed(rows: list[RowResult]) -> dict:
    """B71 item 3 / B134: the recorded cost beside what the `current` arm
    prices the same rows at (its routed rows only, as `cost_usd.current`).

    Replay prices the routing decision only, so the recorded guard spend is
    taken out: `recorded` is the routing-only figure (`recorded_total -
    guard`), `guard` the known guard spend, and `guard_unknown_rows` the
    rows that spent something (`cost_usd > 0`) with no recorded guard figure
    -- nothing is subtracted for them, and the report says so."""
    total = guard = routing = 0.0
    unknown = exceeds = 0
    for r in rows:
        cost = _recorded_cost(r.row)
        total += cost
        g = _recorded_guard(r.row)
        if g is None:
            routing += cost
            if cost > 0:
                unknown += 1
            continue
        guard += g
        if g > cost:
            exceeds += 1        # inconsistent record: routing cost clamps to 0
        routing += max(0.0, cost - g)
    out = {"recorded": routing,
           "replayed": sum(r.current.cost_usd or 0.0 for r in rows
                           if r.current.outcome == "routed")}
    if guard or unknown or exceeds:
        # Additive keys, present only when there is guard spend to report, so
        # a run over unguarded rows keeps its pinned (golden) output.
        out.update(recorded_total=total, guard=guard, guard_unknown_rows=unknown,
                   guard_exceeds_total_rows=exceeds)
    return out


def _group_by_app(results: list[RowResult]) -> dict[str, list[RowResult]]:
    """Rows per application id, each list in input order, in ONE pass. The
    callers sort the keys; re-filtering `results` once per application is
    O(applications x rows) (B65 item 7)."""
    groups: dict[str, list[RowResult]] = {}
    for r in results:
        groups.setdefault(r.row["application_id"], []).append(r)
    return groups


def _baseline(results: list[RowResult]) -> dict:
    """Fidelity check (spec §7): does the `current` arm's pick agree with the
    recorded first attempt, over simulated `ok` rows with a recorded
    attempt. Never compares `proposed` -- the headline diff is always
    `current` vs `proposed`, both simulated.

    Two measures (B60). `agreement` is MODEL agreement, as above. The
    `outcome_*` fields are OUTCOME agreement (`_outcome_stats`), over every
    simulated row: a recorded rejection the `current` arm routes is
    invisible to model agreement, which only looks at `ok` rows.

    `overflow_contradicted` (final review) counts the subset of
    disagreements where the record proves the row's recorded first pick
    SERVED it alone, live, while replay's predicted context-window overflow
    (§6) excludes that same pick. It is a direct fidelity check on the
    endpoint's declared `context_window` (or the default output-token
    estimate), not an ordinary routing disagreement -- but it still counts
    toward `agreement`/`by_app`/`top_disagreements` like any other.

    `breaker_diverted` (B70 item 5) counts the compared rows whose recorded
    first decision excluded an open circuit (`_breaker_diverted`). Replay is
    handed the same open circuits, so these rows no longer show as false
    disagreement; they STAY in `rows_compared`, `agreement`, `by_app`,
    `top_disagreements` and `overflow_contradicted` -- excluding them could
    hide a real disagreement (replay mis-ranking the closed peers of a tier
    with a flapping circuit) from the `--min-agreement` gate. The count,
    `breaker_diverted_by_app` and `breaker_diverted_reproduced` (how many of
    them agree, by `_agrees`) are informational only.

    `cost_usd` (B71 item 3) is the recorded cost beside the `current` arm's
    replayed cost, over every simulated row (`cost_by_app` per app).
    `recorded_failure_rows` counts the simulated rows whose attempt chain
    records a failure (`recorded_failures`) -- honoured by replay whenever
    an arm picks that endpoint."""
    compared = [r for r in results
                if r.row.get("status") == "ok" and (r.row.get("attempts") or [])]
    diverted = [r for r in compared if _breaker_diverted(r)]
    rows_compared = len(compared)
    agreement = None
    by_app: dict[str, float] = {}
    disagreements: Counter = Counter()
    overflow_contradicted = sum(1 for r in compared if _overflow_contradicted(r))
    if rows_compared:
        agree_count = sum(1 for r in compared if _agrees(r))
        agreement = agree_count / rows_compared
        compared_by_app = _group_by_app(compared)
        for app_id in sorted(compared_by_app):
            sub = compared_by_app[app_id]
            by_app[app_id] = sum(1 for r in sub if _agrees(r)) / len(sub)
        for r in compared:
            if _agrees(r):
                continue
            recorded = r.row["attempts"][0]
            simulated = _first_pick(r.current) or "(rejected)"
            disagreements[(recorded, simulated)] += 1

    top = sorted(disagreements.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))[:10]
    top_disagreements = [{"recorded": rec, "simulated": sim, "count": n}
                         for (rec, sim), n in top]
    outcome = _outcome_stats(results)
    results_by_app = _group_by_app(results)
    return {
        "rows_compared": rows_compared,
        "agreement": agreement,
        "warning": agreement is not None and agreement < 0.90,
        "by_app": by_app,
        "top_disagreements": top_disagreements,
        "overflow_contradicted": overflow_contradicted,
        "breaker_diverted": len(diverted),
        "breaker_diverted_by_app": dict(sorted(
            Counter(r.row["application_id"] for r in diverted).items())),
        "breaker_diverted_reproduced": sum(1 for r in diverted if _agrees(r)),
        "recorded_failure_rows": sum(1 for r in results if recorded_failures(r.row)),
        "cost_usd": _recorded_vs_replayed(results),
        "cost_by_app": {app_id: _recorded_vs_replayed(results_by_app[app_id])
                        for app_id in sorted(results_by_app)},
        "outcome_rows_compared": outcome["rows"],
        "outcome_agreement": outcome["agreement"],
        "outcome_warning": outcome["agreement"] is not None and outcome["agreement"] < 0.90,
        "recorded_rejected": outcome["recorded_rejected"],
        "recorded_rejected_but_routed": outcome["recorded_rejected_but_routed"],
        "recorded_routed_but_rejected": outcome["recorded_routed_but_rejected"],
        "outcome_by_app": {app_id: _outcome_stats(results_by_app[app_id])
                           for app_id in sorted(results_by_app)},
        **_effort_agreement(compared),
    }


def _effort_agreement(compared: list[RowResult]) -> dict:
    """B81 step 2a: does the `current` arm's reasoning effort match the
    level the record says was sent (`recorded_effort`)? Over the compared rows
    that record an effort source (`reasoning_effort_source` not null -- a row
    from step 2a on) AND whose model agrees (`_agrees`): on a model
    disagreement the effort is a different question. `{}` when no row
    qualifies, so a window from before step 2a serialises byte for byte as
    before (the two keys are absent, and `gate_agreement` ignores them)."""
    rows = [r for r in compared
            if r.row.get("reasoning_effort_source") is not None and _agrees(r)]
    if not rows:
        return {}
    agree = sum(1 for r in rows if r.current.effort_sent == recorded_effort(r.row))
    return {"effort_agreement": agree / len(rows), "effort_rows_compared": len(rows)}


def _moves(results: list[RowResult]) -> list[dict]:
    counts: Counter = Counter()
    for r in results:
        frm = r.current.model or "(rejected)"
        to = r.proposed.model or "(rejected)"
        if frm != to:
            counts[(frm, to)] += 1
    top = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0][0], kv[0][1]))[:20]
    return [{"from": frm, "to": to, "count": n} for (frm, to), n in top]


def _core_key(core: tuple[str, ...], core_state: tuple[str, ...]) -> str:
    """The `by_core` grouping key for one rejected arm (P3b design §5.11):
    the requirement ids joined with "+" when the core is non-empty, else the
    state ids in the same parenthesised form, else "(unknown)" when the
    router's core computation itself failed and both are empty."""
    if core:
        return "+".join(core)
    if core_state:
        return "(state:" + ",".join(core_state) + ")"
    return "(unknown)"


def _new_rejections(results: list[RowResult]) -> dict:
    by_app: Counter = Counter()
    by_code: Counter = Counter()
    by_core: Counter = Counter()
    for r in results:
        if _newly_rejected(r):
            by_app[r.row["application_id"]] += 1
            for code in r.proposed.reject_codes:
                by_code[code] += 1
            # A context-window rejection has no conflicting core -- no
            # requirement refused it, the request is too large -- so it gets
            # its own key instead of reading as "(unknown)".
            if r.proposed.reject_codes == ("context_window",):
                by_core["(context_window)"] += 1
            elif r.proposed.reject_codes == (BACKEND_FAILED,):
                # B71 item 3: every pick failed as the row records -- endpoint
                # state, not a requirement, so no conflicting core either.
                by_core["(backend_failed)"] += 1
            else:
                by_core[_core_key(r.proposed.core, r.proposed.core_state)] += 1
    return {"by_app": dict(by_app), "by_code": dict(by_code), "by_core": dict(by_core)}


def _sources(results: list[RowResult]) -> dict:
    out: dict[str, dict] = {}
    for arm in ("current", "proposed"):
        latency: Counter = Counter()
        quality: Counter = Counter()
        for r in results:
            a = getattr(r, arm)
            if a.outcome == "routed":
                latency[a.latency_source] += 1
                quality[a.quality_source] += 1
        out[arm] = {"latency": dict(latency), "quality": dict(quality)}
    return out


def _window(results: list[RowResult]) -> dict | None:
    ts_list = [r.row["ts"] for r in results if r.row.get("ts")]
    if not ts_list:
        return None
    ts_list = sorted(ts_list, key=_parse_ts)
    return {"start": ts_list[0], "end": ts_list[-1]}


def _per_day(window: dict | None, cost_usd: dict) -> dict | None:
    if window is None:
        return None
    days = (_parse_ts(window["end"]) - _parse_ts(window["start"])).total_seconds() / 86400
    if days < 1:
        return None
    return {"cost_usd": {k: (v / days if v is not None else None) for k, v in cost_usd.items()}}


def _assumptions_summary(results: list[RowResult], assumptions: dict | None) -> dict:
    """The `assumptions` block of `simulation.json` (P3c-2 spec §4): what the
    proposal assumed (`proposal.assumptions_block`'s three maps, empty when
    it assumed nothing) plus `saturated_complexity_estimated`, the number of
    rows whose scaled complexity is an estimate."""
    block = {key: dict((assumptions or {}).get(key) or {})
             for key in ("token_scale", "cached_share", "latency_ms")}
    block["saturated_complexity_estimated"] = sum(
        1 for r in results if r.proposed.complexity_estimated)
    return block


def rows_block(rows: list[dict], excluded: dict[str, int],
               results: list[RowResult] | None = None) -> dict:
    """The `rows` block of `simulation.json`: how many rows were simulated,
    how many were excluded (per reason), and -- B60 -- how many of the
    simulated rows have no backend token count (rejected, failed before a
    response, or served with no reported usage) and so are sized and priced
    from RouteForge's own routing token count: an estimate. Shared by the
    proposal run and the shadow-prices-only run (B63).

    B81 step 2a, with `results`: `effort_changed` counts each row ONCE whose
    replayed reasoning effort differs from the record's (`recorded_effort`)
    in either arm. `effort_estimated` and `effort_unpriced` are PER ARM
    (`{"current": n, "proposed": n}`): the rows that arm priced at the
    observed median completion count of (model, level), and the rows it
    could not (too few recorded rows of the pair -- the recorded count
    stands). A changed row with no backend token count is in neither: it is
    already priced at the output estimate. All three are written only when
    `effort_changed` is non-zero, so a window where no effort changed
    serialises exactly as before."""
    block = {"simulated": len(rows), "excluded": dict(excluded),
             "estimated_tokens": sum(1 for r in rows if replay_tokens(r)[2])}
    if results:
        changed = sum(1 for r in results
                      if r.current.effort_changed or r.proposed.effort_changed)
        if changed:
            block["effort_changed"] = changed
            block["effort_estimated"] = {
                arm: sum(1 for r in results if getattr(r, arm).effort_estimated)
                for arm in ("current", "proposed")}
            block["effort_unpriced"] = {
                arm: sum(1 for r in results if getattr(r, arm).effort_unpriced)
                for arm in ("current", "proposed")}
    return block


def summarize(results: list[RowResult], excluded: dict[str, int], *, inputs: dict,
             edits: dict, assumptions: dict | None = None) -> dict:
    """The deterministic `simulation.json` document (spec §8). `inputs` is
    the caller's partial input record (no `window` yet -- this function
    computes it from the simulated rows and adds it before hashing, so
    `simulation_id` covers the window too)."""
    full_inputs = dict(inputs)
    full_inputs["window"] = _window(results)
    simulation_id = hashlib.sha256(
        json.dumps(full_inputs, sort_keys=True).encode("utf-8")).hexdigest()[:16]

    rows_by_app = _group_by_app(results)
    by_app_ids = sorted(rows_by_app)
    rows_by_workload: dict[str, list[RowResult]] = {}
    for r in results:
        rows_by_workload.setdefault(r.row.get("workload") or UNTAGGED_WORKLOAD, []).append(r)
    by_workload_labels = sorted(rows_by_workload)
    totals = _bucket_stats(results)

    sim = {
        "schema": "routeforge.simulation/v1",
        "simulation_id": simulation_id,
        "inputs": full_inputs,
        "edits": edits,
        "assumptions": _assumptions_summary(results, assumptions),
        "rows": rows_block([r.row for r in results], excluded, results),
        "baseline": _baseline(results),
        "totals": totals,
        "by_app": {app_id: _bucket_stats(rows_by_app[app_id]) for app_id in by_app_ids},
        "by_workload": {wl: _bucket_stats(rows_by_workload[wl]) for wl in by_workload_labels},
        "moves": _moves(results),
        "new_rejections": _new_rejections(results),
        "affected_apps": sorted({r.row["application_id"] for r in results
                                 if _route_changed(r) or _newly_rejected(r)
                                 or _newly_served(r)}),
        "sources": _sources(results),
        "per_day": _per_day(full_inputs["window"], totals["cost_usd"]),
    }
    return _round6(sim)


def _metrics_table(stats: dict) -> list[str]:
    lines = [
        f"requests: {stats['requests']} &middot; route_changed: {stats['route_changed']} "
        f"&middot; newly_rejected: {stats['newly_rejected']} "
        f"&middot; newly_served: {stats['newly_served']}",
        "",
        "| metric | current | proposed | delta |",
        "|---|---|---|---|",
    ]
    c = stats["cost_usd"]
    lines.append(f"| cost_usd | {_fmt(c['current'])} | {_fmt(c['proposed'])} | {_fmt(c['delta'])} |")
    b = stats["cost_usd_both_routed"]
    lines.append(f"| cost_usd (both routed) | {_fmt(b['current'])} | {_fmt(b['proposed'])} | "
                f"{_fmt(b['delta'])} |")
    p50 = stats["latency_ms"]["p50"]
    lines.append(f"| latency_ms p50 | {_fmt(p50['current'])} | {_fmt(p50['proposed'])} | "
                f"{_fmt(p50['delta'])} |")
    p95 = stats["latency_ms"]["p95"]
    lines.append(f"| latency_ms p95 | {_fmt(p95['current'])} | {_fmt(p95['proposed'])} | "
                f"{_fmt(p95['delta'])} |")
    q = stats["quality_mean"]
    lines.append(f"| quality_mean | {_fmt(q['current'])} | {_fmt(q['proposed'])} | {_fmt(q['delta'])} |")
    o = stats["onprem_share"]
    lines.append(f"| onprem_share | {_fmt(o['current'])} | {_fmt(o['proposed'])} | n/a |")
    h = stats["overflow_hops"]
    lines.append(f"| overflow_hops | {h['current']} | {h['proposed']} | "
                 f"{h['proposed'] - h['current']} |")
    return lines


#: Printed whenever a proposal sets `workload.cached_share` (spec §4.1).
CACHED_SHARE_NOTE = (
    "`cached_share` is an assumption: outcome rows do not record cached prompt tokens, so "
    "the current arm prices none as cached."
)


def _assumption_items(block: dict) -> list[str]:
    """One short string per assumption a proposal set, e.g.
    `"token_scale: *=0.6, claims=0.5"`; empty when it assumed nothing. With
    a `token_scale`, the last item says how many rows had a saturated
    complexity estimated."""
    items = []
    for key in ("token_scale", "cached_share", "latency_ms"):
        if block[key]:
            shown = ", ".join(f"{name}={_fmt(value)}" for name, value in sorted(block[key].items()))
            items.append(f"{key}: {shown}")
    if block["token_scale"]:
        items.append("rows whose saturated complexity was estimated from scaled prompt "
                     f"tokens: {block['saturated_complexity_estimated']}")
    return items


def _assumption_lines(block: dict) -> list[str]:
    """The report's "Assumptions" section for one `assumptions` block, or
    nothing at all when the proposal assumed nothing."""
    items = _assumption_items(block)
    if not items:
        return []
    lines = ["## Assumptions", ""] + [f"- {item}" for item in items]
    if block["cached_share"]:
        lines.append(f"- {CACHED_SHARE_NOTE}")
    lines.append("")
    return lines


def _new_rejection_lines(new_rej: dict) -> list[str]:
    """The body of a "New rejections" section: by app, by code, then by
    conflicting core -- or "None."."""
    if not new_rej["by_app"] and not new_rej["by_code"]:
        return ["None."]
    lines = ["| app | count |", "|---|---|"]
    for app_id in sorted(new_rej["by_app"]):
        lines.append(f"| {app_id} | {new_rej['by_app'][app_id]} |")
    lines.append("")
    lines.append("| code | count |")
    lines.append("|---|---|")
    for code in sorted(new_rej["by_code"]):
        lines.append(f"| {code} | {new_rej['by_code'][code]} |")
    lines.append("")
    lines.append("**By conflicting core**")
    lines.append("")
    lines.append("| core | count |")
    lines.append("|---|---|")
    for key, count in sorted(new_rej["by_core"].items(), key=lambda kv: (-kv[1], kv[0])):
        lines.append(f"| {key} | {count} |")
    return lines


def _move_lines(moves: list[dict]) -> list[str]:
    """The body of a "Moves" section: from -> to -> count, or "None."."""
    if not moves:
        return ["None."]
    lines = ["| from | to | count |", "|---|---|---|"]
    for move in moves:
        lines.append(f"| {move['from']} | {move['to']} | {move['count']} |")
    return lines


def _excluded_lines(excluded: dict) -> list[str]:
    """The body of an "Excluded rows" section: reason -> count."""
    lines = ["| reason | count |", "|---|---|"]
    for reason in sorted(excluded):
        lines.append(f"| {reason} | {excluded[reason]} |")
    return lines


def _rate(value: float | None) -> str:
    """An agreement rate for a report: `87.5%`, or `n/a` when not computable."""
    return "n/a" if value is None else f"{value * 100:.1f}%"


def _agreement_line(baseline: dict) -> str:
    """Both baseline agreements on one line (B60) -- printed on every
    report, not only when one of them is low: a replay nobody was told
    about is how B60 went unnoticed."""
    line = (f"Baseline agreement: model {_rate(baseline['agreement'])} over "
            f"{baseline['rows_compared']} compared rows; outcome "
            f"{_rate(baseline['outcome_agreement'])} over "
            f"{baseline['outcome_rows_compared']} simulated rows.")
    if "effort_agreement" in baseline:
        # B81 step 2a: only when the window recorded an effort source.
        line += (f" Reasoning effort {_rate(baseline['effort_agreement'])} over "
                 f"{baseline['effort_rows_compared']} rows that record one.")
    return line


def _usd(value: float) -> str:
    return f"${value:.6f}"


def _guard_spend_line(cost: dict, by_app: dict) -> str | None:
    """B134: the recorded content guard spend as its own line (replay prices
    routing only, so it is excluded from the recorded figure above), and a
    plain note for rows whose guard spend the export does not carry. None
    when there is neither (or on a baseline from before these keys)."""
    guard = cost.get("guard") or 0.0
    unknown = cost.get("guard_unknown_rows") or 0
    exceeds = cost.get("guard_exceeds_total_rows") or 0
    if not guard and not unknown and not exceeds:
        return None
    parts = []
    if guard or not (unknown or exceeds):
        parts.append("Content guard spend (recorded, excluded from the cost comparison "
                     f"above): {_usd(guard)}.")
        per_app = " · ".join(f"{a} {_usd(c['guard'])}" for a, c in sorted(by_app.items())
                             if c.get("guard"))
        if per_app:
            parts.append(f"Per app: {per_app}.")
    if unknown:
        parts.append(f"Guard spend unknown for {unknown} row(s) (the export carries no "
                     "`guard_cost_usd` for them); nothing was subtracted, so any guard "
                     "spend inside their recorded cost still shows as a cost delta.")
    if exceeds:
        parts.append(f"Guard spend exceeds the recorded total on {exceeds} row(s); their "
                     "routing cost is clamped to 0.")
    return " ".join(parts)


def replay_state_lines(baseline: dict) -> list[str]:
    """B70 item 5 / B71 item 3: plain sentences every report prints under
    the agreement banner -- how many compared rows were breaker-diverted and
    replayed with their recorded open circuits, and how many of those replay
    reproduced (overall and per app; only when there are any), how many rows
    replay a recorded failed attempt (only when there are any), and,
    always, the recorded cost beside the replayed one, overall and per app.
    Tolerates a baseline block from before these keys existed."""
    lines: list[str] = []
    diverted = baseline.get("breaker_diverted", 0)
    if diverted:
        per_app = " · ".join(f"{app_id} {n}" for app_id, n in
                             sorted(baseline["breaker_diverted_by_app"].items()))
        lines.append(
            f"{diverted} breaker-diverted row(s) ({per_app}), replayed with their recorded "
            f"open circuits; {baseline['breaker_diverted_reproduced']} reproduced. They are "
            "included in model agreement.")
    failure_rows = baseline.get("recorded_failure_rows", 0)
    if failure_rows:
        lines.append(
            f"{failure_rows} simulated row(s) record a failed attempt. In both arms, replay "
            "treats each endpoint the row records as failed as failing on that row and "
            "fails over as the live gateway does; every other endpoint is assumed to answer.")
    cost = baseline.get("cost_usd")
    if cost is not None:
        line = (f"Cost of the simulated rows: recorded {_usd(cost['recorded'])}, replayed "
                f"(current arm) {_usd(cost['replayed'])}.")
        by_app = baseline.get("cost_by_app") or {}
        if by_app:
            line += " Per app (recorded / replayed): " + " · ".join(
                f"{app_id} {_usd(c['recorded'])} / {_usd(c['replayed'])}"
                for app_id, c in sorted(by_app.items())) + "."
        lines.append(line)
        guard_line = _guard_spend_line(cost, by_app)
        if guard_line:
            lines.append(guard_line)
    return lines


def _fidelity_notes(baseline: dict, rows: dict) -> list[str]:
    """Plain sentences both reports print under the agreement banner (B60),
    one per condition that holds; empty when none does.

    The two outcome disagreement counts are printed with their own
    denominators whenever they are non-zero, whatever `outcome_agreement`
    is: rejections are usually a small share of traffic, so every one of
    them can replay wrong while the rate stays above the 90% threshold."""
    notes: list[str] = []
    rejected = baseline["recorded_rejected"]
    wrongly_routed = baseline["recorded_rejected_but_routed"]
    if wrongly_routed:
        notes.append(
            f"{wrongly_routed} of {rejected} recorded rejection(s) replay as routed. Replay "
            "does not reproduce them, so \"newly served\" is understated for these rows -- "
            "check for drift since the export window (a budget, a declared context window "
            "or an endpoint's state).")
    wrongly_rejected = baseline["recorded_routed_but_rejected"]
    if wrongly_rejected:
        notes.append(
            f"{wrongly_rejected} of {baseline['outcome_rows_compared'] - rejected} row(s) "
            "recorded as routed replay as rejected. \"newly rejected\" is understated for "
            "these rows -- check for drift since the export window.")
    estimated = rows.get("estimated_tokens", 0)
    if estimated:
        notes.append(
            f"{estimated} row(s) had no backend token count (rejected, failed before a "
            "response, or served by a backend that reported no usage). Replay sizes and "
            "prices them from RouteForge's own routing token count and output-token "
            "estimate -- an estimate, not a bill.")
    note = effort_note(rows)
    if note:
        notes.append(note)
    return notes


def effort_note(rows: dict, arms: tuple[str, str] = ("current", "proposed")) -> str | None:
    """B81 step 2a: the one line that says how many rows had their reasoning
    effort changed by replay and how each arm priced them, or None when no
    row's effort changed (`rows_block`). `arms` names the two arms as the
    caller's report calls them."""
    if "effort_changed" not in rows:
        return None
    est, unp = rows["effort_estimated"], rows["effort_unpriced"]
    a, b = arms
    return (
        f"{rows['effort_changed']} row(s) had their reasoning effort changed by replay "
        f"in at least one arm. Priced at the observed median completion tokens of that "
        f"model at that level (an estimate, not a bill): {a} {est['current']}, "
        f"{b} {est['proposed']}. Could not be priced (fewer than "
        f"{EFFORT_MIN_SAMPLES} recorded rows of the pair), so their recorded tokens "
        f"stand: {a} {unp['current']}, {b} {unp['proposed']}. The route never "
        "changes with the effort; quality is not simulated.")


def render_report(sim: dict) -> str:
    """The `report.md` document (spec §8), in the order: caveat, the two
    baseline agreements, baseline warnings and notes, headline, new
    rejections, moves, by-app, by-workload, latency/quality sources,
    excluded rows."""
    lines: list[str] = ["> " + line for line in REPORT_CAVEAT.split("\n")]
    lines.append("")

    baseline = sim["baseline"]
    lines.append(_agreement_line(baseline))
    lines.append("")
    for line in replay_state_lines(baseline):
        lines.append(line)
        lines.append("")
    if baseline["warning"]:
        lines.append(
            f"> **Warning:** baseline agreement is only {baseline['agreement'] * 100:.1f}% "
            f"across {baseline['rows_compared']} compared rows (below the 90% threshold). "
            "Treat the headline diff as noisier than usual -- see spec §7 for causes.")
        lines.append("")
    if baseline["overflow_contradicted"]:
        lines.append(
            f"> **Note:** {baseline['overflow_contradicted']} row(s) served by an endpoint "
            "replay predicts would overflow -- check that endpoint's declared "
            "context_window.")
        lines.append("")
    if baseline["outcome_warning"]:
        lines.append(
            f"> **Warning:** baseline outcome agreement is only "
            f"{baseline['outcome_agreement'] * 100:.1f}% across "
            f"{baseline['outcome_rows_compared']} simulated rows (below the 90% threshold). "
            "Replay serves or rejects requests differently from the record this often.")
        lines.append("")
    for note in _fidelity_notes(baseline, sim["rows"]):
        lines.append(f"> **Note:** {note}")
        lines.append("")

    lines += _assumption_lines(sim["assumptions"])

    lines.append("## Headline")
    lines.append("")
    lines += _metrics_table(sim["totals"])
    lines.append("")

    lines.append("## New rejections")
    lines.append("")
    lines += _new_rejection_lines(sim["new_rejections"])
    lines.append("")

    lines.append("## Moves")
    lines.append("")
    lines += _move_lines(sim["moves"])
    lines.append("")

    lines.append("## By app")
    lines.append("")
    for app_id in sorted(sim["by_app"]):
        lines.append(f"### {app_id}")
        lines.append("")
        lines += _metrics_table(sim["by_app"][app_id])
        lines.append("")

    lines.append("## By workload")
    lines.append("")
    for wl in sorted(sim["by_workload"]):
        lines.append(f"### {wl}")
        lines.append("")
        lines += _metrics_table(sim["by_workload"][wl])
        lines.append("")

    lines.append("## Latency and quality sources")
    lines.append("")
    sources = sim["sources"]
    for arm in ("current", "proposed"):
        lines.append(f"### {arm}")
        lines.append(f"- latency: {sources[arm]['latency']}")
        lines.append(f"- quality: {sources[arm]['quality']}")
    lines.append("")

    lines.append("## Excluded rows")
    lines.append("")
    lines += _excluded_lines(sim["rows"]["excluded"])

    return "\n".join(lines) + "\n"
