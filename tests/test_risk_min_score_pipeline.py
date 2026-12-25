"""B122 consumer contract: `risk_min_score` through the real
`/v1/chat/completions` stack.

A client application sends ordinary source code. A Presidio-shaped stub tags
a code identifier as a weak (0.35) PERSON -- what real Presidio does to
identifiers, dates, paths and URLs -- which matches the `confidential` rule,
risk `medium`, and floors the request to the mid tier. With the app's
`risk_min_score` set (under a raised deployment ceiling) that weak span is
ignored for the TIER FLOOR only:

* the request lands on the cheap tier;
* the identifier is still redacted on the wire, and placement still records
  the confidential rule;
* an SSN in the same request still floors (high -> best allowed on-prem tier),
  still routes on-prem only, and is still redacted;
* with the axis unset, behaviour (and the response's policy block) is exactly
  as before.

Asserted on what reached the model (`CALLS[-1]`) and on the response, never on
the trace's claims alone."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import app.main as main_mod
import app.obs.export as export_mod
import app.obs.otel as otel
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests._litellm_fake import CALLS, make_recording_acompletion, make_response
from tests.test_risk_min_score import CodeStub

_ADMIN = {"email": "admin@routeforge.local", "password": "changeme"}

CODE = (
    "Can you review this method?\n\n"
    "```python\n"
    "def getUserName(self):\n"
    "    return self._name\n"
    "```\n"
)
SSN = "123-45-6789"


@pytest.fixture
def overlay(tmp_path, monkeypatch):
    """A deployment that raised the ceiling to 0.6."""
    (tmp_path / "serving.yaml").write_text("policy:\n  max_risk_min_score: 0.6\n")
    monkeypatch.setenv("SP_CONFIG_OVERLAY_DIR", str(tmp_path))


def _client(monkeypatch) -> TestClient:
    monkeypatch.setattr(main_mod, "make_detector", lambda mode: CodeStub())
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(make_response(content="Looks fine.")))
    return TestClient(create_app())


@pytest.fixture
def raised(overlay, monkeypatch) -> TestClient:
    return _client(monkeypatch)


@pytest.fixture
def default(monkeypatch) -> TestClient:
    return _client(monkeypatch)


def _app(client, app_id: str, **policy) -> dict:
    assert client.post("/admin/login", json=_ADMIN).status_code == 200
    created = client.post("/admin/applications", json={"id": app_id, "name": app_id})
    assert created.status_code == 200, created.text
    if policy:
        put = client.put(f"/admin/applications/{app_id}/policy", json=policy)
        assert put.status_code == 200, put.text
    return {"Authorization": f"Bearer {created.json()['token']}"}


def _chat(client, headers, content: str) -> dict:
    CALLS.clear()
    r = client.post("/v1/chat/completions", headers=headers, json={
        "model": "auto", "messages": [{"role": "user", "content": content}]})
    assert r.status_code == 200, r.text
    body = r.json()
    pytest.importorskip("openai.types.chat").ChatCompletion.model_validate(body)
    return body


def _wire_model() -> str:
    """The model the backend was actually called with, minus the LiteLLM
    provider prefix (`openai/local-8b` -> `local-8b`)."""
    return str(CALLS[-1]["model"]).rsplit("/", 1)[-1]


def _wire() -> str:
    return json.dumps(CALLS[-1]["messages"])


# --- the contract ------------------------------------------------------------

def test_code_snippet_with_axis_set_lands_on_cheap_tier(raised):
    headers = _app(raised, "code-app", risk_min_score=0.5)
    body = _chat(raised, headers, CODE)
    assert body["model"] == "local-8b"                       # cheap tier
    assert _wire_model() == "local-8b"                       # ...and on the wire
    wire = _wire()
    assert "getUserName" not in wire                         # still redacted
    p = body["policy"]
    assert p["sensitivity"] == "confidential"                # placement saw it
    assert "PERSON" in p["detected_entities"]
    assert "rule:confidential" in p["cross_axis_rules_fired"]
    assert p["risk_min_score"] == 0.5
    assert p["risk_class"] == "medium"
    assert p["floor_risk_class"] == "low"
    assert p["risk_ignored_entities"] == {"PERSON": 1}
    assert "getUserName" not in json.dumps(p)                # types + counts only


def test_ssn_in_the_same_request_still_floors_and_redacts(raised):
    headers = _app(raised, "code-ssn", risk_min_score=0.5)
    body = _chat(raised, headers, CODE + f"\n# customer ssn {SSN}\n")
    p = body["policy"]
    assert p["onprem_only"] is True
    assert p["floor_risk_class"] == "high"
    # high floors to frontier, clamped to the best ALLOWED (on-prem) tier.
    assert body["model"] == "local-32b"
    assert _wire_model() == "local-32b"
    wire = _wire()
    assert SSN not in wire and "getUserName" not in wire


def test_axis_unset_behaviour_and_policy_block_unchanged(raised):
    headers = _app(raised, "code-unset")
    body = _chat(raised, headers, CODE)
    assert body["model"] == "local-32b"                      # medium floor -> mid
    assert _wire_model() == "local-32b"
    assert "getUserName" not in _wire()
    p = body["policy"]
    for key in ("risk_min_score", "risk_class", "floor_risk_class",
                "risk_ignored_entities"):
        assert key not in p, key


def test_axis_changes_the_app_policy_version(raised):
    headers = _app(raised, "code-ver")
    before = _chat(raised, headers, CODE)["policy"]["app_policy_version"]
    assert raised.put("/admin/applications/code-ver/policy",
                      json={"risk_min_score": 0.5}).status_code == 200
    after = _chat(raised, headers, CODE)["policy"]["app_policy_version"]
    assert before != after


# --- admin API ---------------------------------------------------------------

def test_admin_round_trip_effective_and_reset(raised):
    _app(raised, "adm")
    put = raised.put("/admin/applications/adm/policy", json={"risk_min_score": 0.5})
    assert put.status_code == 200, put.text
    assert put.json()["policy"]["risk_min_score"] == 0.5
    eff = put.json()["effective"]
    assert eff["risk_min_score"] == 0.5
    assert eff["max_risk_min_score"] == 0.6
    reset = raised.put("/admin/applications/adm/policy", json={"reset": ["risk_min_score"]})
    assert reset.status_code == 200, reset.text
    assert reset.json()["policy"]["risk_min_score"] is None
    assert reset.json()["effective"]["risk_min_score"] == 0.0


def test_admin_refuses_a_value_above_the_ceiling(raised):
    _app(raised, "adm-hi")
    r = raised.put("/admin/applications/adm-hi/policy", json={"risk_min_score": 0.7})
    assert r.status_code == 422
    assert "max_risk_min_score" in r.text and "0.6" in r.text


def test_default_ceiling_refuses_any_positive_value(default):
    _app(default, "adm-def")
    r = default.put("/admin/applications/adm-def/policy", json={"risk_min_score": 0.3})
    assert r.status_code == 422
    assert "max_risk_min_score" in r.text
    ok = default.put("/admin/applications/adm-def/policy", json={"risk_min_score": 0.0})
    assert ok.status_code == 200, ok.text


@pytest.mark.parametrize("bad", [-0.1, 1.5])
def test_out_of_range_is_422(raised, bad):
    _app(raised, "adm-bad")
    r = raised.put("/admin/applications/adm-bad/policy", json={"risk_min_score": bad})
    assert r.status_code == 422
    assert "risk_min_score" in r.text


# --- trace -------------------------------------------------------------------

@pytest.fixture
def mem_provider(monkeypatch):
    mem = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(otel.RedactingSpanExporter(mem)))
    monkeypatch.setattr(otel, "_provider", provider)
    return mem


def test_trace_carries_bar_classes_and_ignored_types(mem_provider):
    export_mod.export_trace(
        request_id="req-b122", tenant_id="acme", model="local-8b",
        cost={"total_usd": 0.0, "baseline_usd": 0.0},
        policy={"app_policy_version": "abc", "risk_min_score": 0.5,
                "risk_class": "medium", "floor_risk_class": "low",
                "risk_ignored_entities": {"PERSON": 2, "DATE_TIME": 1}},
        trace=[])
    otel._provider.force_flush()
    root = next(s for s in mem_provider.get_finished_spans() if s.name == "serving.request")
    assert root.attributes["sp.risk_min_score"] == 0.5
    assert root.attributes["sp.risk_class"] == "medium"
    assert root.attributes["sp.floor_risk_class"] == "low"
    assert root.attributes["sp.risk_ignored_entities"] == "DATE_TIME:1,PERSON:2"


def test_trace_omits_the_keys_when_the_axis_is_unset(mem_provider):
    export_mod.export_trace(
        request_id="req-b122u", tenant_id="acme", model="local-8b",
        cost={"total_usd": 0.0, "baseline_usd": 0.0},
        policy={"app_policy_version": "abc"}, trace=[])
    otel._provider.force_flush()
    root = next(s for s in mem_provider.get_finished_spans() if s.name == "serving.request")
    assert "sp.risk_min_score" not in root.attributes
