"""Content guard at the HTTP boundary (consumer contract): an unguarded app is
byte-for-byte unaffected apart from the four new certificate keys, and a
guarded app gets the wire shapes OpenAI clients already know how to handle --
a 400 `invalid_request_error` for a block, an SSE error frame (first data
frame, no content delta before it) when the stream was already committed by a
keepalive. What reached the model is asserted on the recording backend."""
from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from tests._litellm_fake import CALLS, make_response
from tests.conftest import v1_error
from tests.onboarding.clients import openai_sdk_tool_replay
from tests.onboarding.harness import (
    add_model, conformance_client, disable_seeded_models, install_dual_fake, onboard,
)
from app.apps import store
from app.gateway.backends import litellm_backend

MODEL = "conf-model"
JUDGE = "guard-judge"
TERM = "forbidden-term-xyz"
GUARD_KEYS = ("content_guard_mode", "content_guard_verdict",
              "content_guard_layers", "content_guard_would_block",
              # B130: the output check's two keys, skipped / False here.
              "content_guard_output_verdict", "content_guard_output_would_block")
# B96: gateway evidence, on every response; asserted below, then stripped so
# the pre-guard baseline comparison is unchanged.
EVIDENCE = {"verification_verdict": "not_required", "failover_attempts": 0,
            "backend_error_kinds": []}
RULES = {"mode": "enforce", "deterministic": {"rules": [
    {"id": "r1", "kind": "keyword", "value": TERM, "category": "banned"}]}}
JUDGE_CFG = {"mode": "enforce", "judge": {
    "model": JUDGE, "policy": "Block requests that ask for the forbidden thing.",
    "categories": ["banned"]}}
BLOCK_ANSWER = '{"verdict":"block","category":"banned"}'


def _msgs(text: str) -> dict:
    return {"model": "auto", "messages": [{"role": "user", "content": text}]}


def _setup(c, app_id: str, **policy):
    disable_seeded_models(c)
    add_model(c, MODEL)
    return onboard(c, app_id, **policy)


def _events(text: str) -> list[str]:
    return [b for b in text.split("\n\n") if b]


def _data(events: list[str]) -> list[str]:
    return [e for e in events if e.startswith("data: ")]


@pytest.fixture(autouse=True)
def _fake(monkeypatch):
    CALLS.clear()
    install_dual_fake(monkeypatch)


# Response bodies of an unguarded app captured on main at de9fa78 (the branch
# point, before the content guard), through this same harness and fake backend
# (one plain completion, then the tool-call replay, in a fresh client).
# Normalised by _norm(): the keys in _VOLATILE are dropped because they differ
# per run -- id/created (request id, clock), session_id (derived id),
# latency_ms (wall-clock timing), endpoint_registry_version (a content hash that
# legitimately moves when the registry schema grows). app_policy_version is NOT
# normalised: it is pinned below (PRE_GUARD_APP_POLICY_VERSION).
# Everything else is deterministic under the fake and compared by value.
_VOLATILE = {"id", "created", "session_id", "latency_ms",
             "endpoint_registry_version"}

# app_policy_version of the unguarded app these tests build, captured on main at
# de9fa78 (before the content guard). content_guard is folded into the version
# only when non-None, so an unguarded app must still hash to exactly this.
PRE_GUARD_APP_POLICY_VERSION = "39260c5ee1ad"

