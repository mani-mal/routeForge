from __future__ import annotations

import json
from collections import Counter
from typing import Literal

from pydantic import (
    BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_serializer,
    model_validator,
)

RISK_CLASSES = ("low", "medium", "high")
RESIDENCIES = ("any", "private_cloud_ok", "onprem_only")

# OpenAI sampling/length knobs a client sets and expects the model to honour.
# Structural keys (model, messages, stream, tools, n) are deliberately absent:
# RouteForge owns those.
#: B82: the longest message role accepted (422 above it).
MAX_ROLE_CHARS = 32
#: B82: the largest output cap a request may send (422 above it).
MAX_OUTPUT_TOKENS = 1_000_000

FORWARDED_PARAMS = (
    "max_tokens", "max_completion_tokens", "temperature", "top_p", "stop", "seed",
    "presence_penalty", "frequency_penalty", "response_format", "parallel_tool_calls",
    # B81: the client's reasoning effort -- a requirement, forwarded verbatim.
    "reasoning_effort",
)

#: B81: the OpenAI `reasoning_effort` values, exactly the pinned openai SDK's
#: `openai.types.shared.ReasoningEffort` (tests/test_reasoning_effort.py pins
#: the two together). Anything else is a 422. "none" is a real client value
#: (reason not at all), distinct from sending no `reasoning_effort`.
REASONING_EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")
ReasoningEffort = Literal["none", "minimal", "low", "medium", "high", "xhigh", "max"]


# B123: content-part types, a CLOSED set. A part's `type` is a client-supplied
# string, so it is never recorded verbatim: anything outside this set counts as
# "other". The three text types carry their text in `text` (`input_text` and
# `output_text` are the OpenAI Responses-API spellings); every other type is
# non-text and is dropped -- RouteForge is a text-only router.
TEXT_PART_TYPES = frozenset({"text", "input_text", "output_text"})
KNOWN_PART_TYPES = TEXT_PART_TYPES | frozenset({
    "image_url", "input_image", "file", "input_file", "input_audio", "refusal",
})
STRING_CONTENT = "string"   # the shape bucket for plain-string content
OTHER = "other"
# Message roles, a CLOSED set for the same reason; anything else is "other".
KNOWN_ROLES = frozenset({"system", "developer", "user", "assistant", "tool", "function"})
# Roles that carry the client's instruction: one of these that arrives empty
# (no text, no tool_calls) is counted in the shape's `empty_messages`.
INSTRUCTION_ROLES = frozenset({"system", "developer", "user"})


def is_text_part(p: object) -> bool:
    """Is this content part one RouteForge keeps as text? `type` is
    client-supplied and may be any JSON value, so it is checked to be a string
    before the set lookup (an unhashable dict/list `type` must not raise)."""
    return (isinstance(p, dict) and isinstance(p.get("type"), str)
            and p["type"] in TEXT_PART_TYPES)


def part_type(part) -> str:
    """A content part's type, mapped onto `KNOWN_PART_TYPES` (else "other")."""
    t = part.get("type") if isinstance(part, dict) else None
    return t if isinstance(t, str) and t in KNOWN_PART_TYPES else OTHER


def role_bucket(role) -> str:
    """A message role, mapped onto `KNOWN_ROLES` (else "other")."""
    return role if isinstance(role, str) and role in KNOWN_ROLES else OTHER


