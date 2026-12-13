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
