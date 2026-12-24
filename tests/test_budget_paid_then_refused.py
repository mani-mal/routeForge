"""B139: the daily budget counts the MODEL cost of a request that was served
and then refused (or abandoned) before the client got the answer.

A model call that returned has been paid for, whatever step 9 or the content
guard's output check then decided. Before B139 `day_spend_usd` counted
`cost_usd` only on `ok` rows and only `guard_cost_usd` on every other row,
so that model spend never reached the daily budget.

Consumer-contract style (see .claude/skills/consumer-contract-tests): the
requests go through `POST /v1/chat/completions` on a real `create_app()`, and
the assertions read the durable usage rows and the budget sum the next request
is checked against -- never the trace's claims.
"""
from __future__ import annotations

import asyncio
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import routes
from app.apps import store
from app.apps.models import UsageRecord
from app.apps.policy import AppPolicyView, day_spend_usd
from app.errors import ContentGuardUnavailable
from app.main import create_app
from app.models import ChatRequest, GuardLayerResult, GuardRecord, Message
from app.models import VerificationRecord

DEMO = {"Authorization": "Bearer demo-key"}
QUESTION = {"messages": [{"role": "user", "content":
                          "Summarise the attached support ticket in two lines."}]}


@contextmanager
def _client():
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        yield c


def _usage(c: TestClient) -> list[UsageRecord]:
    async def go():
        async with c.app.state.db.session() as session:
            return await store.list_usage(session, limit=1000)
    return c.portal.call(go)


def _day_spend(c: TestClient, app_id: str = "default") -> float:
    """`demo-key` belongs to the seeded `default` application."""
    async def go():
        async with c.app.state.db.session() as session:
            return await day_spend_usd(session, app_id)
    return c.portal.call(go)


def _refresh(c: TestClient) -> None:
    """Load the seeded test models into the registry now (the first request
    would otherwise do it), so a test can read the pool or run the pipeline
    directly."""
    async def go():
        await c.app.state.registry.refresh(c.app.state.db)
    c.portal.call(go)


def _served_model(c: TestClient):
    """A real pool candidate, so the row's provider/tier can be checked."""
    _refresh(c)
    return c.app.state.registry.effective_pool()[0]


def _input_allow(cost: float) -> GuardRecord:
    return GuardRecord(mode="enforce", verdict="allow", cost_usd=cost,
                       layers=[GuardLayerResult(layer="judge", outcome="allow",
                                                cost_usd=cost)])


def _output_error(cost: float) -> GuardRecord:
    return GuardRecord(step="content_guard_output", mode="enforce", verdict="error",
                       cost_usd=cost, layers=[
                           GuardLayerResult(layer="classifier", model="guard-m",
                                            outcome="error", error="ConnectionError",
                                            cost_usd=cost)])


def _rules_guard(check_output: bool = True) -> dict:
    return {"mode": "enforce", "check_output": check_output,
            "deterministic": {"rules": [
                {"id": "r1", "kind": "keyword", "value": "zz-never-zz",
                 "category": "banned"}]}}


def _with_guard(c: TestClient, guard: dict) -> None:
    pipe = c.app.state.pipeline
    real = pipe.run

    async def run(*a, app_policy=None, **kw):
        return await real(*a, app_policy=AppPolicyView(content_guard=guard), **kw)

    pipe.run = run


def _failing_verify(monkeypatch) -> None:
    import app.pipeline as pipeline_mod

    def _verify(det, ctx, text, **kw):
        return text, VerificationRecord(required=True, performed=True, passed=False,
                                        reason="leak detected; failed closed")

    monkeypatch.setattr(pipeline_mod, "verify", _verify)


# ---- the budget sum itself ------------------------------------------------------

def test_day_spend_counts_cost_on_every_row():
    """Every non-ok row writer sets `cost_usd` to what the request actually
    spent (guard spend, plus the model's when it was served), so the budget
    sums `cost_usd` on every row -- and a guard-only row is not counted twice."""
    with _client() as c:
        async def go():
            async with c.app.state.db.session() as session:
                common = dict(application_id="default", provider="onprem",
                              tier="cheap", prompt_tokens=0, completion_tokens=0,
                              total_tokens=0, baseline_usd=0.0, latency_ms=1.0,
                              sensitivity="public", onprem_only=False)
                await store.record_usage(session, request_id="a", model="m",
                                         cost_usd=1.0, status="ok", **common)
                # Served, then refused: model 2.0 + guard 0.5.
                await store.record_usage(session, request_id="b", model="m",
                                         cost_usd=2.5, guard_cost_usd=0.5,
                                         status="rejected", **common)
                # Guard-only refusal: cost == guard spend, counted once.
                await store.record_usage(session, request_id="c", model="-",
                                         cost_usd=0.25, guard_cost_usd=0.25,
                                         status="rejected", **common)
                # Budget refusal: nothing spent.
                await store.record_usage(session, request_id="d", model="-",
                                         cost_usd=0.0, status="rejected", **common)
                await session.commit()
        c.portal.call(go)
        assert _day_spend(c) == pytest.approx(3.75)


