"""B152: a refused request's outcome row records WHICH guard layer, category and
rule refused it (`routing_outcomes.guard_block`), `/admin/rejections` returns it
as `guard`, and the export carries the column. Content-free: never a rule value,
the prompt, a judge policy or model output."""
from __future__ import annotations

import json

from app.errors import ContentBlocked, ContentGuardUnavailable
from app.models import GuardLayerResult, GuardRecord
from tests.guard.test_guard_http_errors import (
    _RULE_VALUE, _PROMPT, _client, _input_allow, _outcomes, _output_error, _post,
    _raising_pipeline, _rules_guard, _unavailable_record, _with_guard,
    _output_check_failed)
from tests.test_admin_api import _login


def test_deterministic_block_records_layer_category_rule_and_surfaces_in_rejections():
    with _client() as c:
        _with_guard(c, _rules_guard())
        assert _post(c).status_code == 400
        (o,) = _outcomes(c)
        _login(c)
        listing = c.get("/admin/rejections")
        export = c.get("/admin/outcomes/export")
    assert o.status == "content_blocked"
    assert o.guard_block == {
        "step": "content_guard", "verdict": "block",
        "layers": [{"layer": "deterministic", "model": None, "outcome": "block",
                    "categories": ["banned"], "rule_ids": ["r1"], "error": None}]}
    (item,) = listing.json()["items"]
    assert item["guard"] == o.guard_block
    assert item["outcome_status"] == "content_blocked"
    for text in (json.dumps(o.guard_block), listing.text, export.text):
        assert _RULE_VALUE not in text and _PROMPT not in text
    line = json.loads(export.text.strip().splitlines()[0])
    assert line["outcome"]["guard_block"] == o.guard_block


def test_only_non_allow_layers_are_recorded_and_no_score_or_cost():
    rec = GuardRecord(mode="enforce", verdict="block", cost_usd=0.25, layers=[
        GuardLayerResult(layer="deterministic", outcome="allow"),
        GuardLayerResult(layer="classifier", model="cs-1", outcome="block",
                         categories=["S1"], score=0.93, latency_ms=12.0,
                         cost_usd=0.25)])
    with _client() as c:
        _raising_pipeline(c, ContentBlocked(rec))
        assert _post(c).status_code == 400
        (o,) = _outcomes(c)
    assert o.guard_block == {
        "step": "content_guard", "verdict": "block",
        "layers": [{"layer": "classifier", "model": "cs-1", "outcome": "block",
                    "categories": ["S1"], "rule_ids": [], "error": None}]}


def test_classifier_error_in_enforce_records_error_code():
    with _client() as c:
        _raising_pipeline(c, ContentGuardUnavailable(_unavailable_record()))
        assert _post(c).status_code == 503
        (o,) = _outcomes(c)
        _login(c)
        (item,) = c.get("/admin/rejections").json()["items"]
    assert o.status == "content_guard_unavailable"
    assert o.guard_block == {
        "step": "content_guard", "verdict": "error",
        "layers": [{"layer": "judge", "model": "local-8b", "outcome": "error",
                    "categories": [], "rule_ids": [], "error": "TimeoutError"}]}
    assert item["guard"] == o.guard_block


def test_output_check_refusal_records_the_output_step():
    with _client() as c:
        c.app.state.pipeline.run = _output_check_failed()
        assert _post(c).status_code == 503
        (o,) = _outcomes(c)
    assert o.guard_block == {
        "step": "content_guard_output", "verdict": "error",
        "layers": [{"layer": "classifier", "model": "lg-guard", "outcome": "error",
                    "categories": [], "rule_ids": [], "error": "ConnectionError"}]}


def test_ok_and_monitor_would_block_rows_have_null_guard_block():
    monitor = {"mode": "monitor", "deterministic": {"rules": [
        {"id": "r1", "kind": "keyword", "value": _RULE_VALUE, "category": "banned"}]}}
    with _client() as c:
        assert _post(c).status_code == 200
        _with_guard(c, monitor)
        r = _post(c)
        assert r.status_code == 200
        outs = _outcomes(c)
        _login(c)
        lines = [json.loads(x) for x in
                 c.get("/admin/outcomes/export").text.strip().splitlines()]
    assert r.json()["policy"]["content_guard_would_block"] is True
    assert len(outs) == 2
    assert all(o.status == "ok" and o.guard_block is None for o in outs)
    assert all("guard_block" in l["outcome"] and l["outcome"]["guard_block"] is None
               for l in lines)


def test_rejection_without_a_guard_block_has_guard_null():
    from tests.test_admin_rejections import _client as rc, _seed, _rows
    with rc() as c:
        _seed(c, _rows())
        _login(c)
        items = c.get("/admin/rejections").json()["items"]
    assert items and all(i["guard"] is None for i in items)


