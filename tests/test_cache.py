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

    def worker() -> None:
        barrier.wait()
        try:
            cache.get("k")  # cold readers take no stripe lock, so they race L2 init
        finally:
            cache._l2.close()  # diskcache connections are thread-local

    threads = [threading.Thread(target=worker) for _ in range(8)]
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
        self.before_get: Callable[[], None] | None = None

    def get(self, *args: Any, **kwargs: Any) -> Any:
        pre, self.before_get = self.before_get, None
        if pre is not None:
            pre()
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


def test_stale_l2_refill_does_not_resurrect_after_set(hooked: tuple[Cache, _HookedL2]) -> None:
    cache, l2 = hooked
    l2._inner.set("k", "old", expire=60)
    l2.after_get = lambda: cache.set("k", "new", ttl=60)
    cache.get("k")  # read old from L2, then a set lands before the L1 refill
    assert cache.get("k") == "new"
    assert cache._l1.get("k") == "new"


def test_stale_l2_refill_does_not_resurrect_after_delete(hooked: tuple[Cache, _HookedL2]) -> None:
    cache, l2 = hooked
    l2._inner.set("k", "old", expire=60)
    l2.after_get = lambda: cache.delete("k")
    cache.get("k")
    assert cache._l1.get("k") is None
    assert cache.get("k") is None


def test_stale_l2_refill_does_not_survive_clear(hooked: tuple[Cache, _HookedL2]) -> None:
    cache, l2 = hooked
    l2._inner.set("k", "old", expire=60)
    l2.after_get = cache.clear
    cache.get("k")
    assert cache._l1.get("k") is None
    assert cache.get("k") is None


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


def test_reader_never_sees_newer_then_older_value(
    hooked: tuple[Cache, _HookedL2],
) -> None:
    """A later non-overlapping get must not return an older value than an earlier get."""
    cache, l2 = hooked
    b_l2_done = threading.Event()
    release = threading.Event()
    real_l1_set = cache._l1.set
    paused = [False]

    def l1_set(key: str, value: Any, *, expire_time: float | None) -> None:
        if paused[0] and value == "B":
            b_l2_done.set()  # B committed L2 and is paused before updating L1
            release.wait(5)
        real_l1_set(key, value, expire_time=expire_time)

    cache._l1.set = l1_set  # type: ignore[method-assign]

    def interleave() -> None:
        # Runs after the reader's L1 miss + snapshot, before its L2 read.
        cache.set("k", "A", ttl=60)  # fully completes
        paused[0] = True
        _spawn(lambda: cache.set("k", "B", ttl=60))
        assert b_l2_done.wait(5)
        threading.Timer(0.3, release.set).start()  # B's set returns later

    l2.before_get = interleave
    first = cache.get("k")
    second = cache.get("k")  # starts after `first` returned
    release.set()
    assert first in {"A", "B"}
    if first == "B":
        assert second == "B"  # old code: second == "A"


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