BASELINE_PLAIN = {'choices': [{'finish_reason': 'stop',
              'index': 0,
              'message': {'content': 'ROUTEFORGE_OK',
                          'name': None,
                          'role': 'assistant',
                          'tool_call_id': None,
                          'tool_calls': None}}],
 'cost': {'baseline_usd': 9.6e-05,
          'compression_saved_usd': 0.0,
          'prompt_cache_saved_usd': 0.0,
          'routing_saved_usd': 9.6e-05,
          'total_usd': 0.0},
 'display': {'input': None, 'mode': 'off', 'output': None},
 'model': 'conf-model',
 'model_display': 'conf-model',
 'object': 'chat.completion',
 'policy': {'allowed_providers': ['onprem'],
            'checks': {'chosen_in_eligible_set': True,
                       'fallback_in_eligible_set': None},
            'client_output_mode': 'redact',
            'content_integrity_mode': 'transformations_allowed',
            'cross_axis_rules_fired': [],
            'detected_entities': [],
            'detected_entity_types': [],
            'detection_mode': 'regex',
            'endpoint_data_handling': {'accepts_raw_sensitive': 'unknown',
                                       'prompt_retention': 'unknown',
                                       'region': 'unknown',
                                       'source': {'accepts_raw_sensitive': 'unknown',
                                                  'prompt_retention': 'unknown',
                                                  'region': 'unknown'}},
            'inherited_entity_types': [],
            'model_input_mode': 'redact',
            'onprem_only': False,
            'placement': 'any',
            'placement_sources': ['app_policy'],
            'policy_mode': 'enforced',
            'quality_floor': None,
            'scoring': {'availability': {'n': 0, 'src': 'neutral', 'v': 1.0},
                        'cost': {'cached': 'unpriced', 'est_usd': 0.0, 'norm': 0.0},
                        'latency': {'ms': 200.0, 'n': 0, 'src': 'tier_default'},
                        'latency_scale_ms': 1000.0,
                        'max_latency_norm': 3.0,
                        'name': 'conf-model',
                        'quality': {'src': 'tier_default', 'v': 0.5},
                        'score': 0.64,
                        'signals_enabled': True,
                        'weights': {'availability': 0.2,
                                    'cost': 0.6,
                                    'latency': 0.3,
                                    'quality': 1.0}},
            'sensitivity': 'public',
            'stream_mode': 'off',
            'telemetry_io_mode': 'off',
            'tool_arg_redactions': 0,
            'tool_arg_skipped': 0,
            'tool_arg_skipped_types': [],
            'tool_args_bar_types': ['DATE_TIME',
                                    'LOCATION',
                                    'NRP',
                                    'PERSON',
                                    'URL',
                                    'US_DRIVER_LICENSE'],
            'tool_args_min_score': 0.5,
            'trajectory_mode': 'off'},
 'quality': {'chosen': 0.5, 'source': 'tier_default', 'sum': 0.5},
 'trace': [{'actual_cost_usd': 0.0,
            # B67 added the answer confidence to every app's router hop (the
            # fake sends no logprobs, so DEFAULT_CONFIDENCE, labelled default).
            'answer_confidence': 0.9,
            'answer_confidence_source': 'default',
            'attempted': None,
            'chosen': 'conf-model',
            'chosen_display_name': 'conf-model',
            'chosen_provider': 'onprem',
            'chosen_tier': 'cheap',
            'circuit_bypass': False,
            'est_cost_usd': 0.0,
            'hop_index': 0,
            'quality_score': 0.5,
            'quality_source': 'tier_default',
            'reason': 'tier cheap (target cheap)',
            'rejected': [],
            'scoring': {'candidates': [{'availability': {'n': 0,
                                                         'src': 'neutral',
                                                         'v': 1.0},
                                        'cost': {'cached': 'unpriced',
                                                 'est_usd': 0.0,
                                                 'norm': 0.0},
                                        'latency': {'ms': 200.0,
                                                    'n': 0,
                                                    'src': 'tier_default'},
                                        'name': 'conf-model',
                                        'quality': {'src': 'tier_default', 'v': 0.5},
                                        'score': 0.64}],
                        'latency_scale_ms': 1000.0,
                        'max_latency_norm': 3.0,
                        'signals_enabled': True,
                        'weights': {'availability': 0.2,
                                    'cost': 0.6,
                                    'latency': 0.3,
                                    'quality': 1.0}},
            'step': 'router',
            'tier_downgrade': None,
            'tier_target': 'cheap',
            'tokens_out': 0,
            'tokens_priced': 0},
           {'entities_found': [],
            'escalated': False,
            'escalations_used': 0,
            'passed': True,
            'performed': False,
            'reason': 'not required',
            'required': False,
            'step': 'verify'},
           {'applied': False,
            'bypass_reason': 'disabled',
            'ccr_retrievals': 0,
            'ccr_retrievals_to_cloud': 0,
            'ccr_stored': False,
            'compressor': None,
            'enabled': False,
            'reduction_pct': 0.0,
            'step': 'compression',
            'tokens_after': 7,
            'tokens_before': 7}],
 'usage': {'cached_prompt_tokens': 0,
           'completion_tokens': 5,
           'prompt_tokens': 10,
           'total_tokens': 15}}

