"""B82 security review: the content guard's share of a capped credential.

1. The reserved guard bound follows the real call shape: per layer, the
   chunks the text bound implies (capped at `content_guard_max_chunks`) x
   (chunk tokens incl. overlap + the layer's fixed template -- the judge's
   policy included -- + the output check's context tail) at the input price,
   plus 64 output tokens per chunk at the output price.
2. A guard call dispatched and then timed out, cancelled, or failed after it
   may have been billed is unmetered: settlement keeps the whole guard part
   of the reservation, on every branch.
"""
from __future__ import annotations

import asyncio
import math

import httpx
import pytest

from app.api import routes
from app.apps.credential_cap import settled_cost
from app.policy.guard import guard as guard_mod
from app.policy.guard.guard import ContentGuard
from tests.onboarding.harness import add_model, conformance_client, onboard
from tests.test_credential_cap_http import _guard_rows, _policy_view, _priced, _Req


def _body(prompt_tokens: int, text: str | None = None, **extra):
    from app.models import ChatRequest
    content = text if text is not None else "x" * (4 * prompt_tokens)
    return ChatRequest(model="auto", messages=[{"role": "user", "content": content}],
                       **extra)


def _bound(c, app_id, guard, prompt, output, *, body=None):
    r = c.put(f"/admin/applications/{app_id}/policy",
              json={"content_guard": {"mode": "enforce", **guard}})
    assert r.status_code == 200, r.text
    view = c.portal.call(lambda: _policy_view(c, app_id))
    return routes._credential_guard_worst_case(
        _Req(c.app), view, body or _body(prompt), output, fallback_price=99.0)


_JUDGE = {"judge": {"model": "judge-m", "policy": "No weapons."}}


def test_one_chunk_judge_covers_the_prompt_the_policy_and_its_output():
    with conformance_client() as c:
        onboard(c, "g1", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)                          # judge-m: 3.0 in / 5.0 out
        short = _bound(c, "g1", _JUDGE, 100, 50)
        long_policy = _bound(c, "g1", {"judge": {"model": "judge-m",
                                                 "policy": "No weapons. " * 200}}, 100, 50)
    assert short >= (100 * 3.0 + 64 * 5.0) / 1e6
    assert long_policy > short + 400 * 3.0 / 1e6      # the policy text is billed


