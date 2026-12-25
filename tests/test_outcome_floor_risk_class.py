"""B150 consumer contract: `routing_outcomes` records the risk class the
ROUTER's tier floor used (`floor_risk_class`) and what the app's
`risk_min_score` set aside (`risk_ignored_entities`), through the real
`/v1/chat/completions` stack and read back from the admin export.

Decision: a routed row ALWAYS carries `floor_risk_class` (equal to
`risk_class` when the axis lowered nothing) and `risk_ignored_entities`
(`{}` when nothing was set aside). NULL means "not recorded" -- a row
written before the columns existed -- never "unchanged". Types and counts
only; never a value or a detector score."""
from __future__ import annotations

import json

from tests.test_risk_min_score_pipeline import (  # noqa: F401  (fixtures)
    CODE, SSN, _app, _chat, default, overlay, raised)


def _outcome(client, request_id: str) -> dict:
    r = client.get("/admin/outcomes/export")
    assert r.status_code == 200, r.text
    for line in r.text.splitlines():
        rec = json.loads(line)["outcome"]
        if rec["request_id"] == request_id:
            return rec
    raise AssertionError(f"no outcome row for {request_id}")


def test_below_bar_span_is_recorded_on_the_row(raised):
    headers = _app(raised, "floor-app", risk_min_score=0.5)
    body = _chat(raised, headers, CODE)
    row = _outcome(raised, body["id"])
    assert row["risk_class"] == "medium"
    assert row["floor_risk_class"] == "low"
    assert row["risk_ignored_entities"] == {"PERSON": 1}
    assert "getUserName" not in json.dumps(row)         # types + counts only


def test_axis_unset_records_floor_equal_to_risk_class(raised):
    headers = _app(raised, "floor-unset")
    body = _chat(raised, headers, CODE)
    row = _outcome(raised, body["id"])
    assert row["risk_class"] == "medium"
    assert row["floor_risk_class"] == "medium"
    assert row["risk_ignored_entities"] == {}


def test_high_risk_is_never_lowered_on_the_row(raised):
    headers = _app(raised, "floor-ssn", risk_min_score=0.5)
    body = _chat(raised, headers, CODE + f"\n# customer ssn {SSN}\n")
    row = _outcome(raised, body["id"])
    assert row["risk_class"] == "high"
    assert row["floor_risk_class"] == "high"
    assert SSN not in json.dumps(row)


def test_columns_are_populated_on_a_stream_request(raised):
    headers = _app(raised, "floor-stream", risk_min_score=0.5,
                   stream_mode="verified_then_stream")
    r = raised.post("/v1/chat/completions", headers=headers, json={
        "model": "auto", "stream": True,
        "messages": [{"role": "user", "content": CODE}]})
    assert r.status_code == 200, r.text
    ids = {json.loads(ln[6:])["id"] for ln in r.text.splitlines()
           if ln.startswith("data: {")}
    assert len(ids) == 1
    row = _outcome(raised, ids.pop())
    assert row["risk_class"] == "medium"
    assert row["floor_risk_class"] == "low"
    assert row["risk_ignored_entities"] == {"PERSON": 1}
