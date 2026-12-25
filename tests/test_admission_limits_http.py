"""B59 at the HTTP boundary: per-app `max_tpm` / `max_concurrent` / `max_rpm`
through `/v1/chat/completions`.

Contract a client relies on: an over-limit request is a 429 the stock OpenAI
SDK parses as `RateLimitError`, with `Retry-After`; a limiter store failure is
a 503 (fail closed); an app with no limit is untouched. And the operator's: a
concurrency slot is released on EVERY exit path (a leak is an outage), and
two replicas on one database share one limit.
"""
from __future__ import annotations

import asyncio
import json

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.apps import store
from app.apps.models import AdmissionLease, UsageRecord
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests._litellm_fake import make_streaming_acompletion
from tests.conftest import v1_error
from tests.onboarding.harness import conformance_client, onboard, set_policy_direct

_HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def _in_flight(c: TestClient, app_id: str) -> int:
    return c.portal.call(c.app.state.admission.in_flight, app_id)


def _rows(c: TestClient, model, **where):
    async def go():
        from sqlalchemy import select
        async with c.app.state.db.session() as s:
            stmt = select(model)
            for k, v in where.items():
                stmt = stmt.where(getattr(model, k) == v)
            return list((await s.execute(stmt)).scalars().all())
    return c.portal.call(go)


def _sdk(client, token: str):
    openai = pytest.importorskip("openai")
    oc = openai.OpenAI(base_url="http://testserver/v1", api_key=token,
                       http_client=client, max_retries=0)
    oc._client = client
    return oc


# --- the wire contract ------------------------------------------------------

def test_sdk_parses_a_concurrency_429_with_retry_after():
    openai = pytest.importorskip("openai")
    with conformance_client() as c:
        app = onboard(c, "adm-sdk", max_concurrent=1)
        lim = c.app.state.admission
        from app.apps.admission import AdmissionLimits
        held = c.portal.call(lambda: lim.admit("adm-sdk", "req-held",
                                               AdmissionLimits(max_concurrent=1), tokens=1))
        token = app.headers["Authorization"].removeprefix("Bearer ")
        with pytest.raises(openai.RateLimitError) as ei:
            _sdk(c, token).chat.completions.create(
                model="auto", messages=[{"role": "user", "content": "hi"}])
        c.portal.call(held.release)
    assert ei.value.code == "rate_limit_exceeded"
    assert ei.value.type == "rate_limit_error"
    assert ei.value.response.headers["retry-after"] == "1"
    assert "max_concurrent" in ei.value.message


def test_tpm_429_has_retry_after_and_names_the_limit():
    with conformance_client() as c:
        app = onboard(c, "adm-tpm", max_tpm=50)
        big = {"model": "auto", "messages": [{"role": "user", "content": "x" * 400}]}
        r = app.chat(big)    # ~100 estimated tokens > 50: can never fit
    assert r.status_code == 429
    err = v1_error(r)
    assert err["code"] == "rate_limit_exceeded" and err["type"] == "rate_limit_error"
    assert "max_tpm" in err["message"]
    assert r.headers["retry-after"] == "60"


def test_tpm_counts_a_large_response_format_schema():
    """B59 via B82's review: a short message with a huge `response_format`
    schema is still a large prompt upstream -- it must not slip under
    `max_tpm`."""
    schema = {"type": "json_schema", "json_schema": {
        "name": "big", "schema": {"type": "object", "description": "word " * 400}}}
    with conformance_client() as c:
        app = onboard(c, "adm-tpm-rf", max_tpm=50)
        r = app.chat({**_HI, "response_format": schema})
    assert r.status_code == 429, r.text
    assert "max_tpm" in v1_error(r)["message"]
    assert r.headers["retry-after"] == "60"


def test_max_rpm_still_429s_with_retry_after():
    with conformance_client() as c:
        app = onboard(c, "adm-rpm", max_rpm=1)
        assert app.chat(_HI).status_code == 200
        r = app.chat(_HI)
    assert r.status_code == 429 and "rate limit" in v1_error(r)["message"]
    assert 1 <= int(r.headers["retry-after"]) <= 60


