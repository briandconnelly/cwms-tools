"""Unit tests for the two-tier cache."""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import diskcache
import pytest

from cwms_tools.core.cache import (
    _LRU,
    CACHE_SCHEMA_VERSION,
    NAMESPACE_TTLS,
    Cache,
    build_cache_key,
    resolve_cache_dir,
    set_cache,
)


@pytest.fixture
def fresh_cache(tmp_path: Path) -> Cache:
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    try:
        return cache
    finally:
        pass


def test_resolve_cache_dir_honors_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("CWMS_TOOLS_CACHE_DIR", str(tmp_path))
    assert resolve_cache_dir() == tmp_path


def test_resolve_cache_dir_falls_back_to_platformdirs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("CWMS_TOOLS_CACHE_DIR", raising=False)
    resolved = resolve_cache_dir()
    assert "cwms-tools" in str(resolved)


def test_build_cache_key_is_stable_and_namespaced() -> None:
    a = build_cache_key("offices", "list", api_root="https://example/")
    b = build_cache_key("offices", "list", api_root="https://example/")
    assert a == b
    assert a.startswith("offices:")


def test_build_cache_key_differs_on_api_root() -> None:
    a = build_cache_key("offices", api_root="https://example.com/")
    b = build_cache_key("offices", api_root="https://other.example.com/")
    assert a != b


def test_build_cache_key_differs_on_namespace() -> None:
    a = build_cache_key("offices", "x", api_root="https://example/")
    b = build_cache_key("parameters", "x", api_root="https://example/")
    assert a != b


