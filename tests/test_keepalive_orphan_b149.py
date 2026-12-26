"""B149: a keepalive stream's pipeline task is tied to the RESPONSE, not to its
body generator.

`_serve_admitted` starts the pipeline as a task and, when it outlasts one
keepalive interval, answers with an SSE stream whose generator watches that
task. An async generator that never starts never runs its `finally`, and one
abandoned at a `yield` runs it only when garbage-collected -- so a failed
`http.response.start`, a response whose body is never iterated, or a send that
fails mid-body used to leave the task running with no caller: the backend call
billed, no `cancelled` usage/outcome row, and the concurrency slot released
while the orphan still used the backend.

Contract asserted here, driving the real ASGI app with a hostile `send`:
the task is cancelled, it is metered `cancelled` exactly once (usage row and
routing outcome), and the concurrency slot is released only AFTER that.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.api import routes
from app.apps.models import RoutingOutcome, UsageRecord
from app.gateway.backends import litellm_backend
from tests._litellm_fake import make_response
from tests.onboarding.harness import conformance_client, onboard

_TURN = {"model": "auto", "stream": True,
         "messages": [{"role": "user", "content": "summarise the open incidents"}]}


def _rows(c, model, **where):
    async def go():
        from sqlalchemy import select
        async with c.app.state.db.session() as s:
            stmt = select(model)
            for k, v in where.items():
                stmt = stmt.where(getattr(model, k) == v)
            return list((await s.execute(stmt)).scalars().all())
    return c.portal.call(go)


def _setup(monkeypatch, c, app_id: str, *, backend_delay: float):
    """A max_concurrent=1 streaming app, a fast keepalive, a slow backend, and
    an ordered event log: backend cancelled / metered cancelled / released."""
    app = onboard(c, app_id, max_concurrent=1, stream_mode="verified_then_stream")
    s = c.app.state.settings
    c.app.state.settings = s.model_copy(update={
        "serving": s.serving.model_copy(update={"stream_keepalive_s": 0.05})})
    events: list[str] = []

    async def slow(**kw):
        try:
            await asyncio.sleep(backend_delay)
        except asyncio.CancelledError:
            events.append("backend_cancelled")
            raise
        return make_response(content="late answer")
    monkeypatch.setattr(litellm_backend, "acompletion", slow)

    real_record = routes._record_cancelled

    async def record(*a, **k):
        events.append("metered_cancelled")
        await real_record(*a, **k)
    monkeypatch.setattr(routes, "_record_cancelled", record)

    real_finalize = routes._finalize

    async def finalize(*a, **k):
        events.append("metered_served")
        await real_finalize(*a, **k)
    monkeypatch.setattr(routes, "_finalize", finalize)

    real_release = routes.release_shielded

    async def release(ticket, pending=None):
        events.append("released")
        await real_release(ticket, pending)
    monkeypatch.setattr(routes, "release_shielded", release)
    return app, events


def _scope(app) -> dict:
    headers = [(b"content-type", b"application/json"), (b"host", b"testserver")]
    headers += [(k.lower().encode(), v.encode()) for k, v in app.headers.items()]
    return {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1", "method": "POST", "scheme": "http",
            "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
            "root_path": "", "query_string": b"", "headers": headers,
            "client": ("127.0.0.1", 50000), "server": ("testserver", 80)}


def _receive_once():
    body = json.dumps(_TURN).encode()
    sent = {"done": False}

    async def receive():
        if not sent["done"]:
            sent["done"] = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.sleep(30)  # the client never reports a disconnect
        return {"type": "http.disconnect"}
    return receive


def _assert_orphan_settled(c, app, events):
    in_flight = c.portal.call(c.app.state.admission.in_flight, app.app_id)
    assert in_flight == 0
    assert "backend_cancelled" in events, events
    cancelled = _rows(c, UsageRecord, application_id=app.app_id, status="cancelled")
    assert len(cancelled) == 1
    assert not _rows(c, UsageRecord, application_id=app.app_id, status="ok")
    outcomes = _rows(c, RoutingOutcome, application_id=app.app_id)
    assert [o.status for o in outcomes] == ["cancelled"]
    assert outcomes[0].request_id == cancelled[0].request_id
    # The slot is released only after the task is cancelled and metered.
    assert events.index("backend_cancelled") < events.index("metered_cancelled")
    assert events.index("metered_cancelled") < events.index("released")
    assert events.count("metered_cancelled") == 1


@pytest.mark.parametrize("fail_on", ["http.response.start", "http.response.body"])
def test_send_failure_cancels_and_meters_the_pipeline_task(monkeypatch, fail_on):
    """`http.response.start` failing: the body generator never starts.
    `http.response.body` failing: it is left suspended at its first `yield`."""
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, f"b149-{fail_on[-5:]}", backend_delay=5.0)

        async def go():
            async def send(msg):
                if msg["type"] == fail_on:
                    raise OSError("client gone")
            with pytest.raises(Exception):
                await c.app(_scope(app), _receive_once(), send)
        c.portal.call(go)
        _assert_orphan_settled(c, app, events)


def test_response_whose_body_is_never_iterated_still_settles_the_task(monkeypatch):
    """The response is called, but its body is never iterated (an ASGI layer
    that drops the body): the pipeline task must not outlive the response."""
    from starlette.responses import StreamingResponse

    async def never_iterates(self, scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
    monkeypatch.setattr(StreamingResponse, "__call__", never_iterates)
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, "b149-dropped", backend_delay=5.0)

        async def go():
            async def send(msg):
                pass
            await c.app(_scope(app), _receive_once(), send)
        c.portal.call(go)
        _assert_orphan_settled(c, app, events)


def test_asgi_call_cancelled_before_the_first_frame_settles_the_task(monkeypatch):
    """The server cancels the ASGI call while `http.response.start` is still
    being sent (a shutdown): the cleanup is shielded and still runs."""
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, "b149-asgi-cancel", backend_delay=5.0)

        async def go():
            started = asyncio.Event()

            async def send(msg):
                if msg["type"] == "http.response.start":
                    started.set()
                    await asyncio.sleep(30)
            call = asyncio.ensure_future(c.app(_scope(app), _receive_once(), send))
            await started.wait()
            call.cancel()
            await asyncio.gather(call, return_exceptions=True)
            await asyncio.sleep(0.1)  # let the shielded release task finish
        c.portal.call(go)
        _assert_orphan_settled(c, app, events)


def test_completed_keepalive_stream_is_metered_exactly_once(monkeypatch):
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, "b149-complete", backend_delay=0.3)
        r = app.client.post("/v1/chat/completions", headers=app.headers, json=_TURN)
        assert r.status_code == 200
        assert ": keepalive" in r.text and r.text.rstrip().endswith("data: [DONE]")
        ok = _rows(c, UsageRecord, application_id=app.app_id)
        assert [u.status for u in ok] == ["ok"]
        assert [o.status for o in _rows(c, RoutingOutcome, application_id=app.app_id)] == ["ok"]
        assert "metered_cancelled" not in events and "backend_cancelled" not in events
        assert c.portal.call(c.app.state.admission.in_flight, app.app_id) == 0


# --- the task FINISHED while the send was blocked, then the send failed --------
# Done is not metered: the generator never reached `_finalize` /
# `_record_exception_outcome`, so the settlement must meter it (security
# review of B149: inferring "metered" from `task.done()` fails open on spend).

def _send_blocks_then_fails(fail_on: str, *, hold_s: float = 0.6):
    async def send(msg):
        if msg["type"] == fail_on:
            await asyncio.sleep(hold_s)  # the backend finishes meanwhile
            raise OSError("client gone")
    return send


@pytest.mark.parametrize("fail_on", ["http.response.start", "http.response.body"])
def test_task_done_while_send_blocked_is_metered_as_served(monkeypatch, fail_on):
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, f"b149-done-{fail_on[-5:]}",
                             backend_delay=0.1)

        async def go():
            with pytest.raises(Exception):
                await c.app(_scope(app), _receive_once(), _send_blocks_then_fails(fail_on))
        c.portal.call(go)
        usage = _rows(c, UsageRecord, application_id=app.app_id)
        assert [u.status for u in usage] == ["ok"]
        assert usage[0].cost_usd > 0  # the real backend cost, not a zero row
        assert usage[0].completion_tokens > 0
        outcomes = _rows(c, RoutingOutcome, application_id=app.app_id)
        assert [o.status for o in outcomes] == ["ok"]
        assert "metered_cancelled" not in events and "backend_cancelled" not in events
        # Metered (the `ok` usage row) before the slot is released.
        assert events.index("metered_served") < events.index("released")
        assert events.count("metered_served") == 1
        assert c.portal.call(c.app.state.admission.in_flight, app.app_id) == 0


def test_task_that_raised_while_send_blocked_records_its_exception_once(monkeypatch, caplog):
    import logging
    caplog.set_level(logging.WARNING, logger="serving.api")
    no_eligible = []
    real_log_no_eligible = routes._log_no_eligible
    monkeypatch.setattr(routes, "_log_no_eligible", lambda e, rid: (
        no_eligible.append(rid), real_log_no_eligible(e, rid)))
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, "b149-raised", backend_delay=5.0)
        from app.errors import BackendUnavailable

        async def boom(*a, **k):
            await asyncio.sleep(0.1)
            raise BackendUnavailable("backend failed on all reachable candidates")
        monkeypatch.setattr(c.app.state.pipeline, "run", boom)
        recorded = []
        real = routes._record_exception_outcome

        async def spy(request, e, **k):
            recorded.append(type(e).__name__)
            events.append("metered_exception")
            await real(request, e, **k)
        monkeypatch.setattr(routes, "_record_exception_outcome", spy)

        async def go():
            with pytest.raises(Exception):
                await c.app(_scope(app), _receive_once(),
                            _send_blocks_then_fails("http.response.start"))
        c.portal.call(go)
        assert recorded == ["BackendUnavailable"]
        assert "metered_cancelled" not in events and "metered_served" not in events
        assert events.index("metered_exception") < events.index("released")
        assert c.portal.call(c.app.state.admission.in_flight, app.app_id) == 0
        # The rows, not only the recorder call: one `error` usage row (a
        # backend failure) and one routing outcome, nothing else.
        usage = _rows(c, UsageRecord, application_id=app.app_id)
        assert [u.status for u in usage] == ["error"]
        outcomes = _rows(c, RoutingOutcome, application_id=app.app_id)
        assert len(outcomes) == 1 and outcomes[0].status not in ("ok", "cancelled")
        assert outcomes[0].request_id == usage[0].request_id
    # Same operator log as the generator path: the warning and the
    # no-eligible log, once, for this request.
    assert no_eligible == [usage[0].request_id]
    assert any(r.levelno == logging.WARNING and usage[0].request_id in r.getMessage()
               and "failed with" in r.getMessage() for r in caplog.records)


def test_capped_credential_settles_once_to_the_served_cost_after_an_orphan(monkeypatch):
    """B82: a capped token's reservation settles exactly once, after the
    orphan was metered, and the spend counted equals the served cost."""
    from app.apps.credential_cap import CredentialLedger
    from app.apps.models import CredentialReservation
    from tests.onboarding.harness import OnboardedApp, add_model, disable_seeded_models

    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, "b149-capped", backend_delay=0.1)
        disable_seeded_models(c)
        add_model(c, "capm", tier="cheap", price_input=1.0, price_output=2.0)
        r = c.post(f"/admin/applications/{app.app_id}/tokens",
                   json={"name": "capped", "max_spend_usd": 5.0})
        assert r.status_code in (200, 201), r.text
        tid = r.json()["id"]
        capped = OnboardedApp(c, app.app_id,
                              {"Authorization": f"Bearer {r.json()['token']}"})
        settled = []
        real_settle = CredentialLedger._settle

        async def settle(self, res):
            settled.append(res)
            events.append("credential_settled")
            await real_settle(self, res)
        monkeypatch.setattr(CredentialLedger, "_settle", settle)

        async def go():
            with pytest.raises(Exception):
                await c.app(_scope(capped), _receive_once(),
                            _send_blocks_then_fails("http.response.start"))
            await asyncio.sleep(0.1)  # the shielded release task
        c.portal.call(go)
        usage = _rows(c, UsageRecord, application_id=app.app_id)
        assert [u.status for u in usage] == ["ok"] and usage[0].cost_usd > 0
        assert len(settled) == 1
        assert events.index("metered_served") < events.index("credential_settled")
        assert _rows(c, CredentialReservation, token_id=tid) == []
        tok = next(t for t in c.get(f"/admin/applications/{app.app_id}").json()["tokens"]
                   if t["id"] == tid)
    assert tok["spent_usd"] == pytest.approx(usage[0].cost_usd)
    assert tok["reserved_usd"] == 0.0


# --- B151: the task finished in the window before the disconnect branch's cancel --

def test_disconnect_branch_records_a_finished_task_ok_not_cancelled(monkeypatch):
    from starlette.requests import Request
    with conformance_client() as c:
        app, events = _setup(monkeypatch, c, "b151-finished", backend_delay=0.12)

        async def is_disconnected(self):
            await asyncio.sleep(0.4)   # the task completes during the poll,
            return True                # after the wait timed out, before cancel()
        monkeypatch.setattr(Request, "is_disconnected", is_disconnected)

        async def send(message):
            pass

        async def go():
            await c.app(_scope(app), _receive_once(), send)
        c.portal.call(go)
        usage = _rows(c, UsageRecord, application_id=app.app_id)
        assert [u.status for u in usage] == ["ok"]
        assert usage[0].cost_usd > 0
        assert [o.status for o in _rows(c, RoutingOutcome, application_id=app.app_id)] == ["ok"]
        assert "metered_cancelled" not in events
        assert c.portal.call(c.app.state.admission.in_flight, app.app_id) == 0
