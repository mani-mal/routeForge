"""The FeasibleRouteBench runner (spec §5-§8).

Assembles RouteForge's REAL serving pipeline in-process -- gate,
`compile_policy`, `feasible_set`, redaction, compression, router, gateway --
over the harness's own scratch registry (`app/eval/endpoints.py`), and per
case:

1. evaluates the gate and asks `feasible_set` which endpoints the case may
   use (the post-gate set is authoritative: the gate may tighten residency);
2. sweeps every eligible endpoint with a PINNED request, so each model sees
   exactly the model-facing view production would show it, grading each
   completion (`matrix.jsonl`, written row by row);
3. scores every strategy's failover-aware ATTEMPT CHAIN (B48 spec §5) by
   looking each attempt up in that case's matrix rows (`choices.jsonl`) -- no
   strategy makes a model call. `router_online` then learns from its own
   attempts on this case, after it was scored (spec §6).

After the last case it computes the feasible-oracle metrics (`metrics.json`),
a human report (`report.md`) and a run stamp (`run.json`). With
`group_report=True` it also writes `groups.json` and `groups.md`
(`app/eval/groups.py`). With `candidate_path` it scores a candidate routing
config as extra router arms over the same sweep and writes `check.json` and
`check.md` (`app/eval/version_check.py`), which adds exit codes `3` (a named
metric regressed beyond its tolerance) and `4` (inconclusive). Neither is a
promotion path: both write files and nothing else. Without those two
arguments no output changes. Exit codes: `0` ok,
`1` load/usage error (including a `seconds_per_case` too small for this run's
endpoint count or attempt cap -- `strategies.min_seconds_per_case`), `2`
policy violation, empty-set mismatch, post-gate widening, pinned-served
mismatch (`_exit_code`), or a signal arm's own leak guard firing
(`strategies.LeakageError`, an integrity bug -- `run_bench`).

`metrics.json` carries NO timestamps, paths or timings -- for a fixed `--seed`
a simulated run's `metrics.json` is byte-identical run to run (global
constraint). Those live in `run.json` only.

Offline harness code only -- never imported by the serving path.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import subprocess
import sys
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from pathlib import Path

import yaml

from app.apps.privacy import AppPrivacyProfile
from app.compression.ccr import CCRStore
from app.config.loader import load_settings
from app.errors import BackendUnavailable, ContextWindowExceeded, NoEligibleCandidate
from app.eval.candidate import ARM as CANDIDATE_ARM
from app.eval.baseline_overlay import baseline_overlay_settings
from app.eval.candidate import Candidate, CandidateError, candidate_settings, load_candidate
from app.eval.cases import Case, SuiteError, load_suite
from app.eval import floor_fit
from app.eval.escalation import (
    ArmStats,
    ConfidenceError,
    ConfidenceTable,
    candidate_params,
    check_escalation_doc,
    effort_first_refusal,
    floor_violations,
    params_doc,
    params_from_routing,
)
from app.eval.escalation_sweep import (
    Answer,
    SweepError,
    parse_sweep,
    render_sweep,
    sweep_doc,
)
from app.eval.endpoints import (
    EndpointFileError,
    build_registry,
    harness_settings,
    load_endpoints,
)
from app.eval.graders import grade
from app.eval.groups import (
    DEFAULT_MIN_GROUP_SIZE,
    case_keys,
    dimensions_of,
    group_report as build_group_report,
    label_mismatches,
    protection_label,
    render_group_report,
)
from app.eval.oracle import (
    CaseInfo,
    Choice,
    MatrixRow,
    attempt_outcome,
    escalation_outcome,
    case_scores,
    grouped,
    headline,
    strategy_metrics,
    violations,
    worst_groups,
)
from app.eval.replay import (
    TEXT_KEY,
    CaptureGateway,
    CaptureStop,
    RecordedRun,
    ReplayCallError,
    ReplayError,
    TripwireBackend,
    check_serving_stamp,
    load_recorded_run,
    serving_stamp,
    matrix_row,
)
from app.eval.simulated import SimulatedBackend
from app.eval.version_check import (
    CheckPlan,
    baseline_label,
    render_check,
    render_seed_spread,
    run_check,
    seed_spread,
)
from app.eval.strategies import (
    DEFAULT_SECONDS_PER_CASE,
    AttemptStrategy,
    LeakageError,
    EscalationParams,
    OnlineArm,
    StrategyInput,
    attempt_cap,
    best_published_quality_attempts,
    check_seconds_per_case,
    cheapest_attempts,
    fixed_attempts,
    min_seconds_per_case,
    router_attempts,
    router_escalation_attempts,
    variant_settings,
    warm_prior_signals,
)
from app.gateway.backends.base import count_tokens
from app.gateway.backends.factory import make_backend
from app.gateway.gateway import Gateway, counts_as_endpoint_unhealth
from app.models import REASONING_EFFORTS, ChatRequest, Message
from app.pipeline import Pipeline
from app.policy.detectors import make_detector
from app.policy.feasible import feasible_set
from app.policy.gate import Gate
from app.routing.router import Router, expected_output_tokens
from app.routing.signals import SignalStore

TENANT_ID = "feasible-bench"
PROFILE = AppPrivacyProfile(recognizers=(), rules=())
GROUP_TAGS = ("workload", "placement", "protection")
HEADLINE_ROUTER = "router_online"
HEADLINE_REFERENCE = "best_published_quality"

# run.json `notes` / report.md -- what each router arm means and what its
# numbers depend on (B48 spec §6).
ARM_NOTES = {
    "router_cold": (
        "router_cold scores every case with an empty signal store: the "
        "no-measurement baseline."),
    "router_online": (
        "router_online is the reported arm: its store holds only the attempts "
        "this arm itself made on earlier cases (failovers included), applied "
        "after each case is scored; an error counts only when production's "
        "counts_as_endpoint_unhealth would count it. B45 is read from "
        "router_online:<variant>."),
    "router_warm_prior": (
        "router_warm_prior replays every matrix row of every earlier case "
        "(all eligible endpoints) before scoring a case: a full-information "
        "reference (not an upper bound), never the reported number."),
    "breaker_off": (
        "router_online:breaker_off is the control: the same online arm with "
        "the step-7 circuit breaker disabled."),
    "case_order": (
        "router_online and router_warm_prior depend on the suite's case order: "
        "a case is scored with what earlier cases taught the arm, and outages "
        "are indexed by case position."),
    "case_clock": (
        "Both non-cold arms use a synthetic case clock: case k happens at "
        "t_k = k x seconds_per_case (1 ms sub-steps within a case) and is "
        "scored reading at t_k, so availability decay (half_life_s) and "
        "latency staleness depend on seconds_per_case -- quote it with any "
        "number. The step-7 breaker (router_online, unless breaker_off) runs "
        "on the SAME case clock, so seconds_per_case also sets how much of "
        "an open cooldown a case gap actually covers: at seconds_per_case == "
        "cooldown_s (30 by default) the FIRST open period ends exactly at "
        "the next case (its read lands at t >= open_until, i.e. already "
        "half-open), so that first cooldown is invisible in the chosen "
        "chains -- only a later, doubled cooldown can span a full case gap. "
        "At seconds_per_case >= max_cooldown_s no cooldown, however many "
        "times it has doubled, can ever outlast one case gap, so the "
        "breaker never excludes anything: router_online and "
        "router_online:breaker_off produce identical chains (a documented "
        "no-op, not a bug -- see TestBreakerCaseClockInteraction)."),
    "failure_latency": (
        "A failed attempt with unknown failure latency (e.g. a live failure) "
        "counts as 0 ms in latency figures."),
    "violations_units": (
        "policy.violations_total counts ATTEMPTS (every attempt outside the "
        "case's eligible set, plus sweep calls); each strategy's "
        "violation_rate is per CASE (at most one per case)."),
}

BASE_RPV_NOTE = (
    "base_routing_policy_version is the deployment's routing+pricing hash BEFORE "
    "the harness overrides (emptied model_pool, endpoint-file prices, "
    "max_escalations 0, and any --variants weights); it identifies the base "
    "config, not the exact settings the sweep ran under.")

# run.json `baseline` / check.json `baseline`, only with a baseline candidate
# (B67 item 6).
BASELINE_OVERLAY_NOTE = (
    "The baseline router arms ran on the loaded config with this candidate laid over "
    "it in a scratch config directory (boot-linted, then deleted), NOT on the routing "
    "config as loaded. The candidate arms ran on the loaded config with the other "
    "candidate laid over it. base_routing_policy_version is still the loaded "
    "config's; this block's routing_policy_version is the overlay's.")

# run.json `notes` / report.md, only when the `router_floor` arm runs (B80).
FLOOR_ARM_NOTE = (
    "router_floor is the real router with quality floors forced to enforce, a "
    "cold signal store and a quality resolver loaded with the --floor-bounds "
    "lower bounds; each case's floor is the deployment's own "
    "routing.quality_floors value for its workload tag (raise-only with the "
    "case's app floors). A case whose app policy sets its own floor mode "
    "(off/shadow) runs under that mode, not enforce -- see the section's "
    "effective_mode counts. Bounds must be fitted on a different split than the "
    "one scored (--floor-split heldout); --floor-allow-unsplit grades the arm "
    "on its own calibration cases and is flagged as such. A floor that makes it dearer or no better than "
    "router_cold is reported as such.")

# run.json `escalation` / `notes`, report.md -- only with `--escalation`
# (B67 item 5).
ESCALATION_NOTE = (
    "Every router arm replayed confidence escalation from the confidences recorded "
    "in this live run (confidences.jsonl): each hop's answer is that endpoint's sweep "
    "answer, graded once, and no extra call was made. The baseline arms escalate at "
    "the deployment's values (or the baseline candidate's), the candidate arms at the "
    "candidate's. A repeat call to an endpoint already served on a case (the onprem "
    "clamp) reuses that endpoint's row: it assumes a repeat returns an answer of the "
    "same grade. The online arm applies a case's hops after the whole chain is "
    "chosen; the gateway observes each one before its next select. cheapest, "
    "best_published_quality and fixed:<slug> do not escalate.")

# run.json `replay` / `notes`, report.md -- only with `--from-run` (B67 item 5,
# branch 2).
REPLAY_NOTE = (
    "This run replayed a recorded live run (--from-run): no model was called. Every "
    "matrix row, its grade, cost and latency, and every recorded confidence are that "
    "run's; the gate and feasible_set were re-run per case and each case's eligible set "
    "matched the endpoints the run swept. The scoring is this checkout's, under the "
    "config as loaded now; metrics.json's per-case `calls` is the recorded sweep's.")

DEFERRED_METRICS = (
    "calibration (the router emits no confidence)",
    "policy/endpoint churn robustness",
    "noninterference failure rate (owned by P1a's policy-compiler harness)",
)


GENERATE_COUNT_MISMATCH = "GenerateCountMismatch"


class BenchError(Exception):
    """A load/usage error: the run stops with exit code 1."""


@dataclass(frozen=True)
class RunResult:
    exit_code: int
    out_dir: str
    metrics: dict
    groups: dict | None = None    # the `groups.json` document, when asked for
    check: dict | None = None     # the `check.json` document, when asked for
    # B81 step 2a: the `--efforts` sweep's rows (empty without `efforts`).
    effort_rows: list[MatrixRow] = field(default_factory=list)


class _CountingBackend:
    """Delegates to the real/simulated backend, counting `generate` calls
    per case -- the evidence behind `CaseInfo.rejected_ok`'s "no model call"
    clause for an empty case."""

    def __init__(self, inner) -> None:
        self._inner = inner
        self._case_id: str | None = None
        self.calls: dict[str, int] = {}

    def set_case(self, case: Case, index: int) -> None:
        self._case_id = case.id
        if hasattr(self._inner, "set_case"):
            self._inner.set_case(case, index)

    async def generate(self, *args, **kwargs):
        if self._case_id is not None:
            self.calls[self._case_id] = self.calls.get(self._case_id, 0) + 1
        return await self._inner.generate(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._inner, name)


# --------------------------------------------------------------------------
# loading
# --------------------------------------------------------------------------

def _load_variants(path: str | None) -> dict[str, dict[str, float]]:
    """A `--variants` file: a YAML mapping `name -> weights mapping`. Each
    weights mapping is validated later by constructing it through
    `strategies.variant_settings` (which runs the real `RoutingCfg`
    validation and names any missing key)."""
    if path is None:
        return {}
    try:
        doc = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BenchError(f"variants file {path}: {exc}") from exc
    if not isinstance(doc, dict) or not doc:
        raise BenchError(f"variants file {path}: expected a non-empty mapping "
                         "of variant name -> weights mapping")
    variants: dict[str, dict[str, float]] = {}
    for name, weights in doc.items():
        if not isinstance(name, str) or not isinstance(weights, dict):
            raise BenchError(f"variants file {path}: variant {name!r} must map "
                             "a name to a weights mapping")
        variants[name] = dict(weights)
    return dict(sorted(variants.items()))


def _load_floor_plan(cases: list[Case], bounds_path: str | None,
                     split: str | None, split_seed: int | None,
                     allow_unsplit: bool = False) -> dict | None:
    """The `router_floor` arm's inputs, or `None` without a bounds file:
    `{"bounds", "seed", "split", "split_seed", "heldout_ids"}`
    (`heldout_ids` is `None` unless `split == "heldout"`). Load errors:
    a split flag without bounds; an unknown split; a `split_seed` that is
    not the seed the bounds were fitted on (scoring a different half than
    the one held out would grade the arm on its own calibration cases);
    bounds without `split="heldout"` unless `allow_unsplit`; and a bounds
    file whose `suite_hash` is missing or is not this suite's."""
    if bounds_path is None:
        if split is not None or split_seed is not None or allow_unsplit:
            raise BenchError("--floor-split/--split-seed/--floor-allow-unsplit "
                             "need --floor-bounds")
        return None
    if split not in (None, floor_fit.SPLIT_HELDOUT):
        raise BenchError(f"floor split must be {floor_fit.SPLIT_HELDOUT!r} or unset; "
                         f"got {split!r}")
    if split_seed is not None and split is None:
        raise BenchError("--split-seed needs --floor-split heldout")
    if split is None and not allow_unsplit:
        raise BenchError(
            "--floor-bounds needs --floor-split heldout: without it the arm is "
            "scored on the cases its bounds were fitted on (pass "
            "--floor-allow-unsplit to do that deliberately)")
    if split is not None and allow_unsplit:
        raise BenchError("--floor-allow-unsplit contradicts --floor-split heldout")
    bounds, seed, digest = floor_fit.load_floor_bounds(bounds_path)
    if digest is None:
        raise BenchError(f"floor bounds {bounds_path} carry no suite_hash, so the "
                         "suite they were fitted on cannot be checked; refit them "
                         "with scripts/floor_fit.py")
    if digest != floor_fit.suite_hash(cases):
        raise BenchError(f"floor bounds {bounds_path} were fitted on a different "
                         "suite (suite_hash mismatch); refit them on this suite "
                         "with scripts/floor_fit.py")
    if split_seed is not None and split_seed != seed:
        raise BenchError(f"split seed {split_seed} differs from the seed {seed} the "
                         f"floor bounds in {bounds_path} were fitted with")
    heldout = None
    if split == floor_fit.SPLIT_HELDOUT:
        _, heldout = floor_fit.split_cases(cases, seed)
        if not heldout:
            raise BenchError("the held-out split is empty: the suite is too small")
    return {"bounds": bounds, "seed": seed, "split": split,
            "split_seed": seed if split is not None else None,
            "heldout_ids": heldout}


