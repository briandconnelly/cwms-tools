"""Single-flight `with_status` threshold lookups under the worker ceiling (#238, #220)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any

import cwms
import pytest

from cwms_tools.core import concurrency, deadline, levels, session, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode

if TYPE_CHECKING:
    from collections.abc import Iterator

#: Timing slack for slow CI runners; each unfixed behaviour below takes far longer.
SLACK_S = 2.0
AT = datetime(2026, 5, 17, tzinfo=UTC)
ROWS = [
    {
        "location-level-id": "FOSS.Elev.Inst.0.Top of Flood",
        "specified-level-id": "Top of Flood",
        "level-date": "2026-01-01T00:00:00Z",
    }
]


def _call(
    *,
    timeout: float = 0.05,
    location: str = "FOSS",
    observation: float = 50.0,
    at: datetime = AT,
) -> tuple[list[dict[str, Any]], str, str, list[dict[str, Any]], bool | None]:
    return values._resolve_thresholds_with_timeout(
        timeout=timeout,
        office="SWT",
        location=location,
        parameter="Elev",
        observation=observation,
        unit="ft",
        at=at,
    )


def _wait_idle(limit: float = 10.0) -> None:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        if values.pending_lookups() == 0:
            return
        time.sleep(0.01)
    raise AssertionError("pending lookups never drained")


def _lookup_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("cwms-tools-thresholds-")]


class Upstream:
    """Counts and optionally blocks the mocked levels listing / value fetch."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.started = threading.Event()
        self.lists = 0
        self.fetches = 0
        self.fail_lists = 0
        self.lock = threading.Lock()

    def list_levels(self, *_a: object, **_k: object) -> list[dict[str, Any]]:
        with self.lock:
            self.lists += 1
            self.started.set()
            fail = self.fail_lists > 0
            self.fail_lists -= 1 if fail else 0
        assert self.gate.wait(15)
        if fail:
            raise _boom()
        return ROWS

    def fetch_level_value(self, *_a: object, **_k: object) -> dict[str, Any]:
        with self.lock:
            self.fetches += 1
        return {"value": 100.0, "unit": "ft"}


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> Iterator[Upstream]:
    up = Upstream()
    monkeypatch.setattr(levels, "list_levels", up.list_levels)
    monkeypatch.setattr(levels, "fetch_level_value", up.fetch_level_value)
    yield up
    up.gate.set()
    _wait_idle()


# --------------------------------------------------------------------------


def test_repeated_timeouts_for_one_key_start_one_lookup_and_one_thread(upstream) -> None:
    baseline = threading.active_count()
    for _ in range(10):
        assert _call() == ([], "unknown", "timed_out", [], None)
    assert upstream.lists == 1
    assert len(_lookup_threads()) == 1
    assert threading.active_count() - baseline <= 1  # #220: no unbounded growth


def test_a_later_caller_joins_the_lookup_and_each_classifies_its_own_observation(
    upstream, monkeypatch
) -> None:
    results: dict[str, tuple] = {}
    joined = threading.Event()
    calls = {"n": 0}
    real_start = values._start_flight

    def counting_start(key, **kwargs):
        flight = real_start(key, **kwargs)
        calls["n"] += 1
        if calls["n"] >= 2:
            joined.set()
        return flight

    monkeypatch.setattr(values, "_start_flight", counting_start)

    def run(name: str, observation: float) -> None:
        results[name] = _call(timeout=10.0, observation=observation)

    threads = [
        threading.Thread(target=run, args=("low", 50.0)),
        threading.Thread(target=run, args=("high", 150.0)),
    ]
    for t in threads:
        t.start()
    assert upstream.started.wait(5), "lookup never started"
    assert joined.wait(5), f"second caller never joined (calls={calls['n']})"
    upstream.gate.set()
    for t in threads:
        t.join(10)
    assert upstream.lists == 1
    assert upstream.fetches == 1
    low, high = results["low"], results["high"]
    assert low[2] == high[2] == "computed"
    assert low[0][0]["relation"] == "below"
    assert low[0][0]["delta"] == -50.0
    assert high[0][0]["relation"] == "above"
    assert high[0][0]["delta"] == 50.0


