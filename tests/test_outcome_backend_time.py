"""B66 item 9: `backend_ms` and `request_started_at` on `routing_outcomes`.

`backend_ms` is the SERVED backend call's own duration -- the attempt that
produced the answer, as the backend adapter timed it -- never RouteForge's own
steps, a failed attempt or an earlier escalated call. NULL on a semantic-cache
hit and on any row with no served call. `request_started_at` is when the
request entered RouteForge. Both are content-free (a count of milliseconds and
a timestamp).

The builder tests pin the semantics; the HTTP tests (consumer-contract style:
the real `/v1/chat/completions` stack and a fake backend that takes a known
time) pin that the figures are what a client's call really cost.
"""
from __future__ import annotations

import asyncio
import datetime as dt
import time
from contextlib import contextmanager

from fastapi.testclient import TestClient
from sqlalchemy import DateTime, Integer, select

from app.apps.models import RoutingOutcome
from app.apps.outcomes import build_failure_outcome, build_ok_outcome
from app.gateway.backends import litellm_backend
from app.main import create_app

DEMO = {"Authorization": "Bearer demo-key"}
#: A realistic turn, not "hi": the column must not depend on the prompt.
BODY = {"messages": [
    {"role": "system", "content": "You summarise support tickets for the on-call engineer."},
    {"role": "user", "content": "Ticket 4471: the nightly export job failed twice with a "
                                "timeout writing to the reporting bucket. Summarise it."}]}
STARTED = dt.datetime(2026, 12, 25, 9, 30, 0, 123000, tzinfo=dt.timezone.utc)


def _ok(trace: list[dict], **kw) -> dict:
    resp = {"trace_id": "t", "usage": {"prompt_tokens": 10, "completion_tokens": 5},
            "cost": {"total_usd": 0.0}, "policy": {}, "trace": trace}
    return build_ok_outcome(resp, request_id="r", application_id="a", outcome_ctx={},
                            routing_policy_version="v", workload=None, workload_source="none",
                            **kw)


def _router(model: str, latency: float, hop: int) -> dict:
    return {"step": "router", "chosen": model, "chosen_tier": "cheap", "latency_ms": latency,
            "hop_index": hop}


GATE = {"step": "gate", "latency_ms": 40.0, "hop_index": 0}


# --- the builder ----------------------------------------------------------

def test_a_served_row_carries_the_served_calls_own_time_not_routeforges():
    row = _ok([GATE, _router("m", 812.6, 1), {"step": "verify", "latency_ms": 7.0,
                                              "required": False}],
              request_started_at=STARTED)
    assert row["backend_ms"] == 812            # rounded down: never above latency_ms
    assert row["latency_ms"] == 40.0 + 812.6 + 7.0
    assert row["request_started_at"] == STARTED


def test_after_a_failover_only_the_served_attempt_counts():
    failed = {"step": "gateway", "chosen": None, "attempted": "a", "latency_ms": 0.0,
              "scoring": {"candidates": [{"name": "a"}]}, "hop_index": 1}
    assert _ok([GATE, failed, _router("b", 300.0, 2)])["backend_ms"] == 300


def test_after_an_escalation_the_answer_is_the_last_served_call():
    assert _ok([GATE, _router("cheap", 200.0, 1), _router("big", 900.4, 2)])["backend_ms"] == 900


def test_a_cache_hit_has_no_backend_time():
    row = _ok([GATE, {"step": "cache", "hit": True, "latency_ms": 3.0}],
              request_started_at=STARTED)
    assert row["backend_ms"] is None
    assert row["request_started_at"] == STARTED


def test_a_row_written_without_a_start_leaves_it_null():
    assert _ok([GATE, _router("m", 5.0, 1)])["request_started_at"] is None


