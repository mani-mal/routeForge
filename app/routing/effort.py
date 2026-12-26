"""B81 step 2a: router-chosen reasoning effort -- the per-request policy.

Pure: no I/O, no settings mutation, no randomness. `build_context` calls
`resolve_effort_policy` once and puts the answer on the policy context as an
`EffortPolicy`; nothing downstream re-derives it. Same shape as
`app/routing/adaptive.py` (B108), whose mode/rate parsers and ceiling matrix
are reused here, not copied.

**Not a policy axis (CLAUDE.md rule 2a).** Reasoning effort is a cost/quality
preference inside the bounds placement and policy have already set. Nothing
here reads or writes residency, providers, or any protection value.

Effective mode = min(deployment ceiling, app setting), ordered
`off < shadow < enforce`; an app with no setting inherits the ceiling capped at
`shadow` (design §4.1). The level for a request is the app's workload entry,
else the deployment's workload entry, else the deployment `default`; `None`
means the router abstains with `no_entry`. Any unparseable stored per-app value
(mode, sample rate or workload map, including a level outside the CURRENT
`levels` range) denies the app to `off` -- the protective end (rule 5). The
admin API refuses all of them on write, so a deny can only come from a
hand-edited row or a range the operator narrowed later.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from app.models import REASONING_EFFORTS, EffortPolicy
from app.routing.adaptive import (ADAPTIVE_ROUTING_MODES, INHERITED_CAP, _min_mode,
                                  parse_mode, parse_sample_rate)
from app.routing.adaptive import sampled

if TYPE_CHECKING:
    from app.apps.policy import AppPolicyView
    from app.config.schema import PoolCandidate, ReasoningEffortRoutingCfg, Settings
    from app.models import ExecutionPolicyContext

#: Who set the request's `reasoning_effort`.
EFFORT_SOURCES: tuple[str, ...] = ("client", "router", "none")
#: Why the router chose (or abstained). The abstain codes follow design §4.2's
#: precondition order; the rest name where a chosen level came from.
EFFORT_REASONS: tuple[str, ...] = (
    "mode_off", "risk_floor", "cloud_candidate", "undeclared", "no_entry",
    "level_not_declared", "quality_floor", "sample_out",
    "workload_table", "default", "uncapped_clamp", "escalated",
)
#: The randomised comparison arms under `enforce` (design §9.1).
EFFORT_ARMS: tuple[str, ...] = ("treatment", "control")
#: The upper bound when the client set no output cap (D-10).
UNCAPPED_MAX = "medium"

EFFORT_ROUTING_MODES = ADAPTIVE_ROUTING_MODES
#: Salt for the effort arm's hash. B108's adaptive arm hashes the bare
#: request id; without a salt two features at equal rates would treat the
#: SAME requests, and neither comparison would be independent of the other.
EFFORT_ARM_SALT = "effort:"
_LEVEL_RANK = {lvl: i for i, lvl in enumerate(REASONING_EFFORTS)}


def level_rank(level: str) -> int:
    """The index of `level` in `REASONING_EFFORTS` (KeyError if unknown)."""
    return _LEVEL_RANK[level]


def _in_range(level: object, levels: tuple[str, str]) -> bool:
    return (isinstance(level, str) and level in _LEVEL_RANK
            and _LEVEL_RANK[levels[0]] <= _LEVEL_RANK[level] <= _LEVEL_RANK[levels[1]])


def effort_config_errors(cfg: "ReasoningEffortRoutingCfg") -> list[str]:
    """Lint lines for the `routing.yaml` `reasoning_effort_routing` block.
    Checked whatever the mode, as B80 does. When a level is unknown the range
    checks are skipped (they would only restate it)."""
    from app.apps.outcomes import _WORKLOAD_RE  # lazy: avoid import cycle
    errs: list[str] = []
    if cfg.mode not in EFFORT_ROUTING_MODES:
        errs.append(f"REASONING_EFFORT_ROUTING_MODE_UNKNOWN {cfg.mode} "
                    f"(allowed: {', '.join(EFFORT_ROUTING_MODES)})")
    for wl in cfg.workloads:
        if not _WORKLOAD_RE.fullmatch(wl):
            errs.append(f"REASONING_EFFORT_WORKLOAD_INVALID {wl}")

    named = [("levels.min", cfg.levels.min), ("levels.max", cfg.levels.max)]
    if cfg.default is not None:
        named.append(("default", cfg.default))
    named += [(f"workloads.{wl}", lvl) for wl, lvl in cfg.workloads.items()]
    unknown = [(where, lvl) for where, lvl in named if lvl not in _LEVEL_RANK]
    for where, lvl in unknown:
        errs.append(f"REASONING_EFFORT_LEVEL_UNKNOWN {where} {lvl} "
                    f"(allowed: {', '.join(REASONING_EFFORTS)})")
    if unknown:
        return errs

    lo, hi = cfg.levels.min, cfg.levels.max
    if _LEVEL_RANK[lo] > _LEVEL_RANK[hi]:
        errs.append(f"REASONING_EFFORT_RANGE_INVERTED levels.min {lo} > levels.max {hi}")
        return errs
    if cfg.default is not None and not _in_range(cfg.default, (lo, hi)):
        errs.append(f"REASONING_EFFORT_OUT_OF_RANGE default {cfg.default} "
                    f"(levels: {lo}..{hi})")
    for wl, lvl in cfg.workloads.items():
        if not _in_range(lvl, (lo, hi)):
            errs.append(f"REASONING_EFFORT_OUT_OF_RANGE {wl} {lvl} (levels: {lo}..{hi})")
    return errs


def parse_effort_workloads(value, levels: tuple[str, str]
                           ) -> tuple[dict[str, str] | None, bool]:
    """`(workloads, parsed)` for a stored per-app map. None = no override
    (`(None, True)`). A dict whose keys match the workload grammar and whose
    values are levels inside `levels` is itself; anything else is
    `(None, False)` and denies the app."""
    from app.apps.outcomes import _WORKLOAD_RE  # lazy: avoid import cycle
    if value is None:
        return None, True
    if not isinstance(value, dict):
        return None, False
    out: dict[str, str] = {}
    for wl, lvl in value.items():
        if not (isinstance(wl, str) and _WORKLOAD_RE.fullmatch(wl)):
            return None, False
        if not _in_range(lvl, levels):
            return None, False
        out[wl] = lvl
    return out, True


def workload_map(value):
    """A view's sorted `(workload, level)` pairs back as a dict. Anything that
    is not a tuple of pairs (a dict, None, or the marker a non-map stored row
    becomes) is returned unchanged, so `parse_effort_workloads` judges it."""
    if isinstance(value, tuple) and all(isinstance(p, tuple) and len(p) == 2
                                        for p in value):
        return dict(value)
    return value


def effort_app_field_errors(mode, rate, workloads, *,
                            levels: tuple[str, str]) -> list[str]:
    """The write-time check for the three per-app fields, one line per bad
    field, each starting with the field name. The same parsers the request
    path uses, so what is accepted here is exactly what resolves; `levels` is
    the deployment's CURRENT range. An empty map is refused (use `reset`).
    `None` means "not in this write" and is never an error."""
    errs: list[str] = []
    if mode is not None and not parse_mode(mode)[1]:
        errs.append(f"reasoning_effort_routing {mode!r} is not one of "
                    f"{', '.join(EFFORT_ROUTING_MODES)}. Name it in `reset` to inherit.")
    if rate is not None and not parse_sample_rate(rate)[1]:
        errs.append(f"reasoning_effort_sample_rate must be a number >= 0 and <= 1, "
                    f"got {rate!r}. Name it in `reset` to inherit (1.0).")
    if workloads is not None:
        levels_ok = (all(lvl in _LEVEL_RANK for lvl in levels)
                     and _LEVEL_RANK[levels[0]] <= _LEVEL_RANK[levels[1]])
        parsed = (parse_effort_workloads(workloads, levels)[1]
                  if levels_ok and isinstance(workloads, dict) and workloads else False)
        if not parsed:
            errs.append(
                "reasoning_effort_workloads must be a non-empty map of workload "
                "(lowercase a-z 0-9 . _ -, at most 64 chars) to a level in "
                f"{levels[0]}..{levels[1]}, got {workloads!r}. Name it in `reset` "
                "to inherit the deployment's table.")
    return errs


def effort_sampled(request_id: str, rate: float) -> bool:
    """The effort arm's deterministic split: `sampled` over
    `"effort:" + request_id` (`EFFORT_ARM_SALT`). The ONE function every
    effort arm caller uses -- `request_arm`, `choose_effort`,
    `planned_effort`, and through them the simulator's replay -- so live and
    replay assign the same arm, independent of B108's adaptive arm."""
    return sampled(EFFORT_ARM_SALT + request_id, rate)