def test_rejection_writes_a_rate_limited_usage_row_and_a_metric():
    from app.obs import metrics
    if not metrics.AVAILABLE:
        pytest.skip("observability extra not installed")
    from prometheus_client import REGISTRY
    before = REGISTRY.get_sample_value(
        "routeforge_admission_rejected_total", {"limit": "rpm"}) or 0.0
    with conformance_client() as c:
        app = onboard(c, "adm-row", max_rpm=1)
        app.chat(_HI)
        assert app.chat(_HI).status_code == 429
        rows = _rows(c, UsageRecord, application_id="adm-row", status="rejected")
    assert [r.reason for r in rows] == ["rate_limited"]
    assert rows[0].total_tokens == 0 and rows[0].cost_usd == 0.0
    after = REGISTRY.get_sample_value(
        "routeforge_admission_rejected_total", {"limit": "rpm"})
    assert after == before + 1


def test_limiter_store_error_fails_closed_with_503():
    with conformance_client() as c:
        app = onboard(c, "adm-down", max_concurrent=5)

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        c.app.state.admission._db = Broken()
        r = app.chat(_HI)
    assert r.status_code == 503
    err = v1_error(r)
    assert err["code"] == "admission_unavailable" and err["type"] == "server_error"
    assert r.headers["retry-after"] == "5"


def test_an_app_without_limits_never_touches_the_limiter(monkeypatch):
    """Unset limits = today's behaviour: the limiter is never called, no
    ledger row is written, and the response object is not wrapped."""
    calls = []

    async def spy(*a, **kw):
        calls.append(1)
        raise AssertionError("limiter called for an unlimited app")

    returned = []
    real = routes._serve_admitted

    async def capture(*a, **kw):
        out = await real(*a, **kw)
        returned.append(type(out))
        return out

    monkeypatch.setattr(routes, "_serve_admitted", capture)
    with conformance_client() as c:
        monkeypatch.setattr(c.app.state.admission, "admit", spy)
        app = onboard(c, "adm-none")
        r = app.chat(_HI)
        rows = _rows(c, AdmissionLease)
    assert r.status_code == 200 and calls == [] and rows == []
    assert "retry-after" not in r.headers
    assert returned == [dict]


# --- release on every exit path ----------------------------------------------

def _limited(c, app_id: str, **policy):
    return onboard(c, app_id, max_concurrent=1, **policy)


def _assert_released_and_next_admitted(c, app):
    assert _in_flight(c, app.app_id) == 0
    rows = _rows(c, AdmissionLease, application_id=app.app_id)
    assert rows and all(r.released_at is not None for r in rows)


def test_release_after_a_served_request():
    with conformance_client() as c:
        app = _limited(c, "adm-ok")
        assert app.chat(_HI).status_code == 200
        _assert_released_and_next_admitted(c, app)
        assert app.chat(_HI).status_code == 200


def test_release_after_a_backend_failure(monkeypatch):
    async def boom(**kw):
        raise RuntimeError("backend exploded")
    monkeypatch.setattr(litellm_backend, "acompletion", boom)
    with conformance_client() as c:
        app = _limited(c, "adm-502")
        r = app.chat(_HI)
        assert r.status_code >= 500
        _assert_released_and_next_admitted(c, app)


def test_release_after_an_unhandled_error(monkeypatch):
    with conformance_client() as c:
        app = _limited(c, "adm-500")

        async def explode(*a, **kw):
            raise ZeroDivisionError("bug")
        monkeypatch.setattr(c.app.state.pipeline, "run", explode)
        r = app.chat(_HI)
        assert r.status_code == 500
        _assert_released_and_next_admitted(c, app)


def test_release_after_a_policy_rejection():
    with conformance_client() as c:
        app = _limited(c, "adm-422", allowed_models=["local-8b"])
        r = app.chat({**_HI, "model": "local-32b"})
        assert 400 <= r.status_code < 500
        _assert_released_and_next_admitted(c, app)


def test_release_after_a_daily_budget_refusal():
    with conformance_client() as c:
        app = _limited(c, "adm-budget", max_spend_usd_per_day=0.5)

        async def spend():
            async with c.app.state.db.session() as s:
                await store.record_usage(
                    s, application_id="adm-budget", request_id="seed", model="local-8b",
                    provider="onprem", tier="cheap", prompt_tokens=1, completion_tokens=1,
                    total_tokens=2, cost_usd=1.0, baseline_usd=1.0, latency_ms=1.0,
                    sensitivity="public", onprem_only=False)
                await s.commit()
        c.portal.call(spend)
        r = app.chat(_HI)
        assert r.status_code == 429 and "daily budget" in v1_error(r)["message"]
        _assert_released_and_next_admitted(c, app)