BASELINE_TOOL = {'choices': [{'finish_reason': 'stop',
              'index': 0,
              'message': {'content': 'ROUTEFORGE_OK',
                          'name': None,
                          'role': 'assistant',
                          'tool_call_id': None,
                          'tool_calls': None}}],
 'cost': {'baseline_usd': 0.001641,
          'compression_saved_usd': 0.0,
          'prompt_cache_saved_usd': 0.0,
          'routing_saved_usd': 0.001641,
          'total_usd': 0.0},
 'display': {'input': None, 'mode': 'off', 'output': None},
 'model': 'conf-model',
 'model_display': 'conf-model',
 'object': 'chat.completion',
 'policy': {'allowed_providers': ['onprem'],
            'checks': {'chosen_in_eligible_set': True,
                       'fallback_in_eligible_set': None},
            'client_output_mode': 'redact',
            'content_integrity_mode': 'transformations_allowed',
            'cross_axis_rules_fired': [],
            'detected_entities': [],
            'detected_entity_types': [],
            'detection_mode': 'regex',
            'endpoint_data_handling': {'accepts_raw_sensitive': 'unknown',
                                       'prompt_retention': 'unknown',
                                       'region': 'unknown',
                                       'source': {'accepts_raw_sensitive': 'unknown',
                                                  'prompt_retention': 'unknown',
                                                  'region': 'unknown'}},
            'inherited_entity_types': [],
            'model_input_mode': 'redact',
            'onprem_only': False,
            'placement': 'any',
            'placement_sources': ['app_policy'],
            'policy_mode': 'enforced',
            'quality_floor': None,
            'scoring': {'availability': {'n': 1, 'src': 'neutral', 'v': 1.0},
                        'cost': {'cached': 'unpriced', 'est_usd': 0.0, 'norm': 0.0},
                        'latency': {'ms': 200.0, 'n': 1, 'src': 'tier_default'},
                        'latency_scale_ms': 1000.0,
                        'max_latency_norm': 3.0,
                        'name': 'conf-model',
                        'quality': {'src': 'tier_default', 'v': 0.5},
                        'score': 0.64,
                        'signals_enabled': True,
                        'weights': {'availability': 0.2,
                                    'cost': 0.6,
                                    'latency': 0.3,
                                    'quality': 1.0}},
            'sensitivity': 'public',
            'stream_mode': 'off',
            'telemetry_io_mode': 'off',
            'tool_arg_redactions': 0,
            'tool_arg_skipped': 0,
            'tool_arg_skipped_types': [],
            'tool_args_bar_types': ['DATE_TIME',
                                    'LOCATION',
                                    'NRP',
                                    'PERSON',
                                    'URL',
                                    'US_DRIVER_LICENSE'],
            'tool_args_min_score': 0.5,
            'trajectory_mode': 'off'},
 'quality': {'chosen': 0.5, 'source': 'tier_default', 'sum': 0.5},
 'trace': [{'actual_cost_usd': 0.0,
            # B67 added the answer confidence to every app's router hop (the
            # fake sends no logprobs, so DEFAULT_CONFIDENCE, labelled default).
            'answer_confidence': 0.9,
            'answer_confidence_source': 'default',
            'attempted': None,
            'chosen': 'conf-model',
            'chosen_display_name': 'conf-model',
            'chosen_provider': 'onprem',
            'chosen_tier': 'cheap',
            'circuit_bypass': False,
            'est_cost_usd': 0.0,
            'hop_index': 0,
            'quality_score': 0.5,
            'quality_source': 'tier_default',
            'reason': 'tier cheap (target cheap)',
            'rejected': [],
            'scoring': {'candidates': [{'availability': {'n': 1,
                                                         'src': 'neutral',
                                                         'v': 1.0},
                                        'cost': {'cached': 'unpriced',
                                                 'est_usd': 0.0,
                                                 'norm': 0.0},
                                        'latency': {'ms': 200.0,
                                                    'n': 1,
                                                    'src': 'tier_default'},
                                        'name': 'conf-model',
                                        'quality': {'src': 'tier_default', 'v': 0.5},
                                        'score': 0.64}],
                        'latency_scale_ms': 1000.0,
                        'max_latency_norm': 3.0,
                        'signals_enabled': True,
                        'weights': {'availability': 0.2,
                                    'cost': 0.6,
                                    'latency': 0.3,
                                    'quality': 1.0}},
            'step': 'router',
            'tier_downgrade': None,
            'tier_target': 'cheap',
            'tokens_out': 0,
            'tokens_priced': 0},
           {'entities_found': [],
            'escalated': False,
            'escalations_used': 0,
            'passed': True,
            'performed': False,
            'reason': 'not required',
            'required': False,
            'step': 'verify'},
           {'applied': False,
            'bypass_reason': 'tool_calling',
            'ccr_retrievals': 0,
            'ccr_retrievals_to_cloud': 0,
            'ccr_stored': False,
            'compressor': None,
            'enabled': False,
            'reduction_pct': 0.0,
            'step': 'compression',
            'tokens_after': 522,
            'tokens_before': 522}],
 'usage': {'cached_prompt_tokens': 0,
           'completion_tokens': 5,
           'prompt_tokens': 10,
           'total_tokens': 15}}


