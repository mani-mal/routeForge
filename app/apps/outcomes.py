"""Pure, content-free builders for `routing_outcomes` rows (P2b-2 Task 2).

CONTENT-FREE BY CONTRACT: every value a function in this module puts into an
outcome row is an id, an enum member, a number, an entity TYPE (never an
entity VALUE), or a version hash. Nothing here ever reads or copies
prompt/completion text, tool-call arguments, or any DecisionRecord /
RejectedCandidate / VerificationRecord `reason` string / upstream error
text -- `rejected` rows keep only `name` and `code` (never `reason`,
`provider`, `tier` or `display_name`). This module must never import
`app/eval`.

Every function here is a pure dict-in/scalar-in, dict-out/scalar-out
transform: no I/O, no database, no clock reads. `app/apps/models.py`'s
`RoutingOutcome` owns the column names the returned dicts key on -- read it
before changing a key here. Callers (a later task) are responsible for
calling `parse_workload` once per request and threading its result into
`build_ok_outcome`/`build_failure_outcome`, and for handing `write_outcome`
(app/apps/store.py) the dict this module returns.
"""
from __future__ import annotations

import math
import re

# --- constants --------------------------------------------------------

# `content_blocked` / `content_guard_unavailable`: step 2's content guard
# refused the request (or could not check it) before any routing decision.
STATUSES = ("ok", "backend_failed", "verify_failed", "no_eligible", "context_overflow",
            "cancelled", "content_blocked", "content_guard_unavailable",
            # B82: every eligible endpoint was at its max_concurrent.
            "at_capacity")
VERIFY_MODES = ("not_required", "verified", "failed", "waived_stream", "incremental")
BUCKETS = ("<1k", "1k-4k", "4k-16k", "16k-64k", ">64k")

# Client-declared workload tag: lower-cased, 1-64 chars, alnum plus
# `._-`, first char alnum. A 65-char (or longer) tag, or anything with
# whitespace/markup, fails to match and is dropped rather than truncated.
_WORKLOAD_RE = re.compile(r"^[a-z0-9][a-z0-9._-]{0,63}$")

# `outcome_feedback.value_cat` shape (P2b-2 Task 5): the same shape a
# Langfuse categorical score value is expected to have -- an unparseable
# value is refused outright, never truncated or coerced.
# `/` is allowed so a `preferred_model` score can name a slashed model slug
# (e.g. `nvidia/llama-3.1-nemotron-nano-8b-v1`); 100 chars matches
# `OutcomeFeedback.value_cat` and `RoutingOutcome.chosen`.
_FEEDBACK_VALUE_CAT_RE = re.compile(r"^[A-Za-z0-9._:/-]{1,100}$")


def feedback_values(score_name: str, value: float | str
                    ) -> tuple[float | None, str | None] | None:
    """`(value_num, value_cat)` for one `outcome_feedback` row from a
    `/v1/feedback`-shaped `value`. A string becomes `value_cat` -- checked
    against `_FEEDBACK_VALUE_CAT_RE`; a value that fails is refused (`None`
    is returned for the whole pair, not a truncated/coerced string) rather
    than stored. Anything else becomes `value_num` as a plain float --
    refused (`None`) when it is not finite (NaN or +/-inf), which no score
    means and which would poison every mean the report takes.

    `score_name` is accepted for callers' symmetry with `post_score`/
    `SCORE_NAMES` but does not change the parse -- whether a value is
    numeric or categorical is read off `value`'s own Python type, matching
    `post_score`'s own `isinstance(value, str)` split."""
    if isinstance(value, str):
        return (None, value) if _FEEDBACK_VALUE_CAT_RE.fullmatch(value) else None
    num = float(value)
    return (num, None) if math.isfinite(num) else None


def _validate_tag(raw: str) -> str | None:
    """Lower-case `raw` and return it if it matches `_WORKLOAD_RE`, else
    `None`. The single place both the header and metadata sources run their
    value through, so they can never accept different shapes."""
    lowered = raw.lower()
    return lowered if _WORKLOAD_RE.fullmatch(lowered) else None


def parse_workload(header: str | None, metadata: object) -> tuple[str | None, str]:
    """`(workload, workload_source)` from a client-supplied header and/or a
    request `metadata` value, where `workload_source` is `client`, `none` or
    `invalid`.

    Precedence: a non-`None` header is authoritative -- if present it is
    validated (lower-cased, matched against `_WORKLOAD_RE`) and that is the
    whole decision; metadata is never consulted once a header was supplied,
    valid or not. With no header, `metadata` is consulted only when it is a
    dict: a present-but-malformed `metadata` (not a dict at all, or a
    `"workload"` value that is not a string) is `invalid` -- it was
    *supplied* but unusable, the same verdict a malformed header gets. A
    dict with no `"workload"` key, or `metadata is None`, means nothing was
    supplied at all -- `none`. Never raises: any malformed input is either
    `invalid` or `none`, never an exception.
    """
    if header is not None:
        tag = _validate_tag(header)
        return (tag, "client") if tag is not None else (None, "invalid")
    if metadata is None:
        return (None, "none")
    if not isinstance(metadata, dict):
        return (None, "invalid")
    if "workload" not in metadata:
        return (None, "none")
    value = metadata["workload"]
    if not isinstance(value, str):
        return (None, "invalid")
    tag = _validate_tag(value)
    return (tag, "client") if tag is not None else (None, "invalid")


