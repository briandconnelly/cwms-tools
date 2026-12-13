"""Single-flight `with_status` threshold lookups under the worker ceiling (#238, #220)."""

from __future__ import annotations

import subprocess
import sys
import textwrap
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

import cwms
import pytest

from cwms_tools.core import concurrency, deadline, levels, session, values
from cwms_tools.core.cache import Cache, set_cache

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
) -> tuple[list[dict[str, Any]], str, str]:
    return values._resolve_thresholds_with_timeout(
        timeout=timeout,
        office="SWT",
        location=location,
        parameter="Elev",
        observation=observation,
        unit="EN",
        at=at,
    )


def _wait_idle(limit: float = 10.0) -> None:
    end = time.monotonic() + limit
    while time.monotonic() < end:
        with values._flights_lock:
            if not values._flights:
                return
        time.sleep(0.01)
    raise AssertionError("pending lookups never drained")


def _lookup_threads() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name.startswith("cwms-tools-thresholds-")]


class Upstream:
    """Counts and optionally blocks the mocked levels listing / value fetch."""

    def __init__(self) -> None:
        self.gate = threading.Event()
        self.lists = 0
        self.fetches = 0
        self.fail_lists = 0
        self.lock = threading.Lock()

    def list_levels(self, *_a: object, **_k: object) -> list[dict[str, Any]]:
        with self.lock:
            self.lists += 1
            fail = self.fail_lists > 0
            self.fail_lists -= 1 if fail else 0
        assert self.gate.wait(15)
        if fail:
            raise RuntimeError("boom")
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
        assert _call() == ([], "unknown", "timed_out")
    assert upstream.lists == 1
    assert len(_lookup_threads()) == 1
    assert threading.active_count() - baseline <= 1  # #220: no unbounded growth


def test_a_later_caller_joins_the_lookup_and_each_classifies_its_own_observation(
    upstream,
) -> None:
    results: dict[str, tuple] = {}

    def run(name: str, observation: float) -> None:
        results[name] = _call(timeout=10.0, observation=observation)

    threads = [
        threading.Thread(target=run, args=("low", 50.0)),
        threading.Thread(target=run, args=("high", 150.0)),
    ]
    for t in threads:
        t.start()
    while upstream.lists < 1:
        time.sleep(0.01)
    time.sleep(0.2)  # let the second caller join before the lookup finishes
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


def test_distinct_keys_are_capped_and_refused_immediately(upstream) -> None:
    for i in range(values.MAX_PENDING_LOOKUPS):
        assert _call(at=AT + timedelta(seconds=i))[2] == "timed_out"
    started = time.monotonic()
    out = _call(timeout=10.0, at=AT + timedelta(days=1))
    assert time.monotonic() - started < SLACK_S  # unfixed: waits the whole 10 s
    assert out == ([], "unknown", "timed_out")
    assert upstream.lists == values.MAX_PENDING_LOOKUPS
    assert len(values._flights) == values.MAX_PENDING_LOOKUPS


def test_registry_empties_after_success_failure_and_late_completion(upstream) -> None:
    upstream.gate.set()
    assert _call(timeout=10.0)[2] == "computed"
    _wait_idle()
    upstream.fail_lists = 1
    assert _call(timeout=10.0) == ([], "unknown", "unavailable")
    _wait_idle()
    upstream.gate.clear()
    assert _call()[2] == "timed_out"
    assert len(values._flights) == 1
    upstream.gate.set()
    _wait_idle()


def test_a_failed_shared_lookup_is_not_cached(upstream) -> None:
    upstream.gate.set()
    upstream.fail_lists = 1
    assert _call(timeout=10.0)[2] == "unavailable"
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
    time.sleep(0.1)
    assert seen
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
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            with lock:
                state["inflight"] -= 1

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
            observation=1.0, unit="EN", at=datetime.now(UTC),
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