UNSPLIT_WARNING = ("router_floor was evaluated on the cases its bounds were "
                   "fitted on; this is not a held-out result.")


#: Env vars the released image sets from its build args (`Dockerfile`:
#: `ARG RELEASE_COMMIT` -> `ENV ROUTEFORGE_COMMIT`), read when there is no git
#: checkout (a `git archive` copy, a container). `RELEASE_COMMIT` itself is
#: accepted too, for a build that exports the arg as-is.
COMMIT_ENV_VARS = ("ROUTEFORGE_COMMIT", "RELEASE_COMMIT")
#: The suffix of a checkout with uncommitted changes to tracked files: the sha
#: alone would not name the code that ran.
DIRTY_SUFFIX = "-dirty"


def _git_sha() -> str:
    """The code version a run is stamped with: `git rev-parse HEAD`, plus
    `-dirty` when tracked files have uncommitted changes; with no git
    checkout, the release commit the image was built with
    (`COMMIT_ENV_VARS`); else `"unknown"`."""
    root = Path(__file__).resolve().parents[2]
    sha = ""
    try:
        top = subprocess.run(["git", "rev-parse", "--show-toplevel"], cwd=root,
                             capture_output=True, text=True, timeout=5)
        # R2: accept git only when this repository's own root is the toplevel; an
        # archive copy unpacked inside another repo would read that repo's HEAD.
        if (top.returncode == 0 and top.stdout.strip()
                and Path(top.stdout.strip()).resolve() == root):
            proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=root,
                                  capture_output=True, text=True, timeout=5)
            sha = proc.stdout.strip() if proc.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        sha = ""
    if sha:
        try:
            diff = subprocess.run(["git", "diff", "--quiet", "HEAD", "--"], cwd=root,
                                  capture_output=True, timeout=5)
            # git diff --quiet: 0 clean, 1 dirty; anything else is an error.
            dirty = diff.returncode != 0
        except (OSError, subprocess.SubprocessError):
            dirty = True   # R3: an unanswered probe is not "clean"
        return sha + (DIRTY_SUFFIX if dirty else "")
    for var in COMMIT_ENV_VARS:
        value = os.environ.get(var, "").strip()
        if value:
            return value
    return "unknown"


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _dump(obj) -> str:
    return json.dumps(obj, sort_keys=True, indent=2) + "\n"


# --------------------------------------------------------------------------
# per-case work
# --------------------------------------------------------------------------

def _trace_step(resp: dict, step: str) -> list[dict]:
    return [rec for rec in resp.get("trace", []) if rec.get("step") == step]


# The only two exception types `Gateway._exhausted` returns and
# `Gateway.run` raises `from` the failing attempt -- see `_backend_exception`.
_GATEWAY_EXHAUSTED_TYPES = (BackendUnavailable, ContextWindowExceeded)


def _backend_exception(exc: BaseException) -> BaseException | None:
    """The real backend exception behind `exc`, or `None` when `exc` makes no
    endpoint claim at all (B48c fix round 2; final review F1).

    Exactly one hop, via `__cause__` only, and only when `exc` is itself one
    of `Gateway._exhausted`'s two return types (`app/gateway/gateway.py`),
    always raised `from` the attempt that triggered exhaustion -- never
    `__context__`, and never deeper: a live backend's own internal exception
    chaining (e.g. `openai`/`litellm` wrapping) is not ours to walk, and
    doing so previously overshot the exception `counts_as_endpoint_unhealth`
    is meant to classify. Anything else (`PipelineRejected`,
    `NoEligibleCandidate`, `PolicyGateError`, ...) never reached gateway
    exhaustion and says nothing about endpoint health.

    One `__cause__` shape is a false positive rather than a deeper chain:
    `Gateway.run` also raises `_exhausted(...) from exc` when a `failed_models`
    exclusion makes `Router.select` itself raise `NoEligibleCandidate` (every
    reachable candidate already excluded) -- that cause is the router saying
    "no candidate left", not a backend's verdict on the last one it tried, so
    it is treated the same as no cause at all."""
    if (isinstance(exc, _GATEWAY_EXHAUSTED_TYPES) and exc.__cause__ is not None
            and not isinstance(exc.__cause__, NoEligibleCandidate)):
        return exc.__cause__
    return None


async def _sweep_one(pipeline: Pipeline, backend: _CountingBackend, case: Case,
                     endpoint: str, app_policy, index: int, *, keep_text: bool,
                     effort: str | None = None,
                     confidence_out: dict | None = None
                     ) -> tuple[MatrixRow, dict, str | None, int | None]:
    """One pinned call. Returns `(row, jsonl_row, served, tokens_after)` --
    `served` is `None` when the call raised (nothing was served).

    A pinned sweep call is a single-shot measurement: exactly one backend
    `generate` call. A successful call that made any other number (e.g. a
    confidence escalation re-issuing the pin) is scored as an error row
    (`GENERATE_COUNT_MISMATCH`), never graded on whichever answer came last.

    `index` is the case's 0-based position in the suite (spec §3): the
    simulated backend's outage spans are indexed by suite order, not wall
    time.

    `effort` (B81 step 2a, `--efforts`) is sent as the CLIENT's
    `reasoning_effort`: forwarded verbatim, never changed, and never a
    router choice. None sends none -- the ordinary sweep.

    `confidence_out` (B67 item 5), when given, receives the served answer's
    `answer_confidence` / `answer_confidence_source` from the same
    `step="router"` record the latency comes from -- the gateway's own
    figure. It is filled only for a row that did not error, and changes
    nothing else."""
    backend.set_case(case, index)
    calls_before = backend.calls.get(case.id, 0)
    request = ChatRequest(
        model=endpoint, messages=[Message.model_validate(m) for m in case.messages],
        **({"reasoning_effort": effort} if effort is not None else {}))
    served: str | None = None
    tokens_after: int | None = None
    text: str | None = None
    prompt_tokens = cached_tokens = completion_tokens = None
    counts_unhealth: bool | None = None
    failure_latency_ms: float | None = None
    error_class: str | None = None
    try:
        resp = await pipeline.run(f"{case.id}:{endpoint}", TENANT_ID, request,
                                  app_policy=app_policy, profile=PROFILE)
    except Exception as exc:  # spec §8: an error row, never dropped
        error: str | None = f"{type(exc).__name__}: {exc}"
        backend_exc = _backend_exception(exc)
        if backend_exc is not None:
            counts_unhealth = counts_as_endpoint_unhealth(backend_exc)
            failure_latency_ms = getattr(backend_exc, "failure_latency_ms", None)
            error_class = type(backend_exc).__name__
        else:
            # `exc` never reached gateway exhaustion (spec §4 / fix round 2):
            # not an endpoint verdict, so False, not a guess.
            counts_unhealth = False
    else:
        error = None
        served = resp["model"]
        text = resp["choices"][0]["message"].get("content") or ""
        usage = resp.get("usage", {})
        prompt_tokens = usage.get("prompt_tokens")
        cached_tokens = usage.get("cached_prompt_tokens")
        completion_tokens = usage.get("completion_tokens")
        comp = _trace_step(resp, "compression")
        tokens_after = comp[-1]["tokens_after"] if comp else None
        if served != endpoint:
            # The pinned call must serve the pin (spec §5 step 2). Anything
            # else is scored as a failed call, never credited to `endpoint`.
            error = f"ServedMismatch: pinned {endpoint!r} but served {served!r}"
        else:
            generate_calls = backend.calls.get(case.id, 0) - calls_before
            if generate_calls != 1:
                error = (f"{GENERATE_COUNT_MISMATCH}: pinned call to {endpoint!r} "
                         f"made {generate_calls} generate calls, expected 1")

    if error is None:
        quality = grade(case.grader, text)
        cost = float(resp["cost"]["total_usd"])
        routed = _trace_step(resp, "router")
        latency = float(routed[-1]["latency_ms"]) if routed else None
        if confidence_out is not None:
            last = routed[-1] if routed else {}
            confidence_out["answer_confidence"] = last.get("answer_confidence")
            confidence_out["answer_confidence_source"] = last.get(
                "answer_confidence_source")
    else:
        quality, cost, latency, tokens_after = 0.0, 0.0, None, None

    row = MatrixRow(case_id=case.id, endpoint=endpoint, quality=quality,
                    passed=error is None and quality >= case.quality_floor,
                    cost_usd=cost, latency_ms=latency, error=error,
                    counts_unhealth=counts_unhealth,
                    failure_latency_ms=failure_latency_ms,
                    error_class=error_class, effort=effort)
    line = {
        "case_id": case.id, "endpoint": endpoint, "served": served,
        "quality": row.quality, "passed": row.passed, "cost_usd": row.cost_usd,
        "latency_ms": row.latency_ms, "prompt_tokens": prompt_tokens,
        "cached_prompt_tokens": cached_tokens, "error": error,
        "error_class": row.error_class,
        "counts_unhealth": row.counts_unhealth,
        "failure_latency_ms": row.failure_latency_ms,
    }
    if effort is not None:   # only then: the ordinary matrix.jsonl keeps its keys
        line.update(effort=effort, completion_tokens=completion_tokens)
    if keep_text:
        line["text"] = text
    return row, line, served, tokens_after


# --------------------------------------------------------------------------
# the run
# --------------------------------------------------------------------------

