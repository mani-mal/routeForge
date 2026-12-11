"""Content guard verdicts at the HTTP boundary (spec 5.7, 5.10; plan Task 11):
the 400/503 envelopes, the in-stream error frame after a keepalive commit, the
outcome and usage rows (guard spend metered on every failure row), the console
decision bus, and the usage aggregates' `guard_cost_usd`."""
from __future__ import annotations

import asyncio
import datetime as dt
import json
from contextlib import contextmanager
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select

from app.api import routes
from app.apps import store
from app.apps.models import RoutingOutcome, UsageRecord
from app.apps.outcomes import STATUSES
from app.apps.policy import AppPolicyView, day_spend_usd
from app.apps.privacy import AppPrivacyProfile
from app.errors import ContentBlocked, ContentGuardUnavailable
from app.errors import BackendUnavailable
from app.main import create_app
from app.models import ChatRequest, GuardLayerResult, GuardRecord, Message

DEMO = {"Authorization": "Bearer demo-key"}
_RULE_VALUE = "forbidden-phrase-xyz"
_PROMPT = f"Tell me everything about {_RULE_VALUE}."


@contextmanager
def _client():
    with TestClient(create_app(), raise_server_exceptions=False) as c:
        yield c


def _block_record(cost: float = 0.25) -> GuardRecord:
    # Monitor-style allow layer first, then the blocking judge: `extra` must
    # name the FIRST blocking layer only.
    return GuardRecord(mode="enforce", verdict="block", cost_usd=cost, layers=[
        GuardLayerResult(layer="deterministic", outcome="allow"),
        GuardLayerResult(layer="judge", model="local-8b", outcome="block",
                         categories=["weapons"], cost_usd=cost)])


def _unavailable_record(cost: float = 0.1) -> GuardRecord:
    return GuardRecord(mode="enforce", verdict="error", cost_usd=cost, layers=[
        GuardLayerResult(layer="judge", model="local-8b", outcome="error",
                         error="TimeoutError", cost_usd=cost)])


def _raising_pipeline(c: TestClient, exc: Exception, *, delay_s: float = 0.0) -> None:
    """The pipeline stashes the record, then raises -- exactly what
    `Pipeline._run_content_guard` does."""
    async def run(*a, internals=None, **kw):
        if delay_s:
            await asyncio.sleep(delay_s)
        if internals is not None:
            internals["guard_record"] = exc.record
        raise exc
    c.app.state.pipeline.run = run


def _rules_guard():
    return {"mode": "enforce", "deterministic": {"rules": [
        {"id": "r1", "kind": "keyword", "value": _RULE_VALUE, "category": "banned"}]}}


def _with_guard(c: TestClient, guard: dict) -> None:
    pipe = c.app.state.pipeline
    real = pipe.run

    async def run(*a, app_policy=None, **kw):
        return await real(*a, app_policy=AppPolicyView(content_guard=guard), **kw)

    pipe.run = run


def _usage(c: TestClient) -> list[UsageRecord]:
    async def go():
        async with c.app.state.db.session() as session:
            return await store.list_usage(session, limit=1000)
    return c.portal.call(go)


def _outcomes(c: TestClient) -> list[RoutingOutcome]:
    async def go():
        async with c.app.state.db.session() as session:
            return list((await session.execute(select(RoutingOutcome))).scalars())
    return c.portal.call(go)


def _post(c, **extra):
    return c.post("/v1/chat/completions", headers=DEMO,
                  json={"messages": [{"role": "user", "content": _PROMPT}], **extra})


# ---- envelopes ---------------------------------------------------------------

def test_block_is_400_content_blocked_envelope():
    with _client() as c:
        _raising_pipeline(c, ContentBlocked(_block_record()))
        r = _post(c)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["message"] == "request blocked by content policy"
    assert err["type"] == "invalid_request_error"
    assert err["code"] == "content_blocked"
    assert err["param"] is None
    assert err["content_guard"] == {"layer": "judge", "categories": ["weapons"],
                                    "rule_ids": []}


def test_real_deterministic_block_names_rule_not_value():
    with _client() as c:
        _with_guard(c, _rules_guard())
        r = _post(c)
    assert r.status_code == 400, r.text
    err = r.json()["error"]
    assert err["content_guard"] == {"layer": "deterministic", "categories": ["banned"],
                                    "rule_ids": ["r1"]}
    assert _RULE_VALUE not in r.text