def _hard_abstain(ctx: "ExecutionPolicyContext") -> bool:
    """Rule 8 / owner decision 3, read off the request alone: high risk (either
    class -- a B122 `risk_min_score` may lower the FLOOR's class, never this)
    or `require_verification`."""
    return (ctx.require_verification or ctx.risk_class == "high"
            or ctx.risk_class_for_floor == "high")


def request_arm(policy: EffortPolicy, ctx: "ExecutionPolicyContext") -> str | None:
    """The request's randomised arm (design §9.1): `treatment`, `control`, or
    None. A property of the REQUEST, not of any hop: computed from what is
    known before any candidate is (the same inputs `planned_effort` reads), so
    a treatment request that fails over to a cloud or undeclared model, fails
    outright, or is served from the semantic cache keeps its arm on its
    outcome row, and treatment's failures never drop out of the A/B.

    Only under `enforce`: shadow sends nothing in either arm, so an arm there
    would compare two identical treatments. None also when the client set a
    level (it always wins, so both arms would be the same), on a hard abstain,
    or when the workload has no level. Each of those is fixed before the arm
    is assigned, so excluding them cannot unbalance the arms. A candidate's
    own abstain (cloud, undeclared, level not declared, a met floor) still
    lands in its arm; the per-hop `reasoning_effort_*` fields say what the hop
    did."""
    if ctx.reasoning_effort is not None or policy.mode != "enforce":
        return None
    if _hard_abstain(ctx) or policy.level is None:
        return None
    return "treatment" if effort_sampled(ctx.request_id, policy.sample_rate) else "control"


