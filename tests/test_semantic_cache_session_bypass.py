"""B142: a request carrying a CLIENT-supplied session never touches the
semantic cache (lookup or store). Pipeline-level, like
test_semantic_cache_pipeline.py; the pipeline only ever receives the client
header value (routes.py passes `client_session_id`, never the derived id)."""
from __future__ import annotations

import asyncio

from app.models import ChatRequest, Message
from tests._litellm_fake import _DeterministicLiteLLM, make_test_registry
from tests.test_semantic_cache_pipeline import (
    _base_settings, _cache_trace_records, _pipeline)
from tests.test_traffic_honesty import RecordingBackend


def _setup():
    settings = _base_settings()
    registry = make_test_registry(settings)
    rec = RecordingBackend(_DeterministicLiteLLM(settings))
    pipe, cache = _pipeline(rec, settings, registry)
    req = ChatRequest(messages=[Message(role="user", content="What is the capital of France?")])
    return rec, pipe, cache, req


def test_session_request_is_not_served_from_cache_and_does_not_store():
    rec, pipe, cache, req = _setup()
    asyncio.run(pipe.run("r0", "acme", req))          # primes a would-hit entry
    assert cache.size == 1
    out = asyncio.run(pipe.run("r1", "acme", req, session_id="s1"))
    assert len(rec.models_called) == 2                # went to the backend
    assert cache.size == 1                            # and stored nothing
    recs = _cache_trace_records(out)
    assert recs[0]["bypass_reason"] == "client_session"
    assert recs[0]["hit"] is False


def test_same_request_without_session_still_hits():
    rec, pipe, cache, req = _setup()
    asyncio.run(pipe.run("r0", "acme", req))
    out = asyncio.run(pipe.run("r1", "acme", req))
    assert len(rec.models_called) == 1
    assert _cache_trace_records(out)[0]["hit"] is True


def test_high_risk_takes_precedence_over_client_session():
    rec, pipe, cache, _ = _setup()
    req = ChatRequest(messages=[Message(
        role="user", content="My SSN is 123-45-6789, please file it")])
    out = asyncio.run(pipe.run("r1", "acme", req, session_id="s1"))
    recs = _cache_trace_records(out)
    assert recs[0]["bypass_reason"] == "high_risk"
    assert recs[0]["bypass_reason"] != "client_session"


# --- B81: reasoning effort keys the cache, end to end through the pipeline ---

def _ask(effort=None):
    extra = {} if effort is None else {"reasoning_effort": effort}
    return ChatRequest(messages=[Message(role="user", content="What is the capital of France?")],
                       **extra)


def test_same_prompt_at_a_different_effort_is_not_served_from_cache():
    rec, pipe, cache, _ = _setup()
    asyncio.run(pipe.run("r0", "acme", _ask("low")))
    out = asyncio.run(pipe.run("r1", "acme", _ask("high")))
    assert len(rec.models_called) == 2
    assert _cache_trace_records(out)[0]["hit"] is False


def test_same_prompt_at_the_same_effort_hits():
    rec, pipe, cache, _ = _setup()
    asyncio.run(pipe.run("r0", "acme", _ask("high")))
    out = asyncio.run(pipe.run("r1", "acme", _ask("high")))
    assert len(rec.models_called) == 1
    assert _cache_trace_records(out)[0]["hit"] is True


def test_absent_and_none_do_not_share_cache_entries():
    rec, pipe, cache, _ = _setup()
    asyncio.run(pipe.run("r0", "acme", _ask()))
    out = asyncio.run(pipe.run("r1", "acme", _ask("none")))
    assert len(rec.models_called) == 2
    assert _cache_trace_records(out)[0]["hit"] is False
    assert cache.size == 2
