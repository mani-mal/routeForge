"""B82 at the HTTP boundary: a token issued with `max_spend_usd`.

Contract a client relies on: a request that does not fit the token's cap is a
429 the stock OpenAI SDK parses as `RateLimitError` with code
`insufficient_quota`; a permanent refusal says `x-should-retry: false`; a
ledger failure is a 503 (fail closed); a token with no cap is untouched. And
the operator's: the reservation settles to the meter on every exit path, the
spend is visible on the token, and two replicas on one database share one cap.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.apps.credential_cap import CREDENTIAL_OUTPUT_BOUND
from app.apps.models import CredentialReservation, CredentialSpend, UsageRecord
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests._litellm_fake import make_streaming_acompletion
from tests.conftest import v1_error
from tests.onboarding.harness import (
    OnboardedApp, add_model, conformance_client, disable_seeded_models, onboard,
)

_HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def _issue(c: TestClient, app_id: str, cap: float | None, **extra) -> tuple[OnboardedApp, str]:
    body = {"name": "capped", **extra}
    if cap is not None:
        body["max_spend_usd"] = cap
    r = c.post(f"/admin/applications/{app_id}/tokens", json=body)
    assert r.status_code in (200, 201), r.text
    return (OnboardedApp(c, app_id, {"Authorization": f"Bearer {r.json()['token']}"}),
            r.json()["id"])


def _token_row(c: TestClient, app_id: str, token_id: str) -> dict:
    r = c.get(f"/admin/applications/{app_id}")
    assert r.status_code == 200, r.text
    return next(t for t in r.json()["tokens"] if t["id"] == token_id)


def _rows(c: TestClient, model, **where):
    async def go():
        from sqlalchemy import select
        async with c.app.state.db.session() as s:
            stmt = select(model)
            for k, v in where.items():
                stmt = stmt.where(getattr(model, k) == v)
            return list((await s.execute(stmt)).scalars().all())
    return c.portal.call(go)


def _seed_spent(c: TestClient, token_id: str, spent: float) -> None:
    async def go():
        async with c.app.state.db.session() as s:
            s.add(CredentialSpend(token_id=token_id, spent_usd=spent, seq=1))
            await s.commit()
    c.portal.call(go)


def _sdk(client, token: str):
    openai = pytest.importorskip("openai")
    oc = openai.OpenAI(base_url="http://testserver/v1", api_key=token,
                       http_client=client, max_retries=0)
    oc._client = client
    return oc


def _priced(c: TestClient, price_in=1.0, price_out=2.0) -> None:
    disable_seeded_models(c)
    add_model(c, "capm", tier="cheap", price_input=price_in, price_output=price_out)


# --- issue + visibility ----------------------------------------------------------

def test_issue_returns_and_lists_the_cap_with_zero_spend():
    with conformance_client() as c:
        onboard(c, "cap-issue")
        r = c.post("/admin/applications/cap-issue/tokens",
                   json={"name": "attempt-1", "max_spend_usd": 2.5})
        assert r.status_code in (200, 201) and r.json()["max_spend_usd"] == 2.5
        row = _token_row(c, "cap-issue", r.json()["id"])
    assert row["max_spend_usd"] == 2.5
    assert row["spent_usd"] == 0.0 and row["reserved_usd"] == 0.0


@pytest.mark.parametrize("bad", [0, -1, 2_000_000, "x"])
def test_invalid_caps_are_refused(bad):
    with conformance_client() as c:
        onboard(c, "cap-bad")
        r = c.post("/admin/applications/cap-bad/tokens",
                   json={"name": "t", "max_spend_usd": bad})
    assert r.status_code == 422


def test_a_served_request_settles_to_its_metered_cost():
    with conformance_client() as c:
        onboard(c, "cap-ok")
        _priced(c)
        app, tid = _issue(c, "cap-ok", 5.0)
        r = app.chat({**_HI, "max_tokens": 50})
        assert r.status_code == 200, r.text
        usage = _rows(c, UsageRecord, application_id="cap-ok", status="ok")
        row = _token_row(c, "cap-ok", tid)
        left = _rows(c, CredentialReservation, token_id=tid)
    assert usage and usage[0].cost_usd > 0
    assert row["spent_usd"] == pytest.approx(usage[0].cost_usd)
    assert row["reserved_usd"] == 0.0 and left == []


# --- the wire contract -------------------------------------------------------------

def test_sdk_parses_an_exhausted_cap_as_insufficient_quota():
    openai = pytest.importorskip("openai")
    with conformance_client() as c:
        onboard(c, "cap-sdk")
        _priced(c)
        _app, tid = _issue(c, "cap-sdk", 1.0)
        _seed_spent(c, tid, 1.0)
        token = _app.headers["Authorization"].removeprefix("Bearer ")
        with pytest.raises(openai.RateLimitError) as ei:
            _sdk(c, token).chat.completions.create(
                model="auto", messages=[{"role": "user", "content": "hi"}])
        rows = _rows(c, UsageRecord, application_id="cap-sdk", status="rejected")
    assert ei.value.code == "insufficient_quota"
    assert ei.value.type == "insufficient_quota"
    assert ei.value.response.status_code == 429
    assert ei.value.response.headers["x-should-retry"] == "false"
    assert "retry-after" not in ei.value.response.headers
    assert "max_spend_usd" in ei.value.message
    assert [r.reason for r in rows] == ["credential_cap"]
    assert rows[0].cost_usd == 0.0


def test_in_flight_reservations_429_with_retry_after():
    with conformance_client() as c:
        onboard(c, "cap-busy")
        _priced(c)
        app, tid = _issue(c, "cap-busy", 1.0)
        held = c.portal.call(lambda: c.app.state.credential_ledger.reserve(
            tid, "req-held", cap=1.0, amount=1.0 - 1e-9, floor=0.0))
        r = app.chat({**_HI, "max_tokens": 50})
        c.portal.call(held.release)
    assert r.status_code == 429
    err = v1_error(r)
    assert err["code"] == "insufficient_quota"
    assert r.headers["retry-after"] == "5"
    assert "x-should-retry" not in r.headers


def test_a_worst_case_larger_than_the_cap_is_refused_before_dispatch():
    with conformance_client() as c:
        onboard(c, "cap-big")
        _priced(c, price_in=1.0, price_out=1000.0)
        app, _tid = _issue(c, "cap-big", 0.01)
        r = app.chat({**_HI, "max_tokens": 4000})
    assert r.status_code == 429 and "max_tokens" in v1_error(r)["message"]
    assert r.headers["x-should-retry"] == "false"


def test_rejection_metric():
    from app.obs import metrics
    if not metrics.AVAILABLE:
        pytest.skip("observability extra not installed")
    from prometheus_client import REGISTRY
    labels = {"limit": "credential_spend"}
    before = REGISTRY.get_sample_value("routeforge_admission_rejected_total", labels) or 0.0
    with conformance_client() as c:
        onboard(c, "cap-metric")
        app, tid = _issue(c, "cap-metric", 1.0)
        _seed_spent(c, tid, 1.0)
        assert app.chat(_HI).status_code == 429
    assert REGISTRY.get_sample_value("routeforge_admission_rejected_total", labels) == before + 1


def test_ledger_error_fails_closed_with_503():
    with conformance_client() as c:
        onboard(c, "cap-down")
        app, _tid = _issue(c, "cap-down", 1.0)

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        c.app.state.credential_ledger._db = Broken()
        r = app.chat(_HI)
    assert r.status_code == 503
    assert v1_error(r)["code"] == "admission_unavailable"
    assert r.headers["retry-after"] == "5"


def test_an_uncapped_token_never_touches_the_ledger(monkeypatch):
    calls = []

    async def spy(*a, **kw):
        calls.append(1)
        raise AssertionError("ledger called for an uncapped token")

    returned = []
    real = routes._serve_admitted

    async def capture(*a, **kw):
        out = await real(*a, **kw)
        returned.append(type(out))
        return out
    monkeypatch.setattr(routes, "_serve_admitted", capture)
    with conformance_client() as c:
        monkeypatch.setattr(c.app.state.credential_ledger, "reserve", spy)
        app = onboard(c, "cap-none")
        r = app.chat(_HI)
        rows = _rows(c, CredentialSpend)
    assert r.status_code == 200 and calls == [] and rows == []
    assert returned == [dict]


# --- worst case ----------------------------------------------------------------

class _Req:
    def __init__(self, app):
        self.app = app


def _cp(req) -> int:
    """The credential worst case's prompt (conservative stance): the larger of
    the shared estimate and the request's client text in UTF-8 bytes."""
    return max(routes._admission_prompt_tokens(req), routes._credential_prompt_bytes(req))