class Message(BaseModel):
    """One chat message. Text-only by design.

    `content` arrives as a string or as a list of OpenAI content parts. A list
    is flattened to ONE string (parts joined by newlines) so every consumer --
    the PII gate first -- sees plain text. Parts of type `text`, `input_text`
    and `output_text` (`TEXT_PART_TYPES`) contribute their `text`. Every other
    part -- images, files, audio, refusals, unknown types -- is DROPPED:
    RouteForge routes text and invents no handling for the rest. A drop is
    never silent: `ChatRequest.shape()` counts it in `dropped_parts`, and the
    route logs one WARNING with the counts (B123). Extra keys on a part, like
    `cache_control`, are ignored."""

    # B82 security review: any role string is accepted (B123 buckets unknown
    # ones to "other"), but bounded -- the backend is sent it and bills it.
    role: str = Field(max_length=MAX_ROLE_CHARS)
    # Optional so an OpenAI tool-calling round-trip parses: an assistant turn
    # that ONLY requested tools carries `content: null` + `tool_calls`, and a
    # `role:"tool"` result carries `content` + `tool_call_id`. Kept a plain
    # str for every ordinary user/assistant turn. Consumers that read raw text
    # (the gate, compression, token counting) MUST coerce `content or ""`.
    content: str | None = None

    @field_validator("content", mode="before")
    @classmethod
    def _flatten_content_parts(cls, v):
        # OpenAI also allows content as a list of parts
        # ([{"type":"text","text":...}], as sent by Qwen Code and other
        # openai-SDK agents). See the class docstring for what is kept.
        if isinstance(v, list):
            texts: list[str] = []
            for p in v:
                if not is_text_part(p):
                    continue
                t = p.get("text")
                if t is not None and not isinstance(t, str):
                    # A ValueError becomes a 422 validation error; a TypeError
                    # from str.join would escape pydantic as an unhandled 500.
                    raise ValueError("a text content part's 'text' must be a string")
                texts.append(t or "")
            return "\n".join(texts)
        return v
    # OpenAI tool-calling fields. Accepted on request messages (so a client can
    # replay an assistant/tool turn back to us) and emitted on the response
    # assistant message. `tool_calls` items are OpenAI-shape dicts:
    # {id, type, function:{name, arguments}}.
    tool_calls: list[dict] | None = None
    tool_call_id: str | None = None   # on a role:"tool" result message
    name: str | None = None           # optional function/tool name on a tool message

    @field_validator("tool_calls", mode="before")
    @classmethod
    def _stringify_object_arguments(cls, v):
        # B126: the OpenAI spec makes `function.arguments` a JSON string, but
        # some clients replay it as an object. Normalise an object or list to
        # the string form here, at the boundary, so the gate scans and redacts
        # exactly what the backend is sent and a server that requires a string
        # accepts it. Works on copies. Any other non-string value is left
        # as-is: the gate still serialises it for scanning (`_arguments_text`).
        if not isinstance(v, list):
            return v
        # A non-string `function.name` is refused (422): the spec makes it a
        # string, and a name nothing can scan must never reach the backend.
        out = []
        for tc in v:
            fn = tc.get("function") if isinstance(tc, dict) else None
            if isinstance(fn, dict) and fn.get("name") is not None \
                    and not isinstance(fn["name"], str):
                raise ValueError("a tool call's 'function.name' must be a string")
            args = fn.get("arguments") if isinstance(fn, dict) else None
            if isinstance(args, (dict, list)):
                tc = {**tc, "function": {**fn, "arguments": json.dumps(args, ensure_ascii=False)}}
            out.append(tc)
        return out


class ChatRequest(BaseModel):
    model_config = ConfigDict(extra="allow")
    model: str = "auto"
    messages: list[Message]
    stream: bool = False
    # OpenAI tool-calling inputs. Declared (rather than left to extra="allow")
    # so the pipeline can read them reliably and thread them to the backend;
    # a client that supplies `tools` drives its OWN agent loop, so RouteForge
    # serves a single completion that may return `tool_calls` — see
    # Pipeline.run's `tool_mode` branch.
    tools: list[dict] | None = None
    tool_choice: str | dict | None = None
    # Output length caps. Declared (not left to extra="allow") because the
    # router prices a request at this cap: a string/list would 500 there and a
    # negative value would drive the cost estimate below the per-request cap.
    # `ge=1` makes every bad value a clean request-validation 4xx.
    # `le`: B82 security review -- no client-sized number may drive an
    # allocation or an absurd reservation; no model generates 1M tokens.
    max_tokens: int | None = Field(None, ge=1, le=MAX_OUTPUT_TOKENS)
    max_completion_tokens: int | None = Field(None, ge=1, le=MAX_OUTPUT_TOKENS)
    # B81: declared (not left to extra="allow") so an unknown value is a clean
    # 422 and the gate can carry it onto the context for the feasible set.
    # Never changed by RouteForge; None = the client did not send it.
    reasoning_effort: ReasoningEffort | None = None
    # B123: per content-part-type counts of the messages AS RECEIVED, taken
    # before `Message` flattens them (flattening is where non-text parts are
    # lost). `(content_parts, dropped_parts)`; closed-set keys, counts only.
    _part_counts: tuple[dict, dict] = PrivateAttr(default=({}, {}))

    @model_validator(mode="wrap")
    @classmethod
    def _count_content_parts(cls, data, handler):
        """Count the raw content parts on the way in. Runs once, over the
        client's own JSON, and keeps no text: one pass, two Counters. A
        request built from `Message` objects in code (already flattened) is
        counted from those -- strings only, nothing can have been dropped."""
        req = handler(data)
        raw = data.get("messages") if isinstance(data, dict) else None
        parts: Counter = Counter()
        dropped: Counter = Counter()
        for m in raw if isinstance(raw, list) else req.messages:
            content = (m.get("content") if isinstance(m, dict)
                       else getattr(m, "content", None))
            if isinstance(content, str):
                parts[STRING_CONTENT] += 1
            elif isinstance(content, list):
                for p in content:
                    kind = part_type(p)
                    parts[kind] += 1
                    if not is_text_part(p):
                        dropped[kind] += 1
        req._part_counts = (dict(parts), dict(dropped))
        return req

    def shape(self, *, tool_mode: bool) -> dict:
        """The request's content-free shape (B123): did it offer tools and how
        many, which serving path it takes (`tool_mode`, the caller's
        `_is_tool_conversation` result), messages per role, content parts per
        type, the parts flattening dropped, and how many instruction messages
        (system/developer/user) are empty after flattening. Every key is from a
        closed set (`KNOWN_ROLES`, `KNOWN_PART_TYPES`, "string", "other") and
        every value a count or a bool -- never a client string."""
        parts, dropped = self._part_counts
        return {
            "has_tools": bool(self.tools),
            "n_tools": len(self.tools or []),
            "tool_mode": bool(tool_mode),
            "message_roles": dict(Counter(role_bucket(m.role) for m in self.messages)),
            "content_parts": dict(parts),
            "dropped_parts": dict(dropped),
            "empty_messages": sum(
                1 for m in self.messages
                if m.role in INSTRUCTION_ROLES and not (m.content or "").strip()
                and not m.tool_calls),
        }

    def generation_params(self) -> dict:
        """The client's sampling/length parameters, to pass to the model."""
        extra = self.model_extra or {}
        out: dict = {}
        for k in FORWARDED_PARAMS:
            v = getattr(self, k) if k in type(self).model_fields else extra.get(k)
            if v is not None:
                out[k] = v
        return out