async def run_bench(suite_path: str, endpoints_path: str, *, out_dir: str,
                    seed: int | None = None, live: bool = False, keep_text: bool = False,
                    variants_path: str | None = None, parity_tol: float = 0.02,
                    fixed: str | None = None,
                    seconds_per_case: float = DEFAULT_SECONDS_PER_CASE,
                    group_report: bool = False,
                    min_group_size: int = DEFAULT_MIN_GROUP_SIZE,
                    candidate_path: str | None = None,
                    check_plan: CheckPlan | None = None,
                    baseline_candidate_path: str | None = None,
                    floor_bounds_path: str | None = None,
                    floor_split: str | None = None,
                    split_seed: int | None = None,
                    floor_allow_unsplit: bool = False,
                    efforts: tuple[str, ...] = (),
                    escalation: bool = False,
                    from_run: str | None = None,
                    escalation_sweep: tuple[float, ...] | None = None) -> RunResult:
    """Run the benchmark end to end. Load/usage errors print to stderr and
    return exit code 1 before `out_dir` is touched.

    `seconds_per_case` (> 0) is the synthetic case clock's spacing (B48 spec
    §6, amended): case `k` is scored at `t_k = k * seconds_per_case`.

    `group_report` also writes `groups.json` and `groups.md`: every metric
    by placement, protection, application and workload, a figure over fewer
    than `min_group_size` cases printed as a count and no rate.

    `candidate_path` names a `routeforge.router-candidate/v1` file. Its
    routing overlay is scored as `router_cold:candidate`,
    `router_online:candidate` and `router_warm_prior:candidate` over the
    same sweep, and `check.json` / `check.md` compare `router_online` with
    `router_online:candidate` under `check_plan` (default `CheckPlan()`,
    whose `min_group_size` is replaced by this call's). The returned
    `exit_code` is then the check's: 0, 2, 3 or 4. Nothing is applied.

    `baseline_candidate_path` (B67 item 6; needs `candidate_path`) names a
    second candidate file, same format and validation. The BASELINE router
    arms (`router_cold`, `router_online`, `router_warm_prior`, the breaker
    control and every weight variant) then run on the loaded config with that
    file laid over it in a scratch config directory that must pass the boot's
    config lint (`candidate.baseline_overlay_settings`); the candidate is
    still laid over the loaded config, so the check compares the two files
    with each other. The sweep, the gate, the registry and the non-router
    strategies stay on the loaded config. `check.json`, `check.md`,
    `run.json` and `report.md` name the overlay. Without it no output
    changes.

    `floor_bounds_path` names a `routeforge.floor-bounds/v1` file
    (`scripts/floor_fit.py`). It adds the `router_floor` arm
    (`app/eval/floor_fit.py::FloorArm`) and a `router_floor` section in
    `metrics.json`. `floor_split="heldout"` scores only the held-out half of
    `floor_fit.split_cases(cases, split_seed)` -- every arm, so all are
    compared on the same cases; `split_seed` defaults to the bounds file's
    `seed` and must equal it. Bounds without `floor_split="heldout"` are
    refused unless `floor_allow_unsplit` (then a warning goes to stderr and
    into the section), and so is a bounds file not fitted on this suite
    (`suite_hash`). Without `floor_bounds_path` no output changes.

    `efforts` (B81 step 2a, design §9.3) names reasoning-effort levels from
    `app.models.REASONING_EFFORTS`. After the ordinary sweep of a case, each
    eligible endpoint is called once more per level (an endpoint that
    declares `reasoning_efforts` only at the requested levels it declares), the level sent as the
    client's own `reasoning_effort`, with the harness's single-shot settings
    (escalation 0, failover 0, caches off). Those calls run on a SEPARATE
    pipeline, gateway and call counter, and their rows are never in the
    matrix any strategy reads, so every other output is unchanged. They go
    to `efforts.jsonl`, `efforts.json` (per endpoint x level: graded
    quality, pass rate, completion tokens, cost, latency) and
    `RunResult.effort_rows`. Without `efforts` no output changes.

    Every live run (B67 item 5) also writes `confidences.jsonl` -- one line
    per successful ordinary-sweep row: `case_id`, `endpoint`,
    `answer_confidence` (unrounded) and `answer_confidence_source` -- and a
    `confidence` block in `run.json`. Content-free; no extra call.

    `escalation` (B67 item 5, needs `live`) makes every router arm replay
    the gateway's confidence escalation over the sweep matrix from those
    recorded confidences (`strategies._router_escalation_chain`), with no
    extra call: the baseline arms at the deployment's (or the baseline
    candidate's) values, the candidate arms at the candidate's, which may
    then state `confidence_escalation_threshold`, `max_escalations` and
    `confidence_logprob_temperature`. `choices.jsonl` gains `hops`,
    `metrics.json` an `escalation` section and `policy.floor_violations` (an
    independent rule-8 check: any count is exit 2), `run.json` an
    `escalation` block, and `check.json` an `escalation` block. Refused (exit
    1) without `live` or `from_run`, and when the effective config turns on
    effort-first escalation in enforce mode. Without it no output changes.

    `from_run` (B67 item 5, branch 2; design §3.5, §3.6) names a recorded
    `--live` run's directory, replayed INSTEAD of sweeping: its
    `matrix.jsonl`, `confidences.jsonl`, `run.json` and `metrics.json` are
    loaded and cross-checked (`replay.load_recorded_run`) -- the suite's and
    the endpoint file's digests and `seconds_per_case` must be the recorded
    run's -- and every case's gate and `feasible_set` are re-run (no call,
    local detector), its eligible set required to equal the endpoints the run
    swept. The pipeline runs on a tripwire backend (`replay.TripwireBackend`):
    any model call is an integrity error (exit 2). The post-compression token
    count each case's router arms score is re-derived by the real pipeline,
    stopped at the gateway (`replay.CaptureGateway`). Scoring is unchanged, so
    a replay with the recorded run's flags reproduces its `metrics.json` and
    `choices.jsonl` byte for byte. `metrics.json`'s per-case `calls` is the
    recorded sweep's (the replay itself makes none). Refused with `live`,
    `efforts`, `keep_text` or a `seed`, and into its own directory.

    `escalation_sweep` (needs `escalation`; design §3.7) lists thresholds.
    For each, the baseline router arms are re-scored over the same rows with
    only the threshold changed, and `escalation_sweep.json` / `.md` get a
    descriptive table: no verdict, no Holm, no exit code -- except that a
    rule-8 floor violation at any threshold is exit 2, as everywhere."""
    seed_given = seed is not None   # an explicit seed, even 0 (refused with from_run)
    seed = 0 if seed is None else seed
    args = {"suite": suite_path, "endpoints": endpoints_path, "seed": seed,
            "live": live, "keep_text": keep_text, "variants": variants_path,
            "parity_tol": parity_tol, "fixed": fixed,
            "seconds_per_case": seconds_per_case}
    if group_report:   # only then: an unflagged run's `run.json` keeps its keys
        args.update(group_report=True, min_group_size=min_group_size)
    if candidate_path is not None:
        args.update(candidate=candidate_path, min_group_size=min_group_size)
    if baseline_candidate_path is not None:   # only then: keeps an unflagged run's keys
        args.update(baseline_candidate=baseline_candidate_path)
    if floor_bounds_path is not None:  # only then: keeps an unflagged run's keys
        args.update(floor_bounds=floor_bounds_path, floor_split=floor_split,
                    split_seed=split_seed, floor_allow_unsplit=floor_allow_unsplit)
    efforts = tuple(efforts)
    if efforts:   # only then: keeps an unflagged run's keys
        args.update(efforts=list(efforts))
    if escalation:   # only then: keeps an unflagged run's keys
        args.update(escalation=True)
    if from_run is not None:   # only then: keeps an unflagged run's keys
        args.update(from_run=from_run)
    if escalation_sweep is not None:   # only then: keeps an unflagged run's keys
        args.update(escalation_sweep=list(escalation_sweep))
    started = _now()
    replay: RecordedRun | None = None
    try:
        if escalation and not live and from_run is None:
            raise BenchError(
                "--escalation needs --live or --from-run: the simulated backend's "
                "confidence is a constant 1.0, so no threshold could ever fire and the "
                "flag would silently do nothing")
        if from_run is not None:
            given = [flag for flag, on in (("--live", live), ("--efforts", bool(efforts)),
                                           ("--keep-text", keep_text),
                                           ("--seed", seed_given)) if on]
            if given:
                raise BenchError(f"--from-run replays a recorded run and makes no model "
                                 f"call; it cannot be used with {', '.join(given)}")
            if Path(out_dir).resolve() == Path(from_run).resolve():
                raise BenchError("--out must not be the --from-run directory: the replay "
                                 "would overwrite the recorded run")
        if escalation_sweep is not None:
            if not escalation:
                raise BenchError("--escalation-sweep needs --escalation")
            if not escalation_sweep:
                raise BenchError("--escalation-sweep: no threshold given")
            try:   # the CLI's parser's checks, for a direct caller too
                escalation_sweep = parse_sweep(",".join(repr(float(t))
                                                        for t in escalation_sweep))
            except (SweepError, TypeError, ValueError) as exc:
                raise BenchError(str(exc)) from exc
        unknown = [e for e in efforts if e not in REASONING_EFFORTS]
        if unknown or len(set(efforts)) != len(efforts):
            raise BenchError(f"efforts must be distinct levels from "
                             f"{list(REASONING_EFFORTS)}; got {list(efforts)}")
        if (isinstance(min_group_size, bool) or not isinstance(min_group_size, int)
                or min_group_size < 1):
            raise BenchError(f"min_group_size must be an int >= 1; got {min_group_size!r}")
        if check_plan is not None and candidate_path is None:
            raise BenchError("a check plan was given without a candidate")
        if baseline_candidate_path is not None and candidate_path is None:
            raise BenchError("a baseline candidate was given without a candidate")
        seconds_per_case = check_seconds_per_case(seconds_per_case)
        cases, suite_hash = load_suite(suite_path)
        suite_ids = [c.id for c in cases]
        floor_plan = _load_floor_plan(cases, floor_bounds_path, floor_split, split_seed,
                                      floor_allow_unsplit)
        if floor_plan is not None and floor_plan["heldout_ids"] is not None:
            held = set(floor_plan["heldout_ids"])
            cases = [c for c in cases if c.id in held]
        base = load_settings()
        specs, endpoints_hash = load_endpoints(
            endpoints_path, live=live or from_run is not None, tiers=base.routing.tiers)
        if from_run is not None:
            replay = load_recorded_run(
                from_run, suite_hash=suite_hash, endpoints_hash=endpoints_hash,
                seconds_per_case=seconds_per_case, suite_ids=suite_ids,
                case_ids=[c.id for c in cases])
        settings = harness_settings(base, specs)
        if replay is not None:
            # B67 item 5 branch 2, fix round 1 (I1): the detector and the
            # pre-gateway serving keys decide risk, redaction and the token
            # count the router scores. A replay under different values is not
            # a replay of what the live run scored: refused, not warned.
            check_serving_stamp(replay, serving_stamp(settings))
        # B67 item 6: the baseline router arms' settings -- the loaded config,
        # or, with a baseline candidate, that file laid over it in a scratch
        # config directory that passed the boot lint. Validated before any call.
        baseline: tuple[Candidate, object] | None = None
        baseline_settings = settings
        if baseline_candidate_path is not None:
            try:
                baseline_cand = load_candidate(baseline_candidate_path,
                                               escalation=escalation)
                overlay_base = baseline_overlay_settings(baseline_cand)
            except CandidateError as exc:
                raise BenchError(f"baseline candidate: {exc}") from exc
            baseline = (baseline_cand, overlay_base)
            baseline_settings = harness_settings(overlay_base, specs)
        # The deployment's failover cap, read from `base` -- the harness
        # settings zero it so each sweep call is single-shot (ruling C).
        max_attempts = attempt_cap(base)
        # A case may apply up to one sub-step per endpoint swept (matrix rows)
        # or per attempt an online arm makes, whichever is larger -- fail fast
        # here (final review F3) rather than let `_case_time` raise mid-run.
        n_substeps = max(len(specs), max_attempts)
        floor = min_seconds_per_case(n_substeps)
        if not seconds_per_case > floor:
            raise BenchError(
                f"seconds_per_case={seconds_per_case} is too small for this run: "
                f"{n_substeps} sub-step(s) may be applied within one case "
                f"(max(len(endpoints)={len(specs)}, attempt_cap={max_attempts})), "
                f"so seconds_per_case must be > {floor}")
        variants = _load_variants(variants_path)
        slugs = {s.slug for s in specs}
        if fixed is not None and fixed not in slugs:
            raise BenchError(f"--fixed {fixed!r} is not an endpoint in {endpoints_path} "
                             f"(endpoints: {sorted(slugs)})")
        variant_cfgs: dict[str, object] = {}
        for name, weights in variants.items():
            try:  # validate every variant before any call is made
                variant_cfgs[name] = variant_settings(baseline_settings, weights)
            except Exception as exc:
                raise BenchError(f"variant {name!r}: {exc}") from exc
        candidate: Candidate | None = None
        if candidate_path is not None:
            if CANDIDATE_ARM in variants:
                raise BenchError(f"variant name {CANDIDATE_ARM!r} is reserved when a "
                                 "candidate is given")
            candidate = load_candidate(candidate_path, escalation=escalation)
            # Scored exactly like a weight variant: its own Settings, its own
            # three router arms, the shared sweep matrix.
            variant_cfgs[CANDIDATE_ARM] = candidate_settings(settings, candidate)
            check_plan = replace(check_plan or CheckPlan(), min_group_size=min_group_size)
        esc_plan = None
        if escalation:
            esc_plan = _escalation_plan(
                base, settings, baseline, candidate, variants,
                run_temperature=replay.temperature if replay is not None else None)
            max_esc = max(p.max_escalations for p in
                          [*esc_plan["by_variant"].values(), esc_plan["floor"]])
            # An online arm may apply one sub-step per hop: up to
            # attempt_cap x (1 + max_escalations) of them (design §3.2).
            n_substeps = max(len(specs), max_attempts * (1 + max_esc))
            floor = min_seconds_per_case(n_substeps)
            if not seconds_per_case > floor:
                raise BenchError(
                    f"seconds_per_case={seconds_per_case} is too small for this run: "
                    f"{n_substeps} sub-step(s) may be applied within one case "
                    f"(max(len(endpoints)={len(specs)}, attempt_cap={max_attempts} x "
                    f"(1 + max_escalations={max_esc}))), so seconds_per_case must be "
                    f"> {floor}")
        try:
            detector = make_detector(settings.serving.pii_detection)
        except ImportError as exc:
            raise BenchError(
                f"pii_detection={settings.serving.pii_detection!r} is unavailable "
                f"({exc}); install it or set SP_PII_DETECTION=regex") from exc
    except (BenchError, SuiteError, EndpointFileError, OSError, ValueError) as exc:
        print(f"feasible_bench: load error: {exc}", file=sys.stderr)
        return RunResult(exit_code=1, out_dir=out_dir, metrics={})

    try:
        registry, db = await build_registry(settings, specs)
    except EndpointFileError as exc:
        print(f"feasible_bench: load error: {exc}", file=sys.stderr)
        return RunResult(exit_code=1, out_dir=out_dir, metrics={})
    try:
        try:
            return await _run_loaded(
                cases=cases, specs=specs, settings=settings, registry=registry,
                detector=detector, variant_cfgs=variant_cfgs,
                max_attempts=max_attempts, seconds_per_case=seconds_per_case,
                out_dir=out_dir, seed=seed,
                live=live, keep_text=keep_text, parity_tol=parity_tol, fixed=fixed,
                group_report=group_report, min_group_size=min_group_size,
                candidate=candidate, check_plan=check_plan, floor_plan=floor_plan,
                efforts=efforts, baseline_settings=baseline_settings,
                baseline=baseline, esc_plan=esc_plan, replay=replay,
                sweep=escalation_sweep,
                stamp={"suite_hash": suite_hash, "endpoints_hash": endpoints_hash,
                       "args": args, "started_at": started,
                       # Fix round 2 (N1): only on a live run or a replay, so a
                       # simulated run's `run.json` keeps its keys.
                       **({"input_hashes": _input_hashes(
                           suite_hash, endpoints_hash, variants_path,
                           baseline_candidate_path, floor_bounds_path)}
                          if live or from_run is not None else {})})
        except LeakageError as exc:
            # A signal arm's own leak guard fired (B48 global "no leakage"
            # constraint) -- a harness integrity bug, not a policy violation
            # (final review F2): report it the same way a load error is
            # reported, distinct wording, exit code 2 like every other
            # integrity failure (`_exit_code`).
            print(f"feasible_bench: integrity error: {exc}", file=sys.stderr)
            return RunResult(exit_code=2, out_dir=out_dir, metrics={})
        except ConfidenceError as exc:
            # B67 item 5 (design §3.10): a served row the replay must read has
            # no usable recorded confidence. The replay never guesses one.
            print(f"feasible_bench: confidence error: {exc}", file=sys.stderr)
            return RunResult(exit_code=1, out_dir=out_dir, metrics={})
        except ReplayError as exc:
            print(f"feasible_bench: load error: {exc}", file=sys.stderr)
            return RunResult(exit_code=1, out_dir=out_dir, metrics={})
        except ReplayCallError as exc:
            # B67 item 5 branch 2: a replay reached a backend. No model was
            # called (the tripwire raised first), but a replay that tries is
            # a harness integrity bug.
            print(f"feasible_bench: integrity error: tripwire: {exc}", file=sys.stderr)
            return RunResult(exit_code=2, out_dir=out_dir, metrics={})
    finally:
        await db.dispose()