def resolve_effort_policy(settings: "Settings", app_policy: "AppPolicyView | None",
                          workload: str | None) -> EffortPolicy:
    """The request's `EffortPolicy` (see module doc)."""
    cfg = settings.routing.reasoning_effort_routing
    levels = (cfg.levels.min, cfg.levels.max)
    levels_ok = (all(lvl in _LEVEL_RANK for lvl in levels)
                 and _LEVEL_RANK[levels[0]] <= _LEVEL_RANK[levels[1]])
    levels_max = cfg.levels.max if levels_ok else EffortPolicy().levels_max

    # 1. The ceiling. Lint names an unknown value at boot; deny anyway.
    ceiling = cfg.mode if cfg.mode in EFFORT_ROUTING_MODES else "off"
    off = EffortPolicy(ceiling=ceiling, mode="off", levels_max=levels_max)
    if not levels_ok:
        return off

    # 2-4. The app's mode, rate and workload map; any unparseable value denies.
    if app_policy is None:
        stored_mode = stored_rate = stored_workloads = None
    else:
        stored_mode = app_policy.reasoning_effort_routing
        stored_rate = app_policy.reasoning_effort_sample_rate
        stored_workloads = workload_map(app_policy.reasoning_effort_workloads)
    app_mode, ok_mode = parse_mode(stored_mode)
    rate, ok_rate = parse_sample_rate(stored_rate)
    app_workloads, ok_wl = parse_effort_workloads(stored_workloads, levels)
    if not (ok_mode and ok_rate and ok_wl):
        return off
    if app_mode is None:
        app_mode = INHERITED_CAP
    mode = _min_mode(ceiling, app_mode)

    level: str | None = None
    source: str | None = None
    if workload is not None and app_workloads and workload in app_workloads:
        level, source = app_workloads[workload], "workload_table"
    elif workload is not None and workload in cfg.workloads:
        level, source = cfg.workloads[workload], "workload_table"
    elif cfg.default is not None:
        level, source = cfg.default, "default"
    # A deployment value outside the range is a lint failure at boot; never
    # carry it into a request.
    if level is not None and not _in_range(level, levels):
        return off

    return EffortPolicy(ceiling=ceiling, mode=mode, level=level, level_source=source,
                        sample_rate=rate, levels_max=levels_max)