class Usage(BaseModel):
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    # Prompt tokens the provider served from its own prompt cache. 0 when the
    # provider does not report the field, or when no provider call happened
    # (a semantic-cache hit). Carried here so the meter in app/api/routes.py
    # can persist it: routes.py reads resp["usage"], never a GenerationResult.
    # B75: None = the provider did not report it (unknown), which is not 0.
    cached_prompt_tokens: int | None = 0


# Backend finish reasons that must reach the client verbatim (B113): both mean
# "this answer is NOT complete", which a client must never read as a clean end.
TERMINAL_BACKEND_FINISH_REASONS = frozenset({"length", "content_filter"})


def output_cap_reached(completion_tokens: int | None, max_tokens: int | None) -> bool:
    """True when a completion used the client's whole output budget (B116).

    `max_tokens` is the client's own cap (`router.client_output_cap`:
    `max_completion_tokens`, else `max_tokens`); None when it sent neither, and
    then nothing is reached -- RouteForge invents no cap. `completion_tokens`
    is the backend-reported count; None/0 (unreported) never reaches a cap."""
    return (max_tokens is not None and completion_tokens is not None
            and max_tokens > 0 and completion_tokens >= max_tokens)


def client_finish_reason(backend_reason: str | None, has_tool_calls: bool, *,
                         completion_tokens: int | None = None,
                         max_tokens: int | None = None) -> str:
    """The `finish_reason` RouteForge sends the CLIENT -- the one rule every
    response path (non-stream, verified_then_stream / keepalive chunking,
    stream_unverified, incremental_verify, the recorded live-stream response)
    goes through (B113).

    Precedence, highest first:
      1. the backend reported `length` or `content_filter` -> that value,
         with or without tool calls. A truncated tool call is still truncated
         (OpenAI reports `length` there too); an agent client that read it as
         `tool_calls`/`stop` would treat a cut-off turn as finished.
      2. the completion used the client's whole output cap
         (`completion_tokens >= max_tokens`, see `output_cap_reached`) ->
         `"length"`, whatever the backend's own label (B116). vLLM's tool
         parser finds a call in a cut-off turn and reports `tool_calls`; the
         token count is the only honest signal. The `tool_calls` array itself
         is left as-is -- only the reason changes.
      3. the turn ends in tool calls -> `"tool_calls"`.
      4. otherwise -> `"stop"`.

    `backend_reason` is the backend's own, enum-normalised finish reason
    (`GenerationResult.finish_reason`; None when it reported none, `"other"`
    for an unknown value) -- anything outside rule 1 falls through to the
    tool-call rule, so an unreported reason keeps the pre-B113 behaviour.

    Step 9 never overrides this: verification that rewrites/redacts the text
    leaves the backend's truncation in place (a redacted truncated answer is
    still truncated), and a verification FAILURE never produces a response at
    all (it raises; the route sends an error), so there is no competing
    verifier-set reason to rank. A semantic-cache hit replays `"stop"`, which
    is honest only because a `length`/`content_filter` answer -- or one that
    reached the client's cap -- is never stored (`Pipeline.run` skips the
    store and records `bypass_reason: truncated`)."""
    if backend_reason in TERMINAL_BACKEND_FINISH_REASONS:
        return backend_reason
    if output_cap_reached(completion_tokens, max_tokens):
        return "length"
    return "tool_calls" if has_tool_calls else "stop"


class Choice(BaseModel):
    index: int
    message: Message
    # Decided by `client_finish_reason` above: "stop" for a normal answer;
    # "tool_calls" when the assistant message carries tool_calls (OpenAI
    # clients switch on this to run their tools); the backend's "length" /
    # "content_filter" when it reported one (B113); "length" when the
    # completion used the client's whole output cap (B116).
    finish_reason: str = "stop"