def _fill_registry() -> None:
    for i in range(values.MAX_PENDING_LOOKUPS):
        assert _call(at=AT + timedelta(seconds=i))[2] == "timed_out"


def test_distinct_keys_are_capped_and_a_refused_one_is_busy(upstream) -> None:
    _fill_registry()
    started = time.monotonic()
    out = _call(timeout=0.2, at=AT + timedelta(days=1))
    assert 0.2 <= time.monotonic() - started < 0.2 + SLACK_S  # one budget, not one per stage
    assert out == ([], "unknown", "busy", [], None)
    assert upstream.lists == values.MAX_PENDING_LOOKUPS
    assert values.pending_lookups() == values.MAX_PENDING_LOOKUPS


def test_a_new_key_waits_for_a_place(upstream) -> None:
    _fill_registry()
    threading.Timer(0.2, upstream.gate.set).start()
    assert _call(timeout=10.0, at=AT + timedelta(days=1))[2] == "computed"


def test_the_caller_deadline_bounds_the_wait_for_a_place(upstream, monkeypatch) -> None:
    _fill_registry()
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.2")
    started = time.monotonic()
    with deadline.scope():
        assert _call(timeout=10.0, at=AT + timedelta(days=1))[2] == "busy"
    assert time.monotonic() - started < 0.2 + SLACK_S


def test_a_place_that_comes_free_too_late_is_not_taken(upstream, monkeypatch) -> None:
    """The waiter wakes after its budget (here, held up by the lock): nobody would read it."""
    _fill_registry()
    waiting = threading.Event()
    real_wait_for = values._flights_changed.wait_for

    def wait_for(*args: Any) -> bool:
        waiting.set()  # the lock is held here and released only by the wait itself
        return real_wait_for(*args)

    monkeypatch.setattr(values._flights_changed, "wait_for", wait_for)
    out: list[Any] = []
    key = ("SWT", "FOSS", "Elev", "ft", AT + timedelta(days=1))
    waiter = threading.Thread(
        target=lambda: out.append(values._start_flight(key, timeout=0.1)), daemon=True
    )
    waiter.start()
    assert waiting.wait(5), "the new key never waited for a place"
    with values._flights_lock:
        time.sleep(0.2)
        taken = values._flights.popitem()
    waiter.join(5)
    with values._flights_lock:
        started = key in values._flights
        values._flights.setdefault(*taken)
    assert out == [None]
    assert not started


def test_a_running_key_is_joined_even_at_the_cap(upstream) -> None:
    _fill_registry()
    threading.Timer(0.2, upstream.gate.set).start()
    assert _call(timeout=10.0, at=AT)[2] == "computed"
    assert upstream.lists == values.MAX_PENDING_LOOKUPS  # joined, not started again


def test_registry_empties_after_success_failure_and_late_completion(upstream) -> None:
    upstream.gate.set()
    assert _call(timeout=10.0)[2] == "computed"
    _wait_idle()
    upstream.fail_lists = 1
    assert _call(timeout=10.0) == ([], "unknown", "lookup_failed", [], True)
    _wait_idle()
    upstream.gate.clear()
    assert _call()[2] == "timed_out"
    assert values.pending_lookups() == 1
    upstream.gate.set()
    _wait_idle()


def test_a_failed_shared_lookup_is_not_cached(upstream) -> None:
    upstream.gate.set()
    upstream.fail_lists = 1
    assert _call(timeout=10.0)[2] == "lookup_failed"
    _wait_idle()
    assert _call(timeout=10.0)[2] == "computed"  # retried, not a remembered failure
    assert upstream.lists == 2


def test_a_waiter_stops_at_its_own_deadline_but_the_lookup_has_a_fresh_one(
    upstream, monkeypatch
) -> None:
    seen: list[float | None] = []

    def list_levels(*_a: object, **_k: object) -> list[dict[str, Any]]:
        seen.append(deadline.remaining())
        upstream.gate.wait(15)
        return ROWS

    monkeypatch.setattr(levels, "list_levels", list_levels)
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")
    started = time.monotonic()
    with deadline.scope():
        monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "20")  # what a fresh scope() would grant
        assert _call(timeout=10.0)[2] == "timed_out"
    assert time.monotonic() - started < 0.3 + SLACK_S
    end = time.monotonic() + 5
    while not seen and time.monotonic() < end:
        time.sleep(0.01)
    assert seen, "lookup never started"
    assert seen[0] is not None
    assert seen[0] > 5  # its own scope() at the configured budget, not the caller's ~0.3 s