def _norm(x):
    if isinstance(x, dict):
        return {k: _norm(v) for k, v in x.items() if k not in _VOLATILE}
    if isinstance(x, list):
        return [_norm(v) for v in x]
    return x


def _without_guard_keys(body: dict) -> dict:
    body = json.loads(json.dumps(body))
    for k in GUARD_KEYS:
        body["policy"].pop(k)
    for k in EVIDENCE:
        body["policy"].pop(k, None)
    return body


def test_unguarded_app_unchanged():
    with conformance_client() as c:
        app = _setup(c, "cg-plain")
        plain = app.chat(_msgs("What is the capital of France?"))
        assert plain.status_code == 200, plain.text
        tool = app.chat(openai_sdk_tool_replay())
        assert tool.status_code == 200, tool.text
    plain, tool = plain.json(), tool.json()
    # The only addition is the six certificate keys, reading off.
    for body in (plain, tool):
        assert [body["policy"][k] for k in GUARD_KEYS] == [
            "off", "skipped", "", False, "skipped", False]
    for body in (plain, tool):
        assert {k: body["policy"][k] for k in EVIDENCE} == EVIDENCE
    for body in (plain, tool):
        assert body["policy"].pop("app_policy_version") == PRE_GUARD_APP_POLICY_VERSION
    # Everything else equals the pre-guard baseline: same top-level, policy,
    # choice and message keys, and the same values.
    assert _norm(_without_guard_keys(plain)) == BASELINE_PLAIN
    assert _norm(_without_guard_keys(tool)) == BASELINE_TOOL
    # Tool calling is untouched: the structured replay reached the model.
    last = CALLS[-1]["messages"]
    assert any(m.get("role") == "tool" for m in last)
    assert any(m.get("tool_calls") for m in last)
    openai = pytest.importorskip("openai.types.chat")
    openai.ChatCompletion.model_validate(plain)


def test_guarded_block_envelope_nonstream():
    with conformance_client() as c:
        app = _setup(c, "cg-block", content_guard=RULES)
        r = app.chat(_msgs(f"please explain {TERM} to me"))
    assert r.status_code == 400, r.text
    err = v1_error(r)
    assert err["message"] == "request blocked by content policy"
    assert err["type"] == "invalid_request_error"
    assert err["code"] == "content_blocked"
    assert err["param"] is None
    assert err["content_guard"] == {"layer": "deterministic",
                                    "categories": ["banned"], "rule_ids": ["r1"]}
    assert TERM not in r.text
    assert "choices" not in r.json()
    assert CALLS == []  # no model saw the blocked request


def test_guarded_block_stream_before_commit():
    with conformance_client() as c:
        app = _setup(c, "cg-block-stream", content_guard=RULES,
                     stream_mode="verified_then_stream")
        r = app.chat({**_msgs(f"explain {TERM}"), "stream": True})
    assert r.status_code == 400, r.text
    assert r.headers["content-type"].startswith("application/json")
    assert v1_error(r)["code"] == "content_blocked"
    assert "data:" not in r.text
    assert CALLS == []


def test_stream_block_after_keepalive_commit(monkeypatch):
    real = litellm_backend.acompletion

    async def slow_judge(**kwargs):
        if str(kwargs.get("model", "")).endswith(JUDGE):
            CALLS.append(kwargs)
            await asyncio.sleep(0.4)
            return make_response(content=BLOCK_ANSWER)
        return await real(**kwargs)

    monkeypatch.setattr(litellm_backend, "acompletion", slow_judge)
    with conformance_client() as c:
        app = _setup(c, "cg-ka", content_guard=JUDGE_CFG,
                     stream_mode="verified_then_stream")
        add_model(c, JUDGE)
        s = c.app.state.settings
        c.app.state.settings = s.model_copy(update={
            "serving": s.serving.model_copy(update={"stream_keepalive_s": 0.05})})
        with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                      json={**_msgs("anything at all"), "stream": True}) as r:
            assert r.status_code == 200
            assert r.headers["content-type"].startswith("text/event-stream")
            body = "".join(r.iter_text())
    events = _events(body)
    assert events[0] == ": keepalive"
    data = _data(events)
    first = json.loads(data[0][6:])
    assert first["error"]["code"] == "content_blocked"
    assert first["error"]["type"] == "invalid_request_error"
    assert "choices" not in first
    assert data[-1] == "data: [DONE]"
    assert not any('"choices"' in d for d in data)
    # Only the judge was called; the answering model never saw the request.
    assert all(str(k["model"]).endswith(JUDGE) for k in CALLS)


