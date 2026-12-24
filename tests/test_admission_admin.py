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


def test_token_ratio_report_is_per_endpoint_and_content_free(admin):
    async def seed():
        async with admin.app.state.db.session() as s:
            for i in range(25):
                await store.write_outcome(s, {
                    "request_id": f"req-ratio-{i}", "application_id": "lim",
                    "status": "ok", "chosen": "local-8b", "routing_tokens": 1000,
                    "prompt_tokens": 650, "completion_tokens": 5, "cost_usd": 0.0,
                    "latency_ms": 1.0})
            await s.commit()
    admin.portal.call(seed)
    r = admin.get("/admin/usage/token-ratio")
    assert r.status_code == 200, r.text
    body = r.json()
    ep = body["endpoints"]["local-8b"]
    assert ep["rows"] == 25 and ep["calibrated"] is True
    assert ep["ratio"] == pytest.approx(0.65)
    assert body["min_rows"] == 20 and body["window_days"] == 30
    # The live snapshot the router uses was refreshed from the same rows.
    assert admin.app.state.cost_calibration.get("local-8b") is not None


def test_token_ratio_report_requires_admin():
    with conformance_client() as c:
        assert c.get("/admin/usage/token-ratio").status_code == 401
