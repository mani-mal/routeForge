from __future__ import annotations

import asyncio
import dataclasses
import logging
import re
import time
from typing import TYPE_CHECKING

from typing import AsyncIterator

from app.apps.outcomes import decision_trace
from app.apps.secret_box import scrub_secrets, scrubbed_exception
from app.config.schema import Settings
from app.apps.admission import AdmissionUnavailable, release_shielded
from app.errors import (BackendUnavailable, ContextWindowExceeded, EndpointCapacityExhausted,
                        NoEligibleCandidate)
from app.policy.core import STATE_AT_CAPACITY, build_core
from app.gateway.backends.base import (DISPATCH_MARKER, DispatchMarker, InferenceBackend,
                                       StreamChunk, count_tokens)
from app.gateway.session_forward import session_forward_params
from app.models import DecisionRecord, ExecutionPolicyContext, GenerationResult, Message
from app.obs import metrics
from app.obs.redact import redact_value
from app.routing.pricing import price_call
from app.routing.effort import attempt_params, escalate_effort
from app.routing.router import (Router, RoutingDecision, client_output_cap,
                                expected_output_tokens)
from app.routing.signals import SignalStore

if TYPE_CHECKING:
    from app.apps.registry import ModelRegistry
    from app.gateway.breaker import CircuitBreaker

_NEXT = {"cheap": "mid", "mid": "frontier", "frontier": None}

# Upstream error text reaches the client in the 502 detail. Endpoints (URLs,
# IPv4 addresses) are internal topology, so they are scrubbed first.
_URL = re.compile(r"https?://[^\s'\"<>()]+")
_IPV4 = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}(?::\d+)?\b")


def _scrub_endpoints(text: str) -> str:
    """Endpoints AND live endpoint keys (B68): an upstream error may echo the
    request kwargs or the bearer token, and this text is logged and returned."""
    return _IPV4.sub("<endpoint>", _URL.sub("<endpoint>", scrub_secrets(text)))


def _format_upstream_error(model: str, exc: Exception) -> str:
    """The `<model>: <ErrorType>: <message>` string used in both the gateway
    log line and (via `BackendUnavailable`) the client-facing 502 detail.
    Endpoints are scrubbed first (internal topology), then the remaining text
    is redacted for PII (CLAUDE.md rule 2) -- an upstream error can echo back
    request content (e.g. a bad-request body), so it is an egress surface
    like any other, not just an internal-topology one."""
    return (f"{model}: {type(exc).__name__}: "
            f"{redact_value(_scrub_endpoints(str(exc)))[:200]}")


# Exception classes that mean "our code is wrong", not "the endpoint is sick"
# (see counts_as_endpoint_unhealth). json.JSONDecodeError is a ValueError.
_LOCAL_PROGRAMMING_ERRORS: tuple[type[BaseException], ...] = (
    TypeError, AttributeError, NameError, KeyError, IndexError,
    AssertionError, NotImplementedError, ValueError,
)


def counts_as_endpoint_unhealth(exc: Exception) -> bool:
    """Does this failure say something about the ENDPOINT, or about the request?

    A 4xx means the request was wrong -- an oversized prompt, a bad tool schema,
    a missing key. Counting it against availability would let one client's bad
    requests push traffic off a perfectly healthy endpoint, which is exactly the
    shape of the Qwen Code retry storm (B36).

    429 is the exception among 4xx: it is the endpoint refusing load, and it is
    the closest thing to admission pressure an OpenAI-compatible endpoint can
    express -- the one real capacity signal the protocol offers.

    Anything else with no status at all (connection refused, TLS failure,
    timeout) is endpoint unhealth.

    **Local programming errors are not** -- `TypeError`, `AttributeError`,
    `NameError`, `KeyError`, `IndexError`, `AssertionError`,
    `NotImplementedError` and `ValueError` (which includes
    `json.JSONDecodeError`), checked BEFORE the status code. These are bugs on
    OUR side of the wire (a changed Protocol signature raising `TypeError`
    inside the backend has been swallowed as a backend failure in this project
    before). This predicate feeds both the availability signal and the step-7
    circuit breaker, and the breaker is shared by every tenant: counting a
    client-side bug would let one request shape open an endpoint's circuit
    for everyone. The accepted cost: an endpoint that returns malformed JSON
    (a `JSONDecodeError` in the client library) no longer counts against it.

    No transport/API error class the backend can raise subclasses one of
    these (MRO-checked over litellm, openai and httpx: the only hits are
    `openai.InvalidWebhookSignatureError`, raised by webhook verification and
    never on a completion call, and litellm's `RouterRateLimitError[Basic]`,
    raised only by `litellm.Router`, which RouteForge does not use), so no
    explicit exemption is needed. Re-check if a new backend is added.

    **A timeout or connect failure counts whatever status it carries (B145).**
    litellm's `Timeout` reports status 408, so a dead endpoint whose inner
    litellm timeout surfaces would read as a request error and never open its
    circuit. `classify_backend_error` decides the kind (timeout before connect
    before status), the same rule the guard breaker applies (B132,
    `app/policy/guard/guard.py::_counts_as_guard_unhealth`). A plain 408 an
    endpoint returns, with no timeout/connect class, stays a 4xx.
    """
    if isinstance(exc, ContextWindowExceeded):
        return False
    if isinstance(exc, _LOCAL_PROGRAMMING_ERRORS):
        return False
    if classify_backend_error(exc).get("kind") in ("timeout", "connect"):
        return True
    code = getattr(exc, "status_code", None)
    if code is None:
        return True
    try:
        code = int(code)
    except (TypeError, ValueError):
        return True
    if code == 429:
        return True
    return not (400 <= code < 500)


