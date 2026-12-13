"""Bounded upstream transport: timeouts, retry policy, per-call deadline (#220).

These use real local sockets (not `responses`), because the failure modes under
test - a server that never answers, a body that drips - happen below the layer
`responses` mocks.
"""

from __future__ import annotations

import asyncio
import contextlib
import http.server
import json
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
from cwms_tools.mcp.server import build_server

if TYPE_CHECKING:
    from collections.abc import Iterator

runner = CliRunner()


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
        srv.hits += 1  # ty: ignore[unresolved-attribute]
        srv.script(self, srv.hits)  # ty: ignore[unresolved-attribute]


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
    s.root = f"http://127.0.0.1:{port}/cwms-data/"  # ty: ignore[unresolved-attribute]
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


def _mcp_value() -> tuple[bool, dict]:
    result = asyncio.run(
        build_server().call_tool(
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
_STALL_CASES = [("0.3", "3"), ("30", "0.6")]


@pytest.mark.parametrize(("read", "total"), _STALL_CASES)
def test_cli_stalled_server_returns_timeout_envelope_within_budget(
    silent, live_session, monkeypatch, read, total
) -> None:
    _timeouts(monkeypatch, connect="0.5", read=read, total=total)
    live_session(silent.port)
    started = time.monotonic()
    err = _cli_value()
    assert time.monotonic() - started < min(float(read), float(total)) + 0.8
    _assert_timeout_envelope(err)


@pytest.mark.parametrize(("read", "total"), _STALL_CASES)
def test_mcp_stalled_server_returns_timeout_envelope_within_budget(
    silent, live_session, monkeypatch, read, total
) -> None:
    _timeouts(monkeypatch, connect="0.5", read=read, total=total)
    live_session(silent.port)
    started = time.monotonic()
    is_error, payload = _mcp_value()
    assert time.monotonic() - started < min(float(read), float(total)) + 0.8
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
    assert time.monotonic() - started < 1.5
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
    assert time.monotonic() - started < 1.0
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
    assert time.monotonic() - started < 1.0
    assert silent.hits == 1  # a read timeout is not retried


def test_an_explicit_caller_timeout_is_kept(silent, monkeypatch) -> None:
    _timeouts(monkeypatch, connect="0.5", read="30", total="60")
    started = time.monotonic()
    with pytest.raises(requests.ReadTimeout):
        _session(silent.port).get(f"http://127.0.0.1:{silent.port}/x", timeout=0.2)
    assert time.monotonic() - started < 1.0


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


def test_a_task_that_waits_past_its_budget_in_the_queue_fails_fast(monkeypatch) -> None:
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "0.05")
    concurrency._reset_for_tests()
    ran: list[bool] = []
    try:
        with deadline.scope():
            time.sleep(0.1)
            with pytest.raises(CwmsToolsError) as exc:
                concurrency.submit(lambda: ran.append(True)).result()
    finally:
        concurrency._reset_for_tests()
    assert ran == []
    assert exc.value.envelope.code == "upstream_error"
    assert exc.value.envelope.temporary is True
    assert exc.value.envelope.retry_after_ms == deadline.TIMEOUT_RETRY_AFTER_MS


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
    assert time.monotonic() - started < 1.2