@dataclass(frozen=True)
class EffortChoice:
    """What `choose_effort` decided for ONE selected candidate (design §4.2).

    `source` is who set the wire value: `client`, `router`, or `none` (nothing
    is sent). `sent` is the value on the wire, only for `client`/`router`.
    `reason` names why the router chose or abstained (`EFFORT_REASONS`);
    `shadow` the level it would send (shadow mode, both enforce arms);
    `arm` the randomised arm under `enforce`. Every field is a closed enum --
    content-free."""
    source: str
    sent: str | None = None
    reason: str | None = None
    shadow: str | None = None
    arm: str | None = None

    def record(self) -> dict:
        return {"reasoning_effort_sent": self.sent,
                "reasoning_effort_source": self.source,
                "reasoning_effort_reason": self.reason,
                "reasoning_effort_shadow": self.shadow,
                "reasoning_effort_arm": self.arm}


def onprem_openai_path(settings: "Settings", cand: "PoolCandidate") -> bool:
    """Is `cand` an onboarded `onprem` model reached as `openai/<slug>`? The
    same predicate as `LiteLLMBackend._onprem_openai`, evaluated on the
    candidate itself -- the only path a router-chosen level may be sent on."""
    if cand.provider != "onprem":
        return False
    pcfg = settings.serving.providers.get("onprem")
    prefix = pcfg.litellm_prefix if pcfg is not None else None
    litellm_model = cand.litellm_model or f"{prefix}/{cand.name}"
    return litellm_model.startswith("openai/")


def choose_effort(policy: EffortPolicy, ctx: "ExecutionPolicyContext",
                  chosen: "PoolCandidate", min_tier: str | None,
                  floor_record: dict | None, *, onprem_openai: bool,
                  output_capped: bool) -> EffortChoice:
    """The reasoning effort for `chosen`, AFTER model selection. Pure: it reads
    the already-made routing decision and never feeds back into it, so the
    chosen model is the same with effort routing on or off.

    Order (design §4.2; the first failing check names the abstain reason):
    client value (always wins, never changed) -> mode off -> high risk /
    `require_verification` / escalation floor (rule 8: hard abstain) -> cloud
    or non-`openai/` path (owner decision 1) -> candidate declares no efforts
    -> no level for this workload -> round UP to the smallest declared level
    in [target, upper] (never down) -> a met `enforce` B80 floor -> shadow /
    enforce arm."""
    # 1. The client's explicit value always wins, on every path.
    if ctx.reasoning_effort is not None:
        return EffortChoice(source="client", sent=ctx.reasoning_effort)
    # 2. Off. Under an off ceiling there is nothing to explain (§4.1).
    if policy.mode == "off":
        if policy.ceiling == "off":
            return EffortChoice(source="none")
        return EffortChoice(source="none", reason="mode_off")
    # 3. Rule 8 / owner decision 3: never on high-risk, verified or
    #    escalation-floored requests. Both risk classes are read: a B122
    #    `risk_min_score` may lower the FLOOR's class, never this abstain.
    if _hard_abstain(ctx) or min_tier is not None:
        return EffortChoice(source="none", reason="risk_floor")
    # 4. Owner decision 1: never for a cloud candidate.
    if not onprem_openai:
        return EffortChoice(source="none", reason="cloud_candidate")
    # 5. The endpoint must declare what it accepts. `()` is a declaration
    #    ("supports no level") and falls to `level_not_declared` below.
    if chosen.reasoning_efforts is None:
        return EffortChoice(source="none", reason="undeclared")
    # 6. No table entry and no default.
    if policy.level is None:
        return EffortChoice(source="none", reason="no_entry")
    # 7. Clamp, then round UP within [target, upper].
    upper = _upper(policy.levels_max, output_capped)
    target = min(policy.level, upper, key=level_rank)
    reason = ("uncapped_clamp" if level_rank(target) < level_rank(policy.level)
              else policy.level_source)
    declared = sorted((lvl for lvl in chosen.reasoning_efforts
                       if lvl in _LEVEL_RANK
                       and level_rank(target) <= level_rank(lvl) <= level_rank(upper)),
                      key=level_rank)
    if not declared:
        return EffortChoice(source="none", reason="level_not_declared")
    level = declared[0]
    # 8. B80 decided: abstain only when the floor itself CHOSE the model. The
    #    router writes status `met` only on that return; when tier routing
    #    picks (unmet enforce, or any shadow floor) the record says
    #    `unmet_*` / `shadow_*`, and the floor is not the reason.
    if (floor_record is not None and floor_record.get("mode") == "enforce"
            and floor_record.get("status") == "met"):
        return EffortChoice(source="none", reason="quality_floor")
    # 9. Shadow records; enforce splits treatment / control deterministically,
    #    by the same salted hash as the request's arm (`request_arm`).
    if policy.mode == "shadow":
        return EffortChoice(source="none", reason=reason, shadow=level)
    if effort_sampled(ctx.request_id, policy.sample_rate):
        return EffortChoice(source="router", sent=level, reason=reason,
                            shadow=level, arm="treatment")
    return EffortChoice(source="none", reason="sample_out", shadow=level, arm="control")