@pytest.mark.parametrize("params,output", [
    ({"max_tokens": 300}, 300),
    # Both sent: the LARGER, so the bound covers whichever one the backend
    # honours (a parser differential must never shrink the reservation).
    ({"max_completion_tokens": 120, "max_tokens": 900}, 900),
    ({"max_completion_tokens": 900, "max_tokens": 120}, 900),
    ({"max_completion_tokens": 700}, 700),
    ({}, CREDENTIAL_OUTPUT_BOUND),
])
def test_worst_case_is_every_attempt_at_the_highest_reachable_price(params, output):
    from app.models import ChatRequest
    with conformance_client() as c:
        onboard(c, "cap-wc")
        _priced(c, price_in=1.0, price_out=2.0)
        add_model(c, "capm-mid", tier="mid", price_input=3.0, price_output=0.5)
        body = ChatRequest(**{**_HI, **params})
        view = c.portal.call(lambda: _policy_view(c, "cap-wc"))
        amount, floor, attempt, _guard = c.portal.call(
            routes._credential_worst_case, _Req(c.app), body, view, "cap-wc")
        s = c.app.state.settings.routing
    n = 1 + s.max_failover_attempts + s.max_escalations
    p = _cp(body)
    assert attempt == pytest.approx((p * 3.0 + output * 2.0) / 1e6)
    assert amount == pytest.approx(n * attempt)
    assert floor == pytest.approx(p * 3.0 / 1e6)