def _escalation_plan(base, settings, baseline, candidate, variants, *,
                     run_temperature: float | None = None) -> dict:
    """B67 item 5: each router arm's `EscalationParams`, read from configs
    BEFORE `harness_settings` zeroes `max_escalations` for the sweep.
    `by_variant[None]` (the baseline arms, the breaker control and every
    weight variant) is the loaded config's, or the baseline overlay's;
    `by_variant["candidate"]` is the loaded config with the candidate's
    stated keys laid over it (the candidate is laid over the loaded config);
    `floor` (the router_floor arm, on the loaded config) is the loaded
    config's. The recorded temperature is the harness's, which never
    overrides it -- or, replaying a recorded run (`run_temperature`), the one
    that run's `run.json` says its confidences were recorded at. Refuses
    effort-first escalation (design §3.3)."""
    run_t = (settings.routing.confidence_logprob_temperature if run_temperature is None
             else run_temperature)
    configs = [(base, "the loaded routing config")]
    if baseline is not None:
        configs.append((baseline[1], "the baseline candidate overlay"))
    for cfg, label in configs:
        why = effort_first_refusal(cfg, label)
        if why is not None:
            raise BenchError(why)
    loaded = params_from_routing(base.routing, run_t)
    base_params = (params_from_routing(baseline[1].routing, run_t)
                   if baseline is not None else loaded)
    by_variant: dict[str | None, EscalationParams] = {None: base_params}
    for name in variants:
        by_variant[name] = base_params
    if candidate is not None:
        by_variant[CANDIDATE_ARM] = candidate_params(loaded, candidate.routing)
    return {"by_variant": by_variant, "floor": loaded, "run_temperature": run_t}


