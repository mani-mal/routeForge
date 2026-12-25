"""B64 (2): `cost_estimate_stance: calibrated` in the router's per-request
budget check. Conservative (the default) is byte-for-byte today's decision;
calibrated prices each candidate at its own endpoint's calibrated estimate.
"""
from __future__ import annotations

import pytest

from app.apps.policy import AppPolicyView
from app.config.loader import load_settings
from app.errors import NoEligibleCandidate
from app.policy.context import build_context
from app.routing.calibration import CostCalibration, fit_endpoint
from app.routing.router import Router
from tests._litellm_fake import make_test_registry

# local-8b: cheap $0.05/$0.05 per 1M. 2000 prompt + 100 output tokens
# conservative = 0.000105. At ratio 0.65: 1300 + 100 -> 0.00007.
CAP = 0.00009


def _ctx(stance):
    s = load_settings()
    reg = make_test_registry(s)
    ctx = build_context(s, "req-c", "acme", [], None,
                        app_policy=AppPolicyView(residency="any", allowed_models=frozenset({"local-8b"}),
                                                 cost_estimate_stance=stance),
                        registry=reg)
    return s, reg, ctx.model_copy(update={"max_cost_usd": CAP})


def _cal(slug="local-8b", app="acme"):
    return CostCalibration({(app, slug): fit_endpoint([(1000, 650)] * 30)})


def test_context_carries_the_stance():
    assert _ctx(None)[2].cost_estimate_stance == "conservative"
    assert _ctx("calibrated")[2].cost_estimate_stance == "calibrated"


def test_conservative_rejects_as_today_even_with_a_calibration():
    s, reg, ctx = _ctx(None)
    with pytest.raises(NoEligibleCandidate) as ei:
        Router(s, registry=reg, calibration=_cal()).select(ctx, 2000, 0.0, output_tokens=100)
    assert "(2000 prompt + 100 output tokens)" in str(ei.value)
    assert "RouteForge's own token count" in str(ei.value)


def test_calibrated_admits_what_the_backend_count_fits():
    s, reg, ctx = _ctx("calibrated")
    d = Router(s, registry=reg, calibration=_cal()).select(ctx, 2000, 0.0, output_tokens=100)
    assert d.chosen.name == "local-8b"
    assert d.est_cost_usd == pytest.approx((1300 * 0.05 + 100 * 0.05) / 1e6)


def test_calibrated_without_enough_rows_is_conservative():
    s, reg, ctx = _ctx("calibrated")
    with pytest.raises(NoEligibleCandidate) as ei:
        Router(s, registry=reg, calibration=_cal("other")).select(
            ctx, 2000, 0.0, output_tokens=100)
    assert "(2000 prompt + 100 output tokens)" in str(ei.value)


def test_another_apps_calibration_is_not_used():
    s, reg, ctx = _ctx("calibrated")
    with pytest.raises(NoEligibleCandidate) as ei:
        Router(s, registry=reg, calibration=_cal(app="someone-else")).select(
            ctx, 2000, 0.0, output_tokens=100)
    assert "(2000 prompt + 100 output tokens)" in str(ei.value)


def test_calibrated_refusal_names_the_calibrated_count():
    s, reg, ctx = _ctx("calibrated")
    ctx = ctx.model_copy(update={"max_cost_usd": 0.00006})
    with pytest.raises(NoEligibleCandidate) as ei:
        Router(s, registry=reg, calibration=_cal()).select(ctx, 2000, 0.0, output_tokens=100)
    msg = str(ei.value)
    assert "(1300 prompt + 100 output tokens)" in msg
    assert "calibrated" in msg