def prompt_bucket(tokens: int) -> str:
    """One of `BUCKETS` for `tokens`. Upper bound exclusive: exactly 1000
    tokens is `"1k-4k"`, not `"<1k"`."""
    if tokens < 1_000:
        return "<1k"
    if tokens < 4_000:
        return "1k-4k"
    if tokens < 16_000:
        return "4k-16k"
    if tokens < 64_000:
        return "16k-64k"
    return ">64k"


def reply_shape(result) -> dict:
    """The content-free shape of a backend reply (B71 item 6): did it carry
    any text, how many tool calls, the backend's finish reason, and its
    reasoning tokens. Two numbers, a boolean and an enum -- never the text.
    An HTTP 200 with no text and no tool call is otherwise indistinguishable,
    on the record, from an answer."""
    return {
        "finish_reason": getattr(result, "finish_reason", None),
        "reply_has_text": bool((getattr(result, "text", "") or "").strip()),
        "reply_tool_calls": len(getattr(result, "tool_calls", None) or []),
        "reasoning_tokens": getattr(result, "reasoning_tokens", None),
    }


def outcome_context(ctx, *, max_tokens: int | None = None,
                    trajectory_key: str | None = None,
                    placement_raised_by: tuple[str, ...] = (),
                    placement_raised_to: str | None = None) -> dict:
    """The content-free policy features of an `ExecutionPolicyContext`,
    shared verbatim by `build_ok_outcome` and `build_failure_outcome` since
    both are known the moment the gate has run, win or lose downstream.
    `detected_entity_types` is sorted and de-duplicated -- TYPES only, never
    the entity values `ctx.detected_entities` never carries either."""
    return {
        "sensitivity": ctx.sensitivity,
        "risk_class": ctx.risk_class,
        # B150: what the router's floor read, and what `risk_min_score` set
        # aside (types and counts), taken from the context the gate built.
        "floor_risk_class": ctx.risk_class_for_floor,
        "risk_ignored_entities": dict(ctx.risk_ignored_entities),
        "onprem_only": ctx.onprem_only,
        "detected_entity_types": sorted(set(ctx.detected_entities)),
        "app_policy_version": ctx.app_policy_version,
        # B55: the client's model pin (None = unpinned; the gate already maps
        # `model: "auto"` to None) and its output-token cap (None = no cap;
        # the caller reads it with `app/routing/router.py::client_output_cap`).
        # A model slug and an int -- content-free.
        "requested_model": ctx.requested_model,
        "max_tokens": max_tokens,
        # B81: the client's reasoning effort (None = not sent); a closed enum.
        "reasoning_effort": getattr(ctx, "reasoning_effort", None),
        # B81 step 2a: the request's randomised effort arm (`request_arm`),
        # known before any candidate is. Added only when the request has one,
        # so a non-opted context is exactly what it was before.
        **_request_arm(ctx),
        # B72: a hash and TYPES -- content-free.
        "trajectory_key": trajectory_key,
        "inherited_entity_types": sorted(set(getattr(ctx, "inherited_entities", ()) or ())),
        # B71 item 7: TYPES that fired a rule which tightened placement, and
        # the residency it tightened to. Both None when placement did not move.
        "placement_raised_by": sorted(placement_raised_by) if placement_raised_by else None,
        "placement_raised_to": placement_raised_to if placement_raised_by else None,
        # B95: the client's governance hint -- a validated label and the
        # canonical narrowings (fixed vocabulary). Added only when a hint was
        # accepted, so a no-hint context is exactly what it was before.
        **({"governance_state": ctx.governance_state,
            "governance_narrowing": list(ctx.governance_narrowing)}
           if getattr(ctx, "governance_state", None) is not None else {}),
    }


def _request_arm(ctx) -> dict:
    policy = getattr(ctx, "effort_policy", None)
    if policy is None:
        return {}
    from app.routing.effort import request_arm  # lazy: effort imports this module
    arm = request_arm(policy, ctx)
    return {"reasoning_effort_arm": arm} if arm is not None else {}


def _request_effort(row: dict, outcome_ctx: dict) -> dict:
    """B81 step 2a: the effort columns that describe the REQUEST, applied last
    by both builders over what the hop gave.

    - `reasoning_effort_arm` is the request's arm (`outcome_context`), on
      every row of the request -- served, failed over, failed, cache hit -- so
      the A/B never loses a treatment failure as `no_arm`.
    - `reasoning_effort_source` is `client` when the client sent a level, on
      any ceiling (with `reasoning_effort_sent` that level, the value on the
      wire); a hop that says `router` or `client` is kept as it is.
    """
    arm = outcome_ctx.get("reasoning_effort_arm")
    if arm is not None:
        row["reasoning_effort_arm"] = arm
    client = outcome_ctx.get("reasoning_effort")
    if client is not None and row.get("reasoning_effort_source") in (None, "none"):
        row["reasoning_effort_source"] = "client"
        row["reasoning_effort_sent"] = client
    return row


# --- trace parsing (build_ok_outcome helpers) --------------------------