def test_usage_aggregates_count_the_same_spend_as_the_budget():
    """The console's spend figures and the budget agree: `total_usd` sums
    `cost_usd` on every row, so a refused answer's model cost is visible
    where the budget that refused the next request counted it."""
    with _client() as c:
        async def seed():
            async with c.app.state.db.session() as session:
                common = dict(application_id="default", provider="onprem",
                              tier="cheap", prompt_tokens=0, completion_tokens=0,
                              total_tokens=0, baseline_usd=0.0, latency_ms=1.0,
                              sensitivity="public", onprem_only=False)
                await store.record_usage(session, request_id="a", model="m",
                                         cost_usd=1.0, status="ok", **common)
                await store.record_usage(session, request_id="b", model="m",
                                         cost_usd=2.5, guard_cost_usd=0.5,
                                         status="rejected", **common)
                await store.record_usage(session, request_id="c", model="-",
                                         cost_usd=0.25, guard_cost_usd=0.25,
                                         status="cancelled", **common)
                await session.commit()

        async def read():
            async with c.app.state.db.session() as session:
                return (await store.usage_summary(session),
                        await store.usage_by_application(session),
                        await store.fleet_from_usage(session))
        c.portal.call(seed)
        summary, by_app, fleet = c.portal.call(read)
        spent = _day_spend(c)
    assert spent == pytest.approx(3.75)
    assert summary["total_usd"] == pytest.approx(3.75)
    assert summary["guard_cost_usd"] == pytest.approx(0.75)
    assert [a["total_usd"] for a in by_app] == [pytest.approx(3.75)]
    assert [a["total_usd"] for a in fleet] == [pytest.approx(3.75)]


# ---- verify_failed: the model answered, step 9 refused it ----------------------

def test_verify_failed_meters_the_model_cost_into_the_budget(monkeypatch):
    """Real pipeline, no content guard: step 9 refuses a served answer. The
    model was paid, so a `rejected` usage row carries its tokens and cost
    and the next request's budget check sees it."""
    _failing_verify(monkeypatch)
    with _client() as c:
        r = c.post("/v1/chat/completions", headers=DEMO, json=QUESTION)
        assert r.status_code == 422, r.text
        assert r.json()["error"]["code"] == "response_failed_verification"
        usage = _usage(c)
        spent = _day_spend(c)
        pool = {m.name: m for m in c.app.state.registry.effective_pool()}
        prices = {name: c.app.state.registry.price_for(name) for name in pool}
    assert len(usage) == 1, [(u.status, u.cost_usd) for u in usage]
    u = usage[0]
    assert u.status == "rejected"
    assert u.model in pool
    assert (u.provider, u.tier) == (pool[u.model].provider, pool[u.model].tier)
    assert u.prompt_tokens > 0 and u.completion_tokens > 0
    assert u.total_tokens == u.prompt_tokens + u.completion_tokens
    assert u.guard_cost_usd is None
    # Exactly the called model's registry price for the tokens it billed.
    price = prices[u.model]
    expected = (u.prompt_tokens * price.input + u.completion_tokens * price.output) / 1e6
    assert expected > 0
    assert u.cost_usd == pytest.approx(expected)
    assert spent == pytest.approx(expected)


def test_verify_failed_after_guard_meters_model_plus_guard(monkeypatch):
    """Same with an input guard that allowed: model + guard, each once."""
    _failing_verify(monkeypatch)
    with _client() as c:
        _with_guard(c, _rules_guard(check_output=False))
        r = c.post("/v1/chat/completions", headers=DEMO, json=QUESTION)
        assert r.status_code == 422, r.text
        usage = _usage(c)
        spent = _day_spend(c)
    assert len(usage) == 1
    u = usage[0]
    assert u.status == "rejected" and u.model != "-"
    assert u.cost_usd >= float(u.guard_cost_usd or 0.0)
    assert u.cost_usd > 0
    assert spent == pytest.approx(u.cost_usd)


def test_verify_failed_budget_blocks_the_next_request(monkeypatch):
    """The point of the fix: a refused answer's model cost counts toward the
    app's daily cap, so once it exhausts the cap the next request gets the
    429 a client branches on (before B139 it was served: spend read 0)."""
    from tests.onboarding.harness import conformance_client, onboard

    _failing_verify(monkeypatch)
    with conformance_client() as c:
        app = onboard(c, "budget-after-refusal", max_spend_usd_per_day=1e-9)
        first = app.chat(QUESTION)
        assert first.status_code == 422, first.text
        assert _day_spend(c, "budget-after-refusal") > 1e-9
        second = app.chat(QUESTION)
    assert second.status_code == 429, second.text
    assert second.json()["error"]["code"] == "insufficient_quota"


# ---- output-check 503: served, then the answer check failed closed --------------