def test_failure_rows_have_no_backend_time_unless_a_call_was_served():
    common = dict(request_id="r", application_id="a", outcome_ctx={},
                  routing_policy_version="v", endpoint_registry_version=None,
                  workload=None, workload_source="none", request_started_at=STARTED)
    failed = {"step": "gateway", "chosen": None, "attempted": "a", "latency_ms": 0.0,
              "scoring": {"candidates": [{"name": "a"}]}, "hop_index": 1}
    backend_failed = build_failure_outcome(status="backend_failed", routing_trace=[failed],
                                           latency_ms=1500.0, **common)
    assert backend_failed["backend_ms"] is None
    assert backend_failed["request_started_at"] == STARTED
    assert build_failure_outcome(status="no_eligible", **common)["backend_ms"] is None
    # verify_failed: a model WAS served, then step 9 refused the answer.
    served = build_failure_outcome(
        status="verify_failed", trace=[GATE, _router("m", 420.0, 1),
                                       {"step": "verify", "required": True, "passed": False}],
        **common)
    assert served["backend_ms"] == 420


def test_the_columns_are_a_nullable_count_and_a_timestamp():
    cols = RoutingOutcome.__table__.columns
    assert isinstance(cols["backend_ms"].type, Integer) and cols["backend_ms"].nullable
    started = cols["request_started_at"].type
    assert isinstance(started, DateTime) and started.timezone
    assert cols["request_started_at"].nullable


# --- through /v1/chat/completions ------------------------------------------

@contextmanager
def _client():
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        yield c


def _rows(c: TestClient) -> dict[str, RoutingOutcome]:
    async def go():
        async with c.app.state.db.session() as session:
            return list((await session.execute(select(RoutingOutcome))).scalars())
    return {r.request_id: r for r in c.portal.call(go)}


def _utc(value: dt.datetime) -> dt.datetime:
    return value if value.tzinfo else value.replace(tzinfo=dt.timezone.utc)


def _slow_backend(monkeypatch, delays: list[float], *, fail_first: bool = False) -> list[str]:
    """Each call waits `delays[i]` seconds inside the backend call; with
    `fail_first`, the first call then fails (a connection refused)."""
    real = litellm_backend._acompletion
    seen: list[str] = []

    async def _timed(model, call):
        seen.append(model)
        await asyncio.sleep(delays[min(len(seen), len(delays)) - 1])
        if fail_first and len(seen) == 1:
            raise RuntimeError("connection refused")
        return await real(model, call)

    monkeypatch.setattr(litellm_backend, "_acompletion", _timed)
    return seen


def test_a_served_request_records_its_backend_time_and_its_start(monkeypatch):
    _slow_backend(monkeypatch, [0.25])
    with _client() as c:
        before = dt.datetime.now(dt.timezone.utc)
        r = c.post("/v1/chat/completions", headers=DEMO, json=BODY)
        after = dt.datetime.now(dt.timezone.utc)
        assert r.status_code == 200, r.text
        row = _rows(c)[r.json()["id"]]
    assert row.status == "ok" and row.chosen == r.json()["model"]
    assert 250 <= row.backend_ms <= row.latency_ms
    assert row.backend_ms < 250 + 200          # the call's own wait, nothing else of note
    started = _utc(row.request_started_at)
    assert before - dt.timedelta(milliseconds=5) <= started <= _utc(row.ts) <= after


def test_a_cache_hit_has_a_start_and_no_backend_time(monkeypatch):
    monkeypatch.setenv("SP_SEMANTIC_CACHE", "on")
    with _client() as c:
        first = c.post("/v1/chat/completions", headers=DEMO, json=BODY)
        second = c.post("/v1/chat/completions", headers=DEMO, json=BODY)
        assert first.status_code == 200 and second.status_code == 200
        rows = _rows(c)
    miss, hit = rows[first.json()["id"]], rows[second.json()["id"]]
    assert miss.cache_hit is False and miss.backend_ms is not None
    assert hit.cache_hit is True and hit.backend_ms is None
    assert hit.request_started_at is not None


def test_a_failover_row_measures_the_served_attempt_only(monkeypatch):
    seen = _slow_backend(monkeypatch, [0.4, 0.1], fail_first=True)
    with _client() as c:
        t0 = time.monotonic()
        r = c.post("/v1/chat/completions", headers=DEMO, json=BODY)
        wall_ms = (time.monotonic() - t0) * 1000
        assert r.status_code == 200, r.text
        row = _rows(c)[r.json()["id"]]
    assert len(row.attempts) == 2 and row.chosen == seen[-1] == r.json()["model"]
    assert 100 <= row.backend_ms < 400          # not the failed 400 ms attempt
    assert row.backend_ms <= row.latency_ms
    assert wall_ms >= 500                         # both waits really happened