def decision_trace(records) -> list[dict]:
    """Gateway DecisionRecords dumped WITHOUT any free-text `reason` (the
    record's own and every rejected candidate's). What remains is ids, enums,
    numbers and scoring provenance -- enough for `trace_features` to read,
    nothing a leak could ride on. Takes the pydantic records (duck-typed on
    `model_dump`) so no caller ever holds a reason string even transiently.
    A failed request's routing detail rides on this (B70 item 2)."""
    dropped = {"reason": True, "rejected": {"__all__": {"reason"}}}
    return [r.model_dump(exclude=dropped) for r in records]


def outcome_trace(records, vrec) -> list[dict]:
    """The content-free trace a `verify_failed` outcome row is built from:
    `decision_trace(records)` plus the VerificationRecord, also without its
    `reason`."""
    return decision_trace(records) + [vrec.model_dump(exclude={"reason"})]


ROUTE_REASONS = ("failover", "escalation", "quality_floor", "placement", "risk_floor",
                 "length_tier", "only_eligible", "other", "no_failover",
                 "advisor")   # B108

_TIER_RANK = {"cheap": 0, "mid": 1, "frontier": 2}


def _rank(tier: str | None) -> int | None:
    return _TIER_RANK.get(tier) if isinstance(tier, str) else None


def derive_route_reason(*, cache_hit: bool, attempts: list[str],
                        chosen_tier: str | None, tier_target: str | None,
                        complexity_tier: str | None, rejected: list[dict],
                        n_eligible: int | None, served_hops: int = 1,
                        floor_status: str | None = None,
                        tier_downgraded: bool = False,
                        advisor: bool = False) -> str | None:
    """Why the served model is in the tier it is. Content-free enum; first
    match wins. Unknown tier strings compare as not-below / not-above.

    `served_hops` is the number of router hops that served a model;
    `n_eligible` is None when the first hop carries no `scoring` record (that
    is "unknown", never evidence of a single eligible candidate).

    - `failover`: some attempted model was not served (attempts > served hops),
      or (B71) an open circuit moved the served tier below the targeted one
      (`tier_downgraded`) -- the tier is then explained by the diversion.
    - `escalation`: more than one served hop (confidence escalation), no failure.
    - `quality_floor` (B80): an ENFORCED quality floor was met
      (`floor_status == "met"`), so the served model is the cheapest
      qualifier. Shadow and unmet statuses never claim it -- the floor did not
      pick the model then.
    - `placement`: a placement-rejected candidate sat at or above the length
      tier but below the served tier -- placement, not length, forced the tier up.
    - `advisor` (B108): `advisor` is True when the Switchyard advisor's tier
      was APPLIED, and the caller then passes that tier as `complexity_tier`
      (it replaced the length tier as the soft target). Where `length_tier`
      would be returned, `advisor` is; every other reason reads the same.
    """
    from app.policy.feasible import (PROMPT_RETENTION_NOT_ALLOWED,
                                     RAW_SENSITIVE_NOT_ACCEPTED, REGION_NOT_ALLOWED,
                                     RESIDENCY)
    if cache_hit or not attempts:
        return None
    if len(attempts) > served_hops or tier_downgraded:
        return "failover"
    if served_hops > 1:
        return "escalation"
    if floor_status == "met":
        return "quality_floor"
    placement = {RESIDENCY, REGION_NOT_ALLOWED, PROMPT_RETENTION_NOT_ALLOWED,
                 RAW_SENSITIVE_NOT_ACCEPTED}
    chosen_r, tt, ct = _rank(chosen_tier), _rank(tier_target), _rank(complexity_tier)
    if chosen_r is not None:
        for r in rejected:
            rr = _rank(r.get("tier"))
            if (r.get("code") in placement and rr is not None and rr < chosen_r
                    and (ct is None or rr >= ct)):
                return "placement"
    if tt is not None and ct is not None and tt > ct:
        return "risk_floor"
    if chosen_tier is not None and chosen_tier == complexity_tier:
        return "advisor" if advisor else "length_tier"
    if n_eligible == 1:
        return "only_eligible"
    return "other"


def _router_hops(trace: list[dict]) -> list[dict]:
    return [e for e in trace if e.get("step") == "router"]


def _is_effort_resend_failure(e: dict) -> bool:
    """B81 step 2a: the failed effort-first RE-SEND -- a failed gateway hop at
    the router's `escalated` level. It re-sent to the model that had just
    served, and the gateway kept that answer (`_keep_served`), so it is no
    failover: it is excluded from the failover count and from `route_reason`,
    and stays on the trace and in `backend_errors`. Only the re-send carries
    `escalated` (`escalate_effort`); a first attempt never does."""
    return (e.get("step") == "gateway" and e.get("chosen") is None
            and e.get("reasoning_effort_reason") == "escalated")


def _is_failed_decision_hop(e: dict) -> bool:
    """A failed gateway hop: the router picked a candidate (its `scoring` is
    real) but the backend call failed, so nothing was served."""
    return (e.get("step") == "gateway" and e.get("chosen") is None
            and bool(e.get("scoring")))


def _rejected_rows(rejected) -> list[dict]:
    """Normalize any iterable of RejectedCandidate-shaped mappings down to
    `{name, code}` only -- never `reason`, which is free text an operator or
    a client can put anything in (CLAUDE.md rule 2 applies to this table
    too, per the module docstring)."""
    return [{"name": r["name"], "code": r.get("code")} for r in rejected]