def test_output_check_503_counts_model_cost_and_names_the_served_model(monkeypatch):
    """Real pipeline: the output check errors in enforce after the model
    answered. The row names the served model (not `-`) and the budget counts
    model + both guard checks."""
    from app.policy.guard.guard import ContentGuard

    async def boom(self, *a, **kw):
        raise RuntimeError("down")
    monkeypatch.setattr(ContentGuard, "evaluate_output", boom)
    with _client() as c:
        _with_guard(c, _rules_guard())
        r = c.post("/v1/chat/completions", headers=DEMO, json=QUESTION)
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "content_guard_unavailable"
        usage = _usage(c)
        spent = _day_spend(c)
        pool = {m.name: m for m in c.app.state.registry.effective_pool()}
    assert len(usage) == 1
    u = usage[0]
    assert u.status == "rejected"
    assert u.model in pool
    assert (u.provider, u.tier) == (pool[u.model].provider, pool[u.model].tier)
    assert u.cost_usd > float(u.guard_cost_usd or 0.0)
    assert spent == pytest.approx(u.cost_usd)


def test_output_check_503_stash_meters_model_and_both_guards():
    """Route side, deterministic costs: model 1.0 + input 0.2 + output 0.25."""
    with _client() as c:
        model = _served_model(c)

        async def run(*a, internals=None, **kw):
            out = _output_error(0.25)
            internals["guard_record"] = _input_allow(0.2)
            internals["guard_passed"] = True
            internals["served_usage"] = {"model": model.name, "prompt_tokens": 3,
                                         "completion_tokens": 4, "cost_usd": 1.0}
            internals["output_guard_record"] = out
            internals["outcome_trace"] = []
            internals["outcome_usage"] = {"prompt_tokens": 3, "completion_tokens": 4,
                                          "cost_usd": 1.25}
            raise ContentGuardUnavailable(out)
        c.app.state.pipeline.run = run
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == 503
        usage = _usage(c)
        spent = _day_spend(c)
    assert [(u.status, u.model, u.provider, u.tier, round(u.cost_usd, 6),
             round(u.guard_cost_usd, 6)) for u in usage] == [
        ("rejected", model.name, model.provider, model.tier, 1.45, 0.45)]
    assert spent == pytest.approx(1.45)


# ---- a client that leaves while the answer is being checked --------------------

def test_cancel_during_output_check_meters_the_model_cost():
    """The real pipeline stashes the served model's usage before the output
    check runs; the cancelled row then carries the model cost as well as both
    guards' spend, and the budget counts all of it once."""
    from app.policy.guard.guard import ContentGuard

    started = asyncio.Event()

    async def slow(self, *a, on_cancel=None, **kw):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            if on_cancel is not None:
                on_cancel(_output_error(0.25))
            raise

    with _client() as c, pytest.MonkeyPatch.context() as mp:
        mp.setattr(ContentGuard, "evaluate_output", slow)
        _refresh(c)
        internals: dict = {}

        async def go():
            body = ChatRequest(model="auto", messages=[
                Message(role="user", content=QUESTION["messages"][0]["content"])])
            task = asyncio.ensure_future(c.app.state.pipeline.run(
                "req-cancel-out", "default", body,
                app_policy=AppPolicyView(content_guard=_rules_guard()),
                internals=internals))
            waiter = asyncio.ensure_future(started.wait())
            await asyncio.wait({task, waiter}, timeout=10,
                               return_when=asyncio.FIRST_COMPLETED)
            assert not task.done(), task.exception()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            req = SimpleNamespace(app=c.app)
            await routes._record_cancelled(req, tenant="default",
                                           request_id="req-cancel-out",
                                           started=0.0, s=c.app.state.settings,
                                           internals=internals)
        c.portal.call(go)
        rows = [u for u in _usage(c) if u.request_id == "req-cancel-out"]
        spent = _day_spend(c)
        pool = {m.name: m for m in c.app.state.registry.effective_pool()}
    served = internals["served_usage"]
    assert served["model"] in pool and served["cost_usd"] > 0
    assert len(rows) == 1
    u = rows[0]
    assert u.status == "cancelled"
    assert u.model == served["model"]
    assert u.tier == pool[u.model].tier
    assert u.cost_usd == pytest.approx(served["cost_usd"] + float(u.guard_cost_usd))
    assert u.guard_cost_usd == pytest.approx(0.25)   # rules layer is free
    assert spent == pytest.approx(u.cost_usd)


def test_cancel_before_the_model_answered_meters_no_model_cost():
    """Nothing was served yet: the cancelled row is unchanged (cost 0, `-`)."""
    with _client() as c:
        async def go():
            await routes._record_cancelled(SimpleNamespace(app=c.app),
                                           tenant="default", request_id="req-early",
                                           started=0.0, s=c.app.state.settings,
                                           internals={})
        c.portal.call(go)
        rows = [u for u in _usage(c) if u.request_id == "req-early"]
    assert [(u.status, u.model, u.cost_usd, u.guard_cost_usd) for u in rows] == [
        ("cancelled", "-", 0.0, None)]


# ---- a paid gateway call followed by a gateway failure -------------------------

