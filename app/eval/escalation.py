"""Escalation replay for FeasibleRouteBench (B67 item 5, branch 1).

The sweep already calls every eligible endpoint once per case, so the answer
a confidence escalation would get at the next tier is already a graded,
costed matrix row. What a live sweep adds is each answer's confidence, read
from the `step="router"` trace record the gateway writes (B67 item 1) and
kept in `confidences.jsonl`. With `--escalation` every router arm replays the
gateway's escalation rule over those rows (`strategies._router_escalation_chain`);
no extra call is made.

This module holds what the runner needs around that replay:

- `EscalationParams` for each arm, from the deployment's routing config or a
  candidate's overlay (`params_from_routing`, `candidate_params`), and the
  range checks a candidate's three escalation keys get
  (`candidate.check_candidate_values`);
- the refusal of effort-first escalation (`effort_first_refusal`): its
  same-candidate re-send has no row in the ordinary sweep;
- `ConfidenceTable`: one case's recorded confidences, refusing a missing or
  `none`-sourced figure by name (design §3.10) -- the replay never guesses;
- `floor_violations`: an INDEPENDENT rule-8 check (design §3.9). It
  recomputes each hop's floor from the case's `ExecutionPolicyContext`, the
  arm's `risk_floors` and the bench's own tier order -- not the router's code
  and not the gateway's tier ladder -- so a bug in the mirror is caught
  rather than reproduced. Any count is a hard failure (exit 2).

Content-free throughout: slugs, case ids, enums and numbers. Offline harness
code only -- never imported by the serving path.
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from app.config.schema import PoolCandidate, RoutingCfg, Settings
from app.eval.candidate import ESCALATION_KEYS, check_candidate_values  # noqa: F401
from app.eval.strategies import EscalationChain, EscalationParams
from app.models import ExecutionPolicyContext

#: Recorded confidence sources the replay accepts. `none` (no figure: only
#: the streaming path, which the sweep never uses) is a load error.
REPLAYABLE_SOURCES = ("logprob", "default")


class ConfidenceError(ValueError):
    """A served row the replay must read has no usable recorded confidence."""


def params_from_routing(routing: RoutingCfg, run_temperature: float) -> EscalationParams:
    """The arm's escalation settings from a routing config read BEFORE
    `harness_settings` zeroes `max_escalations` for the sweep."""
    return EscalationParams(
        threshold=float(routing.confidence_escalation_threshold),
        max_escalations=int(routing.max_escalations),
        temperature=float(routing.confidence_logprob_temperature),
        run_temperature=float(run_temperature))


def candidate_params(base: EscalationParams, overlay: Mapping) -> EscalationParams:
    """`base` with whichever of the three keys `overlay` (a candidate's
    `routing` mapping) states laid over it."""
    return EscalationParams(
        threshold=float(overlay.get("confidence_escalation_threshold", base.threshold)),
        max_escalations=int(overlay.get("max_escalations", base.max_escalations)),
        temperature=float(overlay.get("confidence_logprob_temperature",
                                      base.temperature)),
        run_temperature=base.run_temperature)


def effort_first_refusal(settings: Settings, label: str) -> str | None:
    """Why `--escalation` cannot replay `settings`, or None. Effort-first
    escalation (B81) re-sends to the SAME candidate at a higher effort; the
    ordinary sweep has no row for that call (design §3.3)."""
    cfg = settings.routing.reasoning_effort_routing
    if cfg.escalate_effort_first and cfg.mode == "enforce":
        return (f"--escalation cannot replay {label}: "
                "reasoning_effort_routing.escalate_effort_first is on in mode enforce, "
                "and its same-candidate effort re-send has no row in the ordinary sweep")
    return None


@dataclass
class ConfidenceTable:
    """One case's recorded confidences: endpoint -> (confidence, source),
    for the rows that succeeded. `conf_of` is the replay's lookup."""

    case_id: str
    by_endpoint: dict[str, tuple[float | None, str | None]] = field(default_factory=dict)

    def conf_of(self, endpoint: str) -> tuple[float, str]:
        if endpoint not in self.by_endpoint:
            raise ConfidenceError(f"case {self.case_id!r}, endpoint {endpoint!r}: no "
                                  "recorded confidence for a served row")
        conf, source = self.by_endpoint[endpoint]
        if source not in REPLAYABLE_SOURCES or conf is None:
            raise ConfidenceError(
                f"case {self.case_id!r}, endpoint {endpoint!r}: recorded confidence "
                f"{conf!r} with source {source!r}; the replay needs a figure from "
                f"{list(REPLAYABLE_SOURCES)} and never guesses one")
        return float(conf), source