def _attempts(trace: list[dict]) -> list[str]:
    """Every model tried, in hop order: a failed gateway hop's `attempted`
    model, interleaved with each router hop's served `chosen`, sorted by
    `hop_index` (defaulting to 0 for a hand-built fixture that omits it --
    real trace entries always carry one).

    `attempted` is authoritative: under an enforced quality floor (B80) the
    tried model is the cheapest qualifier, not necessarily the top-scored
    one. Only a record written before `attempted` existed falls back to its
    first-scored candidate, which is what the gateway tried back then."""
    ordered: list[tuple[int, str]] = []
    for e in trace:
        if e.get("step") == "gateway" and e.get("chosen") is None and e.get("scoring"):
            if e.get("attempted"):
                ordered.append((e.get("hop_index", 0), e["attempted"]))
                continue
            candidates = (e.get("scoring") or {}).get("candidates") or []
            if candidates:
                ordered.append((e.get("hop_index", 0), candidates[0]["name"]))
        elif e.get("step") == "router" and e.get("chosen") is not None:
            ordered.append((e.get("hop_index", 0), e["chosen"]))
    ordered.sort(key=lambda pair: pair[0])
    return [name for _, name in ordered]


_ERROR_KEYS = ("type", "http_status", "kind")


def backend_errors(trace: list[dict]) -> list[dict] | None:
    """B117: one `{model, type, http_status, kind}` entry per FAILED attempt, in
    hop order (the order of `attempts`), read from the `backend_error` the
    gateway put on each failed hop (a failed gateway hop, or a streamed
    request's router hop). Only the four whitelisted keys are copied, so
    nothing else a hand-built trace carries can ride along -- plus, B81 step
    2a, `effort_escalation: true` on the failed effort-first re-send
    (`_is_effort_resend_failure`), absent otherwise. None when no attempt
    failed."""
    found: list[tuple[int, dict]] = []
    for e in trace:
        be = e.get("backend_error")
        if not isinstance(be, dict):
            continue
        model = e.get("attempted") or e.get("chosen")
        entry = {"model": model, **{k: be.get(k) for k in _ERROR_KEYS}}
        if _is_effort_resend_failure(e):
            # B81 step 2a: the failed effort-first re-send, marked so a reader
            # (the policy simulator) never has to infer it. A closed bool.
            entry["effort_escalation"] = True
        found.append((e.get("hop_index", 0), entry))
    found.sort(key=lambda pair: pair[0])
    return [entry for _, entry in found] or None


def _verify_mode(entry: dict | None) -> str | None:
    """Map a `step == "verify"` trace entry to one of `VERIFY_MODES`, or
    `None` when no verify entry exists at all (unreachable on a real `ok`
    response, defensive for a hand-built fixture).

    Reason prefixes are checked BEFORE `required`. On the real streaming
    paths (`app/pipeline.py` `run_stream`, ~line 1166) `onprem_only`/
    `require_verification` requests are floored out before any unverified
    stream starts, so the record `run_stream` builds always carries
    `required=False` (see `app/pipeline.py` ~1286 and
    `app/api/routes.py::_finalize_stream`'s `verify_reason`/`verify_performed`
    overwrite, ~1275-1278) -- `stream_unverified`'s
    `reason="waived: stream_unverified"` and `incremental_verify`'s
    `reason="incremental"` are BOTH `required=False` in every real row. If
    `required` were checked first, every real `waived_stream`/`incremental`
    outcome would be misrecorded `not_required`, losing the distinction the
    column exists to carry."""
    if entry is None:
        return None
    reason = entry.get("reason") or ""
    if reason.startswith("waived"):
        return "waived_stream"
    if reason == "incremental":
        return "incremental"
    if not entry.get("required"):
        return "not_required"
    if not entry.get("passed"):
        return "failed"
    return "verified"


def response_evidence(trace: list[dict]) -> dict:
    """B96: the gateway-only evidence a controller reads off the response
    `policy` block -- the step-9 verdict (`VERIFY_MODES`, via the same
    `_verify_mode` the outcome row's `verify_mode` uses), how many backend
    calls failed on this request, and each failure's closed `kind` in attempt
    order (via the same `backend_errors` the row's column uses). B81 step 2a:
    a failed effort-first re-send is in the kinds but not in
    `failover_attempts` -- the served answer was kept. Enums and an
    int only: never a reason string, class name, status or model text, so the
    block stays content-free and the row and response cannot disagree."""
    verify = next((e for e in trace if isinstance(e, dict)
                   and e.get("step") == "verify"), None)
    errors = backend_errors([e for e in trace if isinstance(e, dict)]) or []
    # B81 step 2a: a failed effort-first re-send failed, but nothing failed
    # OVER -- the served answer was kept. It stays in `backend_error_kinds`.
    resends = sum(1 for e in trace if isinstance(e, dict)
                  and isinstance(e.get("backend_error"), dict)
                  and _is_effort_resend_failure(e))
    return {
        "verification_verdict": _verify_mode(verify),
        "failover_attempts": len(errors) - resends,
        "backend_error_kinds": [e.get("kind") or "other" for e in errors],
    }