class ChatResponse(BaseModel):
    id: str
    object: str = "chat.completion"
    # Unix-epoch seconds. REQUIRED by OpenAI-compatible clients (the openai
    # SDK's ChatCompletion model rejects a response without it) — omitting it
    # was why every turn failed before reaching a tool. Set in routes._finalize.
    created: int = 0
    model: str
    choices: list[Choice]
    usage: Usage
    trace: list[dict] = Field(default_factory=list)


class Entity(BaseModel):
    type: str
    start: int
    end: int
    value: str  # never leaves the gate
    # Optional confidence, set by CustomRecognizer so EffectiveDetector's dedupe
    # can break same-span/same-length ties deterministically (highest wins).
    # Built-in RegexDetector entities leave this None (longest-span-wins only).
    score: float | None = None
    # Where the match came from, when that matters to a consumer: "custom" for
    # an operator-declared CustomRecognizer. The tool-argument bar (B69,
    # app/policy/gate.py) never drops a custom match whatever its score -- the
    # operator declared that pattern, exactly as `pii_score_threshold` never
    # culls one (FilteredDetector wraps only the base detector). None = a
    # built-in recognizer.
    source: str | None = None
    # Set by `dedupe` on a MERGED span when any member of its overlap cluster
    # was itself exempt from the tool-argument bar (`merge.exempt_from_score_bar`:
    # unscored, custom, a PROTECTED type). The merged span takes type/score/
    # source from its best member only, so without this a weak Presidio match
    # overlapping an SSN or a custom match could carry the whole span below the
    # bar. Read by the bar only; detection, placeholders and types ignore it.
    bar_exempt: bool = False
    # Set by `dedupe` on a MERGED span when any member of its overlap cluster
    # was a PROTECTED type (US_SSN) -- the merged span may be TYPED after a
    # non-protected best member (PHONE_NUMBER 0.75 absorbing US_SSN 0.4).
    # Narrower than `bar_exempt` (which also covers unscored/custom members):
    # this one is what FilteredDetector's denylist / threshold / exempt
    # patterns must never drop. Read via `merge.is_protected`.
    contains_protected: bool = False


class EffortPolicy(BaseModel, frozen=True):
    """B81 step 2a: the request's reasoning-effort policy, resolved once by
    `app/routing/effort.py::resolve_effort_policy` in `build_context` and
    carried on the context. Content-free: closed enums and one number.

    `ceiling` is the deployment `routing.yaml` mode; `mode` the EFFECTIVE mode
    for this app (min(ceiling, app), an app with no setting capped at
    `shadow`; any unparseable stored value denies to `off`). `level` is the
    policy level for this request's workload (`level_source` says whether it
    came from a workload table or the deployment `default`); `None` = no
    level, so the router abstains. A routing preference only: placement,
    eligibility and every protection value are decided without it
    (CLAUDE.md rule 2a). The defaults are `off`, so a hand-built context
    behaves exactly as before.
    """
    ceiling: str = "off"
    mode: str = "off"
    level: str | None = None
    level_source: str | None = None   # "workload_table" | "default"
    sample_rate: float = 1.0
    levels_max: str = "high"


