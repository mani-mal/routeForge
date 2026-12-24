"""B96: gateway-only evidence on every response's `policy` block.

A governance controller's best triggers are the ones only RouteForge sees. The
certificate already carried placement, the cross-axis rules, the detected
entity types and `checks`; three signals lived only inside the `trace` array
as hop records with free-text reasons:

* the step-9 verdict        -> `policy.verification_verdict` (VERIFY_MODES)
* the failover attempt count -> `policy.failover_attempts`
* the backend error class    -> `policy.backend_error_kinds` (closed kinds)

One helper (`app/apps/outcomes.py::response_evidence`) derives all three from
the trace, sharing `_verify_mode` / `backend_errors` with the outcome row, so
the response and the row cannot disagree. Content-free by construction:
enums and an int. Asserted at the HTTP boundary on the routed, cache-hit and
streaming shapes, plus the trace attributes."""
from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from app.apps.outcomes import VERIFY_MODES, response_evidence
from app.gateway.backends import litellm_backend
from app.main import create_app
from tests._litellm_fake import make_streaming_acompletion
from tests.test_admin_api import _login

DEMO = {"Authorization": "Bearer demo-key"}
HELLO = {"messages": [{"role": "user", "content": "hello there"}]}
EVIDENCE_KEYS = {"verification_verdict", "failover_attempts", "backend_error_kinds"}


# --- the helper ---------------------------------------------------------------

def test_response_evidence_reads_the_trace():
    trace = [
        {"step": "gateway", "chosen": None, "attempted": "a", "hop_index": 0,
         "scoring": {"candidates": [{"name": "a"}]},
         "backend_error": {"type": "APIConnectionError", "http_status": None,
                           "kind": "connect"}},
        {"step": "gateway", "chosen": None, "attempted": "b", "hop_index": 1,
         "scoring": {"candidates": [{"name": "b"}]},
         "backend_error": {"type": "RateLimitError", "http_status": 429,
                           "kind": "http_429"}},
        {"step": "router", "chosen": "c", "hop_index": 2},
        {"step": "verify", "required": True, "performed": True, "passed": True,
         "reason": "verified"},
    ]
    assert response_evidence(trace) == {
        "verification_verdict": "verified",
        "failover_attempts": 2,
        "backend_error_kinds": ["connect", "http_429"],
    }


def test_response_evidence_of_a_clean_trace():
    trace = [{"step": "router", "chosen": "c", "hop_index": 0},
             {"step": "verify", "required": False, "performed": False,
              "passed": True, "reason": "not required"}]
    assert response_evidence(trace) == {
        "verification_verdict": "not_required", "failover_attempts": 0,
        "backend_error_kinds": []}


def test_response_evidence_never_carries_free_text():
    """Only the closed kind leaves -- not the class name, status or reason."""
    trace = [{"step": "gateway", "chosen": None, "attempted": "a",
              "scoring": {"candidates": []}, "reason": "SECRET text",
              "backend_error": {"type": "X", "http_status": 500, "kind": "http_5xx"}},
             {"step": "verify", "required": True, "performed": True,
              "passed": False, "reason": "failed closed: SECRET"}]
    ev = response_evidence(trace)
    assert "SECRET" not in json.dumps(ev)
    assert ev["verification_verdict"] in VERIFY_MODES


# --- the HTTP boundary ----------------------------------------------------------

def _client():
    return TestClient(create_app(), raise_server_exceptions=False)


def test_routed_response_carries_the_evidence():
    with _client() as c:
        r = c.post("/v1/chat/completions", headers=DEMO, json=HELLO)
        assert r.status_code == 200, r.text
        policy = r.json()["policy"]
        assert EVIDENCE_KEYS <= policy.keys()
        assert policy["verification_verdict"] == "not_required"
        assert policy["failover_attempts"] == 0
        assert policy["backend_error_kinds"] == []


def test_failover_is_counted_and_classified(monkeypatch):
    real = litellm_backend._acompletion
    failed: list[str] = []

    async def _first_fails(model, call):
        if not failed:
            failed.append(model)
            raise ConnectionError("connection refused")
        return await real(model, call)

    monkeypatch.setattr(litellm_backend, "_acompletion", _first_fails)
    with _client() as c:
        r = c.post("/v1/chat/completions", headers=DEMO, json=HELLO)
        assert r.status_code == 200, r.text
        policy = r.json()["policy"]
        assert policy["failover_attempts"] == 1
        assert policy["backend_error_kinds"] == ["connect"]
        assert "connection refused" not in json.dumps(policy)


def test_verified_request_reports_verified():
    """An SSN trips the `restricted` rule -> require_verification -> step 9
    runs; the verdict says so without the client parsing `trace`."""
    with _client() as c:
        r = c.post("/v1/chat/completions", headers=DEMO, json={
            "messages": [{"role": "user", "content": "my ssn is 482-73-1946"}]})
        assert r.status_code == 200, r.text
        assert r.json()["policy"]["verification_verdict"] == "verified"


def test_cache_hit_carries_the_evidence(monkeypatch):
    monkeypatch.setenv("SP_SEMANTIC_CACHE", "on")
    with _client() as c:
        c.post("/v1/chat/completions", headers=DEMO, json=HELLO)
        hit = c.post("/v1/chat/completions", headers=DEMO, json=HELLO).json()
        assert any(t.get("step") == "cache" and t.get("hit") for t in hit["trace"])
        policy = hit["policy"]
        assert EVIDENCE_KEYS <= policy.keys()
        assert policy["failover_attempts"] == 0
        assert policy["verification_verdict"] in VERIFY_MODES


@pytest.mark.parametrize("mode,verdict", [("stream_unverified", "waived_stream"),
                                          ("incremental_verify", "incremental")])
def test_streamed_response_record_carries_the_evidence(monkeypatch, mode, verdict):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_streaming_acompletion(["Hel", "lo"]))
    with _client() as c:
        _login(c)
        app_id = f"ev-{mode.replace('_', '-')}"
        tok = c.post("/admin/applications", json={"id": app_id, "name": app_id}).json()["token"]
        assert c.put(f"/admin/applications/{app_id}/policy",
                     json={"stream_mode": mode}).status_code == 200
        r = c.post("/v1/chat/completions", headers={"Authorization": f"Bearer {tok}"},
                   json={**HELLO, "stream": True})
        assert r.status_code == 200, r.text
        first = json.loads(r.text.split("\n\n")[0][len("data: "):])
        snap = c.get(f"/api/requests/{first['id']}").json()
        policy = snap["policy"]
        assert EVIDENCE_KEYS <= policy.keys()
        assert policy["verification_verdict"] == verdict
        assert policy["failover_attempts"] == 0


def test_trace_attributes_carry_the_evidence():
    from app.obs import export

    captured = {}

    class _Span:
        def __init__(self):
            self.attrs = {}
        def set_attribute(self, k, v):
            self.attrs[k] = v
        def __enter__(self):
            return self
        def __exit__(self, *a):
            return False
        def end(self, *a, **k):
            pass

    root = _Span()
    policy = {"verification_verdict": "verified", "failover_attempts": 2,
              "backend_error_kinds": ["connect", "http_429"]}
    export._set_evidence(root, policy)
    captured.update(root.attrs)
    assert captured["sp.verification_verdict"] == "verified"
    assert captured["sp.failover_attempts"] == 2
    assert captured["sp.backend_error_kinds"] == "connect,http_429"