# --------------------------------------------------------------------------
# Worker ceiling, against a real socket and the real transport
# --------------------------------------------------------------------------


def test_workers_one_keeps_upstream_concurrency_at_one_without_deadlock(
    tmp_path, monkeypatch
) -> None:
    import http.server

    state = {"inflight": 0, "peak": 0, "hits": 0}
    lock = threading.Lock()

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: object) -> None:
            pass

        def do_GET(self) -> None:
            with lock:
                state["inflight"] += 1
                state["hits"] += 1
                state["peak"] = max(state["peak"], state["inflight"])
            time.sleep(0.5)
            body = b'{"levels": []}'
            # Leave the in-flight count before the body goes out: once the client has
            # the whole body it may start its next request, and that handler thread
            # can count itself in before this one counts itself out (a false peak of 2).
            with lock:
                state["inflight"] -= 1
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    root = f"http://127.0.0.1:{srv.server_address[1]}/cwms-data/"
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", root)
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "1")
    concurrency._reset_for_tests()
    session._state["config"] = None
    cwms.init_session(api_root=root, pool_connections=4)
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    try:
        outs: list[Any] = []

        def tool_call() -> None:  # occupies the only pool worker, like an MCP tool call
            outs.append(_call(location="AAA"))
            outs.append(_call(location="BBB"))
            # the worker itself also hits upstream while both lookups are in flight
            levels.list_levels("SWT", location="CCC", parameter="Elev")

        started = time.monotonic()
        monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "20")  # a regression fails, never hangs
        with deadline.scope():
            concurrency.run_bounded(tool_call)
        assert time.monotonic() - started < 2 * 0.5 + 3 * SLACK_S
        assert [o[2] for o in outs] == ["timed_out", "timed_out"]
        _wait_idle()
        assert state["hits"] == 3
        assert state["peak"] == 1  # unfixed: the lookups and the worker overlap (3)
    finally:
        srv.shutdown()
        srv.server_close()
        cache.close()
        set_cache(None)
        session._state["config"] = None
        concurrency._reset_for_tests()


def test_upstream_slot_wait_is_bounded_by_the_deadline(monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "1")
    concurrency._reset_for_tests()
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")
    try:
        with concurrency.upstream_slot():
            started = time.monotonic()
            with (
                deadline.scope(),
                pytest.raises(deadline.DeadlineExceeded),
                concurrency.upstream_slot(),
            ):
                pass
            assert time.monotonic() - started < 0.3 + SLACK_S
        with concurrency.upstream_slot():  # released: reusable
            pass
    finally:
        concurrency._reset_for_tests()


# --------------------------------------------------------------------------
# CLI exit
# --------------------------------------------------------------------------


def test_cli_process_exits_promptly_with_an_abandoned_lookup() -> None:
    script = textwrap.dedent(
        """
        import atexit, time
        from datetime import UTC, datetime
        from cwms_tools.core import concurrency, values

        values._resolve_raw = lambda **_k: time.sleep(60)
        atexit.register(concurrency.shutdown)
        out = values._resolve_thresholds_with_timeout(
            timeout=0.2, office="SWT", location="FOSS", parameter="Elev",
            observation=1.0, unit="ft", at=datetime.now(UTC),
        )
        print(out[2])
        """
    )
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=30, check=False
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "timed_out"
    assert time.monotonic() - started < 20  # the abandoned lookup sleeps for 60 s


# --------------------------------------------------------------------------
# Failure injection and completion race
# --------------------------------------------------------------------------