def _chunk_tokens(chunk: StreamChunk) -> int:
    """B146: the completion tokens one streamed chunk carries, by the same
    `count_tokens` estimate the pipeline uses elsewhere -- its text delta, any
    tool-call fragment's name/arguments, and the backend's reasoning-token
    count (a thinking model bills reasoning as output). 0 for a progress
    chunk with none of them (it still seeds the prompt estimate)."""
    n = int(getattr(chunk, "reasoning_tokens", 0) or 0)
    if chunk.delta:
        n += count_tokens(chunk.delta)
    for frag in chunk.tool_calls_delta or ():
        fn = (frag.get("function") or {}) if isinstance(frag, dict) else {}
        text = "".join(str(v) for v in (fn.get("name"), fn.get("arguments")) if v)
        if text:
            n += count_tokens(text)
    return n


def _estimate_stream_spend(spend: dict, model: str, price, prompt_tokens: int,
                           completion_tokens: int) -> None:
    """B146: the running ESTIMATE of a real-token stream's model cost, kept
    current as chunks arrive (see `Gateway.run_stream`)."""
    spend.update(model=model, prompt_tokens=int(prompt_tokens),
                 completion_tokens=int(completion_tokens),
                 cost_usd=price_call(price, prompt_tokens=int(prompt_tokens),
                                     completion_tokens=int(completion_tokens)),
                 cost_estimated=True)


#: The closed `kind` enum of `classify_backend_error` (B117).
BACKEND_ERROR_KINDS = ("timeout", "connect", "http_4xx", "http_429", "http_5xx",
                       "context_overflow", "local_error", "other")


def _error_status(exc: BaseException) -> int | None:
    """The HTTP status an exception carries, or None. litellm/openai errors
    expose `status_code`; `httpx.HTTPStatusError` carries it on `.response`."""
    for raw in (getattr(exc, "status_code", None),
                getattr(getattr(exc, "response", None), "status_code", None)):
        if raw is None or isinstance(raw, bool):
            continue
        try:
            return int(raw)
        except (TypeError, ValueError):
            continue
    return None


def classify_backend_error(exc: object) -> dict:
    """A content-free class for a failed backend call (B117): exactly
    `{"type", "http_status", "kind"}` -- the exception CLASS NAME, the status it
    carries (or None) and a closed `kind` enum (`BACKEND_ERROR_KINDS`). Never
    `str(exc)`, never a message, URL or host: an upstream error can echo request
    content or internal topology, and this record is persisted and exported.

    `kind` precedence, first match wins:

    1. `context_overflow` -- `ContextWindowExceeded` (the request is too big).
    2. `local_error` -- the local programming-error classes
       `counts_as_endpoint_unhealth` lists (our bug, not the endpoint's).
    3. `timeout` -- BEFORE connect, because litellm's `Timeout` subclasses
       openai's `APITimeoutError`, which subclasses `APIConnectionError`; it
       also carries status 408. Matches `httpx.TimeoutException`,
       `asyncio.TimeoutError` / builtin `TimeoutError`, and any class in the
       MRO named like `*Timeout*`.
    4. `connect` -- BEFORE the status code, because litellm's
       `APIConnectionError` reports `status_code=500` though no response ever
       arrived. Matches `httpx.NetworkError`/`ConnectError`, builtin
       `ConnectionError`, and any MRO class named `APIConnectionError`.
    5. By status: 429 -> `http_429`, 400-499 -> `http_4xx`, >=500 -> `http_5xx`.
    6. `other`.

    Never raises: any unexpected failure reads `other`."""
    try:
        status = _error_status(exc)   # type: ignore[arg-type]
        name = str(type(exc).__name__)
        names = {c.__name__ for c in type(exc).__mro__}
        if isinstance(exc, ContextWindowExceeded):
            kind = "context_overflow"
        elif isinstance(exc, _LOCAL_PROGRAMMING_ERRORS):
            kind = "local_error"
        elif (isinstance(exc, (TimeoutError, asyncio.TimeoutError))
              or any("Timeout" in n for n in names)):
            kind = "timeout"
        elif (isinstance(exc, ConnectionError)
              or names & {"APIConnectionError", "ConnectError", "NetworkError",
                                 "RemoteProtocolError"}):
            kind = "connect"
        elif status == 429:
            kind = "http_429"
        elif status is not None and 400 <= status < 500:
            kind = "http_4xx"
        elif status is not None and status >= 500:
            kind = "http_5xx"
        else:
            kind = "other"
        return {"type": name[:80], "http_status": status, "kind": kind}
    except Exception:
        return {"type": "unknown", "http_status": None, "kind": "other"}

