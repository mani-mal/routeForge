"""B147: a real-token stream whose prompt was SENT to the provider but never
answered (no chunk arrived) is metered -- as an estimate.

B146 started the stream estimate on the provider's first chunk, so a backend
that timed out (or reset) after the request went out wrote `cost_usd = 0`.
Now the gateway seeds the estimate -- the post-compression prompt the router
priced, at the registry price, `cost_estimated: True`, zero completion -- the
moment the backend request is dispatched, and CLEARS it only when the failure
proves the provider never took the prompt:

    failure before any chunk                     prompt estimate
    -------------------------------------------  ---------------
    connect error (ConnectError, ConnectTimeout,  cleared  (never sent)
      PoolTimeout, DNS, refused) in the chain
    bare connection error, original class lost   kept     (not proven)
    local error raised before sending            cleared
    429 / other 4xx / context overflow           cleared  (provider refused)
    read timeout                                 kept     (sent; budget-safe)
    reset / RemoteProtocolError after send       kept
    5xx                                          kept
    unclassified (`other`)                       kept

Consumer-contract style: requests go through `POST /v1/chat/completions` on a
real `create_app()`; assertions read the durable usage rows and the budget sum.
"""
from __future__ import annotations

import json

import httpx
import pytest

from tests.test_budget_paid_then_refused import (
    QUESTION, _client, _day_spend, _spy_routing_tokens, _usage)

MODES = ["stream_unverified", "incremental_verify"]


class _HTTPStatusFailure(Exception):
    """What a litellm/openai status error looks like to the classifier."""

    def __init__(self, status: int) -> None:
        super().__init__(f"upstream returned {status}")
        self.status_code = status


def _fake(monkeypatch, stream_exc: BaseException, buffered=None):
    """Every streamed call fails with `stream_exc` before any chunk; a
    buffered (fallback) call returns `buffered` or fails the same way."""
    from app.gateway.backends import litellm_backend
    from tests._litellm_fake import make_response

    async def fake(model, call):
        if not call.get("stream") and buffered is not None:
            return make_response(content=buffered)
        raise stream_exc
    monkeypatch.setattr(litellm_backend, "_acompletion", fake)


def _run(c, app_id: str, mode: str):
    from tests.onboarding.harness import onboard
    app = onboard(c, app_id, stream_mode=mode)
    with c.stream("POST", "/v1/chat/completions", headers=app.headers,
                  json={**QUESTION, "stream": True}) as r:
        body = "".join(r.iter_text())
    rows = [u for u in _usage(c) if u.application_id == app_id]
    return body, rows, _day_spend(c, app_id)


def _prompt_cost(c, model: str, prompt_tokens: int) -> float:
    from app.routing.pricing import price_call
    return price_call(c.app.state.registry.price_for(model),
                      prompt_tokens=prompt_tokens, completion_tokens=0)


# ---- kept: the prompt went out -------------------------------------------------

@pytest.mark.parametrize("mode", MODES)
def test_read_timeout_before_any_chunk_meters_the_prompt_estimate_b147(
        monkeypatch, mode):
    _fake(monkeypatch, httpx.ReadTimeout("read timed out"))
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        _, rows, spent = _run(c, f"b147-timeout-{mode}", mode)
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        cost = _prompt_cost(c, u.model, seen[0])
    assert u.status == "error"
    assert u.cost_estimated is True
    assert (u.prompt_tokens, u.completion_tokens) == (seen[0], 0)
    assert u.cost_usd == pytest.approx(cost) and cost > 0
    assert spent == pytest.approx(cost)


@pytest.mark.parametrize("exc", [
    httpx.RemoteProtocolError("peer closed connection"),
    ConnectionResetError("connection reset by peer"),
    _HTTPStatusFailure(502),
], ids=["remote_protocol", "reset", "http_5xx"])
def test_failures_after_send_keep_the_estimate_b147(monkeypatch, exc):
    _fake(monkeypatch, exc)
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        _, rows, spent = _run(c, f"b147-kept-{type(exc).__name__}",
                              "incremental_verify")
        assert len(rows) == 1
        u = rows[0]
        cost = _prompt_cost(c, u.model, seen[0])
    assert (u.status, u.cost_estimated) == ("error", True)
    assert u.cost_usd == pytest.approx(cost) and cost > 0
    assert spent == pytest.approx(cost)


# ---- cleared: the provider never took the prompt -------------------------------

@pytest.mark.parametrize("mode", MODES)
@pytest.mark.parametrize("exc", [
    httpx.ConnectError("connection refused"),
    httpx.ConnectTimeout("connect timed out"),
    _HTTPStatusFailure(429),
    _HTTPStatusFailure(401),
], ids=["connect", "connect_timeout", "http_429", "http_4xx"])
def test_never_sent_or_refused_meters_nothing_b147(monkeypatch, mode, exc):
    _fake(monkeypatch, exc)
    with _client() as c:
        _, rows, spent = _run(c, f"b147-clear-{mode}-{type(exc).__name__}", mode)
    assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
    u = rows[0]
    assert u.status in ("error", "rejected")
    assert u.cost_usd == 0.0
    assert not u.cost_estimated
    assert spent == 0.0