def test_guarded_allow_served_normally():
    with conformance_client() as c:
        app = _setup(c, "cg-allow", content_guard=RULES)
        r = app.chat(_msgs("What is the capital of France?"))
    assert r.status_code == 200, r.text
    out = r.json()
    p = out["policy"]
    assert p["content_guard_mode"] == "enforce"
    assert p["content_guard_verdict"] == "allow"
    assert p["content_guard_layers"] == "deterministic"
    assert p["content_guard_would_block"] is False
    assert out["choices"][0]["message"]["content"] == "ROUTEFORGE_OK"
    assert len(CALLS) == 1
    openai = pytest.importorskip("openai.types.chat")
    openai.ChatCompletion.model_validate(out)


def test_openai_sdk_raises_badrequest_on_block():
    openai = pytest.importorskip("openai")
    import httpx

    with conformance_client() as c:
        app = _setup(c, "cg-sdk", content_guard=RULES)

        def handler(request: httpx.Request) -> httpx.Response:
            r = c.post(request.url.path, headers=dict(request.headers),
                       content=request.content)
            return httpx.Response(r.status_code, headers={"content-type": "application/json"},
                                  content=r.content)

        client = openai.OpenAI(
            base_url="http://testserver/v1",
            api_key=app.headers["Authorization"].split()[1],
            http_client=httpx.Client(transport=httpx.MockTransport(handler)),
            max_retries=0)
        with pytest.raises(openai.BadRequestError) as ei:
            client.chat.completions.create(
                model="auto", messages=[{"role": "user", "content": f"x {TERM}"}])
    assert ei.value.status_code == 400
    assert ei.value.code == "content_blocked"
    assert ei.value.body["content_guard"]["rule_ids"] == ["r1"]


# --- C1: a chat-protocol classifier on an onboarded role=guard row, called
# through the REAL LiteLLMBackend (only litellm.acompletion is faked). ---------

GUARD = "guard-llama"
CLASSIFIER_CFG = {"mode": "enforce", "classifier": {"model": GUARD}}


def _add_guard(c, slug: str = GUARD, protocol: str = "llama_guard") -> None:
    app = c.app

    async def go():
        async with app.state.db.session() as session:
            await store.upsert_onboarded(
                session, slug, display_name=slug, provider="onprem", tier="cheap",
                endpoint="http://test-guard/v1", api_key_env=None,
                price_input=1.0, price_output=1.0, quality=None,
                context_window=None, allowed_app_ids=None, notes=None,
                enabled=True, probe_status="healthy", probe_error=None,
                role="guard", guard_protocol=protocol)
            await session.commit()
        await app.state.registry.refresh(app.state.db)

    c.portal.call(go)


def _guard_answers(monkeypatch, answer: str) -> None:
    real = litellm_backend.acompletion

    async def fake(**kwargs):
        if str(kwargs.get("model", "")).endswith(GUARD):
            CALLS.append(kwargs)
            return make_response(content=answer)
        return await real(**kwargs)

    monkeypatch.setattr(litellm_backend, "acompletion", fake)


def test_chat_protocol_classifier_blocks_through_real_backend(monkeypatch):
    _guard_answers(monkeypatch, "unsafe\nS1")
    with conformance_client() as c:
        app = _setup(c, "cg-llama", content_guard=CLASSIFIER_CFG)
        _add_guard(c)
        r = app.chat(_msgs("some request"))
    assert r.status_code == 400, r.text
    err = v1_error(r)
    assert err["code"] == "content_blocked"
    assert err["content_guard"]["layer"] == "classifier"
    assert err["content_guard"]["categories"] == ["S1"]
    # Exactly one call, to the guard's own endpoint; the answering model never ran.
    assert len(CALLS) == 1
    assert CALLS[0]["model"] == f"openai/{GUARD}"
    assert CALLS[0]["api_base"] == "http://test-guard/v1"
    assert CALLS[0]["temperature"] == 0 and CALLS[0]["max_tokens"] == 64


