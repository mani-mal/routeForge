"""B67 item 5 (design §3.2, §4 test 1): `_router_escalation_chain` mirrors
the REAL `Gateway.run` hop for hop.

A stub backend serves recorded matrix rows -- an error row raises, a success
returns that row's cost, latency and confidence -- and the real gateway runs
over it. The chain runs over the same rows with the same settings. The test
asserts the identical call sequence, the identical final answer (or the
identical failure) and the identical "escalation skipped". Property-based over
generated matrices: tiers, failures, confidences around the threshold, the
`onprem_only` clamp, `max_escalations` 0..2, failover caps 0..2, a budget that
makes the escalation target unaffordable, and the high-risk floor. It fails
the moment the gateway's rule changes.
"""
from __future__ import annotations

import asyncio
import copy

import pytest
import yaml
from hypothesis import HealthCheck, given, settings as hsettings, strategies as st

from app.apps.policy import AppPolicyView
from app.config.loader import load_settings
from app.errors import NoEligibleCandidate
from app.eval.endpoints import build_registry, harness_settings, load_endpoints
from app.eval.oracle import MatrixRow, escalation_outcome
from app.eval.strategies import (
    EscalationParams,
    OnlineArm,
    StrategyInput,
    _router_escalation_chain,
    remap_confidence,
    router_escalation_attempts,
)
from app.gateway.backends.base import count_tokens
from app.gateway.gateway import Gateway
from app.models import ChatRequest, GenerationResult, Message
from app.policy.detectors import make_detector
from app.policy.feasible import feasible_set
from app.policy.gate import Gate
from app.routing.router import Router, expected_output_tokens
from app.routing.signals import SignalStore

BASE = load_settings()
TIERS = BASE.routing.tiers
PROMPT = "Is the claim approved?"

#: slug -> (provider, tier, price per 1M). f1 is priced so a small per-request
#: budget makes the frontier unaffordable (escalation skipped).
ENDPOINTS = {
    "c1": ("onprem", "cheap", 0.1), "c2": ("onprem", "cheap", 0.2),
    "m1": ("onprem", "mid", 1.0), "m2": ("azure", "mid", 1.5),
    "f1": ("azure", "frontier", 5000.0),
}


def _entry(slug, provider, tier, price):
    return {"slug": slug, "provider": provider, "tier": tier,
            "price": {"input": price, "output": price}, "region": "us",
            "prompt_retention": "none", "accepts_raw_sensitive": True,
            "simulated": {"quality": {"default": 0.9},
                          "latency_ms": {"mean": 100, "jitter": 0}}}


def test_the_loaded_config_does_not_route_effort_first():
    """M6 guard: the chain does not model effort-first escalation (the runner
    refuses it). If config/routing.yaml turned it on in enforce, the
    differential test below would compare different rules without saying why."""
    eff = BASE.routing.reasoning_effort_routing
    assert not (eff.escalate_effort_first and eff.mode == "enforce"), (
        "config/routing.yaml enables effort-first escalation in enforce mode: the "
        "gateway now re-sends to the same candidate first, which "
        "_router_escalation_chain does not mirror")


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    path = tmp_path_factory.mktemp("esc") / "endpoints.yaml"
    path.write_text(yaml.safe_dump({"endpoints": [
        _entry(s, *v) for s, v in ENDPOINTS.items()]}))
    specs, _ = load_endpoints(str(path), live=False, tiers=TIERS)
    settings = harness_settings(BASE, specs)

    async def _reg():
        registry, db = await build_registry(settings, specs)
        await db.dispose()
        return registry

    registry = asyncio.run(_reg())
    gate = Gate(settings, make_detector("regex"), registry=registry)
    ctxs = {}
    for residency in ("any", "onprem_only"):
        ctx, _, _ = gate.evaluate(
            "req", "tenant", ChatRequest(model="auto", messages=[
                Message(role="user", content=PROMPT)]),
            app_policy=AppPolicyView(residency=residency))
        ctxs[residency] = ctx
    return settings, registry, ctxs


class _RowBackend:
    """Serves recorded rows; logs every call as (model, ok)."""

    def __init__(self, rows: dict[str, MatrixRow], conf: dict[str, float]) -> None:
        self.rows, self.conf, self.calls = rows, conf, []

    async def generate(self, model, messages, price, tier, hint, tools=None,
                       tool_choice=None, params=None):
        row = self.rows[model]
        self.calls.append((model, row.error is None))
        if row.error is not None:
            raise RuntimeError(f"recorded error row for {model}")
        return GenerationResult(model=model, text="x", tokens_in=1, tokens_out=1,
                                latency_ms=row.latency_ms, cost_usd=row.cost_usd,
                                confidence=self.conf[model], confidence_source="logprob")


