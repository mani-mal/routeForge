"""B82 security review 3: a capped credential's streamed request.

A stream that ends without its terminal usage chunk -- cancelled before the
first chunk, closed mid-stream (GeneratorExit), or failed after the request
may have been taken -- has an unknown output cost. `Gateway.run_stream`
records it as a failed dispatch before it frees the endpoint slot, and the
settlement charges one full attempt IN PLACE OF the partial stream estimate
(never both). A stream that may fall back to the buffered `run()` reserves
one more attempt.
"""
from __future__ import annotations

import asyncio

import pytest

from app.apps.credential_cap import settled_cost
from app.gateway.backends.base import StreamChunk
from app.models import GenerationResult, Message
from tests.test_gateway_breaker import S, _ctx, _gw, _onprem, _reg


class _Stream:
    name = "fake-stream"

    def __init__(self, mode: str, exc: Exception | None = None) -> None:
        self.mode, self.exc = mode, exc
        self.started = asyncio.Event()

    async def generate(self, *a, **kw):
        raise NotImplementedError

    async def generate_stream(self, model, messages, price, tier, hint,
                              tools=None, tool_choice=None, params=None):
        self.started.set()
        if self.mode == "hang_first":
            await asyncio.Event().wait()
        yield StreamChunk(delta="hi")
        if self.mode == "ok":
            yield StreamChunk(final=GenerationResult(
                model=model, text="hi", tokens_in=1, tokens_out=1,
                latency_ms=1.0, cost_usd=0.0001, confidence=None))
        elif self.mode == "fail":
            raise self.exc
        elif self.mode == "hang":
            await asyncio.Event().wait()

    async def health(self):
        raise NotImplementedError


def _setup(mode, exc=None):
    reg = _reg({"a": _onprem("a")})
    backend = _Stream(mode, exc)
    return _gw(backend, reg, None), _ctx(reg, {"onprem"}), backend


async def _open(gw, ctx, failed, refused):
    return await gw.run_stream(ctx, [Message(role="user", content="hi")], 20, 0.1, {},
                               failed_dispatches=failed, refused_dispatches=refused)


def test_a_disconnect_before_the_first_chunk_is_a_failed_dispatch():
    gw, ctx, backend = _setup("hang_first")
    failed, refused = [], []

    async def go():
        agen, _ = await _open(gw, ctx, failed, refused)
        task = asyncio.create_task(agen.__anext__())
        await backend.started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    asyncio.run(go())
    assert failed == ["a"] and refused == []


def test_a_disconnect_mid_stream_is_a_failed_dispatch():
    gw, ctx, _ = _setup("hang")
    failed, refused = [], []

    async def go():
        agen, _ = await _open(gw, ctx, failed, refused)
        await agen.__anext__()
        await agen.aclose()
    asyncio.run(go())
    assert failed == ["a"] and refused == []


def test_a_failure_after_a_chunk_is_a_failed_dispatch():
    gw, ctx, _ = _setup("fail", RuntimeError("5xx mid-stream"))
    failed, refused = [], []

    async def go():
        agen, _ = await _open(gw, ctx, failed, refused)
        with pytest.raises(RuntimeError):
            async for _ in agen:
                pass
    asyncio.run(go())
    assert failed == ["a"] and refused == []


def test_a_finished_stream_records_nothing():
    gw, ctx, _ = _setup("ok")
    failed, refused = [], []

    async def go():
        agen, _ = await _open(gw, ctx, failed, refused)
        async for _ in agen:
            pass
    asyncio.run(go())
    assert failed == [] and refused == []


def test_the_failed_stream_is_recorded_before_the_slot_release():
    """The classification happens before the first await of the release."""
    gw, ctx, _ = _setup("hang")
    failed, refused = [], []
    seen = []

    class Slots:
        async def acquire(self, slug, request_id, limit):
            from app.apps.endpoint_slots import Slot
            return Slot(self, slug, request_id, "sid", 0.0)

        async def release(self, slot):
            seen.append(list(failed))
            slot.released = True
    gw.endpoint_slots = Slots()
    gw._reg.max_concurrent_for = lambda slug: 1

    async def go():
        agen, _ = await _open(gw, ctx, failed, refused)
        await agen.__anext__()
        await agen.aclose()
    asyncio.run(go())
    assert seen and seen[0] == ["a"]


# --- settlement ---------------------------------------------------------------------

def test_a_failed_stream_is_charged_the_attempt_in_place_of_its_estimate():
    rows = [("cancelled", None, 0.004, 0, 0.0)]          # the partial stream estimate
    got = settled_cost(1.0, 0.001, rows, stream_failed_attempts=1,
                       stream_estimate_usd=0.004, attempt=0.25)
    assert got == pytest.approx(0.25)                   # never 0.25 + 0.004


def test_a_stream_estimate_above_the_attempt_is_kept():
    rows = [("error", None, 0.3, 0, 0.0)]
    got = settled_cost(1.0, 0.001, rows, stream_failed_attempts=1,
                       stream_estimate_usd=0.3, attempt=0.25)
    assert got == pytest.approx(0.3)


def test_a_stream_fallback_keeps_the_stream_attempt_and_the_buffered_call():
    """The live stream failed before its first item (attempt), then the
    buffered `run()` served (metered): both, the stream's estimate replaced."""
    rows = [("ok", None, 0.004 + 0.02, 30, 0.0)]          # carried estimate + served
    got = settled_cost(1.0, 0.001, rows, stream_failed_attempts=1,
                       stream_estimate_usd=0.004, attempt=0.25)
    assert got == pytest.approx(0.02 + 0.25)