def test_paid_call_then_failover_exhaustion_meters_the_paid_call(monkeypatch):
    """Security review of B139: the first backend call succeeds and is priced,
    but its answer's low confidence escalates, and every escalation target
    fails until failover is exhausted (502). The first call was paid: the
    `error` row carries its cost and tokens, and the budget counts it."""
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import make_response
    from tests.onboarding.harness import add_model

    calls: list[str] = []

    async def first_ok_then_down(**kw):
        calls.append(kw["model"])
        if len(calls) == 1:
            # Low mean logprob -> confidence below the escalation threshold.
            return make_response(content="maybe", prompt_tokens=40,
                                 completion_tokens=20, logprobs=[-5.0] * 5)
        raise ConnectionError("upstream down")

    with _client() as c:
        # Enough mid-tier peers that failover exhausts (max_failover_attempts
        # = 2) before the escalation runs out of candidates and falls back to
        # serving the first answer.
        for slug in ("mid-b", "mid-c"):
            add_model(c, slug, tier="mid", price_input=0.1, price_output=0.1)
        monkeypatch.setattr(litellm_backend, "acompletion", first_ok_then_down)
        r = c.post("/v1/chat/completions", headers=DEMO, json=QUESTION)
        assert r.status_code == 502, r.text
        assert r.json()["error"]["code"] == "backend_unavailable"
        usage = _usage(c)
        spent = _day_spend(c)
        pool = {m.name: m for m in c.app.state.registry.effective_pool()}
        prices = {name: c.app.state.registry.price_for(name) for name in pool}
    assert len(calls) >= 2
    paid = calls[0].split("/")[-1]            # the one call that returned
    assert paid in pool and pool[paid].tier == "cheap"
    assert len(usage) == 1
    u = usage[0]
    assert u.status == "error"
    # The row is attributed to the PAID model, not the last failed mid peer,
    # so by-tier spend lands on the tier that was paid.
    assert (u.model, u.provider, u.tier) == (paid, pool[paid].provider, "cheap")
    assert (u.prompt_tokens, u.completion_tokens, u.total_tokens) == (40, 20, 60)
    expected = (40 * prices[paid].input + 20 * prices[paid].output) / 1e6
    assert expected > 0
    assert u.cost_usd == pytest.approx(expected)
    assert u.guard_cost_usd is None
    assert spent == pytest.approx(expected)


def test_backend_failure_with_no_paid_call_still_meters_nothing(monkeypatch):
    """Every call fails: nothing was paid, so the `error` row stays at 0."""
    from app.gateway.backends import litellm_backend

    async def down(**kw):
        raise ConnectionError("upstream down")

    with _client() as c:
        monkeypatch.setattr(litellm_backend, "acompletion", down)
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == 502
        usage = _usage(c)
        spent = _day_spend(c)
    assert [(u.status, u.cost_usd, u.total_tokens) for u in usage] == [("error", 0.0, 0)]
    assert spent == 0.0


# --------------------------------------------------------------------------- #
# B146: a real-token stream meters the model's cost even when it never reaches
# its final usage chunk (backend dies, or the client leaves and the drain is
# cancelled). The figure is an ESTIMATE and the row says so.
# --------------------------------------------------------------------------- #
_B146_CHUNKS = ["partial answer ", "with a ", "few more tokens"]


def _spy_routing_tokens(monkeypatch, c) -> list[int]:
    """The post-compression prompt-token count the router priced, as given to
    `Gateway.run_stream` -- the figure B146's estimate must use."""
    seen: list[int] = []
    gw = c.app.state.pipeline._gateway
    real = gw.run_stream

    async def spy(ctx, messages, tokens_after, *a, **kw):
        seen.append(tokens_after)
        return await real(ctx, messages, tokens_after, *a, **kw)
    monkeypatch.setattr(gw, "run_stream", spy)
    return seen


def _expected_estimate(c, model: str, prompt_tokens: int, chunks: list[str]):
    from app.gateway.backends.base import count_tokens
    from app.routing.pricing import price_call
    completion = sum(count_tokens(x) for x in chunks)
    price = c.app.state.registry.price_for(model)
    return completion, price_call(price, prompt_tokens=prompt_tokens,
                                  completion_tokens=completion)


@pytest.mark.parametrize("mode", ["stream_unverified", "incremental_verify"])
def test_stream_that_dies_mid_stream_meters_estimated_model_cost_b146(
        monkeypatch, mode):
    """The backend dies after N chunks: one `error` row whose cost is the
    prompt the router priced plus the N chunks emitted, at the model's
    registry price, flagged `cost_estimated`, and counted by the budget."""
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    called: list[str] = []

    async def dies_mid_stream(model, call):
        called.append(model)

        async def gen():
            for x in _B146_CHUNKS:
                yield _FakeStreamChunk(content=x)
            raise RuntimeError("backend connection reset")
        return gen()

    monkeypatch.setattr(litellm_backend, "_acompletion", dies_mid_stream)
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        app_id = f"b146-dies-{mode}"
        app = onboard(c, app_id, stream_mode=mode)
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            assert r.status_code == 200
            "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        pool = {m.name: m for m in c.app.state.registry.effective_pool()}
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        assert u.status == "error"
        assert u.cost_estimated is True
        assert u.model in pool                    # the pool slug, not a backend name
        assert (u.provider, u.tier) == (pool[u.model].provider, pool[u.model].tier)
        completion, cost = _expected_estimate(c, u.model, seen[0], _B146_CHUNKS)
    assert len(seen) == 1
    assert u.prompt_tokens == seen[0]
    assert u.completion_tokens == completion
    assert u.total_tokens == seen[0] + completion
    assert u.cost_usd == pytest.approx(cost)
    assert cost > 0
    assert spent == pytest.approx(cost)