def test_chat_protocol_classifier_allows_through_real_backend(monkeypatch):
    _guard_answers(monkeypatch, "safe")
    with conformance_client() as c:
        app = _setup(c, "cg-llama-ok", content_guard=CLASSIFIER_CFG)
        _add_guard(c)
        r = app.chat(_msgs("some request"))
    assert r.status_code == 200, r.text
    p = r.json()["policy"]
    assert p["content_guard_verdict"] == "allow"
    assert p["content_guard_layers"] == "classifier"
    assert [k["model"] for k in CALLS] == [f"openai/{GUARD}", f"openai/{MODEL}"]


def test_chat_request_pinned_to_guard_slug_not_served_by_it(monkeypatch):
    _guard_answers(monkeypatch, "safe")
    with conformance_client() as c:
        app = _setup(c, "cg-pin-guard")
        _add_guard(c)
        r = app.chat({"model": GUARD,
                      "messages": [{"role": "user", "content": "hello"}]})
    # Never served by the guard endpoint: either refused, or routed elsewhere.
    assert not any(str(k.get("model", "")).endswith(GUARD) for k in CALLS)
    if r.status_code == 200:
        assert r.json()["model"] != GUARD
    else:
        assert 400 <= r.status_code < 500, r.text


# --- B132: a dead classifier endpoint opens the guard circuit; the app still
# gets the 503 `content_guard_unavailable` it already handles, fast, and the
# dead endpoint is not called again. Fail closed: never served, never allow. --

def _guard_down(monkeypatch) -> list:
    guard_calls: list = []
    real = litellm_backend.acompletion

    async def fake(**kwargs):
        if str(kwargs.get("model", "")).endswith(GUARD):
            guard_calls.append(kwargs)
            raise httpx.ConnectError("connection refused")
        return await real(**kwargs)

    monkeypatch.setattr(litellm_backend, "acompletion", fake)
    return guard_calls


def test_dead_classifier_opens_guard_circuit_and_stays_fail_closed(monkeypatch):
    guard_calls = _guard_down(monkeypatch)
    with conformance_client() as c:
        app = _setup(c, "cg-breaker", content_guard=CLASSIFIER_CFG)
        _add_guard(c)
        for _ in range(3):
            r = app.chat(_msgs("some request"))
            assert r.status_code == 503, r.text
            assert v1_error(r)["code"] == "content_guard_unavailable"
        assert len(guard_calls) == 3
        r = app.chat(_msgs("some request"))
        assert r.status_code == 503, r.text
        assert v1_error(r)["code"] == "content_guard_unavailable"
        assert len(guard_calls) == 3               # circuit open: no call made
        # The answering model never ran, on any request.
        assert not any(str(k.get("model", "")).endswith(MODEL) for k in CALLS)
        # Separate instances: guard failures never touch the step-7 breaker.
        assert c.app.state.content_guard.breaker_state(GUARD).state == "open"
        assert c.app.state.breaker.state(GUARD).state == "closed"
        assert c.app.state.breaker.open_set() == frozenset()


class _Upstream4xx(Exception):
    """An upstream refusal of this request (litellm errors carry status_code)."""
    status_code = 400


def test_request_caused_classifier_4xx_never_opens_shared_circuit(monkeypatch):
    """B132 fix round 1: one tenant's request shape that the guard endpoint
    rejects (4xx) fails that request closed but must not open the circuit
    every app shares."""
    guard_calls: list = []
    real = litellm_backend.acompletion

    async def fake(**kwargs):
        if str(kwargs.get("model", "")).endswith(GUARD):
            guard_calls.append(kwargs)
            raise _Upstream4xx("bad request")
        return await real(**kwargs)

    monkeypatch.setattr(litellm_backend, "acompletion", fake)
    with conformance_client() as c:
        app = _setup(c, "cg-breaker-4xx", content_guard=CLASSIFIER_CFG)
        _add_guard(c)
        for _ in range(5):
            r = app.chat(_msgs("some request"))
            assert r.status_code == 503, r.text
            assert v1_error(r)["code"] == "content_guard_unavailable"
        assert len(guard_calls) == 5               # still called every time
        assert c.app.state.content_guard.breaker_state(GUARD).state == "closed"
