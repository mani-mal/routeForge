"""B141: `routing_outcomes.cached_prompt_tokens` -- the prompt tokens the
serving provider reported as cache hits. None = the provider reported
nothing (distinct from a reported 0), end to end, same as `usage_records`."""
from __future__ import annotations

import json

from app.apps.outcomes import build_ok_outcome
from app.gateway.backends import litellm_backend
from tests._litellm_fake import make_recording_acompletion, make_response
from tests.test_admin_api import _login
from tests.test_outcome_hooks import DEMO, HELLO, _client, _only


def _response(cached):
    resp = make_response(content="fine")
    if cached != "absent":
        resp._data["usage"]["prompt_tokens_details"] = {"cached_tokens": cached}
    return resp


def test_reported_cached_tokens_are_stored(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(_response(1200)))
    with _client() as c:
        assert c.post("/v1/chat/completions", headers=DEMO, json=HELLO).status_code == 200
        assert _only(c).cached_prompt_tokens == 1200


def test_reported_zero_is_stored_as_zero(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(_response(0)))
    with _client() as c:
        assert c.post("/v1/chat/completions", headers=DEMO, json=HELLO).status_code == 200
        assert _only(c).cached_prompt_tokens == 0


def test_unreported_cached_tokens_stay_none(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(_response("absent")))
    with _client() as c:
        assert c.post("/v1/chat/completions", headers=DEMO, json=HELLO).status_code == 200
        assert _only(c).cached_prompt_tokens is None


def test_builder_missing_or_none_usage_key_is_none():
    for usage in ({"prompt_tokens": 5}, {"prompt_tokens": 5, "cached_prompt_tokens": None}):
        row = build_ok_outcome(
            {"usage": usage}, request_id="r", application_id="a", outcome_ctx={},
            routing_policy_version="v", workload=None, workload_source="none")
        assert row["cached_prompt_tokens"] is None


def test_export_rows_carry_cached_prompt_tokens(monkeypatch):
    monkeypatch.setattr(litellm_backend, "acompletion",
                        make_recording_acompletion(_response(321)))
    with _client() as c:
        _login(c)
        assert c.post("/v1/chat/completions", headers=DEMO, json=HELLO).status_code == 200
        r = c.get("/admin/outcomes/export")
        assert r.status_code == 200
        (line,) = [json.loads(x) for x in r.text.strip().splitlines() if x]
        assert line["outcome"]["cached_prompt_tokens"] == 321
