"""B82: a recorded cause for each prompt-cache miss, a per-trajectory cache
report, and the `cache_counts_stopped` alert.

The classification is content-free: endpoint names, version hashes, token
counts and times. Three caches stay apart: the provider prompt cache and the
self-hosted prefix cache are what `cached_prompt_tokens` measures (told apart
by the serving endpoint's provider); the semantic cache is RouteForge's own
and never counts as a prompt-cache miss.
"""
from __future__ import annotations

import asyncio
import datetime as dt

import pytest

from app.apps import store
from app.apps.cache_miss import CACHE_MISS_CAUSES, cache_report, classify_miss
from app.apps.models import RoutingOutcome

T0 = dt.datetime(2026, 12, 1, 12, 0, tzinfo=dt.timezone.utc)


def _row(**kw) -> dict:
    base = {"status": "ok", "cache_hit": False, "cached_prompt_tokens": 0,
            "prompt_tokens": 5000, "chosen": "ep-a", "eligible": ["ep-a", "ep-b"],
            "attempts": ["ep-a"], "endpoint_registry_version": "reg1",
            "routing_policy_version": "rp1", "ts": T0}
    base.update(kw)
    return base


def _prev(**kw) -> dict:
    return _row(**{"cached_prompt_tokens": 0, "prompt_tokens": 4000,
                   "ts": T0 - dt.timedelta(seconds=30), **kw})


def test_causes_are_a_closed_enum_that_fits_the_column():
    assert CACHE_MISS_CAUSES == ("endpoint_switch_policy", "endpoint_switch_score",
                                 "prefix_changed", "ttl_expired",
                                 "provider_or_config_change", "unknown")
    width = RoutingOutcome.__table__.c.cache_miss_cause.type.length
    assert all(len(c) <= width for c in CACHE_MISS_CAUSES)


def test_a_hit_is_not_a_miss():
    assert classify_miss(_row(cached_prompt_tokens=3900), _prev()) is None


@pytest.mark.parametrize("cur,prev", [
    (_row(), None),                                         # no predecessor
    (_row(cached_prompt_tokens=None), _prev()),             # endpoint reports nothing
    (_row(cache_hit=True), _prev()),                        # semantic-cache hit
    (_row(status="backend_failed"), _prev()),               # not served
    (_row(prompt_tokens=800), _prev(prompt_tokens=700)),    # below the cacheable minimum
])
def test_nothing_to_classify(cur, prev):
    assert classify_miss(cur, prev) is None


def test_a_low_cached_count_is_a_miss():
    assert classify_miss(_row(cached_prompt_tokens=1000), _prev()) == "unknown"


def test_switch_forced_by_policy_or_state():
    # The previous endpoint was not eligible for this request.
    cur = _row(chosen="ep-b", eligible=["ep-b"], attempts=["ep-b"])
    assert classify_miss(cur, _prev()) == "endpoint_switch_policy"
    # ... or it failed on this request and the peer served.
    cur = _row(chosen="ep-b", attempts=["ep-a", "ep-b"])
    assert classify_miss(cur, _prev()) == "endpoint_switch_policy"


def test_switch_chosen_by_the_score():
    cur = _row(chosen="ep-b", attempts=["ep-b"])
    assert classify_miss(cur, _prev()) == "endpoint_switch_score"


def test_provider_or_config_change():
    assert classify_miss(_row(endpoint_registry_version="reg2"), _prev()) \
        == "provider_or_config_change"
    assert classify_miss(_row(routing_policy_version="rp2"), _prev()) \
        == "provider_or_config_change"


def test_ttl_expired():
    assert classify_miss(_row(), _prev(ts=T0 - dt.timedelta(minutes=6))) == "ttl_expired"


def test_prefix_changed_when_the_prompt_shrank():
    assert classify_miss(_row(prompt_tokens=3000), _prev(prompt_tokens=6000)) \
        == "prefix_changed"


# --- written with the outcome row ---------------------------------------------------

