"""Upstream time budgets: connect/read timeouts and a per-tool-call deadline (#220).

Three settings, each resolved lazily on every call (like `max_workers()`, so CLI
flags parsed after import take effect) and ignored under `--isolated`
(`_CWMS_TOOLS_ISOLATED=1`):

- `CWMS_TOOLS_CONNECT_TIMEOUT` (default 5 s): TCP connect, per attempt.
- `CWMS_TOOLS_READ_TIMEOUT` (default 30 s): socket inactivity, per attempt. This
  bounds silence, not total time, so a slow-drip body can outlast it.
- `CWMS_TOOLS_DEADLINE` (default 60 s): wall-clock budget for one tool call,
  retries and backoff included. Held in a `ContextVar` as a monotonic instant;
  `core/concurrency.py` copies the context into executor workers so the budget
  follows the call across threads.

A blank, non-numeric, non-finite, or non-positive value falls back to the default.
"""

from __future__ import annotations

import math
import os
import time
from contextlib import contextmanager
from contextvars import ContextVar
from typing import TYPE_CHECKING

from requests.exceptions import Timeout

from cwms_tools.core.errors import CwmsToolsError, ErrorCode

if TYPE_CHECKING:
    from collections.abc import Generator

DEFAULT_CONNECT_TIMEOUT_S = 5.0
DEFAULT_READ_TIMEOUT_S = 30.0
DEFAULT_DEADLINE_S = 60.0
#: `retry_after_ms` advertised on a timeout/deadline envelope: the failure is
#: transient, but hammering a stalled upstream helps nobody.
TIMEOUT_RETRY_AFTER_MS = 5000

_deadline: ContextVar[float | None] = ContextVar("cwms_tools_deadline", default=None)


class DeadlineExceeded(Timeout):
    """The per-call deadline ran out. A `requests` `Timeout`, so `upstream_call` classifies it."""


def _seconds(name: str, default: float) -> float:
    if os.environ.get("_CWMS_TOOLS_ISOLATED") == "1":
        return default
    raw = (os.environ.get(name) or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if math.isfinite(value) and value > 0 else default


def connect_timeout() -> float:
    """Per-attempt connect timeout in seconds."""
    return _seconds("CWMS_TOOLS_CONNECT_TIMEOUT", DEFAULT_CONNECT_TIMEOUT_S)


def read_timeout() -> float:
    """Per-attempt socket read (inactivity) timeout in seconds."""
    return _seconds("CWMS_TOOLS_READ_TIMEOUT", DEFAULT_READ_TIMEOUT_S)


def overall_deadline() -> float:
    """Wall-clock budget, in seconds, for one tool call."""
    return _seconds("CWMS_TOOLS_DEADLINE", DEFAULT_DEADLINE_S)


def resolved_timeouts() -> dict[str, float]:
    """The effective settings, for `config show --resolved`."""
    return {
        "connect_timeout_s": connect_timeout(),
        "read_timeout_s": read_timeout(),
        "deadline_s": overall_deadline(),
    }


def remaining() -> float | None:
    """Seconds left in the current call's budget (may be <= 0), or None when none is set."""
    end = _deadline.get()
    return None if end is None else end - time.monotonic()


def start() -> None:
    """Begin a budget in the current context; pair with `clear()` (or use `scope()`)."""
    _deadline.set(time.monotonic() + overall_deadline())


def clear() -> None:
    """Drop any budget from the current context."""
    _deadline.set(None)


@contextmanager
def scope() -> Generator[None]:
    """Run the block under a fresh overall budget, restoring the previous one after."""
    token = _deadline.set(time.monotonic() + overall_deadline())
    try:
        yield
    finally:
        _deadline.reset(token)


def exceeded_error(*, endpoint: str | None = None) -> CwmsToolsError:
    """The structured `upstream_error` for an exhausted budget (temporary, with retry hint)."""
    return CwmsToolsError.of(
        ErrorCode.UPSTREAM_ERROR,
        f"Upstream request timed out: the {overall_deadline():g}s per-call time budget "
        "was exhausted.",
        endpoints_called=[endpoint] if endpoint else [],
        temporary=True,
        retry_after_ms=TIMEOUT_RETRY_AFTER_MS,
        reason="Retry later, or raise CWMS_TOOLS_DEADLINE.",
    )


def check() -> None:
    """Raise the deadline envelope if the current call's budget is already spent."""
    left = remaining()
    if left is not None and left <= 0:
        raise exceeded_error()


__all__ = [
    "DeadlineExceeded",
    "check",
    "clear",
    "connect_timeout",
    "exceeded_error",
    "overall_deadline",
    "read_timeout",
    "remaining",
    "resolved_timeouts",
    "scope",
    "start",
]