def _settings_for(settings, threshold, max_esc, max_failover):
    s = copy.deepcopy(settings)
    s.routing.confidence_escalation_threshold = threshold
    s.routing.max_escalations = max_esc
    s.routing.max_failover_attempts = max_failover
    return s


def _inp(ctx, eligible):
    return StrategyInput(case=None, ctx=ctx, eligible=tuple(eligible),
                         tokens_after=count_tokens(PROMPT),
                         output_tokens=expected_output_tokens(BASE, None))


def _gateway_run(s, registry, ctx, rows, conf):
    backend = _RowBackend(rows, conf)
    gw = Gateway(s, backend, Router(s, registry=registry,
                                    signals=SignalStore(s.routing.signals)), registry)
    tokens = count_tokens(PROMPT)
    try:
        result, records = asyncio.run(gw.run(
            ctx, [Message(role="user", content=PROMPT)], tokens,
            min(1.0, tokens / 2000), {}))
    except NoEligibleCandidate:
        return backend.calls, None, False, "no_choice"
    except Exception:
        return backend.calls, None, False, "exhausted"
    skipped = any((r.reason or "").startswith("escalation skipped") for r in records)
    return backend.calls, result.model, skipped, "served"


def _chain_run(s, registry, ctx, rows, conf):
    eligible = feasible_set(s, registry, ctx, tenant_id=ctx.tenant_id).eligible
    rt = Router(s, registry=registry, signals=SignalStore(s.routing.signals))
    return _router_escalation_chain(
        rt, _inp(ctx, eligible), rows.get, lambda slug: (conf[slug], "logprob"),
        threshold=s.routing.confidence_escalation_threshold,
        max_escalations=s.routing.max_escalations,
        temperature_map=lambda c, src: c,
        max_failover=s.routing.max_failover_attempts)


THRESHOLD = 0.6
_CONFS = st.sampled_from([0.0, THRESHOLD - 1e-9, THRESHOLD, THRESHOLD + 1e-9, 0.95, 1.0])


@hsettings(max_examples=300, deadline=None,
           suppress_health_check=[HealthCheck.function_scoped_fixture])
@given(errors=st.fixed_dictionaries({s: st.booleans() for s in ENDPOINTS}),
       confs=st.fixed_dictionaries({s: _CONFS for s in ENDPOINTS}),
       residency=st.sampled_from(["any", "onprem_only"]),
       risk=st.sampled_from(["low", "medium", "high"]),
       budget=st.sampled_from([1000.0, 0.01]),
       max_esc=st.integers(0, 2), max_failover=st.integers(0, 2))
def test_chain_matches_gateway_hop_for_hop(world, errors, confs, residency, risk, budget,
                                           max_esc, max_failover):
    settings, registry, ctxs = world
    ctx = ctxs[residency].model_copy(update={"risk_class": risk, "max_cost_usd": budget})
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.001, latency_ms=10.0,
                         error="E" if errors[s] else None)
            for s in ENDPOINTS}
    s = _settings_for(settings, THRESHOLD, max_esc, max_failover)
    calls, served, skipped, status = _gateway_run(s, registry, ctx, rows, confs)
    chain = _chain_run(s, registry, ctx, rows, confs)
    assert [(h.endpoint, h.outcome != "failed") for h in chain.hops] == calls
    assert chain.served == served
    assert chain.escalation_skipped == skipped
    if status == "exhausted":
        assert chain.hops and chain.served is None
    if status == "no_choice":
        assert chain.hops == () and chain.served is None


def test_onprem_clamp_repeats_the_same_endpoint(world):
    """Under onprem_only with no on-prem frontier, an escalation from mid
    clamps back to mid and calls m1 again: a `repeat` hop reusing its row,
    paid twice."""
    settings, registry, ctxs = world
    ctx = ctxs["onprem_only"].model_copy(update={"risk_class": "medium"})
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.002, latency_ms=10.0) for s in ENDPOINTS}
    conf = {s: 0.1 for s in ENDPOINTS}
    s = _settings_for(settings, THRESHOLD, 1, 0)
    calls, served, _, _ = _gateway_run(s, registry, ctx, rows, conf)
    chain = _chain_run(s, registry, ctx, rows, conf)
    assert calls == [("m1", True), ("m1", True)]
    assert [(h.endpoint, h.kind, h.outcome) for h in chain.hops] == [
        ("m1", "first", "superseded"), ("m1", "escalation", "repeat")]
    assert chain.repeat_calls == 1 and chain.served == served == "m1"
    out = escalation_outcome(rows, tuple((h.endpoint, h.outcome) for h in chain.hops),
                             chain.served)
    assert out["cost_usd"] == pytest.approx(0.004) and out["latency_ms"] == 20.0