def floor_violations(chain: EscalationChain, ctx: ExecutionPolicyContext,
                     eligible: Iterable[PoolCandidate], risk_floors: Mapping[str, str],
                     tiers: list[str]) -> int:
    """Rule 8, checked independently of the router AND of the mirror (design
    §3.9): the hops of `chain` that went below `max(risk floor, escalation
    floor)` clamped DOWN to the best tier among the case's eligible
    endpoints, or, on an `onprem_only` case, to a provider other than
    `onprem`.

    The escalation floor is derived from the hop sequence itself, never from
    the mirror's own `Hop.min_tier` (a mirror that dropped `min_tier` would
    have recorded the drop too). A paid hop that is followed by any later hop
    was escalated -- after a paid answer the gateway calls again only to
    escalate -- so from the next hop on the floor is at least the tier above
    that hop's tier, carried forward to every later hop, failovers included.
    Tier order and tiers are the bench's own (`tiers`, the canonical cheap ->
    frontier list, and each endpoint's eligible-set tier), never the
    gateway's ladder. A hop whose endpoint is not eligible is not counted
    here: the eligibility check already makes it a violation."""
    order = {t: i for i, t in enumerate(tiers)}
    top = len(tiers) - 1
    by_name = {c.name: c for c in eligible}
    if not by_name:
        return 0
    best = max(order[c.tier] for c in by_name.values())
    risk = order[risk_floors[ctx.risk_class_for_floor]]
    esc_floor: int | None = None
    count = 0
    hops = chain.hops
    for i, hop in enumerate(hops):
        cand = by_name.get(hop.endpoint)
        if cand is None:
            continue
        required = risk if esc_floor is None else max(risk, esc_floor)
        required = min(required, best)
        if order[cand.tier] < required or (ctx.onprem_only and cand.provider != "onprem"):
            count += 1
        if hop.outcome != "failed" and i < len(hops) - 1:
            raised = min(order[cand.tier] + 1, top)
            esc_floor = raised if esc_floor is None else max(esc_floor, raised)
    return count


def escalation_path(chain: EscalationChain) -> tuple:
    """A case's escalation path, for `cases_changed`: the number of
    escalations, whether one was skipped, and the `(kind, tier)` of every hop
    from the first escalation hop on. Two arms that escalate the same number
    of times but land on different tiers have different paths."""
    after = []
    started = False
    for hop in chain.hops:
        started = started or hop.kind == "escalation"
        if started:
            after.append((hop.kind, hop.tier))
    return (chain.escalations, chain.escalation_skipped, tuple(after))


@dataclass
class ArmStats:
    """One router arm's escalation counts over a run (content-free)."""

    cases: int = 0
    escalated_cases: int = 0
    escalations: int = 0
    repeat_calls: int = 0
    escalation_skipped: int = 0
    exhausted_after_paid: int = 0
    floor_violations: int = 0
    reads: dict[str, int] = field(default_factory=dict)        # every hop the rule read
    first_reads: dict[str, int] = field(default_factory=dict)  # the first served hop
    # case -> its escalation path: the escalation count, whether it was
    # skipped, and the tier of every hop after the first paid one.
    per_case: dict[str, tuple] = field(default_factory=dict)

    def add(self, case_id: str, chain: EscalationChain, sources: Mapping[str, str],
            violations: int) -> None:
        self.cases += 1
        self.per_case[case_id] = escalation_path(chain)
        self.escalations += chain.escalations
        self.escalated_cases += 1 if chain.escalations > 0 else 0
        self.repeat_calls += chain.repeat_calls
        self.escalation_skipped += 1 if chain.escalation_skipped else 0
        self.exhausted_after_paid += 1 if chain.exhausted_after_paid else 0
        self.floor_violations += violations
        first = True
        for hop in chain.hops:
            if hop.outcome == "failed":
                continue
            src = sources[hop.endpoint]
            self.reads[src] = self.reads.get(src, 0) + 1
            if first:
                self.first_reads[src] = self.first_reads.get(src, 0) + 1
                first = False

    def doc(self) -> dict:
        n_reads = sum(self.reads.values())
        return {
            "cases": self.cases,
            "escalated_cases": self.escalated_cases,
            "escalated_share": self.escalated_cases / self.cases if self.cases else None,
            "escalations": self.escalations,
            "repeat_calls": self.repeat_calls,
            "escalation_skipped": self.escalation_skipped,
            "exhausted_after_paid": self.exhausted_after_paid,
            "floor_violations": self.floor_violations,
            "confidence_reads": dict(sorted(self.reads.items())),
            "default_confidence_share": (self.reads.get("default", 0) / n_reads
                                         if n_reads else None),
        }


def params_doc(params: EscalationParams) -> dict:
    return {"confidence_escalation_threshold": params.threshold,
            "max_escalations": params.max_escalations,
            "confidence_logprob_temperature": params.temperature,
            "recorded_temperature": params.run_temperature}


def check_escalation_doc(base: ArmStats, cand: ArmStats, arms: tuple[str, str],
                         params: tuple[EscalationParams, EscalationParams]) -> dict:
    """`check.json`'s `escalation` block (design §3.8): descriptive lines
    beside the verdict, neither judged nor counted, plus the candidate's
    floor violations (a hard failure)."""
    ids = sorted(set(base.per_case) | set(cand.per_case))
    changed = sum(1 for i in ids if base.per_case.get(i) != cand.per_case.get(i))
    first = {**{k: 0 for k in REPLAYABLE_SOURCES}}
    for stats in (base, cand):
        for src, n in stats.first_reads.items():
            first[src] = first.get(src, 0) + n
    constant = sum(first.values()) > 0 and first.get("logprob", 0) == 0
    return {
        "arms": {"baseline": arms[0], "candidate": arms[1]},
        "params": {"baseline": params_doc(params[0]), "candidate": params_doc(params[1])},
        "cases_changed": changed,
        "baseline": base.doc(),
        "candidate": cand.doc(),
        "constant_confidence": constant,
    }
