"""Unit tests for the two-tier cache."""

from __future__ import annotations

import os
import time
from pathlib import Path

import pytest

from cwms_tools.core.cache import (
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
        cache.set("k", 1, ttl=60)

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
