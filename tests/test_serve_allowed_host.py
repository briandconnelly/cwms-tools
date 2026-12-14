"""`mcp serve --allowed-host` lets a proxy/tunnel Host through the loopback guard (#267)."""

from __future__ import annotations

import http.client
import json
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from contextlib import contextmanager

import pytest

PROXY_HOST = "mcp.example.com"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def _serve(*extra: str) -> Generator[int]:
    port = _free_port()
    argv = [sys.executable, "-m", "cwms_tools.cli.app", "mcp", "serve"]
    argv += ["--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port)]
    proc = subprocess.Popen([*argv, *extra], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)
        else:  # pragma: no cover
            pytest.fail("streamable-http server did not start")
        yield port
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def _status_with_host(port: int, host: str) -> int:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"})
        conn.request(
            "POST",
            "/mcp",
            body=body,
            headers={
                "Host": host,
                "Accept": "application/json, text/event-stream",
                "Content-Type": "application/json",
            },
        )
        return conn.getresponse().status
    finally:
        conn.close()


def test_foreign_host_rejected_without_allowed_host(monkeypatch) -> None:
    monkeypatch.delenv("FASTMCP_HTTP_ALLOWED_HOSTS", raising=False)
    with _serve() as port:
        assert _status_with_host(port, PROXY_HOST) == 421


def test_allowed_host_admits_proxy_host() -> None:
    with _serve("--allowed-host", PROXY_HOST, "--allowed-host", "127.0.0.1:*") as port:
        assert _status_with_host(port, PROXY_HOST) != 421
        assert _status_with_host(port, "evil.example.org") == 421