def test_a_long_prompt_is_chunked_and_capped_at_max_chunks():
    with conformance_client() as c:
        onboard(c, "g2", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)
        sv = c.app.state.settings.serving
        max_chars, max_chunks = int(sv.content_guard_max_scan_chars), int(sv.content_guard_max_chunks)
        p = 20_000                                  # ~80 000 chars
        six = _bound(c, "g2", _JUDGE, p, 10)
        huge = _bound(c, "g2", _JUDGE, 10 * p, 10)
        huger = _bound(c, "g2", _JUDGE, 100 * p, 10)
    step = max_chars - min(512, max_chars // 2)
    chunks = 1 + math.ceil((4 * p - max_chars) / step)
    assert chunks < max_chunks
    # every scanned character is billed once per chunk it is in (overlap
    # included), plus 64 output tokens per chunk
    assert six >= ((4 * p) // 4 * 3.0 + chunks * 64 * 5.0) / 1e6
    assert huge == pytest.approx(huger)             # capped at max_chunks
    assert huge >= max_chunks * (max_chars // 4) * 3.0 / 1e6


def test_the_output_classifier_adds_its_chunks_and_context_tail():
    with conformance_client() as c:
        onboard(c, "g3", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)                              # lg: 4.0 in / 6.0 out
        tail = 100                                  # the 400-char user turn, // 4
        inp = _bound(c, "g3", {"classifier": {"model": "lg"}}, 100, 400)
        both = _bound(c, "g3", {"classifier": {"model": "lg"}, "check_output": True},
                      100, 400)
    assert both - inp >= ((400 + tail) * 4.0 + 64 * 6.0) / 1e6


def test_an_unguarded_app_adds_nothing():
    with conformance_client() as c:
        onboard(c, "g4")
        _priced(c)
        view = c.portal.call(lambda: _policy_view(c, "g4"))
        assert routes._credential_guard_worst_case(
            _Req(c.app), view, _body(1000), 1000, fallback_price=99.0) == 0.0


# --- a guard call with unknown cost ---------------------------------------------------

def _rows(*rows):
    return list(rows)


@pytest.mark.parametrize("rows,kw,expected", [
    # no usage row, nothing dispatched to a model: the guard part only
    ([], {"dispatched": False}, 0.2),
    # refused before any model call (guard unavailable), guard metered 0.01
    ([("rejected", "content_guard_unavailable", 0.01, 0, 0.0, 0.01)], {}, 0.2),
    # served: model 0.04 + guard metered 0.01 -> model 0.04 + whole guard part
    ([("ok", None, 0.05, 30, 0.0, 0.01)], {}, 0.24),
    # failed after dispatch: max(metered - guard + guard part, floor)
    ([("error", None, 0.01, 0, 0.0, 0.01)], {}, 0.2),
])
def test_an_unknown_guard_call_keeps_the_whole_guard_part(rows, kw, expected):
    got = settled_cost(1.0, 0.001, rows, guard_unknown=True, guard_reserved=0.2,
                       attempt=0.1, **kw)
    assert got == pytest.approx(expected)


def test_without_an_unknown_guard_call_the_guard_is_metered():
    rows = [("rejected", "content_guard_unavailable", 0.01, 0, 0.0, 0.01)]
    assert settled_cost(1.0, 0.001, rows, guard_reserved=0.2) == pytest.approx(0.01)




@pytest.mark.parametrize("exc,unknown", [
    (httpx.ReadTimeout("read timed out"), True),          # sent, no answer
    (RuntimeError("500 from the guard"), True),           # unproven
    (httpx.ConnectError("refused"), False),               # never sent
])
def test_a_guard_call_failure_marks_the_request(exc, unknown):
    from app.config.loader import load_settings
    g = ContentGuard(load_settings(), None, object())

    async def call(_chunk):
        raise exc

    async def go():
        box: dict = {}
        tok = guard_mod.GUARD_CALL_UNKNOWN.set(box)
        try:
            await g._call_chunks("m", ["a"], call, None, lambda *a, **k: object())
        finally:
            guard_mod.GUARD_CALL_UNKNOWN.reset(tok)
        return box.get("guard_unknown", False)
    assert asyncio.run(go()) is unknown


def test_a_cancelled_guard_call_marks_the_request():
    from app.config.loader import load_settings
    g = ContentGuard(load_settings(), None, object())

    async def go():
        ev = asyncio.Event()

        async def call(_chunk):
            ev.set()
            await asyncio.sleep(10)

        box: dict = {}
        tok = guard_mod.GUARD_CALL_UNKNOWN.set(box)
        try:
            task = asyncio.create_task(
                g._call_chunks("m", ["a"], call, [0.0], lambda *a, **k: object()))
            await ev.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            guard_mod.GUARD_CALL_UNKNOWN.reset(tok)
        return box.get("guard_unknown", False)
    assert asyncio.run(go()) is True


def test_a_timed_out_guard_call_keeps_the_guard_part_end_to_end(monkeypatch):
    """Monitor-mode classifier whose call times out after sending: the request
    is served, and the capped token keeps its metered model cost plus the
    whole guard part of the reservation."""
    from app.gateway.backends import litellm_backend
    from app.models import ChatRequest
    from tests._litellm_fake import make_response
    from tests.test_credential_cap_http import _HI, _issue, _settled, UsageRecord, _rows

    async def backend(**kw):
        if "lg" in str(kw.get("model")) or "lg/v1" in str(kw.get("api_base")):
            raise httpx.ReadTimeout("guard timed out")
        return make_response(content="ok")
    monkeypatch.setattr(litellm_backend, "acompletion", backend)
    with conformance_client() as c:
        onboard(c, "g-e2e", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)
        r = c.put("/admin/applications/g-e2e/policy",
                  json={"content_guard": {"mode": "monitor",
                                          "classifier": {"model": "lg"}}})
        assert r.status_code == 200, r.text
        app, tid = _issue(c, "g-e2e", 5.0)
        body = {**_HI, "max_tokens": 10}
        assert app.chat(body).status_code == 200
        spent = _settled(c, "g-e2e", tid)
        usage = _rows(c, UsageRecord, application_id="g-e2e", status="ok")
        view = c.portal.call(lambda: _policy_view(c, "g-e2e"))
        guard_part = routes._credential_guard_worst_case(
            _Req(c.app), view, ChatRequest(**body), 10, fallback_price=2.0)
    model_cost = sum((u.cost_usd or 0) - (u.guard_cost_usd or 0) for u in usage)
    assert guard_part > 0
    assert spent == pytest.approx(model_cost + guard_part)


def test_the_guard_bound_counts_non_ascii_chunks_at_two_tokens_per_character():
    text = "漢" * 1000
    with conformance_client() as c:
        onboard(c, "g-cjk", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)                              # judge-m: 3.0 in
        ascii_ = _bound(c, "g-cjk", _JUDGE, 0, 10, body=_body(0, "x" * 1000))
        cjk = _bound(c, "g-cjk", _JUDGE, 0, 10, body=_body(0, text))
    assert cjk - ascii_ >= (2 * 1000 - 1000 // 4) * 3.0 / 1e6 - 1e-12


def test_the_guard_bound_scans_the_definitions_too():
    """`response_format` and tools are appended to the scanned text."""
    schema = {"type": "json_schema", "json_schema": {
        "name": "s", "schema": {"type": "object", "description": "word " * 800}}}
    with conformance_client() as c:
        onboard(c, "g-defs", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)
        plain = _bound(c, "g-defs", _JUDGE, 10, 10, body=_body(10))
        with_defs = _bound(c, "g-defs", _JUDGE, 10, 10,
                           body=_body(10, response_format=schema))
    assert with_defs - plain >= (4000 // 4) * 3.0 / 1e6


def test_the_output_context_tail_is_counted_by_the_credential_rule():
    with conformance_client() as c:
        onboard(c, "g-tail", allowed_models=["capm"])
        _priced(c)
        _guard_rows(c)                              # lg: 4.0 in
        g = {"classifier": {"model": "lg"}, "check_output": True}
        ascii_ = _bound(c, "g-tail", g, 0, 100, body=_body(0, "x" * 1000))
        cjk = _bound(c, "g-tail", g, 0, 100, body=_body(0, "漢" * 1000))
    # input chunk and the output check's tail both grow by >= 1.75 tokens/char
    assert cjk - ascii_ >= 2 * (2 * 1000 - 1000 // 4) * 4.0 / 1e6 - 1e-12


def test_an_unknown_guard_never_settles_below_its_metered_spend():
    rows = [("ok", None, 0.6, 30, 0.0, 0.5)]               # guard metered 0.5
    got = settled_cost(1.0, 0.001, rows, guard_unknown=True, guard_reserved=0.2,
                       attempt=0.1)
    assert got == pytest.approx(0.1 + 0.5)                # never 0.1 + 0.2


def test_no_reachable_model_still_reserves_the_guard():
    """Routing will refuse, but the guard runs first: its worst case is the
    whole reservation, priced at the highest configured guard price."""
    from tests.test_credential_cap_http import _Req as Req
    with conformance_client() as c:
        onboard(c, "g-none", allowed_models=["nothing-here"])
        _priced(c)
        _guard_rows(c)
        r = c.put("/admin/applications/g-none/policy",
                  json={"content_guard": {"mode": "enforce",
                                          "classifier": {"model": "lg"}}})
        assert r.status_code == 200, r.text
        view = c.portal.call(lambda: _policy_view(c, "g-none"))
        amount, floor, attempt, guard = c.portal.call(
            routes._credential_worst_case, Req(c.app), _body(100, max_tokens=10),
            view, "g-none")
    assert guard > 0 and amount == pytest.approx(guard)
    assert floor == 0.0 and attempt == 0.0
