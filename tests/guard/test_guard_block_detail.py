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
    for text in (json.dumps(o.guard_block), listing.text):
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
        assert _post(c).status_code == 200
        outs = _outcomes(c)
        _login(c)
        lines = [json.loads(x) for x in
                 c.get("/admin/outcomes/export").text.strip().splitlines()]
    assert len(outs) == 2
    assert all(o.status == "ok" and o.guard_block is None for o in outs)
    assert all("guard_block" in l["outcome"] and l["outcome"]["guard_block"] is None
               for l in lines)


def test_rejection_without_a_guard_block_has_guard_null():
    import datetime as dt
    from tests.test_admin_rejections import _client as rc, _seed, _rows
    with rc() as c:
        _seed(c, _rows())
        _login(c)
        items = c.get("/admin/rejections").json()["items"]
    assert items and all(i["guard"] is None for i in items)