#: B147: exception classes (anywhere in the cause/context chain) that prove
#: the request had already gone out when the call failed.
_AFTER_SEND_CLASSES = frozenset({
    "ReadTimeout", "WriteTimeout", "ReadError", "WriteError", "RemoteProtocolError",
    "ConnectionResetError", "ConnectionAbortedError", "BrokenPipeError",
    "JSONDecodeError",
})
#: B147: classes that POSITIVELY prove the connection was never made (DNS,
#: refused, connect/pool timeout), so the provider never saw the prompt. A
#: generic connection error (litellm's `APIConnectionError` with its original
#: class lost, a bare `ConnectionError`) proves nothing and is not listed.
_BEFORE_SEND_CLASSES = frozenset({
    "ConnectTimeout", "PoolTimeout", "ConnectError", "ConnectionRefusedError",
    "gaierror", "herror",
})
#: B147: `classify_backend_error` kinds that mean the provider refused the
#: prompt. NOT `connect`: that kind is also given to errors whose cause is
#: unknown. `local_error` clears only when raised before dispatch (see below).
_REFUSED_KINDS = frozenset({"http_429", "http_4xx", "context_overflow"})
#: B147: the chain walk's hop bound (a pathological or cyclic chain ends).
_CHAIN_MAX_HOPS = 16


def prompt_may_have_been_billed(exc: BaseException, *,
                                dispatched: bool = True) -> bool:
    """B147: may the provider have billed the prompt of a stream that failed
    BEFORE any chunk arrived? False only when the failure proves it never took
    the prompt; anything unproven is True (budget-safe: the estimate is kept).

    ===========================================  ======
    failure before any chunk                     billed
    ===========================================  ======
    read/write timeout, read/write error,        True   (the request went out)
    reset, broken pipe, RemoteProtocolError,
    a malformed response (JSONDecodeError)
    httpx ConnectError / ConnectTimeout /        False  (never sent)
    PoolTimeout, DNS (gaierror), refused, in
    the chain
    a bare connection error (original class      True   (not proven)
    lost, e.g. litellm APIConnectionError)
    local programming error raised BEFORE the    False
    provider call (`dispatched=False`)
    local programming error after dispatch       True   (parsing a reply)
    429, any other 4xx, context overflow         False  (provider refused)
    5xx, a bare timeout, anything unclassified   True
    ===========================================  ======

    `dispatched` is whether the backend had made its provider call when the
    error was raised (the gateway's `DispatchMarker`). It defaults to True:
    a caller that cannot tell keeps the estimate.

    The cause chain is read (a library error often wraps the transport one),
    "after send" first: `__cause__` always, `__context__` only when
    `__suppress_context__` is false (a `raise ... from None` hides a stale
    context that says nothing about this failure), at most 16 hops, cycles
    stopped. Class names only, never the message. Never raises: an
    unexpected failure reads True."""
    try:
        names: set[str] = set()
        cur: BaseException | None = exc
        seen: set[int] = set()
        while cur is not None and id(cur) not in seen and len(seen) < _CHAIN_MAX_HOPS:
            seen.add(id(cur))
            names |= {c.__name__ for c in type(cur).__mro__}
            if cur.__cause__ is not None:
                cur = cur.__cause__
            elif not cur.__suppress_context__:
                cur = cur.__context__
            else:
                cur = None
        if names & _AFTER_SEND_CLASSES:
            return True
        if names & _BEFORE_SEND_CLASSES:
            return False
        kind = classify_backend_error(exc).get("kind")
        if kind == "local_error":
            return dispatched
        return kind not in _REFUSED_KINDS
    except Exception:
        return True


def _exhausted(last_error: str, overflow_errors: list[str], failures: int,
                attempted: list[str], records: list[DecisionRecord],
                no_candidate: NoEligibleCandidate | None = None) -> Exception:
    """The error for a request every reachable candidate failed. When EVERY
    failure was a context-window refusal, the request itself is too large --
    the client's error, so it surfaces as `ContextWindowExceeded` (400) with
    the upstream reason kept whole (its token counts are the actionable part,
    so it is not cut to the 200-char log form). Any other failure in the mix
    keeps it an outage (502). Both carry `attempted_models` -- the candidates
    tried, in order (signal hardening, spec §4) -- so the route can meter the
    last one on its `error` usage row and name them on the routing outcome,
    and `routing_trace` -- the content-free decision records so far -- so the
    outcome row keeps its eligible set and tier target (B70 item 2).

    `no_candidate` is the router's refusal when the loop ended because NO
    candidate was left to fail over to (rather than the attempt cap). When
    exactly one endpoint was ever tried, the request had a feasible set of
    one (B70 item 1): the 502 says so and `no_failover` is set. When the
    router refused because only candidates below the request's hard floor
    survive (`below_floor`), its floor-naming reason is appended."""
    trace = decision_trace(records)
    if overflow_errors and len(overflow_errors) == failures:
        return ContextWindowExceeded(overflow_errors[-1],
                                     attempted_models=tuple(attempted),
                                     routing_trace=trace)
    message = ("backend failed on all reachable candidates for this request "
               f"(last error: {last_error})")
    no_failover = no_candidate is not None and len(set(attempted)) == 1
    below_floor = getattr(no_candidate, "below_floor", None)
    if below_floor:
        # The router's reason already says "no failover candidate at or above
        # the request's <floor> (<tier>): ..." -- say it once.
        message += f"; {no_candidate}"
        if no_failover:
            message += " (the only eligible endpoint at or above that floor failed)"
    elif no_failover:
        message += ("; no failover candidate: the only eligible endpoint failed, and "
                    "no other candidate fits this request's policy and budget")
    return BackendUnavailable(message, attempted_models=tuple(attempted),
                              routing_trace=trace, no_failover=no_failover)


log = logging.getLogger("serving.gateway")

#: B82: how a capacity skip reads in a decision's rejected list.
REASON_AT_CAPACITY = "excluded · at capacity"


