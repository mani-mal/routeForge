"""B82 at the HTTP boundary: per-endpoint `max_concurrent`, across all apps.

A full endpoint is endpoint STATE for the request: the router moves to the
next eligible candidate (eligibility never relaxed). When no candidate has
capacity the client gets a 503 the OpenAI SDK parses, with `Retry-After`, and
the P3b conflicting core names capacity as state, not as a requirement. Every
exit path releases the slot; an endpoint with no limit is untouched; two
replicas share one limit.
"""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.apps.models import EndpointSlot, RoutingOutcome, UsageRecord
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests._litellm_fake import make_response, make_streaming_acompletion
from tests.conftest import v1_error
from tests.onboarding.harness import (
    OnboardedApp, add_model, conformance_client, disable_seeded_models, onboard,
)

_HI = {"model": "auto", "messages": [{"role": "user", "content": "hi"}]}


def _rows(c: TestClient, model, **where):
    async def go():
        from sqlalchemy import select
        async with c.app.state.db.session() as s:
            stmt = select(model)
            for k, v in where.items():
                stmt = stmt.where(getattr(model, k) == v)
            return list((await s.execute(stmt)).scalars().all())
    return c.portal.call(go)


def _limit(c: TestClient, slug: str, n: int | None, **kw) -> None:
    """Onboard `slug` (cheap, onprem) with `max_concurrent`."""
    add_model(c, slug, **kw)

    async def go():
        from app.apps.models import OnboardedModel
        async with c.app.state.db.session() as s:
            row = await s.get(OnboardedModel, slug)
            row.max_concurrent = n
            await s.commit()
        await c.app.state.registry.refresh(c.app.state.db)
    c.portal.call(go)


def _hold(c: TestClient, slug: str, request_id: str = "req-other-app"):
    return c.portal.call(c.app.state.endpoint_slots.acquire, slug, request_id, 1)


def _in_use(c: TestClient, slug: str) -> int:
    return c.portal.call(c.app.state.endpoint_slots.in_use, slug)


def _two(c: TestClient, app_id: str, **policy) -> OnboardedApp:
    app = onboard(c, app_id, **policy)
    disable_seeded_models(c)
    _limit(c, "ep-a", 1, price_input=0.1, price_output=0.1)
    _limit(c, "ep-b", 1, price_input=0.2, price_output=0.2)
    return app


# --- routing around a full endpoint ------------------------------------------------

def test_a_full_endpoint_is_skipped_for_the_next_eligible_candidate():
    with conformance_client() as c:
        app = _two(c, "cap-skip")
        held = _hold(c, "ep-a")
        r = app.chat(_HI)
        outs = _rows(c, RoutingOutcome, application_id="cap-skip")
        c.portal.call(held.release)
    assert r.status_code == 200, r.text
    assert outs[0].chosen == "ep-b"
    assert {"name": "ep-a", "code": "at_capacity"} in outs[0].rejected


def test_no_capacity_anywhere_is_a_503_naming_capacity_as_state():
    openai = pytest.importorskip("openai")
    with conformance_client() as c:
        app = _two(c, "cap-full")
        held = [_hold(c, "ep-a"), _hold(c, "ep-b", "req-other-2")]
        r = app.chat(_HI)
        token = app.headers["Authorization"].removeprefix("Bearer ")
        oc = openai.OpenAI(base_url="http://testserver/v1", api_key=token,
                           http_client=c, max_retries=0)
        with pytest.raises(openai.APIStatusError) as ei:
            oc.chat.completions.create(model="auto",
                                       messages=[{"role": "user", "content": "hi"}])
        usage = _rows(c, UsageRecord, application_id="cap-full", status="rejected")
        outs = _rows(c, RoutingOutcome, application_id="cap-full")
        for h in held:
            c.portal.call(h.release)
    assert r.status_code == 503
    err = v1_error(r)
    assert err["code"] == "endpoint_capacity_exhausted"
    assert r.headers["retry-after"] == "1"
    core = err["conflicting_core"]
    assert core["requirements"] == []
    assert core["state"] == [{"id": "at_capacity", "models": ["ep-a", "ep-b"]}]
    assert ei.value.status_code == 503 and ei.value.code == "endpoint_capacity_exhausted"
    assert {u.reason for u in usage} == {"at_capacity"}
    assert {o.status for o in outs} == {"at_capacity"}
    assert outs[0].conflicting_core["state"][0]["id"] == "at_capacity"


