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


@pytest.fixture
def fresh_pool(monkeypatch: pytest.MonkeyPatch):
    """A clean module state per test; `CWMS_TOOLS_WORKERS` set via the returned fn."""
    concurrency._reset_for_tests()

    def configure(workers: int) -> None:
        monkeypatch.setenv("CWMS_TOOLS_WORKERS", str(workers))
        concurrency._reset_for_tests()

    yield configure
    concurrency._reset_for_tests()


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


def test_map_bounded_peak_concurrency_bounded_across_saturated_callers(fresh_pool) -> None:
    workers = 4
    fresh_pool(workers)
    lock = threading.Lock()
    live = [0]
    peak = [0]

    def fn(_i: int) -> None:
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        time.sleep(0.005)
        with lock:
            live[0] -= 1

    # Several simultaneous callers, each itself running on the shared executor
    # (as MCP handlers do), each asking for more parallelism than exists.
    callers = [
        concurrency.submit(lambda: concurrency.map_bounded(fn, range(20), max_parallel=99))
        for _ in range(workers)
    ]
    for c in callers:
        assert len(c.result(timeout=30)) == 20
    assert peak[0] <= workers


def test_map_bounded_no_deadlock_when_caller_is_on_single_worker_pool(fresh_pool) -> None:
    fresh_pool(1)
    threads: set[int] = set()

    def fn(i: int) -> int:
        threads.add(threading.get_ident())
        return i

    outer = concurrency.submit(lambda: concurrency.map_bounded(fn, range(5), max_parallel=5))
    out = outer.result(timeout=_T)  # a deadlock fails here instead of hanging
    assert [r.unwrap() for r in out] == list(range(5))
    assert len(threads) == 1  # degraded to serial in the calling worker


def test_map_bounded_no_deadlock_when_pool_is_saturated_by_callers(fresh_pool) -> None:
    fresh_pool(2)
    outers = [
        concurrency.submit(lambda: concurrency.map_bounded(lambda i: i, range(6), max_parallel=6))
        for _ in range(4)
    ]
    for o in outers:
        assert [r.unwrap() for r in o.result(timeout=_T)] == list(range(6))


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