def build_ok_outcome(resp: dict, *, request_id: str, application_id: str,
                      outcome_ctx: dict, routing_policy_version: str,
                      workload: str | None, workload_source: str,
                      outcome_session: str | None = None,
                      requested_alias: str | None = None,
                      request_shape: dict | None = None,
                      request_started_at=None) -> dict:
    """A `routing_outcomes` row for a request that was served (`status ==
    "ok"`), built entirely from `resp` (a finished `Pipeline.run` response
    dict) and the caller-supplied ids/versions/workload tag. Reads only the
    content-free keys documented on the module (and the task-2 brief):
    `trace_id`, `usage.{prompt,completion}_tokens`, `cost.total_usd`,
    `policy.endpoint_registry_version`, and the trace (through
    `trace_features`, which owns the hop semantics). Never reads
    `resp["choices"]`, `resp["raw_completion"]`, `resp["sanitized_prompt"]`,
    or any DecisionRecord `reason` field.

    `complexity` is read off `outcome_ctx.get("complexity")` (`None` when
    absent): it is computed inside `Pipeline.run` (`comp.tokens_after /
    2000`) but never placed on `resp`, so it is not a content-free key this
    function can read off `resp` itself -- a later task threads it into
    `outcome_ctx` instead (e.g. by adding it alongside `outcome_context`'s
    other fields) and it flows through here unchanged.

    `eligible` falls back to `[chosen]` only when a chosen model exists
    (i.e. some router hop actually served one); with no scoring AND no
    chosen model it is `[]`, never `[None]`.
    """
    usage = resp.get("usage") or {}
    cost = resp.get("cost") or {}
    policy = resp.get("policy") or {}
    trace = resp.get("trace") or []
    prompt_tokens = usage.get("prompt_tokens", 0)

    row = {
        "request_id": request_id,
        "application_id": application_id,
        "trace_id": resp.get("trace_id"),
        "status": "ok",
        "app_policy_version": outcome_ctx.get("app_policy_version"),
        "endpoint_registry_version": policy.get("endpoint_registry_version"),
        "routing_policy_version": routing_policy_version,
        "workload": workload,
        "workload_source": workload_source,
        "session": outcome_session,
        "requested_alias": requested_alias,
        # B123: `ChatRequest.shape()` -- closed-set keys, counts only.
        "request_shape": request_shape,
        "complexity": outcome_ctx.get("complexity"),
        "prompt_tokens_bucket": prompt_bucket(prompt_tokens),
        **_policy_features(outcome_ctx),
        **_switchyard_features(outcome_ctx),
        "cost_usd": cost.get("total_usd", 0.0),
        # B134: guard spend inside `cost_usd`; 0.0 (known) when no guard ran.
        "guard_cost_usd": cost.get("guard_cost_usd") or 0.0,
        "latency_ms": sum(e.get("latency_ms", 0.0) for e in trace),
        "prompt_tokens": prompt_tokens,
        "completion_tokens": usage.get("completion_tokens", 0),
        # B141: None (unreported) stays None; never coerced to 0.
        "cached_prompt_tokens": usage.get("cached_prompt_tokens"),
        # P3b: only a `no_eligible` row has a conflicting core.
        "conflicting_core": None,
        # B66 item 9: when the request entered RouteForge (the caller's clock;
        # this module reads none). `backend_ms` comes from the trace below.
        "request_started_at": request_started_at,
    }
    row.update(trace_features(trace, outcome_ctx.get("complexity_tier"),
                                  applied_advisor_tier(outcome_ctx)))
    return _request_effort(row, outcome_ctx)


# B104/B105: outcome-row column -> key of the advisor record the pipeline
# stashes at `outcome_ctx["switchyard"]` (ids, enums, a number, a bool).
SWITCHYARD_COLUMNS: dict[str, str] = {
    "switchyard_mode": "mode",
    "switchyard_role": "role",
    "switchyard_tier": "tier",
    "switchyard_confidence": "confidence",
    "switchyard_agreed": "agreed",
    "switchyard_fallback_cause": "fallback_cause",
    # B108: the proposal was passed to the router (enforce).
    "switchyard_applied": "applied",
}


def _switchyard_features(outcome_ctx: dict) -> dict:
    """The Switchyard advisor's columns, all null when it did not run. Read
    from the pipeline's own allowlisted record, never re-derived; copied by
    both builders so a served and a failed row agree."""
    advice = outcome_ctx.get("switchyard") or {}
    return {col: advice.get(key) for col, key in SWITCHYARD_COLUMNS.items()}