def test_capacity_never_widens_placement():
    """An app allowed only ep-a: with ep-a full it is refused, never served
    by ep-b (eligibility is never relaxed for capacity)."""
    with conformance_client() as c:
        app = _two(c, "cap-scope", allowed_models=["ep-a"])
        held = _hold(c, "ep-a")
        r = app.chat(_HI)
        c.portal.call(held.release)
    assert r.status_code == 503
    assert v1_error(r)["code"] == "endpoint_capacity_exhausted"


def test_an_endpoint_without_a_limit_never_touches_the_slot_store(monkeypatch):
    calls = []

    async def spy(*a, **kw):
        calls.append(1)
        raise AssertionError("slot store called for an unlimited endpoint")
    with conformance_client() as c:
        monkeypatch.setattr(c.app.state.endpoint_slots, "acquire", spy)
        app = onboard(c, "cap-unlimited")
        r = app.chat(_HI)
        rows = _rows(c, EndpointSlot)
    assert r.status_code == 200 and calls == [] and rows == []


def test_a_slot_store_error_skips_that_endpoint(monkeypatch):
    """Fail closed per endpoint: an unreadable limit is treated as full."""
    with conformance_client() as c:
        app = _two(c, "cap-broken")

        class Broken:
            def session(self):
                raise RuntimeError("db down")
        c.app.state.endpoint_slots._db = Broken()
        r = app.chat(_HI)
    assert r.status_code == 503
    assert v1_error(r)["code"] == "endpoint_capacity_exhausted"


# --- release on every exit path --------------------------------------------------

def _free(c):
    assert _in_use(c, "ep-a") == 0 and _in_use(c, "ep-b") == 0
    assert _rows(c, EndpointSlot) == []


def test_released_after_a_served_request():
    with conformance_client() as c:
        app = _two(c, "cap-rel-ok")
        assert app.chat(_HI).status_code == 200
        _free(c)


def test_failover_releases_the_failed_endpoints_slot(monkeypatch):
    seen = []

    class Upstream500(Exception):
        status_code = 500

    async def flaky(**kw):
        seen.append(kw["model"])
        if len(seen) == 1:
            raise Upstream500("first endpoint fell over")
        return make_response(content="ok")
    monkeypatch.setattr(litellm_backend, "acompletion", flaky)
    with conformance_client() as c:
        app = _two(c, "cap-rel-fo")
        assert app.chat(_HI).status_code == 200
        assert len(seen) == 2
        _free(c)


def test_released_after_every_backend_fails(monkeypatch):
    async def boom(**kw):
        raise RuntimeError("backend exploded")
    monkeypatch.setattr(litellm_backend, "acompletion", boom)
    with conformance_client() as c:
        app = _two(c, "cap-rel-502")
        assert app.chat(_HI).status_code >= 500
        _free(c)


def test_released_after_a_stream_ends(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_streaming_acompletion(["a", "b"]))
    with conformance_client() as c:
        app = _two(c, "cap-rel-stream", stream_mode="stream_unverified")
        r = app.client.post("/v1/chat/completions", headers=app.headers,
                            json={**_HI, "stream": True})
        assert r.status_code == 200 and "[DONE]" in r.text
        _free(c)


def test_released_after_a_mid_stream_failure(monkeypatch):
    async def broken_stream(**kw):
        async def gen():
            from tests._litellm_fake import _FakeStreamChunk
            yield _FakeStreamChunk(content="par")
            raise RuntimeError("backend died mid-stream")
        return gen()
    monkeypatch.setattr(litellm_backend, "acompletion", broken_stream)
    with conformance_client() as c:
        app = _two(c, "cap-rel-midfail", stream_mode="stream_unverified")
        r = app.client.post("/v1/chat/completions", headers=app.headers,
                            json={**_HI, "stream": True})
        assert r.status_code == 200
        _free(c)


def test_a_streaming_response_is_wrapped_while_it_holds_a_slot(monkeypatch):
    """The route's backstop: a stream that holds an endpoint slot when the
    route returns is wrapped so the slot is released when the ASGI call
    ends, whatever ended it."""
    from app.api import routes
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_streaming_acompletion(["a", "b"]))
    seen = []
    real = routes._release_when_sent

    def spy(resp, releases, pending):
        seen.append([getattr(i, "held", None) for i in releases._items])
        return real(resp, releases, pending)
    monkeypatch.setattr(routes, "_release_when_sent", spy)
    with conformance_client() as c:
        app = _two(c, "cap-rel-wrap", stream_mode="stream_unverified")
        r = app.client.post("/v1/chat/completions", headers=app.headers,
                            json={**_HI, "stream": True})
        assert r.status_code == 200
        _free(c)
    assert seen and seen[0][0] is True


