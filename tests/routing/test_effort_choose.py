"""B81 step 2a Task 3: `choose_effort` -- the level the router sends, chosen
AFTER model selection, on every `Router.select`.

Pure: candidates and contexts are built by hand. The precondition order and
reason codes are design §4.2's. Route invariance (design §10.7): the chosen
model, its scoring record, the rejected set and the tier target are identical
with effort routing off and on.
"""
from __future__ import annotations

import itertools

import pytest

from app.config.schema import PoolCandidate
from app.gateway.backends.litellm_backend import LiteLLMBackend
from app.models import EffortPolicy, ExecutionPolicyContext
from app.routing.effort import EffortChoice, choose_effort, onprem_openai_path
from app.routing.router import Router
from tests.test_router import REG, S

_BASE = ExecutionPolicyContext(
    request_id="req-1", tenant_id="t", sensitivity="internal", onprem_only=False,
    allowed_providers=frozenset({"onprem"}), allowed_models=frozenset({"m"}),
    max_cost_usd=0.05, max_latency_ms=15000, risk_class="low",
    require_verification=False, detected_entities=(), redaction_map_id=None)

_DECLARED = PoolCandidate(name="m", provider="onprem", tier="cheap",
                          reasoning_efforts=("low", "medium", "high"))


def _pol(mode="enforce", level="low", source="workload_table", rate=1.0,
         ceiling=None, levels_max="high"):
    return EffortPolicy(ceiling=ceiling or mode, mode=mode, level=level,
                        level_source=source, sample_rate=rate, levels_max=levels_max)


def _ctx(**upd):
    return _BASE.model_copy(update=upd)


def _choose(policy, ctx=None, cand=_DECLARED, min_tier=None, floor=None, *,
            onprem_openai=True, output_capped=True):
    return choose_effort(policy, ctx or _ctx(), cand, min_tier, floor,
                         onprem_openai=onprem_openai, output_capped=output_capped)


# --- abstentions, one per code (design §10.4) --------------------------------

def test_client_value_wins():
    ch = _choose(_pol(), _ctx(reasoning_effort="high"))
    assert ch == EffortChoice(source="client", sent="high")


def test_ceiling_off_records_source_only():
    ch = _choose(EffortPolicy())
    assert ch == EffortChoice(source="none")
    assert ch.reason is None


def test_app_off_under_shadow_ceiling_is_mode_off():
    ch = _choose(_pol(mode="off", ceiling="shadow"))
    assert ch == EffortChoice(source="none", reason="mode_off")


def test_high_risk_abstains():
    ch = _choose(_pol(), _ctx(risk_class="high"))
    assert ch == EffortChoice(source="none", reason="risk_floor")


def test_floor_risk_class_lowered_still_abstains():
    # Owner decision 3: a high-risk request never gets a router-chosen effort,
    # whatever B122's `risk_min_score` did to the floor's risk class.
    ch = _choose(_pol(), _ctx(risk_class="high", floor_risk_class="low"))
    assert ch == EffortChoice(source="none", reason="risk_floor")


def test_floor_risk_class_raised_abstains():
    ch = _choose(_pol(), _ctx(risk_class="low", floor_risk_class="high"))
    assert ch == EffortChoice(source="none", reason="risk_floor")


def test_require_verification_abstains():
    ch = _choose(_pol(), _ctx(require_verification=True))
    assert ch == EffortChoice(source="none", reason="risk_floor")


def test_min_tier_abstains():
    ch = _choose(_pol(), min_tier="mid")
    assert ch == EffortChoice(source="none", reason="risk_floor")


def test_cloud_abstains():
    cloud = PoolCandidate(name="c", provider="azure", tier="mid",
                          reasoning_efforts=("low", "medium"))
    ch = _choose(_pol(), cand=cloud, onprem_openai=False)
    assert ch == EffortChoice(source="none", reason="cloud_candidate")


