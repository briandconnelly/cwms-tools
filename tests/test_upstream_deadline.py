"""Bounded upstream transport: timeouts, retry policy, per-call deadline (#220).

These use real local sockets (not `responses`), because the failure modes under
test - a server that never answers, a body that drips - happen below the layer
`responses` mocks.
"""

from __future__ import annotations

import asyncio
import contextlib
import gzip
import http.server
import json
import pathlib
import socket
import threading
import time
from typing import TYPE_CHECKING

import cwms
import pytest
import requests
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core import concurrency, deadline, offices, session, transport
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError
from cwms_tools.mcp.resources import TOOL_ERROR_CODES
from cwms_tools.mcp.server import build_server

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()

#: Every timing assertion is `elapsed < expected + SLACK_S`, for slow CI runners. Each
#: test is built so that the unfixed behaviour takes at least `expected + SLACK_S + 2 s`
#: (long stalls, trickles and blocker holds), so the bound still fails without the fix.
SLACK_S = 2.0


# --------------------------------------------------------------------------
# Local servers
# --------------------------------------------------------------------------


class _Silent:
    """Accepts connections and never writes a byte."""

    def __init__(self) -> None:
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(16)
        self.port = self.sock.getsockname()[1]
        self.held: list[socket.socket] = []
        self.hits = 0
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.hits += 1
            self.held.append(conn)

    def close(self) -> None:
        self.sock.close()
        for c in self.held:
            c.close()


class _Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        srv = self.server
        srv.hits += 1  # ty: ignore[missing-attribute]
        srv.script(self, srv.hits)  # ty: ignore[missing-attribute]


class _Scripted(http.server.ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, script) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.script = script
        self.hits = 0
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def port(self) -> int:
        return self.server_address[1]

    def stop(self) -> None:
        self.shutdown()
        self.server_close()


def _ok(h: http.server.BaseHTTPRequestHandler, body: bytes = b'{"ok": 1}') -> None:
    h.send_response(200)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", str(len(body)))
    h.end_headers()
    h.wfile.write(body)


def _status(h: http.server.BaseHTTPRequestHandler, code: int, retry_after: str | None) -> None:
    h.send_response(code)
    if retry_after is not None:
        h.send_header("Retry-After", retry_after)
    h.send_header("Content-Length", "0")
    h.end_headers()


def _drip(h: http.server.BaseHTTPRequestHandler, _n: int) -> None:
    h.send_response(200)
    h.send_header("Content-Type", "application/json")
    h.send_header("Content-Length", "1000")
    h.end_headers()
    with contextlib.suppress(OSError):
        for _ in range(1000):
            h.wfile.write(b" ")
            h.wfile.flush()
            time.sleep(0.1)


@pytest.fixture
def silent() -> Iterator[_Silent]:
    s = _Silent()
    yield s
    s.close()


@pytest.fixture
def scripted() -> Iterator[list[_Scripted]]:
    made: list[_Scripted] = []
    yield made
    for s in made:
        s.stop()