def test_failover_after_escalation_past_cap_fails_the_case(world):
    settings, registry, ctxs = world
    ctx = ctxs["any"].model_copy(update={"risk_class": "low"})
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.001, latency_ms=10.0,
                         error="E" if s in ("m1", "m2", "f1") else None)
            for s in ENDPOINTS}
    conf = {s: 0.1 for s in ENDPOINTS}
    s = _settings_for(settings, THRESHOLD, 1, 0)
    calls, served, _, status = _gateway_run(s, registry, ctx, rows, conf)
    chain = _chain_run(s, registry, ctx, rows, conf)
    assert status == "exhausted" and served is None
    assert chain.exhausted_after_paid and chain.served is None
    assert [h.outcome for h in chain.hops] == ["superseded", "failed"]
    out = escalation_outcome(rows, tuple((h.endpoint, h.outcome) for h in chain.hops),
                             chain.served)
    assert out["exhausted"] and out["quality"] == 0.0 and out["cost_usd"] == 0.001


def test_min_tier_persists_across_failover(world):
    """A failure after an escalation re-selects at or above the escalation
    floor: never back to cheap (rule 8)."""
    settings, registry, ctxs = world
    ctx = ctxs["any"].model_copy(update={"risk_class": "low"})
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.001, latency_ms=10.0,
                         error="E" if s == "m1" else None) for s in ENDPOINTS}
    conf = {s: 0.1 for s in ENDPOINTS}
    s = _settings_for(settings, THRESHOLD, 1, 2)
    chain = _chain_run(s, registry, ctx, rows, conf)
    tiers = [ENDPOINTS[h.endpoint][1] for h in chain.hops]
    assert tiers[0] == "cheap"
    assert all(t != "cheap" for t in tiers[1:])
    assert all(h.min_tier == "mid" for h in chain.hops[1:])


def test_threshold_zero_or_no_budget_never_escalates(world):
    settings, registry, ctxs = world
    ctx = ctxs["any"]
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.001, latency_ms=10.0) for s in ENDPOINTS}
    conf = {s: 0.0 for s in ENDPOINTS}
    for thr, esc in ((0.0, 2), (0.99, 0)):
        chain = _chain_run(_settings_for(settings, thr, esc, 2), registry, ctx, rows, conf)
        assert len(chain.hops) == 1 and chain.escalations == 0


class TestRemap:
    def test_logprob_remap_matches_recomputation(self):
        import math
        for m in (-0.01, -0.3, -2.0, -9.0):
            t_run, t = 4.0, 2.5
            recorded = math.exp(m / t_run)
            assert remap_confidence(recorded, "logprob", t_run, t) == pytest.approx(
                math.exp(m / t), rel=1e-12)

    def test_default_rows_and_fixed_points(self):
        assert remap_confidence(0.9, "default", 4.0, 1.0) == 0.9
        assert remap_confidence(0.0, "logprob", 4.0, 1.0) == 0.0
        assert remap_confidence(1.0, "logprob", 4.0, 1.0) == 1.0
        p = EscalationParams(0.6, 1, 4.0, 4.0)
        assert p.temperature_map(0.42, "logprob") == 0.42