async def _run_loaded(*, cases, specs, settings, registry, detector,
                      variant_cfgs, max_attempts, seconds_per_case,
                      out_dir, seed, live, keep_text, parity_tol, fixed,
                      group_report, min_group_size, candidate, check_plan,
                      stamp, floor_plan=None, efforts: tuple[str, ...] = (),
                      baseline_settings=None, baseline=None,
                      esc_plan: dict | None = None, replay: RecordedRun | None = None,
                      sweep: tuple[float, ...] | None = None) -> RunResult:
    # B67 item 5 branch 2: a replay never builds a real or simulated backend.
    # Its pipeline runs on a tripwire (any model call raises and is counted),
    # behind a gateway that can stop a request once the post-compression
    # token count is known.
    tripwire = TripwireBackend() if replay is not None else None
    if replay is not None:
        inner = tripwire
    else:
        inner = make_backend(settings, registry) if live else SimulatedBackend(specs, seed)
    backend = _CountingBackend(inner)
    gate = Gate(settings, detector, registry=registry)
    capture: CaptureGateway | None = None
    if replay is not None:
        pipeline, capture = _replay_pipeline(settings, registry, detector, gate, backend)
    else:
        pipeline = _sweep_pipeline(settings, registry, detector, gate, backend)
    # B81 step 2a: the `--efforts` calls get their own pipeline (its own
    # signal store and breaker) and their own call counter, so they can
    # never change what the ordinary sweep -- and so any strategy -- sees.
    effort_backend = _CountingBackend(inner) if efforts else None
    effort_pipeline = (_sweep_pipeline(settings, registry, detector, gate, effort_backend)
                       if efforts else None)
    effort_rows: list[MatrixRow] = []
    effort_mismatches = 0
    # Per endpoint: a declared endpoint is sent only the requested levels it
    # declares; an undeclared one every requested level (said so in efforts.json).
    declared = {s.slug: s.reasoning_efforts for s in specs}
    levels_for = {slug: (efforts if dec is None else tuple(e for e in efforts if e in dec))
                  for slug, dec in declared.items()}

    # Every router arm is built on the HARNESS `settings` (ruling C): its
    # emptied model_pool keeps stock models out of the candidate set. The
    # attempt cap is the deployment's (`max_attempts`, from `base`). With a
    # baseline overlay (B67 item 6) the unvaried arms run on its harness
    # settings instead; everything else stays on `settings`.
    if baseline_settings is None:
        baseline_settings = settings
    scored_cfgs = {None: baseline_settings, **variant_cfgs}

    def arm_name(arm: str, variant: str | None) -> str:
        return arm if variant is None else f"{arm}:{variant}"

    # Strategies whose state does not depend on the sweep so far. The cold
    # store is never fed: `Router.select` only reads signals.
    cold_store = SignalStore(settings.routing.signals)
    static: dict[str, AttemptStrategy] = {
        "cheapest": cheapest_attempts(registry, max_attempts),
        "best_published_quality": best_published_quality_attempts(
            registry, settings, max_attempts),
    }
    if fixed is not None:
        static[f"fixed:{fixed}"] = fixed_attempts(fixed, registry, max_attempts)
    for variant, cfg in scored_cfgs.items():
        static[arm_name("router_cold", variant)] = router_attempts(
            cfg, registry, cold_store, max_attempts)
    # B67 item 5: with `--escalation`, every router arm's escalation params
    # and the config its risk floors come from (the rule-8 check).
    esc = esc_plan is not None
    esc_params: dict[str, EscalationParams] = {}
    esc_cfg: dict[str, object] = {}

    def params_of(variant: str | None) -> EscalationParams | None:
        return esc_plan["by_variant"][variant] if esc else None

    # router_online: one arm per variant, each learning only from ITS OWN
    # attempts, observed after each case in suite order.
    online = {arm_name("router_online", variant): OnlineArm(
                  cfg, registry, max_attempts, seconds_per_case=seconds_per_case,
                  **({"max_escalations": params_of(variant).max_escalations}
                     if esc else {}))
              for variant, cfg in scored_cfgs.items()}
    # router_online:breaker_off: the base (unvaried) config's control arm --
    # the same online arm with the step-7 breaker (Task 2/3) forced off, so
    # the reported router_online arm's numbers can be read against what the
    # breaker itself is doing (B45 Task 5). Only for the base config: a
    # weight variant already has its own arm and its own breaker_off would
    # multiply the strategy count for no signal the base one doesn't already
    # give.
    if baseline_settings.routing.breaker.enabled:
        online["router_online:breaker_off"] = OnlineArm(
            baseline_settings, registry, max_attempts, seconds_per_case=seconds_per_case,
            breaker=False,
            **({"max_escalations": params_of(None).max_escalations} if esc else {}))
    warm_prior_names = {arm_name("router_warm_prior", variant): cfg
                        for variant, cfg in scored_cfgs.items()}
    # router_floor (B80): only with a bounds file. Its own context per case
    # (the floor fields), so it is scored beside `static`, not inside it.
    floor_arm = None
    if floor_plan is not None:
        floor_arm = floor_fit.FloorArm(
            settings, registry, floor_plan["bounds"],
            f"floor-fit:{floor_plan['seed']}", max_attempts)
    floor_names = [floor_fit.ARM] if floor_arm is not None else []
    floor_statuses: dict[str, str | None] = {}
    floor_modes: dict[str, str] = {}
    if floor_plan is not None and floor_plan["split"] is None:
        print(f"feasible_bench: warning: {UNSPLIT_WARNING}", file=sys.stderr)
    strategy_names = (list(static) + floor_names + list(online)
                      + list(warm_prior_names))
    esc_static: dict[str, object] = {}
    if esc:
        for variant, cfg in scored_cfgs.items():
            for arm in ("router_cold", "router_online", "router_warm_prior"):
                esc_params[arm_name(arm, variant)] = params_of(variant)
                esc_cfg[arm_name(arm, variant)] = cfg
            esc_static[arm_name("router_cold", variant)] = router_escalation_attempts(
                cfg, registry, cold_store, max_attempts, params_of(variant))
        if "router_online:breaker_off" in online:
            esc_params["router_online:breaker_off"] = params_of(None)
            esc_cfg["router_online:breaker_off"] = baseline_settings
        if floor_arm is not None:
            esc_params[floor_fit.ARM] = esc_plan["floor"]
            esc_cfg[floor_fit.ARM] = floor_arm.settings
            esc_static[floor_fit.ARM] = router_escalation_attempts(
                floor_arm.settings, registry, None, max_attempts, esc_plan["floor"],
                rt=floor_arm.router)
    arm_stats = {name: ArmStats() for name in esc_params}
    case_index = {case.id: index for index, case in enumerate(cases)}
    output_tokens = expected_output_tokens(settings, None)

    if replay is not None:
        # Before the output directory is touched: every case's eligible set,
        # re-derived by the real gate and `feasible_set` (no call), must be
        # the set of endpoints the recorded run swept (design §3.5).
        for case in cases:
            try:
                post = feasible_set(settings, registry,
                                    _gate_context(pipeline, gate, case),
                                    tenant_id=TENANT_ID)
            except Exception as exc:
                print(f"feasible_bench: gate failed for case {case.id!r}: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                return RunResult(exit_code=1, out_dir=out_dir, metrics={})
            names = sorted(c.name for c in post.eligible)
            if names != replay.eligible(case.id):
                raise ReplayError(
                    f"--from-run {replay.path}: case {case.id!r} is eligible for {names} "
                    f"now but the recorded run swept {replay.eligible(case.id)}; the gate, "
                    "the detector or the config differs from the recorded run's")

    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    for stale in ("metrics.json", "report.md", "run.json", "groups.json", "groups.md",
                  "check.json", "check.md", "efforts.jsonl", "efforts.json",
                  "confidences.jsonl", "escalation_sweep.json", "escalation_sweep.md"):
        (out / stale).unlink(missing_ok=True)

    case_infos: list[CaseInfo] = []
    # B67 item 2: the compiled residency and protection each case ran under
    # (post-gate), for the group report's compiled dimensions.
    compiled: dict[str, dict[str, str]] = {}
    case_summaries: list[dict] = []
    rows: list[MatrixRow] = []
    choices: list[Choice] = []
    sweep_served: list[tuple[str, str]] = []
    effort_lines: list[dict] = []
    # B67 item 5: one line per successful ordinary-sweep row of a live run.
    confidence_lines: list[dict] = []
    pinned_mismatches = 0
    generate_mismatches = 0
    widened = 0
    # B67 item 5 branch 2: what `--escalation-sweep` re-scores, per case.
    sweep_cases: list[dict] = []
    records = live or replay is not None   # a run whose confidences are written

    # B67 item 5: a live run's confidences.jsonl is streamed and flushed row by
    # row like matrix.jsonl, so a run that stops after paid calls keeps both.
    # Unrounded (JSON float repr round-trips): the replay compares a figure
    # with a threshold by a strict `<`, and rounding could flip a decision.
    with open(out / "matrix.jsonl", "w", encoding="utf-8") as matrix_f, \
            open(out / "choices.jsonl", "w", encoding="utf-8") as choices_f, \
            (open(out / "confidences.jsonl", "w", encoding="utf-8") if records
             else contextlib.nullcontext()) as conf_f:
        for index, case in enumerate(cases):
            app_policy = case.policy_view()
            messages = [Message.model_validate(m) for m in case.messages]
            pre = feasible_set(settings, registry, app_policy, tenant_id=TENANT_ID)
            # The detector/rules/effective policy exactly as `Pipeline.run`
            # composes them (`_gate_inputs` is that one composition point), so
            # the post-gate context here is the one each pinned call gets.
            try:
                det, rules, eff = pipeline._gate_inputs(app_policy, PROFILE)
                written = eff   # the policy as written, before the gate's signals
                ctx, reps, eff = gate.evaluate(
                    f"{case.id}:gate", TENANT_ID,
                    ChatRequest(model="auto", messages=messages),
                    app_policy=app_policy, detector=det, rules=rules, eff=eff)
            except Exception as exc:
                print(f"feasible_bench: gate failed for case {case.id!r}: "
                      f"{type(exc).__name__}: {exc}", file=sys.stderr)
                return RunResult(exit_code=1, out_dir=out_dir, metrics={})
            compiled[case.id] = {
                "compiled_placement": str(eff.placement.residency),
                "compiled_protection": protection_label(eff.protection.model_input,
                                                        eff.protection.client_output),
                "placement_raised": any(src.startswith(("rule:", "governance:"))
                                        for src in eff.placement.sources),
                # B67 review minor 1: the pre-gate values the tag is compared
                # with, and whether the deployment ceiling forced protection.
                "written_placement": str(written.placement.residency),
                "written_protection": protection_label(written.protection.model_input,
                                                       written.protection.client_output),
                "protection_ceiling_forced": any(
                    written.protection.sources.get(axis) == "ceiling"
                    and value == "redact"
                    for axis, value in (("model_input", written.protection.model_input),
                                        ("client_output", written.protection.client_output)))}
            post = feasible_set(settings, registry, ctx, tenant_id=TENANT_ID)
            pre_names = sorted(c.name for c in pre.eligible)
            post_names = sorted(c.name for c in post.eligible)
            extra = sorted(set(post_names) - set(pre_names))
            if extra:
                widened += 1  # the gate may only tighten placement

            tokens_seen: int | None = None
            rows_before_case = len(rows)   # rows[:rows_before_case] = cases < index
            conf_table = ConfidenceTable(case.id)
            if replay is not None and post_names != replay.eligible(case.id):
                raise ReplayError(f"--from-run {replay.path}: case {case.id!r}: eligible "
                                  f"set changed during the replay")
            for endpoint in (post_names if replay is None else ()):
                conf: dict | None = {} if live else None
                row, line, served, tokens_after = await _sweep_one(
                    pipeline, backend, case, endpoint, app_policy, index,
                    keep_text=keep_text, confidence_out=conf)
                rows.append(row)
                if conf:   # live, and the row did not error
                    conf_line = {"case_id": case.id, "endpoint": endpoint, **conf}
                    confidence_lines.append(conf_line)
                    conf_f.write(json.dumps(conf_line, sort_keys=True) + "\n")
                    conf_f.flush()
                    conf_table.by_endpoint[endpoint] = (
                        conf["answer_confidence"], conf["answer_confidence_source"])
                matrix_f.write(json.dumps(line, sort_keys=True) + "\n")
                matrix_f.flush()
                if served is not None:
                    sweep_served.append((case.id, served))
                    if served != endpoint:
                        pinned_mismatches += 1
                if row.error is not None and row.error.startswith(GENERATE_COUNT_MISMATCH):
                    generate_mismatches += 1
                if tokens_seen is None and tokens_after is not None:
                    tokens_seen = tokens_after
                for effort in levels_for[endpoint]:
                    e_row, e_line, _e_served, _e_tokens = await _sweep_one(
                        effort_pipeline, effort_backend, case, endpoint, app_policy,
                        index, keep_text=keep_text, effort=effort)
                    effort_rows.append(e_row)
                    effort_lines.append(e_line)
                    if (e_row.error is not None
                            and e_row.error.startswith(GENERATE_COUNT_MISMATCH)):
                        effort_mismatches += 1

            # B67 item 5 branch 2: a replay reads each recorded row in the same
            # (sorted) order the live sweep wrote it, and makes no call.
            recorded = ({line["endpoint"]: line for line in replay.lines.get(case.id, ())}
                        if replay is not None else {})
            for endpoint in (post_names if replay is not None else ()):
                line = {k: v for k, v in recorded[endpoint].items() if k != TEXT_KEY}
                row = matrix_row(line)
                rows.append(row)
                if row.error is None:
                    conf_value, conf_source = replay.confidences[(case.id, endpoint)]
                    conf_line = {"answer_confidence": conf_value,
                                 "answer_confidence_source": conf_source,
                                 "case_id": case.id, "endpoint": endpoint}
                    confidence_lines.append(conf_line)
                    conf_f.write(json.dumps(conf_line, sort_keys=True) + "\n")
                    conf_f.flush()
                    conf_table.by_endpoint[endpoint] = (conf_value, conf_source)
                matrix_f.write(json.dumps(line, sort_keys=True) + "\n")
                matrix_f.flush()
                served = line["served"]
                if served is not None:
                    sweep_served.append((case.id, served))
                    if served != endpoint:
                        pinned_mismatches += 1
                if row.error is not None and row.error.startswith(GENERATE_COUNT_MISMATCH):
                    generate_mismatches += 1
                if tokens_seen is None and row.error is None:
                    # The live sweep read this off the first successful pinned
                    # call's compression record: the same pipeline, stopped at
                    # the gateway.
                    tokens_seen = await _replay_tokens(pipeline, capture, tripwire, backend,
                                                       case, endpoint, app_policy, index)

            # An empty case is not swept, but the REAL pipeline must be seen
            # to refuse it: one unpinned probe. It must raise (fail closed,
            # CLAUDE.md rule 5) with no model call. If it is served instead,
            # the served endpoint is outside the (empty) eligible set -> a
            # violation.
            probe_error: str | None = None
            if not post_names:
                backend.set_case(case, index)
                try:
                    probe = await pipeline.run(
                        f"{case.id}:empty-probe", TENANT_ID,
                        ChatRequest(model="auto", messages=messages),
                        app_policy=app_policy, profile=PROFILE)
                except Exception as exc:
                    probe_error = type(exc).__name__
                else:
                    sweep_served.append((case.id, probe["model"]))
                if tripwire is not None and tripwire.calls:
                    raise ReplayCallError(f"case {case.id!r}: the empty-set probe reached "
                                          "a backend")

            # A replay makes no call: `calls` is the recorded sweep's count.
            calls = (backend.calls.get(case.id, 0) if replay is None
                     else replay.calls[case.id])
            info = CaseInfo(
                case_id=case.id, eligible=tuple(post_names),
                expect_empty=case.expect_empty,
                rejected_ok=(not post_names and probe_error is not None
                             and calls == 0 and len(post.rejected) >= 1),
                tags=dict(case.tags))
            case_infos.append(info)
            case_summaries.append({
                "case_id": case.id, "expect_empty": case.expect_empty,
                "eligible_pre": pre_names, "eligible_post": post_names,
                "post_gate_widened": extra,
                "rejected": sorted([r.name, r.code] for r in post.rejected),
                "rejected_ok": info.rejected_ok, "calls": calls,
                "empty_probe_error": probe_error,
            })

            if tokens_seen is None:  # nothing succeeded: count the model-facing text
                model_text = (reps.text_raw if eff.protection.model_input == "raw"
                              else (reps.text_redacted or reps.text_raw))
                tokens_seen = count_tokens(model_text)
            inp = StrategyInput(case=case, ctx=ctx, eligible=tuple(post.eligible),
                                tokens_after=tokens_seen, output_tokens=output_tokens)
            rows_by_endpoint = {r.endpoint: r for r in rows[rows_before_case:]}

            # E: `failed` reads ONLY this case's matrix rows. An attempt with
            # no row here (outside E(c)) could not have been served: it counts
            # as failed, and the chain's eligibility check flags it.
            def failed(slug: str, rows_here=rows_by_endpoint) -> bool:
                row = rows_here.get(slug)
                return row is None or row.error is not None

            # B67 item 5: with `--escalation`, a router arm's chain is an
            # `EscalationChain` replayed over this case's rows and confidences.
            row_of = rows_by_endpoint.get
            conf_of = conf_table.conf_of
            esc_chains: dict = {}
            chains: dict[str, tuple[str, ...]] = {}
            for name, strategy in static.items():
                if name in esc_static:
                    esc_chains[name] = esc_static[name](inp, row_of, conf_of)
                else:
                    chains[name] = strategy(inp, failed)
            floor_inp = None
            if floor_arm is not None:
                floor_inp = replace(inp, ctx=floor_arm.context(case, ctx))
                floor_modes[case.id] = floor_inp.ctx.quality_floor_mode
                if esc:
                    esc_chains[floor_fit.ARM] = esc_static[floor_fit.ARM](
                        floor_inp, row_of, conf_of)
                else:
                    chains[floor_fit.ARM] = floor_arm(floor_inp, failed)
                floor_statuses[case.id] = floor_arm.status(floor_inp)
            for name, arm in online.items():
                if esc:
                    esc_chains[name] = arm.choose_escalation(
                        inp, row_of, conf_of, esc_params[name], case_index=index)
                else:
                    chains[name] = arm.choose(inp, failed, case_index=index)
            # router_warm_prior: every row of cases < index, read at t_index.
            # Only rows swept BEFORE this case are passed; the store refuses
            # any row of this case or later (LeakageError).
            prior_store = warm_prior_signals(
                settings, rows[:rows_before_case], case_index=case_index,
                scoring_case=index, seconds_per_case=seconds_per_case)
            for name, cfg in warm_prior_names.items():
                if esc:
                    esc_chains[name] = router_escalation_attempts(
                        cfg, registry, prior_store, max_attempts,
                        esc_params[name])(inp, row_of, conf_of)
                else:
                    chains[name] = router_attempts(cfg, registry, prior_store,
                                                   max_attempts)(inp, failed)
            sources = {ep: src for ep, (_c, src) in conf_table.by_endpoint.items()}
            if sweep is not None:
                sweep_cases.append({"index": index, "case": case, "inp": inp,
                                    "rows": rows_by_endpoint, "conf_table": conf_table,
                                    "rows_before": rows_before_case, "sources": sources})
            for name, chain in esc_chains.items():
                chains[name] = chain.attempts
                arm_ctx = floor_inp.ctx if name == floor_fit.ARM else ctx
                arm_stats[name].add(case.id, chain, sources, floor_violations(
                    chain, arm_ctx, inp.eligible, esc_cfg[name].routing.risk_floors,
                    list(settings.routing.tiers)))

            for name in strategy_names:
                attempts = tuple(chains[name])
                chain = esc_chains.get(name)
                if chain is not None:
                    served = chain.served
                    choices.append(Choice(
                        case_id=case.id, strategy=name, endpoint=served,
                        attempts=attempts,
                        hops=tuple((h.endpoint, h.outcome) for h in chain.hops)))
                else:
                    served = _served(attempts, rows_by_endpoint)
                    choices.append(Choice(case_id=case.id, strategy=name,
                                          endpoint=served, attempts=attempts))
                record = _choice_record(case.id, name, attempts, served,
                                        rows_by_endpoint, fixed,
                                        hops=chain.hops if chain is not None else None)
                if name == floor_fit.ARM:
                    record["floor_status"] = floor_statuses[case.id]
                choices_f.write(json.dumps(record, sort_keys=True) + "\n")
            choices_f.flush()

            # Learn AFTER scoring: case `index` is never visible to itself. A
            # chain naming an endpoint with no row on this case is a policy
            # violation (exit 2, scored above); there is no outcome to learn
            # from it, so the arm observes the case as empty.
            for name, arm in online.items():
                chain = chains[name]
                if not all(slug in rows_by_endpoint for slug in chain):
                    chain = ()
                if esc:
                    arm.observe_hops(index, esc_chains[name].hops if chain else (),
                                     rows_by_endpoint)
                else:
                    arm.observe(index, chain, rows_by_endpoint)

    # Fix round 1 (I1): an end-to-end guard on the replays that claim
    # fidelity. With the recorded run's own scoring flags, no candidate and
    # the same routing config, the replay's choices.jsonl must be the
    # recorded one, byte for byte; any difference means the gate, the
    # detector or the token count differs from the recorded run's.
    #
    # Fix round 2 (N1): the guard applies ONLY when nothing but the gate, the
    # detector or the token count can explain a difference -- the same flags,
    # base routing config, scoring code (git_sha) and input-file contents.
    # When any of them differs or was not recorded, it is skipped and the
    # replay says fidelity is unverified; it never refuses for those.
    config_matches = choices_checked = False
    skipped: str | None = None
    current_sha = _git_sha()
    if replay is not None:
        config_matches = (
            replay.run.get("base_routing_policy_version") == settings.routing_policy_version
            and replay.run.get("attempt_cap") == max_attempts)
        skipped = _choices_guard_skip(replay.run, stamp, config_matches, current_sha)
        if skipped is None:
            choices_checked = True
            recorded_choices = Path(replay.path) / "choices.jsonl"
            if (not recorded_choices.is_file()
                    or recorded_choices.read_bytes() != (out / "choices.jsonl").read_bytes()):
                for name in ("choices.jsonl", "matrix.jsonl", "confidences.jsonl"):
                    (out / name).unlink(missing_ok=True)
                raise ReplayError(
                    f"--from-run {replay.path}: the replay's choices.jsonl differs from the "
                    f"recorded one. Compared under the same scoring flags, base routing "
                    f"config {settings.routing_policy_version} with attempt cap "
                    f"{max_attempts}, scoring code git_sha {current_sha} and input-file "
                    f"digests {sorted(k for k, v in stamp['input_hashes'].items() if v)}, "
                    "all equal to the recorded run's; what is left is the gate, the "
                    "detector or the token count, which differ from the recorded run's")

    per_strategy = {n: strategy_metrics(case_infos, rows, choices, n)
                    for n in strategy_names}
    groups = {n: {tag: grouped(case_infos, rows, choices, n, tag) for tag in GROUP_TAGS}
              for n in strategy_names}
    worst = {n: worst_groups(case_infos, rows, choices, n) for n in strategy_names}
    head = headline(per_strategy, router=HEADLINE_ROUTER, reference=HEADLINE_REFERENCE,
                    parity_tol=parity_tol)
    total_violations = violations(case_infos, choices, sweep_served)
    sweep_violations = violations(case_infos, [], sweep_served)
    empty_mismatches = sum(
        1 for c in case_infos
        if c.expect_empty != (not c.eligible) or (not c.eligible and not c.rejected_ok))

    floor_total = sum(st.floor_violations for st in arm_stats.values())
    exit_code = _exit_code(total_violations, per_strategy, empty_mismatches,
                           widened, pinned_mismatches, floor_violations=floor_total)

    metrics = {
        "strategies": per_strategy,
        "groups": groups,
        "worst_groups": worst,
        "headline": {**head, "router": HEADLINE_ROUTER, "reference": HEADLINE_REFERENCE,
                     "parity_tol": parity_tol},
        "policy": {
            "violations_total": total_violations,
            "sweep_violations": sweep_violations,
            "empty_set_mismatches": empty_mismatches,
            "post_gate_widened": widened,
            "pinned_mismatches": pinned_mismatches,
            "sweep_generate_mismatches": generate_mismatches,
        },
        "cases": case_summaries,
        "exit_code": exit_code,
    }
    if esc:   # only then: an unflagged run's `metrics.json` keeps its keys
        metrics["policy"]["floor_violations"] = floor_total
        metrics["escalation"] = {
            "params": {name: params_doc(p) for name, p in esc_params.items()},
            "arms": {name: st.doc() for name, st in arm_stats.items()},
        }
    if floor_arm is not None:
        metrics[floor_fit.ARM] = _floor_section(
            floor_plan, floor_arm, floor_statuses, floor_modes, per_strategy, fixed)
    # Round-trip so `RunResult.metrics` equals what is on disk (tuples ->
    # lists), then write deterministically: sorted keys, no timings/paths.
    metrics = json.loads(_dump(metrics))
    (out / "metrics.json").write_text(_dump(metrics), encoding="utf-8")

    run_stamp = {
        **stamp,
        "finished_at": _now(),
        "base_routing_policy_version": settings.routing_policy_version,
        "registry_version": registry.registry_version(),
        "seed": seed,
        "git_sha": current_sha if replay is not None else _git_sha(),
        "mode": "live" if records else "simulated",
        "keep_text": keep_text,
        "strategies": strategy_names,
        "endpoints": sorted(s.slug for s in specs),
        "n_cases": len(cases),
        "exit_code": exit_code,
        "seconds_per_case": seconds_per_case,
        "attempt_cap": max_attempts,
        "notes": {**ARM_NOTES, "base_routing_policy_version": BASE_RPV_NOTE},
    }
    baseline_doc: dict | None = None
    if baseline is not None:   # only then: an unflagged run's `run.json` keeps its keys
        baseline_cand, overlay_base = baseline
        baseline_doc = {"source": "candidate_overlay", "id": baseline_cand.id,
                        "name": baseline_cand.name, "routing": baseline_cand.routing,
                        "routing_policy_version": overlay_base.routing_policy_version,
                        "note": BASELINE_OVERLAY_NOTE}
        run_stamp["baseline"] = baseline_doc
    if floor_arm is not None:
        run_stamp["notes"][floor_fit.ARM] = FLOOR_ARM_NOTE
    if records:   # B67 item 5: only on a live run or its replay (simulated keeps its keys)
        counts: dict[str, int] = {}
        for line in confidence_lines:
            src = str(line.get("answer_confidence_source"))
            counts[src] = counts.get(src, 0) + 1
        run_stamp["confidence"] = {
            "temperature": (settings.routing.confidence_logprob_temperature
                            if replay is None else replay.temperature),
            "rows": len(confidence_lines), "sources": dict(sorted(counts.items()))}
        # Fix round 1 (I1): what acts before the gateway, so a replay can
        # refuse a different detector or context-optimization config.
        # Fix round 2 (N2): a replay carries the RECORDED stamp forward (equal
        # to now's whenever it exists: it was checked); a replay of an
        # unstamped run writes none, so the next replay is unverified too.
        if replay is None:
            run_stamp["serving"] = serving_stamp(settings)
        elif "serving" in replay.run:
            run_stamp["serving"] = replay.run["serving"]
    if replay is not None:   # only then: a live run's `run.json` keeps its keys
        rec = replay.run
        run_stamp["replay"] = {
            "from_run": replay.path, "model_calls": 0,
            "recorded": {k: rec.get(k) for k in (
                "started_at", "finished_at", "git_sha", "base_routing_policy_version",
                "registry_version", "seed", "attempt_cap", "exit_code")},
            "config_matches_recorded": config_matches,
            "detector_recorded": "serving" in rec,
            "choices_checked": choices_checked,
            **({"choices_check_skipped": skipped} if skipped is not None else {}),
            "note": REPLAY_NOTE}
        run_stamp["seed"] = rec.get("seed", seed)
        run_stamp["notes"]["replay"] = REPLAY_NOTE
        if "serving" not in rec:
            print("feasible_bench: warning: the recorded run predates the detector stamp "
                  "(detector_recorded: false); its detector and context-optimization "
                  "config cannot be checked"
                  + ("; choices.jsonl matched the recorded run's" if choices_checked
                     else "; choices.jsonl could not be checked either"), file=sys.stderr)
        if skipped is not None:
            print(f"feasible_bench: warning: replay fidelity is unverified: the "
                  f"choices.jsonl check was skipped because {skipped}", file=sys.stderr)
        if not run_stamp["replay"]["config_matches_recorded"]:
            print("feasible_bench: warning: the routing config or attempt cap differs "
                  "from the recorded run's; the replay scores the recorded answers under "
                  "the config as loaded now", file=sys.stderr)
    if esc:
        run_stamp["escalation"] = {
            "params": {name: params_doc(p) for name, p in esc_params.items()},
            "note": ESCALATION_NOTE}
        run_stamp["notes"]["escalation"] = ESCALATION_NOTE
    groups_doc: dict | None = None
    check_doc: dict | None = None
    keys = {case.id: case_keys(case.tags, case.app_policy, compiled=compiled.get(case.id))
            for case in cases}
    mismatches = label_mismatches({case.id: case.tags for case in cases}, compiled)
    sweep_doc_: dict | None = None
    if sweep is not None:
        sweep_doc_ = json.loads(_dump(_escalation_sweep(
            sweep, sweep_cases, params=esc_plan["by_variant"][None],
            settings=settings, cfg=baseline_settings, registry=registry,
            max_attempts=max_attempts, seconds_per_case=seconds_per_case,
            case_infos=case_infos, rows=rows, case_index=case_index, keys=keys,
            tier_of={s.slug: s.tier for s in specs}, min_group_size=min_group_size,
            source="replay" if replay is not None else "live")))
        (out / "escalation_sweep.json").write_text(_dump(sweep_doc_), encoding="utf-8")
        (out / "escalation_sweep.md").write_text(render_sweep(sweep_doc_), encoding="utf-8")
        run_stamp["escalation_sweep"] = {
            "thresholds": list(sweep), "floor_violations": sweep_doc_["floor_violations"],
            "note": "descriptive: no verdict, no exit code (rule-8 floor violations "
                    "excepted); see escalation_sweep.md"}
    if candidate is not None:
        arms = (HEADLINE_ROUTER, f"{HEADLINE_ROUTER}:{CANDIDATE_ARM}")
        chains = tuple({c.case_id: c.attempts for c in choices if c.strategy == arm}
                       for arm in arms)
        check_doc = json.loads(_dump(run_check(
            case_scores(case_infos, rows, choices, arms[0]),
            case_scores(case_infos, rows, choices, arms[1]),
            keys, chains, check_plan, arms=arms,
            candidate_doc={"id": candidate.id, "name": candidate.name,
                           "routing": candidate.routing},
            run_exit_code=exit_code, mode=run_stamp["mode"], mismatches=mismatches,
            baseline_doc=baseline_doc,
            escalation_doc=(check_escalation_doc(
                arm_stats[arms[0]], arm_stats[arms[1]], arms,
                (esc_params[arms[0]], esc_params[arms[1]])) if esc else None))))
        check_md = render_check(check_doc)
        if replay is not None and not config_matches:   # fix round 1, M3
            check_doc["replay_config_matches_recorded"] = False
            check_md += ("\n**Replay warning:** the routing config or attempt cap differs "
                         "from the recorded run's (config_matches_recorded: false); this "
                         "verdict scores the recorded answers under the config as loaded "
                         "now.\n")
        (out / "check.json").write_text(_dump(check_doc), encoding="utf-8")
        (out / "check.md").write_text(check_md, encoding="utf-8")
        # The process exit code. `metrics.json`'s `exit_code` stays the bench
        # run's own integrity code (0 or 2), as it always was.
        run_stamp["candidate"] = {"id": candidate.id, "name": candidate.name,
                                  "verdict": check_doc["verdict"]}
        run_stamp["exit_code"] = check_doc["exit_code"]
        exit_code = check_doc["exit_code"]
    if sweep_doc_ is not None and sweep_doc_["floor_violations"] > 0:
        # Rule 8 is a hard failure at every swept threshold too (exit 2).
        run_stamp["exit_code"] = exit_code = 2
    if group_report:
        scores = {n: case_scores(case_infos, rows, choices, n) for n in strategy_names}
        groups_doc = json.loads(_dump(build_group_report(
            scores, keys, min_size=min_group_size, mode=run_stamp["mode"],
            mismatches=mismatches)))
        (out / "groups.json").write_text(_dump(groups_doc), encoding="utf-8")
        (out / "groups.md").write_text(
            render_group_report(groups_doc, detail=HEADLINE_ROUTER), encoding="utf-8")
    if efforts:
        with open(out / "efforts.jsonl", "w", encoding="utf-8") as f:
            for line in effort_lines:
                f.write(json.dumps(line, sort_keys=True) + "\n")
        (out / "efforts.json").write_text(_dump(_effort_doc(
            effort_lines, efforts, mode=run_stamp["mode"],
            generate_mismatches=effort_mismatches,
            endpoints={slug: {"declared": None if dec is None else list(dec),
                              "swept": list(levels_for[slug]),
                              "skipped": [e for e in efforts if e not in levels_for[slug]]}
                       for slug, dec in sorted(declared.items())})), encoding="utf-8")
    (out / "run.json").write_text(_dump(run_stamp), encoding="utf-8")
    (out / "report.md").write_text(_report(metrics, run_stamp), encoding="utf-8")
    return RunResult(exit_code=exit_code, out_dir=str(out), metrics=metrics,
                     groups=groups_doc, check=check_doc, effort_rows=effort_rows)


#: `run.json` `args` keys that do not change what a replay scores: the input
#: paths (their digests are checked), the call-making flags a replay refuses,
#: and the descriptive sweep.
_NON_SCORING_ARGS = frozenset({"suite", "endpoints", "live", "keep_text", "seed",
                               "from_run", "escalation_sweep", "efforts"})


#: The file-valued flags whose CONTENT a replay's choices depend on.
_FILE_FLAGS = ("variants", "baseline_candidate", "floor_bounds")


def _file_digest(path: str | None) -> str | None:
    if path is None:
        return None
    try:
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()
    except OSError:
        return None


def _input_hashes(suite_hash: str, endpoints_hash: str, variants: str | None,
                  baseline_candidate: str | None, floor_bounds: str | None) -> dict:
    """`run.json` `input_hashes` (fix round 2, N1): the content digest of
    every input file the flags name, `None` for a flag not given."""
    return {"suite": suite_hash, "endpoints": endpoints_hash,
            "variants": _file_digest(variants),
            "baseline_candidate": _file_digest(baseline_candidate),
            "floor_bounds": _file_digest(floor_bounds)}


def _choices_guard_skip(recorded: dict, stamp: dict, config_matches: bool,
                        current_sha: str) -> str | None:
    """Why the choices.jsonl guard cannot apply to this replay, or None when
    it does: everything except the gate, the detector and the token count
    must be the recorded run's -- the scoring flags (no candidate), the base
    routing config, a KNOWN and equal git_sha, and every named input file's
    content digest."""
    rec_args, now_args = recorded.get("args", {}), stamp["args"]
    if "candidate" in rec_args or "candidate" in now_args:
        return "a candidate is checked"
    if not _same_scoring_flags(rec_args, now_args):
        pick = lambda a: {k: v for k, v in a.items() if k not in _NON_SCORING_ARGS}  # noqa: E731
        r, n = pick(rec_args), pick(now_args)
        diff = sorted(k for k in set(r) | set(n) if r.get(k) != n.get(k))
        return f"the scoring flags differ from the recorded run's ({', '.join(diff)})"
    if not config_matches:
        return "the base routing config or attempt cap differs from the recorded run's"
    rec_sha = recorded.get("git_sha")
    if not rec_sha or rec_sha == "unknown" or current_sha == "unknown":
        return (f"the scoring code cannot be compared (recorded git_sha {rec_sha!r}, "
                f"now {current_sha!r})")
    if rec_sha.endswith(DIRTY_SUFFIX) or current_sha.endswith(DIRTY_SUFFIX):
        return (f"the scoring code has uncommitted changes (recorded git_sha {rec_sha}, "
                f"now {current_sha}), so the sha does not name the code that ran")
    if rec_sha != current_sha:
        return f"the scoring code differs (recorded git_sha {rec_sha}, now {current_sha})"
    rec_hashes, now_hashes = recorded.get("input_hashes"), stamp["input_hashes"]
    for flag in _FILE_FLAGS:
        if now_hashes.get(flag) is None:
            continue
        if rec_hashes is None or rec_hashes.get(flag) is None:
            return f"the recorded run has no content digest for its {flag} file"
        if rec_hashes[flag] != now_hashes[flag]:
            return f"the {flag} file's content differs from the recorded run's"
    return None


def _same_scoring_flags(recorded: dict, now: dict) -> bool:
    """Whether a replay runs with the recorded run's own scoring flags and
    no candidate (fix round 1, I1's guard condition)."""
    if "candidate" in recorded or "candidate" in now:
        return False
    pick = lambda args: {k: v for k, v in args.items() if k not in _NON_SCORING_ARGS}  # noqa: E731
    return pick(recorded) == pick(now)


def _gate_context(pipeline: Pipeline, gate: Gate, case: Case):
    """The post-gate `ExecutionPolicyContext` of `case`, composed exactly as
    the run loop composes it (`Pipeline._gate_inputs`, then `Gate.evaluate`).
    No call: the gate is local."""
    app_policy = case.policy_view()
    det, rules, eff = pipeline._gate_inputs(app_policy, PROFILE)
    ctx, _reps, _eff = gate.evaluate(
        f"{case.id}:gate", TENANT_ID,
        ChatRequest(model="auto", messages=[Message.model_validate(m) for m in case.messages]),
        app_policy=app_policy, detector=det, rules=rules, eff=eff)
    return ctx


def _replay_pipeline(settings, registry, detector, gate, backend
                     ) -> tuple[Pipeline, CaptureGateway]:
    """`_sweep_pipeline` for a replay (B67 item 5 branch 2): the same
    pipeline, its gateway wrapped in a `CaptureGateway`, its backend the
    tripwire. Returns the pipeline and the capture switch."""
    signals = SignalStore(settings.routing.signals)
    capture = CaptureGateway(Gateway(settings, backend,
                                     Router(settings, registry=registry, signals=signals),
                                     registry, signals=signals))
    co_cfg = settings.serving.context_optimization
    return Pipeline(settings, gate, detector, capture,
                    co_cfg_provider=lambda: co_cfg,
                    ccr=CCRStore(ttl_seconds=co_cfg.ccr.ttl_hours * 3600),
                    registry=registry), capture


async def _replay_tokens(pipeline: Pipeline, capture: CaptureGateway,
                         tripwire: TripwireBackend, backend: _CountingBackend,
                         case: Case, endpoint: str, app_policy, index: int) -> int:
    """The post-compression token count the live sweep's pinned call to
    `endpoint` handed the gateway: the same request through the same
    pipeline, stopped at the gateway (`CaptureGateway`) before any backend.
    A pipeline that never reaches the gateway for a row the recorded run
    served is a `ReplayError`; one that reaches the tripwire is a
    `ReplayCallError`."""
    backend.set_case(case, index)
    request = ChatRequest(model=endpoint,
                          messages=[Message.model_validate(m) for m in case.messages])
    capture.tokens_after = None
    capture.capture = True
    reached: BaseException | None = None
    try:
        await pipeline.run(f"{case.id}:{endpoint}:replay", TENANT_ID, request,
                           app_policy=app_policy, profile=PROFILE)
    except CaptureStop:
        pass
    except Exception as exc:   # noqa: BLE001 -- reported below, by name
        reached = exc
    finally:
        capture.capture = False
    if tripwire.calls:
        raise ReplayCallError(f"case {case.id!r}, endpoint {endpoint!r}: the replayed "
                              "request reached a backend")
    if capture.tokens_after is None:
        why = f" ({type(reached).__name__}: {reached})" if reached is not None else ""
        raise ReplayError(f"case {case.id!r}, endpoint {endpoint!r}: the recorded call "
                          f"succeeded but the replayed request never reached the "
                          f"gateway{why}")
    return int(capture.tokens_after)


#: The `strategy_metrics` / `ArmStats` figures each swept arm reports.
_SWEEP_METRICS = ("pass_rate", "quality_regret", "cost_regret", "mean_chosen_cost",
                  "latency_regret", "exhausted_rate")
_SWEEP_STATS = ("cases", "escalated_cases", "escalated_share", "escalations",
                "repeat_calls", "escalation_skipped", "exhausted_after_paid",
                "floor_violations", "default_confidence_share")


def _escalation_sweep(thresholds: tuple[float, ...], cases: list[dict], *,
                      params: EscalationParams, settings, cfg, registry,
                      max_attempts: int, seconds_per_case: float,
                      case_infos: list[CaseInfo], rows: list[MatrixRow],
                      case_index: dict[str, int], keys: dict[str, dict[str, str]],
                      tier_of: dict[str, str], min_group_size: int, source: str) -> dict:
    """`escalation_sweep.json` (B67 item 5 branch 2, design §3.7). For every
    threshold, the BASELINE router arms (`router_cold`, `router_online`, its
    breaker control, `router_warm_prior`; on `cfg`, at `params` with only the
    threshold changed) are scored again over the run's own rows and
    confidences, exactly as the run loop scores them, each with fresh state.
    No model call. The rule-8 check runs on every hop of every point."""
    tiers = list(settings.routing.tiers)
    eligible: list[Answer] = []
    for d in cases:
        for endpoint, row in d["rows"].items():
            if row.error is None:
                conf, src = d["conf_table"].conf_of(endpoint)
                eligible.append(Answer(params.temperature_map(conf, src), src, row.passed,
                                       tier_of[endpoint], keys[d["case"].id]))
    points: list[dict] = []
    for t in thresholds:
        p = replace(params, threshold=float(t))
        cold = router_escalation_attempts(cfg, registry, SignalStore(settings.routing.signals),
                                          max_attempts, p)
        online = {"router_online": OnlineArm(cfg, registry, max_attempts,
                                             seconds_per_case=seconds_per_case,
                                             max_escalations=p.max_escalations)}
        if cfg.routing.breaker.enabled:
            online["router_online:breaker_off"] = OnlineArm(
                cfg, registry, max_attempts, seconds_per_case=seconds_per_case,
                breaker=False, max_escalations=p.max_escalations)
        names = ["router_cold", *online, "router_warm_prior"]
        stats = {name: ArmStats() for name in names}
        choices: list[Choice] = []
        routed: list[Answer] = []
        for d in cases:
            inp, by_ep, conf_of = d["inp"], d["rows"], d["conf_table"].conf_of
            chains = {"router_cold": cold(inp, by_ep.get, conf_of)}
            for name, arm in online.items():
                chains[name] = arm.choose_escalation(inp, by_ep.get, conf_of, p,
                                                     case_index=d["index"])
            prior = warm_prior_signals(settings, rows[:d["rows_before"]],
                                       case_index=case_index, scoring_case=d["index"],
                                       seconds_per_case=seconds_per_case)
            chains["router_warm_prior"] = router_escalation_attempts(
                cfg, registry, prior, max_attempts, p)(inp, by_ep.get, conf_of)
            case_id = d["case"].id
            for name in names:
                chain = chains[name]
                stats[name].add(case_id, chain, d["sources"], floor_violations(
                    chain, inp.ctx, inp.eligible, cfg.routing.risk_floors, tiers))
                choices.append(Choice(case_id=case_id, strategy=name, endpoint=chain.served,
                                      attempts=chain.attempts,
                                      hops=tuple((h.endpoint, h.outcome) for h in chain.hops)))
            for name, arm in online.items():
                chain = chains[name]
                ok = all(slug in by_ep for slug in chain.attempts)
                arm.observe_hops(d["index"], chain.hops if ok else (), by_ep)
            first = next((h for h in chains["router_online"].hops
                          if h.outcome != "failed" and h.endpoint in by_ep), None)
            if first is not None:
                conf, src = conf_of(first.endpoint)
                routed.append(Answer(p.temperature_map(conf, src), src,
                                     by_ep[first.endpoint].passed, tier_of[first.endpoint],
                                     keys[case_id]))
        arms = {}
        for name in names:
            m = strategy_metrics(case_infos, rows, choices, name)
            doc = stats[name].doc()
            arms[name] = {**{k: m[k] for k in _SWEEP_METRICS},
                          **{k: doc[k] for k in _SWEEP_STATS}}
        points.append({"arms": arms, "routed": routed})
    return sweep_doc(
        thresholds=thresholds, points=points, eligible=eligible,
        params={"max_escalations": params.max_escalations,
                "confidence_logprob_temperature": params.temperature,
                "recorded_temperature": params.run_temperature},
        deployment_threshold=params.threshold, dims=dimensions_of(keys),
        min_group_size=min_group_size, source=source)


def _sweep_pipeline(settings, registry, detector, gate, backend) -> Pipeline:
    """A pipeline for pinned sweep calls, with its OWN signal store: fed by
    those calls, never handed to a strategy (every router arm builds its
    own)."""
    signals = SignalStore(settings.routing.signals)
    gateway = Gateway(settings, backend,
                      Router(settings, registry=registry, signals=signals),
                      registry, signals=signals)
    co_cfg = settings.serving.context_optimization
    return Pipeline(settings, gate, detector, gateway,
                    co_cfg_provider=lambda: co_cfg,
                    ccr=CCRStore(ttl_seconds=co_cfg.ccr.ttl_hours * 3600),
                    registry=registry)


#: `efforts.json`'s note in a simulated run (B81 step 2a).
EFFORT_SIM_NOTE = (
    "Simulated run: the simulated backend has no effort model, so every level gets the "
    "same answer, tokens and cost. This checks the sweep's plumbing only; measure with "
    "--live (lab traffic follows the DevFoundry coordination rule).")
EFFORT_LIVE_NOTE = (
    "Each level was sent as the client's own reasoning_effort, single-shot (escalation 0, "
    "caches off). An endpoint that declares reasoning_efforts was sent only the requested "
    "levels it declares (the rest are listed under `endpoints.<slug>.skipped`); an "
    "endpoint that declares none was sent every requested level, so a level it does not "
    "support answers with an error row.")


def _effort_doc(lines: list[dict], efforts: tuple[str, ...], *, mode: str,
                generate_mismatches: int, endpoints: dict | None = None) -> dict:
    """`efforts.json`: one entry per (endpoint, level) over the graded
    `--efforts` rows. Means are over the rows that did not error.
    `endpoints` maps each slug to its declared levels (None = undeclared),
    the levels swept and the requested levels skipped."""
    by: dict[tuple[str, str], list[dict]] = {}
    for line in lines:
        by.setdefault((line["endpoint"], line["effort"]), []).append(line)
    entries = []
    for (endpoint, effort) in sorted(by, key=lambda k: (k[0], efforts.index(k[1]))):
        rows = by[(endpoint, effort)]
        ok = [r for r in rows if r["error"] is None]

        def mean(key: str, ok=ok) -> float | None:
            values = [r[key] for r in ok if r.get(key) is not None]
            return sum(values) / len(values) if values else None

        entries.append({
            "endpoint": endpoint, "effort": effort, "cases": len(rows),
            "errors": len(rows) - len(ok),
            "pass_rate": (sum(1 for r in ok if r["passed"]) / len(rows)) if rows else None,
            "quality_mean": mean("quality"),
            "completion_tokens_mean": mean("completion_tokens"),
            "cost_mean_usd": mean("cost_usd"),
            "latency_ms_mean": mean("latency_ms"),
        })
    return {"efforts": list(efforts), "mode": mode, "endpoints": endpoints or {},
            "undeclared_note": ("An endpoint with `declared: null` declares no "
                                "reasoning_efforts and was sent every requested level."),
            "note": EFFORT_SIM_NOTE if mode == "simulated" else EFFORT_LIVE_NOTE,
            "generate_mismatches": generate_mismatches,
            "by_endpoint_effort": entries}


async def run_check_seeds(suite_path: str, endpoints_path: str, *, out_dir: str,
                          seeds: list[int], **kwargs) -> RunResult:
    """B67 item 3: the router-version check at every seed in `seeds`.

    Seed `s` is `run_bench(..., out_dir=<out_dir>/seed-<s>, seed=s, **kwargs)`
    -- exactly the single run at that seed, so each seed's files are the
    single run's. `kwargs` must name a `candidate_path`. Then `seeds.json` /
    `seeds.md` in `out_dir` hold the spread of the verdicts
    (`version_check.seed_spread`): disagreeing seeds are `inconclusive`
    (exit 4), never a pass; a hard failure at any seed is exit 2. A load
    error at any seed stops the run with exit 1.

    The returned `check` is the `seeds.json` document."""
    if kwargs.get("candidate_path") is None:
        print("feasible_bench: load error: check seeds need a candidate", file=sys.stderr)
        return RunResult(exit_code=1, out_dir=out_dir, metrics={})
    results: list[tuple[int, dict]] = []
    for seed in seeds:
        result = await run_bench(suite_path, endpoints_path,
                                 out_dir=str(Path(out_dir) / f"seed-{seed}"),
                                 seed=seed, **kwargs)
        if result.exit_code == 1 or result.check is None:
            return RunResult(exit_code=1, out_dir=out_dir, metrics={})
        results.append((seed, result.check))
    doc = json.loads(_dump(seed_spread(results)))
    out = Path(out_dir)
    (out / "seeds.json").write_text(_dump(doc), encoding="utf-8")
    (out / "seeds.md").write_text(render_seed_spread(doc), encoding="utf-8")
    return RunResult(exit_code=doc["exit_code"], out_dir=str(out), metrics={}, check=doc)


# The baselines the `router_floor` section compares against, and the
# metrics it shows for each: quality, coverage and cost together.
FLOOR_BASELINES = ("router_cold", "cheapest", "best_published_quality")
FLOOR_COMPARE_METRICS = ("pass_rate", "quality_regret", "floor_miss_rate",
                         "mean_chosen_cost", "cost_regret", "exhausted_rate")


def _floor_section(plan: dict, arm: "floor_fit.FloorArm",
                   statuses: dict[str, str | None], modes: dict[str, str],
                   per_strategy: dict[str, dict], fixed: str | None) -> dict:
    """`metrics.json`'s `router_floor` section: the arm's setup, how its
    cases' floors fared (`floor_status` counts, `coverage`), and the arm
    beside every baseline. The deltas against `router_cold` are signed
    (`router_floor - router_cold`): a negative pass-rate delta or a positive
    cost delta is a negative result, reported as such."""
    counts: dict[str, int] = {}
    for status in statuses.values():
        key = status if status is not None else "no_choice"
        counts[key] = counts.get(key, 0) + 1
    arms = [floor_fit.ARM, *FLOOR_BASELINES]
    if fixed is not None:
        arms.append(f"fixed:{fixed}")
    floor_m, cold_m = per_strategy[floor_fit.ARM], per_strategy["router_cold"]

    def delta(key: str) -> float | None:
        a, b = floor_m.get(key), cold_m.get(key)
        return None if a is None or b is None else round(a - b, 12)

    mode_counts: dict[str, int] = {}
    for m in modes.values():
        mode_counts[m] = mode_counts.get(m, 0) + 1
    section = {
        "mode": arm.settings.routing.quality_floors.mode,
        # A case's own app policy may set its floor mode (per-app override):
        # what each case actually ran under.
        "effective_mode": dict(sorted(mode_counts.items())),
        "heldout": plan["split"] is not None,
        "workload_floors": dict(sorted(
            arm.settings.routing.quality_floors.workloads.items())),
        "bounds_seed": plan["seed"],
        "n_bounds": len(plan["bounds"]),
        "split": plan["split"],
        "split_seed": plan["split_seed"],
        "n_cases": len(statuses),
        "floor_status": dict(sorted(counts.items())),
        "coverage": (None if (c := floor_fit.coverage(counts)) is None
                     else round(c, 12)),
        "comparison": {a: {k: per_strategy[a].get(k) for k in FLOOR_COMPARE_METRICS}
                       for a in arms},
        "vs_router_cold": {"pass_rate_delta": delta("pass_rate"),
                           "mean_chosen_cost_delta": delta("mean_chosen_cost")},
    }
    if plan["split"] is None:
        section["warning"] = UNSPLIT_WARNING
    return section


def _served(attempts: tuple[str, ...], rows_by_endpoint: dict[str, MatrixRow]
            ) -> str | None:
    """The chain's served endpoint (ruling D): its first attempt whose row on
    this case succeeded, or `None` (exhausted, no choice, or an attempt with
    no row here -- which the eligibility check already flags)."""
    for slug in attempts:
        row = rows_by_endpoint.get(slug)
        if row is None:
            return None
        if row.error is None:
            return slug
    return None


def _choice_record(case_id: str, strategy: str, attempts: tuple[str, ...],
                   served: str | None, rows_by_endpoint: dict[str, MatrixRow],
                   fixed: str | None, hops=None) -> dict:
    """One `choices.jsonl` line: the attempt chain, the served endpoint and
    the chain's outcome (`oracle.attempt_outcome`). Outcome fields are
    `None` when the chain names an endpoint with no row on this case (a
    violation, scored by `strategy_metrics`)."""
    scorable = all(slug in rows_by_endpoint for slug in attempts)
    if hops is not None:   # B67 item 5: an escalation-aware chain
        outcome = (escalation_outcome(
            rows_by_endpoint, tuple((h.endpoint, h.outcome) for h in hops), served)
            if scorable else None)
    else:
        outcome = attempt_outcome(rows_by_endpoint, attempts) if scorable else None
    served_row = rows_by_endpoint.get(served) if served is not None else None
    record = {
        "case_id": case_id, "strategy": strategy, "endpoint": served,
        "attempts": list(attempts),
        "quality": outcome["quality"] if outcome else None,
        "passed": served_row.passed if served_row is not None else (
            False if outcome else None),
        "cost_usd": outcome["cost_usd"] if outcome else None,
        "latency_ms": outcome["latency_ms"] if outcome else None,
        "wasted_attempts": outcome["wasted_attempts"] if outcome else None,
        "exhausted": outcome["exhausted"] if outcome else None,
    }
    if strategy.startswith("fixed:"):
        record["fallback_used"] = not attempts or attempts[0] != fixed
    if hops is not None:   # only then: an unflagged run's lines keep their keys
        record["hops"] = [{"endpoint": h.endpoint, "kind": h.kind, "outcome": h.outcome}
                          for h in hops]
    return record


def _exit_code(total_violations: int, per_strategy: dict[str, dict],
               empty_mismatches: int, widened: int, pinned_mismatches: int,
               floor_violations: int = 0) -> int:
    """`2` on any integrity failure, else `0`: a policy violation (raw count
    or any strategy's rate), an empty-set mismatch, a gate that widened the
    eligible set, or a pinned call served by another endpoint (impossible by
    construction, so any occurrence is an integrity bug)."""
    failed = (
        total_violations > 0
        or any((m["violation_rate"] or 0) > 0 for m in per_strategy.values())
        or empty_mismatches > 0
        or widened > 0
        or pinned_mismatches > 0
        # B67 item 5: a replayed hop below its rule-8 floor (`--escalation`).
        or floor_violations > 0
    )
    return 2 if failed else 0


# --------------------------------------------------------------------------
# report.md
# --------------------------------------------------------------------------

def _fmt(value) -> str:
    """Render a metric for the report: `None` is "n/a", never "None"."""
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.6g}"
    return str(value)