def _serve(made: list[_Scripted], script) -> _Scripted:
    s = _Scripted(script)
    made.append(s)
    return s


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record (rather than perform) retry sleeps."""
    rec: list[float] = []
    monkeypatch.setattr(transport, "_sleep", rec.append)
    return rec


def _session(port: int, *, max_attempts: int = transport.MAX_ATTEMPTS) -> requests.Session:
    s = requests.Session()
    transport.mount_bounded(s, pool_size=4, max_attempts=max_attempts)
    s.root = f"http://127.0.0.1:{port}/cwms-data/"  # ty: ignore[missing-attribute]
    return s


def _timeouts(monkeypatch: pytest.MonkeyPatch, *, connect: str, read: str, total: str) -> None:
    monkeypatch.setenv("CWMS_TOOLS_CONNECT_TIMEOUT", connect)
    monkeypatch.setenv("CWMS_TOOLS_READ_TIMEOUT", read)
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", total)


# --------------------------------------------------------------------------
# End to end: CLI and MCP against a server that stalls
# --------------------------------------------------------------------------


@pytest.fixture
def live_session(tmp_path, monkeypatch: pytest.MonkeyPatch):
    def configure(port: int) -> None:
        root = f"http://127.0.0.1:{port}/cwms-data/"
        monkeypatch.setenv("CWMS_TOOLS_API_ROOT", root)
        session._state["config"] = None
        cwms.init_session(api_root=root, pool_connections=4)
        session.configure_session()

    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield configure
    cache.close()
    set_cache(None)
    session._state["config"] = None


def _mcp_value(server=None) -> tuple[bool, dict]:
    server = server or build_server()
    result = asyncio.run(
        server.call_tool(
            "cwms_get_value", arguments={"office": "SWT", "name": "FOSS", "parameter": "Elev"}
        )
    )
    structured = result.structured_content or {}
    return bool(result.is_error), structured.get("result", structured)


def _cli_value() -> dict:
    result = runner.invoke(app, ["value", "get", "SWT/FOSS/Elev"])
    assert result.exit_code != 0
    return json.loads(result.stdout)["results"][0]["error"]


def _assert_timeout_envelope(err: dict) -> None:
    assert err["code"] == "upstream_error"
    assert err["temporary"] is True
    assert err["retry_after_ms"] == deadline.TIMEOUT_RETRY_AFTER_MS
    assert "timed out" in err["message"]


# (read timeout, overall deadline): the read timeout fires first, then the
# deadline clamps a read timeout that would otherwise outlast it.
_STALL_CASES = [("0.3", "5"), ("30", "0.6")]


@pytest.mark.parametrize(("read", "total"), _STALL_CASES)
def test_cli_stalled_server_returns_timeout_envelope_within_budget(
    silent, live_session, monkeypatch, read, total
) -> None:
    _timeouts(monkeypatch, connect="0.5", read=read, total=total)
    live_session(silent.port)
    started = time.monotonic()
    err = _cli_value()
    assert time.monotonic() - started < min(float(read), float(total)) + SLACK_S
    _assert_timeout_envelope(err)


@pytest.mark.parametrize(("read", "total"), _STALL_CASES)
def test_mcp_stalled_server_returns_timeout_envelope_within_budget(
    silent, live_session, monkeypatch, read, total
) -> None:
    _timeouts(monkeypatch, connect="0.5", read=read, total=total)
    live_session(silent.port)
    server = build_server()  # built before the clock starts: only the call is timed
    started = time.monotonic()
    is_error, payload = _mcp_value(server)
    assert time.monotonic() - started < min(float(read), float(total)) + SLACK_S
    assert is_error is True
    _assert_timeout_envelope(payload["error"])


def test_slow_drip_body_is_bounded_by_the_deadline_not_the_read_timeout(
    scripted, live_session, monkeypatch
) -> None:
    """A byte every 0.1 s never trips a 5 s read timeout; the deadline must."""
    srv = _serve(scripted, _drip)
    _timeouts(monkeypatch, connect="0.5", read="5", total="0.7")
    live_session(srv.port)
    started = time.monotonic()
    err = _cli_value()
    assert time.monotonic() - started < 0.7 + SLACK_S  # the drip would last ~100 s
    _assert_timeout_envelope(err)


# --------------------------------------------------------------------------
# Retry policy
# --------------------------------------------------------------------------


def test_transient_503_then_200_honors_retry_after_and_backoff(
    scripted, sleeps, monkeypatch
) -> None:
    def script(h, n):
        if n == 1:
            _status(h, 503, "2")
        elif n == 2:
            _status(h, 503, None)
        else:
            _ok(h)

    srv = _serve(scripted, script)
    resp = _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert resp.status_code == 200
    assert resp.json() == {"ok": 1}
    assert srv.hits == 3
    # Retry-After (2 s) beats the 0.5 s backoff once; then plain backoff 0.5 * 2.
    assert sleeps == [2.0, 1.0]


def test_retries_are_capped_and_the_last_response_is_returned(scripted, sleeps) -> None:
    srv = _serve(scripted, lambda h, n: _status(h, 503, None))
    resp = _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert resp.status_code == 503
    assert srv.hits == transport.MAX_ATTEMPTS
    assert sleeps == [0.5, 1.0, 2.0]


def test_non_retryable_status_is_not_retried(scripted, sleeps) -> None:
    srv = _serve(scripted, lambda h, n: _status(h, 500, None))
    resp = _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert resp.status_code == 500
    assert srv.hits == 1
    assert sleeps == []


def test_retry_after_beyond_the_remaining_budget_is_not_slept(
    scripted, sleeps, live_session, monkeypatch
) -> None:
    srv = _serve(scripted, lambda h, n: _status(h, 503, "5"))
    _timeouts(monkeypatch, connect="0.5", read="5", total="1")
    live_session(srv.port)
    started = time.monotonic()
    err = _cli_value()
    assert time.monotonic() - started < 1.0 + SLACK_S
    assert sleeps == []  # a 5 s pause never fits a 1 s budget
    assert srv.hits == 1
    assert err["code"] == "upstream_error"
    assert err["temporary"] is True
    assert err["retry_after_ms"] == 5000


def test_backoff_never_sleeps_past_the_deadline(scripted, sleeps, monkeypatch) -> None:
    srv = _serve(scripted, lambda h, n: _status(h, 503, None))
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.8")
    with deadline.scope():
        resp = _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert resp.status_code == 503
    assert all(s < 0.8 for s in sleeps)
    assert sleeps == [0.5]  # the 1.0 s second pause no longer fits


def test_connection_errors_are_retried(sleeps) -> None:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()  # nothing listens: connection refused
    with pytest.raises(requests.ConnectionError):
        _session(port).get(f"http://127.0.0.1:{port}/x")
    assert sleeps == [0.5, 1.0, 2.0]


def test_default_timeout_is_injected_when_the_caller_passes_none(silent, monkeypatch) -> None:
    _timeouts(monkeypatch, connect="0.5", read="0.3", total="60")
    started = time.monotonic()
    with pytest.raises(requests.ReadTimeout):
        _session(silent.port).get(f"http://127.0.0.1:{silent.port}/x")
    assert time.monotonic() - started < 0.3 + SLACK_S  # no timeout: hangs forever
    assert silent.hits == 1  # a read timeout is not retried


def test_an_explicit_caller_timeout_is_kept(silent, monkeypatch) -> None:
    _timeouts(monkeypatch, connect="0.5", read="30", total="60")
    started = time.monotonic()
    with pytest.raises(requests.ReadTimeout):
        _session(silent.port).get(f"http://127.0.0.1:{silent.port}/x", timeout=0.2)
    assert time.monotonic() - started < 0.2 + SLACK_S  # the 30 s default would apply otherwise


def test_streaming_requests_are_left_unbuffered(scripted) -> None:
    srv = _serve(scripted, lambda h, n: _ok(h))
    with _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x", stream=True) as resp:
        assert resp.raw.read() == b'{"ok": 1}'


# --------------------------------------------------------------------------
# Deadline propagation
# --------------------------------------------------------------------------


def test_deadline_is_visible_in_submitted_worker_threads(monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "30")
    concurrency._reset_for_tests()
    try:
        assert concurrency.submit(deadline.remaining).result() is None  # no budget set
        with deadline.scope():
            left = concurrency.submit(deadline.remaining).result()
        assert left is not None
        assert 0 < left <= 30
    finally:
        concurrency._reset_for_tests()


def test_deadline_is_visible_in_run_sync_workers(monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "30")
    concurrency._reset_for_tests()

    async def go() -> float | None:
        with deadline.scope():
            return await concurrency.run_sync(deadline.remaining)

    try:
        left = asyncio.run(go())
    finally:
        concurrency._reset_for_tests()
    assert left is not None
    assert 0 < left <= 30


def test_scope_restores_the_previous_budget() -> None:
    deadline.clear()
    assert deadline.remaining() is None
    with deadline.scope():
        assert deadline.remaining() is not None
    assert deadline.remaining() is None


# --------------------------------------------------------------------------
# Configuration: lazy env resolution, isolation, config show
# --------------------------------------------------------------------------


def test_settings_resolve_lazily_and_reject_bad_values(monkeypatch) -> None:
    assert deadline.resolved_timeouts() == {
        "connect_timeout_s": 5.0,
        "read_timeout_s": 30.0,
        "deadline_s": 60.0,
    }
    _timeouts(monkeypatch, connect="1.5", read="2", total="9")
    assert deadline.resolved_timeouts() == {
        "connect_timeout_s": 1.5,
        "read_timeout_s": 2.0,
        "deadline_s": 9.0,
    }
    for bad in ("junk", "0", "-3", "nan", "inf", ""):
        _timeouts(monkeypatch, connect=bad, read=bad, total=bad)
        assert deadline.connect_timeout() == 5.0
        assert deadline.read_timeout() == 30.0
        assert deadline.overall_deadline() == 60.0


def test_isolation_ignores_the_timeout_env_vars(monkeypatch) -> None:
    _timeouts(monkeypatch, connect="1", read="2", total="3")
    monkeypatch.setenv("_CWMS_TOOLS_ISOLATED", "1")
    assert deadline.resolved_timeouts() == {
        "connect_timeout_s": 5.0,
        "read_timeout_s": 30.0,
        "deadline_s": 60.0,
    }


def test_config_show_reports_timeouts_and_isolated_ignores_them(monkeypatch) -> None:
    _timeouts(monkeypatch, connect="1", read="2", total="3")
    plain = runner.invoke(app, ["--machine", "config", "show", "--resolved"])
    assert plain.exit_code == 0, plain.output
    got = json.loads(plain.stdout)
    assert (got["connect_timeout_s"], got["read_timeout_s"], got["deadline_s"]) == (1, 2, 3)
    assert {
        "CWMS_TOOLS_CONNECT_TIMEOUT",
        "CWMS_TOOLS_READ_TIMEOUT",
        "CWMS_TOOLS_DEADLINE",
    } <= set(got["env_inputs_read"])

    iso = runner.invoke(app, ["--machine", "--isolated", "config", "show", "--resolved"])
    assert iso.exit_code == 0, iso.output
    got = json.loads(iso.stdout)
    assert (got["connect_timeout_s"], got["read_timeout_s"], got["deadline_s"]) == (5, 30, 60)


# --------------------------------------------------------------------------
# Session wiring
# --------------------------------------------------------------------------


def test_configure_session_mounts_the_bounded_adapter_on_both_schemes() -> None:
    session._state["config"] = None
    try:
        cfg = session.configure_session()
        for prefix in ("https://", "http://"):
            adapter = cwms.api.SESSION.get_adapter(prefix + "example.test/")
            assert isinstance(adapter, transport.BoundedAdapter)
            assert adapter.max_retries.total == 0
            assert adapter._pool_maxsize == cfg.pool_connections
    finally:
        session._state["config"] = None


def test_office_preflight_session_is_bounded_and_single_attempt() -> None:
    offices._preflight_session = None
    try:
        sess = offices._preflight_session_for(requests.Session())
        adapter = sess.get_adapter("https://example.test/")
        assert isinstance(adapter, transport.BoundedAdapter)
        assert adapter._max_attempts == 1
    finally:
        offices._preflight_session = None


def test_preflight_fetch_honors_the_call_deadline(silent, monkeypatch) -> None:
    root = f"http://127.0.0.1:{silent.port}/cwms-data/"
    cwms.init_session(api_root=root, pool_connections=4)
    offices._preflight_session = None
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.4")
    started = time.monotonic()
    try:
        with deadline.scope(), pytest.raises(requests.Timeout):
            offices._fetch_directory_bounded()
    finally:
        offices._preflight_session = None
    assert time.monotonic() - started < 0.4 + SLACK_S  # the preflight's own read bound is 10 s


# --------------------------------------------------------------------------
# Body reads: the socket timeout is re-armed against the remaining budget
# --------------------------------------------------------------------------


def _drip_every(interval: float):
    def script(h, _n):
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Length", "1000")
        h.end_headers()
        with contextlib.suppress(OSError):
            for _ in range(1000):
                h.wfile.write(b" ")
                h.wfile.flush()
                time.sleep(interval)

    return script


def _late_byte_then_silence(h, _n):
    h.send_response(200)
    h.send_header("Content-Length", "1000")
    h.end_headers()
    h.wfile.flush()
    with contextlib.suppress(OSError):
        time.sleep(4.5)
        h.wfile.write(b" ")
        h.wfile.flush()
        time.sleep(12)


def test_chunks_arriving_inside_the_read_timeout_still_stop_at_the_deadline(
    scripted, monkeypatch
) -> None:
    srv = _serve(scripted, _drip_every(4.5))  # gaps well under the 30 s read timeout
    _timeouts(monkeypatch, connect="0.5", read="30", total="5")
    started = time.monotonic()
    with deadline.scope(), pytest.raises(requests.Timeout):
        _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    # Unbounded, the socket timeout (clamped to 5 s at attempt start) restarts at each
    # chunk, so the call would run on to t=9.5 s.
    assert time.monotonic() - started < 5.0 + SLACK_S


@pytest.mark.parametrize("protocol", ["HTTP/1.0", "HTTP/1.1"])  # close vs keep-alive reply
def test_a_late_byte_then_silence_does_not_wait_a_full_read_timeout(
    scripted, monkeypatch, protocol
) -> None:
    monkeypatch.setattr(_Handler, "protocol_version", protocol)
    srv = _serve(scripted, _late_byte_then_silence)
    _timeouts(monkeypatch, connect="0.5", read="30", total="5")
    started = time.monotonic()
    with deadline.scope(), pytest.raises(requests.Timeout):
        _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    # The byte at 4.5 s leaves 0.5 s; a socket timeout still clamped to the original 5 s
    # would wait on to ~9.5 s.
    assert time.monotonic() - started < 5.0 + SLACK_S


def test_body_read_timeout_is_a_timeout_not_a_retried_connection_error(
    scripted, sleeps, live_session, monkeypatch
) -> None:
    def partial_then_stall(h, _n):
        h.send_response(200)
        h.send_header("Content-Length", "1000")
        h.end_headers()
        h.wfile.write(b" " * 10)
        h.wfile.flush()
        with contextlib.suppress(OSError):
            time.sleep(10)

    srv = _serve(scripted, partial_then_stall)
    _timeouts(monkeypatch, connect="0.5", read="0.3", total="10")
    live_session(srv.port)
    err = _cli_value()
    assert srv.hits == 1
    assert sleeps == []
    _assert_timeout_envelope(err)


def test_requests_identity_encoding_and_decodes_a_gzip_reply_anyway(scripted) -> None:
    seen: list[str | None] = []
    payload = gzip.compress(b'{"ok": 1}')

    def script(h, _n):
        seen.append(h.headers.get("Accept-Encoding"))
        h.send_response(200)
        h.send_header("Content-Type", "application/json")
        h.send_header("Content-Encoding", "gzip")
        h.send_header("Content-Length", str(len(payload)))
        h.end_headers()
        h.wfile.write(payload)

    srv = _serve(scripted, script)
    resp = _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert seen == ["identity"]
    assert resp.json() == {"ok": 1}


# --------------------------------------------------------------------------
# Executor queue time is bounded by the deadline
# --------------------------------------------------------------------------


@pytest.fixture
def one_worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[threading.Event]:
    """A 1-worker pool whose only worker is held by an event-gated blocker."""
    monkeypatch.setenv("CWMS_TOOLS_WORKERS", "1")
    concurrency._reset_for_tests()
    started, release = threading.Event(), threading.Event()
    blocker = concurrency.submit(lambda: (started.set(), release.wait(10)))
    assert started.wait(5)
    yield release
    release.set()
    blocker.result(timeout=5)
    concurrency._reset_for_tests()


def test_run_sync_gives_up_on_a_queued_task_at_the_deadline(one_worker, monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")
    ran: list[bool] = []

    async def go() -> None:
        with deadline.scope():
            await concurrency.run_sync(lambda: ran.append(True))

    started = time.monotonic()
    with pytest.raises(CwmsToolsError) as exc:
        asyncio.run(go())
    assert time.monotonic() - started < 0.3 + 0.25 + SLACK_S  # the worker is held for 10 s
    one_worker.set()
    concurrency.get_executor().submit(lambda: None).result(timeout=5)  # drain the queue
    assert ran == []  # the cancelled callable never ran
    env = exc.value.envelope
    assert (env.code, env.temporary) == ("upstream_error", True)
    assert env.retry_after_ms == deadline.TIMEOUT_RETRY_AFTER_MS


def test_run_bounded_gives_up_on_a_queued_task_at_the_deadline(one_worker, monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")
    ran: list[bool] = []
    started = time.monotonic()
    with deadline.scope(), pytest.raises(CwmsToolsError):
        concurrency.run_bounded(lambda: ran.append(True))
    assert time.monotonic() - started < 0.3 + 0.25 + SLACK_S  # the worker is held for 10 s
    one_worker.set()
    concurrency.get_executor().submit(lambda: None).result(timeout=5)
    assert ran == []


def test_run_sync_and_run_bounded_pass_results_and_kwargs_through() -> None:
    concurrency._reset_for_tests()
    try:
        assert concurrency.run_bounded(lambda a, b=0: a + b, 1, b=2) == 3
        assert asyncio.run(concurrency.run_sync(lambda a, b=0: a + b, 1, b=2)) == 3
    finally:
        concurrency._reset_for_tests()


def test_a_spent_budget_fails_before_queueing(monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.01")
    with deadline.scope():
        time.sleep(0.05)
        with pytest.raises(CwmsToolsError):
            concurrency.run_bounded(lambda: None)


# --------------------------------------------------------------------------
# with_status threshold wait honors the overall deadline
# --------------------------------------------------------------------------


def test_threshold_wait_is_clamped_to_the_overall_deadline(monkeypatch) -> None:
    from datetime import UTC, datetime

    from cwms_tools.core import values

    gate = threading.Event()
    monkeypatch.setattr(values, "_resolve_raw", lambda **_k: gate.wait(10))
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")
    started = time.monotonic()
    with deadline.scope():
        out = values._resolve_thresholds_with_timeout(
            timeout=10.0,
            office="SWT",
            location="FOSS",
            parameter="Elev",
            observation=1.0,
            unit="EN",
            at=datetime.now(UTC),
        )
    gate.set()
    assert out == ([], "unknown", "timed_out", [], None)
    assert time.monotonic() - started < 0.3 + SLACK_S  # the lookup blocks for 10 s


def test_threshold_lookup_does_not_start_when_the_budget_is_spent(monkeypatch) -> None:
    from datetime import UTC, datetime

    from cwms_tools.core import values

    called: list[bool] = []
    monkeypatch.setattr(values, "_resolve_raw", lambda **_k: called.append(True))
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.01")
    with deadline.scope():
        time.sleep(0.05)
        out = values._resolve_thresholds_with_timeout(
            timeout=10.0,
            office="SWT",
            location="FOSS",
            parameter="Elev",
            observation=1.0,
            unit="EN",
            at=datetime.now(UTC),
        )
    assert out == ([], "unknown", "timed_out", [], None)
    assert called == []


# --------------------------------------------------------------------------
# Retry-After parsing never overflows
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw",
    [
        "9" * 400,
        "9" * 12,
        "99999999999",
        "\u00b2",
        "1e400",
        "Wed, 01 Jan 99999999999999999999 00:00:00 GMT",
    ],
)
def test_absurd_retry_after_values_are_capped_or_ignored(raw: str) -> None:
    from cwms_tools.core.errors import retry_after_ms_from_response

    class _R:
        headers = {"Retry-After": raw}  # noqa: RUF012

    ms = retry_after_ms_from_response(_R())
    assert ms is None or 0 <= ms <= 86_400_000


def test_an_overflowing_retry_after_date_is_ignored(monkeypatch) -> None:
    """`parsedate_to_datetime` raises OverflowError for absurd years on CPython 3.11-3.13."""
    from cwms_tools.core import errors

    def boom(_raw: str):
        raise OverflowError("Python int too large to convert to C int")

    monkeypatch.setattr(errors, "parsedate_to_datetime", boom)

    class _R:
        headers = {"Retry-After": "Wed, 01 Jan 99999999999999999999 00:00:00 GMT"}  # noqa: RUF012

    assert errors.retry_after_ms_from_response(_R()) is None


def test_a_huge_retry_after_is_surfaced_not_slept_and_does_not_crash(scripted, sleeps) -> None:
    srv = _serve(scripted, lambda h, n: _status(h, 503, "9" * 400))
    resp = _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert resp.status_code == 503
    assert srv.hits == 1
    assert sleeps == []


# --------------------------------------------------------------------------
# Test-suite plumbing and the streaming caveat
# --------------------------------------------------------------------------


def test_integration_tests_keep_the_real_backoff() -> None:
    from tests.conftest import stub_retry_sleep_applies

    assert stub_retry_sleep_applies({"test_x": 1}) is True
    assert stub_retry_sleep_applies({"integration": 1}) is False


def test_nothing_in_src_streams_responses() -> None:
    """Streamed responses bypass body bounding; keep it that way or bound them."""
    root = pathlib.Path(cwms_tools_root())
    offenders = [
        str(p)
        for p in root.rglob("*.py")
        if "stream=True" in p.read_text() and p.name != "transport.py"
    ]
    assert offenders == []


def cwms_tools_root() -> str:
    import cwms_tools

    return str(pathlib.Path(cwms_tools.__file__).parent)


# --------------------------------------------------------------------------
# Watchdog: header / chunk-size lines trickling in under the read timeout
# --------------------------------------------------------------------------


def _trickle_status_line(h, _n):
    with contextlib.suppress(OSError):
        for byte in b"HTTP/1.1 200 OK" + b"K" * 200:
            h.wfile.write(bytes([byte]))
            h.wfile.flush()
            time.sleep(0.1)


def _trickle_chunk_size_line(h, _n):
    h.send_response(200)
    h.send_header("Transfer-Encoding", "chunked")
    h.end_headers()
    with contextlib.suppress(OSError):
        for _ in range(500):
            h.wfile.write(b"1")  # a chunk-size line that never ends
            h.wfile.flush()
            time.sleep(0.1)


@pytest.mark.parametrize("protocol", ["HTTP/1.0", "HTTP/1.1"])
@pytest.mark.parametrize("script", [_trickle_status_line, _trickle_chunk_size_line])
def test_trickled_status_or_chunk_lines_stop_at_the_deadline(
    scripted, monkeypatch, script, protocol
) -> None:
    monkeypatch.setattr(_Handler, "protocol_version", protocol)
    srv = _serve(scripted, script)
    # Each byte arrives well inside the 5 s read timeout: only a watchdog can stop it.
    _timeouts(monkeypatch, connect="0.5", read="5", total="0.6")
    started = time.monotonic()
    with deadline.scope(), pytest.raises(requests.Timeout) as exc:
        _session(srv.port).get(f"http://127.0.0.1:{srv.port}/x")
    assert time.monotonic() - started < 0.6 + SLACK_S  # the trickle lasts 20+ s
    assert isinstance(exc.value, deadline.DeadlineExceeded)
    assert srv.hits == 1  # a watchdog kill is not retried


@pytest.mark.parametrize("protocol", ["HTTP/1.0", "HTTP/1.1"])
def test_the_attempt_socket_is_always_resolved_for_a_real_connection(
    scripted, monkeypatch, protocol
) -> None:
    """Re-arming and the watchdog both need the live socket; fail loudly if the hook
    stops capturing it on this CPython/urllib3."""
    monkeypatch.setattr(_Handler, "protocol_version", protocol)
    srv = _serve(scripted, lambda h, n: _ok(h))
    seen: list[object] = []
    original = transport._Watchdog.register
    monkeypatch.setattr(
        transport._Watchdog,
        "register",
        lambda self, sock: (seen.append(sock), original(self, sock))[1],
    )
    sess = _session(srv.port)
    for _ in range(2):  # a fresh connection, then (HTTP/1.1) a reused one
        with deadline.scope():
            assert sess.get(f"http://127.0.0.1:{srv.port}/x").status_code == 200
    assert len(seen) == 2


def test_the_watchdog_timer_is_cancelled_when_an_attempt_ends(scripted, monkeypatch) -> None:
    srv = _serve(scripted, lambda h, n: _ok(h))
    before = threading.active_count()
    sess = _session(srv.port)
    with deadline.scope():
        for _ in range(5):
            sess.get(f"http://127.0.0.1:{srv.port}/x")
    time.sleep(0.1)
    assert threading.active_count() <= before + 1  # no timer thread left per request


@pytest.mark.parametrize(
    ("tool", "args"),
    [("cwms_list_offices", {}), ("cwms_publishers_for_parameter", {"parameter": "Elev"})],
)
def test_mcp_tool_returns_an_envelope_when_the_deadline_passes_in_the_queue(
    one_worker, monkeypatch, tool, args
) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")
    server = build_server()  # built before the clock starts: only the call is timed
    started = time.monotonic()
    result = asyncio.run(server.call_tool(tool, arguments=args))
    assert time.monotonic() - started < 0.3 + 0.25 + SLACK_S  # the worker is held for 10 s
    assert result.is_error is True
    err = (result.structured_content or {}).get("result", {})["error"]
    assert (err["code"], err["temporary"]) == ("upstream_error", True)
    assert err["retry_after_ms"] == deadline.TIMEOUT_RETRY_AFTER_MS
    assert err["code"] in TOOL_ERROR_CODES[tool]


# --------------------------------------------------------------------------
# Review round 3: watchdog/pool race, proxies, zero-padded Retry-After, resource errors
# --------------------------------------------------------------------------


def test_a_disarmed_watchdog_never_touches_a_socket_later(monkeypatch) -> None:
    """A late `_fire` after disarm must not shut down a socket the pool may have reused."""
    a, b = socket.socketpair()
    try:
        wd = transport._Watchdog(None)
        wd.register(a)
        wd.disarm()
        wd._fire()  # the timer thread losing the race
        assert wd.fired is False
        a.sendall(b"x")  # still usable
        assert b.recv(1) == b"x"
    finally:
        a.close()
        b.close()


def test_disarm_waits_for_an_in_flight_fire() -> None:
    a, b = socket.socketpair()
    in_kill, proceed = threading.Event(), threading.Event()
    wd = transport._Watchdog(None)
    wd.register(a)

    def slow_kill(sock: socket.socket) -> None:
        in_kill.set()
        proceed.wait(5)
        sock.shutdown(socket.SHUT_RDWR)

    wd._kill = slow_kill
    firing = threading.Thread(target=wd._fire)
    firing.start()
    assert in_kill.wait(5)
    disarmed = threading.Event()
    threading.Thread(target=lambda: (wd.disarm(), disarmed.set())).start()
    assert not disarmed.wait(0.2)  # blocked behind the in-flight fire
    proceed.set()
    assert disarmed.wait(5)
    firing.join(5)
    a.close()
    b.close()


def test_a_connection_released_to_the_pool_is_detached_from_the_watchdog() -> None:
    a, b = socket.socketpair()
    wd = transport._Watchdog(None)
    wd.register(a)

    class _Conn:
        closed = False

        def close(self) -> None:
            self.closed = True

    pooled: list[object] = []
    base = type("Base", (), {"_put_conn": lambda self, conn: pooled.append(conn)})
    pool = type("P", (transport._WatchedPoolMixin, base), {})()
    transport._local.watchdog = wd
    try:
        conn = _Conn()
        pool._put_conn(conn)
        assert wd.sock is None and pooled == [conn] and conn.closed is False
        wd.fired = True  # a fired watchdog's connection must not be pooled live
        conn2 = _Conn()
        pool._put_conn(conn2)
        assert conn2.closed is True
    finally:
        transport._local.watchdog = None
        a.close()
        b.close()


def test_proxy_managers_use_the_watched_connections() -> None:
    adapter = transport.BoundedAdapter()
    manager = adapter.proxy_manager_for("http://127.0.0.1:9")
    assert manager.pool_classes_by_scheme == transport._POOL_CLASSES


def test_a_trickled_status_line_through_a_proxy_is_cut_at_the_deadline(
    scripted, monkeypatch
) -> None:
    proxy = _serve(scripted, _trickle_status_line)  # the stub proxy answers any GET
    _timeouts(monkeypatch, connect="0.5", read="5", total="0.6")
    sess = _session(proxy.port)
    started = time.monotonic()
    with deadline.scope(), pytest.raises(requests.Timeout):
        sess.get(
            "http://upstream.invalid/x",
            proxies={"http": f"http://127.0.0.1:{proxy.port}"},
        )
    assert time.monotonic() - started < 0.6 + SLACK_S  # the trickle lasts 20+ s


def test_zero_padded_retry_after_is_not_treated_as_huge() -> None:
    from cwms_tools.core.errors import retry_after_ms_from_response

    class _R:
        headers = {"Retry-After": "0000000001"}  # noqa: RUF012

    assert retry_after_ms_from_response(_R()) == 1000


def test_offices_resource_reports_a_deadline_as_a_structured_jsonrpc_error(
    one_worker, monkeypatch
) -> None:
    from fastmcp.exceptions import McpError

    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.3")

    server = build_server()  # built before the clock starts: only the read is timed

    async def read() -> None:
        await server.read_resource("cwms://offices")

    started = time.monotonic()
    with pytest.raises(Exception) as exc:  # noqa: PT011
        asyncio.run(read())
    assert time.monotonic() - started < 0.3 + 0.25 + SLACK_S  # the worker is held for 10 s
    err = exc.value
    while err is not None and not isinstance(err, McpError):
        err = err.__cause__ or err.__context__
    assert isinstance(err, McpError), repr(exc.value)
    data = err.error.data
    assert data["machine_code"] == "upstream_error"
    assert data["temporary"] is True
    assert data["retry_after_ms"] == deadline.TIMEOUT_RETRY_AFTER_MS
    assert "human_message" in data