def _db():
    from app.apps.bootstrap import seed_demo_apps
    from app.apps.db import Database
    return Database(url="sqlite+aiosqlite://", seed=seed_demo_apps)


def _outcome(rid, ts, **kw) -> dict:
    row = {"request_id": rid, "application_id": "default", "ts": ts, "status": "ok",
           "chosen": "ep-a", "eligible": ["ep-a", "ep-b"], "attempts": ["ep-a"],
           "prompt_tokens": 5000, "cached_prompt_tokens": 0,
           "endpoint_registry_version": "reg1", "routing_policy_version": "rp1",
           "trajectory_key": "tk1"}
    row.update(kw)
    return row


def test_write_outcome_records_the_cause_against_the_predecessor():
    db = _db()

    async def go():
        async with db.session() as s:
            await store.write_outcome(s, _outcome("r1", T0, prompt_tokens=4000,
                                                  cached_prompt_tokens=0))
            await s.commit()
        async with db.session() as s:
            await store.write_outcome(s, _outcome("r2", T0 + dt.timedelta(seconds=20),
                                                  chosen="ep-b", attempts=["ep-b"]))
            await s.commit()
        async with db.session() as s:
            return (await s.get(RoutingOutcome, "r1")).cache_miss_cause, \
                (await s.get(RoutingOutcome, "r2")).cache_miss_cause
    assert asyncio.run(go()) == (None, "endpoint_switch_score")


def test_write_outcome_falls_back_to_the_session_label_and_never_mixes_apps():
    db = _db()

    async def go():
        async with db.session() as s:
            await store.create_application(s, app_id="other", name="other")
            await store.write_outcome(s, _outcome("o1", T0, application_id="other",
                                                  trajectory_key=None, session="s1",
                                                  prompt_tokens=4000))
            await store.write_outcome(s, _outcome("r1", T0, trajectory_key=None,
                                                  session="s1", prompt_tokens=4000))
            await s.commit()
        async with db.session() as s:
            await store.write_outcome(s, _outcome("r2", T0 + dt.timedelta(minutes=10),
                                                  trajectory_key=None, session="s1"))
            await s.commit()
        async with db.session() as s:
            return (await s.get(RoutingOutcome, "r2")).cache_miss_cause
    assert asyncio.run(go()) == "ttl_expired"


def test_write_outcome_without_a_key_does_not_query(monkeypatch):
    db = _db()
    calls = []
    real = store._previous_cache_row

    async def spy(*a, **kw):
        calls.append(1)
        return await real(*a, **kw)
    monkeypatch.setattr(store, "_previous_cache_row", spy)

    async def go():
        async with db.session() as s:
            await store.write_outcome(s, _outcome("r1", T0, trajectory_key=None))
            await s.commit()
    asyncio.run(go())
    assert calls == []


# --- the report ---------------------------------------------------------------------

def test_report_keeps_the_three_caches_apart():
    outcomes = [
        _outcome("r1", T0, prompt_tokens=4000, cached_prompt_tokens=0),
        _outcome("r2", T0 + dt.timedelta(seconds=10), prompt_tokens=5000,
                 cached_prompt_tokens=3800),
        _outcome("r3", T0 + dt.timedelta(seconds=20), chosen="cloud-x",
                 prompt_tokens=6000, cached_prompt_tokens=0,
                 cache_miss_cause="endpoint_switch_score"),
        _outcome("r4", T0 + dt.timedelta(seconds=30), cache_hit=True,
                 chosen=None, prompt_tokens=0, cached_prompt_tokens=None),
    ]
    usage = {
        "r1": {"provider": "onprem", "cost_usd": 0.004, "prompt_cache_saved_usd": 0.0},
        "r2": {"provider": "onprem", "cost_usd": 0.002, "prompt_cache_saved_usd": 0.003},
        "r3": {"provider": "azure", "cost_usd": 0.01, "prompt_cache_saved_usd": 0.0},
        "r4": {"provider": "-", "cost_usd": 0.0, "prompt_cache_saved_usd": 0.0},
    }
    rep = cache_report(outcomes, usage)
    assert rep["calls"] == 3 and rep["semantic_cache_hits"] == 1
    assert rep["input_tokens"] == 15000 and rep["cached_tokens"] == 3800
    # r2 re-sent 4000-3800 = 200; r3 re-sent min(5000,6000)-0 = 5000.
    assert rep["resent_tokens"] == 5200
    assert rep["realised_saving_usd"] == pytest.approx(0.003)
    assert rep["estimated_uncached_cost_usd"] == pytest.approx(0.019)
    assert rep["misses_by_cause"] == {"endpoint_switch_score": 1}
    kinds = {e["endpoint"]: e["cache_kind"] for e in rep["endpoints"]}
    assert kinds == {"ep-a": "self_hosted_prefix_cache", "cloud-x": "provider_prompt_cache"}
    assert rep["hit_rate"] == pytest.approx(3800 / 15000)