def test_a_failed_watchdog_start_releases_the_upstream_permit(monkeypatch) -> None:
    import requests

    from cwms_tools.core import transport

    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "1")
    concurrency._reset_for_tests()

    def boom(_left: object) -> None:
        raise RuntimeError("cannot start timer")

    monkeypatch.setattr(transport, "_Watchdog", boom)
    sess = requests.Session()
    transport.mount_bounded(sess, pool_size=2)
    try:
        # keep the traceback (and so any stranded frame locals) alive: CPython would
        # otherwise release a leaked permit by garbage-collecting its generator
        with pytest.raises(RuntimeError, match="cannot start timer") as excinfo:
            sess.get("http://127.0.0.1:9/x")
        monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "1")
        with deadline.scope(), concurrency.upstream_slot():  # would time out if stranded
            pass
        assert excinfo.value is not None
    finally:
        concurrency._reset_for_tests()


def test_a_thread_start_failure_signals_joiners_and_clears_the_entry(upstream, monkeypatch) -> None:
    joined = threading.Event()
    real_start = values._start_flight
    calls = {"n": 0}

    def counting_start(key, **kwargs):
        flight = real_start(key, **kwargs)
        calls["n"] += 1
        joined.set()  # only a joiner returns: the starter's call raises
        return flight

    class FailingThread:
        def __init__(self, *_a: object, **_k: object) -> None:
            pass

        def start(self) -> None:
            assert joined.wait(5), "joiner never joined"
            raise RuntimeError("can't start new thread")

    monkeypatch.setattr(values, "_start_flight", counting_start)
    monkeypatch.setattr(
        values, "threading", SimpleNamespace(Thread=FailingThread, Event=threading.Event)
    )
    out: list[Any] = []

    def joiner() -> None:
        give_up = time.monotonic() + 5  # bounded: fail, don't hang, if no entry appears
        while values.pending_lookups() == 0:  # wait for the starter's entry
            if time.monotonic() > give_up:
                return
            time.sleep(0.005)
        started = time.monotonic()
        try:
            _call(timeout=10.0)
        except RuntimeError as exc:  # the shared start failure is re-raised, not "lookup_failed"
            out.append((exc, time.monotonic() - started))

    t = threading.Thread(target=joiner, daemon=True)
    t.start()
    with pytest.raises(RuntimeError, match="can't start"):
        _call(timeout=10.0)
    t.join(10)
    assert out, "joiner never saw the flight entry"
    ((result, elapsed),) = out
    assert "can't start" in str(result)
    assert elapsed < SLACK_S  # signalled, not left to wait out its 10 s
    assert values.pending_lookups() == 0
    assert upstream.lists == 0


def test_a_thread_construction_failure_clears_the_entry(upstream, monkeypatch) -> None:
    def boom(*_a: object, **_k: object) -> None:
        raise RuntimeError("cannot construct")

    monkeypatch.setattr(values, "threading", SimpleNamespace(Thread=boom, Event=threading.Event))
    with pytest.raises(RuntimeError, match="cannot construct"):
        _call()
    assert values.pending_lookups() == 0


def test_done_is_signalled_in_the_same_critical_section_as_unregistering(
    upstream, monkeypatch
) -> None:
    held: list[bool] = []

    class SpyEvent(threading.Event):
        def set(self) -> None:
            held.append(values._flights_lock.locked())
            super().set()

    real = values._Flight

    def spy_flight() -> Any:
        f = real()
        f.done = SpyEvent()
        return f

    monkeypatch.setattr(values, "_Flight", spy_flight)
    upstream.gate.set()
    assert _call(timeout=10.0)[2] == "computed"
    _wait_idle()
    assert held == [True]


# -- #221: partial resolution --------------------------------------------------------

FLOOD = "FOSS.Elev.Inst.0.Top of Flood"
CONS = "FOSS.Elev.Inst.0.Top of Conservation"
OK = {"value": 100.0, "unit": "ft"}


def _boom() -> CwmsToolsError:
    return CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "boom", temporary=True)


def _row(level_id: str, specified: str) -> dict[str, Any]:
    return {
        "location-level-id": level_id,
        "specified-level-id": specified,
        "level-date": "2026-01-01T00:00:00Z",
    }


TWO_ROWS = [_row(FLOOD, "Top of Flood"), _row(CONS, "Top of Conservation")]


def _patch(monkeypatch, rows, table: dict[str, Any] | None = None) -> None:
    def list_levels(*_a: object, **_k: object) -> list[dict[str, Any]]:
        if isinstance(rows, Exception):
            raise rows
        return rows

    def fetch(level_id: str, **_k: object) -> dict[str, Any]:
        outcome = (table or {})[level_id]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(levels, "list_levels", list_levels)
    monkeypatch.setattr(levels, "fetch_level_value", fetch)