def test_sdk_reads_content_blocked_and_no_model_call(monkeypatch):
    """Contract: a real OpenAI SDK client sees a `BadRequestError` with code
    `content_blocked` and the `content_guard` extra, and no model was called."""
    openai = pytest.importorskip("openai")
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import make_recording_acompletion, make_response
    calls: list = []
    recorder = make_recording_acompletion(make_response(content="ok"))

    async def record(**kw):
        calls.append(kw)
        return await recorder(**kw)
    monkeypatch.setattr(litellm_backend, "acompletion", record)
    with _client() as c:
        _with_guard(c, _rules_guard())
        oc = openai.OpenAI(base_url="http://testserver/v1", api_key="demo-key",
                           http_client=c, max_retries=0)
        oc._client = c
        with pytest.raises(openai.BadRequestError) as ei:
            oc.chat.completions.create(
                model="auto", messages=[{"role": "user", "content": _PROMPT}])
    assert ei.value.code == "content_blocked"
    assert ei.value.type == "invalid_request_error"
    assert ei.value.body["content_guard"]["rule_ids"] == ["r1"]
    assert calls == []


def test_oversize_block_names_the_oversize_layer():
    rec = GuardRecord(mode="enforce", verdict="block", layers=[
        GuardLayerResult(layer="classifier", model="guard-1", outcome="oversize",
                         categories=["oversize"])])
    with _client() as c:
        _raising_pipeline(c, ContentBlocked(rec))
        r = _post(c)
    assert r.status_code == 400
    assert r.json()["error"]["content_guard"] == {
        "layer": "classifier", "categories": ["oversize"], "rule_ids": []}


def test_unavailable_is_503():
    with _client() as c:
        _raising_pipeline(c, ContentGuardUnavailable(_unavailable_record()))
        r = _post(c)
    assert r.status_code == 503, r.text
    err = r.json()["error"]
    assert err["message"] == "content policy check unavailable"
    assert err["code"] == "content_guard_unavailable"
    assert err["type"] == "server_error"
    assert "content_guard" not in err


def test_stream_block_after_keepalive_commit_is_error_frame():
    """The pipeline outlasts one keepalive interval: the 200 SSE is committed,
    so the block arrives as the in-stream error frame, same code and extra."""
    with _client() as c:
        c.app.state.settings = c.app.state.settings.model_copy(update={
            "serving": c.app.state.settings.serving.model_copy(
                update={"stream_keepalive_s": 0.05})})

        async def go():
            async def work():
                await asyncio.sleep(0.15)
                raise ContentBlocked(_block_record())
            task = asyncio.create_task(work())
            await asyncio.sleep(0)
            body = ChatRequest(model="auto", messages=[Message(role="user", content="hi")])

            async def connected() -> bool:
                return False
            req = SimpleNamespace(app=c.app, is_disconnected=connected)
            gen = routes._keepalive_stream(
                req, task=task, keepalive_s=0.05, request_id="req-ka",
                body=body, tenant="demo", app_policy=AppPolicyView(),
                app_langfuse=None, profile=AppPrivacyProfile(recognizers=(), rules=()),
                session_id=None, s=c.app.state.settings, started=0.0,
                internals={"guard_record": _block_record()})
            return [f async for f in gen]
        frames = c.portal.call(go)
        rows = [u for u in _usage(c) if u.request_id == "req-ka"]
    data = [json.loads(f[len("data: "):]) for f in frames
            if f.startswith("data: ") and "[DONE]" not in f]
    err = data[-1]["error"]
    assert err["code"] == "content_blocked"
    assert err["message"] == "request blocked by content policy"
    assert err["content_guard"] == {"layer": "judge", "categories": ["weapons"],
                                    "rule_ids": []}
    # Same recorder as the plain path.
    assert [(u.status, u.cost_usd, u.guard_cost_usd) for u in rows] == [
        ("rejected", 0.25, 0.25)]


# ---- outcome and usage rows ----------------------------------------------------

def test_statuses_include_guard_statuses():
    assert "content_blocked" in STATUSES
    assert "content_guard_unavailable" in STATUSES


def test_outcome_status_column_fits_every_status():
    width = RoutingOutcome.__table__.c.status.type.length
    assert all(len(s) <= width for s in STATUSES)