def _capacity_exhausted(at_capacity: set[str],
                        records: list[DecisionRecord]) -> EndpointCapacityExhausted:
    """B82: every endpoint this request could use is full. Capacity is
    endpoint STATE: the core names no requirement, only `at_capacity`."""
    names = sorted(at_capacity)
    core = build_core({}, state={STATE_AT_CAPACITY: names}, details={}, sources={})
    return EndpointCapacityExhausted(
        "every endpoint eligible for this request is at its concurrency limit "
        f"(max_concurrent): {', '.join(names)}; retry shortly",
        at_capacity=tuple(names), core=core,
        rejected=tuple((n, STATE_AT_CAPACITY) for n in names),
        routing_trace=decision_trace(records))


def _effort_fields(ctx: ExecutionPolicyContext, decision) -> dict:
    """B81 step 2a: the hop's `EffortChoice` as DecisionRecord fields. Empty
    when the deployment ceiling is `off` -- the feature does not exist there,
    so a record serializes byte-for-byte as before it was built (a client's
    own value is still recorded in `reasoning_effort`, as since step 1) --
    and when the router made no choice (a stubbed router in a test)."""
    effort = getattr(decision, "effort", None)
    if effort is None or ctx.effort_policy.ceiling == "off":
        return {}
    return effort.record()


def _keep_served(records: list[DecisionRecord], model: str, why: str) -> None:
    """B81 step 2a: an effort-first re-send the same model could not take.
    The answer already served is kept, exactly as when a tier escalation
    finds nothing eligible; never a lateral call at a freshly chosen level."""
    records.append(DecisionRecord(
        step="gateway", chosen=None,
        reason=f"effort escalation skipped: {why} on {model}; kept the served answer",
        latency_ms=0.0, hop_index=len(records)))


def _label_capacity(decision, at_capacity: set[str]) -> None:
    """A capacity skip reaches the router through `exclude`, which labels it
    a prior failure; say what it was."""
    if not at_capacity:
        return
    decision.rejected = [
        r.model_copy(update={"reason": REASON_AT_CAPACITY, "code": STATE_AT_CAPACITY})
        if r.name in at_capacity else r
        for r in decision.rejected]



def answer_confidence_source(result: GenerationResult) -> str:
    """B67 item 1: where a served answer's confidence came from, as
    recorded on its router hop -- "logprob", "default" or "none" (no figure,
    e.g. a streamed answer). A float the backend did not label is recorded as
    "default": it cannot be shown to be a measurement."""
    if result.confidence is None:
        return "none"
    return result.confidence_source or "default"

