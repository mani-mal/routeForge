"""B134: `routing_outcomes.guard_cost_usd` -- content guard spend inside the
row's `cost_usd`, so the policy simulator can separate it."""
from __future__ import annotations

from app.apps.outcomes import build_failure_outcome, build_ok_outcome


def _ok(cost):
    return build_ok_outcome(
        {"usage": {"prompt_tokens": 5}, "cost": cost}, request_id="r",
        application_id="a", outcome_ctx={}, routing_policy_version="v",
        workload=None, workload_source="none")


def test_ok_row_records_guard_spend():
    row = _ok({"total_usd": 0.012, "guard_cost_usd": 0.002})
    assert row["guard_cost_usd"] == 0.002 and row["cost_usd"] == 0.012


def test_ok_row_without_guard_records_zero_not_none():
    assert _ok({"total_usd": 0.01})["guard_cost_usd"] == 0.0


def test_failure_row_builder_defaults_guard_to_zero():
    row = build_failure_outcome(
        status="backend_failed", request_id="r", application_id="a", outcome_ctx={},
        routing_policy_version="v", endpoint_registry_version="e",
        workload=None, workload_source="none")
    assert row["guard_cost_usd"] == 0.0


def test_export_carries_the_column():
    from app.apps.models import RoutingOutcome
    assert "guard_cost_usd" in RoutingOutcome.__table__.columns


def test_export_outcome_dict_emits_guard_cost_usd():
    from app.api.admin_routes import _export_outcome_dict
    from app.apps.models import RoutingOutcome
    import datetime as dt
    row = RoutingOutcome(request_id="r", application_id="a", status="ok",
                         ts=dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc),
                         guard_cost_usd=0.07)
    assert _export_outcome_dict(row)["guard_cost_usd"] == 0.07
    assert _export_outcome_dict(RoutingOutcome(
        request_id="r2", application_id="a", status="ok",
        ts=dt.datetime(2026, 12, 24, tzinfo=dt.timezone.utc)))["guard_cost_usd"] is None