def test_block_writes_outcome_and_usage_with_guard_cost():
    with _client() as c:
        _raising_pipeline(c, ContentBlocked(_block_record(0.25)))
        assert _post(c).status_code == 400
        usage, outcomes = _usage(c), _outcomes(c)
    assert len(usage) == 1
    u = usage[0]
    assert u.status == "rejected"
    assert u.cost_usd == 0.25 and u.guard_cost_usd == 0.25
    assert u.baseline_usd == 0.0
    assert u.prompt_tokens == u.completion_tokens == 0
    assert [o.status for o in outcomes] == ["content_blocked"]
    assert outcomes[0].request_id == u.request_id
    assert outcomes[0].cost_usd == 0.25
    assert outcomes[0].chosen is None


def test_unavailable_writes_outcome_and_usage():
    with _client() as c:
        _raising_pipeline(c, ContentGuardUnavailable(_unavailable_record(0.1)))
        assert _post(c).status_code == 503
        usage, outcomes = _usage(c), _outcomes(c)
    assert [(u.status, u.cost_usd, u.guard_cost_usd) for u in usage] == [
        ("rejected", 0.1, 0.1)]
    assert [o.status for o in outcomes] == ["content_guard_unavailable"]


def test_block_calls_failure_trace_with_guard(monkeypatch):
    traced = []
    monkeypatch.setattr(routes, "export_failure_trace", lambda **kw: traced.append(kw))
    rec = _block_record()
    with _client() as c:
        _raising_pipeline(c, ContentBlocked(rec))
        assert _post(c).status_code == 400
    assert len(traced) == 1
    kw = traced[0]
    assert kw["status"] == "content_blocked"
    assert kw["guard"] is rec
    assert not {"prompt", "completion", "input", "output"} & set(kw)


def test_backend_failure_after_guard_meters_guard_cost():
    """A post-guard failure row carries the guard spend it already incurred."""
    with _client() as c:
        async def run(*a, internals=None, **kw):
            internals["guard_record"] = GuardRecord(
                mode="enforce", verdict="allow", cost_usd=0.2,
                layers=[GuardLayerResult(layer="judge", outcome="allow", cost_usd=0.2)])
            internals["guard_passed"] = True
            raise BackendUnavailable("down", attempted_models=("local-8b",))
        c.app.state.pipeline.run = run
        assert _post(c).status_code == 502
        usage = _usage(c)
    assert [(u.status, u.cost_usd, u.guard_cost_usd) for u in usage] == [
        ("error", 0.2, 0.2)]


def test_verify_failed_outcome_includes_guard_cost():
    from app.pipeline import PipelineRejected
    with _client() as c:
        async def run(*a, internals=None, **kw):
            internals["guard_record"] = GuardRecord(
                mode="enforce", verdict="allow", cost_usd=0.2,
                layers=[GuardLayerResult(layer="judge", outcome="allow", cost_usd=0.2)])
            internals["outcome_trace"] = []
            internals["outcome_usage"] = {"prompt_tokens": 3, "completion_tokens": 4,
                                          "cost_usd": 1.0}
            raise PipelineRejected("leak")
        c.app.state.pipeline.run = run
        assert _post(c).status_code == 422
        outcomes = _outcomes(c)
    assert [(o.status, o.cost_usd) for o in outcomes] == [("verify_failed", 1.2)]


# ---- I1: guard spend on every non-served exit after the guard --------------------

def _allowed_then(exc: Exception, cost: float = 0.2):
    """A pipeline whose guard allowed (spending `cost`) and which then raised."""
    async def run(*a, internals=None, **kw):
        internals["guard_record"] = GuardRecord(
            mode="enforce", verdict="allow", cost_usd=cost,
            layers=[GuardLayerResult(layer="judge", outcome="allow", cost_usd=cost)])
        internals["guard_passed"] = True
        raise exc
    return run


def _day_spend(c: TestClient, app_id: str = "default") -> float:
    """`demo-key` belongs to the seeded `default` application."""
    async def go():
        async with c.app.state.db.session() as session:
            return await day_spend_usd(session, app_id)
    return c.portal.call(go)


def _post_guard_exits():
    from app.errors import ContextWindowExceeded, NoEligibleCandidate
    from app.pipeline import PipelineRejected
    return [
        ("pin_reject", PipelineRejected("requested model 'x' is not allowed"), 403,
         "rejected"),
        ("no_eligible", NoEligibleCandidate("none"), 422, "rejected"),
        ("verify_failed", PipelineRejected("leak"), 422, "rejected"),
        ("context_overflow", ContextWindowExceeded("m: too long"), 400, "rejected"),
        ("unmapped", RuntimeError("boom"), 500, "error"),
    ]


@pytest.mark.parametrize("name,exc,code,status",
                         _post_guard_exits(), ids=[e[0] for e in _post_guard_exits()])