def test_worst_case_only_prices_what_the_app_can_reach():
    from app.models import ChatRequest
    with conformance_client() as c:
        onboard(c, "cap-scope", allowed_models=["capm"])
        _priced(c, price_in=1.0, price_out=2.0)
        add_model(c, "capm-pricey", tier="mid", price_input=50.0, price_output=90.0)
        body = ChatRequest(**{**_HI, "max_tokens": 10})
        view = c.portal.call(lambda: _policy_view(c, "cap-scope"))
        amount, _floor, _attempt, _guard = c.portal.call(
            routes._credential_worst_case, _Req(c.app), body, view, "cap-scope")
        s = c.app.state.settings.routing
    n = 1 + s.max_failover_attempts + s.max_escalations
    p = _cp(body)
    assert amount == pytest.approx(n * (p * 1.0 + 10 * 2.0) / 1e6)


async def _policy_view(c, app_id):
    from app.apps import store
    from app.apps.policy import policy_view_from
    async with c.app.state.db.session() as s:
        app = await store.get_application_with_policy(s, app_id)
        return policy_view_from(app)


# --- settlement on every exit path -----------------------------------------------

def _settled(c, app_id, tid):
    assert _rows(c, CredentialReservation, token_id=tid) == []
    return _token_row(c, app_id, tid)["spent_usd"]


def _attempt_usd(body: dict, price_in=1.0, price_out=2.0) -> float:
    from app.models import ChatRequest
    req = ChatRequest(**body)
    return (_cp(req) * price_in
            + routes._credential_output_tokens(req) * price_out) / 1e6


def _floor_usd(body: dict, price_in=1.0) -> float:
    from app.models import ChatRequest
    return _cp(ChatRequest(**body)) * price_in / 1e6


def _failed_calls(c, app_id) -> int:
    from app.apps.models import RoutingOutcome
    return sum(len(o.backend_errors or []) for o in _rows(c, RoutingOutcome,
                                                          application_id=app_id))


def test_a_call_that_fails_after_sending_keeps_its_full_attempt(monkeypatch):
    """A 5xx after the request went out: output cost unknown, so each failed
    call keeps prompt + output cap at the highest reachable prices."""
    async def boom(**kw):
        raise RuntimeError("backend exploded")
    monkeypatch.setattr(litellm_backend, "acompletion", boom)
    body = {**_HI, "max_tokens": 4000}
    with conformance_client() as c:
        onboard(c, "cap-502")
        _priced(c)
        app, tid = _issue(c, "cap-502", 5.0)
        r = app.chat(body)
        assert r.status_code >= 500
        spent = _settled(c, "cap-502", tid)
        failed = _failed_calls(c, "cap-502")
    assert failed >= 1
    assert spent == pytest.approx(failed * _attempt_usd(body))


