"""Send core progress milestones as MCP progress notifications (#308)."""

from __future__ import annotations

import asyncio
import contextlib
from typing import TYPE_CHECKING

from cwms_tools.core import deadline, progress

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

#: Longest a finished call waits for its last notifications to be sent, within its deadline.
_FLUSH_S = 0.5

#: Most notifications one call sends, evenly spaced over its milestones. The SDK buffers
#: 16 messages per HTTP request, result included. On a 2025-11-25 connection, a client that
#: stops reading one response would, once that buffer is full, also block every other request
#: in its session.
MAX_NOTIFICATIONS = 10


def _grace() -> float:
    """Seconds a finished call may still wait for its sender, within its deadline."""
    left = deadline.remaining()
    return _FLUSH_S if left is None else min(_FLUSH_S, max(left, 0.0))


@contextlib.asynccontextmanager
async def notifications() -> AsyncGenerator[None]:
    """Report the block's milestones to the client, if it sent a progress token.

    FastMCP drops the report when there is no token. Worker threads hand milestones to
    one sending task through the event loop, so they arrive in order. A failed send ends
    the reporting, never the call. No notification follows the result.
    """
    try:
        from fastmcp.server.dependencies import get_context  # noqa: PLC0415

        ctx = get_context()
    except RuntimeError:  # called outside a request (direct unit-test invocation)
        yield
        return
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[int, int, str] | None] = asyncio.Queue()

    async def pump() -> None:
        with contextlib.suppress(Exception):
            while (item := await queue.get()) is not None:
                done, total, message = item
                await ctx.report_progress(done, total, message)

    sent = 0  # tenths of the work reported so far; `send` runs under the reporter's lock

    def send(done: int, total: int, message: str) -> None:
        nonlocal sent
        reached = done * MAX_NOTIFICATIONS // total
        if total > MAX_NOTIFICATIONS:
            if reached <= sent:
                return
            sent = reached
        loop.call_soon_threadsafe(queue.put_nowait, (done, total, message))

    task = asyncio.create_task(pump())
    try:
        with progress.scope(send):
            yield
        # Milestones queued by workers precede this in the loop's FIFO callback queue.
        loop.call_soon(queue.put_nowait, None)
        await asyncio.wait({task}, timeout=_grace())
    finally:
        # Let a cancelled send unwind before the result goes out. `wait` neither raises the
        # task's outcome nor hides a cancellation of this call.
        task.cancel()
        await asyncio.wait({task}, timeout=_grace())


__all__ = ["notifications"]
