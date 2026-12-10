"""Content guard at the HTTP boundary (consumer contract): an unguarded app is
byte-for-byte unaffected apart from the four new certificate keys, and a
guarded app gets the wire shapes OpenAI clients already know how to handle --
a 400 `invalid_request_error` for a block, an SSE error frame (first data
frame, no content delta before it) when the stream was already committed by a
keepalive. What reached the model is asserted on the recording backend."""
from __future__ import annotations

import asyncio
import json

import pytest

from tests._litellm_fake import CALLS, make_response
from tests.conftest import v1_error
from tests.onboarding.clients import openai_sdk_tool_replay
from tests.onboarding.harness import (
    add_model, conformance_client, disable_seeded_models, install_dual_fake, onboard,
)
from app.gateway.backends import litellm_backend

MODEL = "conf-model"
JUDGE = "guard-judge"
TERM = "forbidden-term-xyz"
GUARD_KEYS = ("content_guard_mode", "content_guard_verdict",
              "content_guard_layers", "content_guard_would_block")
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


def test_unguarded_app_unchanged():
    with conformance_client() as c:
        app = _setup(c, "cg-plain")
        body = app.chat(_msgs("What is the capital of France?"))
        assert body.status_code == 200, body.text
        out = body.json()
        # Tool calling is untouched: the structured replay reaches the model.
        tool = app.chat(openai_sdk_tool_replay())
        assert tool.status_code == 200, tool.text
    policy = out["policy"]
    assert [policy[k] for k in GUARD_KEYS] == ["off", "skipped", "", False]
    assert out["choices"][0]["message"]["content"] == "ROUTEFORGE_OK"
    last = CALLS[-1]["messages"]
    assert any(m.get("role") == "tool" for m in last)
    assert any(m.get("tool_calls") for m in last)
    # Baseline: a second identical call has the same shape modulo ids/timings.
    with conformance_client() as c:
        app = _setup(c, "cg-plain2")
        again = app.chat(_msgs("What is the capital of France?")).json()
    assert set(again) == set(out)
    assert set(again["policy"]) == set(policy)
    assert set(again["choices"][0]) == set(out["choices"][0])
    openai = pytest.importorskip("openai.types.chat")
    openai.ChatCompletion.model_validate(out)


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