def test_undeclared_abstains():
    cand = PoolCandidate(name="m", provider="onprem", tier="cheap")
    ch = _choose(_pol(), cand=cand)
    assert ch == EffortChoice(source="none", reason="undeclared")


def test_empty_declaration_is_level_not_declared():
    # `()` is a declaration ("supports no level"), not the absence of one.
    cand = PoolCandidate(name="m", provider="onprem", tier="cheap",
                         reasoning_efforts=())
    ch = _choose(_pol(), cand=cand)
    assert ch == EffortChoice(source="none", reason="level_not_declared")


def test_no_entry():
    ch = _choose(_pol(level=None, source=None))
    assert ch == EffortChoice(source="none", reason="no_entry")


def test_rounds_up_never_down():
    up = PoolCandidate(name="m", provider="onprem", tier="cheap",
                       reasoning_efforts=("medium", "high"))
    ch = _choose(_pol(level="low"), cand=up)
    assert ch.source == "router" and ch.sent == "medium"
    assert ch.reason == "workload_table"

    down = PoolCandidate(name="m", provider="onprem", tier="cheap",
                         reasoning_efforts=("low",))
    ch = _choose(_pol(level="medium"), cand=down)
    assert ch == EffortChoice(source="none", reason="level_not_declared")


def test_round_up_respects_levels_max():
    # Declared only above the upper bound: never sent.
    cand = PoolCandidate(name="m", provider="onprem", tier="cheap",
                         reasoning_efforts=("xhigh",))
    ch = _choose(_pol(level="high"), cand=cand)
    assert ch == EffortChoice(source="none", reason="level_not_declared")


def test_quality_floor_met_abstains():
    met = {"mode": "enforce", "status": "met"}
    assert _choose(_pol(), floor=met) == EffortChoice(source="none",
                                                      reason="quality_floor")
    # A shadow floor never abstains, nor does an unmet enforce floor.
    assert _choose(_pol(), floor={"mode": "shadow", "status": "met"}).source == "router"
    assert _choose(_pol(), floor={"mode": "enforce",
                                  "status": "unmet_no_qualifier"}).source == "router"


def test_shadow_records_without_sending():
    ch = _choose(_pol(mode="shadow"))
    assert ch == EffortChoice(source="none", reason="workload_table", shadow="low")


def test_enforce_treatment():
    ch = _choose(_pol(source="default"))
    assert ch == EffortChoice(source="router", sent="low", reason="default",
                              shadow="low", arm="treatment")


def test_sample_out_records_shadow():
    ch = _choose(_pol(rate=0.0))
    assert ch.arm == "control"
    assert ch.shadow == "low"
    assert ch.sent is None
    assert ch.source == "none" and ch.reason == "sample_out"


def test_uncapped_clamp():
    ch = _choose(_pol(level="high"), output_capped=False)
    assert ch.sent == "medium" and ch.reason == "uncapped_clamp"

    only_high = PoolCandidate(name="m", provider="onprem", tier="cheap",
                              reasoning_efforts=("high",))
    ch = _choose(_pol(level="high"), cand=only_high, output_capped=False)
    assert ch == EffortChoice(source="none", reason="level_not_declared")


def test_uncapped_below_clamp_keeps_source():
    ch = _choose(_pol(level="low"), output_capped=False)
    assert ch.sent == "low" and ch.reason == "workload_table"


def test_capped_does_not_clamp():
    ch = _choose(_pol(level="high"), output_capped=True)
    assert ch.sent == "high" and ch.reason == "workload_table"


def test_record_keys():
    rec = EffortChoice(source="router", sent="low", reason="default",
                       shadow="low", arm="treatment").record()
    assert rec == {"reasoning_effort_sent": "low", "reasoning_effort_source": "router",
                   "reasoning_effort_reason": "default",
                   "reasoning_effort_shadow": "low", "reasoning_effort_arm": "treatment"}


# --- rule 8 property (design §10.5) ------------------------------------------