class ExecutionPolicyContext(BaseModel):
    model_config = ConfigDict(frozen=True)
    request_id: str
    tenant_id: str
    sensitivity: str
    onprem_only: bool
    allowed_providers: frozenset[str]
    allowed_models: frozenset[str]
    # Does the app narrow the model set at all (allowed_tiers/allowed_models)?
    # A UI/reporting signal only. It is NOT an enforcement switch: for years it
    # doubled as one in `Router.select`, which meant an eligibility rule written
    # into `allowed_models` was ignored for every app that set no allowlist.
    # `allowed_models` above is binding either way -- there is no flag, default
    # or otherwise, that can turn eligibility off.
    model_scope_active: bool = False
    # P3b: the app's OWN scope lists, exactly as the app policy stores them
    # (`None` = no constraint, and `None` for a caller with no app policy).
    # Content-free policy values. Read ONLY by `app/policy/feasible.py::
    # Scope.from_context` to report which scope requirement a candidate
    # violates (`allowed_tiers` vs `allowed_models`); enforcement still reads
    # `allowed_models` above, which stays the first-fail authority.
    app_allowed_tiers: frozenset[str] | None = None
    app_allowed_models: frozenset[str] | None = None
    # P3b: the application's OWN resolved residency token (`any` |
    # `private_cloud_ok` | `onprem_only`), BEFORE any sensitivity-rule
    # escalation -- set once in `build_context`. Content-free. Read ONLY by
    # the router's conflicting core to say whether `onprem_only` came from the
    # app (`app_residency`) or was raised by a sensitivity rule
    # (`sensitivity_rule`). Never a placement input: `onprem_only` /
    # `allowed_providers` above are the only placement authority. `None` for a
    # hand-built context (the core then reports `app_residency`).
    app_residency: str | None = None
    # P3b: the entity TYPES of the sensitivity rule that actually RAISED
    # residency above `app_residency` for this request -- the detected types
    # that rule matched on, sorted. `()` when no rule raised residency
    # (escalation off, or the rule's residency is no stricter than the
    # app's). Content-free; explanation only (the core's `residency`
    # source/detail), never a placement input.
    escalation_entities: tuple[str, ...] = ()
    requested_model: str | None = None
    # P2b-3: the client's validated workload slug (`app/apps/outcomes.
    # parse_workload`), content-free. It selects which `model_quality` row the
    # router's quality term reads -- a RANKING input only. Eligibility
    # (`app/policy/feasible.py`), placement and residency never read it.
    workload: str | None = None
    # B80: the effective quality floor and mode for this request's workload,
    # resolved once by `app/routing/quality_floor.py::resolve_floor` in
    # `build_context`. The router reads these two fields and never re-derives
    # the floor. Content-free: a number and an enum.
    quality_floor: float | None = None
    quality_floor_mode: str = "off"
    # B108: the EFFECTIVE Switchyard advisor mode for this app --
    # min(deployment ceiling, app setting), an app with no setting capped at
    # `shadow` -- and the share of `enforce` requests the proposal is applied
    # to. Resolved once by `app/routing/adaptive.py::resolve_adaptive_routing`
    # in `build_context`; the pipeline reads these two fields and never
    # re-derives them. A routing preference only: placement, eligibility and
    # every protection value are decided without it (CLAUDE.md rule 2a).
    # Defaults (off, 1.0) keep a hand-built context exactly as before.
    adaptive_routing: str = "off"
    adaptive_routing_sample_rate: float = 1.0
    # B81 step 2a: the reasoning-effort policy for this request (see
    # `EffortPolicy`). The default is `off`: nothing is chosen.
    effort_policy: EffortPolicy = EffortPolicy()
    # B64: how the router's per-request budget check sizes the prompt --
    # `conservative` (RouteForge's own count, as before) or `calibrated` (the
    # endpoint's measured backend/RouteForge ratio, app/routing/calibration.py).
    # An admission preference only: placement, eligibility and every
    # protection value are decided without it.
    cost_estimate_stance: str = "conservative"
    max_cost_usd: float
    max_latency_ms: int
    risk_class: str
    # B122: the risk class the ROUTER's tier floor reads, when the app's
    # `risk_min_score` made it lower than `risk_class` (spans of a
    # `tool_args_bar_types` type scoring below the bar ignored for the floor
    # only). None = the floor reads `risk_class`, as it always has. Use
    # `risk_class_for_floor`, never this field directly. `risk_class` itself
    # is unchanged, so every other consumer (compression/memory bypass, the
    # outcome row) still sees every detection.
    floor_risk_class: str | None = None
    # B122: what the floor ignored -- (entity TYPE, span count) pairs, sorted.
    # Content-free: types and counts, never a value. Empty when nothing was.
    risk_ignored_entities: tuple[tuple[str, int], ...] = ()
    require_verification: bool
    detected_entities: tuple[str, ...]  # TYPES only
    # B72: the subset of `detected_entities` that came from the request's
    # trajectory envelope rather than from this request's own text. TYPES only.
    inherited_entities: tuple[str, ...] = ()
    # B72: the types detected in THIS request's own text -- what is written
    # back to the envelope. `detected_entities` = these | `inherited_entities`.
    request_entities: tuple[str, ...] = ()
    redaction_map_id: str | None
    # Per-app Headroom (step 5) override, resolved at gate time so it travels
    # with the request into the pipeline. None = inherit the live global
    # co_cfg toggle; True/False = force compression on/off for this app.
    # Safety bypasses still apply.
    compression_override: bool | None = None
    # Per-app data-fidelity mode (design P1a §8 / app/policy/compile.py's
    # Protection.content_integrity), resolved at gate time so it travels with
    # the request the same way `compression_override` does. "exact" means
    # step 5 must never transform this app's content -- byte-identical in,
    # byte-identical out; "transformations_allowed" (default) is the ordinary
    # conditional-compression behaviour. A DATA control, never placement or
    # protection: it must never change `onprem_only`, `allowed_providers`,
    # sensitivity, or detection.
    content_integrity: str = "transformations_allowed"
    # Short content hash of the per-app AppPolicyView in force for this request
    # (residency, pii_detection, denylist, score floor, tier/model/provider
    # allowlists). Stamped on every response's `policy` block and on the trace so
    # a consumer can detect a stale probe — a PASS/FAIL taken before a later
    # policy edit. "" when no per-app policy applies. Mirrors
    # Settings.routing_policy_version's empty-string default (upgrade-safe).
    app_policy_version: str = ""
    # --- P1b endpoint data-handling (design §3/§4). The app's COMPILED
    # requirements plus the one request-shaped condition the third rule needs,
    # resolved at gate time so they travel with the request exactly as
    # `content_integrity` does. `app/policy/feasible.py` is the only consumer:
    # it compares these against each endpoint's declarations.
    #
    # They are PLACEMENT-ADJACENT, not placement: they narrow which endpoints
    # this request may reach and can never widen `allowed_providers` or clear
    # `onprem_only` (stage 1 runs first and is untouched by them).
    #
    # Defaults are the no-requirement values, so a context built by a test or
    # an internal path that sets none of them behaves exactly as before.
    allowed_regions: frozenset[str] | None = None   # None = no regional constraint
    require_no_retention: bool = False
    # "This request would send raw sensitive content": the compiled
    # `model_input` is `raw` AND EITHER the gate classified the request above
    # `public` OR the app runs with `detection: off`, in which case nobody
    # classified it and it cannot prove itself public (a `passthrough` app is
    # exactly this shape -- `raw` + `off` -- and would otherwise never arm the
    # rule at all). Computed ONCE, in `app/policy/context.py::build_context`,
    # which is the only place holding both halves -- the rule's condition must
    # exist in exactly one expression. Under `model_input: redact` the model
    # sees placeholders, so this is false and the rule does not fire ("eligible
    # after redaction").
    sends_raw_sensitive: bool = False
    # --- B95: the client's per-call governance hint (`x-routeforge-governance`,
    # app/policy/governance.py), folded in at step 3 by `build_context`.
    # Raise-only. `placement=onprem_only` and `require_verification` are NOT
    # separate fields: they already landed in `onprem_only`/`allowed_providers`
    # and `require_verification` above, which every downstream path obeys.
    # These carry the rest, plus the content-free audit record. All default
    # to "no hint", so a context built without one is unchanged.
    governance_state: str | None = None          # the client's validated label
    governance_narrowing: tuple[str, ...] = ()   # canonical, e.g. ("max_tier=cheap",)
    governance_onprem: bool = False              # the hint requested onprem_only (core source)
    governance_max_tier: str | None = None       # feasible-set stage 4b cap
    # B81: the client's `reasoning_effort` (None = not sent). A requirement:
    # forwarded verbatim, never changed; feasible-set stage 6b excludes a
    # model whose declared `reasoning_efforts` leaves it out.
    reasoning_effort: str | None = None
    governance_no_cache: bool = False            # semantic-cache bypass, lookup AND store
    request_policy_version: str | None = None    # app_policy_version with the hint folded in

    @property
    def risk_class_for_floor(self) -> str:
        """B122: the risk class the router's risk floor (minimum tier) uses --
        `floor_risk_class` when the app's `risk_min_score` lowered it, else
        `risk_class`. The ONLY thing `risk_min_score` changes."""
        return self.floor_risk_class or self.risk_class