@pytest.mark.parametrize("mode", ["stream_unverified", "incremental_verify"])
def test_stream_that_completes_writes_one_exact_row_b146(monkeypatch, mode):
    """A stream that reaches its final usage chunk: ONE `ok` row with the
    provider-reported figures (not estimated), counted once by the budget."""
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    async def completes(model, call):
        async def gen():
            for x in _B146_CHUNKS:
                yield _FakeStreamChunk(content=x)
            yield _FakeStreamChunk(empty_choices=True,
                                   usage={"prompt_tokens": 40,
                                          "completion_tokens": 9})
        return gen()

    monkeypatch.setattr(litellm_backend, "_acompletion", completes)
    with _client() as c:
        app_id = f"b146-ok-{mode}"
        app = onboard(c, app_id, stream_mode=mode)
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            assert r.status_code == 200
            body = "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        from app.routing.pricing import price_call
        exact = price_call(c.app.state.registry.price_for(u.model),
                           prompt_tokens=40, completion_tokens=9)
    assert "[DONE]" in body
    assert u.status == "ok"
    assert not u.cost_estimated                     # False or NULL: provider-reported
    assert (u.prompt_tokens, u.completion_tokens) == (40, 9)
    assert u.cost_usd == pytest.approx(exact)
    assert spent == pytest.approx(u.cost_usd)


def test_client_disconnect_then_cancelled_drain_meters_a_cancelled_row_b146(
        monkeypatch):
    """The client leaves mid-stream (a REAL ASGI `http.disconnect` through the
    app, not TestClient, which cannot deliver one mid-body) while the backend
    is still generating, so the drain never reaches the final usage chunk.
    One `cancelled` row carries the estimated model cost and is counted by
    the budget."""
    import json as _json

    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    async def hangs_after_two(model, call):
        async def gen():
            for x in _B146_CHUNKS[:2]:
                yield _FakeStreamChunk(content=x)
            await asyncio.sleep(30)                 # still generating
            yield _FakeStreamChunk(content="never sent")
        return gen()

    monkeypatch.setattr(litellm_backend, "_acompletion", hangs_after_two)
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        app_id = "b146-cancel"
        app = onboard(c, app_id, stream_mode="stream_unverified")
        token = app.headers["Authorization"].encode()
        payload = _json.dumps({**QUESTION, "stream": True}).encode()

        async def go():
            got_content = asyncio.Event()
            sent_body = False
            frames: list[bytes] = []

            async def receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": payload,
                            "more_body": False}
                await got_content.wait()
                return {"type": "http.disconnect"}

            async def send(message):
                if message.get("type") == "http.response.body":
                    chunk = message.get("body", b"")
                    frames.append(chunk)
                    if b"with a " in chunk:
                        got_content.set()

            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                     "http_version": "1.1", "method": "POST", "scheme": "http",
                     "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
                     "query_string": b"", "root_path": "",
                     "headers": [(b"host", b"testserver"),
                                 (b"content-type", b"application/json"),
                                 (b"authorization", token)],
                     "client": ("127.0.0.1", 1234), "server": ("testserver", 80)}
            await asyncio.wait_for(c.app(scope, receive, send), timeout=10)
            await asyncio.sleep(0.3)                # let the shielded write settle
            return frames

        frames = c.portal.call(go)
        assert any(b"with a " in f for f in frames)
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        completion, cost = _expected_estimate(c, u.model, seen[0], _B146_CHUNKS[:2])
    assert u.status == "cancelled"
    assert u.cost_estimated is True
    assert u.prompt_tokens == seen[0]
    assert u.completion_tokens == completion
    assert u.cost_usd == pytest.approx(cost) and cost > 0
    assert spent == pytest.approx(cost)