def _http_error(status_temporary: bool) -> CwmsToolsError:
    code = ErrorCode.UPSTREAM_ERROR if status_temporary else ErrorCode.NOT_FOUND
    return CwmsToolsError.of(code, "x", temporary=status_temporary)


def test_failed_flood_fetch_is_partial_unknown_not_nominal(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: _boom(), CONS: OK})
    thresholds, status_class, lookup, unresolved, _t = _call(timeout=10.0, observation=50.0)
    assert (status_class, lookup) == ("unknown", "partial")  # unfixed: nominal + computed
    assert unresolved == [{"level_id": FLOOD, "reason": "fetch_failed", "temporary": True}]
    assert [t["level_id"] for t in thresholds] == [CONS]
    assert thresholds[0]["relation"] == "below"


def test_crossed_resolved_threshold_stays_visible_when_partial(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: _boom(), CONS: OK})
    thresholds, status_class, lookup, _, _t = _call(timeout=10.0, observation=150.0)
    assert (status_class, lookup) == ("unknown", "partial")
    assert thresholds[0]["relation"] == "above"


def test_all_resolved_is_computed_with_a_definite_class(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: {"value": 200.0, "unit": "ft"}, CONS: OK})
    thresholds, status_class, lookup, unresolved, _t = _call(timeout=10.0, observation=50.0)
    assert (status_class, lookup, unresolved, _t) == ("nominal", "computed", [], None)
    assert len(thresholds) == 2


def test_listing_failure_is_lookup_failed(monkeypatch) -> None:
    _patch(monkeypatch, _boom())
    assert _call(timeout=10.0) == ([], "unknown", "lookup_failed", [], True)


def test_permanent_listing_failure_is_lookup_failed_not_temporary(monkeypatch) -> None:
    _patch(monkeypatch, _http_error(False))
    assert _call(timeout=10.0) == ([], "unknown", "lookup_failed", [], False)


def test_non_upstream_error_in_resolution_is_not_reported_as_lookup_failed(monkeypatch) -> None:
    def broken(*_a: object, **_k: object) -> list[dict[str, Any]]:
        raise TypeError("programming error")

    monkeypatch.setattr(levels, "list_levels", broken)
    with pytest.raises(TypeError, match="programming error"):
        _call(timeout=10.0)
    _wait_idle()


def test_permanent_fetch_failures_are_lookup_failed_and_flagged(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: _http_error(False), CONS: _http_error(False)})
    _, status_class, lookup, unresolved, temp = _call(timeout=10.0)
    assert (status_class, lookup, temp) == ("unknown", "lookup_failed", False)
    assert [u["temporary"] for u in unresolved] == [False, False]


def test_one_temporary_failure_among_permanent_ones_marks_retry_worthwhile(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: _http_error(False), CONS: _http_error(True)})
    _, _, lookup, _, temp = _call(timeout=10.0)
    assert (lookup, temp) == ("lookup_failed", True)


def test_fetch_failure_beside_non_numeric_level_is_lookup_failed(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: _boom(), CONS: {"value": None}})
    thresholds, status_class, lookup, unresolved, temp = _call(timeout=10.0)
    assert (thresholds, status_class, lookup, temp) == ([], "unknown", "lookup_failed", True)
    assert {u["reason"] for u in unresolved} == {"fetch_failed", "no_numeric_value"}


def test_row_missing_its_level_id_beside_a_resolved_row_is_partial(monkeypatch) -> None:
    rows = [TWO_ROWS[1], {"specified-level-id": "Top of Flood", "level-date": "2026-01-01"}]
    _patch(monkeypatch, rows, {CONS: OK})
    thresholds, status_class, lookup, unresolved, _t = _call(timeout=10.0)
    assert (status_class, lookup) == ("unknown", "partial")  # unfixed: nominal + computed
    assert unresolved == [{"level_id": "<unidentified>", "reason": "malformed_row"}]
    assert len(thresholds) == 1


