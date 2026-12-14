"""Single-flight office-directory validation fetch and shared-session safety (#227)."""

from __future__ import annotations

import contextvars
import threading
from typing import Any

import cwms
import pytest
import requests

from cwms_tools.core import deadline, offices, session
from cwms_tools.core.cache import Cache, set_cache

API_ROOT = "https://example.test/cwms-data/"
OTHER_ROOT = "https://other.test/cwms-data/"
N = 6
JOIN_S = 10.0
RECORDS = [{"name": "NWDM"}, {"name": "SWT"}]


class CountingDict(dict[str, float]):
    """Cooldown map that counts every write."""

    def __init__(self) -> None:
        super().__init__()
        self.writes = 0

    def __setitem__(self, key: str, value: float) -> None:
        self.writes += 1
        super().__setitem__(key, value)


@pytest.fixture
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield
    cache.close()
    set_cache(None)
    session._state["config"] = None


@pytest.fixture
def cooldown(monkeypatch: pytest.MonkeyPatch) -> CountingDict:
    d = CountingDict()
    monkeypatch.setattr(offices, "_directory_fallback", d)
    return d


class Upstream:
    """Stub `_fetch_directory_bounded`: counts calls, blocks until released."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail
        self.entered = threading.Event()
        self.release = threading.Event()
        self._lock = threading.Lock()

    def __call__(self) -> list[dict[str, Any]]:
        with self._lock:
            self.calls += 1
        self.entered.set()
        assert self.release.wait(JOIN_S), "test never released the upstream"
        if self.fail:
            raise requests.ConnectionError("down")
        return [dict(r) for r in RECORDS]


def _run_callers(n: int, target, upstream: Upstream, *, wait_for_followers=None):
    """Start `n` threads running `target()`, release upstream once the leader is in."""
    results: list[Any] = [None] * n
    errors: list[BaseException] = []
    barrier = threading.Barrier(n)

    def work(i: int) -> None:
        try:
            barrier.wait(JOIN_S)
            results[i] = target()
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=work, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    assert upstream.entered.wait(JOIN_S)
    if wait_for_followers is not None:
        wait_for_followers()
    upstream.release.set()
    for t in threads:
        t.join(JOIN_S)
        assert not t.is_alive()
    assert not errors, errors
    return results


def _followers_waiting(api_root: str, expected: int):
    def wait() -> None:
        flight = offices._flights[api_root]
        assert flight.wait_for_followers(expected, JOIN_S)

    return wait


def test_concurrent_cold_misses_make_one_upstream_call(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    up = Upstream()
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    results = _run_callers(
        N,
        offices.directory_for_validation,
        up,
        wait_for_followers=_followers_waiting(API_ROOT, N - 1),
    )
    assert up.calls == 1
    assert all(r == (["NWDM", "SWT"], False) for r in results)
    assert cooldown.writes == 0
    assert offices._flights == {}


def test_concurrent_failure_is_one_call_and_one_cooldown_write(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    up = Upstream(fail=True)
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    results = _run_callers(
        N,
        lambda: offices.require_known_office("swt"),
        up,
        wait_for_followers=_followers_waiting(API_ROOT, N - 1),
    )
    assert up.calls == 1
    assert results == ["SWT"] * N
    assert cooldown.writes == 1
    assert API_ROOT in cooldown
    assert offices._flights == {}


def test_cooldown_is_timed_from_the_failed_completion(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    clock = {"now": 1000.0}
    monkeypatch.setattr(offices.time, "monotonic", lambda: clock["now"])

    def failing() -> list[dict[str, Any]]:
        clock["now"] = 1042.0  # the failed attempt took 42s
        raise requests.ConnectionError("down")

    monkeypatch.setattr(offices, "_fetch_directory_bounded", failing)
    assert offices.directory_for_validation(honor_cooldown=True) == ([], True)
    assert cooldown[API_ROOT] == 1042.0


def test_cache_is_rechecked_before_the_leader_fetches(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    """A flight that finished between this caller's cache miss and its leadership
    must serve the cache, not start a second fetch."""
    up = Upstream()
    up.release.set()
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    cache = offices.get_cache()
    key = offices.build_cache_key("offices", "records", api_root=API_ROOT)
    real_get = cache.get
    state = {"n": 0}

    def get(k: str) -> Any:
        state["n"] += 1
        if state["n"] == 1:
            return None  # the optimistic first look misses...
        if state["n"] == 2:
            cache.set(key, [{"name": "SWT"}], ttl=60)  # ...a flight lands in between
        return real_get(k)

    monkeypatch.setattr(cache, "get", get)
    assert offices.directory_for_validation() == (["SWT"], False)
    assert up.calls == 0


def test_follower_timeout_takes_degraded_path_and_leaves_cooldown(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    up = Upstream()
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    monkeypatch.setattr(offices, "_FOLLOWER_WAIT_S", 0.05)
    leader_out: list[Any] = []
    leader = threading.Thread(target=lambda: leader_out.append(offices.directory_for_validation()))
    leader.start()
    assert up.entered.wait(JOIN_S)
    # The leader is still inside the fetch; this follower times out.
    assert offices.directory_for_validation() == ([], True)
    assert cooldown.writes == 0
    assert API_ROOT not in cooldown
    up.release.set()
    leader.join(JOIN_S)
    assert leader_out == [(["NWDM", "SWT"], False)]
    assert up.calls == 1
    assert cooldown.writes == 0


class _RecordingEvent(threading.Event):
    waits: list[float | None] = []  # noqa: RUF012

    def wait(self, timeout: float | None = None) -> bool:
        type(self).waits.append(timeout)
        return super().wait(timeout)


@pytest.mark.parametrize("deadline_s", ["30", "0.0001"])
def test_follower_wait_is_bounded_by_its_own_deadline(
    configured, validating_directory, cooldown, monkeypatch, deadline_s
) -> None:
    """The follower's flight wait is positive-bounded by its remaining deadline
    (and 0 once that has expired), never the 3600 s ceiling."""

    class RecordingFlight(offices._Flight):
        def __init__(self) -> None:
            super().__init__()
            self.done = _RecordingEvent()

    _RecordingEvent.waits = []
    up = Upstream()
    monkeypatch.setattr(offices, "_Flight", RecordingFlight)
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    monkeypatch.setattr(offices, "_FOLLOWER_WAIT_S", 3600.0)
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", deadline_s)
    leader = threading.Thread(target=offices.directory_for_validation)
    leader.start()
    assert up.entered.wait(JOIN_S)
    result: list[Any] = []
    with deadline.scope():
        budget = deadline.remaining()
        assert budget is not None
        ctx = contextvars.copy_context()
    follower = threading.Thread(
        target=lambda: ctx.run(lambda: result.append(offices.directory_for_validation()))
    )
    follower.start()
    if deadline_s == "30":
        assert offices._flights[API_ROOT].wait_for_followers(1, JOIN_S)
        up.release.set()  # leader finishes; the follower shares its result
    follower.join(JOIN_S)
    assert not follower.is_alive()
    up.release.set()
    leader.join(JOIN_S)
    (timeout,) = _RecordingEvent.waits
    assert timeout is not None and timeout < 3600.0
    assert 0.0 <= timeout <= max(budget, 0.0)  # budget may be negative once expired
    if deadline_s == "30":
        assert timeout > 0.0
        assert result == [(["NWDM", "SWT"], False)]
    else:
        assert result == [([], True)]
        assert cooldown.writes == 0


def test_validator_paused_before_flight_registration_does_not_refetch(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    """A validator that passed its cooldown check, then lost the race to a failing
    leader, must honor the new cooldown instead of fetching again."""
    up = Upstream(fail=True)
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    paused = threading.Event()
    gate = threading.Event()
    real = offices._cached_ids
    first = {"done": False}

    def cached_ids(api_root: str):
        out = real(api_root)
        if threading.current_thread().name == "A" and not first["done"]:
            first["done"] = True
            paused.set()
            assert gate.wait(JOIN_S)
        return out

    monkeypatch.setattr(offices, "_cached_ids", cached_ids)
    results: dict[str, str] = {}
    a = threading.Thread(
        name="A", target=lambda: results.update(a=offices.require_known_office("swt"))
    )
    a.start()
    assert paused.wait(JOIN_S)  # A passed the cooldown check; no flight yet
    up.release.set()
    assert offices.require_known_office("swt") == "SWT"  # B fails and writes the cooldown
    assert up.calls == 1 and cooldown.writes == 1
    gate.set()
    a.join(JOIN_S)
    assert results == {"a": "SWT"}
    assert up.calls == 1
    assert cooldown.writes == 1


def test_delayed_older_follower_does_not_erase_a_newer_cooldown(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    """Leader succeeds but its cache write fails; a later flight fails and installs a
    cooldown; the delayed successful follower must not clear it."""
    up = Upstream()
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    cache = offices.get_cache()

    def broken_set(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(cache, "set", broken_set)
    follower_returned = threading.Event()
    gate = threading.Event()
    real_dfv = offices.directory_for_validation

    def dfv(**kw: Any):
        out = real_dfv(**kw)
        if threading.current_thread().name == "F":
            follower_returned.set()
            assert gate.wait(JOIN_S)
        return out

    monkeypatch.setattr(offices, "directory_for_validation", dfv)
    results: dict[str, str] = {}
    leader = threading.Thread(
        name="L", target=lambda: results.update(l=offices.require_known_office("swt"))
    )
    leader.start()
    assert up.entered.wait(JOIN_S)
    follower = threading.Thread(
        name="F", target=lambda: results.update(f=offices.require_known_office("swt"))
    )
    follower.start()
    assert offices._flights[API_ROOT].wait_for_followers(1, JOIN_S)
    up.release.set()
    leader.join(JOIN_S)
    assert follower_returned.wait(JOIN_S)
    # Cache write failed, so a new flight runs, fails, and installs a cooldown.
    monkeypatch.setattr(
        offices, "_fetch_directory_bounded", lambda: (_ for _ in ()).throw(OSError("down"))
    )
    assert real_dfv(honor_cooldown=True) == ([], True)
    assert API_ROOT in cooldown
    gate.set()
    follower.join(JOIN_S)
    assert results == {"l": "SWT", "f": "SWT"}
    assert API_ROOT in cooldown


def test_independent_api_roots_fetch_independently(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    local = threading.local()
    entered = {API_ROOT: threading.Event(), OTHER_ROOT: threading.Event()}
    release = threading.Event()
    calls: list[str] = []

    def fetch() -> list[dict[str, Any]]:
        root = local.root
        calls.append(root)
        entered[root].set()
        assert release.wait(JOIN_S)
        return [{"name": "SWT"}]

    monkeypatch.setattr(offices, "_fetch_directory_bounded", fetch)
    results: dict[str, Any] = {}

    def run(root: str) -> None:
        local.root = root
        results[root] = offices._lookup_directory(root)

    threads = [threading.Thread(target=run, args=(r,)) for r in (API_ROOT, OTHER_ROOT)]
    for t in threads:
        t.start()
    # Both fetches are in flight at once: neither root blocks the other.
    assert entered[API_ROOT].wait(JOIN_S) and entered[OTHER_ROOT].wait(JOIN_S)
    release.set()
    for t in threads:
        t.join(JOIN_S)
    assert sorted(calls) == sorted([API_ROOT, OTHER_ROOT])
    assert results == {API_ROOT: (["SWT"], False), OTHER_ROOT: (["SWT"], False)}


def test_leader_exception_releases_followers(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    """Even a non-`Exception` escaping the leader frees the flight and its followers."""

    class Boom(BaseException):
        pass

    up = Upstream()

    def fetch() -> list[dict[str, Any]]:
        up()
        raise Boom

    monkeypatch.setattr(offices, "_fetch_directory_bounded", fetch)
    results: list[Any] = []
    leader_errors: list[BaseException] = []

    def lead() -> None:
        try:
            offices.directory_for_validation()
        except BaseException as exc:
            leader_errors.append(exc)

    leader = threading.Thread(target=lead)
    leader.start()
    assert up.entered.wait(JOIN_S)
    flight = offices._flights[API_ROOT]
    followers = [
        threading.Thread(target=lambda: results.append(offices.directory_for_validation()))
        for _ in range(3)
    ]
    for f in followers:
        f.start()
    assert flight.wait_for_followers(3, JOIN_S)
    up.release.set()
    leader.join(JOIN_S)
    for f in followers:
        f.join(JOIN_S)
        assert not f.is_alive()
    assert len(leader_errors) == 1 and isinstance(leader_errors[0], Boom)
    assert results == [([], True)] * 3
    assert offices._flights == {}
    assert cooldown.writes == 0  # not a completed failed lookup


def test_preflight_session_init_is_single_under_contention(monkeypatch) -> None:
    monkeypatch.setattr(offices, "_preflight_session", None)
    created: list[requests.Session] = []
    second_entered = threading.Event()
    arrivals = {"n": 0}
    guard = threading.Lock()
    real_session = requests.Session

    def counting_session() -> requests.Session:
        s = real_session()
        created.append(s)
        return s

    def slow_mount(sess: requests.Session, **_: Any) -> None:
        with guard:
            arrivals["n"] += 1
            if arrivals["n"] >= 2:
                second_entered.set()
        # Unlocked, a second initializer arrives here and sets the event; locked, it
        # cannot, and the short wait just expires.
        second_entered.wait(0.3)

    monkeypatch.setattr(offices.requests, "Session", counting_session)
    monkeypatch.setattr(offices, "mount_bounded", slow_mount)
    source = real_session()
    source.headers["X-Api-Key"] = "k"
    out: list[requests.Session] = []
    barrier = threading.Barrier(4)

    def go() -> None:
        barrier.wait(JOIN_S)
        out.append(offices._preflight_session_for(source))

    threads = [threading.Thread(target=go) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(JOIN_S)
    assert len(created) == 1
    assert len({id(s) for s in out}) == 1
    assert out[0].headers["X-Api-Key"] == "k"


def test_direct_only_failure_writes_no_cooldown(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    """A failed direct directory_for_validation() leaves validation un-cooled, so a
    validator after recovery fetches normally and rejects an unknown office."""
    monkeypatch.setattr(
        offices, "_fetch_directory_bounded", lambda: (_ for _ in ()).throw(OSError("down"))
    )
    assert offices.directory_for_validation() == ([], True)
    assert cooldown.writes == 0 and API_ROOT not in cooldown
    monkeypatch.setattr(offices, "_fetch_directory_bounded", lambda: [dict(r) for r in RECORDS])
    with pytest.raises(offices.CwmsToolsError):
        offices.require_known_office("xyz")


def test_validator_joining_a_direct_led_failing_flight_writes_one_cooldown(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    up = Upstream(fail=True)
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    leader = threading.Thread(target=offices.directory_for_validation)  # direct caller
    leader.start()
    assert up.entered.wait(JOIN_S)
    result: list[str] = []
    joiner = threading.Thread(target=lambda: result.append(offices.require_known_office("swt")))
    joiner.start()
    assert offices._flights[API_ROOT].wait_for_followers(1, JOIN_S)
    up.release.set()
    leader.join(JOIN_S)
    joiner.join(JOIN_S)
    assert result == ["SWT"]
    assert up.calls == 1
    assert cooldown.writes == 1 and API_ROOT in cooldown


def test_participants_get_independent_result_lists(
    configured, validating_directory, cooldown, monkeypatch
) -> None:
    up = Upstream()
    monkeypatch.setattr(offices, "_fetch_directory_bounded", up)
    results = _run_callers(
        4,
        offices.directory_for_validation,
        up,
        wait_for_followers=_followers_waiting(API_ROOT, 3),
    )
    assert len({id(r[0]) for r in results}) == 4
    results[0][0].append("MUTATED")
    assert all(r == (["NWDM", "SWT"], False) for r in results[1:])