def attempt_params(params: dict | None, choice: EffortChoice | None) -> dict | None:
    """The backend params for ONE attempt. Only a router-sent level is added;
    a client value is already in `params` and is never touched. Built per
    attempt from that attempt's own `choice`, so a failover from an on-prem
    candidate to a cloud one drops the router's level. With nothing to add,
    `params` itself is returned (the same object), so the off path is
    identical to a deployment without the feature."""
    if choice is None or choice.source != "router":
        return params
    return {**(params or {}), "reasoning_effort": choice.sent}


def _upper(levels_max: str, output_capped: bool) -> str:
    """The highest level the router may send (D-10): `levels.max`, and no
    higher than `medium` when the client set no output cap."""
    return levels_max if output_capped else min(levels_max, UNCAPPED_MAX, key=level_rank)


def planned_effort(policy: EffortPolicy, ctx: "ExecutionPolicyContext", *,
                   output_capped: bool) -> str | None:
    """The level the router PLANS to send, before any candidate is known --
    the semantic-cache lookup key when the client sent none (design §8.1,
    D-14). Set only for a request in the `treatment` arm (`request_arm`:
    `enforce`, no client value, not a hard abstain, a level for the
    workload); clamped by the uncapped rule. Never rounded: rounding up needs
    a candidate, and a request whose served hop sends anything else stores
    nothing (`effort_mismatch`), so the planned key can only ever hold answers
    produced at exactly that level.

    It ignores `min_tier`: the gateway's FIRST select runs with
    `min_tier=None`, which is the select the plan stands for. A caller that
    starts from a pre-set escalation floor must re-check -- `choose_effort`
    abstains (`risk_floor`) under any floor, so such a hop sends nothing and
    stores nothing.

    A met `enforce` quality floor abstains in `choose_effort`, and which model
    the floor picks is not known here, so an app under an enforced floor
    plans nothing: its lookup stays on the absent key, and a router-sent
    answer is then a mismatch and never stored -- conservative, never a leak."""
    if request_arm(policy, ctx) != "treatment" or ctx.quality_floor_mode == "enforce":
        return None
    return min(policy.level, _upper(policy.levels_max, output_capped), key=level_rank)


def escalate_effort(choice: EffortChoice, declared: tuple[str, ...] | None,
                    levels_max: str, *, output_capped: bool) -> EffortChoice | None:
    """Effort-first escalation (design §7, D-11): the next level the SAME
    candidate declared above `choice.sent`, within the upper bound, as a
    router choice with reason `escalated`. None when there is none -- the
    caller then tier-escalates exactly as before. Only a router-sent choice
    escalates; a client value is never changed."""
    if choice.source != "router" or choice.sent not in _LEVEL_RANK or not declared:
        return None
    upper = _upper(levels_max, output_capped)
    above = sorted((lvl for lvl in declared
                    if lvl in _LEVEL_RANK
                    and level_rank(choice.sent) < level_rank(lvl) <= level_rank(upper)),
                   key=level_rank)
    if not above:
        return None
    return EffortChoice("router", sent=above[0], reason="escalated",
                        shadow=choice.shadow, arm=choice.arm)


__all__ = [
    "EFFORT_ARMS", "EFFORT_ARM_SALT", "attempt_params", "EFFORT_REASONS", "EFFORT_SOURCES", "UNCAPPED_MAX",
    "EffortChoice", "choose_effort", "escalate_effort", "onprem_openai_path",
    "effort_sampled", "planned_effort", "request_arm",
    "effort_app_field_errors", "effort_config_errors", "level_rank",
    "parse_effort_workloads", "resolve_effort_policy", "workload_map",
]