class TestOnlineArmHops:
    def test_observe_hops_applies_every_paid_hop_in_order(self, world):
        settings, registry, ctxs = world
        ctx = ctxs["onprem_only"].model_copy(update={"risk_class": "medium"})
        eligible = feasible_set(settings, registry, ctx, tenant_id=ctx.tenant_id).eligible
        rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                             cost_usd=0.002, latency_ms=10.0) for s in ENDPOINTS}
        params = EscalationParams(THRESHOLD, 1, 4.0, 4.0)
        arm = OnlineArm(settings, registry, 1, seconds_per_case=30.0, max_escalations=1)
        chain = arm.choose_escalation(_inp(ctx, eligible), rows.get,
                                      lambda s: (0.1, "logprob"), params, case_index=0)
        assert chain.repeat_calls == 1
        arm.observe_hops(0, chain.hops, rows)
        assert [(a.endpoint, a.outcome, a.t) for a in arm.applied] == [
            ("m1", "ok", 0.0), ("m1", "ok", 0.001)]

    def test_observe_hops_refuses_an_unmarked_repeat(self, world):
        from app.eval.strategies import Hop
        settings, registry, _ = world
        rows = {"c1": MatrixRow(case_id="c", endpoint="c1", quality=0.5, passed=True,
                                cost_usd=0.0, latency_ms=1.0)}
        arm = OnlineArm(settings, registry, 2, seconds_per_case=30.0, max_escalations=1)
        hops = (Hop("c1", "first", "superseded", "cheap", None, 0.1),
                Hop("c1", "escalation", "served", "cheap", "mid", 0.1))
        with pytest.raises(ValueError, match="not marked repeat"):
            arm.observe_hops(0, hops, rows)

    def test_observe_hops_bound(self, world):
        from app.eval.strategies import Hop
        settings, registry, _ = world
        rows = {"c1": MatrixRow(case_id="c", endpoint="c1", quality=0.5, passed=True,
                                cost_usd=0.0, latency_ms=1.0)}
        arm = OnlineArm(settings, registry, 1, seconds_per_case=30.0, max_escalations=0)
        hops = (Hop("c1", "first", "superseded", "cheap", None, 0.1),
                Hop("c1", "escalation", "repeat", "cheap", "mid", 0.1))
        with pytest.raises(ValueError, match="exceed"):
            arm.observe_hops(0, hops, rows)


def test_factory_matches_the_chain(world):
    settings, registry, ctxs = world
    ctx = ctxs["any"]
    eligible = feasible_set(settings, registry, ctx, tenant_id=ctx.tenant_id).eligible
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.001, latency_ms=10.0) for s in ENDPOINTS}
    params = EscalationParams(THRESHOLD, 2, 4.0, 4.0)
    strat = router_escalation_attempts(settings, registry,
                                       SignalStore(settings.routing.signals), 3, params)
    chain = strat(_inp(ctx, eligible), rows.get, lambda s: (0.1, "logprob"))
    # cheap -> mid -> frontier, but f1 is over the case's budget: the second
    # escalation finds nothing and the mid answer is kept.
    assert chain.escalations == 2 and chain.escalation_skipped
    assert [ENDPOINTS[h.endpoint][1] for h in chain.hops] == ["cheap", "mid"]
    big = ctx.model_copy(update={"max_cost_usd": 1000.0})
    chain = strat(_inp(big, eligible), rows.get, lambda s: (0.1, "logprob"))
    assert [ENDPOINTS[h.endpoint][1] for h in chain.hops] == ["cheap", "mid", "frontier"]
    assert not chain.escalation_skipped


def test_escalation_skipped_matches_the_gateway(world):
    """The frontier is over the per-request budget: the second escalation
    finds nothing and both sides keep the mid answer."""
    settings, registry, ctxs = world
    ctx = ctxs["any"].model_copy(update={"risk_class": "low", "max_cost_usd": 0.01})
    rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                         cost_usd=0.001, latency_ms=10.0) for s in ENDPOINTS}
    conf = {s: 0.1 for s in ENDPOINTS}
    s = _settings_for(settings, THRESHOLD, 2, 0)
    calls, served, skipped, _ = _gateway_run(s, registry, ctx, rows, conf)
    chain = _chain_run(s, registry, ctx, rows, conf)
    assert skipped and chain.escalation_skipped
    assert [(h.endpoint, True) for h in chain.hops] == calls
    assert chain.served == served and ENDPOINTS[served][1] == "mid"