def test_a_connect_error_keeps_only_the_prompt_floor(monkeypatch):
    """A failure that proves nothing was generated (never connected: B147)
    keeps the prompt-only floor per call, not the output part."""
    import httpx

    async def refused(**kw):
        raise httpx.ConnectError("connection refused")
    monkeypatch.setattr(litellm_backend, "acompletion", refused)
    body = {**_HI, "max_tokens": 4000}
    with conformance_client() as c:
        onboard(c, "cap-conn")
        _priced(c)
        app, tid = _issue(c, "cap-conn", 5.0)
        assert app.chat(body).status_code >= 500
        spent = _settled(c, "cap-conn", tid)
        failed = _failed_calls(c, "cap-conn")
    assert failed >= 1
    assert spent == pytest.approx(max(failed, 1) * _floor_usd(body))
    assert spent < _attempt_usd(body)


def test_a_failed_attempt_before_the_served_one_keeps_its_full_attempt(monkeypatch):
    """Failover: the first endpoint takes the request and fails (a 5xx, never
    metered), the second serves. The credential is charged the served call's
    metered cost plus one full attempt for the failed call."""
    from tests._litellm_fake import make_response

    class Upstream500(Exception):
        status_code = 500

    async def flaky(**kw):
        if kw["model"].endswith("capm"):
            raise Upstream500("upstream fell over")
        return make_response(content="ok")
    monkeypatch.setattr(litellm_backend, "acompletion", flaky)
    body = {**_HI, "max_tokens": 10}
    with conformance_client() as c:
        onboard(c, "cap-fo")
        _priced(c)
        add_model(c, "capm-peer", tier="cheap", price_input=1.0, price_output=2.0)
        app, tid = _issue(c, "cap-fo", 5.0)
        # The router may pick the peer first on some requests; over four
        # requests the flaky endpoint is tried (asserted below).
        for _ in range(4):
            r = app.chat(body)
            assert r.status_code == 200, r.text
        usage = _rows(c, UsageRecord, application_id="cap-fo", status="ok")
        spent = _settled(c, "cap-fo", tid)
        failed = _failed_calls(c, "cap-fo")
    assert failed >= 1, "the flaky endpoint was never tried"
    assert spent == pytest.approx(sum(u.cost_usd for u in usage)
                                  + failed * _attempt_usd(body))


def test_settles_to_zero_after_a_policy_rejection():
    with conformance_client() as c:
        onboard(c, "cap-422", allowed_models=["capm"])
        _priced(c)
        app, tid = _issue(c, "cap-422", 5.0)
        r = app.chat({**_HI, "model": "local-32b"})
        assert 400 <= r.status_code < 500
        assert _settled(c, "cap-422", tid) == 0.0


def test_settles_after_a_stream_ends(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_streaming_acompletion(["a", "b"]))
    with conformance_client() as c:
        onboard(c, "cap-stream", stream_mode="stream_unverified")
        _priced(c)
        app, tid = _issue(c, "cap-stream", 5.0)
        r = app.client.post("/v1/chat/completions", headers=app.headers,
                            json={**_HI, "stream": True, "max_tokens": 20})
        assert r.status_code == 200 and "[DONE]" in r.text
        spent = _settled(c, "cap-stream", tid)
        usage = _rows(c, UsageRecord, application_id="cap-stream")
    assert spent == pytest.approx(sum(u.cost_usd for u in usage))


def test_settles_after_a_client_disconnect(monkeypatch):
    async def gone(task, *_a, **_kw):
        task.cancel()
        raise routes.ClientDisconnected()
    monkeypatch.setattr(routes, "_await_unless_disconnected", gone)
    with conformance_client() as c:
        onboard(c, "cap-499")
        _priced(c)
        app, tid = _issue(c, "cap-499", 5.0)
        assert app.chat(_HI).status_code == 499
        _settled(c, "cap-499", tid)


