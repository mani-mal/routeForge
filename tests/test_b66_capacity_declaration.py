"""B66 items 1 & 7 (part): the capacity limits an operator DECLARES on an
onboarded endpoint -- admin API validation, storage, the config snapshot.

`max_concurrent` (B82) is the one ENFORCED limit; the three rate limits are
declaration-only (nothing at request time reads them).
"""
from __future__ import annotations

import pytest

from app.apps.probe import ProbeResult
from tests.onboarding.harness import conformance_client, onboard

DECLARED = ("declared_requests_per_minute", "declared_tokens_per_minute", "declared_output_tokens_per_minute")
BODY = {"slug": "ep-decl", "display_name": "ep-decl", "tier": "cheap",
        "endpoint": "http://test-local/v1", "price_input": 0.1, "price_output": 0.1}


@pytest.fixture
def admin(monkeypatch):
    async def healthy(*a, **kw):
        return ProbeResult(True, "ok")
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", healthy)
    with conformance_client() as c:
        onboard(c, "b66-admin")
        yield c


def _listed(c, slug="ep-decl"):
    return {m["slug"]: m for m in c.get("/admin/infra/models").json()}[slug]


def test_declared_limits_round_trip_and_default_to_null(admin):
    assert admin.post("/admin/infra/models", json=BODY).status_code == 200
    row = _listed(admin)
    assert all(row[k] is None for k in DECLARED)
    body = {**BODY, "declared_requests_per_minute": 600, "declared_tokens_per_minute": 90000.5,
            "declared_output_tokens_per_minute": 12000, "max_concurrent": 8}
    assert admin.put("/admin/infra/models/ep-decl", json=body).status_code == 200
    row = _listed(admin)
    assert (row["declared_requests_per_minute"], row["declared_tokens_per_minute"],
            row["declared_output_tokens_per_minute"], row["max_concurrent"]) == (
        600, 90000.5, 12000, 8)
    # full-replace, like max_concurrent: an omitted declaration clears
    assert admin.put("/admin/infra/models/ep-decl", json=BODY).status_code == 200
    assert all(_listed(admin)[k] is None for k in DECLARED)


@pytest.mark.parametrize("field", DECLARED)
@pytest.mark.parametrize("value", [0, -1, True, "5", float("inf")])
def test_declared_limits_must_be_finite_positive_numbers(admin, field, value):
    import json
    r = admin.post("/admin/infra/models", content=json.dumps({**BODY, field: value}),
                   headers={"content-type": "application/json"})
    assert r.status_code == 422, r.text


def test_snapshot_exports_declarations_and_max_concurrent(admin):
    body = {**BODY, "declared_requests_per_minute": 600, "max_concurrent": 4}
    assert admin.post("/admin/infra/models", json=body).status_code == 200
    doc = admin.get("/admin/config-snapshot").json()
    assert doc["schema"] == "routeforge.config-snapshot/v1"      # additive keys, same major
    row = next(o for o in doc["onboarded"] if o["slug"] == "ep-decl")
    assert row["max_concurrent"] == 4 and row["declared_requests_per_minute"] == 600
    assert row["declared_tokens_per_minute"] is None and row["declared_output_tokens_per_minute"] is None


def test_a_put_omitting_the_declared_fields_clears_them(admin):
    body = {**BODY, "declared_requests_per_minute": 600, "declared_tokens_per_minute": 90000,
            "declared_output_tokens_per_minute": 12000}
    assert admin.post("/admin/infra/models", json=body).status_code == 200
    assert all(_listed(admin)[k] is not None for k in DECLARED)
    assert admin.put("/admin/infra/models/ep-decl", json=BODY).status_code == 200
    assert all(_listed(admin)[k] is None for k in DECLARED)
    snap = next(o for o in admin.get("/admin/config-snapshot").json()["onboarded"]
                if o["slug"] == "ep-decl")
    assert all(snap[k] is None for k in DECLARED)