class TestEscalationScoring:
    """`oracle.case_scores` over an escalation-aware `Choice` (design §3.2)."""

    ROWS = [MatrixRow(case_id="k", endpoint="a", quality=0.2, passed=False,
                      cost_usd=0.001, latency_ms=100.0),
            MatrixRow(case_id="k", endpoint="b", quality=1.0, passed=True,
                      cost_usd=0.01, latency_ms=300.0),
            MatrixRow(case_id="k", endpoint="x", quality=0.0, passed=False,
                      cost_usd=0.0, latency_ms=None, error="E", failure_latency_ms=5.0)]

    def _score(self, hops, served, eligible=("a", "b", "x")):
        from app.eval.oracle import CaseInfo, Choice, case_scores
        info = CaseInfo(case_id="k", eligible=eligible, expect_empty=False,
                        rejected_ok=False, tags={})
        choice = Choice(case_id="k", strategy="s", endpoint=served,
                        attempts=tuple(e for e, _ in hops), hops=hops)
        return case_scores([info], self.ROWS, [choice], "s")[0]

    def test_the_final_answer_scores_and_every_paid_call_costs(self):
        s = self._score((("a", "superseded"), ("x", "failed"), ("b", "served")), "b")
        assert not s.violation and s.passed == 1.0 and s.quality_regret == 0.0
        assert s.chosen_cost == pytest.approx(0.011)
        assert s.wasted_attempts == 1.0 and s.exhausted == 0.0
        # cost regret includes the superseded call's spend
        assert s.cost_regret == pytest.approx(0.001)
        assert s.latency_regret == pytest.approx(105.0)

    def test_a_repeat_pays_again(self):
        s = self._score((("a", "superseded"), ("a", "repeat")), "a")
        assert not s.violation and s.chosen_cost == pytest.approx(0.002)

    def test_exhausted_after_paid_fails_but_was_paid(self):
        s = self._score((("a", "superseded"), ("x", "failed")), None)
        assert not s.violation and s.passed == 0.0 and s.exhausted == 1.0
        assert s.chosen_cost == pytest.approx(0.001)

    def test_skipped_after_a_failed_retry_keeps_the_served_answer(self):
        s = self._score((("a", "served"), ("x", "failed")), "a")
        assert not s.violation and s.quality_regret == pytest.approx(0.8)

    @pytest.mark.parametrize("hops,served,eligible", [
        ((("a", "served"), ("a", "served")), "a", ("a", "b", "x")),   # unmarked repeat
        ((("a", "served"),), "b", ("a", "b", "x")),                   # wrong served
        ((("b", "served"),), "b", ("a", "x")),                        # ineligible hop
        ((("x", "served"),), "x", ("a", "b", "x")),                   # error row "served"
        ((("a", "superseded"),), None, ("a", "b", "x")),              # nothing failed
        ((("a", "served"), ("b", "served")), "b", ("a", "b", "x")),   # earlier not superseded
        ((("a", "served"), ("x", "failed")), None, ("a", "b", "x")),  # exhausted, "served"
        ((("a", "superseded"), ("b", "superseded")), "b", ("a", "b", "x")),  # final superseded
        ((("b", "repeat"),), "b", ("a", "b", "x")),                   # repeat of nothing
    ])
    def test_self_contradicting_records_are_violations(self, hops, served, eligible):
        assert self._score(hops, served, eligible).violation

    def test_every_hop_outside_the_eligible_set_counts(self):
        from app.eval.oracle import CaseInfo, Choice, violations
        info = CaseInfo(case_id="k", eligible=("a",), expect_empty=False,
                        rejected_ok=False, tags={})
        choice = Choice(case_id="k", strategy="s", endpoint="b", attempts=("b", "b"),
                        hops=(("b", "superseded"), ("b", "repeat")))
        assert violations([info], [choice], []) == 2


class TestObserveHopsConsistency:
    def _arm(self, world):
        settings, registry, _ = world
        return OnlineArm(settings, registry, 2, seconds_per_case=30.0, max_escalations=1)

    ROWS = {"c1": MatrixRow(case_id="c", endpoint="c1", quality=0.5, passed=True,
                            cost_usd=0.0, latency_ms=1.0),
            "m1": MatrixRow(case_id="c", endpoint="m1", quality=0.0, passed=False,
                            cost_usd=0.0, latency_ms=None, error="E")}

    def test_a_repeat_of_an_endpoint_not_yet_called_is_refused(self, world):
        from app.eval.strategies import Hop
        with pytest.raises(ValueError, match="not called before"):
            self._arm(world).observe_hops(
                0, (Hop("c1", "first", "repeat", "cheap", None, 0.9),), self.ROWS)

    def test_an_outcome_that_disagrees_with_its_row_is_refused(self, world):
        from app.eval.strategies import Hop
        with pytest.raises(ValueError, match="disagrees"):
            self._arm(world).observe_hops(
                0, (Hop("m1", "first", "served", "mid", None, 0.9),), self.ROWS)
        with pytest.raises(ValueError, match="disagrees"):
            self._arm(world).observe_hops(
                0, (Hop("c1", "first", "failed", "cheap", None),), self.ROWS)