def test_rule8_property():
    for risk, floor_risk, onprem, verify, level, mode in itertools.product(
            ("low", "medium", "high"), (None, "low", "high"), (True, False),
            (True, False), ("low", "medium", "high"), ("shadow", "enforce")):
        ctx = _ctx(risk_class=risk, floor_risk_class=floor_risk,
                   onprem_only=onprem, require_verification=verify)
        for capped in (True, False):
            ch = _choose(_pol(mode=mode, level=level), ctx, output_capped=capped)
            if risk == "high" or floor_risk == "high" or verify:
                assert ch.source != "router"
                assert ch.sent is None and ch.reason == "risk_floor"
            else:
                assert ch.reason != "risk_floor"


def test_arm_is_deterministic():
    pol = _pol(rate=0.5)
    ctx = _ctx(request_id="stable-id")
    arms = {_choose(pol, ctx).arm for _ in range(100)}
    assert len(arms) == 1


# --- the backend predicate ---------------------------------------------------

def test_predicate_matches_backend():
    backend = LiteLLMBackend(S, registry=REG)
    pool = {c.name: c for c in REG.effective_pool()}
    onprem_slug = next(n for n, c in pool.items() if c.provider == "onprem")
    for name in (onprem_slug, "azure-gpt-mid", "bedrock-frontier"):
        cand = pool[name]
        litellm_model, _ = backend._map(name)
        assert onprem_openai_path(S, cand) == backend._onprem_openai(name, litellm_model)
    assert onprem_openai_path(S, pool[onprem_slug]) is True
    assert onprem_openai_path(S, pool["azure-gpt-mid"]) is False


def test_predicate_litellm_model_override():
    other = PoolCandidate(name="x", provider="onprem", tier="cheap",
                          litellm_model="hosted_vllm/x")
    assert onprem_openai_path(S, other) is False


# --- Router.select wiring and route invariance (design §10.7) -----------------

def _router_ctx(providers, *, risk="low", onprem=False, request_id="r", policy=None):
    providers = frozenset(providers)
    return ExecutionPolicyContext(
        request_id=request_id, tenant_id="t", sensitivity="public",
        onprem_only=onprem, allowed_providers=providers,
        allowed_models=frozenset(c.name for c in REG.effective_pool()
                                 if c.provider in providers),
        max_cost_usd=0.05, max_latency_ms=15000, risk_class=risk,
        require_verification=False, detected_entities=(), redaction_map_id=None,
        effort_policy=policy or EffortPolicy())


def _declaring_registry():
    """REG's pool with every on-prem candidate declaring efforts, so the
    enforce side of the invariance check really sends a level."""
    class _Reg:
        def __init__(self, real):
            self._real = real

        def effective_pool(self):
            return [c.model_copy(update={"reasoning_efforts": ("low", "medium", "high")})
                    if c.provider == "onprem" else c
                    for c in self._real.effective_pool()]

        def __getattr__(self, name):
            return getattr(self._real, name)
    return _Reg(REG)


_CASES = [
    dict(providers={"onprem", "azure", "bedrock"}, complexity=0.1),
    dict(providers={"onprem", "azure", "bedrock"}, complexity=0.9),
    dict(providers={"onprem"}, onprem=True, complexity=0.1),
    dict(providers={"onprem"}, onprem=True, complexity=0.5, min_tier="mid"),
    dict(providers={"onprem", "azure", "bedrock"}, risk="high", complexity=0.1),
    dict(providers={"azure"}, complexity=0.1),
    dict(providers={"onprem", "azure", "bedrock"}, complexity=0.1,
         exclude=frozenset({"local-8b"})),
]


