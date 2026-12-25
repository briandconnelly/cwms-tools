"""Request-scoped progress milestones for slow calls (#308).

A surface that can report progress runs the call inside `scope(send)`; core code calls
`expect` and `step` without knowing whether anyone listens. Outside a scope (the CLI,
unit tests) both do nothing.

The reporter travels in a `ContextVar`, which `core/concurrency.py` copies into its worker
threads, so `step` may be called from any of them. Counts only rise. Reporting never
affects the result: a failing `send` is dropped, and nothing is sent once the scope ends,
even by a worker that outlives the call.
"""

from __future__ import annotations

import contextlib
import threading
from contextvars import ContextVar
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable, Generator

    #: `(done, total, message)`. Called under a lock, so it must not block.
    Send = Callable[[int, int, str], None]


class _Reporter:
    def __init__(self, send: Send) -> None:
        self._send: Send | None = send
        self._lock = threading.Lock()
        self._done = 0
        self._total = 0
        self._unit = ""

    def expect(self, count: int, unit: str) -> None:
        with self._lock:
            self._total += count
            self._unit = unit

    def step(self) -> None:
        with self._lock:
            if self._send is None or self._done >= self._total:
                return
            self._done += 1
            message = f"{self._done} of {self._total} {self._unit}"
            with contextlib.suppress(Exception):
                self._send(self._done, self._total, message)

    def close(self) -> None:
        with self._lock:
            self._send = None


_current: ContextVar[_Reporter | None] = ContextVar("cwms_tools_progress", default=None)


@contextlib.contextmanager
def scope(send: Send) -> Generator[None]:
    """Report the milestones of the work inside the block to `send`."""
    reporter = _Reporter(send)
    token = _current.set(reporter)
    try:
        yield
    finally:
        reporter.close()
        _current.reset(token)


def expect(count: int, unit: str) -> None:
    """Announce `count` coming steps; `unit` completes "3 of 8 ..." ("offices searched")."""
    reporter = _current.get()
    if reporter is not None:
        reporter.expect(count, unit)


def step() -> None:
    """One announced step finished, whether or not it succeeded."""
    reporter = _current.get()
    if reporter is not None:
        reporter.step()


__all__ = ["expect", "scope", "step"]
