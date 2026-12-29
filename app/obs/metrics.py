"""Feature 1 — Prometheus exposition for routing observability.

`prometheus_client` ships in the opt-in `observability` extra (same extra as
the OTel/Langfuse exporter). When it is not installed, every observe_* helper
is a no-op and render() returns empty — the app still boots and serves, and
GET /metrics reports 503 (see app/api/routes.py). Labels are bounded-cardinality
enums / model ids ONLY: never tenant, request_id, or any free text (CLAUDE.md:
per-tenant rollups live in RouteForge's own store, not in Prometheus labels)."""
from __future__ import annotations

import contextlib
import time

try:
    from prometheus_client import (
        CONTENT_TYPE_LATEST, REGISTRY, Counter, Gauge, Histogram, generate_latest,
    )
    AVAILABLE = True
except ImportError:  # observability extra not installed
    AVAILABLE = False

if AVAILABLE:
    _requests = Counter(
        "routeforge_requests_total", "Requests served, by model and status.",
        ["model", "status"])
    _decisions = Counter(
        "routeforge_routing_decisions_total",
        "Routing decisions, by chosen tier and whether it was an escalation.",
        ["tier", "escalated"])
    _overhead = Histogram(
        "routeforge_routing_overhead_seconds",
        "Wall-time spent in Router.select().")
    _tokens = Counter(
        "routeforge_tokens_total", "Tokens processed, by model and direction.",
        ["model", "direction"])
    _breaker = Counter(
        "routeforge_breaker_transitions_total",
        "Circuit-breaker state transitions, by the state entered.",
        ["to_state"])
    # B132: the content guard's own circuit breaker (a separate instance from
    # the step-7 one above). `to_state` only -- never the guard slug or tenant.
    _guard_breaker = Counter(
        "routeforge_content_guard_circuit_transitions_total",
        "Content guard endpoint circuit-breaker state transitions, by the state entered.",
        ["to_state"])
    # B119 step 1: detector-executor jobs (Presidio work), by call-site hop.
    # Buckets reach past a minute: a queued 56k-token pass waits ~16 s per job
    # ahead of it, and the default buckets stop at 10 s.
    _DETECTOR_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5,
                         5.0, 10.0, 20.0, 40.0, 80.0)
    _detector_queue = Histogram(
        "routeforge_detector_queue_seconds",
        "Time a detector-executor job waited in the queue before it started.",
        ["hop", "outcome"], buckets=_DETECTOR_BUCKETS)
    _detector_run = Histogram(
        "routeforge_detector_run_seconds",
        "Time a detector-executor job ran on the worker.",
        ["hop", "outcome"], buckets=_DETECTOR_BUCKETS)
    # B119: entry hops refused by the detector executor's admission bound
    # (`overloaded`) or by a cached per-app engine build failure
    # (`build_failed`). `hop` is a fixed call-site label, `reason` a closed
    # enum -- never a tenant or request data.
    _detector_rejections = Counter(
        "routeforge_detector_rejections_total",
        "Requests refused fail-closed at a detector-executor entry hop, by hop and reason.",
        ["hop", "reason"])
    # Content guard (step 2): one per layer result. `layer`, `outcome` and
    # `mode` and `stage` are closed enums (GuardLayerResult / GuardConfig) -- never a
    # tenant, rule id, category or model.
    # B59: admission refusals, by the limit that refused (`rpm | tpm |
    # concurrency`) or `unavailable` (the limiter store failed; fail closed).
    # Never the tenant.
    _admission_rejected = Counter(
        "routeforge_admission_rejected_total",
        "Requests refused at admission, by the limit that refused them.",
        ["limit"])
    # B156: onboarded models by THIS replica's liveness state (`up | down |
    # unknown`), set after each liveness sweep. A count by state, never a
    # per-slug series: a removed model leaves no stale series behind, and the
    # slugs are on GET /admin/infra/models.
    _model_liveness = Gauge(
        "routeforge_model_liveness_models",
        "Enabled onboarded models by this replica's last liveness check state.",
        ["state"])
    _content_guard = Counter(
        "routeforge_content_guard_total",
        "Content guard layer results, by layer, outcome, compiled mode and stage.",
        ["layer", "outcome", "mode", "stage"])


def observe_request(model: str, status: str) -> None:
    if AVAILABLE:
        _requests.labels(model=model or "-", status=status).inc()


def observe_tokens(model: str, tokens_in: int, tokens_out: int) -> None:
    if AVAILABLE:
        m = model or "-"
        _tokens.labels(model=m, direction="in").inc(max(0, tokens_in))
        _tokens.labels(model=m, direction="out").inc(max(0, tokens_out))


def observe_routing_decision(tier: str, escalated: bool) -> None:
    if AVAILABLE:
        _decisions.labels(tier=tier, escalated=str(bool(escalated)).lower()).inc()


@contextlib.contextmanager
def time_routing():
    if not AVAILABLE:
        yield
        return
    start = time.perf_counter()
    try:
        yield
    finally:
        _overhead.observe(time.perf_counter() - start)


def observe_breaker_transition(to_state: str) -> None:
    if AVAILABLE:
        _breaker.labels(to_state=to_state).inc()


def observe_content_guard_circuit_transition(to_state: str) -> None:
    """One content guard circuit transition (B132). `to_state` is
    `open | half_open | closed`."""
    if AVAILABLE:
        _guard_breaker.labels(to_state=to_state).inc()


def observe_detector_job(hop: str, outcome: str, queue_s: float,
                         run_s: float | None) -> None:
    """One detector-executor job (B119). `hop` is a fixed call-site label from
    `app.policy.detector_pool`; `outcome` is `done | cancelled_queued |
    orphaned` -- both bounded, never tenant or request data. A job cancelled
    while queued has a queue wait (until the cancel) and no run (`None`)."""
    if AVAILABLE:
        _detector_queue.labels(hop=hop, outcome=outcome).observe(max(0.0, queue_s))
        if run_s is not None:
            _detector_run.labels(hop=hop, outcome=outcome).observe(max(0.0, run_s))


def observe_admission_rejected(limit: str) -> None:
    if AVAILABLE:
        _admission_rejected.labels(limit=limit).inc()

def observe_detector_rejection(hop: str, reason: str) -> None:
    """One request refused at a detector entry hop (B119). `hop` is
    `gate | warmup`; `reason` is `overloaded | build_failed`."""
    if AVAILABLE:
        _detector_rejections.labels(hop=hop, reason=reason).inc()


def observe_content_guard(layer: str, outcome: str, mode: str,
                          stage: str = "input") -> None:
    """One content-guard layer result (`ContentGuard`'s `observe` hook, wired
    in app/main.py). `layer` is `deterministic | classifier | judge`,
    `outcome` `allow | block | error | oversize`, `mode` `monitor | enforce`,
    `stage` `input | output`."""
    if AVAILABLE:
        _content_guard.labels(layer=layer, outcome=outcome, mode=mode,
                               stage=stage).inc()


def set_model_liveness(counts: dict[str, int]) -> None:
    """B156: set the per-state model count. `counts` keys are the closed
    `app.apps.liveness.STATES` set."""
    if AVAILABLE:
        for state, n in counts.items():
            _model_liveness.labels(state=state).set(max(0, int(n)))


def render() -> tuple[bytes, str]:
    if not AVAILABLE:
        return b"", ""
    return generate_latest(REGISTRY), CONTENT_TYPE_LATEST