def test_a_disconnect_mid_call_keeps_the_output_part_of_the_reservation(monkeypatch):
    """The client leaves while the backend call is in flight, with a large
    `max_tokens`: the provider may already be generating, so the dispatched
    call keeps its full attempt (prompt + 20 000 output tokens), not the
    prompt-only floor."""
    import asyncio

    in_flight = []

    async def slow(**kw):
        in_flight.append(True)
        await asyncio.sleep(5)
        raise AssertionError("never returns")
    monkeypatch.setattr(litellm_backend, "acompletion", slow)

    async def gone(task, *_a, **_kw):
        for _ in range(500):              # until the backend call is in flight
            if in_flight:
                break
            await asyncio.sleep(0.01)
        assert in_flight
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        raise routes.ClientDisconnected()
    monkeypatch.setattr(routes, "_await_unless_disconnected", gone)
    body = {**_HI, "max_tokens": 20_000}   # under the default per-request cap
    with conformance_client() as c:
        onboard(c, "cap-499-big")
        _priced(c)
        app, tid = _issue(c, "cap-499-big", 5.0)
        assert app.chat(body).status_code == 499
        spent = _settled(c, "cap-499-big", tid)
    assert spent == pytest.approx(_attempt_usd(body))
    assert spent > 20_000 * 2.0 / 1e6


def test_the_prompt_estimate_counts_every_client_field_sent_upstream():
    """`response_format`, `tool_choice`, `stop`, and a message's `name` and
    `tool_call_id` are client-controlled text the backend is sent (and bills):
    the worst-case prompt -- shared with B59's TPM charge -- counts them."""
    from app.models import ChatRequest
    base = ChatRequest(**_HI)
    schema = {"type": "json_schema", "json_schema": {
        "name": "big", "schema": {"type": "object", "description": "d " * 2000}}}
    grown = [
        ChatRequest(**{**_HI, "response_format": schema}),
        ChatRequest(**{**_HI, "tool_choice": {"type": "function",
                                              "function": {"name": "f" * 400}}}),
        ChatRequest(**{**_HI, "stop": ["s" * 400]}),
        ChatRequest(model="auto", messages=[
            {"role": "tool", "content": "hi", "tool_call_id": "c" * 400}]),
        ChatRequest(model="auto", messages=[
            {"role": "user", "content": "hi", "name": "n" * 400}]),
    ]
    p0 = routes._admission_prompt_tokens(base)
    for req in grown:
        assert routes._admission_prompt_tokens(req) >= p0 + 90, req


def test_an_app_admission_refusal_leaves_no_reservation():
    with conformance_client() as c:
        onboard(c, "cap-rpm", max_rpm=1)
        app, tid = _issue(c, "cap-rpm", 5.0)
        assert app.chat(_HI).status_code == 200
        assert app.chat(_HI).status_code == 429
        assert _rows(c, CredentialReservation, token_id=tid) == []


# --- shared across replicas ----------------------------------------------------

def test_two_replicas_share_one_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}")
    with TestClient(create_app()) as a, TestClient(create_app()) as b:
        onboard(a, "cap-shared")
        app_a, tid = _issue(a, "cap-shared", 1.0)
        app_b = OnboardedApp(b, "cap-shared", app_a.headers)
        held = a.portal.call(lambda: a.app.state.credential_ledger.reserve(
            tid, "req-held-a", cap=1.0, amount=1.0 - 1e-9, floor=0.0))
        r = app_b.chat({**_HI, "max_tokens": 5})
        assert r.status_code == 429 and v1_error(r)["code"] == "insufficient_quota"

        async def metered_free():
            from app.apps import store
            async with a.app.state.db.session() as s:
                await store.record_usage(
                    s, application_id="cap-shared", request_id="req-held-a", model="m",
                    provider="onprem", tier="cheap", prompt_tokens=1, completion_tokens=1,
                    total_tokens=2, cost_usd=0.0, baseline_usd=0.0, latency_ms=1.0,
                    sensitivity="public", onprem_only=False)
                await s.commit()
        a.portal.call(metered_free)
        a.portal.call(held.release)
        assert app_b.chat({**_HI, "max_tokens": 5}).status_code == 200


