"""B64: the calibrated admission estimate (`app/routing/calibration.py`).

The estimate for a calibrated endpoint is an upper envelope of every served
row seen: `ceil(a * rf) + b` is never below the backend's own prompt count on
any of them (the floor), and an endpoint with too few rows stays conservative.
"""
from __future__ import annotations

import math

from app.routing.calibration import (
    CALIBRATION_MAX_FACTOR, CALIBRATION_MAX_OVERHEAD, CALIBRATION_MIN_FACTOR,
    CALIBRATION_MIN_ROWS, CostCalibration, fit_endpoint, ratio_report,
)


def _rows(n: int, rf: int = 1000, backend: int = 650):
    return [(rf, backend)] * n


def test_too_few_rows_is_not_calibrated():
    assert fit_endpoint(_rows(CALIBRATION_MIN_ROWS - 1)) is None
    assert fit_endpoint(_rows(CALIBRATION_MIN_ROWS)) is not None


def test_small_prompts_do_not_count_toward_n():
    rows = _rows(CALIBRATION_MIN_ROWS - 1) + [(100, 80)] * 50
    assert fit_endpoint(rows) is None


def test_factor_is_the_max_ratio_and_the_estimate_never_under_counts():
    rows = ([(1000, 640)] * 10 + [(2000, 1300)] * 10 + [(600, 400)] * 5
            + [(40, 55), (10, 30)])      # tiny prompts: chat-template overhead
    cal = fit_endpoint(rows)
    assert cal is not None
    assert math.isclose(cal.a, 400 / 600)
    for rf, backend in rows:
        assert cal.estimate(rf) >= backend, (rf, backend)
    # Far below conservative for a big English prompt.
    assert cal.estimate(10_000) < 10_000


def test_ratio_above_one_is_not_capped():
    cal = fit_endpoint([(1000, 1200)] * CALIBRATION_MIN_ROWS)
    assert cal.estimate(1000) >= 1200


def test_conservative_stance_and_uncalibrated_endpoints_use_routeforge_count():
    cal = CostCalibration({("acme", "m"): fit_endpoint(_rows(30))})
    assert cal.prompt_tokens("acme", "m", 1000, "conservative") == 1000
    assert cal.prompt_tokens("acme", "m", 1000, None) == 1000
    assert cal.prompt_tokens("acme", "other", 1000, "calibrated") == 1000
    assert cal.prompt_tokens("acme", "m", 1000, "calibrated") == 650


def test_calibration_is_per_application():
    """Another tenant's rows never move this app's estimate."""
    cal = CostCalibration({("other", "m"): fit_endpoint(_rows(30, backend=600))})
    assert cal.prompt_tokens("acme", "m", 1000, "calibrated") == 1000
    assert cal.prompt_tokens("other", "m", 1000, "calibrated") == 600


def test_admission_estimate_is_the_max_over_reachable_endpoints():
    cal = CostCalibration({("acme", "m"): fit_endpoint(_rows(30)),
                           ("acme", "n"): fit_endpoint(_rows(30, backend=800))})
    assert cal.admission_tokens("acme", ["m", "n"], 1000, "calibrated") == 800
    # Any uncalibrated endpoint in reach: conservative.
    assert cal.admission_tokens("acme", ["m", "x"], 1000, "calibrated") == 1000
    assert cal.admission_tokens("acme", [], 1000, "calibrated") == 1000
    assert cal.admission_tokens("acme", ["m"], 1000, "conservative") == 1000


def test_factor_and_overhead_are_clamped_to_a_sane_range():
    low = fit_endpoint([(1000, 50)] * 30)               # ratio 0.05
    assert low.a == CALIBRATION_MIN_FACTOR
    high = fit_endpoint([(1000, 9000)] * 30)            # ratio 9
    assert high.a == CALIBRATION_MAX_FACTOR
    over = fit_endpoint([(1000, 650)] * 30 + [(10, 5000)])
    assert over.b == CALIBRATION_MAX_OVERHEAD


def test_ratio_report_is_per_endpoint_and_content_free():
    records = (
        [{"status": "ok", "chosen": "m", "routing_tokens": 1000, "prompt_tokens": 650,
          "cache_hit": False}] * 25
        + [{"status": "ok", "chosen": "n", "routing_tokens": 900, "prompt_tokens": 600,
            "cache_hit": False}] * 3
        + [{"status": "no_eligible", "chosen": None, "routing_tokens": 900,
            "prompt_tokens": 0},
           {"status": "ok", "chosen": "m", "routing_tokens": None, "prompt_tokens": 9},
           {"status": "ok", "chosen": "m", "routing_tokens": 900, "prompt_tokens": 9,
            "cache_hit": True}])
    rep = ratio_report(records)
    assert set(rep) == {"m", "n"}
    m = rep["m"]
    assert m["rows"] == 25 and m["calibration_rows"] == 25 and m["calibrated"] is True
    assert m["routing_tokens"] == 25_000 and m["prompt_tokens"] == 16_250
    assert math.isclose(m["ratio"], 0.65)
    assert rep["n"]["calibrated"] is False and rep["n"]["factor"] is None
    assert set(m) == {"rows", "calibration_rows", "routing_tokens", "prompt_tokens",
                      "ratio", "max_ratio", "factor", "overhead_tokens", "calibrated"}