def test_finalize_stream_meters_cancelled_when_the_drain_itself_is_cancelled_b146(
        monkeypatch):
    """To-do 4: a `CancelledError` raised DURING the drain-on-disconnect (a
    BaseException the B47 `except Exception` never saw) writes the shielded
    `cancelled` row from `served_usage`, then re-raises."""
    from app.apps.privacy import AppPrivacyProfile

    async def deltas():
        yield "one "
        raise asyncio.CancelledError()             # the drain is cancelled

    def get_meta():
        raise RuntimeError("never reached")
    get_meta.chosen_model = "m"
    get_meta.ctx = None

    with _client() as c:
        model = _served_model(c)
        internals = {"served_usage": {"model": model.name, "prompt_tokens": 100,
                                      "completion_tokens": 4, "cost_usd": 0.0123,
                                      "cost_estimated": True}}

        async def go():
            with pytest.raises(asyncio.CancelledError):
                await routes._finalize_stream(
                    SimpleNamespace(app=c.app), request_id="req-b146-drain",
                    deltas=deltas(), get_meta=get_meta, meta=None,
                    body=ChatRequest(model="auto",
                                     messages=[Message(role="user", content="hi")]),
                    tenant="default", app_policy=AppPolicyView(), app_langfuse=None,
                    profile=AppPrivacyProfile(recognizers=(), rules=()),
                    session_id=None, s=c.app.state.settings, internals=internals,
                    started=0.0)
        c.portal.call(go)
        rows = [u for u in _usage(c) if u.request_id == "req-b146-drain"]
        spent = _day_spend(c)
    assert [(u.status, u.model, u.prompt_tokens, u.completion_tokens,
             u.cost_estimated) for u in rows] == [
        ("cancelled", model.name, 100, 4, True)]
    assert rows[0].cost_usd == pytest.approx(0.0123)
    assert spent == pytest.approx(0.0123)


def test_row_names_the_pool_slug_even_if_the_backend_reports_another_name(monkeypatch):
    """The usage row's model comes from the candidate the gateway CALLED (its
    registry slug), not from whatever name the backend put on its result --
    otherwise the provider/tier lookup misses and the row reads `-`."""
    from app.gateway.backends.litellm_backend import LiteLLMBackend

    real = LiteLLMBackend.generate

    async def renamed(self, *a, **kw):
        res = await real(self, *a, **kw)
        return res.model_copy(update={"model": "vendor/served-model-id"})
    monkeypatch.setattr(LiteLLMBackend, "generate", renamed)
    _failing_verify(monkeypatch)
    with _client() as c:
        assert c.post("/v1/chat/completions", headers=DEMO,
                      json=QUESTION).status_code == 422
        usage = _usage(c)
        pool = {m.name: m for m in c.app.state.registry.effective_pool()}
    assert len(usage) == 1
    u = usage[0]
    assert u.model in pool
    assert (u.provider, u.tier) == (pool[u.model].provider, pool[u.model].tier)


def test_stream_without_a_final_chunk_is_a_backend_failure_not_verify(monkeypatch):
    """A real-token stream whose backend ends without its terminal chunk is a
    backend fault: the client's error frame says `backend_unavailable` (never
    `response_failed_verification`) and the row is `error`, with no reason."""
    import json as _json

    from app.api.routes import _error_status_detail, _usage_reject_reason
    from app.errors import BackendUnavailable, StreamIncomplete
    from app.gateway.backends.base import StreamChunk
    from app.gateway.backends.litellm_backend import LiteLLMBackend
    from tests.onboarding.harness import onboard

    exc = StreamIncomplete("x")
    assert isinstance(exc, BackendUnavailable)
    assert _error_status_detail(exc)[0] == 502
    assert _error_status_detail(exc)[2] == "backend_unavailable"
    assert _usage_reject_reason(exc) is None

    async def no_final(self, *a, **kw):
        yield StreamChunk(delta="partial ")
        yield StreamChunk(delta="answer")
    monkeypatch.setattr(LiteLLMBackend, "generate_stream", no_final)
    with _client() as c:
        app = onboard(c, "no-final-chunk", stream_mode="stream_unverified")
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            body = "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == "no-final-chunk"]
    frames = [_json.loads(line[len("data: "):]) for line in body.splitlines()
              if line.startswith("data: ") and "[DONE]" not in line]
    errors = [f["error"] for f in frames if "error" in f]
    assert errors and errors[-1]["code"] == "backend_unavailable", body
    assert "response_failed_verification" not in body
    assert [(u.status, u.reason) for u in rows] == [("error", None)]


def test_usage_summary_names_the_estimated_share_of_spend_b146():
    """`total_usd` counts every row's cost; `estimated_usd` is the part of it
    that is RouteForge's estimate (`cost_estimated`), so the console need not
    read an estimate as provider-reported."""
    from app.apps.db import Database

    def row(rid, status, cost, est):
        return dict(application_id="default", request_id=rid, model="m",
                    provider="onprem", tier="cheap", prompt_tokens=1,
                    completion_tokens=1, total_tokens=2, cost_usd=cost,
                    baseline_usd=0.0, latency_ms=1.0, sensitivity="public",
                    onprem_only=False, status=status, cost_estimated=est)

    async def go():
        db = Database(url="sqlite+aiosqlite://")
        await db.ensure_ready()
        async with db.session() as s:
            for r in (row("a", "ok", 0.5, None), row("b", "error", 0.25, True),
                      row("c", "cancelled", 0.125, True), row("d", "ok", 1.0, False)):
                await store.record_usage(s, **r)
            await s.commit()
        async with db.session() as s:
            return await store.usage_summary(s)

    summary = asyncio.run(go())
    assert summary["total_usd"] == pytest.approx(1.875)
    assert summary["estimated_usd"] == pytest.approx(0.375)


