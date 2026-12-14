"""Bounded-executor concurrency primitive.

Single `ThreadPoolExecutor` owned by this module — every blocking call into
`cwms-python` flows through `run_sync` (async) or `submit(...).result()`
(sync), so the per-host concurrency ceiling is `CWMS_TOOLS_WORKERS` (ignored under
`--isolated`) regardless of how many concurrent MCP tool calls arrive. The pool and
its size are resolved lazily on first use, after CLI flags are parsed.

The ceiling also covers work that runs off the pool: `upstream_slot()` is a shared
permit (size `max_workers()`) that `core/transport.py` holds around every actual HTTP
attempt, so the background `with_status` threshold lookups (`core/values.py`, a small
capped set of daemon threads) cannot add upstream capacity beyond the pool. The permit
is held only while a request is in flight, never while waiting on another task or
sleeping between retries, so `CWMS_TOOLS_WORKERS=1` cannot deadlock.

Crucially: **do not** use `asyncio.to_thread(...)` from MCP handlers. That
dispatches onto the event loop's default unbounded thread pool, bypassing this
ceiling and producing the oversubscription pattern described in the plan.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import math
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FuturesTimeoutError
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Generic, TypeVar, cast

from cwms_tools.core import deadline

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterable

_DEFAULT_WORKERS = 8
T = TypeVar("T")
I = TypeVar("I")  # noqa: E741 - item type, paired with T


def max_workers() -> int:
    """Worker ceiling: `CWMS_TOOLS_WORKERS`, or the default when unset/invalid.

    Resolved on each call (not at import) so CLI flags parsed after import take
    effect. Under `--isolated` (`_CWMS_TOOLS_ISOLATED=1`) the env var is ignored.
    """
    if os.environ.get("_CWMS_TOOLS_ISOLATED") == "1":
        return _DEFAULT_WORKERS
    raw = os.environ.get("CWMS_TOOLS_WORKERS")
    if raw is None:
        return _DEFAULT_WORKERS
    try:
        n = int(raw)
    except ValueError:
        return _DEFAULT_WORKERS
    return max(1, n)


_lock = threading.Lock()
_state: dict[str, ThreadPoolExecutor | None] = {"executor": None}
_closed: list[bool] = [False]
_slots: list[threading.BoundedSemaphore | None] = [None]


@contextlib.contextmanager
def upstream_slot() -> Generator[None]:
    """Hold one of `max_workers()` shared upstream-I/O permits for the block.

    Wrap only the HTTP attempt itself: never wait on a future or another permit inside.
    Waiting for a permit is bounded by the per-call deadline (`DeadlineExceeded`);
    with no deadline it waits indefinitely.
    """
    with _lock:
        sem = _slots[0]
        if sem is None:
            sem = _slots[0] = threading.BoundedSemaphore(max_workers())
    left = deadline.remaining()
    if left is None:
        sem.acquire()
    elif left <= 0 or not sem.acquire(timeout=left):
        raise deadline.DeadlineExceeded("per-call deadline exhausted waiting for an upstream slot")
    try:
        yield
    finally:
        sem.release()


def fanout_budget() -> int:
    """Uncached offices to fetch per cold-cache fan-out call: `ceil(max_workers() / 2)`, min 1.

    Single source of truth for the fan-out cap shared by `search_places` and
    `publishers_for_parameter`, so one call never expands to the full ~68-office
    surface and tuning the ratio moves both surfaces together (rather than the
    two drifting — the duplication this replaced).
    """
    return max(1, math.ceil(max_workers() / 2))


def get_executor() -> ThreadPoolExecutor:
    """Return the module-owned bounded executor, creating it on first use.

    Creation is lock-protected, so concurrent first callers share one pool. The
    size is fixed at creation. Test seams can monkeypatch this.
    """
    with _lock:
        if _closed[0]:
            raise RuntimeError("cwms-tools executor is shut down")
        executor = _state["executor"]
        if executor is None:
            executor = ThreadPoolExecutor(
                max_workers=max_workers(),
                thread_name_prefix="cwms-tools",
            )
            _state["executor"] = executor
        return executor


def _in_context(ctx: contextvars.Context, call: Callable[[], T]) -> T:
    """Run `call` in the caller's copied context (carries the per-call deadline, #220).

    Executors don't propagate `contextvars`, and a task can sit in the queue past its
    budget, so check the deadline before starting.
    """

    def checked() -> T:
        deadline.check()
        return call()

    return ctx.run(checked)


def _context_runner(call: Callable[[], T]) -> Callable[[], T]:
    ctx = contextvars.copy_context()

    def run() -> T:
        return _in_context(ctx, call)

    return run


#: Slack past the deadline for the worker's own (richer) timeout envelope to win the
#: race against the queue-wait bound below.
_GRACE_S = 0.25


def _wait_budget() -> float | None:
    """Seconds a caller may wait on the executor (queue + run), or None for no budget."""
    deadline.check()
    left = deadline.remaining()
    return None if left is None else left + _GRACE_S


def submit(fn: Callable[..., T], /, *args: object, **kwargs: object) -> Future[T]:
    """Submit a sync callable to the bounded executor; returns a `concurrent.futures.Future`.

    Use from sync (CLI) callers that want concurrent fan-out without async overhead.
    """
    call = partial(fn, *args, **kwargs)
    return get_executor().submit(_context_runner(call))


async def run_sync(fn: Callable[..., T], /, *args: object, **kwargs: object) -> T:
    """Run a blocking callable on the bounded executor and `await` the result.

    Equivalent to `await loop.run_in_executor(get_executor(), fn, *args)` but accepts kwargs
    via `functools.partial` so call sites can stay readable.

    The wait (queue time included) is bounded by the per-call deadline: on expiry a
    still-queued callable is cancelled and never runs, and the caller gets the
    deadline `upstream_error`. A callable already running cannot be interrupted, but
    its own requests are deadline-bounded.

    Use from `async def` MCP tool handlers — never `asyncio.to_thread`.
    """
    loop = asyncio.get_running_loop()
    budget = _wait_budget()
    call = partial(fn, *args, **kwargs)
    pending = loop.run_in_executor(get_executor(), _context_runner(call))
    try:
        return await asyncio.wait_for(pending, timeout=budget)
    except TimeoutError:
        raise deadline.exceeded_error() from None


def run_bounded(fn: Callable[..., T], /, *args: object, **kwargs: object) -> T:
    """Sync twin of `run_sync`: `submit(...).result()` bounded by the per-call deadline."""
    budget = _wait_budget()
    future = submit(fn, *args, **kwargs)
    try:
        return future.result(timeout=budget)
    except FuturesTimeoutError:
        future.cancel()
        raise deadline.exceeded_error() from None


@dataclass(frozen=True, slots=True)
class TaskResult(Generic[T]):
    """Outcome of one `map_bounded` item: a `value`, or the `error` it raised."""

    value: T | None = None
    error: BaseException | None = None

    @property
    def ok(self) -> bool:
        return self.error is None

    def unwrap(self) -> T:
        """Return the value, or re-raise the captured exception (original traceback)."""
        if self.error is not None:
            raise self.error
        return cast("T", self.value)


def _run_task(fn: Callable[[I], T], item: I, ctx: contextvars.Context) -> TaskResult[T]:
    """Run one item in its own context copy; the deadline is checked before it starts.

    Only `Exception` is captured per item; process-control exceptions
    (`KeyboardInterrupt`, `SystemExit`, ...) propagate to `_Call.drain`.
    """

    def checked() -> T:
        deadline.check()
        return fn(item)

    try:
        return TaskResult(value=ctx.run(checked))
    except Exception as exc:
        return TaskResult(error=exc)


class _Call:
    """Per-call shared state. Queued helper closures hold only this object, and the
    caller `close()`s it when the call ends, so a helper that starts late finds nothing
    and the (possibly large) work, results and captured tracebacks are not retained."""

    def __init__(self, fn: Callable[[Any], Any], work: list[Any], ctxs: list[contextvars.Context]):
        self.fn: Callable[[Any], Any] | None = fn
        self.work: list[Any] | None = work
        self.ctxs: list[contextvars.Context] | None = ctxs
        self.results: list[TaskResult[Any] | None] | None = [None] * len(work)
        self.n = len(work)
        self.cursor = 0
        self.running = 0
        self.fatal: BaseException | None = None
        self.closed = False
        self.cond = threading.Condition()

    def drain(self) -> None:
        """Claim and run items until none remain, the call is closed, or a fatal error."""
        while True:
            with self.cond:
                if self.closed or self.fatal is not None or self.cursor >= self.n:
                    return
                i = self.cursor
                self.cursor = i + 1
                self.running += 1
                assert self.fn is not None
                assert self.work is not None
                assert self.ctxs is not None
                assert self.results is not None
                fn, item, ctx, results = self.fn, self.work[i], self.ctxs[i], self.results
            try:
                outcome = _run_task(fn, item, ctx)
            except BaseException as exc:
                with self.cond:
                    if not self.closed:
                        self.fatal = self.fatal or exc
                    self.running -= 1
                    self.cond.notify_all()
                return
            results[i] = outcome
            with self.cond:
                self.running -= 1
                self.cond.notify_all()

    def close(self) -> None:
        with self.cond:
            self.closed = True
            self.fn = self.work = self.ctxs = self.results = None
            self.fatal = None


def _await_running(call: _Call) -> None:
    """Block until no claimed item is still running.

    An interrupt (e.g. SIGINT -> KeyboardInterrupt in the main thread) landing in this
    wait is recorded as the call's fatal error, which stops further claims, and the wait
    resumes so running items finish before `map_bounded` re-raises. A second interrupt
    abandons the wait (so Ctrl-C twice is never ignored); helpers still running then
    finish against their own references and record nothing on the closed call.
    """
    interrupts = 0
    while True:
        try:
            with call.cond:
                call.cond.wait_for(lambda: call.running == 0)
            return
        except BaseException as exc:
            interrupts += 1
            with call.cond:
                call.fatal = call.fatal or exc
            if interrupts >= 2:
                return


def map_bounded(
    fn: Callable[[I], T],
    items: Iterable[I],
    *,
    max_parallel: int | None = None,
) -> list[TaskResult[T]]:
    """Ordered, bounded, per-item-fallible parallel map: `[fn(i) for i in items]`.

    Contract:
    - Results are in input order whatever the completion order; one `TaskResult`
      per item. An `Exception` in `fn` is captured on that item (`.error`) and never
      aborts the others; the caller decides (`.unwrap()` re-raises).
    - A non-`Exception` `BaseException` (`KeyboardInterrupt`, `SystemExit`, ...) is
      never captured: no further items are claimed (by the caller or any helper), items
      already running finish, and the first such exception is re-raised from
      `map_bounded` itself, in the calling thread, whichever thread raised it. An
      interrupt arriving while the caller waits for helper-claimed items is handled the
      same way (claims stop, running items finish, then it is re-raised); a second
      interrupt during that wait abandons it and re-raises immediately.
    - Caller-runs: the calling thread drains the item queue itself, and up to
      `max_parallel - 1` helper drains run on the shared executor (no new pool, so
      process-wide concurrency stays bounded by `CWMS_TOOLS_WORKERS`). A helper only
      ever executes `fn`; it never waits on anything scheduled in the pool, and the
      caller only waits for items a helper is already running. So it is safe when
      the caller is itself a pool worker, and with `CWMS_TOOLS_WORKERS=1` (no helpers
      are scheduled; the map degrades to serial). A helper that never gets a thread
      finds the call closed and exits; helpers not yet started are cancelled on return,
      and queued helpers hold only a state object that is cleared on return, so no
      items, results or tracebacks stay alive in the executor queue.
    - `max_parallel` defaults to `fanout_budget()` (half the workers), leaving pool
      capacity for other calls; it is also capped at `max_workers()`.
    - Each item runs in its own `contextvars` copy taken in the calling thread, so
      the per-call deadline travels with it and `ContextVar` writes inside `fn` stay
      local (they do not merge back; return data instead).
    - An item not yet started when the per-call deadline expires is not run: its
      result is the deadline `upstream_error` envelope. Items already running
      observe the deadline themselves (every upstream request is deadline-bounded).
    - Upstream HTTP concurrency stays bounded by `upstream_slot()` (held in transport).
    """
    work = list(items)
    n = len(work)
    if n == 0:
        return []
    call = _Call(fn, work, [contextvars.copy_context() for _ in work])
    del work
    cap = min(max_parallel if max_parallel is not None else fanout_budget(), max_workers())
    futures: list[Future[None]] = []
    try:
        for _ in range(min(n, max(1, cap)) - 1):
            try:
                futures.append(get_executor().submit(call.drain))
            except RuntimeError:  # pool shut down: the caller drains everything
                break
        call.drain()
        _await_running(call)
        with call.cond:
            fatal = call.fatal
            results = call.results
        if fatal is not None:
            raise fatal
        assert results is not None
        return [r for r in results if r is not None]
    finally:
        for f in futures:
            f.cancel()
        call.close()


def _reset_for_tests() -> None:
    """Test seam: drop any pool and reopen the module for use."""
    shutdown()
    with _lock:
        _state["executor"] = None
        _slots[0] = None
        _closed[0] = False


def shutdown(*, wait: bool = True) -> None:
    """Shut down the executor if one was created. Called from lifecycle hooks.

    Never instantiates a pool just to close it. After shutdown, `get_executor()`
    (and so `submit`/`run_sync`) raises `RuntimeError`, like a shut-down pool.
    """
    with _lock:
        _closed[0] = True
        executor = _state["executor"]
    # The closed pool stays referenced so later/concurrent shutdown calls
    # (e.g. wait=True after wait=False) still delegate to it and can wait.
    if executor is not None:
        executor.shutdown(wait=wait)


__all__ = [
    "TaskResult",
    "fanout_budget",
    "get_executor",
    "map_bounded",
    "max_workers",
    "run_bounded",
    "run_sync",
    "shutdown",
    "submit",
    "upstream_slot",
]