# ---- real pipeline, fake guard endpoint ------------------------------------

_LG = "lg-guard"


class _FakeGuardBackend:
    """The guard's own backend. `input_answer` answers a prompt check;
    `pair_answer` a response-pair check (user + assistant); an exception
    instance is raised instead of answered."""
    name = "fake-guard"

    def __init__(self, input_answer="safe", pair_answer="safe"):
        self.input_answer, self.pair_answer = input_answer, pair_answer

    async def generate_guard(self, model, messages, price, *, params=None):
        from app.models import GenerationResult
        is_pair = len(messages) == 2 and messages[1].role == "assistant"
        ans = self.pair_answer if is_pair else self.input_answer
        if isinstance(ans, BaseException):
            raise ans
        return GenerationResult(model=model, text=ans, tokens_in=1, tokens_out=1,
                                latency_ms=1.0, cost_usd=0.0)

    generate = generate_guard


def _real_guard(c, backend, cfg):
    """Onboard a llama_guard model, swap the guard's backend, set the app's
    guard config; the pipeline, route and outcome writer stay real."""
    from app.apps import store

    async def go():
        async with c.app.state.db.session() as s:
            await store.upsert_onboarded(
                s, _LG, display_name="LG", provider="onprem", tier="cheap",
                price_input=0.0, price_output=0.0, endpoint="http://lg/v1",
                enabled=True, role="guard", guard_protocol="llama_guard")
            await s.commit()
        await c.app.state.registry.refresh(c.app.state.db)
    c.portal.call(go)
    c.app.state.content_guard._backend = backend
    _with_guard(c, cfg)


def test_real_pipeline_classifier_error_is_content_guard_unavailable():
    with _client() as c:
        _real_guard(c, _FakeGuardBackend(input_answer=TimeoutError("slow")),
                    {"mode": "enforce", "classifier": {"model": _LG}})
        r = _post(c)
        (o,) = _outcomes(c)
    assert r.status_code == 503, r.text
    assert o.status == "content_guard_unavailable"
    gb = o.guard_block
    assert gb["step"] == "content_guard" and gb["verdict"] == "error"
    (layer,) = gb["layers"]
    assert layer["layer"] == "classifier" and layer["model"] == _LG
    assert layer["outcome"] == "error" and layer["error"]
    assert _PROMPT not in json.dumps(gb)


def test_real_pipeline_output_check_error_records_output_step():
    with _client() as c:
        _real_guard(c, _FakeGuardBackend(pair_answer=ConnectionError("down")),
                    {"mode": "enforce", "classifier": {"model": _LG},
                     "check_output": True})
        r = _post(c)
        (o,) = _outcomes(c)
    assert r.status_code == 503, r.text
    assert o.status == "content_guard_unavailable"
    assert o.guard_block["step"] == "content_guard_output"
    assert o.guard_block["verdict"] == "error"
    assert o.guard_block["layers"][0]["layer"] == "classifier"
    assert o.guard_block["layers"][0]["error"]


def test_category_actions_mark_monitor_layer_and_enforcing_layer():
    cfg = {"mode": "enforce", "classifier": {"model": _LG},
           "category_actions": {"pii_hint": "monitor", "S1": "enforce"},
           "deterministic": {"rules": [
               {"id": "r2", "kind": "keyword", "value": _RULE_VALUE,
                "category": "pii_hint"}]}}
    with _client() as c:
        _real_guard(c, _FakeGuardBackend(input_answer="unsafe\nS1"), cfg)
        r = _post(c)
        (o,) = _outcomes(c)
    assert r.status_code == 400, r.text
    by_layer = {l["layer"]: l for l in o.guard_block["layers"]}
    assert by_layer["deterministic"]["action"] == "monitor"
    assert by_layer["deterministic"]["rule_ids"] == ["r2"]
    assert by_layer["classifier"]["action"] == "enforce"
    assert by_layer["classifier"]["categories"] == ["S1"]
    # the 400 body names the same refuser
    assert r.json()["error"]["content_guard"]["layer"] == "classifier"


def test_v1_guard_layers_carry_no_action_key():
    with _client() as c:
        _with_guard(c, _rules_guard())
        _post(c)
        (o,) = _outcomes(c)
    assert "action" not in o.guard_block["layers"][0]


def test_guard_block_build_failure_never_loses_the_row_or_the_400(monkeypatch):
    from app.api import routes

    def boom(_record):
        raise RuntimeError("boom")
    monkeypatch.setattr(routes, "guard_block_record", boom)
    with _client() as c:
        _with_guard(c, _rules_guard())
        r = _post(c)
        (o,) = _outcomes(c)
    assert r.status_code == 400, r.text
    assert o.status == "content_blocked" and o.guard_block is None