# --- the alert ----------------------------------------------------------------------

def test_cache_counts_stopped_alert():
    from app.metrics.compute import cache_counts_stopped, page_alerts
    from app.metrics.compute import UsageRow
    import inspect
    fields = inspect.signature(UsageRow).parameters

    def u(model, cached):
        kw = {k: None for k in fields}
        kw.update(model=model, status="ok", cached_prompt_tokens=cached,
                  prompt_tokens=1000, cost_usd=0.0)
        return UsageRow(**kw)
    prev = [u("m", 500)] * 5 + [u("never", None)] * 25
    cur = [u("m", None)] * 20 + [u("never", None)] * 25 + [u("few", None)] * 3
    assert cache_counts_stopped(cur, prev) == ["m"]
    pricing = __import__("app.config.loader", fromlist=["load_settings"]).load_settings().pricing
    alerts = page_alerts(pricing, today=dt.date(2026, 12, 1), excluded_rows=0,
                         models=[], cache_stopped=["m"])
    stopped = [a for a in alerts if a["kind"] == "cache_counts_stopped"]
    assert stopped and stopped[0]["model"] == "m"


# --- at the HTTP boundary -----------------------------------------------------------

def test_served_requests_record_the_cause_and_the_report_reads_it(monkeypatch):
    """Two turns of one session on one endpoint: the second sends a longer
    prompt but the endpoint reports no cached tokens, ten minutes later ->
    `ttl_expired`; the admin report shows it."""
    from tests._litellm_fake import FakeResponse
    from app.gateway.backends import litellm_backend
    from tests.onboarding.harness import (
        add_model, conformance_client, disable_seeded_models, onboard)

    def reply(prompt, cached):
        return FakeResponse({
            "choices": [{"message": {"role": "assistant", "content": "ok"}}],
            "usage": {"prompt_tokens": prompt, "completion_tokens": 5,
                      "prompt_tokens_details": {"cached_tokens": cached}}})
    replies = [reply(4000, 0), reply(5000, 0)]

    async def backend(**kw):
        return replies.pop(0)
    monkeypatch.setattr(litellm_backend, "acompletion", backend)
    with conformance_client() as c:
        app = onboard(c, "cache-http")
        disable_seeded_models(c)
        add_model(c, "ep-a", price_input=1.0, price_output=1.0)
        hdr = {**app.headers, "x-routeforge-session": "sess-1"}
        msg = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}
        assert c.post("/v1/chat/completions", headers=hdr, json=msg).status_code == 200

        async def age():   # the first turn happened ten minutes ago
            from sqlalchemy import update
            async with c.app.state.db.session() as s:
                await s.execute(update(RoutingOutcome).values(
                    ts=dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=10)))
                await s.commit()
        c.portal.call(age)
        assert c.post("/v1/chat/completions", headers=hdr, json=msg).status_code == 200
        r = c.get("/admin/applications/cache-http/cache-report",
                  params={"key": "sess-1", "kind": "session"})
        missing = c.get("/admin/applications/cache-http/cache-report",
                        params={"key": "sess-1", "kind": "bogus"})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["key"] == "sess-1" and rep["kind"] == "session"
    assert rep["calls"] == 2 and rep["misses_by_cause"] == {"ttl_expired": 1}
    assert rep["resent_tokens"] == 4000
    assert rep["endpoints"][0]["cache_kind"] == "self_hosted_prefix_cache"
    assert missing.status_code == 422