def test_release_after_a_client_disconnect(monkeypatch):
    async def gone(task, *_a, **_kw):
        task.cancel()
        raise routes.ClientDisconnected()
    monkeypatch.setattr(routes, "_await_unless_disconnected", gone)
    with conformance_client() as c:
        app = _limited(c, "adm-499")
        r = app.chat(_HI)
        assert r.status_code == 499
        _assert_released_and_next_admitted(c, app)


def _stream(app, body=None):
    return app.client.post("/v1/chat/completions", headers=app.headers,
                           json={**(body or _HI), "stream": True})


def test_release_after_verified_then_stream():
    with conformance_client() as c:
        app = _limited(c, "adm-vts", stream_mode="verified_then_stream")
        r = _stream(app)
        assert r.status_code == 200 and "[DONE]" in r.text
        _assert_released_and_next_admitted(c, app)


def test_release_after_stream_unverified_end(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_streaming_acompletion(["a", "b"]))
    with conformance_client() as c:
        app = _limited(c, "adm-su", stream_mode="stream_unverified")
        r = _stream(app)
        assert r.status_code == 200 and "[DONE]" in r.text
        _assert_released_and_next_admitted(c, app)


def test_release_after_incremental_verify_end(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_streaming_acompletion(["a", "b"]))
    with conformance_client() as c:
        app = _limited(c, "adm-iv", stream_mode="incremental_verify")
        r = _stream(app)
        assert r.status_code == 200 and "[DONE]" in r.text
        _assert_released_and_next_admitted(c, app)


def test_release_after_a_mid_stream_backend_failure(monkeypatch):
    async def broken_stream(**kw):
        if not kw.get("stream"):
            raise RuntimeError("no")

        async def gen():
            from tests._litellm_fake import _FakeStreamChunk
            yield _FakeStreamChunk(content="par")
            raise RuntimeError("backend died mid-stream")
        return gen()
    monkeypatch.setattr(litellm_backend, "acompletion", broken_stream)
    with conformance_client() as c:
        app = _limited(c, "adm-midfail", stream_mode="stream_unverified")
        r = _stream(app)
        assert r.status_code == 200 and "error" in r.text
        _assert_released_and_next_admitted(c, app)


def test_release_after_a_keepalive_stream(monkeypatch):
    async def slow(**kw):
        await asyncio.sleep(0.3)
        from tests._litellm_fake import make_response
        return make_response(content="late")
    monkeypatch.setattr(litellm_backend, "acompletion", slow)
    with conformance_client() as c:
        c.app.state.settings.serving.stream_keepalive_s = 0.05
        app = _limited(c, "adm-ka", stream_mode="verified_then_stream")
        r = _stream(app)
        assert r.status_code == 200 and "[DONE]" in r.text
        _assert_released_and_next_admitted(c, app)


def test_stream_response_releases_when_the_client_aborts_mid_body():
    """The ASGI send fails after the first body chunk (a client that went
    away): the slot is still released."""
    from app.apps.admission import AdmissionLimits
    from starlette.responses import StreamingResponse

    with conformance_client() as c:
        onboard(c, "adm-abort")
        lim = c.app.state.admission

        async def go(fail_on: str):
            t = await lim.admit("adm-abort", f"req-abort-{fail_on}",
                                AdmissionLimits(max_concurrent=1), tokens=1)

            async def body():
                yield "data: 1\n\n"
                yield "data: 2\n\n"
            resp = routes._release_when_sent(
                StreamingResponse(body(), media_type="text/event-stream"), t,
                c.app.state.admission_pending)

            async def receive():
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def send(msg):
                if msg["type"] == fail_on:
                    raise OSError("client gone")
            with pytest.raises(Exception):
                await resp({"type": "http", "asgi": {"spec_version": "2.4"}},
                           receive, send)
            return await lim.in_flight("adm-abort")

        assert c.portal.call(go, "http.response.body") == 0
        # Failing before the body iterator ever started (never iterated).
        assert c.portal.call(go, "http.response.start") == 0