# --------------------------------------------------------------------------- #
# B146 fix round 1: reasoning deltas and content-free first chunks. A thinking
# model streams `reasoning_content` before any visible text; those tokens are
# billed, so the estimate starts on the FIRST raw chunk of any kind and counts
# reasoning tokens -- without ever forwarding reasoning text to the client.
# --------------------------------------------------------------------------- #
_REASONING = ["Let me think about the ticket. ", "It mentions a refund ",
              "and a delayed shipment."]
_SECRET_REASONING = "PRIVATE-CHAIN-OF-THOUGHT"


def _reasoning_cost(c, model: str, prompt_tokens: int, reasoning: list[str],
                    visible: list[str] = ()) -> float:
    from app.gateway.backends.base import count_tokens
    from app.routing.pricing import price_call
    completion = (sum(count_tokens(x) for x in reasoning)
                  + sum(count_tokens(x) for x in visible))
    return price_call(c.app.state.registry.price_for(model),
                      prompt_tokens=prompt_tokens, completion_tokens=completion)


def _stream_only_fake(monkeypatch, gen_factory):
    """Streams `gen_factory()`; any non-streamed call (the buffered fallback)
    fails like the dead endpoint it is."""
    from app.gateway.backends import litellm_backend

    async def fake(model, call):
        if not call.get("stream"):
            raise RuntimeError("backend connection reset")
        return gen_factory()
    monkeypatch.setattr(litellm_backend, "_acompletion", fake)


@pytest.mark.parametrize("mode", ["stream_unverified", "incremental_verify"])
def test_reasoning_only_stream_that_dies_meters_prompt_and_reasoning_b146(
        monkeypatch, mode):
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    def gen():
        async def g():
            for x in _REASONING:
                yield _FakeStreamChunk(reasoning_content=x)
            raise RuntimeError("backend connection reset")
        return g()
    _stream_only_fake(monkeypatch, gen)
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        app_id = f"b146-reason-dies-{mode}"
        app = onboard(c, app_id, stream_mode=mode)
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.model, u.cost_usd) for u in rows]
        u = rows[0]
        cost = _reasoning_cost(c, u.model, seen[0], _REASONING)
    assert u.status == "error"
    assert u.cost_estimated is True
    assert u.prompt_tokens == seen[0]
    assert u.completion_tokens > 0
    assert u.cost_usd == pytest.approx(cost) and cost > 0
    assert spent == pytest.approx(cost)


@pytest.mark.parametrize("mode", ["stream_unverified", "incremental_verify"])
def test_role_only_chunk_then_failure_is_metered_once_b146(monkeypatch, mode):
    """Review M2: a role-only first chunk (no text, no reasoning) followed by a
    failure still meters the prompt -- exactly once."""
    from app.routing.pricing import price_call
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    def gen():
        async def g():
            yield _FakeStreamChunk(content=None)          # role-only
            raise RuntimeError("backend connection reset")
        return g()
    _stream_only_fake(monkeypatch, gen)
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        app_id = f"b146-role-{mode}"
        app = onboard(c, app_id, stream_mode=mode)
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.model, u.cost_usd) for u in rows]
        u = rows[0]
        cost = price_call(c.app.state.registry.price_for(u.model),
                          prompt_tokens=seen[0], completion_tokens=0)
    assert (u.status, u.cost_estimated) == ("error", True)
    assert (u.prompt_tokens, u.completion_tokens) == (seen[0], 0)
    assert u.cost_usd == pytest.approx(cost) and cost > 0
    assert spent == pytest.approx(cost)


@pytest.mark.parametrize("mode", ["stream_unverified", "incremental_verify"])
def test_reasoning_stream_that_completes_is_exact_and_never_leaks_reasoning_b146(
        monkeypatch, mode):
    from app.gateway.backends import litellm_backend
    from app.routing.pricing import price_call
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    async def fake(model, call):
        async def g():
            yield _FakeStreamChunk(reasoning_content=_SECRET_REASONING)
            for x in _REASONING:
                yield _FakeStreamChunk(reasoning_content=x)
            yield _FakeStreamChunk(content="The refund is approved.")
            yield _FakeStreamChunk(empty_choices=True,
                                   usage={"prompt_tokens": 50,
                                          "completion_tokens": 30})
        return g()
    monkeypatch.setattr(litellm_backend, "_acompletion", fake)
    with _client() as c:
        app_id = f"b146-reason-ok-{mode}"
        app = onboard(c, app_id, stream_mode=mode)
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            assert r.status_code == 200
            body = "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        exact = price_call(c.app.state.registry.price_for(u.model),
                           prompt_tokens=50, completion_tokens=30)
    assert "The refund is approved." in body
    assert _SECRET_REASONING not in body and "delayed shipment" not in body
    assert (u.status, bool(u.cost_estimated)) == ("ok", False)
    assert (u.prompt_tokens, u.completion_tokens) == (50, 30)
    assert u.cost_usd == pytest.approx(exact)
    assert spent == pytest.approx(exact)


