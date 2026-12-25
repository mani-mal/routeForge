"""B125: explain a negative Saved figure -- warnings computed from the pool's
prices against the savings baseline. Never changes a price or billing."""
from __future__ import annotations

from app.config.schema import PriceCfg
from app.routing.pricing import price_call, savings_price_warnings
from tests.test_admin_api import _login

BASE = PriceCfg(input=3.0, output=15.0, cached_input=0.30, tier="frontier", provider="bedrock")


def _p(i, o, c=None):
    return PriceCfg(input=i, output=o, cached_input=c, tier="mid", provider="onprem")


def _kinds(ws):
    return sorted((w["model"], w["kind"]) for w in ws)


def test_input_price_above_baseline():
    ws = savings_price_warnings("bf", BASE, {"glm": _p(10, 10, 10)}, {})
    assert _kinds(ws) == [("glm", "price_above_baseline")]
    assert "input" in ws[0]["message"] and "glm" in ws[0]["message"]
    assert ws[0]["fields"] == ["input"]


def test_output_price_above_baseline():
    ws = savings_price_warnings("bf", BASE, {"m": _p(1, 20, 1)}, {})
    assert ws[0]["fields"] == ["output"]


def test_cheaper_model_no_warning():
    assert savings_price_warnings("bf", BASE, {"m": _p(1, 1, 1)}, {}) == []


def test_missing_cached_price_needs_cached_traffic():
    models = {"m": _p(1, 1)}
    assert savings_price_warnings("bf", BASE, models, {}) == []
    assert savings_price_warnings("bf", BASE, models, {"m": 0}) == []
    ws = savings_price_warnings("bf", BASE, models, {"m": 5000})
    assert _kinds(ws) == [("m", "no_cached_price")]
    assert "5,000" in ws[0]["message"]


def test_no_cached_warning_when_baseline_has_no_cached_rate():
    base = PriceCfg(input=3.0, output=15.0, tier="frontier", provider="bedrock")
    assert savings_price_warnings("bf", base, {"m": _p(1, 1)}, {"m": 9}) == []


def test_both_kinds_and_baseline_itself_skipped():
    ws = savings_price_warnings("bf", BASE, {"glm": _p(10, 10), "bf": BASE}, {"glm": 10})
    assert _kinds(ws) == [("glm", "no_cached_price"), ("glm", "price_above_baseline")]


def test_billing_math_unchanged():
    # a model with no cached price still bills cached tokens at the full rate
    assert price_call(_p(10, 10), prompt_tokens=1_000_000, completion_tokens=0,
                      cached_prompt_tokens=1_000_000) == 10.0


def test_endpoint_requires_admin(client):
    assert client.get("/admin/pricing-warnings").status_code == 401


def test_endpoint_flags_onboarded_model(client):
    _login(client)
    r = client.get("/admin/pricing-warnings")
    assert r.status_code == 200
    body = r.json()
    assert body["baseline"]["model"] == "bedrock-frontier"
    assert body["baseline"]["cached_input"] == 0.30
    assert body["warnings"] == []  # pool boots empty; yaml cloud rows are cheaper
    assert client.get("/admin/pricing-warnings?hours=0").status_code == 422


def _onboard(client, monkeypatch, slug, **price):
    from app.apps.probe import ProbeResult

    async def ok(*a, **k):
        return ProbeResult(True, "ok")
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", ok)
    body = {"slug": slug, "display_name": slug, "tier": "mid", "endpoint": "http://p/v1",
            "price_input": 10, "price_output": 10, **price}
    r = client.post("/admin/infra/models", json=body)
    assert r.status_code == 200 and r.json()["enabled"] is True
    return body


def _usage(client, model, *, cached=100, status="ok", age_h=1, n=1):
    import datetime as dt
    from app.apps.models import UsageRecord
    from tests.test_admin_usage_by_app import _seed
    app_id, _tok = _seed(client, f"pw-{model}-{status}-{age_h}", "x")
    ts = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=age_h)

    async def go():
        async with client.app.state.db.session() as s:
            for i in range(n):
                s.add(UsageRecord(id=f"{model}-{status}-{age_h}-{i}", application_id=app_id,
                                  request_id=f"pw{model}{status}{age_h}{i}", model=model,
                                  ts=ts, cached_prompt_tokens=cached, status=status,
                                  sensitivity="public", onprem_only=False))
            await s.commit()
    import asyncio
    asyncio.run(go())


def _kinds_for(client, q=""):
    ws = client.get(f"/admin/pricing-warnings{q}").json()["warnings"]
    return sorted((w["model"], w["kind"]) for w in ws)


def test_idle_model_is_not_blamed(client, monkeypatch):
    _login(client)
    _onboard(client, monkeypatch, "pricey-mid")
    assert _kinds_for(client) == []


def test_served_model_above_baseline_and_no_cached_price(client, monkeypatch):
    _login(client)
    _onboard(client, monkeypatch, "pricey-mid")
    _usage(client, "pricey-mid", cached=5000)
    assert _kinds_for(client) == [("pricey-mid", "no_cached_price"),
                                  ("pricey-mid", "price_above_baseline")]


def test_cached_warning_ignores_non_ok_rows_and_old_rows(client, monkeypatch):
    _login(client)
    _onboard(client, monkeypatch, "cheap-mid", price_input=1, price_output=1)
    _usage(client, "cheap-mid", cached=500, status="error")
    _usage(client, "cheap-mid", cached=500, age_h=800)
    assert _kinds_for(client) == []
    assert _kinds_for(client, "?hours=1000") == [("cheap-mid", "no_cached_price")]
    _usage(client, "cheap-mid", cached=500, age_h=2)
    assert _kinds_for(client) == [("cheap-mid", "no_cached_price")]


def test_disabled_model_that_served_traffic_is_still_named(client, monkeypatch):
    _login(client)
    body = _onboard(client, monkeypatch, "pricey-mid")
    _usage(client, "pricey-mid", cached=10)
    r = client.put("/admin/infra/models/pricey-mid", json={**body, "enabled": False})
    assert r.status_code == 200
    assert ("pricey-mid", "price_above_baseline") in _kinds_for(client)


def test_unpriced_served_model_is_skipped(client):
    _login(client)
    _usage(client, "gone-model", cached=10)
    assert _kinds_for(client) == []
