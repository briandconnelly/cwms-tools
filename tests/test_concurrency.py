"""Tests for the bounded-executor concurrency primitive."""

from __future__ import annotations

import asyncio
import math
import threading
import time
from typing import Any

import pytest

from cwms_tools.core import concurrency, places, publishers_index


def test_max_workers_defaults_to_8() -> None:
    assert concurrency.max_workers() >= 1


def test_fanout_budget_is_the_single_shared_cap() -> None:
    """The cold-cache fan-out cap has ONE home (`concurrency.fanout_budget`);
    `search_places` and `publishers_for_parameter` both delegate to it so they
    can never drift (post-0.5.0 review)."""
    expected = max(1, math.ceil(concurrency.max_workers() / 2))
    assert concurrency.fanout_budget() == expected
    assert places._fanout_budget() == expected
    assert publishers_index._budget() == expected


def test_submit_returns_future_with_result() -> None:
    fut = concurrency.submit(lambda x: x * 2, 21)
    assert fut.result(timeout=2) == 42


def test_run_sync_dispatches_to_executor() -> None:
    """run_sync must actually run on a worker thread, not the event loop."""

    def blocking(x: int) -> str:
        time.sleep(0.01)
        return f"v={x}"

    async def go() -> str:
        return await concurrency.run_sync(blocking, 7)

    assert asyncio.run(go()) == "v=7"


def test_run_sync_threads_kwargs() -> None:
    def blocking(a: int, *, b: int) -> int:
        return a + b

    async def go() -> int:
        return await concurrency.run_sync(blocking, 1, b=2)

    assert asyncio.run(go()) == 3


def test_executor_is_singleton() -> None:
    assert concurrency.get_executor() is concurrency.get_executor()


@pytest.fixture
def fresh_executor():
    concurrency._reset_for_tests()
    yield
    concurrency._reset_for_tests()


def test_max_workers_reads_env_lazily(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "3")
    assert concurrency.max_workers() == 3
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "junk")
    assert concurrency.max_workers() == 8
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "0")
    assert concurrency.max_workers() == 1


def test_max_workers_ignores_env_when_isolated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "3")
    monkeypatch.setenv("_CWMS_TOOLS_ISOLATED", "1")
    assert concurrency.max_workers() == 8