def _policy_features(outcome_ctx: dict) -> dict:
    """The request features both builders copy off `outcome_ctx`, so a
    served and a rejected row can never disagree about them. `routing_tokens`
    (B60) is the token count the router was given -- a count, never text --
    and is `None` when the request never reached compression."""
    return {
        "sensitivity": outcome_ctx.get("sensitivity"),
        "risk_class": outcome_ctx.get("risk_class"),
        "floor_risk_class": outcome_ctx.get("floor_risk_class"),
        "risk_ignored_entities": outcome_ctx.get("risk_ignored_entities"),
        "onprem_only": outcome_ctx.get("onprem_only"),
        "detected_entity_types": list(outcome_ctx.get("detected_entity_types") or []),
        "requested_model": outcome_ctx.get("requested_model"),
        "max_tokens": outcome_ctx.get("max_tokens"),
        "reasoning_effort": outcome_ctx.get("reasoning_effort"),
        "routing_tokens": outcome_ctx.get("routing_tokens"),
        "trajectory_key": outcome_ctx.get("trajectory_key"),
        "inherited_entity_types": list(outcome_ctx.get("inherited_entity_types") or []),
        # B71 item 7: None when placement was not tightened by detection.
        "placement_raised_by": outcome_ctx.get("placement_raised_by") or None,
        "placement_raised_to": outcome_ctx.get("placement_raised_to"),
        # B95: None when no governance hint was sent.
        "governance_state": outcome_ctx.get("governance_state"),
        "governance_narrowing": outcome_ctx.get("governance_narrowing"),
        # B71 item 6: absent (None) on a row whose request never got a reply.
        "finish_reason": outcome_ctx.get("finish_reason"),
        "reply_has_text": outcome_ctx.get("reply_has_text"),
        "reply_tool_calls": outcome_ctx.get("reply_tool_calls"),
        "reasoning_tokens": outcome_ctx.get("reasoning_tokens"),
        # B69: the tool-argument bar's counts -- two ints and entity TYPES.
        # None on a row written before the gate ran.
        "tool_arg_redactions": outcome_ctx.get("tool_arg_redactions"),
        "tool_arg_skipped": outcome_ctx.get("tool_arg_skipped"),
        "tool_arg_skipped_types": (list(outcome_ctx["tool_arg_skipped_types"])
                                   if outcome_ctx.get("tool_arg_skipped_types")
                                   is not None else None),
    }


def applied_advisor_tier(outcome_ctx: dict) -> str | None:
    """B108: the Switchyard advisor's tier when it was APPLIED to this
    request (it replaced the length-derived tier target), else None."""
    sw = outcome_ctx.get("switchyard") or {}
    return sw.get("tier") if sw.get("applied") is True else None


def trace_features(trace: list[dict], complexity_tier: str | None = None,
                   advisor_tier: str | None = None) -> dict:
    """The routing and verification columns of an outcome row, read from a
    content-free trace (a list of DecisionRecord / VerificationRecord /
    CacheRecord dumps). The ONE place a trace is read -- `build_ok_outcome`
    and a `verify_failed` `build_failure_outcome` both use it. Never reads a
    `reason` except the verify record's, and only to match the pipeline's own
    fixed `waived*`/`incremental` markers (see `_verify_mode`).

    Hop semantics (spec §13, final review ruling #4):

    - `eligible`, `scoring`, `tier_target`, `rejected` describe the request's
      FIRST routing decision -- the first trace entry that is a router hop or
      a failed gateway hop carrying `scoring` (the decision that picked the
      first attempt). After a failover that is the failed hop; after a
      confidence escalation it is the first, unserved router hop.
      `tier_target` is that hop's own (a failed gateway hop records it too);
      it never falls back to a later router hop.
    - `circuit_bypass` is True when ANY decision hop -- router or failed
      gateway -- bypassed an open circuit.
    - `scoring.tier_downgrade` (B70/B71) is the LAST decision hop's
      `tier_downgrade` -- the step below the targeted tier that a prior
      failure or an open circuit forced (usually on a later hop than the
      one `scoring` describes, so it is copied in); absent when none did.
    - `chosen` is the SERVED model: the last router hop with a `chosen`.
    - `attempts` is every model tried, in hop order.
    - `cache_hit` is True when a semantic-cache entry served the request (no
      router ran, so `chosen` stays null)."""
    router_hops = _router_hops(trace)
    chosen_hops = [h for h in router_hops if h.get("chosen") is not None]
    chosen = chosen_hops[-1]["chosen"] if chosen_hops else None
    first = next((e for e in trace
                  if e.get("step") == "router" or _is_failed_decision_hop(e)), None)
    scoring = first.get("scoring") if first else None
    if scoring:
        eligible = [c["name"] for c in scoring.get("candidates", [])]
    else:
        eligible = [chosen] if chosen is not None else []  # display only
    # The first decision's OWN tier target -- a failed gateway hop records it
    # too. Never borrowed from a later router hop, whose target may differ
    # after an escalation; an older trace without it reads null.
    tier_target = first.get("tier_target") if first else None
    decision_hops = [e for e in trace
                     if e.get("step") == "router" or _is_failed_decision_hop(e)]
    verify_entry = next((e for e in trace if e.get("step") == "verify"), None)
    attempts = _attempts(trace)
    cache_hit = any(e.get("step") == "cache" and e.get("hit") for e in trace)
    full_rejected = (first.get("rejected") or []) if first else []
    chosen_tier = chosen_hops[-1].get("chosen_tier") if chosen_hops else None
    # B80: the floor status of the FIRST served router hop. With more than
    # one served hop, escalation/failover win the reason anyway.
    first_floor = (((chosen_hops[0].get("scoring") or {}).get("quality_floor") or {})
                   if chosen_hops else {})
    downgrades = [h["tier_downgrade"] for h in decision_hops if h.get("tier_downgrade")]
    if isinstance(scoring, dict):
        scoring = {k: v for k, v in scoring.items() if k != "tier_downgrade"}
        if downgrades:
            scoring["tier_downgrade"] = downgrades[-1]
    return {
        "tier_target": tier_target,
        "eligible": eligible,
        "rejected": _rejected_rows(full_rejected),
        "route_reason": derive_route_reason(
            cache_hit=cache_hit,
            # B81 step 2a: a failed effort-first re-send is not a failover.
            attempts=_attempts([e for e in trace if not _is_effort_resend_failure(e)]),
            chosen_tier=chosen_tier,
            tier_target=tier_target,
            # B108: an applied advisor tier is the soft target in place of
            # the length tier, so the reason is read against it.
            complexity_tier=advisor_tier or complexity_tier,
            rejected=full_rejected,
            n_eligible=len(eligible) if scoring else None,
            served_hops=len(chosen_hops),
            floor_status=first_floor.get("status"),
            tier_downgraded=bool(downgrades),
            advisor=advisor_tier is not None),
        "attempts": attempts,
        "chosen": chosen,
        "scoring": scoring,
        "circuit_bypass": any(h.get("circuit_bypass") for h in decision_hops),
        "cache_hit": cache_hit,
        "verify_required": verify_entry.get("required") if verify_entry else None,
        "verify_performed": verify_entry.get("performed") if verify_entry else None,
        "verify_passed": verify_entry.get("passed") if verify_entry else None,
        "verify_mode": _verify_mode(verify_entry),
        "backend_errors": backend_errors(trace),
        # B67 item 1: the FIRST answer's confidence and its source (the first
        # router hop with a `chosen`) -- the figure compared against the
        # escalation threshold, which is what calibrating it needs. With no
        # escalation it is the served answer's. Later hops' figures are on
        # their own hops in the trace. Null with no served hop or on a trace
        # written before the fields existed.
        # B66 item 9: the SERVED call's own duration -- the last router hop
        # with a `chosen` is the answer's (`_keep_served` keeps it last too) --
        # never a failed attempt (recorded at 0) or an earlier escalated call.
        # None with no served hop: a cache hit, a failure.
        "backend_ms": _served_backend_ms(chosen_hops[-1] if chosen_hops else None),
        "answer_confidence": chosen_hops[0].get("answer_confidence") if chosen_hops else None,
        "answer_confidence_source": (chosen_hops[0].get("answer_confidence_source")
                                     if chosen_hops else None),
        # B81 step 2a: the router-chosen effort, read off the FIRST served hop
        # (the first decision hop when nothing served: a failed request).
        # Closed enums, content-free. A hop without the field (ceiling off)
        # reads source "none" and leaves the other four NULL. The builders
        # then lay the REQUEST's arm and a client's value over it
        # (`_request_effort`).
        **_effort_columns(chosen_hops[0] if chosen_hops
                          else (decision_hops[0] if decision_hops else None)),
    }


