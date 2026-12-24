"""Two-tier cache facade: in-process LRU (L1) over a diskcache store (L2).

Disk location resolves via `platformdirs.user_cache_dir`, overridable by
`CWMS_TOOLS_CACHE_DIR`. Cache keys include the cwms-python installed version
and a cwms-tools cache-schema version so library upgrades invalidate cleanly
without manual purges.
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
import zlib
from collections import OrderedDict
from contextlib import ExitStack, suppress
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

import diskcache
from platformdirs import user_cache_dir

if TYPE_CHECKING:
    from collections.abc import Callable

# Bump this when the cached payload schema changes in a backwards-incompatible way.
# v2: ts catalog now requires include_extents=True; enrich_locations dedupes by name.
# v3: drop catalog/level entries cached from empty bodies before #152.
# v4: drop catalogs merged from CDA's unreliable catalog pages.
CACHE_SCHEMA_VERSION: Final[int] = 4

_L1_MAX_ENTRIES: Final[int] = 1024


# Namespace → TTL in seconds. Mirrors the plan's "Caching" table.
NAMESPACE_TTLS: Final[dict[str, int]] = {
    "offices": 7 * 24 * 3600,
    "parameters": 7 * 24 * 3600,
    "location_catalog": 6 * 3600,
    "ts_catalog": 6 * 3600,
    "publishers": 24 * 3600,
    "levels": 24 * 3600,
    "overview_text": 365 * 24 * 3600,  # bundled; effectively never refetched
}


def _cwms_python_version() -> str:
    try:
        return version("cwms-python")
    except PackageNotFoundError:  # pragma: no cover - install-time issue
        return "unknown"


def resolve_cache_dir() -> Path:
    """Resolve the on-disk cache directory, honoring `CWMS_TOOLS_CACHE_DIR`.

    Under `--isolated` (`_CWMS_TOOLS_ISOLATED=1`) the override is ignored.
    """
    override = os.environ.get("CWMS_TOOLS_CACHE_DIR")
    if override and os.environ.get("_CWMS_TOOLS_ISOLATED") != "1":
        return Path(override).expanduser().resolve()
    return Path(user_cache_dir("cwms-tools", "cwms-tools"))


def _stable_key_part(value: Any) -> str:
    """Hash-friendly canonical form of any JSON-serializable value."""
    return json.dumps(value, sort_keys=True, default=str)


def build_cache_key(
    namespace: str,
    *parts: Any,
    api_root: str,
) -> str:
    """Build a versioned cache key.

    Includes the cwms-tools cache-schema version, the installed cwms-python
    version, and the configured API root so root-switches and dependency bumps
    invalidate cleanly.
    """
    payload = {
        "schema": CACHE_SCHEMA_VERSION,
        "cwms_python": _cwms_python_version(),
        "api_root": api_root,
        "namespace": namespace,
        "parts": [_stable_key_part(p) for p in parts],
    }
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    digest = hashlib.sha256(raw).hexdigest()[:32]
    return f"{namespace}:{digest}"


class _LRU:
    """Tiny thread-safe in-process LRU used as the L1 tier.

    Each entry carries an absolute expiry on the same wall clock diskcache uses
    (`None` = never expires), so a long-running process honors namespace TTLs
    without waiting for a restart or an LRU eviction.

    Every operation holds one short in-memory lock that is a leaf in the lock order
    (never held across I/O or while calling out), so lookup + recency bump + expiry
    removal are atomic. The clock is never called under the lock: callers pass the
    time they sampled, or `get` samples it before locking.
    """

    def __init__(
        self,
        max_entries: int = _L1_MAX_ENTRIES,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self._max = max_entries
        self._clock = clock
        self._lock = threading.Lock()
        self._data: OrderedDict[str, tuple[Any, float | None]] = OrderedDict()

    def get(self, key: str, *, now: float | None = None) -> Any | None:
        if now is None:
            now = self._clock()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None
            value, expire_time = entry
            # Same boundary as diskcache: an entry is live only while expire_time > now.
            if expire_time is not None and expire_time <= now:
                self._data.pop(key, None)
                return None
            self._data.move_to_end(key)
            return value

    def contains(self, key: str, *, now: float) -> bool:
        """Liveness check for `key` at `now`: no recency bump, never returns the value.

        An expired entry is dropped, exactly as `get` does.
        """
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return False
            expire_time = entry[1]
            if expire_time is not None and expire_time <= now:
                self._data.pop(key, None)
                return False
            return True

    def set(self, key: str, value: Any, *, expire_time: float | None) -> None:
        with self._lock:
            if key in self._data:
                self._data.move_to_end(key)
            self._data[key] = (value, expire_time)
            while len(self._data) > self._max:
                self._data.popitem(last=False)

    def delete(self, key: str) -> None:
        with self._lock:
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._data.clear()


_N_STRIPES: Final[int] = 64


class Cache:
    """Two-tier cache facade. Pass-through `use_cache=False` honored at call sites.

    Coherence guarantee, for threads sharing one `Cache` instance (not for separate
    processes sharing a directory: L1 is per process):

    * An L1 hit takes only the short L1 lock; no stripe lock, no disk I/O.
    * Everything that touches L2 holds the key's stripe lock (1 of 64, chosen by
      key hash): `set`, `delete`, an L1-miss read in `get` (re-check L1, read L2,
      refill L1), and `clear` (all stripes, entered in index order). Under a stripe
      lock L1 and L2 agree for that key, so a cold read never sees a torn file
      replacement, never refills L1 with a stale value over a newer write, delete or
      clear, and a value returned by one `get` is never followed by an older one.
    * Writers commit L2 first, then L1. Per key, operations therefore take effect in
      stripe-lock order in both tiers. A hit on the old L1 value while a writer is
      between its two commits is a valid ordering (the write has not returned).
    * `contains` (membership without loading the value) takes no stripe lock; see its
      docstring for why that preserves the guarantees above.
    * Cost: a slow disk operation blocks other cold reads and writes of keys in the
      same stripe, and `clear` blocks every cold read and write. L1 hits and keys in
      other stripes are unaffected.
    * If L2 raises mid-operation, L1 is invalidated for the affected key(s) (all keys
      for `clear`, which may have removed only some L2 batches) before the exception
      propagates, so L1 never serves a value L2 no longer holds. A failed `set` leaves
      the key absent from L1 (L2 may still hold its previous value).
    * Clock: the injected clock is sampled once per public operation, before any
      lock is taken, so it never runs under a lock and may itself call the cache.
      L1 expiry uses that sample; diskcache stamps and checks L2 expiry with its own
      later reads of the wall clock. The tiers therefore sample time independently,
      and a write delayed behind a stripe can leave the two expiries differing by up
      to the wait. TTLs here are hours, so this is immaterial; no operation-start
      deadline is promised. A non-positive TTL is never published to L1.
    * Payload contract: values must be inert, picklable plain data (dicts, lists,
      strings, numbers, `None`) whose pickling, unpickling and finalization never
      call back into this cache. diskcache pickles and unpickles under a stripe
      lock, and dropping an evicted value can run its finalizer under the L1 lock,
      so a value whose hooks re-entered the cache could deadlock. (Current callers
      store JSON-derived dicts, lists and strings only.)

    Lock order (acquire left to right; never the reverse): stripe lock(s) -> L1 lock
    or `_l2_lock` (leaf locks, never held together; no injected callback runs under them). `clear`
    takes all stripes in index order. `close` takes only `_l2_lock`. The module
    `_state_lock` is outermost and is only held around `Cache()` construction and
    `close()`; no code holding a stripe lock takes it.

    Single-threaded behaviour is unchanged.
    """

    def __init__(
        self,
        directory: Path | None = None,
        *,
        clock: Callable[[], float] = time.time,
    ) -> None:
        # Resolved lazily (see `directory`) so a bypassed run never resolves paths.
        self._explicit_dir = directory
        self._dir_resolved: Path | None = None
        self._l2_lock = threading.Lock()
        self._stripes = tuple(threading.Lock() for _ in range(_N_STRIPES))
        # `clock` must read the wall clock diskcache stamps expiries with; it is
        # injectable so tests can expire L1 entries without sleeping.
        self._clock = clock
        self._l1 = _LRU(clock=clock)
        # L2 opens lazily so a bypassed run (`--no-cache`/`--isolated`) never
        # creates the directory or touches disk.
        self._l2_store: diskcache.Cache | None = None

    def _stripe(self, key: str) -> threading.Lock:
        return self._stripes[zlib.crc32(key.encode("utf-8")) % _N_STRIPES]

    @staticmethod
    def _bypassed() -> bool:
        # Global bypass flag: `--no-cache` / `--isolated` on the CLI.
        return os.environ.get("_CWMS_TOOLS_NO_CACHE") == "1"

    @property
    def _dir(self) -> Path:
        if self._dir_resolved is None:
            self._dir_resolved = (
                self._explicit_dir if self._explicit_dir is not None else resolve_cache_dir()
            )
        return self._dir_resolved

    @property
    def _l2(self) -> diskcache.Cache:
        with self._l2_lock:
            if self._l2_store is None:
                self._dir.mkdir(parents=True, exist_ok=True)
                self._l2_store = diskcache.Cache(str(self._dir))
            return self._l2_store

    @property
    def directory(self) -> Path:
        return self._dir

    def get(self, key: str) -> Any | None:
        if self._bypassed():
            return None
        now = self._clock()
        hit = self._l1.get(key, now=now)
        if hit is not None:
            return hit
        with self._stripe(key):
            # Re-check: another thread may have filled L1 while we waited.
            hit = self._l1.get(key, now=now)
            if hit is not None:
                return hit
            # Refill L1 with L2's absolute expiry, not a fresh TTL.
            value, expire_time = self._l2.get(key, default=None, expire_time=True)
            if value is not None:
                self._l1.set(key, value, expire_time=expire_time)
            return value

    def contains(self, key: str) -> bool:
        """True iff `get(key)` would find a live entry, without loading the value.

        For presence probes (#234): an L2-only hit answers from diskcache's index
        (`key in cache` runs one indexed SELECT, no unpickle) and does not refill L1,
        so a later real `get` is still what pays for the load. Bypass answers False
        like `get`. A stored `None` counts as present here; `get` would report it as a
        miss, but callers never store `None`. A positive answer means the index holds a
        live row, not that the payload is readable: if a file-backed value's file was
        removed outside this process, `contains` is True while `get` misses (diskcache
        swallows the IOError). That needs external damage to the cache directory, costs
        one extra fetch per damaged key, and heals itself because the fetch re-sets it.

        Takes no stripe lock, only the L1 lock on the L1 check. That is sound because
        writers commit L2 before L1: once `delete`/`clear`/`set` has returned, both
        tiers agree, so a completed `delete` or `clear` is never followed by True. A
        probe racing an in-flight writer may see either side, a valid ordering since
        that write has not returned. It never waits behind a slow disk operation.
        """
        if self._bypassed():
            return False
        if self._l1.contains(key, now=self._clock()):
            return True
        if self._l2_store is None and not self._dir.exists():
            return False
        return key in self._l2

    def set(self, key: str, value: Any, *, ttl: int | None) -> None:
        if self._bypassed():
            return
        expire_time = None if ttl is None else self._clock() + ttl
        with self._stripe(key):
            try:
                self._l2.set(key, value, expire=ttl)
            except BaseException:
                # L2 outcome unknown: drop any L1 copy rather than keep a stale one.
                self._l1.delete(key)
                raise
            if ttl is not None and ttl <= 0:
                # Never publish an already-expired entry as live in L1.
                self._l1.delete(key)
            else:
                self._l1.set(key, value, expire_time=expire_time)

    def delete(self, key: str) -> None:
        if self._bypassed():
            return
        with self._stripe(key):
            try:
                if self._l2_store is not None or self._dir.exists():
                    with suppress(KeyError):
                        self._l2.delete(key)
            finally:
                self._l1.delete(key)

    def clear(self) -> None:
        if self._bypassed():
            return
        # Enter every stripe in index order (deadlock-free); ExitStack unwinds any
        # partial acquisition if an exception interrupts it.
        with ExitStack() as stack:
            for lock in self._stripes:
                stack.enter_context(lock)
            try:
                if self._l2_store is not None or self._dir.exists():
                    self._l2.clear()
            finally:
                # diskcache clears in batches and may raise after removing some.
                self._l1.clear()

    def close(self) -> None:
        with self._l2_lock:
            if self._l2_store is not None:
                self._l2_store.close()
                self._l2_store = None

    def ttl_for(self, namespace: str) -> int | None:
        return NAMESPACE_TTLS.get(namespace)


# Module-level singleton state. Wrapped in a dict to keep the `global` keyword
# out of the helper functions (PLW0603) — the dict reference is constant; only
# its contents change. `_state_lock` serializes init and replacement so
# concurrent first callers share one instance and a replaced cache is closed once.
_state: dict[str, Cache | None] = {"current": None}
_state_lock = threading.Lock()


def get_cache() -> Cache:
    """Module-level cache singleton. Tests can replace via `set_cache`."""
    with _state_lock:
        cache = _state["current"]
        if cache is None:
            cache = Cache()
            _state["current"] = cache
        return cache


def set_cache(cache: Cache | None) -> None:
    """Test seam: substitute a cache (e.g. tmp_path-rooted) or clear the singleton."""
    with _state_lock:
        current = _state["current"]
        if current is not None and cache is not current:
            current.close()
        _state["current"] = cache


__all__ = [
    "CACHE_SCHEMA_VERSION",
    "NAMESPACE_TTLS",
    "Cache",
    "build_cache_key",
    "get_cache",
    "resolve_cache_dir",
    "set_cache",
]