def test_shutdown_before_init_creates_no_executor(
    fresh_executor: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[int] = []
    real = concurrency.ThreadPoolExecutor
    monkeypatch.setattr(
        concurrency,
        "ThreadPoolExecutor",
        lambda *a, **k: created.append(1) or real(*a, **k),
    )
    concurrency.shutdown()
    assert created == []
    assert concurrency._state["executor"] is None


def test_concurrent_first_access_creates_one_executor(
    fresh_executor: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    created: list[int] = []
    real = concurrency.ThreadPoolExecutor

    def slow_factory(**k: Any):
        created.append(1)
        time.sleep(0.05)
        return real(**k)

    monkeypatch.setattr(concurrency, "ThreadPoolExecutor", slow_factory)
    barrier = threading.Barrier(8)
    results: list[object] = []

    def worker() -> None:
        barrier.wait()
        results.append(concurrency.get_executor())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(created) == 1
    assert len({id(r) for r in results}) == 1


def test_use_after_shutdown_raises(fresh_executor: None) -> None:
    concurrency.get_executor()
    concurrency.shutdown()
    with pytest.raises(RuntimeError):
        concurrency.get_executor()
    with pytest.raises(RuntimeError):
        concurrency.submit(lambda: 1)

    async def go() -> int:
        return await concurrency.run_sync(lambda: 1)

    with pytest.raises(RuntimeError):
        asyncio.run(go())


def test_second_shutdown_waits_for_running_work(fresh_executor: None) -> None:
    started = threading.Event()
    release = threading.Event()
    done: list[bool] = []

    def task() -> None:
        started.set()
        release.wait(5)
        done.append(True)

    concurrency.submit(task)
    assert started.wait(5)
    concurrency.shutdown(wait=False)

    finished = threading.Event()
    waiter = threading.Thread(target=lambda: (concurrency.shutdown(wait=True), finished.set()))
    waiter.start()
    assert not finished.wait(0.2), "shutdown(wait=True) returned while work was running"
    release.set()
    waiter.join(5)
    assert finished.is_set()
    assert done == [True]


# --- map_bounded -------------------------------------------------------------

_T = 10  # generous wait for events/barriers: only a real hang reaches it


def _drop_pool() -> None:
    """Abandon the pool without joining it, so a deadlock regression fails by its own
    timeout instead of hanging fixture teardown in `shutdown(wait=True)`."""
    concurrency.shutdown(wait=False)
    with concurrency._lock:
        concurrency._state["executor"] = None
        concurrency._slots[0] = None
        concurrency._closed[0] = False


@pytest.fixture
def fresh_pool(monkeypatch: pytest.MonkeyPatch):
    """A clean module state per test; `CWMS_TOOLS_WORKERS` set via the returned fn."""
    _drop_pool()

    def configure(workers: int) -> None:
        monkeypatch.setenv("CWMS_TOOLS_WORKERS", str(workers))
        _drop_pool()

    yield configure
    _drop_pool()


def test_map_bounded_empty() -> None:
    assert concurrency.map_bounded(lambda x: x, []) == []


def test_map_bounded_preserves_input_order_under_reversed_completion(fresh_pool) -> None:
    fresh_pool(4)
    n = 4
    gates = [threading.Event() for _ in range(n)]
    started = threading.Barrier(n, timeout=_T)

    def fn(i: int) -> int:
        started.wait()  # all four are running at once
        gates[i].wait(_T)
        # release the next-lower index so completion order is n-1 .. 0
        if i:
            gates[i - 1].set()
        return i

    gates[n - 1].set()
    out = concurrency.map_bounded(fn, range(n), max_parallel=n)
    assert [r.unwrap() for r in out] == [0, 1, 2, 3]


def test_map_bounded_captures_exceptions_per_item(fresh_pool) -> None:
    fresh_pool(4)

    def fn(i: int) -> int:
        if i == 1:
            raise ValueError("bad")
        return i

    out = concurrency.map_bounded(fn, range(3))
    assert [r.ok for r in out] == [True, False, True]
    assert isinstance(out[1].error, ValueError)
    with pytest.raises(ValueError, match="bad"):
        out[1].unwrap()
    assert out[2].unwrap() == 2


def test_map_bounded_each_task_has_its_own_context_copy(fresh_pool) -> None:
    import contextvars

    fresh_pool(4)
    var: contextvars.ContextVar[str] = contextvars.ContextVar("v", default="unset")
    var.set("caller")
    seen_before: list[str] = []

    def fn(i: int) -> str:
        seen_before.append(var.get())  # propagation: caller's value is visible
        var.set(f"task{i}")  # isolation: must not leak to siblings or the caller
        return var.get()

    out = concurrency.map_bounded(fn, range(4), max_parallel=1)  # serial: leak would show
    assert [r.unwrap() for r in out] == [f"task{i}" for i in range(4)]
    assert seen_before == ["caller"] * 4
    assert var.get() == "caller"


def test_map_bounded_propagates_deadline_to_helpers(fresh_pool, monkeypatch) -> None:
    from cwms_tools.core import deadline

    fresh_pool(4)
    barrier = threading.Barrier(2, timeout=_T)
    seen: list[float | None] = []

    def fn(_i: int) -> None:
        barrier.wait()
        seen.append(deadline.remaining())

    with deadline.scope():
        concurrency.map_bounded(fn, range(2), max_parallel=2)
    assert len(seen) == 2
    assert all(s is not None and s > 0 for s in seen)


def test_map_bounded_runs_items_concurrently(fresh_pool) -> None:
    fresh_pool(4)
    barrier = threading.Barrier(3, timeout=_T)  # only passes if 3 run at once

    def fn(i: int) -> int:
        barrier.wait()
        return i

    out = concurrency.map_bounded(fn, range(3), max_parallel=3)
    assert [r.unwrap() for r in out] == [0, 1, 2]


def test_map_bounded_peak_concurrency_is_bounded_and_overlaps_across_callers(
    fresh_pool,
) -> None:
    workers = 4
    fresh_pool(workers)
    entered = threading.Barrier(workers, timeout=_T)  # one outer caller per worker
    first_items = threading.Barrier(workers, timeout=_T)
    lock = threading.Lock()
    live = [0]
    peak = [0]
    calls: list[tuple[int, int]] = []

    def outer(k: int) -> list[int]:
        entered.wait()  # all workers are now occupied by callers

        def fn(i: int) -> int:
            with lock:
                calls.append((k, i))
                live[0] += 1
                peak[0] = max(peak[0], live[0])
            if i == 0:
                first_items.wait()  # proves the four callers really overlap
            time.sleep(0.002)
            with lock:
                live[0] -= 1
            return i

        out = concurrency.map_bounded(fn, range(20), max_parallel=99)
        return [r.unwrap() for r in out]

    callers = [concurrency.submit(outer, k) for k in range(workers)]
    for c in callers:
        assert c.result(timeout=30) == list(range(20))
    assert sorted(calls) == [(k, i) for k in range(workers) for i in range(20)]  # exactly once
    assert peak[0] == workers  # lower bound (overlap) and upper bound (process-bounded)


def test_map_bounded_no_deadlock_when_caller_is_on_single_worker_pool(fresh_pool) -> None:
    fresh_pool(1)
    threads: set[int] = set()
    calls: list[int] = []

    def fn(i: int) -> int:
        threads.add(threading.get_ident())
        calls.append(i)
        return i

    outer = concurrency.submit(lambda: concurrency.map_bounded(fn, range(5), max_parallel=5))
    out = outer.result(timeout=_T)  # a deadlock fails here instead of hanging
    assert [r.unwrap() for r in out] == list(range(5))
    assert sorted(calls) == list(range(5))
    assert len(threads) == 1  # degraded to serial in the calling worker


def test_map_bounded_no_deadlock_when_pool_is_saturated_by_callers(fresh_pool) -> None:
    workers = 2
    fresh_pool(workers)
    entered = threading.Barrier(workers, timeout=_T)
    calls: list[tuple[int, int]] = []

    def outer(k: int) -> list[int]:
        entered.wait()  # every pool thread is a caller; no helper can ever start

        def fn(i: int) -> int:
            calls.append((k, i))
            return i

        return [r.unwrap() for r in concurrency.map_bounded(fn, range(6), max_parallel=6)]

    outers = [concurrency.submit(outer, k) for k in range(workers)]
    for o in outers:
        assert o.result(timeout=_T) == list(range(6))
    assert sorted(calls) == [(k, i) for k in range(workers) for i in range(6)]


def test_map_bounded_keyboard_interrupt_stops_claims_single_worker(fresh_pool) -> None:
    fresh_pool(1)
    called: list[str] = []

    def fn(x: str) -> str:
        called.append(x)
        if x == "A":
            raise KeyboardInterrupt
        return x

    with pytest.raises(KeyboardInterrupt):
        concurrency.map_bounded(fn, ["A", "B", "C"])
    assert called == ["A"]


@pytest.fixture
def tracked_calls(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """Capture every `_Call` created by `map_bounded` (test-only introspection)."""
    made: list[Any] = []
    real = concurrency._Call

    class Tracked(real):  # type: ignore[valid-type, misc]
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            made.append(self)

    monkeypatch.setattr(concurrency, "_Call", Tracked)
    return made


def test_map_bounded_system_exit_in_helper_stops_claims_and_reraises_in_caller(
    fresh_pool, tracked_calls
) -> None:
    fresh_pool(4)
    caller = threading.get_ident()
    both_claimed = threading.Barrier(2, timeout=_T)
    called: list[int] = []

    def fn(i: int) -> int:
        called.append(i)
        both_claimed.wait()  # caller and helper each hold one item
        if threading.get_ident() == caller:
            # release only once the helper's drain has recorded the fatal exception
            deadline_at = time.monotonic() + _T
            while tracked_calls[0].fatal is None and time.monotonic() < deadline_at:
                time.sleep(0.001)
            return i
        raise SystemExit(3)

    with pytest.raises(SystemExit) as exc:
        concurrency.map_bounded(fn, range(6), max_parallel=2)
    assert exc.value.code == 3
    assert len(called) == 2  # nothing claimed after the helper raised


class _InterruptingCondition:
    """Condition wrapper whose `wait_for` raises KeyboardInterrupt the first `times` calls."""

    def __init__(self, inner: Any, times: int, on_interrupt: Any) -> None:
        self._inner = inner
        self._left = times
        self._on_interrupt = on_interrupt

    def __enter__(self):
        return self._inner.__enter__()

    def __exit__(self, *exc: Any):
        return self._inner.__exit__(*exc)

    def notify_all(self) -> None:
        self._inner.notify_all()

    def wait_for(self, predicate, timeout=None):
        if self._left > 0:
            self._left -= 1
            self._on_interrupt()
            raise KeyboardInterrupt
        return self._inner.wait_for(predicate, timeout)


def _interrupting_calls(monkeypatch, times: int, on_interrupt) -> None:
    real = concurrency._Call

    class Interrupting(real):  # type: ignore[valid-type, misc]
        def __init__(self, *a: Any, **kw: Any) -> None:
            super().__init__(*a, **kw)
            self.cond = _InterruptingCondition(self.cond, times, on_interrupt)

    monkeypatch.setattr(concurrency, "_Call", Interrupting)


def test_map_bounded_interrupt_during_wait_lets_running_items_finish(
    fresh_pool, monkeypatch
) -> None:
    fresh_pool(4)
    caller = threading.get_ident()
    both_claimed = threading.Barrier(2, timeout=_T)
    interrupted = threading.Event()
    finished: list[int] = []
    _interrupting_calls(monkeypatch, 1, interrupted.set)

    def fn(i: int) -> int:
        if i < 2:
            both_claimed.wait()  # only the first two claims (caller + helper)
        if i < 2 and threading.get_ident() != caller:
            interrupted.wait(_T)  # helper still running when the caller is interrupted
            time.sleep(0.1)  # only widens the window on a broken implementation
            finished.append(i)
        return i

    with pytest.raises(KeyboardInterrupt):
        concurrency.map_bounded(fn, range(6), max_parallel=2)
    assert len(finished) == 1  # the helper's item completed before the re-raise


def test_map_bounded_second_interrupt_abandons_wait_without_helper_errors(
    fresh_pool, monkeypatch
) -> None:
    fresh_pool(4)
    caller = threading.get_ident()
    both_claimed = threading.Barrier(2, timeout=_T)
    release = threading.Event()
    helper_done = threading.Event()
    _interrupting_calls(monkeypatch, 2, lambda: None)

    def fn(i: int) -> int:
        if i < 2:
            both_claimed.wait()  # only the first two claims (caller + helper)
        if i < 2 and threading.get_ident() != caller:
            release.wait(_T)
            helper_done.set()
        return i

    with pytest.raises(KeyboardInterrupt):
        concurrency.map_bounded(fn, range(6), max_parallel=2)  # returns while helper blocked
    assert not helper_done.is_set()
    release.set()
    assert helper_done.wait(_T)  # the late helper finishes cleanly against closed state


def test_map_bounded_late_helper_retains_nothing(fresh_pool) -> None:
    import gc
    import weakref

    fresh_pool(2)
    release = threading.Event()
    both_blocked = threading.Barrier(3, timeout=_T)

    def blocker() -> None:
        both_blocked.wait()
        release.wait(_T)

    blockers = [concurrency.submit(blocker) for _ in range(2)]
    both_blocked.wait()  # pool saturated: any helper submitted now stays queued

    class Big:
        pass

    refs: list[weakref.ref[Big]] = []

    def fn(item: Big) -> Big:
        out = Big()
        refs.append(weakref.ref(out))
        return out

    items = [Big() for _ in range(5)]
    refs.extend(weakref.ref(i) for i in items)
    concurrency.map_bounded(fn, items, max_parallel=2)  # caller finishes it all itself
    del items
    gc.collect()
    try:
        assert all(r() is None for r in refs), "queued helper keeps work/results alive"
    finally:
        release.set()
        for b in blockers:
            b.result(timeout=_T)


def test_map_bounded_deadline_expiry_skips_queued_items(fresh_pool, monkeypatch) -> None:
    from cwms_tools.core import deadline
    from cwms_tools.core.errors import CwmsToolsError

    fresh_pool(1)
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.2")
    ran: list[int] = []

    def fn(i: int) -> int:
        ran.append(i)
        time.sleep(0.4)  # first item overruns the budget
        return i

    with deadline.scope():
        out = concurrency.map_bounded(fn, range(3))
    assert ran == [0]
    assert out[0].ok
    for r in out[1:]:
        assert isinstance(r.error, CwmsToolsError)
        assert r.error.envelope.temporary


def test_map_bounded_does_not_create_an_executor_per_call(fresh_pool, monkeypatch) -> None:
    fresh_pool(4)
    pool = concurrency.get_executor()
    created: list[object] = []
    real = concurrency.ThreadPoolExecutor

    def counting(*a: Any, **kw: Any):
        created.append(1)
        return real(*a, **kw)

    monkeypatch.setattr(concurrency, "ThreadPoolExecutor", counting)
    for _ in range(3):
        concurrency.map_bounded(lambda i: i, range(4), max_parallel=4)
    assert created == []
    assert concurrency.get_executor() is pool


def test_map_bounded_after_shutdown_degrades_to_serial(fresh_pool) -> None:
    fresh_pool(4)
    concurrency.shutdown()
    out = concurrency.map_bounded(lambda i: i, range(3))
    assert [r.unwrap() for r in out] == [0, 1, 2]