class RejectedCandidate(BaseModel):
    name: str
    provider: str
    tier: str
    reason: str
    display_name: str | None = None  # human-facing model name; falls back to name in UI
    # Stable stage identifier (`app/policy/feasible.py`'s `code`, e.g.
    # "residency", "region_not_allowed", "circuit_open"). Every eligibility-
    # stage rejection (all seven feasible_set stages) carries one; None only
    # for the router's own later filters (tier, budget, lower score), which
    # have no stable code of their own. Lets `sp.candidates` answer
    # "why not that endpoint" by code, not just by parsing the operator-facing
    # `reason` string (P1b design §6).
    code: str | None = None


class DecisionRecord(BaseModel):
    step: str
    chosen: str | None
    chosen_display_name: str | None = None  # human-facing name for `chosen`
    chosen_tier: str | None = None       # tier of the chosen candidate (F3 sp.candidates)
    chosen_provider: str | None = None   # provider of the chosen candidate (F3 sp.candidates)
    # P2b-2: the router's FINAL target tier this decision was made for
    # (RoutingDecision.tier_target) -- may differ from chosen_tier under a
    # budget fallback. None on a hop with no router decision behind it (e.g.
    # a step="gateway" escalation-skipped record).
    tier_target: str | None = None
    reason: str
    rejected: list[RejectedCandidate] = Field(default_factory=list)
    est_cost_usd: float = 0.0
    actual_cost_usd: float | None = None
    latency_ms: float = 0.0
    hop_index: int = 0
    tokens_priced: int = 0
    tokens_out: int = 0   # completion tokens for this attempt (baseline pricing, B12)
    quality_score: float | None = None
    quality_source: str | None = None  # customer|calibrated|published|tier_default
    # P2a scoring record: per-eligible-candidate term values and provenance.
    # Ids/enums/numbers only -- emitted regardless of capture_io, like
    # `candidates`. Rejected candidates are absent by design: they were never
    # scored, and inventing terms for them would be exactly the overstatement
    # P2a exists to remove.
    scoring: dict | None = None
    # B80: on a FAILED gateway hop (`chosen` is None, nothing served), the
    # model the gateway actually tried. Needed because under an enforced
    # quality floor the router serves the cheapest qualifier, which is not
    # necessarily `scoring["candidates"][0]` (scoring stays score-ranked).
    # A model id only; None on every other record.
    attempted: str | None = None
    # Step-7 breaker: True when every candidate policy admitted was held open
    # and the router tried one anyway (app/routing/router.py::select).
    circuit_bypass: bool = False
    # B70/B71: RoutingDecision.tier_downgrade -- `{"from", "to", "cause"}`
    # when a prior failure or an open circuit moved the served tier below the
    # one tier targeting picked (never below the hard floor). Tier names and
    # a fixed cause enum only; None otherwise.
    tier_downgrade: dict | None = None
    # B105: the Switchyard advisor's proposal for this request, on the SERVED
    # router hop only -- `AdvisorResult.to_record()` (role, tier, confidence,
    # allowlisted evidence, version, algorithm, fallback_cause, latency_ms)
    # plus `mode` and `agreed` (proposal tier == this hop's `chosen_tier`;
    # null on a fallback). Ids, enums and numbers only. In `shadow` it is
    # recorded, never acted on. None whenever the advisor did not run, and
    # then dropped from the dump entirely (see `_drop_absent_advisor`), so
    # with `routing.switchyard.mode: off` a record serializes exactly as it
    # did before this field existed.
    advisor: dict | None = None
    # B117: on a hop whose backend call FAILED -- `{"type", "http_status",
    # "kind"}` from `classify_backend_error`: the exception class name, the
    # HTTP status it carried and a closed kind enum. Never a message, URL or
    # host. None (and dropped from the dump) on every other record.
    backend_error: dict | None = None
    # B140: True when this hop's backend call carried the application-scoped opaque session key (derived from the client's x-routeforge-session)
    # as headers / `user` (on-prem only). A flag, never the id. Dropped from
    # the dump when False so records serialize as before.
    session_forwarded: bool = False
    # B81: the client's requested `reasoning_effort` on a router / failed
    # gateway hop -- a value from REASONING_EFFORTS, content-free. None (the
    # client sent none) is dropped from the dump, so a record serializes
    # exactly as it did before; the trace stamps "unset" for it.
    reasoning_effort: str | None = None
    # B81 step 2a: the router-chosen effort for THIS hop's candidate
    # (`EffortChoice.record()`, app/routing/effort.py): the level on the wire,
    # who set it (client | router | none), why, the level it would send
    # (shadow / both enforce arms) and the enforce arm. Closed enums only --
    # content-free. Each is dropped from the dump when None, so a record with
    # the feature off at the ceiling serializes exactly as before.
    reasoning_effort_sent: str | None = None
    reasoning_effort_source: str | None = None
    reasoning_effort_reason: str | None = None
    reasoning_effort_shadow: str | None = None
    reasoning_effort_arm: str | None = None
    # B67 item 1: on a step="router" hop, the confidence of THIS hop's answer
    # (`GenerationResult.confidence`, the figure the escalation rule read) and
    # where it came from: "logprob" | "default" | "none" (no figure: the
    # streaming path). A number and an enum -- content-free. Recorded only;
    # nothing reads it back into routing. Both None (and dropped from the
    # dump) on every other record, so those serialize as before.
    answer_confidence: float | None = None
    answer_confidence_source: str | None = None

    @model_serializer(mode="wrap")
    def _drop_absent_advisor(self, handler):
        data = handler(self)
        if isinstance(data, dict):
            if data.get("advisor", ...) is None:
                data.pop("advisor", None)
            if data.get("backend_error", ...) is None:
                data.pop("backend_error", None)
            if not data.get("session_forwarded"):
                data.pop("session_forwarded", None)
            for key in ("reasoning_effort", "reasoning_effort_sent",
                        "reasoning_effort_source", "reasoning_effort_reason",
                        "reasoning_effort_shadow", "reasoning_effort_arm"):
                if data.get(key, ...) is None:
                    data.pop(key, None)
            if data.get("answer_confidence_source", ...) is None:
                data.pop("answer_confidence", None)
                data.pop("answer_confidence_source", None)
        return data