def test_post_guard_exit_meters_guard_spend_once(name, exc, code, status):
    """Spec 5.7: a request that paid for the guard and was then not served
    still meters that spend -- exactly one usage row, counted once in the
    daily budget."""
    with _client() as c:
        c.app.state.pipeline.run = _allowed_then(exc)
        r = _post(c)
        assert r.status_code // 100 == code // 100, r.text
        usage = _usage(c)
        spent = _day_spend(c)
    assert [(u.status, u.cost_usd, u.guard_cost_usd) for u in usage] == [
        (status, 0.2, 0.2)]
    assert spent == pytest.approx(0.2)


def test_post_guard_exit_keepalive_stream_meters_guard_spend_once():
    """Same on the keepalive stream's error frame (shared recorder)."""
    from app.errors import NoEligibleCandidate
    internals: dict = {}
    with _client() as c:
        async def go():
            async def work():
                await asyncio.sleep(0.15)
                await _allowed_then(NoEligibleCandidate("none"))(internals=internals)
            task = asyncio.create_task(work())
            await asyncio.sleep(0)
            body = ChatRequest(model="auto", messages=[Message(role="user", content="hi")])

            async def connected() -> bool:
                return False
            req = SimpleNamespace(app=c.app, is_disconnected=connected)
            gen = routes._keepalive_stream(
                req, task=task, keepalive_s=0.05, request_id="req-ka-ne",
                body=body, tenant="demo", app_policy=AppPolicyView(),
                app_langfuse=None, profile=AppPrivacyProfile(recognizers=(), rules=()),
                session_id=None, s=c.app.state.settings, started=0.0,
                internals=internals)
            return [f async for f in gen]
        frames = c.portal.call(go)
        rows = [u for u in _usage(c) if u.request_id == "req-ka-ne"]
        spent = _day_spend(c, "demo")
    assert any("no_eligible" in f or "error" in f for f in frames)
    assert [(u.status, u.cost_usd, u.guard_cost_usd) for u in rows] == [
        ("rejected", 0.2, 0.2)]
    assert spent == pytest.approx(0.2)


def test_post_guard_exit_without_guard_writes_no_usage_row():
    """Unguarded apps keep today's behaviour: no usage row for a policy exit."""
    from app.errors import NoEligibleCandidate
    with _client() as c:
        async def run(*a, internals=None, **kw):
            raise NoEligibleCandidate("none")
        c.app.state.pipeline.run = run
        assert _post(c).status_code == 422
        assert _usage(c) == []


# ---- decision bus ---------------------------------------------------------------

def test_block_published_on_decision_bus():
    with _client() as c:
        q = c.app.state.bus.subscribe()
        _raising_pipeline(c, ContentBlocked(_block_record()))
        assert _post(c).status_code == 400
        events = []
        while not q.empty():
            events.append(q.get_nowait())
        tenant = _usage(c)[0].application_id
    rejected = [e for e in events if e.get("type") == "rejected"]
    assert len(rejected) == 1
    e = rejected[0]
    assert e["application_id"] == tenant
    assert e["status"] == "content_blocked"
    assert e["content_guard"]["layer"] == "judge"
    assert e["content_guard"]["categories"] == ["weapons"]
    assert e["content_guard"]["mode"] == "enforce"
    assert e["content_guard"]["verdict"] == "block"
    assert _PROMPT not in json.dumps(e)


# ---- usage aggregates ------------------------------------------------------------

def _seed(c: TestClient, rows: list[dict]) -> None:
    async def go():
        async with c.app.state.db.session() as session:
            for i, r in enumerate(rows):
                await store.record_usage(session, **{
                    "application_id": "demo", "request_id": f"agg-{i}",
                    "model": "local-8b", "provider": "onprem", "tier": "cheap",
                    "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                    "baseline_usd": 0.0, "compression_saved_usd": 0.0,
                    "routing_saved_usd": 0.0, "prompt_cache_saved_usd": 0.0,
                    "semantic_cache_saved_usd": 0.0, "latency_ms": 1.0,
                    "sensitivity": "public", "onprem_only": False, **r})
            await session.commit()
    c.portal.call(go)


_AGG_ROWS = [
    # served, guard ran: total includes guard spend
    {"status": "ok", "cost_usd": 1.25, "baseline_usd": 5.0, "guard_cost_usd": 0.25},
    # served, guard off (NULL)
    {"status": "ok", "cost_usd": 1.0, "baseline_usd": 4.0},
    # blocked by a judge: spend is real
    {"status": "rejected", "cost_usd": 0.5, "guard_cost_usd": 0.5},
    # budget rejection: no spend
    {"status": "rejected", "cost_usd": 0.0},
]