# --- shared across replicas ----------------------------------------------------

def test_two_replicas_share_one_max_rpm(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}")
    with TestClient(create_app()) as a, TestClient(create_app()) as b:
        app_a = onboard(a, "adm-shared", max_rpm=2)
        from tests.onboarding.harness import OnboardedApp
        app_b = OnboardedApp(b, "adm-shared", app_a.headers)
        assert app_a.chat(_HI).status_code == 200
        assert app_b.chat(_HI).status_code == 200
        assert app_a.chat(_HI).status_code == 429
        assert app_b.chat(_HI).status_code == 429


def test_two_replicas_share_one_max_concurrent(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}")
    from app.apps.admission import AdmissionLimits
    with TestClient(create_app()) as a, TestClient(create_app()) as b:
        app_a = onboard(a, "adm-shared-c", max_concurrent=1)
        from tests.onboarding.harness import OnboardedApp
        app_b = OnboardedApp(b, "adm-shared-c", app_a.headers)
        held = a.portal.call(lambda: a.app.state.admission.admit(
            "adm-shared-c", "req-held-a", AdmissionLimits(max_concurrent=1), tokens=1))
        assert app_b.chat(_HI).status_code == 429
        a.portal.call(held.release)
        assert app_b.chat(_HI).status_code == 200


def test_tpm_reconciles_to_the_metered_tokens():
    """Charged the estimate at admission, then the usage row's total."""
    with conformance_client() as c:
        app = onboard(c, "adm-reconcile", max_tpm=100_000)
        body = {"model": "auto", "messages": [{"role": "user", "content": "y " * 2000}]}
        assert app.chat(body).status_code == 200
        lease = _rows(c, AdmissionLease, application_id="adm-reconcile")[0]
        usage = _rows(c, UsageRecord, application_id="adm-reconcile")[0]
    assert lease.tokens == usage.total_tokens


def test_tpm_admission_charge_follows_the_cost_estimate_stance(monkeypatch):
    """B64 x B59: the TPM charge at admission is RouteForge's own count when
    conservative, and the endpoint's calibrated estimate when calibrated (the
    same estimator the router's budget check uses). Release is stubbed out so
    the charge, not the reconciled total, is what the ledger shows."""
    from app.apps.admission import AdmissionTicket
    from app.routing.calibration import fit_endpoint

    async def keep(self):
        self.released = True
    monkeypatch.setattr(AdmissionTicket, "release", keep)
    body = {"model": "local-8b", "messages": [{"role": "user", "content": "z" * 4000}]}
    with conformance_client() as c:
        c.app.state.cost_calibration.replace(
            {("adm-cal", "local-8b"): fit_endpoint([(1000, 650)] * 30),
             ("adm-cons", "local-8b"): fit_endpoint([(1000, 650)] * 30)})
        cons = onboard(c, "adm-cons", max_tpm=100_000)
        cal = onboard(c, "adm-cal", max_tpm=100_000, cost_estimate_stance="calibrated")
        assert cons.chat(body).status_code == 200
        assert cal.chat(body).status_code == 200
        charged = {r.application_id: r.tokens for r in _rows(c, AdmissionLease)}
    assert charged == {"adm-cons": 1000, "adm-cal": 650}


@pytest.mark.parametrize("params,output", [
    ({}, 0),                                   # no cap sent: no output charge
    ({"max_tokens": 500}, 500),
    ({"max_completion_tokens": 700, "max_tokens": 50}, 700),
    ({"max_tokens": 100_000}, 8192),           # bounded: ADMISSION_OUTPUT_CAP
])
def test_tpm_admission_charges_a_bounded_output_estimate(monkeypatch, params, output):
    from app.apps.admission import AdmissionTicket

    async def keep(self):
        self.released = True
    monkeypatch.setattr(AdmissionTicket, "release", keep)
    body = {"model": "auto", "messages": [{"role": "user", "content": "z" * 4000}], **params}
    with conformance_client() as c:
        app = onboard(c, "adm-out", max_tpm=1_000_000)
        assert app.chat(body).status_code == 200
        lease = _rows(c, AdmissionLease, application_id="adm-out")[0]
    assert lease.tokens == 1000 + output