class VerificationRecord(BaseModel):
    step: str = "verify"
    required: bool
    performed: bool
    passed: bool
    entities_found: tuple[str, ...] = ()
    escalated: bool = False
    escalations_used: int = 0
    reason: str = ""
    latency_ms: float = 0.0


class GuardLayerResult(BaseModel):
    layer: Literal["deterministic", "classifier", "judge"]
    model: str | None = None  # slug for classifier/judge
    outcome: Literal["allow", "block", "error", "oversize"]
    categories: list[str] = []  # rule category / model codes; never text
    rule_ids: list[str] = []  # deterministic only
    score: float | None = None
    error: str | None = None  # error class name / reason code; never text
    latency_ms: float = 0.0
    cost_usd: float = 0.0
    # B133: set only when the guard config has `category_actions`. `action` is
    # what this layer's non-allow outcome did (`enforce` blocks / fails closed,
    # `monitor` records); `category_actions` maps each flagged category to its
    # action. Omitted from the serialized record when unset, so a v1 guard's
    # record (and trace) is unchanged.
    action: Literal["monitor", "enforce"] | None = None
    category_actions: dict[str, Literal["monitor", "enforce"]] = {}

    @model_serializer(mode="wrap")
    def _omit_unset_actions(self, handler):
        d = handler(self)
        if isinstance(d, dict):
            if d.get("action") is None:
                d.pop("action", None)
            if not d.get("category_actions"):
                d.pop("category_actions", None)
        return d