def test_a_backend_failure_row_has_a_start_and_no_backend_time(monkeypatch):
    async def _refuse(model, call):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(litellm_backend, "_acompletion", _refuse)
    with _client() as c:
        r = c.post("/v1/chat/completions", headers=DEMO, json=BODY)
        assert r.status_code >= 500, r.text
        rows = list(_rows(c).values())
    assert [row.status for row in rows] == ["backend_failed"]
    assert rows[0].backend_ms is None and rows[0].request_started_at is not None


# --- the export -------------------------------------------------------------

def test_the_export_carries_both_columns_with_an_explicit_utc_offset(client):
    """`request_started_at` is exported like `ts` (ISO-8601 with an offset on
    either backend); a pre-column row exports both as null."""
    from app.apps import store as apps_store
    from tests.test_admin_api import _login

    async def go():
        async with client.app.state.db.session() as s:
            await apps_store.write_outcome(s, dict(
                request_id="new", application_id="A", status="ok", chosen="onprem/m",
                cost_usd=0.0, latency_ms=900.0, prompt_tokens=5, completion_tokens=5,
                backend_ms=812, request_started_at=STARTED))
            await apps_store.write_outcome(s, dict(
                request_id="old", application_id="A", status="ok", chosen="onprem/m",
                cost_usd=0.0, latency_ms=900.0, prompt_tokens=5, completion_tokens=5))
            await s.commit()
    asyncio.run(go())
    _login(client)
    import json
    lines = {line["outcome"]["request_id"]: line["outcome"]
             for line in map(json.loads, client.get("/admin/outcomes/export").text.splitlines())}
    assert lines["new"]["backend_ms"] == 812
    assert lines["new"]["request_started_at"] == "2026-12-25T09:30:00.123000+00:00"
    assert dt.datetime.fromisoformat(lines["new"]["request_started_at"]) == STARTED
    assert lines["old"]["backend_ms"] is None and lines["old"]["request_started_at"] is None


# --- streamed requests (review fix round 1) ----------------------------------

def _stream_rows(c: TestClient, headers: dict) -> tuple[str, list[RoutingOutcome]]:
    with c.stream("POST", "/v1/chat/completions", headers=headers,
                  json={**BODY, "stream": True}) as r:
        assert r.status_code == 200
        body = "".join(r.iter_text())
    return body, list(_rows(c).values())


def test_a_stream_unverified_request_records_backend_time_and_start(monkeypatch):
    """A real-token stream: `backend_ms` is the time the backend stream was
    open (`generate_stream`), set and never above `latency_ms`."""
    from tests.onboarding.harness import install_dual_fake, onboard
    install_dual_fake(monkeypatch)
    with _client() as c:
        app = onboard(c, "oc-bt-stream", stream_mode="stream_unverified")
        body, rows = _stream_rows(c, app.headers)
    assert "data:" in body
    assert [row.status for row in rows] == ["ok"]
    row = rows[0]
    assert row.verify_mode == "waived_stream"
    assert row.backend_ms is not None and row.backend_ms <= row.latency_ms
    assert row.request_started_at is not None


def test_a_keepalive_streamed_request_records_backend_time_and_start(monkeypatch):
    from tests.onboarding.harness import onboard
    real = litellm_backend.acompletion

    async def _slow(**kw):
        await asyncio.sleep(0.15)
        return await real(**kw)

    monkeypatch.setattr(litellm_backend, "acompletion", _slow)
    with _client() as c:
        app = onboard(c, "oc-bt-keepalive", stream_mode="verified_then_stream")
        s = c.app.state.settings
        c.app.state.settings = s.model_copy(update={
            "serving": s.serving.model_copy(update={"stream_keepalive_s": 0.05})})
        body, rows = _stream_rows(c, app.headers)
    assert body.startswith(": keepalive")
    assert [row.status for row in rows] == ["ok"]
    row = rows[0]
    assert row.backend_ms is not None and 150 <= row.backend_ms <= row.latency_ms
    assert row.request_started_at is not None
