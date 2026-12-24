"""B59/B64 admin surface: the per-app policy fields (`max_tpm`,
`max_concurrent`, `cost_estimate_stance`) and the token-count ratio report."""
from __future__ import annotations

import pytest

from app.apps import store
from tests.onboarding.harness import conformance_client
from tests.test_admin_api import _login


@pytest.fixture
def admin():
    with conformance_client() as c:
        _login(c)
        c.post("/admin/applications", json={"id": "lim", "name": "lim"})
        yield c


def _put(c, **body):
    return c.put("/admin/applications/lim/policy", json=body)


def _policy(c):
    return c.get("/admin/applications/lim").json()["policy"]


def test_limits_and_stance_save_and_read_back(admin):
    r = _put(admin, max_tpm=50_000, max_concurrent=4, cost_estimate_stance="calibrated")
    assert r.status_code == 200, r.text
    p = _policy(admin)
    assert (p["max_tpm"], p["max_concurrent"], p["cost_estimate_stance"]) == (
        50_000, 4, "calibrated")
    r = _put(admin, reset=["max_tpm", "max_concurrent", "cost_estimate_stance"])
    assert r.status_code == 200, r.text
    p = _policy(admin)
    assert (p["max_tpm"], p["max_concurrent"], p["cost_estimate_stance"]) == (None, None, None)


@pytest.mark.parametrize("field", ["max_tpm", "max_concurrent"])
@pytest.mark.parametrize("value", [0, -1, True, "5", 1.5])
def test_limits_must_be_positive_whole_numbers(admin, field, value):
    r = _put(admin, **{field: value})
    assert r.status_code == 422, r.text


def test_unknown_stance_is_refused(admin):
    r = _put(admin, cost_estimate_stance="optimistic")
    assert r.status_code == 422
    assert "cost_estimate_stance" in r.json()["detail"]


def test_new_fields_fold_into_the_policy_version_only_when_set():
    from app.apps.policy import AppPolicyView
    base = AppPolicyView()
    assert AppPolicyView(max_tpm=None).version() == base.version()
    assert AppPolicyView(max_tpm=10).version() != base.version()
    assert AppPolicyView(max_concurrent=1).version() != base.version()
    assert AppPolicyView(cost_estimate_stance="calibrated").version() != base.version()


def _seed_outcomes(admin, app_id, n, *, cache_hit=False, prefix="r"):
    async def seed():
        async with admin.app.state.db.session() as s:
            for i in range(n):
                await store.write_outcome(s, {
                    "request_id": f"req-{prefix}-{app_id}-{i}", "application_id": app_id,
                    "status": "ok", "chosen": "local-8b", "routing_tokens": 1000,
                    "prompt_tokens": 650, "completion_tokens": 5, "cost_usd": 0.0,
                    "latency_ms": 1.0, "cache_hit": cache_hit})
            await s.commit()
    admin.portal.call(seed)


def test_token_ratio_report_is_per_endpoint_and_per_app(admin):
    admin.post("/admin/applications", json={"id": "lim2", "name": "lim2"})
    _seed_outcomes(admin, "lim", 25)
    _seed_outcomes(admin, "lim2", 5)
    r = admin.get("/admin/usage/token-ratio")
    assert r.status_code == 200, r.text
    body = r.json()
    ep = body["endpoints"]["local-8b"]                  # admin-wide aggregate
    assert ep["rows"] == 30 and ep["ratio"] == pytest.approx(0.65)
    assert body["applications"]["lim"]["local-8b"]["calibrated"] is True
    assert body["applications"]["lim2"]["local-8b"]["calibrated"] is False
    assert body["min_rows"] == 20 and body["window_days"] == 30


def test_token_ratio_report_is_read_only(admin):
    _seed_outcomes(admin, "lim", 25)
    before = admin.app.state.cost_calibration.get("lim", "local-8b")
    assert admin.get("/admin/usage/token-ratio").status_code == 200
    assert admin.app.state.cost_calibration.get("lim", "local-8b") is before is None


def test_refresh_calibrates_per_app_and_counts_null_cache_hit_rows(admin):
    """`cache_hit` NULL (rows from before the column default) is not a hit."""
    from app.apps.calibration_refresh import refresh_calibration
    _seed_outcomes(admin, "lim", 25, cache_hit=None)
    admin.portal.call(refresh_calibration, admin.app.state.db,
                      admin.app.state.cost_calibration)
    assert admin.app.state.cost_calibration.get("lim", "local-8b") is not None
    assert admin.app.state.cost_calibration.get("other", "local-8b") is None


@pytest.mark.parametrize("field", ["max_tpm", "max_concurrent", "max_rpm"])
def test_limits_above_int32_are_a_422_not_a_500(admin, field):
    assert _put(admin, **{field: 2_147_483_648}).status_code == 422
    assert _put(admin, **{field: 2_147_483_647}).status_code == 200


def test_token_ratio_report_requires_admin():
    with conformance_client() as c:
        assert c.get("/admin/usage/token-ratio").status_code == 401