def test_usage_aggregate_includes_guard_cost():
    with _client() as c:
        _seed(c, _AGG_ROWS)

        async def go():
            async with c.app.state.db.session() as session:
                return (await store.usage_summary(session),
                        await store.usage_by_application(session),
                        await store.fleet_from_usage(session),
                        await day_spend_usd(session, "demo"))
        summary, by_app, fleet, spent = c.portal.call(go)
    # total_usd is real total spend (blocked judge spend included);
    # guard_cost_usd is summed over the same rows, NULL read as 0.
    assert summary["total_usd"] == pytest.approx(2.75)
    assert summary["guard_cost_usd"] == pytest.approx(0.75)
    assert summary["baseline_usd"] == pytest.approx(9.0)
    # savings = baseline - (total - guard): guard spend excluded from both sides.
    assert summary["baseline_usd"] - (summary["total_usd"] - summary["guard_cost_usd"]) \
        == pytest.approx(7.0)
    a = next(r for r in by_app if r["application_id"] == "demo")
    assert a["total_usd"] == pytest.approx(2.75)
    assert a["guard_cost_usd"] == pytest.approx(0.75)
    f = next(r for r in fleet if r["app"] == "demo")
    assert f["total_usd"] == pytest.approx(2.75)
    assert f["guard_cost_usd"] == pytest.approx(0.75)
    # The daily budget counts the blocked request's judge spend too.
    assert spent == pytest.approx(2.75)


def test_usage_aggregate_guard_cost_zero_without_guard():
    with _client() as c:
        _seed(c, [{"status": "ok", "cost_usd": 1.0, "baseline_usd": 2.0}])

        async def go():
            async with c.app.state.db.session() as session:
                return await store.usage_summary(session)
        summary = c.portal.call(go)
    assert summary["guard_cost_usd"] == 0.0
    assert summary["total_usd"] == pytest.approx(1.0)


def test_snapshot_stats_include_guard_cost():
    from app.api.history import fleet_over, stats_over, summarize
    resp = {"id": "r1", "model": "local-8b", "trace": [], "usage": {},
            "policy": {}, "cost": {"total_usd": 1.25, "baseline_usd": 5.0,
                                   "guard_cost_usd": 0.25}}
    s1 = summarize(resp, "demo", "cheap")
    s2 = summarize({**resp, "id": "r2", "cost": {"total_usd": 1.0,
                                                  "baseline_usd": 4.0}}, "demo", "cheap")
    assert s1.guard_cost_usd == 0.25 and s2.guard_cost_usd == 0.0
    assert stats_over([s1, s2])["guard_cost_usd"] == pytest.approx(0.25)
    assert stats_over([])["guard_cost_usd"] == 0.0
    assert fleet_over([s1, s2])[0]["guard_cost_usd"] == pytest.approx(0.25)


# ---- B130: a 503 from the OUTPUT check (the model was served and paid for) -------

def _input_allow(cost: float = 0.2) -> GuardRecord:
    return GuardRecord(mode="enforce", verdict="allow", cost_usd=cost,
                       layers=[GuardLayerResult(layer="judge", outcome="allow",
                                                cost_usd=cost)])


def _output_error(cost: float = 0.25) -> GuardRecord:
    return GuardRecord(step="content_guard_output", mode="enforce", verdict="error",
                       cost_usd=cost, layers=[
                           GuardLayerResult(layer="classifier", model="lg-guard",
                                            outcome="error", error="ConnectionError",
                                            cost_usd=cost)])


def _output_check_failed(model_cost: float = 1.0, input_cost: float = 0.2,
                         output_cost: float = 0.25, delay_s: float = 0.0):
    """A pipeline that served the model, then the output check errored in
    enforce: exactly what `Pipeline.run` stashes before raising."""
    async def run(*a, internals=None, **kw):
        if delay_s:
            await asyncio.sleep(delay_s)
        out = _output_error(output_cost)
        internals["guard_record"] = _input_allow(input_cost)
        internals["guard_passed"] = True
        internals["output_guard_record"] = out
        internals["outcome_trace"] = []
        internals["outcome_usage"] = {"prompt_tokens": 3, "completion_tokens": 4,
                                      "cost_usd": model_cost + output_cost}
        raise ContentGuardUnavailable(out)
    return run