def _served_backend_ms(hop: dict | None) -> int | None:
    """The served router hop's `latency_ms` -- the backend adapter's own timing
    of that one call -- in whole milliseconds, rounded DOWN so it is never more
    than the row's `latency_ms` (a sum that includes it). None with no hop or
    an unusable figure (missing, not finite, negative)."""
    latency = hop.get("latency_ms") if hop else None
    if (not isinstance(latency, (int, float)) or isinstance(latency, bool)
            or not math.isfinite(latency) or latency < 0):
        return None
    return math.floor(latency)


_EFFORT_KEYS = ("reasoning_effort_sent", "reasoning_effort_source",
                "reasoning_effort_reason", "reasoning_effort_shadow",
                "reasoning_effort_arm")


def _effort_columns(hop: dict | None) -> dict:
    """The five effort columns from one hop. No hop -> all NULL; a hop with no
    effort field (feature off at the ceiling) -> source `none`, rest NULL."""
    if hop is None:
        return {k: None for k in _EFFORT_KEYS}
    out = {k: hop.get(k) for k in _EFFORT_KEYS}
    if out["reasoning_effort_source"] is None:
        out["reasoning_effort_source"] = "none"
    return out


def guard_block_record(record) -> dict | None:
    """B152: the content-free shape of the `GuardRecord` that refused a
    request, for `routing_outcomes.guard_block`: the step, the verdict, and
    each non-`allow` layer's name, model slug, outcome, categories, rule ids,
    reason code and (B133, when set) `action`. Never a score, latency, cost, rule value or any text;
    categories/rule ids are copied as the record holds them."""
    if record is None:
        return None
    layers = []
    for l in record.layers:
        if l.outcome == "allow":
            continue
        d = {"layer": l.layer, "model": l.model, "outcome": l.outcome,
             "categories": list(l.categories), "rule_ids": list(l.rule_ids),
             "error": l.error}
        # B133 `category_actions`: a monitor-only layer stays in the record
        # beside the layer that enforced. Key omitted when unset (v1 guard).
        if l.action is not None:
            d["action"] = l.action
        layers.append(d)
    return {"step": record.step, "verdict": record.verdict, "layers": layers}