def test_the_prompt_estimate_counts_non_ascii_fields_conservatively():
    """Non-ASCII text in `response_format`, `stop` or a message `name` is
    counted at the larger of its UTF-8 bytes and its JSON-escaped form
    (`\\u00e9` is six characters): never fewer tokens than either. B59's TPM
    charge shares this count."""
    from app.models import ChatRequest
    text = "é" * 400            # 400 chars, 800 UTF-8 bytes, 2400 escaped chars
    p0 = routes._admission_prompt_tokens(ChatRequest(**_HI))
    for extra in (
        {"response_format": {"type": "json_schema",
                             "json_schema": {"name": "x", "description": text}}},
        {"stop": [text]},
        {"stop": text},
    ):
        got = routes._admission_prompt_tokens(ChatRequest(**{**_HI, **extra}))
        assert got - p0 >= 2400 // 4, extra
    named = ChatRequest(model="auto", messages=[
        {"role": "user", "content": "hi", "name": text}])
    assert routes._admission_prompt_tokens(named) - p0 >= 2400 // 4


# --- cancellation while the gateway frees the endpoint slot -----------------------

def _limited_capm(c, n=5):
    disable_seeded_models(c)
    add_model(c, "capm", tier="cheap", price_input=1.0, price_output=2.0)

    async def go():
        from app.apps.models import OnboardedModel
        async with c.app.state.db.session() as s:
            (await s.get(OnboardedModel, "capm")).max_concurrent = n
            await s.commit()
        await c.app.state.registry.refresh(c.app.state.db)
    c.portal.call(go)


def _cancel_during_slot_release(monkeypatch, c):
    """Cancel the pipeline task while the gateway awaits a slot release."""
    import asyncio
    releasing = []
    slots = c.app.state.endpoint_slots
    real = slots.release

    async def slow_release(slot):
        if slot is not None and not slot.released and not releasing:
            releasing.append(True)
            await asyncio.sleep(0.5)
        return await real(slot)
    monkeypatch.setattr(slots, "release", slow_release)

    async def gone(task, *_a, **_kw):
        for _ in range(500):
            if releasing:
                break
            await asyncio.sleep(0.01)
        assert releasing
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        raise routes.ClientDisconnected()
    monkeypatch.setattr(routes, "_await_unless_disconnected", gone)


def test_a_failure_is_recorded_before_the_slot_release_can_be_cancelled(monkeypatch):
    async def boom(**kw):
        raise RuntimeError("5xx after sending")
    monkeypatch.setattr(litellm_backend, "acompletion", boom)
    body = {**_HI, "max_tokens": 4000}
    with conformance_client() as c:
        onboard(c, "cap-race-fail")
        _limited_capm(c)
        _cancel_during_slot_release(monkeypatch, c)
        app, tid = _issue(c, "cap-race-fail", 5.0)
        assert app.chat(body).status_code == 499
        spent = _settled(c, "cap-race-fail", tid)
    assert spent == pytest.approx(_attempt_usd(body))


def test_a_served_call_is_metered_before_the_slot_release_can_be_cancelled(monkeypatch):
    from tests._litellm_fake import make_response

    async def ok(**kw):
        return make_response(content="ok", prompt_tokens=10, completion_tokens=5)
    monkeypatch.setattr(litellm_backend, "acompletion", ok)
    with conformance_client() as c:
        onboard(c, "cap-race-ok")
        _limited_capm(c)
        _cancel_during_slot_release(monkeypatch, c)
        app, tid = _issue(c, "cap-race-ok", 5.0)
        assert app.chat({**_HI, "max_tokens": 10}).status_code == 499
        spent = _settled(c, "cap-race-ok", tid)
    assert spent == pytest.approx((10 * 1.0 + 5 * 2.0) / 1e6)


# --- streams (security review 3) ------------------------------------------------------