@pytest.mark.parametrize("reg_kind", ["seeded", "declaring"])
@pytest.mark.parametrize("case", _CASES)
def test_route_invariance(case, reg_kind):
    reg = REG if reg_kind == "seeded" else _declaring_registry()
    router = Router(S, registry=reg)
    case = dict(case)
    complexity = case.pop("complexity")
    min_tier = case.pop("min_tier", None)
    exclude = case.pop("exclude", frozenset())
    on = EffortPolicy(ceiling="enforce", mode="enforce", level="low",
                      level_source="default", sample_rate=1.0)
    out = []
    for policy in (EffortPolicy(), on):
        ctx = _router_ctx(policy=policy, **case)
        for capped in (False, True):
            d = router.select(ctx, tokens_after=20, complexity=complexity,
                              min_tier=min_tier, exclude=exclude, output_capped=capped)
            assert d.effort is not None
            out.append((d.chosen.name, d.scoring_record(),
                        [r.model_dump() for r in d.rejected], d.tier_target,
                        d.reason, d.est_cost_usd, d.effort))
    base = out[0][:-1]
    for o in out[1:]:
        assert o[:-1] == base
    # Off: source only. On, declaring, low-risk on-prem, no escalation: sent.
    assert out[0][-1] == EffortChoice(source="none")
    chosen = next(c for c in reg.effective_pool() if c.name == base[0])
    if (reg_kind == "declaring" and chosen.provider == "onprem"
            and case.get("risk", "low") != "high" and min_tier is None):
        assert out[-1][-1].source == "router" and out[-1][-1].sent == "low"
    else:
        assert out[-1][-1].source == "none"


def test_select_default_output_capped_is_conservative():
    router = Router(S, registry=_declaring_registry())
    on = EffortPolicy(ceiling="enforce", mode="enforce", level="high",
                      level_source="default")
    d = router.select(_router_ctx({"onprem"}, onprem=True, policy=on),
                      tokens_after=20, complexity=0.1)
    assert d.effort.sent == "medium" and d.effort.reason == "uncapped_clamp"


def test_select_client_value_untouched():
    router = Router(S, registry=_declaring_registry())
    on = EffortPolicy(ceiling="enforce", mode="enforce", level="low",
                      level_source="default")
    ctx = _router_ctx({"onprem"}, onprem=True, policy=on).model_copy(
        update={"reasoning_effort": "high"})
    d = router.select(ctx, tokens_after=20, complexity=0.1)
    assert d.effort == EffortChoice(source="client", sent="high")


# --- B80 floor: abstain only when the floor CHOSE the model -------------------

def _floor_router(lowers):
    from app.routing.quality import QualityResolver
    from tests.routing.test_floor_select import _Lowers
    reg = _declaring_registry()
    q = _Lowers(QualityResolver(S, registry=reg), lowers)
    return Router(S, registry=reg, quality_resolver=q)


def _floor_ctx(mode):
    on = EffortPolicy(ceiling="enforce", mode="enforce", level="low",
                      level_source="default")
    return _router_ctx({"onprem"}, onprem=True, policy=on).model_copy(
        update={"workload": "claims", "quality_floor": 0.8, "quality_floor_mode": mode})


def test_floor_chose_abstains():
    d = _floor_router({"local-8b": 0.9, "local-32b": 0.9}).select(
        _floor_ctx("enforce"), tokens_after=20, complexity=0.1, output_capped=True)
    assert d.quality_floor["status"] == "met"
    assert d.effort == EffortChoice(source="none", reason="quality_floor")


def test_floor_unmet_tier_routing_chose_sends():
    # Nothing qualifies: the floor falls through and TIER ROUTING picks, so
    # the floor is not the reason to abstain.
    d = _floor_router({}).select(
        _floor_ctx("enforce"), tokens_after=20, complexity=0.1, output_capped=True)
    assert d.quality_floor["status"] != "met"
    assert d.effort.source == "router" and d.effort.sent == "low"


def test_shadow_floor_met_tier_routing_chose_sends():
    d = _floor_router({"local-8b": 0.9, "local-32b": 0.9}).select(
        _floor_ctx("shadow"), tokens_after=20, complexity=0.1, output_capped=True)
    assert d.quality_floor["status"] == "shadow_met"
    assert d.effort.source == "router" and d.effort.sent == "low"
