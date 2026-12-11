"""Content guard output check and streaming (B130, plan Task 5; spec §6).

An app that opted into the output check (`_output_guard_cfg`: guard mode not
`off` AND `check_output: true`) is floored to `verified_then_stream`: neither
`stream_unverified` nor `incremental_verify` can hold a verdict on a complete
answer, so `run_stream` raises `StreamFallback` before any token -- and before
a live tool turn could stream. A blocked answer then goes out as one empty
delta and `finish_reason: "content_filter"`, with no answer text in any frame,
also when the keepalive already committed the 200.

Isolation (the top review focus): an app that did NOT opt in keeps streaming
live exactly as before.
"""
from __future__ import annotations

import asyncio
import json

import pytest

from app.apps.policy import AppPolicyView
from app.gateway.backends import litellm_backend
from app.models import ChatRequest, Message
from app.pipeline import StreamFallback
from tests._litellm_fake import make_response
from tests.guard.test_pipeline_output_guard import (
    _BENIGN, _RULE_VALUE, _classifier, _pipeline, _rules,
)

_TOOLS = [{"type": "function", "function": {
    "name": "get_weather", "description": "Get the weather for a city",
    "parameters": {"type": "object", "properties": {"city": {"type": "string"}},
                   "required": ["city"]}}}]
_BAD_TEXT = f"Here you go: {_RULE_VALUE} explained in full detail for you."
_OK_DELTAS = ["Paris ", "is the ", "capital."]
_REASON = "content_guard check_output"


# --- pipeline: the floor ----------------------------------------------------------

def _run_stream(pipe, app_policy, req=None):
    req = req or ChatRequest(messages=[Message(role="user", content=_BENIGN)])

    async def go():
        deltas, get_meta = await pipe.run_stream("req-1", "acme", req,
                                                 app_policy=app_policy)
        out = [d async for d in deltas]
        return out, get_meta()
    return asyncio.run(go())


@pytest.mark.parametrize("stream_mode", ["stream_unverified", "incremental_verify"])
@pytest.mark.parametrize("guard", [_rules(), _classifier(), _rules("monitor")],
                         ids=["rules_enforce", "classifier_enforce", "rules_monitor"])
def test_opted_in_app_falls_back_before_any_backend_call(stream_mode, guard):
    pipe, backend, cg = _pipeline()
    with pytest.raises(StreamFallback) as ei:
        _run_stream(pipe, AppPolicyView(stream_mode=stream_mode, content_guard=guard))
    assert _REASON in str(ei.value)
    # Raised eagerly: no model call, and the input guard did not run here
    # (run() runs it once on the fallback path).
    assert backend.generate_calls == 0
    assert cg.output_calls == 0


def test_opted_in_live_tool_turn_falls_back():
    """The live tool-turn conditions (stream_unverified + client_output raw,
    no residency/verification floor) would stream the turn live; the output
    floor comes first."""
    pipe, backend, _ = _pipeline()
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)], tools=_TOOLS)
    with pytest.raises(StreamFallback) as ei:
        _run_stream(pipe, AppPolicyView(stream_mode="stream_unverified",
                                        policy_mode="passthrough",
                                        content_guard=_rules()), req)
    assert _REASON in str(ei.value)
    assert backend.generate_calls == 0


def test_live_tool_turn_without_output_check_still_streams_live():
    """Same live tool turn, input-only guard: no output floor."""
    pipe, backend, cg = _pipeline()
    req = ChatRequest(messages=[Message(role="user", content=_BENIGN)], tools=_TOOLS)
    out, meta = _run_stream(pipe, AppPolicyView(
        stream_mode="stream_unverified", policy_mode="passthrough",
        content_guard=_rules(check_output=None)), req)
    assert backend.generate_calls == 1
    assert cg.output_calls == 0
    assert meta["policy"]["content_guard_output_verdict"] == "skipped"


_NOT_OPTED = [
    None,
    _rules(check_output=None),
    _rules(check_output=False),
    _rules(mode="off", check_output=True),
]


@pytest.mark.parametrize("stream_mode", ["stream_unverified", "incremental_verify"])
@pytest.mark.parametrize("guard", _NOT_OPTED,
                         ids=["no_guard", "check_output_absent", "check_output_false",
                              "mode_off"])
def test_isolation_non_opted_app_streams_live(stream_mode, guard):
    pipe, backend, cg = _pipeline()
    out, meta = _run_stream(pipe, AppPolicyView(stream_mode=stream_mode,
                                                content_guard=guard))
    assert backend.generate_calls == 1
    assert "".join(d for d in out if isinstance(d, str))
    assert cg.output_calls == 0
    assert meta["policy"]["content_guard_output_verdict"] == "skipped"
    assert meta["policy"]["content_guard_output_would_block"] is False
    assert not any(r.get("step") == "content_guard_output" for r in meta["trace"])


# --- HTTP boundary: the fallback stream of a blocked answer ---------------------------