# ---- stream_unverified fallback: one row, each call metered once ---------------

def test_timeout_then_buffered_fallback_meters_both_calls_once_b147(monkeypatch):
    """The live stream's prompt went out and timed out; the buffered fallback
    answered. One `ok` row: the fallback's exact cost PLUS the stream's prompt
    estimate, flagged estimated."""
    from app.routing.pricing import price_call
    _fake(monkeypatch, httpx.ReadTimeout("read timed out"),
          buffered="buffered answer")
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        body, rows, spent = _run(c, "b147-fallback", "stream_unverified")
        assert len(rows) == 1, [(u.status, u.cost_usd) for u in rows]
        u = rows[0]
        est = _prompt_cost(c, u.model, seen[0])
        buffered = price_call(c.app.state.registry.price_for(u.model),
                              prompt_tokens=u.prompt_tokens,
                              completion_tokens=u.completion_tokens)
    assert "buffered answer" in body
    assert (u.status, u.cost_estimated) == ("ok", True)
    assert u.cost_usd == pytest.approx(buffered + est) and est > 0
    assert spent == pytest.approx(u.cost_usd)


def test_connect_error_then_buffered_fallback_meters_only_the_fallback_b147(
        monkeypatch):
    from app.routing.pricing import price_call
    _fake(monkeypatch, httpx.ConnectError("connection refused"),
          buffered="buffered answer")
    with _client() as c:
        body, rows, spent = _run(c, "b147-fallback-connect", "stream_unverified")
        assert len(rows) == 1
        u = rows[0]
        buffered = price_call(c.app.state.registry.price_for(u.model),
                              prompt_tokens=u.prompt_tokens,
                              completion_tokens=u.completion_tokens)
    assert "buffered answer" in body
    assert u.status == "ok" and not u.cost_estimated
    assert u.cost_usd == pytest.approx(buffered)
    assert spent == pytest.approx(buffered)


# ---- fix round 1: a bare connection error does not prove "never sent" ----------

def _litellm_connection_error(cause: BaseException | None = None):
    import litellm
    exc = litellm.APIConnectionError(message="connection error",
                                     llm_provider="openai", model="m")
    if cause is not None:
        exc.__cause__ = cause
    return exc


def test_bare_api_connection_error_keeps_the_estimate_b147(monkeypatch):
    """A litellm `APIConnectionError` whose original class is lost says
    nothing about whether the prompt went out: keep it (budget-safe)."""
    _fake(monkeypatch, _litellm_connection_error())
    with _client() as c:
        seen = _spy_routing_tokens(monkeypatch, c)
        _, rows, spent = _run(c, "b147-bare-apiconn", "incremental_verify")
        assert len(rows) == 1
        u = rows[0]
        cost = _prompt_cost(c, u.model, seen[0])
    assert (u.status, u.cost_estimated) == ("error", True)
    assert u.cost_usd == pytest.approx(cost) and cost > 0
    assert spent == pytest.approx(cost)


def test_api_connection_error_caused_by_connect_error_clears_b147(monkeypatch):
    _fake(monkeypatch, _litellm_connection_error(httpx.ConnectError("refused")))
    with _client() as c:
        _, rows, spent = _run(c, "b147-apiconn-connect", "incremental_verify")
    assert len(rows) == 1
    u = rows[0]
    assert u.cost_usd == 0.0 and not u.cost_estimated
    assert spent == 0.0


# ---- the rule itself -----------------------------------------------------------

@pytest.mark.parametrize("exc,sent", [
    (httpx.ConnectError("x"), False),
    (httpx.ConnectTimeout("x"), False),
    (httpx.PoolTimeout("x"), False),
    (ConnectionRefusedError("x"), False),
    (TypeError("x"), False),
    (_HTTPStatusFailure(429), False),
    (_HTTPStatusFailure(400), False),
    (httpx.ReadTimeout("x"), True),
    (TimeoutError("x"), True),
    (httpx.RemoteProtocolError("x"), True),
    (httpx.ReadError("x"), True),
    (ConnectionResetError("x"), True),
    (BrokenPipeError("x"), True),
    (json.JSONDecodeError("x", "doc", 0), True),
    (_HTTPStatusFailure(500), True),
    (RuntimeError("x"), True),
    (ConnectionError("x"), True),           # generic: not proven unsent
    (_litellm_connection_error(), True),
    (_litellm_connection_error(httpx.ConnectError("x")), False),
    (_litellm_connection_error(httpx.ConnectTimeout("x")), False),
    (_litellm_connection_error(__import__("socket").gaierror("x")), False),
])
def test_prompt_may_have_been_billed_table_b147(exc, sent):
    from app.gateway.gateway import prompt_may_have_been_billed
    assert prompt_may_have_been_billed(exc) is sent
