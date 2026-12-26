"""B151: the settlement's row write survives a second cancel of the caller, and a
task that finished before `cancel()` is never recorded `cancelled`."""
from __future__ import annotations

import asyncio

from app.api import routes
from app.apps.admission import release_shielded


def _settlement(task, log, *, write_s: float = 0.0):
    async def cancelled():
        await asyncio.sleep(write_s)
        log.append("cancelled")

    async def served(resp):
        await asyncio.sleep(write_s)
        log.append("served")

    async def exc(e):
        await asyncio.sleep(write_s)
        log.append("exception")

    return routes._KeepaliveSettlement(
        task, request_id="r", record_cancelled=cancelled,
        record_served=served, record_exception=exc)


def test_second_cancel_during_settle_still_writes_one_row_and_releases_once():
    async def main():
        log: list[str] = []
        released: list[int] = []

        class Ticket:
            released = False

            async def release(self):
                self.released = True
                released.append(1)

        ticket = Ticket()
        task = asyncio.ensure_future(asyncio.sleep(30))
        st = _settlement(task, log, write_s=0.2)

        async def caller():
            try:
                await st.settle()
            finally:
                await release_shielded(ticket, set())

        c = asyncio.ensure_future(caller())
        await asyncio.sleep(0.05)   # inside the row write
        c.cancel()
        await asyncio.sleep(0.02)
        c.cancel()                  # the second native cancel
        try:
            await c
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.4)    # the detached write runs to completion
        assert log == ["cancelled"]
        assert released == [1]
        await st.settle()           # idempotent: still one row
        assert log == ["cancelled"]

    asyncio.run(main())


def test_task_finished_before_cancel_is_recorded_served_not_cancelled():
    async def main():
        log: list[str] = []

        async def work():
            await asyncio.sleep(0.05)   # outlives the first wait timeout
            return {"choices": [{"message": {"content": "hi"}}], "model": "m"}

        task = asyncio.ensure_future(work())
        st = _settlement(task, log)

        class Req:
            async def is_disconnected(self):
                await task          # the task completes during the poll,
                return True         # after the wait timed out, before cancel()

        gen = routes._keepalive_stream(
            Req(), task=task, keepalive_s=0.01, request_id="r", body=None,
            tenant="t", app_policy=None, app_langfuse=None, profile=None,
            session_id=None, s=None, started=0.0, settlement=st)
        # first frame, then the loop polls is_disconnected
        frames = []
        async for f in gen:
            frames.append(f)
        assert log == ["served"], log

    asyncio.run(main())


def test_second_cancel_during_slow_task_unwind_still_writes_the_row():
    """The cancel lands in `settle()`'s gather, while the task is still
    unwinding (a slow-cancelling backend call)."""
    async def main():
        log: list[str] = []

        async def work():
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                await asyncio.shield(asyncio.sleep(0.2))
                raise

        task = asyncio.ensure_future(work())
        await asyncio.sleep(0)
        st = _settlement(task, log)
        c = asyncio.ensure_future(st.settle())
        await asyncio.sleep(0.05)
        c.cancel()
        try:
            await c
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.5)
        assert log == ["cancelled"]
        await st.settle()
        assert log == ["cancelled"]

    asyncio.run(main())


def test_second_cancel_during_the_generators_served_write_keeps_the_row():
    async def main():
        log: list[str] = []

        async def work():
            return {"choices": [{"message": {"content": "hi"},
                                 "finish_reason": "stop"}], "model": "m"}

        task = asyncio.ensure_future(work())
        await asyncio.sleep(0)
        st = _settlement(task, log, write_s=0.2)

        class Req:
            async def is_disconnected(self):
                return False

        gen = routes._keepalive_stream(
            Req(), task=task, keepalive_s=0.01, request_id="r", body=None,
            tenant="t", app_policy=None, app_langfuse=None, profile=None,
            session_id=None, s=None, started=0.0, settlement=st)

        async def drive():
            async for _ in gen:
                pass

        c = asyncio.ensure_future(drive())
        await asyncio.sleep(0.1)   # inside the served write
        c.cancel()
        await asyncio.sleep(0.02)
        c.cancel()
        try:
            await c
        except asyncio.CancelledError:
            pass
        await asyncio.sleep(0.4)
        assert log == ["served"]

    asyncio.run(main())