def _backend(monkeypatch, *, text: str, delay_s: float = 0.0) -> list[dict]:
    """A litellm fake answering `text` buffered, or `_OK_DELTAS` when asked
    to stream (a live stream, which an opted-in app must never get)."""
    from tests._litellm_fake import _FakeStreamChunk
    calls: list[dict] = []

    async def _call(**kwargs):
        calls.append(kwargs)
        if delay_s:
            await asyncio.sleep(delay_s)
        if kwargs.get("stream"):
            async def gen():
                for d in _OK_DELTAS:
                    yield _FakeStreamChunk(content=d)
                yield _FakeStreamChunk(empty_choices=True,
                                       usage={"prompt_tokens": 5, "completion_tokens": 3})
            return gen()
        return make_response(content=text)
    monkeypatch.setattr(litellm_backend, "acompletion", _call)
    return calls


def _make_app(client, app_id: str, *, stream_mode: str, guard: dict | None) -> str:
    from tests.test_admin_api import _login
    _login(client)
    r = client.post("/admin/applications", json={"id": app_id, "name": app_id})
    assert r.status_code == 200, r.text
    policy: dict = {"stream_mode": stream_mode}
    if guard is not None:
        policy["content_guard"] = guard
    pr = client.put(f"/admin/applications/{app_id}/policy", json=policy)
    assert pr.status_code == 200, pr.text
    return r.json()["token"]


def _post_stream(client, token: str):
    return client.post("/v1/chat/completions",
                       headers={"Authorization": f"Bearer {token}"},
                       json={"model": "auto", "stream": True,
                             "messages": [{"role": "user", "content": _BENIGN}]})


def _frames(text: str) -> list:
    """SSE data frames, keepalive comments dropped."""
    out: list = []
    for block in text.strip("\n").split("\n\n"):
        block = block.strip()
        if not block or block.startswith(":"):
            continue
        assert block.startswith("data: "), block
        payload = block[len("data: "):]
        out.append("[DONE]" if payload == "[DONE]" else json.loads(payload))
    return out


def _assert_blocked_stream(r) -> None:
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/event-stream")
    assert _RULE_VALUE not in r.text
    assert "explained in full detail" not in r.text
    frames = _frames(r.text)
    assert frames[-1] == "[DONE]"
    data = frames[:-1]
    assert not any("error" in f for f in data)
    content = "".join(f["choices"][0]["delta"].get("content") or ""
                      for f in data if f.get("choices"))
    assert content == ""
    assert not any(f["choices"][0]["delta"].get("tool_calls")
                   for f in data if f.get("choices"))
    finishes = [f["choices"][0]["finish_reason"] for f in data
                if f.get("choices") and f["choices"][0].get("finish_reason")]
    assert finishes == ["content_filter"]
    assert data[-1]["choices"][0]["finish_reason"] == "content_filter"


@pytest.mark.parametrize("stream_mode",
                         ["stream_unverified", "incremental_verify", "verified_then_stream"])
def test_blocked_answer_streams_clean_content_filter(client, monkeypatch, stream_mode):
    calls = _backend(monkeypatch, text=_BAD_TEXT)
    token = _make_app(client, f"sog-{stream_mode[:8]}", stream_mode=stream_mode,
                      guard=_rules())
    r = _post_stream(client, token)
    _assert_blocked_stream(r)
    # Served by the buffered run(): the backend was never asked to stream.
    assert calls and not any(c.get("stream") for c in calls)


def test_blocked_answer_after_keepalive_commit_is_clean(client, monkeypatch):
    """The answer outlasts one keepalive interval, so the 200 SSE is committed
    with keepalive comments before the blocked answer arrives."""
    s = client.app.state.settings
    client.app.state.settings = s.model_copy(update={
        "serving": s.serving.model_copy(update={"stream_keepalive_s": 0.05})})
    calls = _backend(monkeypatch, text=_BAD_TEXT, delay_s=0.3)
    token = _make_app(client, "sog-keepalive", stream_mode="incremental_verify",
                      guard=_rules())
    r = _post_stream(client, token)
    assert r.text.lstrip().startswith(":"), "expected a keepalive-committed stream"
    _assert_blocked_stream(r)
    assert calls and not any(c.get("stream") for c in calls)


def test_allowed_answer_on_fallback_streams_the_answer(client, monkeypatch):
    _backend(monkeypatch, text="Paris is the capital of France.")
    token = _make_app(client, "sog-allow", stream_mode="incremental_verify",
                      guard=_rules())
    r = _post_stream(client, token)
    assert r.status_code == 200, r.text
    frames = _frames(r.text)
    content = "".join(f["choices"][0]["delta"].get("content") or ""
                      for f in frames[:-1] if f.get("choices"))
    assert content == "Paris is the capital of France."
    assert frames[-2]["choices"][0]["finish_reason"] == "stop"


@pytest.mark.parametrize("stream_mode", ["stream_unverified", "incremental_verify"])
def test_isolation_input_only_guard_streams_live_over_http(client, monkeypatch,
                                                            stream_mode):
    calls = _backend(monkeypatch, text="unused")
    token = _make_app(client, f"sog-iso-{stream_mode[:8]}", stream_mode=stream_mode,
                      guard=_rules(check_output=None))
    r = _post_stream(client, token)
    assert r.status_code == 200, r.text
    frames = _frames(r.text)
    content = "".join(f["choices"][0]["delta"].get("content") or ""
                      for f in frames[:-1] if f.get("choices"))
    assert content == "".join(_OK_DELTAS)
    assert len(calls) == 1 and calls[0].get("stream") is True
