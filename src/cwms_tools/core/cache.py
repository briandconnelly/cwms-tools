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
CACHE_SCHEMA_VERSION: Final[int] = 3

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

    Every operation holds one short in-memory lock (never held across I/O), so
    lookup + recency bump + expiry removal are atomic. `generation` increments on
    every mutation (set/delete/clear); `set_if_generation` lets a reader commit a
    refill only if nothing was written since it started reading the slower tier.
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
        self._generation = 0
        self._data: OrderedDict[str, tuple[Any, float | None]] = OrderedDict()

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def get(self, key: str) -> Any | None:
        return self.lookup(key)[0]

    def lookup(self, key: str) -> tuple[Any | None, int]:
        """Atomic `get` that also returns the generation observed with the result."""
        # Read the clock before taking the (non-reentrant) lock so an injected
        # clock can never deadlock or block other threads while the lock is held.
        now = self._clock()
        with self._lock:
            entry = self._data.get(key)
            if entry is None:
                return None, self._generation
            value, expire_time = entry
            # Same boundary as diskcache: an entry is live only while expire_time > now.
            if expire_time is not None and expire_time <= now:
                self._data.pop(key, None)
                return None, self._generation
            self._data.move_to_end(key)
            return value, self._generation

    def _set_locked(self, key: str, value: Any, expire_time: float | None) -> None:
        self._generation += 1
        if key in self._data:
            self._data.move_to_end(key)
        self._data[key] = (value, expire_time)
        while len(self._data) > self._max:
            self._data.popitem(last=False)

    def set(self, key: str, value: Any, *, expire_time: float | None) -> None:
        with self._lock:
            self._set_locked(key, value, expire_time)

    def set_if_generation(
        self, key: str, value: Any, *, expire_time: float | None, generation: int
    ) -> bool:
        """Insert only if no mutation happened since `generation` was read."""
        with self._lock:
            if self._generation != generation:
                return False
            self._set_locked(key, value, expire_time)
            return True

    def delete(self, key: str) -> None:
        with self._lock:
            self._generation += 1
            self._data.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._data.clear()


_N_STRIPES: Final[int] = 64


class Cache:
    """Two-tier cache facade. Pass-through `use_cache=False` honored at call sites.

    Coherence guarantee (safe for concurrent use from many threads):

    * L1 operations are individually atomic (see `_LRU`).
    * Writers (`set`, `delete`, `clear`) commit L2 first, then L1, while holding a
      per-key stripe lock (`clear` holds every stripe). Concurrent writes to the
      same key therefore commit to both tiers in the same order, so the tiers never
      disagree about which write won. Writes to keys in different stripes do not
      block each other, and readers never take a stripe lock.
    * A `get` that misses L1 records the L1 generation atomically with the miss and
      reads L2 with no lock held. If the generation is unchanged afterwards, no
      write, delete or clear overlapped the miss: the L2 value is returned and
      refills L1. Otherwise the read is retried once under that key's stripe lock
      (only same-stripe writers wait), where L1 and L2 agree, so a stale L2 read is
      never written back over or resurrected after a newer write, delete or clear,
      and a value returned by one `get` is never followed by an older one from a
      `get` that starts after it returns.
    * If L2 raises mid-operation, L1 is invalidated for the affected key(s) (all
      keys for `clear`, which may have removed only some L2 batches) before the
      exception propagates, so L1 never serves a value L2 no longer holds. A failed
      `set` leaves the key absent from L1 (L2 may still hold its previous value).
    * The L1 generation is global, so an unrelated write can suppress a refill
      (a missed refill or a locked re-read, never a wrong value).
    * The guarantee covers threads sharing one `Cache` instance, not separate
      processes sharing a cache directory (L1 is per process).
    * Operations on one key are linearizable: a `get` concurrent with a write may
      return the old or new value, but never a value superseded before the `get`
      began, and never goes backwards relative to a previously returned value.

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
        hit, generation = self._l1.lookup(key)
        if hit is not None:
            return hit
        # Optimistic path, no stripe lock: read L2, then refill L1 with L2's
        # absolute expiry (not a fresh TTL) only if L1 is provably unchanged since
        # the miss. Unchanged generation means no write overlapped the L1 miss, and
        # L2 is monotonic, so returning its value cannot go backwards.
        value, expire_time = self._l2.get(key, default=None, expire_time=True)
        if value is None:
            unchanged = self._l1.generation == generation
        else:
            unchanged = self._l1.set_if_generation(
                key, value, expire_time=expire_time, generation=generation
            )
        if unchanged:
            return value
        # Some write/delete/clear overlapped the read. L2 may be ahead of L1 (writers
        # commit L2 first), so returning the L2 value could be followed by an older
        # L1 value. Re-read under this key's stripe lock, where L1 and L2 agree.
        with self._stripe(key):
            hit, _ = self._l1.lookup(key)
            if hit is not None:
                return hit
            value, expire_time = self._l2.get(key, default=None, expire_time=True)
            if value is not None:
                self._l1.set(key, value, expire_time=expire_time)
            return value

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