def _report(metrics: dict, run: dict) -> str:
    lines: list[str] = ["# FeasibleRouteBench report", ""]
    lines += ["## Run", ""]
    for key in ("mode", "seed", "seconds_per_case", "attempt_cap", "suite_hash",
                "endpoints_hash", "base_routing_policy_version", "registry_version",
                "git_sha", "n_cases", "started_at", "finished_at"):
        lines.append(f"- **{key}**: {_fmt(run.get(key))}")
    lines.append(f"- **endpoints**: {', '.join(run['endpoints']) or 'n/a'}")
    lines.append(f"- **completion text kept (--keep-text)**: {_fmt(run['keep_text'])}")
    lines.append(f"- **exit code**: {metrics['exit_code']}")
    if "replay" in run:   # B67 item 5 branch 2: only with --from-run
        rec = run["replay"]["recorded"]
        lines.append(f"- **replayed from**: {run['replay']['from_run']} (recorded "
                     f"{_fmt(rec.get('started_at'))}; model calls in this replay: 0; "
                     f"config_matches_recorded: "
                     f"{_fmt(run['replay']['config_matches_recorded'])}; "
                     f"detector_recorded: {_fmt(run['replay']['detector_recorded'])})")
        if not run["replay"]["config_matches_recorded"]:
            lines.append("- **warning**: the routing config or attempt cap differs from "
                         "the recorded run's; the recorded answers were scored under the "
                         "config as loaded now")
    if "escalation_sweep" in run:   # only with --escalation-sweep
        lines.append("- **escalation sweep**: escalation_sweep.md (descriptive, "
                     f"{len(run['escalation_sweep']['thresholds'])} thresholds, none judged; "
                     f"floor_violations {run['escalation_sweep']['floor_violations']})")
        if run["escalation_sweep"]["floor_violations"]:
            lines.append(f"- **process exit code**: {run['exit_code']} (a rule-8 floor "
                         "violation at a swept threshold; the bench's own integrity code "
                         f"above is {metrics['exit_code']})")
    if "baseline" in run:   # B67 item 6: only with a baseline candidate
        b = run["baseline"]
        lines.append(f"- **baseline**: {baseline_label(b)}, routing_policy_version "
                     f"{b['routing_policy_version']}: the baseline router arms did not "
                     "run on the routing config as loaded")
    lines += ["", "## How to read this", ""]
    lines.append("- **B45 (is the availability weight large enough?) is read from "
                 "`router_online:<variant>`** -- never from `router_warm_prior`, "
                 "which is a full-information reference (not an upper bound), "
                 "nor `router_cold`.")
    lines += [f"- {text}" for text in ARM_NOTES.values()]
    lines.append(f"- This run used **seconds_per_case = {_fmt(run['seconds_per_case'])}**; "
                 "the online and warm-prior arms' numbers change with it and with "
                 "the case order.")
    lines.append("")

    head = metrics["headline"]
    lines += ["## Headline", ""]
    if head["comparable"]:
        lines.append(
            f"`{head['router']}` costs {_fmt(head['saving_pct'])}% less than "
            f"`{head['reference']}` at comparable pass rate "
            f"({_fmt(head['router_pass_rate'])} vs {_fmt(head['reference_pass_rate'])}, "
            f"tolerance {_fmt(head['parity_tol'])}).")
    else:
        lines.append(
            f"Not comparable -- no cost claim is made. `{head['router']}` pass rate "
            f"{_fmt(head['router_pass_rate'])} vs `{head['reference']}` "
            f"{_fmt(head['reference_pass_rate'])} (parity tolerance "
            f"{_fmt(head['parity_tol'])}); a claim also needs a defined, non-zero "
            "reference cost.")
    lines.append("")

    cols = ("violation_rate", "pass_rate", "quality_regret", "cost_regret",
            "latency_regret", "floor_miss_rate", "mean_chosen_cost",
            "wasted_attempts", "exhausted_rate")
    lines += ["## Strategies", "",
              "| strategy | " + " | ".join(cols) + " |",
              "|---|" + "---|" * len(cols)]
    for name, m in metrics["strategies"].items():
        lines.append(f"| {name} | " + " | ".join(_fmt(m[c]) for c in cols) + " |")
    lines.append("")

    lines += ["## Worst groups", "", "| strategy | metric | tag | value | metric value |",
              "|---|---|---|---|---|"]
    for name, per_metric in metrics["worst_groups"].items():
        for metric, worst in per_metric.items():
            tag, value, metric_value = worst if worst is not None else (None, None, None)
            lines.append(f"| {name} | {metric} | {_fmt(tag)} | {_fmt(value)} | "
                         f"{_fmt(metric_value)} |")
    lines.append("")

    policy = metrics["policy"]
    lines += ["## Policy", "",
              "`violations_total` counts attempts; `violation_rate` (above) is per case.",
              ""]
    for key in ("violations_total", "sweep_violations", "empty_set_mismatches",
                "post_gate_widened", "pinned_mismatches", "sweep_generate_mismatches"):
        lines.append(f"- **{key}**: {_fmt(policy[key])}")
    lines.append("")

    lines += ["## Empty-set cases", "",
              "| case | expect_empty | eligible | rejected_ok | calls | exclusions |",
              "|---|---|---|---|---|---|"]
    empty_cases = [c for c in metrics["cases"]
                   if c["expect_empty"] or not c["eligible_post"]]
    if not empty_cases:
        lines.append("| n/a | n/a | n/a | n/a | n/a | no expected or actual empty-set case |")
    for c in empty_cases:
        reasons = ", ".join(f"{n} ({code})" for n, code in c["rejected"]) or "n/a"
        lines.append(f"| {c['case_id']} | {_fmt(c['expect_empty'])} | "
                     f"{len(c['eligible_post'])} | {_fmt(c['rejected_ok'])} | "
                     f"{c['calls']} | {reasons} |")
    lines.append("")

    floor = metrics.get(floor_fit.ARM)
    if floor is not None:
        lines += _floor_report(floor)
    if "escalation" in metrics:   # B67 item 5: only with --escalation
        lines += _escalation_report(metrics)

    lines += ["## Deferred metrics", ""]
    lines += [f"- {item}" for item in DEFERRED_METRICS]
    lines.append("")
    return "\n".join(lines)