class TestFloorViolationsIndependent:
    """I1: the rule-8 check derives the escalation floor from the hop
    sequence, never from the mirror's recorded `Hop.min_tier`."""

    def _check(self, world, hops, residency="any", risk="low"):
        from app.eval.escalation import floor_violations
        from app.eval.strategies import EscalationChain
        settings, registry, ctxs = world
        ctx = ctxs[residency].model_copy(update={"risk_class": risk})
        eligible = feasible_set(settings, registry, ctx, tenant_id=ctx.tenant_id).eligible
        paid = [h for h in hops if h.outcome != "failed"]
        chain = EscalationChain(tuple(hops), paid[-1].endpoint if paid else None,
                                1, False, False)
        return floor_violations(chain, ctx, eligible, settings.routing.risk_floors,
                                list(TIERS))

    def test_failover_with_min_tier_dropped_onto_cheap_is_a_violation(self, world):
        from app.eval.strategies import Hop
        hops = [Hop("c1", "first", "superseded", "cheap", None, 0.1),
                Hop("m1", "escalation", "failed", "mid", "mid"),
                Hop("c2", "failover", "served", "cheap", None, 0.9)]   # floor dropped
        assert self._check(world, hops) == 1

    def test_an_escalation_hop_recorded_without_min_tier_is_a_violation(self, world):
        from app.eval.strategies import Hop
        hops = [Hop("c1", "first", "superseded", "cheap", None, 0.1),
                Hop("c2", "escalation", "served", "cheap", None, 0.9)]
        assert self._check(world, hops) == 1

    def test_a_recorded_min_tier_is_not_read(self, world):
        """A correct chain whose records claim a frontier floor is not
        flagged: the check never reads them."""
        from app.eval.strategies import Hop
        hops = [Hop("c1", "first", "superseded", "cheap", "frontier", 0.1),
                Hop("m1", "escalation", "served", "mid", "frontier", 0.9)]
        assert self._check(world, hops) == 0

    def test_the_onprem_clamp_repeat_is_not_a_violation(self, world):
        from app.eval.strategies import Hop
        hops = [Hop("m1", "first", "superseded", "mid", None, 0.1),
                Hop("m1", "escalation", "repeat", "mid", "frontier", 0.1)]
        assert self._check(world, hops, residency="onprem_only", risk="medium") == 0

    def test_real_chains_never_violate(self, world):
        from app.eval.escalation import floor_violations
        settings, registry, ctxs = world
        for residency in ("any", "onprem_only"):
            for risk in ("low", "medium", "high"):
                ctx = ctxs[residency].model_copy(update={"risk_class": risk,
                                                         "max_cost_usd": 1000.0})
                rows = {s: MatrixRow(case_id="c", endpoint=s, quality=0.5, passed=True,
                                     cost_usd=0.001, latency_ms=10.0,
                                     error="E" if s == "m1" else None)
                        for s in ENDPOINTS}
                s = _settings_for(settings, THRESHOLD, 2, 2)
                chain = _chain_run(s, registry, ctx, rows, {k: 0.1 for k in ENDPOINTS})
                eligible = feasible_set(s, registry, ctx, tenant_id=ctx.tenant_id).eligible
                assert floor_violations(chain, ctx, eligible, s.routing.risk_floors,
                                        list(TIERS)) == 0, (residency, risk, chain)


def test_cases_changed_compares_the_escalation_path_not_only_its_count():
    """M2: same count, different landing tier -> changed."""
    from app.eval.escalation import ArmStats, check_escalation_doc
    from app.eval.strategies import EscalationChain, Hop
    base, cand = ArmStats(), ArmStats()
    b = EscalationChain((Hop("c1", "first", "superseded", "cheap", None, 0.1),
                         Hop("m1", "escalation", "served", "mid", "mid", 0.9)),
                        "m1", 1, False, False)
    c = EscalationChain((Hop("m1", "first", "superseded", "mid", None, 0.1),
                         Hop("f1", "escalation", "served", "frontier", "frontier", 0.9)),
                        "f1", 1, False, False)
    srcs = {k: "logprob" for k in ENDPOINTS}
    base.add("k", b, srcs, 0)
    cand.add("k", c, srcs, 0)
    p = EscalationParams(0.6, 1, 4.0, 4.0)
    assert check_escalation_doc(base, cand, ("a", "b"), (p, p))["cases_changed"] == 1
    same = ArmStats()
    same.add("k", b, srcs, 0)
    assert check_escalation_doc(base, same, ("a", "b"), (p, p))["cases_changed"] == 0