def test_a_stream_that_may_fall_back_reserves_one_more_attempt():
    """A live stream that fails before its first item falls back to the
    buffered pipeline (up to N calls): N + 1 attempts are reserved."""
    from app.models import ChatRequest
    with conformance_client() as c:
        onboard(c, "cap-wc-stream", stream_mode="stream_unverified")
        _priced(c)
        view = c.portal.call(lambda: _policy_view(c, "cap-wc-stream"))
        streamed = ChatRequest(**{**_HI, "stream": True, "max_tokens": 50})
        plain = ChatRequest(**{**_HI, "max_tokens": 50})
        a_stream, _f, attempt, _g = c.portal.call(
            routes._credential_worst_case, _Req(c.app), streamed, view, "cap-wc-stream")
        a_plain, _f2, _a2, _g2 = c.portal.call(
            routes._credential_worst_case, _Req(c.app), plain, view, "cap-wc-stream")
        s = c.app.state.settings.routing
    n = 1 + s.max_failover_attempts + s.max_escalations
    assert a_plain == pytest.approx(n * attempt)
    assert a_stream == pytest.approx((n + 1) * attempt)


def test_a_stream_failing_mid_body_keeps_the_attempt_not_the_estimate_too(monkeypatch):
    from tests._litellm_fake import _FakeStreamChunk

    async def dies(**kw):
        async def gen():
            yield _FakeStreamChunk(content="partial ")
            raise RuntimeError("upstream 5xx mid-stream")
        return gen()
    monkeypatch.setattr(litellm_backend, "acompletion", dies)
    body = {**_HI, "stream": True, "max_tokens": 4000}
    with conformance_client() as c:
        onboard(c, "cap-stream-die", stream_mode="stream_unverified")
        _priced(c)
        app, tid = _issue(c, "cap-stream-die", 5.0)
        app.client.post("/v1/chat/completions", headers=app.headers, json=body)
        spent = _settled(c, "cap-stream-die", tid)
    assert spent == pytest.approx(_attempt_usd(body))


# --- the content guard's worst case (review item 2) -----------------------------------

def _guard_rows(c):
    """`lg`: a llama_guard classifier (guard role, output-capable), priced
    4/6; `judge-m`: a chat model for the judge, priced 3/5 (kept out of the
    app's routing scope)."""
    async def go():
        from app.apps import store
        async with c.app.state.db.session() as s:
            await store.upsert_onboarded(
                s, "lg", display_name="lg", provider="onprem", tier="cheap",
                endpoint="http://lg/v1", price_input=4.0, price_output=6.0,
                enabled=True, probe_status="healthy", role="guard",
                guard_protocol="llama_guard")
            await s.commit()
        await c.app.state.registry.refresh(c.app.state.db)
    c.portal.call(go)
    add_model(c, "judge-m", tier="cheap", price_input=3.0, price_output=5.0)


@pytest.mark.parametrize("guard", [
    {"judge": {"model": "judge-m", "policy": "No weapons."}},
    {"classifier": {"model": "lg"}},
    {"classifier": {"model": "lg"}, "check_output": True},
])
def test_the_guard_worst_case_is_reserved(guard):
    """A guarded app's reservation is the model calls' worst case plus the
    guard's (its shape: tests/test_credential_cap_guard.py)."""
    from app.models import ChatRequest
    with conformance_client() as c:
        onboard(c, "cap-guard", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)
        r = c.put("/admin/applications/cap-guard/policy",
                  json={"content_guard": {"mode": "enforce", **guard}})
        assert r.status_code == 200, r.text
        view = c.portal.call(lambda: _policy_view(c, "cap-guard"))
        body = ChatRequest(**{**_HI, "max_tokens": 100})
        amount, _f, attempt, guard_usd = c.portal.call(
            routes._credential_worst_case, _Req(c.app), body, view, "cap-guard")
        s = c.app.state.settings.routing
    n = 1 + s.max_failover_attempts + s.max_escalations
    p = _cp(body)
    assert attempt == pytest.approx((p * 1.0 + 100 * 2.0) / 1e6)
    assert guard_usd > 0
    assert amount == pytest.approx(n * attempt + guard_usd)


# --- non-ASCII content in the credential worst case ----------------------------------