# --- fix wave ---------------------------------------------------------------------

def test_a_failed_lookup_cannot_cost_the_outcome_row(monkeypatch):
    """The predecessor lookup runs in a SAVEPOINT: whatever it did before
    failing is rolled back on its own (on Postgres a failed statement aborts
    the whole transaction), and the outcome row is still written."""
    db = _db()

    async def broken(session, row):
        session.add(RoutingOutcome(**_outcome("junk", T0)))
        await session.flush()
        raise RuntimeError("lookup failed")
    monkeypatch.setattr(store, "_previous_cache_row", broken)

    async def go():
        async with db.session() as s:
            await store.write_outcome(s, _outcome("r1", T0))
            await s.commit()
        async with db.session() as s:
            return (await s.get(RoutingOutcome, "r1")), (await s.get(RoutingOutcome, "junk"))
    row, junk = asyncio.run(go())
    assert row is not None and row.cache_miss_cause is None
    assert junk is None


def _seed_report(c, n_outcomes: int, usage_per_request: int = 1):
    async def go():
        async with c.app.state.db.session() as s:
            for i in range(n_outcomes):
                rid = f"rep-{i}"
                s.add(RoutingOutcome(**_outcome(
                    rid, T0 + dt.timedelta(seconds=i), session="sess-r",
                    trajectory_key=None, application_id="cache-rep",
                    cache_miss_cause="unknown" if i else None)))
                for _ in range(usage_per_request):
                    await store.record_usage(
                        s, application_id="cache-rep", request_id=rid, model="ep-a",
                        provider="onprem", tier="cheap", prompt_tokens=1,
                        completion_tokens=1, total_tokens=2, cost_usd=0.25,
                        baseline_usd=0.0, latency_ms=1.0, sensitivity="public",
                        onprem_only=False, prompt_cache_saved_usd=0.5)
            await s.commit()
    c.portal.call(go)


def test_report_adds_every_usage_row_of_a_request():
    from tests.onboarding.harness import conformance_client, onboard
    with conformance_client() as c:
        onboard(c, "cache-rep")
        _seed_report(c, 2, usage_per_request=2)
        r = c.get("/admin/applications/cache-rep/cache-report",
                  params={"key": "sess-r", "kind": "session"})
    assert r.status_code == 200, r.text
    rep = r.json()
    assert rep["cost_usd"] == pytest.approx(4 * 0.25)
    assert rep["realised_saving_usd"] == pytest.approx(4 * 0.5)
    assert rep["truncated"] is False and rep["rows"] == 2


def test_report_says_when_it_is_truncated(monkeypatch):
    from app.api import admin_routes
    from tests.onboarding.harness import conformance_client, onboard
    monkeypatch.setattr(admin_routes, "CACHE_REPORT_MAX_ROWS", 3)
    with conformance_client() as c:
        onboard(c, "cache-rep")
        _seed_report(c, 5)
        first = c.get("/admin/applications/cache-rep/cache-report",
                      params={"key": "sess-r", "kind": "session"}).json()
        second = c.get("/admin/applications/cache-rep/cache-report",
                       params={"key": "sess-r", "kind": "session",
                               "offset": first["next_offset"]}).json()
    assert first["truncated"] is True and first["rows"] == 3 and first["next_offset"] == 3
    assert first["calls"] == 3
    assert second["truncated"] is False and second["rows"] == 2
    assert second["next_offset"] is None