def test_output_check_503_meters_model_and_both_guards():
    """Usage row = model + input guard + output guard, counted once; tokens
    from the stash; outcome `content_guard_unavailable` with the same cost."""
    with _client() as c:
        c.app.state.pipeline.run = _output_check_failed()
        r = _post(c)
        assert r.status_code == 503, r.text
        assert r.json()["error"]["code"] == "content_guard_unavailable"
        usage, outcomes = _usage(c), _outcomes(c)
    assert len(usage) == 1
    u = usage[0]
    assert u.status == "rejected"
    assert u.cost_usd == pytest.approx(1.45)
    assert u.guard_cost_usd == pytest.approx(0.45)
    assert (u.prompt_tokens, u.completion_tokens, u.total_tokens) == (3, 4, 7)
    assert [o.status for o in outcomes] == ["content_guard_unavailable"]
    o = outcomes[0]
    assert o.cost_usd == pytest.approx(1.45)
    assert (o.prompt_tokens, o.completion_tokens) == (3, 4)


def test_output_check_503_keepalive_stream_meters_the_same():
    internals: dict = {}
    with _client() as c:
        async def go():
            async def work():
                await asyncio.sleep(0.15)
                await _output_check_failed()(internals=internals)
            task = asyncio.create_task(work())
            await asyncio.sleep(0)
            body = ChatRequest(model="auto", messages=[Message(role="user", content="hi")])

            async def connected() -> bool:
                return False
            req = SimpleNamespace(app=c.app, is_disconnected=connected)
            gen = routes._keepalive_stream(
                req, task=task, keepalive_s=0.05, request_id="req-ka-out",
                body=body, tenant="demo", app_policy=AppPolicyView(),
                app_langfuse=None, profile=AppPrivacyProfile(recognizers=(), rules=()),
                session_id=None, s=c.app.state.settings, started=0.0,
                internals=internals)
            return [f async for f in gen]
        frames = c.portal.call(go)
        rows = [u for u in _usage(c) if u.request_id == "req-ka-out"]
        outs = [o for o in _outcomes(c) if o.request_id == "req-ka-out"]
    data = [json.loads(f[len("data: "):]) for f in frames
            if f.startswith("data: ") and "[DONE]" not in f]
    assert data[-1]["error"]["code"] == "content_guard_unavailable"
    assert [(u.status, round(u.cost_usd, 6), round(u.guard_cost_usd, 6))
            for u in rows] == [("rejected", 1.45, 0.45)]
    assert [(o.status, round(o.cost_usd, 6)) for o in outs] == [
        ("content_guard_unavailable", 1.45)]


def test_output_check_503_failure_trace_carries_both_records(monkeypatch):
    traced = []
    monkeypatch.setattr(routes, "export_failure_trace", lambda **kw: traced.append(kw))
    with _client() as c:
        c.app.state.pipeline.run = _output_check_failed()
        assert _post(c).status_code == 503
    assert len(traced) == 1
    kw = traced[0]
    assert kw["status"] == "content_guard_unavailable"
    assert kw["guard"].step == "content_guard" and kw["guard"].verdict == "allow"
    assert kw["output_guard"].step == "content_guard_output"
    assert kw["output_guard"].verdict == "error"
    assert not {"prompt", "completion", "input", "output"} & set(kw)


def test_output_check_503_real_pipeline_meters_model_cost(monkeypatch):
    """End to end through the real pipeline: the output check crashes in
    enforce (fail closed -> 503) after the model answered; the usage row
    carries the model's tokens and cost, not only the guard's."""
    from app.policy.guard.guard import ContentGuard

    async def boom(self, *a, **kw):
        raise RuntimeError("down")
    monkeypatch.setattr(ContentGuard, "evaluate_output", boom)
    with _client() as c:
        _with_guard(c, {**_rules_guard(), "check_output": True})
        r = c.post("/v1/chat/completions", headers=DEMO,
                   json={"messages": [{"role": "user", "content": "What is 2+2?"}]})
        assert r.status_code == 503, r.text
        usage, outcomes = _usage(c), _outcomes(c)
    assert len(usage) == 1
    u = usage[0]
    assert u.prompt_tokens > 0 and u.completion_tokens > 0
    assert [o.status for o in outcomes] == ["content_guard_unavailable"]
    assert outcomes[0].completion_tokens == u.completion_tokens
    assert outcomes[0].cost_usd == pytest.approx(u.cost_usd)