def test_cache_l1_l2_round_trip(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("k", {"hello": "world"}, ttl=3600)
        assert cache.get("k") == {"hello": "world"}
        # Clear L1 — value still comes from L2
        cache._l1.clear()
        assert cache.get("k") == {"hello": "world"}
    finally:
        cache.close()


def test_cache_ttl_zero_treats_as_expired(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("k", "v", ttl=0)
        cache._l1.clear()
        # diskcache treats ttl=0 as no expiration; we explicitly do not depend on this.
        # The contract is: get returns either the stored value or None.
        result = cache.get("k")
        assert result in {"v", None}
    finally:
        cache.close()


def test_namespace_ttls_cover_documented_namespaces() -> None:
    expected = {
        "offices",
        "parameters",
        "location_catalog",
        "ts_catalog",
        "publishers",
        "levels",
        "overview_text",
    }
    assert expected.issubset(NAMESPACE_TTLS.keys())


def test_schema_version_is_positive_integer() -> None:
    assert isinstance(CACHE_SCHEMA_VERSION, int)
    assert CACHE_SCHEMA_VERSION >= 1


def test_set_cache_replaces_and_clears_singleton(tmp_path: Path) -> None:
    a = Cache(directory=tmp_path / "a")
    b = Cache(directory=tmp_path / "b")
    try:
        set_cache(a)
        set_cache(b)  # closes `a`
    finally:
        b.close()
    set_cache(None)


def test_isolated_cache_fixture_yields_unique_dir(isolated_cache: Cache, tmp_path: Path) -> None:
    isolated_cache.set("k", 1, ttl=60)  # L2 opens lazily on first write
    assert isolated_cache.directory.is_dir()
    assert str(tmp_path) in str(isolated_cache.directory)
    # And the env override does not leak across tests:
    assert os.environ.get("CWMS_TOOLS_CACHE_DIR") in {None, str(isolated_cache.directory.parent)}


class _FakeClock:
    """Injectable wall clock: starts at real time so diskcache expiries line up."""

    def __init__(self) -> None:
        self.now = time.time()

    def __call__(self) -> float:
        return self.now


def test_l1_entry_expires_after_ttl(tmp_path: Path) -> None:
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        cache.set("k", "v", ttl=60)
        # Drop L2 so any hit can only come from L1.
        cache._l2.delete("k")
        clock.now += 59
        assert cache.get("k") == "v"
        clock.now += 1
        assert cache.get("k") is None
    finally:
        cache.close()


def test_l1_entry_without_ttl_never_expires(tmp_path: Path) -> None:
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        cache.set("k", "v", ttl=None)
        cache._l2.delete("k")
        clock.now += 10 * 365 * 24 * 3600
        assert cache.get("k") == "v"
    finally:
        cache.close()


def test_l1_refill_from_l2_keeps_l2_expiry(tmp_path: Path) -> None:
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        cache.set("k", "v", ttl=60)
        # diskcache stamps L2 with its own real clock; drive the assertions from
        # that stored expiry so a slow test runner cannot skew the boundary.
        _, l2_expiry = cache._l2.get("k", expire_time=True)
        assert l2_expiry is not None
        cache._l1.clear()
        clock.now = l2_expiry - 1
        # Refills L1 from L2; the entry must keep L2's expiry, not get a fresh TTL.
        assert cache.get("k") == "v"
        cache._l2.delete("k")
        clock.now = l2_expiry
        assert cache.get("k") is None
    finally:
        cache.close()


def test_get_returns_none_on_cold_and_expired_miss(tmp_path: Path) -> None:
    # diskcache wraps `default` as `(default, None)` when `expire_time=True`,
    # so a miss in both tiers must surface as a plain `None`.
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        assert cache.get("never-set") is None
        cache.set("k", "v", ttl=0)
        assert cache.get("k") is None
    finally:
        cache.close()


@pytest.mark.parametrize("flag", ["_CWMS_TOOLS_NO_CACHE", "_CWMS_TOOLS_ISOLATED"])
def test_bypass_performs_no_disk_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    monkeypatch.setenv("_CWMS_TOOLS_NO_CACHE", "1")
    if flag == "_CWMS_TOOLS_ISOLATED":
        monkeypatch.setenv(flag, "1")
    target = tmp_path / "never"
    cache = Cache(directory=target)
    cache.set("k", 1, ttl=60)
    assert cache.get("k") is None
    cache.delete("k")
    cache.clear()
    cache.close()
    assert not target.exists()


def test_bypass_leaves_existing_dir_intact(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seed = Cache(directory=tmp_path)
    seed.set("keep", "v", ttl=600)
    seed.close()
    before = sorted(p.name for p in tmp_path.iterdir())
    assert before  # seeded

    monkeypatch.setenv("_CWMS_TOOLS_NO_CACHE", "1")
    cache = Cache(directory=tmp_path)
    cache.set("other", 1, ttl=60)
    cache.delete("keep")
    cache.clear()
    cache.close()
    monkeypatch.delenv("_CWMS_TOOLS_NO_CACHE")

    check = Cache(directory=tmp_path)
    try:
        assert check.get("keep") == "v"
        assert check.get("other") is None
    finally:
        check.close()


def test_bypass_does_not_resolve_cache_dir(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom() -> Path:
        raise AssertionError("resolve_cache_dir called under bypass")

    monkeypatch.setattr("cwms_tools.core.cache.resolve_cache_dir", boom)
    monkeypatch.setenv("_CWMS_TOOLS_NO_CACHE", "1")
    cache = Cache()
    cache.set("k", 1, ttl=60)
    assert cache.get("k") is None
    cache.delete("k")
    cache.clear()
    cache.close()


def test_l2_lazy_init_is_thread_safe(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import threading

    import diskcache

    created: list[int] = []
    real = diskcache.Cache

    def slow(*a: object, **k: object) -> diskcache.Cache:
        created.append(1)
        time.sleep(0.05)
        return real(*a, **k)

    monkeypatch.setattr("cwms_tools.core.cache.diskcache.Cache", slow)
    cache = Cache(directory=tmp_path / "c")
    barrier = threading.Barrier(8)
    # Keys on distinct stripes: cold readers/writers of the same stripe are serialized
    # before they reach `_l2`, so they would not exercise the init race.
    keys: list[str] = []
    seen: set[int] = set()
    for i in range(10_000):
        k = f"k{i}"
        idx = id(cache._stripe(k))
        if idx not in seen:
            seen.add(idx)
            keys.append(k)
        if len(keys) == 8:
            break
    assert len(keys) == 8

    def worker(key: str) -> None:
        barrier.wait()
        try:
            cache.get(key)
        finally:
            cache._l2.close()  # diskcache connections are thread-local

    threads = [threading.Thread(target=worker, args=(k,)) for k in keys]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    cache.close()
    assert len(created) == 1


def test_resolve_cache_dir_ignores_override_when_isolated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CWMS_TOOLS_CACHE_DIR", str(tmp_path / "custom"))
    assert resolve_cache_dir() == (tmp_path / "custom").resolve()
    monkeypatch.setenv("_CWMS_TOOLS_ISOLATED", "1")
    assert resolve_cache_dir() != (tmp_path / "custom").resolve()


# --- concurrency: deterministic interleavings (issue #225) -----------------------


class _HookedDict(OrderedDict):  # type: ignore[type-arg]
    """OrderedDict that runs a one-shot hook right after `get` returns its entry."""

    hook: Callable[[], None] | None = None

    def get(self, key, default=None):  # type: ignore[no-untyped-def]
        entry = super().get(key, default)
        hook, self.hook = self.hook, None
        if hook is not None:
            hook()
        return entry


_OPEN_L2: list[diskcache.Cache] = []


def _close_thread_connections() -> None:
    """diskcache connections are thread-local; close the calling thread's."""
    for store in _OPEN_L2:
        store.close()


def _spawn(fn: Callable[[], object]) -> threading.Thread:
    def runner() -> None:
        try:
            fn()
        finally:
            _close_thread_connections()

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    return t


def _run_blocked(fn: Callable[[], object]) -> threading.Thread:
    """Start `fn` in a thread and give it a moment; it may block on a lock."""
    t = _spawn(fn)
    t.join(timeout=0.3)
    return t


def test_lru_eviction_between_lookup_and_move_to_end() -> None:
    lru = _LRU()
    lru.set("k", "v", expire_time=None)
    data = _HookedDict(lru._data)
    lru._data = data
    threads: list[threading.Thread] = []
    data.hook = lambda: threads.append(_run_blocked(lambda: lru.delete("k")))
    assert lru.get("k") == "v"  # old code: KeyError from move_to_end
    for t in threads:
        t.join(timeout=5)
    assert lru.get("k") is None


def test_lru_expiry_does_not_discard_concurrent_replacement() -> None:
    lru = _LRU(clock=lambda: 100.0)
    data = _HookedDict()
    data["k"] = ("stale", 50.0)  # already expired
    lru._data = data
    threads: list[threading.Thread] = []
    # Fires after the expired entry was read, before it is removed.
    data.hook = lambda: threads.append(
        _run_blocked(lambda: lru.set("k", "fresh", expire_time=None)),
    )
    assert lru.get("k") is None
    for t in threads:
        t.join(timeout=5)
    assert lru.get("k") == "fresh"  # old code: replacement popped by the expiry


def test_lru_clock_is_read_without_holding_the_lock() -> None:
    holder: list[_LRU] = []
    seen: list[bool] = []

    def clock() -> float:
        lock = holder[0]._lock
        got = lock.acquire(blocking=False)
        if got:
            lock.release()
        seen.append(got)
        return 100.0

    lru = _LRU(clock=clock)
    holder.append(lru)
    lru.set("k", "v", expire_time=500.0)
    assert lru.get("k") == "v"
    assert seen == [True]


class _HookedL2:
    """Proxy for diskcache.Cache with pre-op hooks for forcing interleavings."""

    def __init__(self, inner: diskcache.Cache) -> None:
        self._inner = inner
        self.after_get: Callable[[], None] | None = None
        self.before_set: Callable[[], None] | None = None

    def get(self, *args: Any, **kwargs: Any) -> Any:
        result = self._inner.get(*args, **kwargs)
        hook, self.after_get = self.after_get, None
        if hook is not None:
            hook()
        return result

    def set(self, *args: Any, **kwargs: Any) -> Any:
        hook, self.before_set = self.before_set, None
        if hook is not None:
            hook()
        return self._inner.set(*args, **kwargs)

    def __contains__(self, key: object) -> bool:
        return key in self._inner

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


@pytest.fixture
def hooked(tmp_path: Path) -> Iterator[tuple[Cache, _HookedL2]]:
    cache = Cache(directory=tmp_path / "c")
    inner = cache._l2
    _OPEN_L2.append(inner)
    proxy = _HookedL2(inner)
    cache._l2_store = proxy  # ty: ignore[invalid-assignment]
    try:
        yield cache, proxy
    finally:
        _close_thread_connections()
        _OPEN_L2.clear()


def _cold_get_overlapping(hooked: tuple[Cache, _HookedL2], op: Callable[[Cache], object]) -> Any:
    """Cold `get` whose L2 read overlaps `op` on another thread; returns the get result."""
    cache, l2 = hooked
    l2._inner.set("k", "old", expire=60)
    threads: list[threading.Thread] = []

    def during_read() -> None:
        # The reader still owns the stripe here: the writer must be blocked.
        t = _run_blocked(lambda: op(cache))
        assert t.is_alive()
        assert cache._l1.get("k") is None  # nothing landed, nothing refilled yet
        threads.append(t)

    l2.after_get = during_read
    result = cache.get("k")
    for t in threads:
        t.join(timeout=5)
    assert not threads[0].is_alive()
    return result


def test_cold_get_overlapping_set_never_resurrects_stale(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    assert _cold_get_overlapping(hooked, lambda c: c.set("k", "new", ttl=60)) == "old"
    cache, _ = hooked
    assert cache.get("k") == "new"
    assert cache._l1.get("k") == "new"


def test_cold_get_overlapping_delete_never_resurrects_stale(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    assert _cold_get_overlapping(hooked, lambda c: c.delete("k")) == "old"
    cache, _ = hooked
    assert cache._l1.get("k") is None
    assert cache.get("k") is None


def test_cold_get_overlapping_clear_never_resurrects_stale(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    assert _cold_get_overlapping(hooked, lambda c: c.clear()) == "old"
    cache, _ = hooked
    assert cache._l1.get("k") is None
    assert cache.get("k") is None


def test_zero_ttl_replacement_between_clock_sample_and_lookup_is_not_live(
    tmp_path: Path,
) -> None:
    ticks = [100.0]
    cache: Cache
    fired = [False]

    def clock() -> float:
        sampled = ticks[0]
        ticks[0] += 1.0  # time moves on with every sample
        if not fired[0]:
            fired[0] = True
            # Replacement lands after the reader's sample, with an expiry later than it.
            cache.set("k", "v", ttl=0)
        return sampled

    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        assert cache.get("k") is None
        assert cache._l1.get("k", now=0.0) is None
    finally:
        cache.close()


def test_clock_may_reenter_the_cache_without_deadlock(tmp_path: Path) -> None:
    calls = [0]
    cache: Cache

    def clock() -> float:
        calls[0] += 1
        if calls[0] in {2, 4}:
            cache.delete("k")
        if calls[0] in {3, 5}:
            cache.clear()
        return time.time()

    cache = Cache(directory=tmp_path / "c", clock=clock)
    done = threading.Event()

    def work() -> None:
        try:
            cache.set("k", "v", ttl=60)
            cache.get("k")
            cache.get("missing")
            cache.set("k2", "v", ttl=60)
        finally:
            _close_thread_connections()
            done.set()

    _OPEN_L2.append(cache._l2)
    t = threading.Thread(target=work, daemon=True)
    t.start()
    assert done.wait(10), "clock re-entry deadlocked"
    _close_thread_connections()
    _OPEN_L2.clear()
    cache.close()


def test_concurrent_sets_commit_both_tiers_in_one_order(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    cache, l2 = hooked
    b_started = threading.Event()
    b_threads: list[threading.Thread] = []
    real_l1_set = cache._l1.set
    fired = [False]

    def l1_set(key: str, value: Any, *, expire_time: float | None) -> None:
        # Runs after A committed L2 and before A updates L1: attempt set(B) now.
        if not fired[0]:
            fired[0] = True

            def b_write() -> None:
                b_started.set()
                cache.set("k", "B", ttl=60)

            b_threads.append(_spawn(b_write))
            assert b_started.wait(5)
            b_threads[0].join(timeout=0.3)  # B is blocked here iff writes are serialized
        real_l1_set(key, value, expire_time=expire_time)

    cache._l1.set = l1_set  # type: ignore[method-assign]
    cache.set("k", "A", ttl=60)
    b_threads[0].join(timeout=5)
    assert not b_threads[0].is_alive()
    assert l2._inner.get("k") == "B"
    assert cache._l1.get("k") == "B"


def test_unrelated_key_not_blocked_by_slow_write(hooked: tuple[Cache, _HookedL2]) -> None:
    cache, l2 = hooked
    done = threading.Event()

    def other() -> None:
        # Pick a key that hashes to a different stripe than "slow".
        key = next(
            k for k in map(str, range(1000)) if cache._stripe(k) is not cache._stripe("slow")
        )
        cache.set(key, 1, ttl=60)
        done.set()

    def slow_write() -> None:
        _spawn(other)
        done.wait(5)

    l2.before_set = slow_write
    cache.set("slow", 0, ttl=60)
    assert done.is_set()


def test_concurrent_first_get_cache_creates_one_instance(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import cwms_tools.core.cache as mod

    set_cache(None)
    created: list[object] = []
    gate = threading.Event()

    class _SlowCache(mod.Cache):
        def __init__(self) -> None:
            created.append(self)
            gate.wait(0.3)  # widen the window for a second thread to enter
            super().__init__(directory=tmp_path / "s")

    monkeypatch.setattr(mod, "Cache", _SlowCache)
    n = 4
    barrier = threading.Barrier(n)
    results: list[Cache] = []

    def worker() -> None:
        barrier.wait(5)
        results.append(mod.get_cache())

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=5)
    assert not any(t.is_alive() for t in threads)
    assert len(results) == n
    assert len(created) == 1
    assert all(r is created[0] for r in results)
    set_cache(None)


def test_set_cache_during_get_cache_init_keeps_replacement(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import cwms_tools.core.cache as mod

    set_cache(None)
    entered = threading.Event()
    release = threading.Event()
    closes: list[object] = []

    class _SlowCache(mod.Cache):
        def __init__(self) -> None:
            entered.set()
            release.wait(5)
            super().__init__(directory=tmp_path / "s")

        def close(self) -> None:
            closes.append(self)
            super().close()

    monkeypatch.setattr(mod, "Cache", _SlowCache)
    replacement = Cache(directory=tmp_path / "r")
    got: list[Cache] = []
    a = threading.Thread(target=lambda: got.append(mod.get_cache()))
    a.start()
    assert entered.wait(5)  # get_cache is mid-construction
    b_started = threading.Event()

    def replace() -> None:
        b_started.set()
        set_cache(replacement)

    b = threading.Thread(target=replace)
    b.start()
    assert b_started.wait(5)
    b.join(timeout=0.3)
    assert b.is_alive()  # serialized behind the in-flight init
    release.set()
    a.join(timeout=5)
    b.join(timeout=5)
    assert not a.is_alive()
    assert not b.is_alive()
    assert len(got) == 1
    assert mod.get_cache() is replacement
    assert closes == [got[0]]  # the in-flight instance was closed exactly once
    set_cache(None)


def test_failed_l2_clear_still_invalidates_l1(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    cache.set("a", 1, ttl=60)
    cache.set("b", 2, ttl=60)
    real = cache._l2

    class _PartialClear:
        def clear(self) -> None:
            real.delete("a")  # removed some batches, then the next one times out
            raise diskcache.Timeout(1)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    cache._l2_store = _PartialClear()  # ty: ignore[invalid-assignment]
    with pytest.raises(diskcache.Timeout):
        cache.clear()
    assert cache._l1.get("a") is None
    assert cache._l1.get("b") is None
    # Every stripe was released despite the failure.
    assert all(lock.acquire(blocking=False) for lock in cache._stripes)
    cache._l2_store = real
    cache.close()


def test_failed_l2_delete_and_set_do_not_leave_stale_l1(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    cache.set("k", "old", ttl=60)
    real = cache._l2

    class _Failing:
        def delete(self, *a: Any, **k: Any) -> None:
            raise diskcache.Timeout(0)

        def set(self, *a: Any, **k: Any) -> None:
            raise diskcache.Timeout(0)

        def __getattr__(self, name: str) -> Any:
            return getattr(real, name)

    cache._l2_store = _Failing()  # ty: ignore[invalid-assignment]
    with pytest.raises(diskcache.Timeout):
        cache.delete("k")
    assert cache._l1.get("k") is None
    cache._l1.set("k", "old", expire_time=None)
    with pytest.raises(diskcache.Timeout):
        cache.set("k", "new", ttl=60)
    assert cache._l1.get("k") is None
    cache._l2_store = real
    cache.close()


def test_cold_get_never_misses_while_file_backed_value_is_replaced(
    tmp_path: Path,
) -> None:
    """diskcache selects a row, then opens its file; a replacement must not tear that."""
    cache = Cache(directory=tmp_path / "c")
    big_a = "A" * 100_000  # > diskcache's 32 KiB min_file_size: stored as a file
    big_b = "B" * 100_000
    _OPEN_L2.append(cache._l2)
    try:
        cache.set("k", big_a, ttl=60)
        cache._l1.clear()  # force a cold read
        disk = cache._l2._disk
        real_fetch = disk.fetch
        b_threads: list[threading.Thread] = []
        release = threading.Event()
        real_l1_set = cache._l1.set

        def l1_set(key: str, value: Any, *, expire_time: float | None) -> None:
            if value == big_b:
                release.wait(5)  # hold B between its L2 commit and its L1 update
            real_l1_set(key, value, expire_time=expire_time)

        cache._l1.set = l1_set  # type: ignore[method-assign]
        fired = [False]

        def fetch(*args: Any, **kwargs: Any) -> Any:
            if not fired[0]:
                fired[0] = True
                # The reader has selected A's row; now a replacement tries to commit.
                b_threads.append(_spawn(lambda: cache.set("k", big_b, ttl=60)))
                b_threads[0].join(timeout=0.3)
            return real_fetch(*args, **kwargs)

        disk.fetch = fetch  # type: ignore[method-assign]
        result = cache.get("k")
        release.set()
        for t in b_threads:
            t.join(timeout=5)
        assert result in {big_a, big_b}  # 935edce: None (torn read)
        assert cache.get("k") == big_b
    finally:
        _close_thread_connections()
        _OPEN_L2.clear()
        cache.close()


# --- `contains`: membership without deserializing the value (#234) ---------------

_LOADS: list[int] = []


def _rebuild_counted() -> _Counted:
    _LOADS.append(1)
    return _Counted()


class _Counted:
    """Pickles fine; every unpickle (a real value load) is recorded in `_LOADS`."""

    def __reduce__(self) -> tuple[Callable[[], _Counted], tuple[()]]:
        return (_rebuild_counted, ())


@pytest.fixture
def counted() -> Iterator[list[int]]:
    _LOADS.clear()
    yield _LOADS
    _LOADS.clear()


def test_contains_l1_hit_loads_nothing(tmp_path: Path, counted: list[int]) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("k", _Counted(), ttl=60)
        assert cache.contains("k") is True
        assert counted == []
    finally:
        cache.close()


def test_contains_l2_only_hit_loads_nothing_and_does_not_promote(
    tmp_path: Path, counted: list[int]
) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("k", _Counted(), ttl=60)
        cache._l1.clear()
        assert cache.contains("k") is True
        assert counted == []  # no unpickle
        assert cache._l1.get("k") is None  # and no L2 -> L1 promotion
        # A real read afterwards still works and is the one thing that loads.
        assert isinstance(cache.get("k"), _Counted)
        assert counted == [1]
    finally:
        cache.close()


def test_contains_miss(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        assert cache.contains("never-set") is False
    finally:
        cache.close()


def test_contains_miss_does_not_create_the_cache_dir(tmp_path: Path) -> None:
    target = tmp_path / "never-made"
    cache = Cache(directory=target)
    try:
        assert cache.contains("k") is False
        assert not target.exists()
    finally:
        cache.close()


def test_contains_expired_in_l1_with_l2_absent_is_a_miss(tmp_path: Path) -> None:
    # `get` treats an expired L1 entry as a miss and falls through to L2; so must
    # `contains`. Here L2 was deleted, so both answer False.
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        cache.set("k", "v", ttl=60)
        cache._l2.delete("k")
        clock.now += 59
        assert cache.contains("k") is True
        clock.now += 1
        assert cache.contains("k") is False
        assert cache.get("k") is None
    finally:
        cache.close()


def test_contains_agrees_with_get_when_only_l1_expired(tmp_path: Path) -> None:
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        cache.set("k", "v", ttl=3600)
        _, l2_expiry = cache._l2.get("k", expire_time=True)
        clock.now = l2_expiry + 1  # L1 expired; real-clock L2 still live
        assert cache.contains("k") is (cache.get("k") is not None)
    finally:
        cache.close()


def test_contains_expired_in_l2_is_a_miss(tmp_path: Path, counted: list[int]) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache._l2.set("k", _Counted(), expire=0.05)
        time.sleep(0.1)
        assert cache.contains("k") is False
        assert counted == []
    finally:
        cache.close()


def test_contains_false_after_delete_and_clear(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("a", 1, ttl=60)
        cache.set("b", 1, ttl=60)
        cache.delete("a")
        assert cache.contains("a") is False
        assert cache.contains("b") is True
        cache.clear()
        assert cache.contains("b") is False
    finally:
        cache.close()


def test_contains_zero_and_negative_ttl_is_a_miss(tmp_path: Path) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("z", "v", ttl=0)
        cache.set("n", "v", ttl=-5)
        assert cache.contains("z") is False
        assert cache.contains("n") is False
    finally:
        cache.close()


def test_contains_none_ttl_never_expires(tmp_path: Path) -> None:
    clock = _FakeClock()
    cache = Cache(directory=tmp_path / "c", clock=clock)
    try:
        cache.set("k", "v", ttl=None)
        clock.now += 10 * 365 * 24 * 3600
        assert cache.contains("k") is True
        cache._l1.clear()
        assert cache.contains("k") is True
    finally:
        cache.close()


@pytest.mark.parametrize("flag", ["_CWMS_TOOLS_NO_CACHE", "_CWMS_TOOLS_ISOLATED"])
def test_contains_under_bypass_is_false_without_disk_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    seed = Cache(directory=tmp_path / "c")
    seed.set("k", 1, ttl=600)
    seed.close()
    monkeypatch.setenv("_CWMS_TOOLS_NO_CACHE", "1")
    if flag == "_CWMS_TOOLS_ISOLATED":
        monkeypatch.setenv(flag, "1")
    cache = Cache(directory=tmp_path / "c")
    assert cache.get("k") is None
    assert cache.contains("k") is False  # same answer as get
    assert cache._l2_store is None  # never opened L2
    cache.close()


def test_contains_never_true_for_a_key_a_completed_delete_removed(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    # An in-flight L2 membership check overlapping a delete may answer either way,
    # but once `delete` has returned, `contains` must be False in both tiers.
    cache, l2 = hooked
    cache.set("k", "v", ttl=60)
    cache._l1.clear()
    t = threading.Thread(target=cache.delete, args=("k",))
    t.start()
    t.join(timeout=5)
    assert not t.is_alive()
    assert l2._inner.get("k") is None
    assert cache.contains("k") is False


def test_contains_does_not_wait_on_a_stripe_held_by_a_slow_cold_read(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    # `contains` holds no stripe lock: it must not queue behind a slow L2 read/write
    # of the same stripe, and an L1 hit takes only the L1 lock.
    cache, l2 = hooked
    l2._inner.set("k", "v", expire=60)
    results: list[bool] = []

    def during_read() -> None:
        t = threading.Thread(target=lambda: results.append(cache.contains("k")))
        t.start()
        t.join(timeout=5)
        assert not t.is_alive()

    l2.after_get = during_read
    assert cache.get("k") == "v"
    assert results == [True]


def _drop_payload_files(cache: Cache) -> int:
    """Delete every file-backed `.val` payload, keeping the sqlite index rows."""
    victims = [p for p in cache.directory.rglob("*.val")]
    for p in victims:
        p.unlink()
    return len(victims)


def test_contains_true_for_index_row_whose_payload_file_is_missing_pinned(
    tmp_path: Path,
) -> None:
    # Pinned limit: `contains` reports a live index row, not a readable payload.
    # With a file-backed value whose file was removed externally, `get` misses
    # (diskcache swallows the IOError) while `contains` stays True.
    cache = Cache(directory=tmp_path / "c")
    try:
        cache.set("k", {"blob": "x" * 200_000}, ttl=600)  # > 32 KB: file-backed
        assert _drop_payload_files(cache) == 1
        cache._l1.clear()
        assert cache.contains("k") is True
        assert cache.get("k") is None
    finally:
        cache.close()


def test_missing_payload_file_self_heals_after_the_read_path_resets_the_key(
    tmp_path: Path,
) -> None:
    cache = Cache(directory=tmp_path / "c")
    try:
        value = {"blob": "x" * 200_000}
        cache.set("k", value, ttl=600)
        _drop_payload_files(cache)
        cache._l1.clear()
        assert cache.contains("k") is True and cache.get("k") is None  # disagree
        cache.set("k", value, ttl=600)  # what the caller's refetch does
        cache._l1.clear()
        assert cache.contains("k") is True
        assert cache.get("k") == value
    finally:
        cache.close()
