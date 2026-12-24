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


def test_stream_that_dies_mid_stream_meters_no_model_cost_yet_b146(monkeypatch):
    """Pins what ships today, NOT the target (open backlog B146): a real-token
    stream whose backend dies after emitting tokens writes an `error` row with
    no model cost, because the backend reports usage only in its final chunk
    and RouteForge does not yet estimate a partial stream's cost. When B146
    lands this test must change to expect the estimated cost."""
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import _FakeStreamChunk
    from tests.onboarding.harness import onboard

    async def dies_mid_stream(model, call):
        async def gen():
            yield _FakeStreamChunk(content="partial answer ")
            raise RuntimeError("backend connection reset")
        return gen()

    monkeypatch.setattr(litellm_backend, "_acompletion", dies_mid_stream)
    with _client() as c:
        app = onboard(c, "b146-pin", stream_mode="stream_unverified")
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**QUESTION, "stream": True}) as r:
            assert r.status_code == 200
            "".join(r.iter_text())
        rows = [u for u in _usage(c) if u.application_id == "b146-pin"]
        spent = _day_spend(c, "b146-pin")
    assert [(u.status, u.cost_usd, u.total_tokens) for u in rows] == [("error", 0.0, 0)]
    assert spent == 0.0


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