class Gateway:
    def __init__(self, settings: Settings, backend: InferenceBackend,
                 router: Router, registry: "ModelRegistry | None" = None,
                 signals: "SignalStore | None" = None,
                 breaker: "CircuitBreaker | None" = None) -> None:
        self._s = settings
        self._backend = backend
        self._router = router
        self._reg = registry
        self._signals = signals
        self._breaker = breaker
        # B82: the shared slot store (`app/apps/endpoint_slots.py`), set by
        # create_app. Only consulted for an endpoint with `max_concurrent`.
        self.endpoint_slots = None

    async def _acquire_slot(self, slug: str, request_id: str):
        """B82: (limited, slot). `limited` False = the endpoint has no
        `max_concurrent` (no store access). A None slot on a limited endpoint
        = full -- or the store failed / is not wired, which is treated as
        full (fail closed, per endpoint)."""
        limit = self._reg.max_concurrent_for(slug) if self._reg is not None else None
        if limit is None:
            return False, None
        if self.endpoint_slots is None:
            log.warning("endpoint %s has max_concurrent but no slot store: skipped", slug)
            return True, None
        try:
            return True, await self.endpoint_slots.acquire(slug, request_id, limit)
        except AdmissionUnavailable:
            log.warning("endpoint slot store unavailable for %s: treated as at "
                        "capacity (fail closed)", slug, exc_info=True)
            return True, None

    def _open_circuits(self) -> frozenset[str]:
        return self._breaker.open_set() if self._breaker is not None else frozenset()

    @property
    def router(self) -> Router:
        """Exposes the SAME `Router` instance `run`/`run_stream` use. If
        step 4's rules-first task-mode decision (`app/routing/task_mode.py`)
        is ever replaced by a routed LLM call, that call must go through this
        identical, residency-filtered entry point instead of the pipeline
        constructing a second one -- see CLAUDE.md's "the step-4 classifier
        is a routed call"."""
        return self._router

    @property
    def backend(self) -> InferenceBackend:
        """Exposes the SAME `InferenceBackend` instance `run`/`run_stream`
        call, for the same reason as `router` above -- any future step-4
        classifier call must be made on this instance, never a new one."""
        return self._backend

    async def run(self, ctx: ExecutionPolicyContext, messages: list[Message],
                  tokens_after: int, complexity: float, hint: dict,
                  tools: list[dict] | None = None,
                  tool_choice: str | dict | None = None,
                  params: dict | None = None,
                  attempt_log: list[str] | None = None,
                  advisor_tier: str | None = None,
                  spend: dict | None = None,
                  failed_dispatches: list[str] | None = None,
                  refused_dispatches: list[str] | None = None,
                  ) -> tuple[GenerationResult, list[DecisionRecord]]:
        """`attempt_log`, when given, receives each candidate's name as its call
        starts, so a caller whose task is cancelled mid-call (a client
        disconnect, B78) can still say which endpoint was in flight.

        `spend` (B139), when given, is updated right after EVERY backend call
        that returns -- before any escalation or failover that follows -- with
        the last paid model's name and the running totals of prompt tokens,
        completion tokens and cost across all paid calls of this request. A
        caller whose request then fails (failover exhausted after a paid,
        escalated call) or is cancelled can still meter what was paid.
        Content-free: a name and numbers.

        `failed_dispatches` (B82), when given, receives the name of every
        backend call whose output cost is unknown: cancelled while in flight
        (a client disconnect), or raised after the provider may have taken the
        request (`prompt_may_have_been_billed`). `refused_dispatches` receives
        every call whose failure shows nothing was generated (never connected,
        a 4xx refusal). `spend` never sees either, because only a call that
        returns is metered. A capped credential's settlement keeps one full
        attempt (prompt + output cap) for each failed call and the prompt-only
        floor for each refused one.

        `advisor_tier` (B108) is handed unchanged to EVERY `select` of this
        request -- the first one, each failover re-select and each
        confidence-escalation re-select. It replaces only the length-derived
        tier target; an escalation's `min_tier` still dominates it, and
        `exclude` still only ever removes candidates. None = today."""
        records: list[DecisionRecord] = []
        threshold = self._s.routing.confidence_escalation_threshold
        max_esc = self._s.routing.max_escalations
        max_failover = self._s.routing.max_failover_attempts
        min_tier: str | None = None
        escalations = 0
        # Failure-driven lateral switch: exclude every model that has already
        # failed on this request and re-select. Because excluded models leave the
        # candidate set, the router picks a same-tier peer first and escalates on
        # its own once the tier empties -- one mechanism for both. Bounded by
        # max_failover_attempts; residency is preserved because exclude only ever
        # removes candidates (see Router.select).
        failed_models: set[str] = set()
        attempted: list[str] = []
        last_error = ""
        overflow_errors: list[str] = []
        failover_attempts = 0
        result: GenerationResult | None = None
        out_tokens = expected_output_tokens(self._s, params)
        # B81 step 2a: the reasoning-effort upper bound depends on whether
        # the CLIENT capped its output (D-10); read once, the router's one
        # reading of the cap.
        output_capped = client_output_cap(params) is not None
        # B82: endpoints found full on this request. Passed to the router
        # with the failed set through `exclude`, which only ever removes
        # candidates (the floor is computed from the policy-eligible set), so
        # capacity never relaxes eligibility. Not a failover attempt.
        at_capacity: set[str] = set()

        # B81 step 2a (design §7, D-11): an effort-first escalation re-sends
        # to the SAME candidate at the next declared level without a new
        # `select`. `pending` carries that decision into the next iteration
        # and is consumed before any select; at most once per request.
        effort_first = self._s.routing.reasoning_effort_routing.escalate_effort_first
        effort_escalated = False
        pending: RoutingDecision | None = None

        while True:
            # True while THIS attempt is the effort-first re-send. It is never
            # failed over or re-selected: if the same model cannot take it,
            # the answer already served is kept (`_keep_served`).
            resend = pending is not None
            if pending is not None:
                # The re-send skips `select`, so a circuit another request
                # opened on this model in the meantime is not consulted.
                # Acceptable: this request was just served by it.
                decision, pending = pending, None
            else:
                try:
                    with metrics.time_routing():
                        decision = self._router.select(
                            ctx, tokens_after, complexity, min_tier,
                            exclude=frozenset(failed_models | at_capacity),
                            output_tokens=out_tokens,
                            open_circuits=self._open_circuits(),
                            advisor_tier=advisor_tier,
                            output_capped=output_capped)
                except NoEligibleCandidate as exc:
                    # A confidence escalation found nothing eligible at the higher
                    # tier (e.g. it is over the per-request budget the served answer
                    # fell back under). Keep the answer already served -- and its
                    # cost, which is metered from `records` -- and say why.
                    if (result is not None and escalations > 0
                            and (min_tier is not None or effort_escalated)):
                        records.append(DecisionRecord(
                            step="gateway", chosen=None,
                            reason=f"escalation skipped: no eligible candidate at {min_tier} ({exc})",
                            latency_ms=0.0, hop_index=len(records)))
                        break
                    # Every reachable candidate has now been excluded by prior
                    # failures -> exhausted, not a genuine no-candidate reject.
                    if failed_models:
                        raise _exhausted(
                            last_error, overflow_errors, failover_attempts, attempted,
                            records, no_candidate=exc) from exc
                    if at_capacity:
                        raise _capacity_exhausted(at_capacity, records) from exc
                    raise
            _label_capacity(decision, at_capacity)
            cand = decision.chosen
            limited, slot = await self._acquire_slot(cand.name, ctx.request_id)
            if limited and slot is None:
                if resend:
                    _keep_served(records, cand.name, "endpoint at capacity")
                    break
                at_capacity.add(cand.name)
                continue
            attempted.append(cand.name)
            if attempt_log is not None:
                attempt_log.append(cand.name)
            price = (self._reg.price_for(cand.name) if self._reg
                     else self._s.pricing.models[cand.name])
            try:
                result = await self._backend.generate(
                    cand.name, messages, price, cand.tier, hint,
                    tools=tools, tool_choice=tool_choice,
                    # B81 step 2a: per attempt, from THIS decision's choice.
                    params=attempt_params(params, decision.effort))
            except BaseException as exc:
                # B82: classify the call BEFORE the first await below: a
                # cancel landing in the slot release must not lose it. A call
                # cancelled mid-flight (not an Exception) or failed after
                # sending has unknown output cost; one that proves nothing was
                # generated keeps only the prompt.
                if not isinstance(exc, Exception) or prompt_may_have_been_billed(exc):
                    if failed_dispatches is not None:
                        failed_dispatches.append(cand.name)
                elif refused_dispatches is not None:
                    refused_dispatches.append(cand.name)
                # Free the slot before any failover acquires the next.
                await release_shielded(slot)
                if not isinstance(exc, Exception):
                    raise

                last_error = _format_upstream_error(cand.name, exc)
                backend_error = classify_backend_error(exc)
                if self._signals is not None and counts_as_endpoint_unhealth(exc):
                    # This hop's model failed -- observe THAT model, not the
                    # peer that succeeds on the next iteration.
                    self._signals.observe_error(cand.name)
                if self._breaker is not None and counts_as_endpoint_unhealth(exc):
                    self._breaker.record_failure(cand.name)
                if isinstance(exc, ContextWindowExceeded):
                    overflow_errors.append(
                        redact_value(_scrub_endpoints(str(exc)))[:1000])
                log.warning("backend call failed request=%s model=%s attempt=%d: %s",
                            ctx.request_id, cand.name, failover_attempts + 1, last_error)
                records.append(DecisionRecord(
                    step="gateway", chosen=None,
                    reason=f"{cand.name} failed; retrying peer/escalating",
                    rejected=decision.rejected, est_cost_usd=decision.est_cost_usd,
                    latency_ms=0.0, hop_index=len(records),
                    # The decision's tier target and breaker bypass are as real
                    # as its scoring: after a failover this record IS the
                    # request's first routing decision (app/apps/outcomes.py).
                    tier_target=decision.tier_target,
                    circuit_bypass=decision.circuit_bypass,
                    tier_downgrade=decision.tier_downgrade,
                    # This hop's chosen field stays None (nothing was SERVED),
                    # but the scoring that led to picking `cand` is still real
                    # and otherwise permanently lost the instant this record
                    # is appended -- no step="router" record is ever emitted
                    # for a candidate that failed. Failover is exactly where
                    # the availability signal matters, so keep it. The failed
                    # candidate is named explicitly in `attempted`: under an
                    # enforced quality floor (B80) `cand` is the cheapest
                    # qualifier, NOT necessarily `scoring["candidates"][0]`
                    # (scoring stays score-ranked), so the name is never
                    # inferred from the scoring order.
                    scoring=decision.scoring_record(),
                    attempted=cand.name,
                    # B117: the content-free error class (type/status/kind).
                    backend_error=backend_error,
                    session_forwarded=self._session_forwarded(cand, hint),
                    reasoning_effort=ctx.reasoning_effort,
                    **_effort_fields(ctx, decision)))
                if resend:
                    # `result` still holds the answer the first call served
                    # (and paid for); the failed re-send is on the trace above.
                    _keep_served(records, cand.name, "the re-send failed")
                    break
                failed_models.add(cand.name)
                failover_attempts += 1
                if failover_attempts > max_failover:
                    raise _exhausted(
                        last_error, overflow_errors, failover_attempts, attempted,
                        records) from exc
                continue
            # Meter first (no await in between): a cancel landing in the slot
            # release below must not lose a call that was paid for.
            if spend is not None:
                spend["model"] = cand.name
                spend["prompt_tokens"] = int(spend.get("prompt_tokens") or 0) + result.tokens_in
                spend["completion_tokens"] = (int(spend.get("completion_tokens") or 0)
                                              + result.tokens_out)
                spend["cost_usd"] = float(spend.get("cost_usd") or 0.0) + result.cost_usd
            await release_shielded(slot)   # B82: the call has returned
            if self._signals is not None:
                self._signals.observe_success(
                    cand.name, result.latency_ms,
                    completion_tokens=result.tokens_out)
            if self._breaker is not None:
                self._breaker.record_success(cand.name)

            records.append(DecisionRecord(
                step="router", chosen=cand.name,
                chosen_display_name=cand.display_name,
                chosen_tier=cand.tier, chosen_provider=cand.provider,
                tier_target=decision.tier_target,
                reason=decision.reason,
                rejected=decision.rejected, est_cost_usd=decision.est_cost_usd,
                actual_cost_usd=result.cost_usd, latency_ms=result.latency_ms,
                hop_index=len(records),
                session_forwarded=self._session_forwarded(cand, hint),
                quality_score=decision.quality_score,
                quality_source=decision.quality_source,
                scoring=decision.scoring_record(),
                circuit_bypass=decision.circuit_bypass,
                tier_downgrade=decision.tier_downgrade,
                reasoning_effort=ctx.reasoning_effort,
                **_effort_fields(ctx, decision),
                # B67 item 1: recorded only -- the escalation rule below
                # reads `result.confidence` exactly as before.
                answer_confidence=result.confidence,
                answer_confidence_source=answer_confidence_source(result)))
            metrics.observe_routing_decision(cand.tier, escalated=escalations > 0)

            # For onprem_only requests the router clamps an out-of-reach tier back
            # down, so an escalation may re-issue the same tier — bounded by
            # max_escalations, never reaching cloud.
            if (result.confidence < threshold and escalations < max_esc
                    and _NEXT[cand.tier] is not None):
                # Effort-first (behind the flag; logprob only; once per
                # request). It runs only where a tier escalation would run
                # today and spends the same `max_escalations` budget, so a
                # request never makes more calls than without it (owner
                # decision 2). Same candidate, next declared level.
                nxt = None
                effort = getattr(decision, "effort", None)
                if (effort_first and not effort_escalated
                        and effort is not None
                        and effort.source == "router"
                        and effort.reason != "escalated"
                        and answer_confidence_source(result) == "logprob"):
                    nxt = escalate_effort(
                        effort, cand.reasoning_efforts,
                        ctx.effort_policy.levels_max, output_capped=output_capped)
                if nxt is not None:
                    escalations += 1
                    effort_escalated = True
                    pending = dataclasses.replace(decision, effort=nxt)
                    hint = {k: v for k, v in hint.items() if k != "mock_confidence"}
                    continue
            if (result.confidence < threshold and escalations < max_esc
                    and _NEXT[cand.tier] is not None):
                escalations += 1
                min_tier = _NEXT[cand.tier]
                hint = {k: v for k, v in hint.items() if k != "mock_confidence"}
                continue
            break

        return result, records

    def _session_forwarded(self, cand, hint: dict) -> bool:
        """B140: would this candidate's call carry the client session?
        Mirrors the backend's decision (same helper) for the trace flag."""
        headers, user = session_forward_params(
            self._s.serving.providers.get(cand.provider), cand.provider,
            hint.get("session"))
        return bool(headers or user)

    async def run_stream(self, ctx: ExecutionPolicyContext, messages: list[Message],
                         tokens_after: int, complexity: float, hint: dict,
                         tools: list[dict] | None = None,
                         tool_choice: str | dict | None = None,
                         params: dict | None = None,
                         attempt_log: list[str] | None = None,
                         advisor_tier: str | None = None,
                         spend: dict | None = None,
                         failed_dispatches: list[str] | None = None,
                         refused_dispatches: list[str] | None = None,
                         ) -> tuple[AsyncIterator[StreamChunk], list[DecisionRecord]]:
        """Real streaming counterpart of `run()` for the direct (single-shot)
        path. Performs the SAME residency-clamped router selection and emits the
        SAME step="router" DecisionRecord (chosen + rejected `sp.candidates`,
        quality) as `run()`, then delegates to `backend.generate_stream` on the
        chosen candidate. There is NO confidence-escalation loop here (streaming
        can't retry a partially-emitted response) and NO verify record (step 9 is
        waived on this path -- the pipeline records that in its metadata).

        The stream observes availability (spec §5): a terminal chunk logs an
        `ok` observation (TTFT measured, latency state untouched -- stream
        timing is not the quantity the latency EWMA holds); a backend
        exception that `counts_as_endpoint_unhealth` logs an `error`
        observation. A client disconnect (`GeneratorExit`/`CancelledError`,
        both `BaseException`) and a stream that ends without a terminal chunk
        are NOT observed -- neither is attributable to the endpoint.

        Ordering contract: the returned `records` list is COMPLETE only after the
        returned iterator is fully consumed. The router record's `actual_cost_usd`
        and `latency_ms` are unknown until the terminal `StreamChunk(final=...)`
        arrives, so the iterator patches the record in place when it sees `final`.

        `advisor_tier` (B108): as in `run()`, passed straight to `select`.

        `spend` (B146), when given, carries the stream's model cost while it
        runs, so a stream that fails or is abandoned before its final usage
        chunk is still metered. B147: it is seeded when the backend request is
        dispatched (prompt only, zero completion) and cleared if the stream
        fails before any chunk with a failure `prompt_may_have_been_billed`
        says the provider never took. On each backend chunk of ANY kind
        (role-only and reasoning-only progress chunks included) it is set to the
        chosen candidate's pool slug, the post-compression prompt count the
        router priced (`tokens_after`), the completion tokens counted so far
        (`count_tokens` per emitted text / tool-call fragment, plus reasoning
        tokens) and their cost
        at the registry price, with `cost_estimated: True`. The terminal chunk
        replaces it with the backend's exact figures (`cost_estimated: False`).
        Content-free: a name and numbers.

        `failed_dispatches` / `refused_dispatches` (B82): as in `run()`. A
        stream that ends without its terminal chunk -- cancelled, closed
        mid-stream (GeneratorExit), ended early, or failed after a chunk or
        after the request may have been taken -- is a failed dispatch (output
        cost unknown); one whose failure proves nothing was generated is a
        refused one. Recorded before the slot release is awaited.
        """
        # B82: skip full endpoints exactly as `run()` does (no failover on a
        # stream, so capacity is the only reason to re-select here). The slot
        # is held until the stream ends; the route releases it too, as a
        # backstop, for a body that is never iterated.
        at_capacity: set[str] = set()
        records_so_far: list[DecisionRecord] = []
        while True:
            try:
                with metrics.time_routing():
                    decision = self._router.select(
                        ctx, tokens_after, complexity, None,
                        exclude=frozenset(at_capacity),
                        output_tokens=expected_output_tokens(self._s, params),
                        open_circuits=self._open_circuits(),
                        advisor_tier=advisor_tier,
                        output_capped=client_output_cap(params) is not None)
            except NoEligibleCandidate as exc:
                if at_capacity:
                    raise _capacity_exhausted(at_capacity, records_so_far) from exc
                raise
            _label_capacity(decision, at_capacity)
            limited, slot = await self._acquire_slot(decision.chosen.name,
                                                     ctx.request_id)
            if limited and slot is None:
                at_capacity.add(decision.chosen.name)
                continue
            break
        cand = decision.chosen
        if attempt_log is not None:   # see run()
            attempt_log.append(cand.name)
        price = (self._reg.price_for(cand.name) if self._reg
                 else self._s.pricing.models[cand.name])
        record = DecisionRecord(
            step="router", chosen=cand.name,
            chosen_display_name=cand.display_name,
            chosen_tier=cand.tier, chosen_provider=cand.provider,
            tier_target=decision.tier_target,
            reason=decision.reason,
            rejected=decision.rejected, est_cost_usd=decision.est_cost_usd,
            actual_cost_usd=None, latency_ms=0.0, hop_index=0,
            session_forwarded=self._session_forwarded(cand, hint),
            quality_score=decision.quality_score,
            quality_source=decision.quality_source,
            scoring=decision.scoring_record(),
            circuit_bypass=decision.circuit_bypass,
            tier_downgrade=decision.tier_downgrade,
            reasoning_effort=ctx.reasoning_effort,
            **_effort_fields(ctx, decision),
            # B67 item 1: a streamed answer carries no logprobs, so it has
            # no confidence figure at all.
            answer_confidence=None, answer_confidence_source="none")
        records: list[DecisionRecord] = [record]
        metrics.observe_routing_decision(cand.tier, escalated=False)

        async def _agen() -> AsyncIterator[StreamChunk]:
            t0 = time.perf_counter()
            ttft_ms: float | None = None
            emitted_tokens = 0
            got_chunk = False
            finished = refused = False
            # B147: a backend that `marks_dispatch` flags this right before
            # its provider call; one that does not is assumed dispatched
            # (a local error then keeps the estimate -- budget-safe).
            marker = DispatchMarker()
            DISPATCH_MARKER.set(marker)
            tracks_dispatch = bool(getattr(self._backend, "marks_dispatch", False))
            if spend is not None:
                # B147: the prompt is billable from the moment the request is
                # dispatched (the backend sends it on this first iteration),
                # not from the first chunk -- a provider that times out
                # after taking it may still bill it.
                _estimate_stream_spend(spend, cand.name, price, tokens_after, 0)
            try:
                async for chunk in self._backend.generate_stream(
                        cand.name, messages, price, cand.tier, hint,
                        tools=tools, tool_choice=tool_choice,
                        params=attempt_params(params, decision.effort)):
                    if ttft_ms is None and (chunk.delta is not None
                                            or chunk.tool_calls_delta is not None):
                        ttft_ms = (time.perf_counter() - t0) * 1000.0
                    got_chunk = True
                    if spend is not None and chunk.final is None:
                        emitted_tokens += _chunk_tokens(chunk)
                        _estimate_stream_spend(spend, cand.name, price,
                                               tokens_after, emitted_tokens)
                    if chunk.final is not None:
                        finished = True
                        if spend is not None:
                            spend.update(
                                model=cand.name,
                                prompt_tokens=int(chunk.final.tokens_in),
                                completion_tokens=int(chunk.final.tokens_out),
                                cost_usd=float(chunk.final.cost_usd),
                                cost_estimated=False)
                        record.actual_cost_usd = chunk.final.cost_usd
                        record.latency_ms = chunk.final.latency_ms
                        if self._signals is not None:
                            # Availability only -- a stream's timing is not the
                            # quantity the latency EWMA holds (spec §5).
                            self._signals.observe_stream_success(cand.name, ttft_ms)
                        if self._breaker is not None:
                            self._breaker.record_success(cand.name)
                    yield chunk
            except Exception as exc:
                dispatched = marker.dispatched or not tracks_dispatch
                if (not got_chunk and not finished
                        and not prompt_may_have_been_billed(exc, dispatched=dispatched)):
                    # B147: the failure proves the provider never took the
                    # prompt (no connection, a local error before dispatch, a
                    # 4xx/429 refusal): nothing was billed, nothing is metered.
                    refused = True
                    if refused_dispatches is not None:
                        refused_dispatches.append(cand.name)
                    if spend is not None:
                        spend.clear()
                # B117: the failed stream's router record carries the class;
                # the pipeline re-dumps it into the outcome row's trace.
                record.backend_error = classify_backend_error(exc)
                if self._signals is not None and counts_as_endpoint_unhealth(exc):
                    self._signals.observe_error(cand.name, streamed=True)
                if self._breaker is not None and counts_as_endpoint_unhealth(exc):
                    self._breaker.record_failure(cand.name)
                error = _format_upstream_error(cand.name, exc)
                log.warning("backend stream failed request=%s model=%s: %s",
                            ctx.request_id, cand.name, error)
                # B68: the re-raised exception reaches the HTTP layer's logs
                # and error frames, so it is scrubbed too (type kept).
                clean = scrubbed_exception(exc)
                if clean is exc:
                    raise
                raise clean from None
            finally:
                # B82: no terminal chunk and not proven refused -> output cost
                # unknown. Recorded BEFORE the release's await.
                if not finished and not refused and failed_dispatches is not None:
                    failed_dispatches.append(cand.name)
                await release_shielded(slot)

        return _agen(), records
