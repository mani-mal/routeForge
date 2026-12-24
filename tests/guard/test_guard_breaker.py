"""B132: the content guard's own circuit breaker.

A dead guard endpoint (classifier or judge) stops being called after
`content_guard_breaker.failure_threshold` consecutive failed layer evaluations;
while open, the layer is an `error` with `circuit_open` and no call is made --
still fail closed (`enforce` -> ContentGuardUnavailable, `monitor` -> verdict
`error`, never `allow`). Recovery is the step-7 breaker's half-open trial.
Time is injected through ContentGuard's clock; nothing sleeps."""
from __future__ import annotations

import asyncio

import httpx
import pytest

from app.config.schema import BreakerCfg
from app.errors import ContentGuardUnavailable
from app.gateway.breaker import CircuitBreaker
from app.models import Message
from app.obs import metrics
from app.policy.guard.config import parse_guard_config
from app.policy.guard.guard import ContentGuard
from tests.guard.test_orchestrator import REG, S, FakeBackend, _ctx, _msgs

ALLOW_J = '{"verdict":"allow","category":"none"}'


class Clock:
    def __init__(self, t: float = 1000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _settings(**breaker):
    serving = S.serving.model_copy(update={
        "content_guard_breaker": BreakerCfg(**breaker) if breaker else BreakerCfg()})
    return S.model_copy(update={"serving": serving})


def _guard(backend, clock=None, **breaker):
    return ContentGuard(_settings(**breaker), REG, backend, clock=clock or Clock())


def _ccfg(mode="enforce", classifier="lg"):
    return parse_guard_config({"mode": mode, "classifier": {"model": classifier}})


def _jcfg(mode="enforce"):
    return parse_guard_config({"mode": mode, "judge": {
        "model": "judge-m", "policy": "No weapons.", "categories": ["weapons"]}})


def _ocfg(mode="enforce"):
    return parse_guard_config({"mode": mode, "check_output": True,
                               "classifier": {"model": "lg"}})


def _eval(guard, cfg):
    """One evaluation; returns the record, or the ContentGuardUnavailable record."""
    try:
        return asyncio.run(guard.evaluate(cfg, _ctx(), _msgs(), detector=None))
    except ContentGuardUnavailable as exc:
        return exc.record


def _eval_out(guard, cfg):
    try:
        return asyncio.run(guard.evaluate_output(
            cfg, _ctx(), context="what is up?",
            answer=Message(role="assistant", content="fine answer"), detector=None))
    except ContentGuardUnavailable as exc:
        return exc.record


def _layer(rec, layer="classifier"):
    return next(l for l in rec.layers if l.layer == layer)


def _down():
    return FakeBackend(exc=httpx.ConnectError("refused"))


# ---- 1. opens after the threshold; no call while open ---------------------

def test_three_errors_open_circuit_and_fourth_makes_no_call():
    be = _down()
    g = _guard(be)
    cfg = _ccfg()
    for _ in range(3):
        assert _layer(_eval(g, cfg)).error == "http_error"
    assert len(be.calls) == 3
    rec = _eval(g, cfg)
    lay = _layer(rec)
    assert lay.outcome == "error" and lay.error == "circuit_open"
    assert lay.cost_usd == 0.0 and lay.model == "lg"
    assert len(be.calls) == 3                     # no call while open
    assert g.breaker_state("lg").state == "open"


def test_timeout_counts_as_failure():
    be = FakeBackend(exc=httpx.ReadTimeout("slow"))
    g = _guard(be)
    for _ in range(3):
        assert _layer(_eval(g, _ccfg())).error == "timeout"
    assert _layer(_eval(g, _ccfg())).error == "circuit_open"


def test_unparseable_answer_counts_as_failure():
    be = FakeBackend(answers={"lg": "???"})
    g = _guard(be)
    for _ in range(3):
        lay = _layer(_eval(g, _ccfg()))
        assert lay.outcome == "error" and lay.error != "circuit_open"
    assert _layer(_eval(g, _ccfg())).error == "circuit_open"


# ---- 2. fail closed: enforce raises, monitor records error ----------------

def test_open_circuit_in_enforce_raises_unavailable():
    g = _guard(_down())
    for _ in range(3):
        _eval(g, _ccfg())
    with pytest.raises(ContentGuardUnavailable) as ei:
        asyncio.run(g.evaluate(_ccfg(), _ctx(), _msgs(), detector=None))
    assert ei.value.record.verdict == "error"
    assert _layer(ei.value.record).error == "circuit_open"


def test_open_circuit_in_monitor_is_error_never_allow():
    be = _down()
    g = _guard(be)
    for _ in range(3):
        _eval(g, _ccfg("monitor"))
    rec = asyncio.run(g.evaluate(_ccfg("monitor"), _ctx(), _msgs(), detector=None))
    assert rec.verdict == "error"
    assert _layer(rec).error == "circuit_open"
    assert len(be.calls) == 3


# ---- 3. half-open recovery ---------------------------------------------------

def test_after_cooldown_success_closes():
    be = _down()
    clock = Clock()
    g = _guard(be, clock)
    for _ in range(3):
        _eval(g, _ccfg())
    clock.t += 29
    assert _layer(_eval(g, _ccfg())).error == "circuit_open"
    clock.t += 1                                  # cooldown (30 s) elapsed
    assert g.breaker_state("lg").state == "half_open"
    be.exc = None
    rec = _eval(g, _ccfg())
    assert rec.verdict == "allow"
    assert len(be.calls) == 4
    assert g.breaker_state("lg").state == "closed"


def test_after_cooldown_failure_reopens_with_doubled_cooldown():
    be = _down()
    clock = Clock()
    g = _guard(be, clock)
    for _ in range(3):
        _eval(g, _ccfg())
    clock.t += 30
    assert _layer(_eval(g, _ccfg())).error == "http_error"   # the trial call
    assert len(be.calls) == 4
    assert g.breaker_state("lg").state == "open"
    clock.t += 59
    assert _layer(_eval(g, _ccfg())).error == "circuit_open"
    clock.t += 1                                  # 60 s: doubled
    assert g.breaker_state("lg").state == "half_open"


# ---- 4. not permitted is policy, not health ---------------------------------

def test_not_permitted_classifier_never_opens():
    be = FakeBackend()
    g = _guard(be)
    for _ in range(10):
        lay = _layer(_eval(g, _ccfg(classifier="lg-off")))
        assert lay.error.startswith("guard_model_not_permitted:")
    assert g.breaker_state("lg-off").state == "closed"
    assert g.breaker_state("lg-off").consecutive_failures == 0


def test_placement_refusal_never_opens():
    g = _guard(FakeBackend())
    for _ in range(10):
        try:
            rec = asyncio.run(g.evaluate(_ccfg(), _ctx(providers=("azure",)),
                                         _msgs(), detector=None))
        except ContentGuardUnavailable as exc:
            rec = exc.record
        assert _layer(rec).error.startswith("guard_model_not_permitted:")
    assert g.breaker_state("lg").consecutive_failures == 0


# ---- 5. a success resets the count -----------------------------------------

def test_success_resets_consecutive_failures():
    be = _down()
    g = _guard(be)
    _eval(g, _ccfg()); _eval(g, _ccfg())
    be.exc = None
    assert _eval(g, _ccfg()).verdict == "allow"
    be.exc = httpx.ConnectError("refused")
    _eval(g, _ccfg()); _eval(g, _ccfg())
    assert g.breaker_state("lg").state == "closed"
    assert g.breaker_state("lg").consecutive_failures == 2
    assert _layer(_eval(g, _ccfg())).error == "http_error"   # 3rd: still called
    assert len(be.calls) == 6


def test_block_is_a_success():
    be = _down()
    g = _guard(be)
    _eval(g, _ccfg()); _eval(g, _ccfg())
    be.exc = None
    be.answers = {"lg": "unsafe\nS1"}
    from app.errors import ContentBlocked
    with pytest.raises(ContentBlocked):
        asyncio.run(g.evaluate(_ccfg(), _ctx(), _msgs(), detector=None))
    assert g.breaker_state("lg").consecutive_failures == 0


# ---- 6. disabled = today's behaviour ----------------------------------------

def test_disabled_never_opens():
    be = _down()
    g = _guard(be, enabled=False)
    for _ in range(10):
        assert _layer(_eval(g, _ccfg())).error == "http_error"
    assert len(be.calls) == 10
    assert g.breaker_state("lg").state == "closed"


# ---- 7. output check obeys the same circuit -------------------------------------

def test_output_check_obeys_open_circuit():
    be = _down()
    g = _guard(be)
    for _ in range(3):
        _eval(g, _ccfg())                         # opened by input checks
    rec = _eval_out(g, _ocfg())
    assert rec.verdict == "error"
    assert _layer(rec).error == "circuit_open"
    assert len(be.calls) == 3


def test_output_check_failures_open_circuit_for_input():
    be = _down()
    g = _guard(be)
    for _ in range(3):
        assert _layer(_eval_out(g, _ocfg())).error == "http_error"
    assert _layer(_eval(g, _ccfg())).error == "circuit_open"
    assert len(be.calls) == 3


# ---- 8. judge layer, keyed by the judge slug --------------------------------

def test_judge_opens_and_short_circuits():
    be = FakeBackend(exc={"judge-m": httpx.ConnectError("refused")})
    g = _guard(be)
    for _ in range(3):
        assert _layer(_eval(g, _jcfg()), "judge").error == "http_error"
    rec = _eval(g, _jcfg())
    lay = _layer(rec, "judge")
    assert lay.error == "circuit_open" and lay.model == "judge-m"
    assert rec.verdict == "error"
    assert be.calls.count("judge-m") == 3
    assert g.breaker_state("judge-m").state == "open"
    assert g.breaker_state("lg").state == "closed"


def test_judge_circuit_does_not_affect_classifier():
    be = FakeBackend(answers={"lg": "safe"},
                     exc={"judge-m": httpx.ConnectError("refused")})
    g = _guard(be)
    for _ in range(3):
        _eval(g, _jcfg())
    assert _eval(g, _ccfg()).verdict == "allow"


# ---- 9. separate from the step-7 breaker ------------------------------------

def test_guard_and_gateway_breakers_are_separate():
    gateway = CircuitBreaker(S.routing.breaker)
    g = _guard(_down())
    for _ in range(3):
        _eval(g, _ccfg())
    assert g.breaker_state("lg").state == "open"
    assert gateway.state("lg").state == "closed"
    assert gateway.open_set() == frozenset()
    for _ in range(5):
        gateway.record_failure("judge-m")
    assert "judge-m" in gateway.open_set()
    assert g.breaker_state("judge-m").state == "closed"


# ---- cancellation records nothing --------------------------------------------

def test_cancellation_records_nothing():
    be = FakeBackend(delay=5.0)
    g = _guard(be)

    async def go():
        t = asyncio.ensure_future(g.evaluate(_ccfg(), _ctx(), _msgs(), detector=None))
        await asyncio.sleep(0.05)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
    for _ in range(4):
        asyncio.run(go())
    st = g.breaker_state("lg")
    assert st.state == "closed" and st.consecutive_failures == 0


# ---- metrics and logs ---------------------------------------------------------

def test_guard_transitions_use_guard_metric_not_gateway(monkeypatch):
    gw: list[str] = []
    guard: list[str] = []
    monkeypatch.setattr(metrics, "observe_breaker_transition", gw.append)
    monkeypatch.setattr(metrics, "observe_content_guard_circuit_transition", guard.append)
    clock = Clock()
    be = _down()
    g = _guard(be, clock)
    for _ in range(3):
        _eval(g, _ccfg())
    clock.t += 30
    be.exc = None
    _eval(g, _ccfg())
    assert guard == ["open", "half_open", "closed"]
    assert gw == []


def test_guard_transition_log_names_slug(caplog):
    import logging
    g = _guard(_down())
    with caplog.at_level(logging.INFO, logger="serving.breaker"):
        for _ in range(3):
            _eval(g, _ccfg())
    lines = [r.getMessage() for r in caplog.records if r.name == "serving.breaker"]
    assert lines == [
        "guard circuit transition model=lg from=closed to=open cooldown_s=30"]


def test_metric_helper_is_noop_safe():
    metrics.observe_content_guard_circuit_transition("open")   # never raises


def test_default_settings_build_enabled_breaker():
    assert S.serving.content_guard_breaker == BreakerCfg(
        enabled=True, failure_threshold=3, cooldown_s=30, max_cooldown_s=300)