def build_failure_outcome(*, status: str, request_id: str, application_id: str,
                           outcome_ctx: dict, routing_policy_version: str,
                           endpoint_registry_version: str | None,
                           workload: str | None, workload_source: str,
                           outcome_session: str | None = None,
                           requested_alias: str | None = None,
                           request_shape: dict | None = None,
                           attempts: tuple[str, ...] = (),
                           rejected: tuple = (),
                           latency_ms: float = 0.0,
                           trace: list[dict] | None = None,
                           prompt_tokens: int = 0,
                           completion_tokens: int = 0,
                           cost_usd: float = 0.0,
                           conflicting_core: dict | None = None,
                           routing_trace: list[dict] | None = None,
                           no_failover: bool = False,
                           guard_block: dict | None = None,
                           request_started_at=None) -> dict:
    """A `routing_outcomes` row for a request that never reached (or never
    completed) a served response. Fills what it is given -- `status`, the
    ids/versions, the policy-context features (known once the gate ran,
    regardless of what happened after), and whatever `attempts`/`rejected`
    the caller collected before the failure -- and leaves everything that
    presumes a served response (`chosen`, `scoring`, `eligible`,
    `prompt_tokens`/`completion_tokens`, `cost_usd`, the `verify_*` fields,
    `tier_target`, `prompt_tokens_bucket`) null or empty. `complexity` and
    `routing_tokens` (B60) are read off `outcome_ctx` like `build_ok_outcome`
    -- known the moment the gate/compression ran, independent of whether the
    request went on to fail. `prompt_tokens` stays 0 here: it is the
    backend's billed count, and no backend answered. `rejected` is normalized through the same
    `{name, code}`-only rule `build_ok_outcome` uses, regardless of what
    shape the caller's entries carry.

    `trace` (a `verify_failed` row only): the content-free trace the
    pipeline stashed before refusing a response step 9 failed -- a model WAS
    served, so the routing and verify columns are read from it through
    `trace_features`, exactly as for an `ok` row, and `prompt_tokens`/
    `completion_tokens`/`cost_usd` are the served attempt's real figures
    (`prompt_tokens_bucket` follows). `attempts`/`rejected` are then ignored.

    `conflicting_core` (a `no_eligible` row, P3b): the minimal conflicting
    core in `ConflictingCore.to_record()` shape -- requirement ids and their
    content-free details, endpoint state, and a count. Stored as given; the
    caller passes `None` for every other status.

    `routing_trace` (B70 item 2; a `backend_failed`/`context_overflow` row
    whose request reached the router): the content-free `decision_trace` of
    the gateway's records up to the failure. Its routing columns --
    `tier_target`, `eligible`, `rejected`, `scoring`, `circuit_bypass` --
    are read through `trace_features` exactly as for an `ok` row, and
    `attempts` falls back to its attempt chain when the caller gave none.
    Nothing was served, so `chosen`, cost and tokens stay empty.

    `no_failover` (B70 item 1): the request's only eligible endpoint failed
    and nothing was left to fail over to -- `route_reason` reads
    `no_failover`, distinguishing a feasible set of one from a generic
    backend failure.
    """
    row = {
        "request_id": request_id,
        "application_id": application_id,
        "trace_id": None,
        "status": status,
        "app_policy_version": outcome_ctx.get("app_policy_version"),
        "endpoint_registry_version": endpoint_registry_version,
        "routing_policy_version": routing_policy_version,
        "workload": workload,
        "workload_source": workload_source,
        "session": outcome_session,
        "requested_alias": requested_alias,
        "request_shape": request_shape,
        "tier_target": None,
        "route_reason": None,
        "complexity": outcome_ctx.get("complexity"),
        "prompt_tokens_bucket": None,
        **_policy_features(outcome_ctx),
        **_switchyard_features(outcome_ctx),
        "eligible": [],
        "rejected": _rejected_rows(rejected),
        "attempts": list(attempts),
        "chosen": None,
        "scoring": None,
        "circuit_bypass": False,
        "cache_hit": False,
        "cost_usd": 0.0,
        # B134: the caller (`routes._record_failure_outcome`) adds guard spend
        # to `cost_usd` after the build and sets this to the same share.
        "guard_cost_usd": 0.0,
        "latency_ms": latency_ms,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "verify_required": None,
        "verify_performed": None,
        "verify_passed": None,
        "verify_mode": None,
        "conflicting_core": conflicting_core,
        "backend_errors": None,
        "answer_confidence": None,
        "answer_confidence_source": None,
        # B152: the refusing guard record's content-free shape.
        "guard_block": guard_block,
        **{k: None for k in _EFFORT_KEYS},
        # B66 item 9: no call was served (a `verify_failed` row's trace below
        # says otherwise); the start is known whatever happened after.
        "backend_ms": None,
        "request_started_at": request_started_at,
    }
    if trace is None and routing_trace:
        f = trace_features(routing_trace, outcome_ctx.get("complexity_tier"),
                           applied_advisor_tier(outcome_ctx))
        row.update({k: f[k] for k in ("tier_target", "eligible", "rejected",
                                      "scoring", "circuit_bypass",
                                      "backend_errors", *_EFFORT_KEYS)})
        if not row["attempts"]:
            row["attempts"] = f["attempts"]
    if no_failover and trace is None:
        row["route_reason"] = "no_failover"
    if trace is not None:
        row.update(trace_features(trace, outcome_ctx.get("complexity_tier"),
                                  applied_advisor_tier(outcome_ctx)))
        row.update({
            "cost_usd": cost_usd,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "prompt_tokens_bucket": prompt_bucket(prompt_tokens),
        })
    return _request_effort(row, outcome_ctx)