class GuardRecord(BaseModel):
    step: Literal["content_guard", "content_guard_output"] = "content_guard"
    mode: Literal["off", "monitor", "enforce"]
    verdict: Literal["allow", "block", "error", "skipped"]  # what the request got
    would_block: bool = False  # monitor: a layer said block
    partial: bool = False  # model layers ran on capped chunks: some text unscanned
    layers: list[GuardLayerResult] = []  # one per layer that ran
    latency_ms: float = 0.0
    cost_usd: float = 0.0


class CompressionRecord(BaseModel):
    step: str = "compression"
    enabled: bool
    applied: bool
    bypass_reason: str | None = None
    tokens_before: int
    tokens_after: int
    reduction_pct: float = 0.0
    compressor: str | None = None
    ccr_stored: bool = False
    ccr_retrievals: int = 0
    ccr_retrievals_to_cloud: int = 0  # must be 0 for onprem_only — honesty counter
    latency_ms: float = 0.0


class MemoryRecord(BaseModel):
    """Persistent memory (Feature 5, step-5 extension) trace record —
    counts-only, mirroring CompressionRecord's residency posture. Memory
    contents NEVER leave the process (CLAUDE.md rule 6); this is the only
    thing that reaches a trace (Task 2 appends it). If a content field is
    ever added it MUST go in app/obs/otel.py::REDACT_KEYS."""
    step: str = "memory"
    recalled_count: int = 0
    tokens_recalled: int = 0
    recall_stayed_local: bool = True
    retrievals_to_cloud: int = 0  # must be 0 for onprem_only — honesty counter
class CacheRecord(BaseModel):
    """Semantic-cache trace record (feature #6). COUNTS ONLY -- mirrors
    CompressionRecord. Never a query or response/content field: cache
    contents live only in-process and must never leave it (CLAUDE.md rule 6;
    see docs/architecture/specs/semantic-cache-residency-spec.md C6). If a content
    field is ever added here it MUST also be added to
    app/obs/otel.py::REDACT_KEYS."""
    step: str = "cache"
    enabled: bool
    hit: bool
    bypass_reason: str = ""
    tokens_saved: int = 0
    cache_saved_usd: float = 0.0
    entries_size: int = 0
    blocked_cloud_entries: int = 0  # must stay 0 for onprem_only -- honesty counter
    latency_ms: float = 0.0


class GenerationResult(BaseModel):
    model: str
    text: str
    tokens_in: int
    tokens_out: int
    latency_ms: float
    cost_usd: float
    # None ONLY on the real streaming path (step 8): logprobs are unavailable
    # while streaming, so no confidence can be derived. The non-streaming
    # generate() path always sets a float, and the gateway's confidence-based
    # escalation loop runs only on that non-streaming path -- streaming is a
    # single-shot direct-path call that never escalates -- so a None here is
    # never compared against the escalation threshold.
    confidence: float | None = None
    # B67 item 1: where `confidence` came from -- "logprob" (derived from the
    # provider's token logprobs) or "default" (the backend's fixed stand-in,
    # e.g. `DEFAULT_CONFIDENCE` when the provider returned none). None when
    # the backend did not say (the gateway then records "default" for a
    # float: an unlabelled figure is never credited as a measurement) or when
    # there is no figure at all (streaming; recorded as "none").
    confidence_source: Literal["logprob", "default"] | None = None
    # Tool calls the model requested this turn (client tool-calling path).
    # None on the direct path (which never passes tools). Each item is an
    # OpenAI-shape tool_call dict: {id, type, function:{name, arguments}}.
    tool_calls: list[dict] | None = None
    # Prompt tokens the PROVIDER served from its own prompt cache
    # (`usage.prompt_tokens_details.cached_tokens`). 0 when the provider does
    # not report the field (B75: None = unreported, distinct from a real 0).
    cached_prompt_tokens: int | None = None
    # B71 item 6: the BACKEND's own finish reason (an enum value; None when it
    # reported none) and its reasoning-token count, for the content-free
    # outcome row. The client-facing `finish_reason` is derived from it by
    # `client_finish_reason` (B113: `length`/`content_filter` pass through).
    finish_reason: str | None = None
    reasoning_tokens: int | None = None
