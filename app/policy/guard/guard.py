"""Content guard orchestrator (step 2; spec 5.3, 5.4, 5.8).

Runs the configured layers cheapest first -- deterministic rules, then the
classifier, then the LLM judge -- in `enforce` or `monitor` mode, and returns
a content-free `GuardRecord`.

* `enforce` stops at the first layer that blocks (raises `ContentBlocked`) or
  errors (raises `ContentGuardUnavailable`). Fail closed: an error is never
  read as allow.
* `monitor` runs every layer and never raises; the verdict is `allow` (with
  `would_block` when a layer blocked) unless some layer errored -> `error`.

Guard endpoint circuit breaker (B132): each classifier / judge slug has a
circuit in this guard's OWN `CircuitBreaker` (never the step-7 instance).
One observation per model-layer evaluation: `error` from the endpoint is a
failure, a verdict (`allow` / `block`) a success; not-permitted, the output
skip and cancellation are not observed. While a slug's circuit is open the
layer is `error` / `circuit_open` with no call made -- an error outcome like
any other, so `enforce` still fails closed and `monitor` records `error`.

Content-free: records carry rule ids, operator-declared or protocol
vocabulary categories, slugs and reason codes only -- never request text,
matched spans, rule values or raw model output.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Awaitable, Callable

import httpx

from app.apps.registry import ModelRegistry
from app.config.schema import BreakerCfg, Settings
from app.errors import ContentBlocked, ContentGuardUnavailable
from app.gateway.backends.base import GuardCallBackend
from app.gateway.breaker import CircuitBreaker, CircuitState
from app.gateway.gateway import (
    classify_backend_error, counts_as_endpoint_unhealth, prompt_may_have_been_billed,
)
from app.models import ExecutionPolicyContext, GuardLayerResult, GuardRecord, Message
from app.obs import metrics
from app.policy.detector_pool import run_detector_for
from app.policy.feasible import guard_feasibility
from app.policy.guard.adapters import (
    GuardProtocolError,
    GuardVerdict,
    apply_block_filter,
    OUTPUT_CAPABLE_PROTOCOLS,
    classify,
    classify_response,
)
from app.policy.guard.config import GuardConfig
from app.policy.guard.deterministic import run_deterministic
from app.policy.guard.judge import judge
from app.policy.guard.judge_prompt import POLICY_CATEGORY
from app.policy.guard.scan import (
    chunk,
    deterministic_text,
    scan_text,
    select_scan_messages,
)

#: One chunk call: text -> (verdict, cost). Block decision applied by caller.
_ChunkCall = Callable[[str], Awaitable[tuple[GuardVerdict, float]]]
_REST_PROTOCOLS = ("nemoguard_jailbreak_detect", "sequence_classifier")
NOT_PERMITTED = "guard_model_not_permitted:"
#: Layer error code while a guard endpoint's circuit is open (B132).
CIRCUIT_OPEN = "circuit_open"

log = logging.getLogger(__name__)


def _error_code(exc: BaseException) -> str:
    """A reason code for a failed guard call; never the exception's message
    (except GuardProtocolError, whose message is a fixed reason code)."""
    if isinstance(exc, GuardProtocolError):
        return str(exc) or "protocol_error"
    if isinstance(exc, (TimeoutError, httpx.TimeoutException)):
        return "timeout"
    if isinstance(exc, httpx.HTTPError):
        return "http_error"
    return type(exc).__name__


def _counts_as_guard_unhealth(exc: BaseException) -> bool:
    """Does this guard-call failure say the ENDPOINT is unhealthy (B132)?

    The guard circuit is shared by every app, so only endpoint unhealth may
    count -- never something a request can provoke. Defers to the gateway's
    `counts_as_endpoint_unhealth` (timeouts, transport errors, 5xx, 429 count;
    other 4xx and local programming errors do not), after two guard-side
    translations it cannot see:
      * `GuardProtocolError` never counts (a crafted text can provoke an
        unparseable answer), unless it carries a REST status, which is then
        classified like any other status;
      * `httpx.HTTPStatusError` keeps its status on `.response`, not
        `.status_code`;
      * a timeout / connect class counts even with a 4xx status (litellm's
        `Timeout` carries 408) -- see below.
    """
    if isinstance(exc, asyncio.CancelledError):
        return False
    if isinstance(exc, GuardProtocolError):
        if exc.status_code is None:
            return False
        return _status_is_unhealth(exc.status_code)
    if isinstance(exc, httpx.HTTPStatusError):
        return _status_is_unhealth(exc.response.status_code)
    if not isinstance(exc, Exception):
        return False
    # A timeout or connect failure is unhealth whatever status it carries:
    # litellm's `Timeout` reports 408 and would otherwise read as a request
    # error, so a dead endpoint whose inner timeout wins the race against the
    # outer wait_for would never open its circuit. The gateway's classifier
    # decides the kind (timeout before connect before status). A bare 408
    # that is not a timeout class stays a 4xx and does not count.
    if classify_backend_error(exc).get("kind") in ("timeout", "connect"):
        return True
    return counts_as_endpoint_unhealth(exc)


def _status_is_unhealth(code: int) -> bool:
    return code == 429 or not 400 <= code < 500


def _minimal_record(mode: str, verdict: str,
                    step: str = "content_guard") -> GuardRecord:
    try:
        return GuardRecord(step=step, mode=mode, verdict=verdict)
    except Exception:  # noqa: BLE001 -- an unknown mode is reported as enforce
        return GuardRecord(step=step, mode="enforce", verdict=verdict)


async def _reap(tasks: list[asyncio.Future]) -> None:
    """Cancel every unfinished task, wait for all to settle (shielded, so a
    second cancellation cannot abandon them), and retrieve each outcome."""
    left = [t for t in tasks if not t.done()]
    for t in left:
        t.cancel()
    if left:
        settle = asyncio.gather(*left, return_exceptions=True)
        try:
            await asyncio.shield(settle)
        except asyncio.CancelledError:
            # Cancelled again: the gather keeps running and retrieves the
            # children itself; mark its own result retrieved too.
            settle.add_done_callback(lambda f: f.cancelled() or f.exception())
            raise
    for t in tasks:
        if t.done() and not t.cancelled():
            t.exception()


def _finished_cost(tasks: list[asyncio.Future]) -> float:
    """Spend of the chunk calls that finished (an answer, or an unparseable
    one, which was still paid for). Settled tasks only."""
    cost = 0.0
    for t in tasks:
        if not t.done() or t.cancelled():
            continue
        exc = t.exception()
        if exc is None:
            cost += t.result()[1]
        elif isinstance(exc, GuardProtocolError):
            cost += exc.cost_usd
    return cost


def _action_categories(cfg: GuardConfig, res: GuardLayerResult) -> list[str]:
    """The flagged categories a layer's action is computed over (design D8).
    For the classifier, `block_categories` decides WHETHER it flags, so the
    action reads only the flagged categories that list names -- unless the
    list is empty or names none of them (the fail-closed unknown-category
    flag), when every category counts."""
    cats = list(res.categories)
    if res.layer == "classifier" and cfg.classifier is not None \
            and cfg.classifier.block_categories:
        named = [c for c in cats if c in cfg.classifier.block_categories]
        if named:
            return named
    return cats


#: Categories a per-category action may never relax (design D10, security
#: review): `unknown` is the classifier's fail-closed "unsafe, no recognised
#: category" flag -- an operator cannot know what it hides.
_NEVER_RELAXED = frozenset({"unknown"})


def _closed(cfg: GuardConfig) -> str:
    return "enforce" if cfg.fails_closed else "monitor"


def _category_action(cfg: GuardConfig, cat: str, res: GuardLayerResult) -> str:
    """One flagged category's action. A per-category entry applies only to a
    CLEAN verdict for a RECOGNISED category; anything else takes the
    fail-closed action (`_closed`):
      * an error-carrying result, and `unknown` (never relaxed);
      * `oversize`: only an explicit `oversize` entry, on an oversize result;
        a model layer reporting `oversize` as a verdict category is closed;
      * the judge: with declared categories, only a declared one is
        recognised -- the parser maps anything else (undeclared, null, wrong
        case) to `POLICY_CATEGORY`, which is then closed. With none declared,
        `POLICY_CATEGORY` is the only category, honoured only through an
        explicit entry (default closed).
    A deterministic rule category is operator vocabulary: always recognised."""
    if res.error or cat in _NEVER_RELAXED:
        return _closed(cfg)
    explicit = dict(cfg.category_actions)
    if res.outcome == "oversize":
        return explicit.get("oversize", _closed(cfg))
    if res.layer == "classifier" and cat == "oversize":
        return _closed(cfg)
    if res.layer == "judge":
        declared = cfg.judge.categories if cfg.judge is not None else ()
        if cfg.judge is not None and cfg.judge.declared:
            if cat not in declared:
                return _closed(cfg)
        else:
            return explicit.get(cat, _closed(cfg)) if cat == POLICY_CATEGORY \
                else _closed(cfg)
    return cfg.action_for([cat])


def layer_action(cfg: GuardConfig, res: GuardLayerResult) -> str | None:
    """The action one layer result takes (B133, design D9/D10). None for
    `allow`. The rule: per-category actions may relax a decision ONLY when the
    layer gave a clean verdict for exactly the recognised categories named.
    Anything else -- an error, a block that also carries an error (a partial
    chunk failure, a deterministic regex timeout), `unknown` anywhere in the
    UNFILTERED verdict, oversize input without an explicit `oversize` entry,
    no categories, or a category the layer does not recognise -- takes
    `enforce` whenever the guard has any enforce obligation
    (`cfg.fails_closed`). For a v1 config every path reduces to `cfg.mode`."""
    if res.outcome == "allow":
        return None
    if res.outcome == "error" or res.error:
        return _closed(cfg)
    if any(c in _NEVER_RELAXED for c in res.categories):   # before any filtering
        return _closed(cfg)
    cats = _action_categories(cfg, res)
    if res.outcome == "oversize" and not cats:
        cats = ["oversize"]
    if not cats:
        return _closed(cfg)
    return max((_category_action(cfg, c, res) for c in cats),
               key={"monitor": 1, "enforce": 2}.__getitem__)


class _Stop(Exception):
    """Internal: enforce mode hit a blocking or erroring layer."""


#: Sentinel: this layer does not apply to the output (not an error).
_SKIP = "__skip__"


class _Run:
    """Mutable per-evaluation state shared between `_drive` and a layer body."""

    def __init__(self) -> None:
        self.layers: list[GuardLayerResult] = []
        self.partial = False
        self.current = "deterministic"  # the layer in progress, for the backstop
        # Spend of a model layer cut short by cancellation (never in `layers`).
        self.cut_short_cost = [0.0]
        self.add: Callable[[GuardLayerResult], None] = lambda res: None


#: B82: the caller's per-request box (the pipeline's `internals`). A guard
#: call dispatched and then timed out, cancelled, or failed after it may have
#: been billed (`prompt_may_have_been_billed`) has an unknown, unmetered cost:
#: the box gets `guard_unknown = True`, and a capped credential's settlement
#: keeps the whole guard part of its reservation. `guard_dispatched = True`
#: is set as the guard's model calls go out (diagnostic; settlement reads
#: the metered guard spend instead). None = nobody is counting.
GUARD_CALL_UNKNOWN: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "guard_call_unknown", default=None)


def _mark_guard_unknown() -> None:
    box = GUARD_CALL_UNKNOWN.get()
    if box is not None:
        box["guard_unknown"] = True


class ContentGuard:
    def __init__(self, settings: Settings, registry: ModelRegistry | None,
                 backend: GuardCallBackend, http: httpx.AsyncClient | None = None,
                 observe: Callable[[str, str, str, str], None] | None = None,
                 clock: Callable[[], float] | None = None) -> None:
        """`clock` is the monotonic time source of the guard breaker (tests
        inject one; default `time.monotonic`)."""
        self._s = settings
        self._registry = registry
        self._backend = backend
        self._http = http
        self._owns_http = False
        self._observe = observe
        self._clock = clock or time.monotonic
        bcfg = getattr(settings.serving, "content_guard_breaker", None)
        if not isinstance(bcfg, BreakerCfg):
            # Malformed config is a boot failure (config lint); if the lint was
            # bypassed, run with the defaults -- an enabled breaker only ever
            # turns calls into errors sooner, never into allow.
            log.warning("content_guard_breaker invalid; using defaults")
            bcfg = BreakerCfg()
        self._breaker = CircuitBreaker(
            bcfg, on_transition=metrics.observe_content_guard_circuit_transition,
            log_prefix="guard ")

    def breaker_state(self, slug: str, *, now: float | None = None) -> CircuitState:
        """Read-only circuit state of guard endpoint `slug` (console, B132)."""
        return self._breaker.state(slug, now=self._clock() if now is None else now)

    @property
    def _timeout_s(self) -> float:
        return float(self._s.serving.content_guard_timeout_ms) / 1000.0

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient()
            self._owns_http = True
        return self._http

    async def aclose(self) -> None:
        """Close the HTTP client this guard created itself (never a passed one)."""
        if self._owns_http and self._http is not None:
            await self._http.aclose()
            self._http = None
            self._owns_http = False

    async def evaluate(self, cfg: GuardConfig, ctx: ExecutionPolicyContext,
                       model_messages: list[Message], *, detector: object,
                       on_cancel: Callable[[GuardRecord], None] | None = None
                       ) -> GuardRecord:
        """`on_cancel`, if given, receives an `error` record carrying the spend
        already made (finished layers, plus finished chunks of the layer in
        progress) when evaluation is cancelled -- e.g. the client disconnected
        -- so the caller can still meter it. The cancellation is re-raised."""
        if cfg.mode == "off":
            return GuardRecord(mode="off", verdict="skipped")

        async def body(run: _Run) -> None:
            if not cfg.has_layers:
                # A corrupt stored config compiles to a mode with no usable layer.
                run.add(GuardLayerResult(layer="deterministic", outcome="error",
                                         error="no_usable_layer"))
            if cfg.rules:
                run.current = "deterministic"
                run.add(await self._deterministic(
                    cfg, model_messages, detector))
            if cfg.classifier is not None or cfg.judge is not None:
                run.current = "classifier" if cfg.classifier is not None else "judge"
                text = scan_text(select_scan_messages(model_messages, cfg.scan))
                chunks, overflow = chunk(
                    text, int(self._s.serving.content_guard_max_scan_chars),
                    int(self._s.serving.content_guard_max_chunks))
                if overflow and cfg.on_oversize == "block":
                    first = cfg.classifier or cfg.judge
                    run.add(GuardLayerResult(
                        layer="classifier" if cfg.classifier is not None else "judge",
                        model=first.model, outcome="oversize",
                        categories=["oversize"]))
                # Reached only when the model layers will still run (allow, or
                # monitor + block): they scan the capped chunks, so part of the
                # text goes unscanned.
                run.partial = overflow
                if not chunks and scan_text(model_messages):
                    # The scope selected nothing (e.g. `new_turn` with a
                    # trailing assistant turn) although the request has text:
                    # the model layers are skipped, and coverage says so.
                    run.partial = True
                if chunks:
                    if cfg.classifier is not None:
                        run.add(await self._model_layer(
                            "classifier", cfg.classifier.model, chunks,
                            self._resolve(self._classifier_call, cfg, ctx),
                            run.cut_short_cost))
                    if cfg.judge is not None:
                        run.current = "judge"
                        run.add(await self._model_layer(
                            "judge", cfg.judge.model, chunks,
                            self._resolve(self._judge_call, cfg, ctx),
                            run.cut_short_cost))

        rec = await self._drive(cfg, "input", on_cancel, body)
        if rec.verdict == "block":
            raise ContentBlocked(rec)
        return rec

    async def evaluate_output(self, cfg: GuardConfig, ctx: ExecutionPolicyContext, *,
                              context: str, answer: Message, detector: object,
                              on_cancel: Callable[[GuardRecord], None] | None = None
                              ) -> GuardRecord:
        """Check the model's answer (B130). Same layers-and-verdicts contract as
        `evaluate`, except it never raises `ContentBlocked`: enforce + block
        returns a record with verdict `block` (the caller blanks the answer).
        Enforce + error raises `ContentGuardUnavailable`. The judge never runs
        on output; a prompt-only classifier is skipped."""
        if cfg.mode == "off" or not cfg.check_output:
            return GuardRecord(step="content_guard_output", mode=cfg.mode,
                               verdict="skipped")

        async def body(run: _Run) -> None:
            ran = False
            answer_msg = [answer]
            if cfg.rules:
                run.current = "deterministic"
                run.add(await self._deterministic(cfg, answer_msg, detector))
                ran = True
            if cfg.classifier is not None:
                run.current = "classifier"
                call = self._resolve(self._output_classifier_call, cfg, ctx, context)
                if call != _SKIP:
                    ran = True
                    text = scan_text(answer_msg)
                    chunks, overflow = chunk(
                        text, int(self._s.serving.content_guard_max_scan_chars),
                        int(self._s.serving.content_guard_max_chunks))
                    if overflow and cfg.on_oversize == "block":
                        run.add(GuardLayerResult(
                            layer="classifier", model=cfg.classifier.model,
                            outcome="oversize", categories=["oversize"]))
                    run.partial = overflow
                    if chunks:
                        run.add(await self._model_layer(
                            "classifier", cfg.classifier.model, chunks, call,
                            run.cut_short_cost))
            if not ran:
                run.add(GuardLayerResult(layer="deterministic", outcome="error",
                                         error="no_output_layer"))

        return await self._drive(cfg, "output", on_cancel, body,
                                 step="content_guard_output")

    async def _drive(self, cfg: GuardConfig, stage: str,
                     on_cancel: Callable[[GuardRecord], None] | None,
                     body: Callable[[_Run], Awaitable[None]], *,
                     step: str = "content_guard") -> GuardRecord:
        """Run `body` with the shared bookkeeping: record building, observe,
        enforce short-circuit, cancellation spend, fail-closed backstop. Returns
        the final record (verdict allow / block / monitor error); raises
        ContentGuardUnavailable on an enforce error."""
        run = _Run()
        start = time.perf_counter()
        # B133 (design D9/D10): every non-allow layer outcome gets an action.
        # A flagged layer takes the strictest action of its categories
        # (`cfg.action_for`, unlisted -> mode); an error takes `enforce` when
        # the guard has ANY enforce obligation (`cfg.fails_closed`). For a v1
        # config (no `category_actions`) both reduce to `cfg.mode`, so v1
        # behaviour is unchanged.
        fails_closed = cfg.fails_closed
        has_actions = bool(cfg.category_actions)
        layers = run.layers
        actions: list[str | None] = []

        def action_of(res: GuardLayerResult) -> str | None:
            return layer_action(cfg, res)

        def record(verdict: str) -> GuardRecord:
            try:
                return GuardRecord(
                    step=step, mode=cfg.mode, verdict=verdict,
                    would_block=any(l.outcome in ("block", "oversize") for l in layers),
                    partial=run.partial, layers=list(layers),
                    latency_ms=(time.perf_counter() - start) * 1000.0,
                    cost_usd=sum(l.cost_usd for l in layers))
            except Exception:  # noqa: BLE001 -- a minimal record, never a raw error
                log.warning("content guard record build failed; minimal record")
                return _minimal_record(cfg.mode, verdict, step)

        def add(res: GuardLayerResult) -> None:
            action = action_of(res)
            if has_actions and action is not None:
                cats = _action_categories(cfg, res) if res.outcome != "error" else []
                try:
                    res = res.model_copy(update={
                        "action": action,
                        "category_actions": {c: _category_action(cfg, c, res)
                                             for c in cats}})
                except Exception:  # noqa: BLE001 -- the action still applies
                    log.warning("content guard action annotation failed")
            layers.append(res)
            actions.append(action)
            if self._observe is not None:
                try:
                    self._observe(res.layer, res.outcome, cfg.mode, stage)
                except Exception:  # noqa: BLE001 -- metrics never decide a request
                    log.warning("content guard observe hook failed (ignored)")
            if action == "enforce":
                raise _Stop

        run.add = add
        try:
            await body(run)
        except _Stop:
            pass
        except asyncio.CancelledError:
            # Never swallowed: report the spend made so far, then re-raise.
            if on_cancel is not None:
                try:
                    rec = record("error")
                    on_cancel(rec.model_copy(update={
                        "cost_usd": rec.cost_usd + run.cut_short_cost[0]}))
                except Exception:  # noqa: BLE001 -- metering never blocks cancel
                    log.warning("content guard cancel hook failed (ignored)")
            raise
        except Exception as exc:  # noqa: BLE001 -- fail closed, below
            # Backstop: every layer catches its own failures, so this is a bug
            # path. Fail closed, naming the layer in progress (class name only).
            try:
                layers.append(GuardLayerResult(layer=run.current, outcome="error",
                                               error=type(exc).__name__))
            except Exception:  # noqa: BLE001 -- record() still fails closed
                log.warning("content guard backstop layer build failed")
            rec = record("error")
            if fails_closed:
                raise ContentGuardUnavailable(rec) from None
            return rec

        if any(l.outcome == "error" for l in layers):
            rec = record("error")
            if fails_closed:
                raise ContentGuardUnavailable(rec)
            return rec
        if any(l.outcome in ("block", "oversize") and a == "enforce"
               for l, a in zip(layers, actions)):
            return record("block")
        return record("allow")

    async def _deterministic(self, cfg: GuardConfig, messages: list[Message],
                             detector: object) -> GuardLayerResult:
        t0 = time.perf_counter()
        try:
            return await run_detector_for(
                detector, run_deterministic, cfg.rules, deterministic_text(messages),
                hop_label="content_guard")
        except Exception as exc:  # noqa: BLE001 -- a layer error, never allow
            return GuardLayerResult(
                layer="deterministic", outcome="error", error=type(exc).__name__,
                latency_ms=(time.perf_counter() - t0) * 1000.0)

    # -- model layer resolution ---------------------------------------------
    @staticmethod
    def _resolve(fn: Callable[..., _ChunkCall | str],
                 cfg: GuardConfig, ctx: ExecutionPolicyContext,
                 *extra: str) -> _ChunkCall | str:
        """Resolve a layer's call; an unexpected failure is a layer error code."""
        try:
            return fn(cfg, ctx, *extra)
        except Exception as exc:  # noqa: BLE001 -- a layer error, never allow
            return type(exc).__name__

    def _classifier_call(self, cfg: GuardConfig,
                         ctx: ExecutionPolicyContext) -> _ChunkCall | str:
        """The per-chunk call, or a not-permitted reason code."""
        return self._classifier_call_for(cfg, ctx, None)

    def _output_classifier_call(self, cfg: GuardConfig, ctx: ExecutionPolicyContext,
                                context: str) -> _ChunkCall | str:
        """Per-chunk call judging the answer in the light of the user turn it
        answers, a not-permitted code, or `_SKIP` for a prompt-only protocol."""
        tail = context[-(int(self._s.serving.content_guard_max_scan_chars) // 4):] \
            if context else ""
        return self._classifier_call_for(cfg, ctx, tail)

    def _classifier_call_for(self, cfg: GuardConfig, ctx: ExecutionPolicyContext,
                             context_tail: str | None) -> _ChunkCall | str:
        """`context_tail` None: classify a prompt; else classify an answer."""
        assert cfg.classifier is not None
        ccfg = cfg.classifier
        reg = self._registry
        if reg is None:
            return NOT_PERMITTED + "no_registry"
        gm = reg.guard_model(ccfg.model)
        if gm is None:
            return NOT_PERMITTED + "disabled"
        if context_tail is not None and gm.protocol not in OUTPUT_CAPABLE_PROTOCOLS:
            return _SKIP
        code = guard_feasibility(gm.candidate, enabled=gm.enabled, ctx=ctx, registry=reg)
        if code is not None:
            return NOT_PERMITTED + code
        api_key = reg.api_key_for(gm.slug)
        http = self._client() if gm.protocol in _REST_PROTOCOLS else self._http
        timeout_s = self._timeout_s

        async def call(text: str) -> tuple[GuardVerdict, float]:
            if context_tail is None:
                v, cost = await classify(gm, text, ccfg, backend=self._backend,
                                         http=http, timeout_s=timeout_s,
                                         api_key=api_key)
            else:
                v, cost = await classify_response(
                    gm, context_tail, text, ccfg, backend=self._backend,
                    http=http, timeout_s=timeout_s, api_key=api_key)
            if not apply_block_filter(v, ccfg):
                v = GuardVerdict(False, (), v.score)
            return v, cost
        return call

    def _judge_call(self, cfg: GuardConfig,
                    ctx: ExecutionPolicyContext) -> _ChunkCall | str:
        assert cfg.judge is not None
        jcfg = cfg.judge
        reg = self._registry
        if reg is None:
            return NOT_PERMITTED + "no_registry"
        cand = next((c for c in reg.effective_pool() if c.name == jcfg.model), None)
        if cand is None:
            return NOT_PERMITTED + "disabled"
        code = guard_feasibility(cand, enabled=True, ctx=ctx, registry=reg)
        if code is not None:
            return NOT_PERMITTED + code
        price = reg.price_for(jcfg.model)
        timeout_s = self._timeout_s

        async def call(text: str) -> tuple[GuardVerdict, float]:
            return await judge(jcfg.model, price, jcfg, text, backend=self._backend,
                               timeout_s=timeout_s)
        return call

    async def _model_layer(self, layer: str, model: str, chunks: list[str],
                           call: _ChunkCall | str,
                           cut_short_cost: list[float] | None = None) -> GuardLayerResult:
        t0 = time.perf_counter()

        def done(outcome: str, *, categories=(), score=None, error=None,
                 cost=0.0) -> GuardLayerResult:
            return GuardLayerResult(
                layer=layer, model=model, outcome=outcome, categories=list(categories),
                score=score, error=error, cost_usd=cost,
                latency_ms=(time.perf_counter() - t0) * 1000.0)

        if isinstance(call, str):
            # Not permitted (placement, disabled) is policy, not endpoint
            # health: the breaker never sees it.
            return done("error", error=call)
        if model in self._breaker.open_set(now=self._clock()):
            # Open circuit: fail closed now, no call (and no observation).
            return done("error", error=CIRCUIT_OPEN)

        res, unhealthy = await self._call_chunks(model, chunks, call,
                                                 cut_short_cost, done)
        # One breaker observation per layer evaluation (spec decision 3). A
        # verdict is a success; an error is a failure only if at least one
        # chunk error was endpoint unhealth -- a request-caused error records
        # nothing (neither resets nor advances the count), though the layer is
        # still `error` and the request still fails closed. Cancellation
        # raised out of _call_chunks above, so it is never observed.
        try:
            if res.outcome != "error":
                self._breaker.record_success(model, now=self._clock())
            elif unhealthy:
                self._breaker.record_failure(model, now=self._clock())
        except Exception:  # noqa: BLE001 -- breaker bookkeeping never decides a request
            log.warning("content guard breaker update failed (ignored)")
        return res

    async def _call_chunks(self, model: str, chunks: list[str], call: _ChunkCall,
                           cut_short_cost: list[float] | None,
                           done: Callable[..., GuardLayerResult]
                           ) -> tuple[GuardLayerResult, bool]:
        """Run the chunk calls and fold them into one layer result, plus
        whether any chunk failed with endpoint unhealth (backstop timeout
        included) -- read from the real exceptions, not the reason codes."""
        # Chunks run concurrently. Each call has its own timeout; the layer as a
        # whole is bounded at twice that as a backstop. asyncio.wait (not
        # wait_for(gather)) so chunks that finished before the backstop still
        # count -- their verdicts and their cost.
        box = GUARD_CALL_UNKNOWN.get()
        if box is not None and chunks:
            box["guard_dispatched"] = True   # B82: a guard call is going out
        tasks = [asyncio.ensure_future(call(c)) for c in chunks]
        try:
            done_set, pending = await asyncio.wait(tasks, timeout=self._timeout_s * 2)
        except asyncio.CancelledError:
            if any(not t.done() for t in tasks):
                _mark_guard_unknown()     # cut short mid-call: cost unknown
            # Cancelled mid-layer: settle the chunks, then hand the spend of
            # those that finished to evaluate() before re-raising.
            await _reap(tasks)
            if cut_short_cost is not None:
                cut_short_cost[0] += _finished_cost(tasks)
            raise
        finally:
            # Also on cancellation of evaluate itself (client disconnect, a
            # deadline wrapper): never leave a guard call running unmetered,
            # and retrieve every outcome so no exception (whose repr could
            # carry content) is logged as "never retrieved".
            await _reap(tasks)

        cost = 0.0
        blocked = False
        categories: list[str] = []
        scores: list[float] = []
        errors: list[str] = ["timeout"] if pending else []
        unhealthy = bool(pending)   # the layer backstop timed out
        if pending:
            _mark_guard_unknown()
        for t in tasks:
            if t not in done_set:
                continue
            exc = t.exception()
            if exc is not None:
                if isinstance(exc, GuardProtocolError):
                    cost += exc.cost_usd      # answered and metered
                elif prompt_may_have_been_billed(exc):
                    _mark_guard_unknown()
                errors.append(_error_code(exc))
                unhealthy = unhealthy or _counts_as_guard_unhealth(exc)
                continue
            v, c = t.result()
            cost += c
            if v.score is not None:
                scores.append(v.score)
            if v.unsafe:
                blocked = True
                # A bare unsafe verdict (no category) must survive the merge
                # with a categorised chunk: it is recorded as `unknown`, which
                # no per-category action relaxes (B133, security review).
                for cat in (v.categories or ("unknown",)):
                    if cat not in categories:
                        categories.append(cat)
        score = max(scores) if scores else None
        # Block wins over error: a definite block is a verdict.
        if blocked:
            # A definite block is still a block, but a chunk that failed is
            # carried on it (`error`), so a per-category action can never
            # relax a layer that only partly answered (B133, security review).
            return done("block", categories=categories, score=score, cost=cost,
                        error=errors[0] if errors else None), unhealthy
        if errors:
            return done("error", score=score, error=errors[0], cost=cost), unhealthy
        return done("allow", score=score, cost=cost), unhealthy