def test_not_yet_effective_id_less_row_is_ignored(monkeypatch) -> None:
    rows = [TWO_ROWS[1], {"specified-level-id": "Future", "level-date": "2099-01-01"}]
    _patch(monkeypatch, rows, {CONS: OK})
    assert _call(timeout=10.0)[2] == "computed"


def test_no_matching_levels_is_no_levels(monkeypatch) -> None:
    _patch(monkeypatch, [])
    assert _call(timeout=10.0) == ([], "unknown", "no_levels", [], None)


def test_every_fetch_failing_is_lookup_failed_with_reasons(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: _boom(), CONS: _boom()})
    thresholds, status_class, lookup, unresolved, _t = _call(timeout=10.0)
    assert (thresholds, status_class, lookup) == ([], "unknown", "lookup_failed")
    assert {u["level_id"] for u in unresolved} == {FLOOD, CONS}
    assert {u["reason"] for u in unresolved} == {"fetch_failed"}


def test_unsupported_variety_alone_is_no_levels_not_retryable(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: {"value": None}, CONS: {"value": "n/a"}})
    _, status_class, lookup, unresolved, _t = _call(timeout=10.0)
    assert (status_class, lookup) == ("unknown", "no_levels")
    assert {u["reason"] for u in unresolved} == {"no_numeric_value"}


def test_unsupported_variety_beside_a_resolved_level_is_partial(monkeypatch) -> None:
    _patch(monkeypatch, TWO_ROWS, {FLOOD: {"value": None}, CONS: OK})
    thresholds, status_class, lookup, unresolved, _t = _call(timeout=10.0, observation=50.0)
    assert (status_class, lookup) == ("unknown", "partial")
    assert unresolved == [{"level_id": FLOOD, "reason": "no_numeric_value"}]
    assert len(thresholds) == 1


def test_malformed_row_is_reported_and_makes_it_partial(monkeypatch) -> None:
    rows = [*TWO_ROWS[1:], {"location-level-id": FLOOD, "level-date": "2026-01-01T00:00:00Z"}]
    _patch(monkeypatch, rows, {CONS: OK})
    _, status_class, lookup, unresolved, _t = _call(timeout=10.0)
    assert (status_class, lookup) == ("unknown", "partial")
    assert unresolved == [{"level_id": FLOOD, "reason": "malformed_row"}]


def test_joiners_share_outcomes_and_each_classifies_its_own_observation(monkeypatch) -> None:
    fetches = {"n": 0}
    gate = threading.Event()
    joined = threading.Event()
    starts = {"n": 0}
    starts_lock = threading.Lock()
    real_start = values._start_flight

    def counting_start(key, **kwargs):
        flight = real_start(key, **kwargs)
        with starts_lock:
            starts["n"] += 1
            if starts["n"] >= 2:
                joined.set()  # both callers hold the same flight
        return flight

    def list_levels(*_a: object, **_k: object) -> list[dict[str, Any]]:
        assert gate.wait(15)
        return TWO_ROWS

    def fetch(level_id: str, **_k: object) -> dict[str, Any]:
        fetches["n"] += 1
        if level_id == FLOOD:
            raise _boom()
        return OK

    monkeypatch.setattr(values, "_start_flight", counting_start)
    monkeypatch.setattr(levels, "list_levels", list_levels)
    monkeypatch.setattr(levels, "fetch_level_value", fetch)
    results: dict[str, tuple] = {}

    def run(name: str, obs: float) -> None:
        results[name] = _call(timeout=10.0, observation=obs)

    threads = [
        threading.Thread(target=run, args=("a", 50.0), daemon=True),
        threading.Thread(target=run, args=("b", 150.0), daemon=True),
    ]
    for t in threads:
        t.start()
    assert joined.wait(5), "second caller never joined"
    gate.set()
    for t in threads:
        t.join(10)
        assert not t.is_alive()
    _wait_idle()
    assert fetches["n"] == 2  # one fetch per level, not per caller
    for name, relation in (("a", "below"), ("b", "above")):
        _, status_class, lookup, unresolved, _t = results[name]
        assert (status_class, lookup) == ("unknown", "partial")
        assert unresolved == [{"level_id": FLOOD, "reason": "fetch_failed", "temporary": True}]
        assert results[name][0][0]["relation"] == relation