def test_a_cjk_prompt_reserves_at_least_two_tokens_per_character():
    """The shared estimate counts content at len // 4 (B59/B64 keep it). The
    credential worst case alone counts non-ASCII characters at 2 tokens each
    (CJK runs about 1 token per character), ASCII at len // 4."""
    from app.models import ChatRequest
    text = "漢字" * 500                              # 1000 non-ASCII characters
    with conformance_client() as c:
        onboard(c, "cap-cjk")
        _priced(c, price_in=1.0, price_out=2.0)
        view = c.portal.call(lambda: _policy_view(c, "cap-cjk"))
        body = ChatRequest(model="auto", max_tokens=10,
                           messages=[{"role": "user", "content": "hi " + text}])
        _amount, floor, attempt, _g = c.portal.call(
            routes._credential_worst_case, _Req(c.app), body, view, "cap-cjk")
    assert floor * 1e6 >= 2 * 1000                 # prompt part: >= 2 tokens / char
    assert attempt * 1e6 >= 2 * 1000 * 1.0 + 10 * 2.0
    # the shared B59/B64 estimate is unchanged
    assert routes._admission_prompt_tokens(body) < 1000



# --- security review 4: a true upper bound, no client-sized allocation -----------------

def test_the_credential_prompt_counts_every_client_text_in_utf8_bytes():
    """About one BPE token per byte at most: content, tool schemas, replayed
    tool-call arguments, name / tool_call_id, tool_choice, response_format and
    stop -- all by UTF-8 byte length, for the credential worst case only."""
    from app.models import ChatRequest
    text = "漢字" * 100                                   # 600 bytes
    req = ChatRequest(model="auto", messages=[
        {"role": "user", "content": "hello " + text, "name": "nm"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function",
             "function": {"name": "f", "arguments": '{"a": "' + "é" * 50 + '"}'}}]},
        {"role": "tool", "content": "r", "tool_call_id": "c1"}],
        tools=[{"type": "function", "function": {"name": "f", "parameters": {}}}],
        response_format={"type": "json_object"}, stop=["END"])
    got = routes._credential_prompt_bytes(req)
    assert got >= len(("hello " + text).encode()) + len("é" * 50) * 2 + len("nm") + 2
    assert routes._admission_prompt_tokens(req) < got     # the shared estimate is unchanged


def test_an_absurd_output_cap_is_refused_with_422():
    with conformance_client() as c:
        onboard(c, "cap-huge")
        _priced(c)
        app, _tid = _issue(c, "cap-huge", 5.0)
        r1 = app.chat({**_HI, "max_tokens": 10**12})
        r2 = app.chat({**_HI, "max_completion_tokens": 1_000_001})
        ok = app.chat({**_HI, "max_tokens": 1_000_000})
    assert r1.status_code == 422 and r2.status_code == 422
    assert ok.status_code != 422


# --- security review 5: framing and roles -------------------------------------------

def test_the_credential_prompt_counts_role_and_framing_overhead():
    """Each message costs its role's bytes plus 8 tokens of framing; each tool
    call and each tool definition 8 more -- on top of their text."""
    from app.models import ChatRequest
    base = ChatRequest(model="auto", messages=[{"role": "user", "content": "x"}])
    many = ChatRequest(model="auto", messages=[
        {"role": "user", "content": "x"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "a", "type": "function", "function": {"name": "f", "arguments": "{}"}},
            {"id": "b", "type": "function", "function": {"name": "f", "arguments": "{}"}}]},
        {"role": "tool", "content": "", "tool_call_id": "a"}],
        tools=[{"type": "function", "function": {"name": "f"}},
               {"type": "function", "function": {"name": "g"}}])
    b0 = routes._credential_prompt_bytes(base)
    assert b0 >= len("user") + 8 + 1
    extra_framing = (len("assistant") + 8) + (len("tool") + 8) + 2 * 8 + 2 * 8
    assert routes._credential_prompt_bytes(many) - b0 >= extra_framing


def test_a_role_longer_than_32_characters_is_refused_and_stock_roles_pass():
    with conformance_client() as c:
        app = onboard(c, "cap-roles")
        _priced(c)
        long_role = app.chat({"model": "auto", "messages": [
            {"role": "r" * 33, "content": "hi"}, {"role": "user", "content": "hi"}]})
        developer = app.chat({"model": "auto", "messages": [
            {"role": "developer", "content": "be brief"}, {"role": "user", "content": "hi"}]})
    assert long_role.status_code == 422, long_role.text
    assert developer.status_code == 200, developer.text