def test_the_backstop_releases_a_slot_when_the_body_is_never_iterated():
    """The ASGI send fails before the body starts: the gateway's own stream
    generator never runs its `finally`; the request handle frees the slot."""
    import asyncio
    from starlette.responses import StreamingResponse
    from app.api import routes

    with conformance_client() as c:
        _two(c, "cap-rel-abort")
        slots = c.app.state.endpoint_slots

        async def go():
            await slots.acquire("ep-a", "req-abort", 1)

            async def body():
                yield "data: 1\n\n"
            resp = routes._release_when_sent(
                StreamingResponse(body(), media_type="text/event-stream"),
                routes._Releases([slots.request_handle("req-abort")]),
                c.app.state.admission_pending)

            async def receive():
                await asyncio.sleep(10)
                return {"type": "http.disconnect"}

            async def send(msg):
                raise OSError("client gone")
            with pytest.raises(Exception):
                await resp({"type": "http", "asgi": {"spec_version": "2.4"}},
                           receive, send)
            return await slots.in_use("ep-a")
        assert c.portal.call(go) == 0


def test_released_after_an_unhandled_error(monkeypatch):
    with conformance_client() as c:
        app = _two(c, "cap-rel-500")
        real = c.app.state.pipeline.run

        async def explode(*a, **kw):
            await real(*a, **kw)
            raise ZeroDivisionError("bug after the backend call")
        monkeypatch.setattr(c.app.state.pipeline, "run", explode)
        assert app.chat(_HI).status_code == 500
        _free(c)


def test_released_after_a_client_disconnect_mid_call(monkeypatch):
    """The client leaves while the backend call is in flight: the pipeline
    task is cancelled inside the gateway, which still frees the slot."""
    import asyncio
    from app.api import routes

    async def slow(**kw):
        await asyncio.sleep(5)
        return make_response(content="late")
    monkeypatch.setattr(litellm_backend, "acompletion", slow)

    async def gone(task, *_a, **_kw):
        await asyncio.sleep(0.2)          # the backend call is in flight
        task.cancel()
        raise routes.ClientDisconnected()
    monkeypatch.setattr(routes, "_await_unless_disconnected", gone)
    with conformance_client() as c:
        app = _two(c, "cap-rel-499")
        assert app.chat(_HI).status_code == 499
        c.portal.call(asyncio.sleep, 0.1)
        _free(c)


# --- shared across replicas and apps ----------------------------------------------

def test_two_replicas_and_two_apps_share_one_endpoint_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{tmp_path / 'shared.db'}")
    with TestClient(create_app()) as a, TestClient(create_app()) as b:
        onboard(a, "cap-app-1")
        app_b = onboard(b, "cap-app-2", allowed_models=["ep-a"])
        disable_seeded_models(a)
        _limit(a, "ep-a", 1)
        c_reg = b.app.state.registry
        b.portal.call(c_reg.refresh, b.app.state.db)
        held = _hold(a, "ep-a")                   # replica A, app 1 holds the only slot
        r = app_b.chat(_HI)                       # replica B, app 2
        assert r.status_code == 503, r.text
        a.portal.call(held.release)
        assert app_b.chat(_HI).status_code == 200


# --- admin API ---------------------------------------------------------------------

def test_onboarding_api_round_trips_max_concurrent(monkeypatch):
    from app.apps.probe import ProbeResult

    async def healthy(*a, **kw):
        return ProbeResult(True, "ok")
    monkeypatch.setattr("app.api.admin_routes.probe_endpoint", healthy)
    with conformance_client() as c:
        onboard(c, "cap-admin")
        body = {"slug": "ep-adm", "display_name": "ep-adm", "tier": "cheap",
                "endpoint": "http://test-local/v1", "price_input": 0.1,
                "price_output": 0.1, "max_concurrent": 4}
        r = c.post("/admin/infra/models", json=body)
        assert r.status_code in (200, 201), r.text
        listed = {m["slug"]: m for m in c.get("/admin/infra/models").json()}
        bad = c.post("/admin/infra/models", json={**body, "slug": "ep-bad",
                                                  "max_concurrent": 0})
    assert listed["ep-adm"]["max_concurrent"] == 4
    assert bad.status_code == 422