def test_pre_first_item_fallback_carries_the_stream_estimate_once_b146(monkeypatch):
    """A `stream_unverified` stream that reasons, then dies before any visible
    token, falls back to the buffered `run()`, which succeeds. Both calls were
    made, so the single `ok` row carries the fallback's exact cost PLUS the
    dead stream's estimate (flagged estimated) -- each call metered once."""
    from app.gateway.backends import litellm_backend
    from app.routing.pricing import price_call
    from tests._litellm_fake import _FakeStreamChunk, make_response
    from tests.onboarding.harness import onboard

    async def fake(model, call):
        if not call.get("stream"):
            return make_response(content="buffered answer")
        async def g():
            for x in _REASONING:
                yield _FakeStreamChunk(reasoning_content=x)
            raise RuntimeError("backend connection reset")
        return g()
    monkeypatch.setattr(litellm_backend, "_acompletion", fake)
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        app_id = "b146-fallback-carry"
        app = onboard(c, app_id, stream_mode="stream_unverified")
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            assert r.status_code == 200
            body = "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        # The stream and the fallback chose the same (cheapest) candidate.
        est = _reasoning_cost(c, u.model, seen[0], _REASONING)
        buffered = price_call(c.app.state.registry.price_for(u.model),
                              prompt_tokens=u.prompt_tokens,
                              completion_tokens=u.completion_tokens)
    assert "buffered answer" in body
    assert u.status == "ok" and u.cost_estimated is True
    assert u.cost_usd == pytest.approx(buffered + est)
    assert spent == pytest.approx(u.cost_usd)


def test_disconnect_during_egress_check_meters_via_the_cancelled_drain_b146(
        monkeypatch, caplog):
    """Review M4: the new `except CancelledError` branch of `_finalize_stream`,
    reached through the real ASGI app. An `incremental_verify` stream's client
    leaves while the egress hold-back check (`run_detector_for`) is awaiting,
    so the cancellation lands OUTSIDE the backend stream, which is still
    alive. The drain then waits on the still-generating backend, the
    disconnect scope re-cancels it, and the shielded `cancelled` row is
    written from the running estimate."""
    import json as _json
    import logging

    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    async def fake(model, call):
        async def g():
            for x in _B146_CHUNKS[:2]:
                yield _FakeStreamChunk(content=x)
            await asyncio.sleep(30)                 # still generating
            yield _FakeStreamChunk(content="never sent")
        return g()
    monkeypatch.setattr(litellm_backend, "_acompletion", fake)

    real_rdf = routes.run_detector_for

    async def slow_feed(det, fn, *a, hop_label=None, **kw):
        if hop_label == "stream_feed":
            await asyncio.sleep(5)                  # the client leaves here
        return await real_rdf(det, fn, *a, hop_label=hop_label, **kw)
    monkeypatch.setattr(routes, "run_detector_for", slow_feed)

    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        app_id = "b146-cancel-drain"
        app = onboard(c, app_id, stream_mode="incremental_verify")
        token = app.headers["Authorization"].encode()
        payload = _json.dumps({**QUESTION, "stream": True}).encode()

        async def go():
            role_sent = asyncio.Event()
            sent_body = False

            async def receive():
                nonlocal sent_body
                if not sent_body:
                    sent_body = True
                    return {"type": "http.request", "body": payload,
                            "more_body": False}
                await role_sent.wait()
                await asyncio.sleep(0.3)            # inside the slow feed
                return {"type": "http.disconnect"}

            async def send(message):
                if (message.get("type") == "http.response.body"
                        and b'"role"' in message.get("body", b"")):
                    role_sent.set()

            scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"},
                     "http_version": "1.1", "method": "POST", "scheme": "http",
                     "path": "/v1/chat/completions", "raw_path": b"/v1/chat/completions",
                     "query_string": b"", "root_path": "",
                     "headers": [(b"host", b"testserver"),
                                 (b"content-type", b"application/json"),
                                 (b"authorization", token)],
                     "client": ("127.0.0.1", 1234), "server": ("testserver", 80)}
            try:
                await asyncio.wait_for(c.app(scope, receive, send), timeout=10)
            except asyncio.CancelledError:
                pass
            await asyncio.sleep(0.3)                # let the shielded write settle

        with caplog.at_level(logging.WARNING, logger="serving.obs"):
            c.portal.call(go)
        rows = [u for u in _usage(c) if u.application_id == app_id]
        spent = _day_spend(c, app_id)
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        completion, cost = _expected_estimate(c, u.model, seen[0], _B146_CHUNKS[:1])
    assert any("drain-on-disconnect cancelled" in r.getMessage()
               for r in caplog.records), [r.getMessage() for r in caplog.records]
    assert (u.status, u.cost_estimated) == ("cancelled", True)
    assert u.prompt_tokens == seen[0]
    assert u.completion_tokens >= completion
    assert u.cost_usd >= cost > 0
    assert spent == pytest.approx(u.cost_usd)