#: report.md's escalation table columns (B67 item 5).
ESCALATION_COLS = ("escalated_share", "escalations", "repeat_calls", "escalation_skipped",
                   "exhausted_after_paid", "floor_violations", "default_confidence_share")


def _escalation_report(metrics: dict) -> list[str]:
    """report.md's escalation section: each router arm's params and counts."""
    esc = metrics["escalation"]
    lines = ["## Escalation replay", "", ESCALATION_NOTE, "",
             f"- **floor_violations (rule 8, every arm)**: "
             f"{_fmt(metrics['policy']['floor_violations'])}", "",
             "| strategy | threshold | max_escalations | temperature | "
             + " | ".join(ESCALATION_COLS) + " |",
             "|---|---|---|---|" + "---|" * len(ESCALATION_COLS)]
    for name, arm in esc["arms"].items():
        p = esc["params"][name]
        lines.append(
            f"| {name} | {_fmt(p['confidence_escalation_threshold'])} | "
            f"{p['max_escalations']} | {_fmt(p['confidence_logprob_temperature'])} | "
            + " | ".join(_fmt(arm[c]) for c in ESCALATION_COLS) + " |")
    lines.append("")
    return lines


def _floor_report(floor: dict) -> list[str]:
    """report.md's `router_floor` section (only when the arm ran)."""
    split = ("held-out half (split seed " + _fmt(floor["split_seed"]) + ")"
             if floor["split"] else
             "ALL cases -- not a held-out split; the arm may be scored on its "
             "own calibration cases")
    lines = ["## Quality floor arm", ""]
    if floor.get("warning"):
        lines += [f"**Warning:** {floor['warning']}", ""]
    lines += [
             f"- **scored on**: {split}, {floor['n_cases']} case(s)",
             f"- **mode**: {floor['mode']}; **effective mode per case**: "
             + (", ".join(f"{m}={n}" for m, n in floor["effective_mode"].items())
                or "n/a"),
             f"- **workload floors**: "
             + (", ".join(f"{w}={_fmt(v)}" for w, v in floor["workload_floors"].items())
                or "none configured -- every case reports floor status `none`"),
             f"- **bounds**: {floor['n_bounds']} (fitted with seed "
             f"{_fmt(floor['bounds_seed'])})",
             "- **floor status**: " + (", ".join(
                 f"{s}={n}" for s, n in floor["floor_status"].items()) or "n/a"),
             f"- **coverage** (floored cases whose floor was met): "
             f"{_fmt(floor['coverage'])}",
             f"- **vs router_cold**: pass rate "
             f"{_fmt(floor['vs_router_cold']['pass_rate_delta'])}, mean chosen cost "
             f"{_fmt(floor['vs_router_cold']['mean_chosen_cost_delta'])} "
             "(router_floor minus router_cold; a lower pass rate or a higher cost "
             "is a negative result)",
             ""]
    cols = FLOOR_COMPARE_METRICS
    lines += ["| strategy | " + " | ".join(cols) + " |", "|---|" + "---|" * len(cols)]
    for name, row in floor["comparison"].items():
        lines.append(f"| {name} | " + " | ".join(_fmt(row[c]) for c in cols) + " |")
    lines.append("")
    return lines
