"""Both MCP protocol eras serve the same contract.

FastMCP 4 negotiates the era per connection: `Client(mode="auto")` adopts the
sessionless 2026-07-28 revision via `server/discover`, `mode="legacy"` the
2025-11-25 initialize handshake. Each era must expose the same tools,
resources, instructions and error shapes. The modern era must advertise no
change notifications for this static catalog (FastMCP >= 4.2.5 serves
`subscriptions/listen` by default; `build_server` turns it off); the legacy
era keeps FastMCP's handshake defaults, unchanged since 4.0.11.

The same snapshot runs in memory and through the real `cwms-tools mcp serve`
launch path over stdio and streamable HTTP, in each era.
"""

from __future__ import annotations

import json
import os
import socket
import subprocess
import sys
import time
from typing import Any

import anyio
import fastmcp
import jsonschema
import mcp.types as mcp_types
import pytest
from fastmcp import Client
from fastmcp.client.transports import StdioTransport, StreamableHttpTransport
from mcp.shared.exceptions import MCPError

from cwms_tools.mcp.server import INSTRUCTIONS, build_server

MODERN = "2026-07-28"
LEGACY = "2025-11-25"
ERAS = [("auto", MODERN), ("legacy", LEGACY)]
# Per-request identifiers: checked for presence, excluded from cross-era equality.
_DYNAMIC = {"request_id", "protocol_request_id"}


def _stable(d: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in d.items() if k not in _DYNAMIC}


async def _snapshot(client: Client, expected_version: str) -> dict[str, Any]:
    """Everything a client sees that must not depend on the era."""
    assert client.protocol_version == expected_version
    assert client.instructions == INSTRUCTIONS

    caps = client.server_capabilities
    assert caps is not None
    assert caps.completions is None
    if expected_version == MODERN:
        # No listen stream, so no change notifications are advertised.
        assert caps.tools is not None and not caps.tools.list_changed
        assert caps.resources is not None
        assert not caps.resources.subscribe
        assert not caps.resources.list_changed
    else:
        assert caps.tools is not None and caps.tools.list_changed
        assert caps.resources is not None
        assert not caps.resources.subscribe
        assert caps.resources.list_changed

    tools = {
        t.name: t.model_dump(mode="json", exclude_none=True, by_alias=True)
        for t in await client.list_tools()
    }
    resources = {
        str(r.uri): r.model_dump(mode="json", exclude_none=True, by_alias=True)
        for r in await client.list_resources()
    }
    templates = {
        t.uri_template: t.model_dump(mode="json", exclude_none=True, by_alias=True)
        for t in await client.list_resource_templates()
    }

    ok = await client.call_tool(
        "cwms_get_overview_section", {"section_id": "orientation"}, raise_on_error=False
    )
    assert not ok.is_error
    jsonschema.validate(ok.structured_content, tools["cwms_get_overview_section"]["outputSchema"])

    bad = await client.call_tool(
        "cwms_get_overview_section", {"section_id": "nope"}, raise_on_error=False
    )
    assert bad.is_error
    assert bad.structured_content is not None
    tool_err = bad.structured_content["result"]["error"]
    assert tool_err["code"] == "not_found"
    assert isinstance(tool_err["request_id"], str)

    with pytest.raises(MCPError) as miss:
        await client.read_resource("cwms://overview/nope")
    assert miss.value.error.code == -32602
    res_err = miss.value.error.data
    assert isinstance(res_err, dict)
    assert res_err["machine_code"] == "not_found"
    assert res_err["uri"] == "cwms://overview/nope"
    assert isinstance(res_err["request_id"], str)

    contents = await client.read_resource("cwms://capabilities")
    assert isinstance(contents[0], mcp_types.TextResourceContents)
    capabilities = json.loads(contents[0].text)
    assert capabilities["fingerprint"]

    return {
        "fingerprint": capabilities["fingerprint"],
        "tools": tools,
        "resources": resources,
        "templates": templates,
        "ok": ok.structured_content,
        "tool_err": _stable(tool_err),
        "res_err": _stable(res_err),
    }


async def _in_memory_snapshots() -> dict[str, dict[str, Any]]:
    server = build_server()
    snaps = {}
    for mode, version in ERAS:
        async with Client(server, mode=mode) as client:
            snaps[version] = await _snapshot(client, version)
    return snaps


@pytest.fixture(scope="module")
def in_memory() -> dict[str, Any]:
    snaps = anyio.run(_in_memory_snapshots)
    assert snaps[MODERN] == snaps[LEGACY]
    return snaps[MODERN]


def test_eras_serve_identical_contract_in_memory(in_memory: dict) -> None:
    assert in_memory["tools"]


async def test_modern_era_refuses_subscriptions_listen() -> None:
    async with Client(build_server(), mode=MODERN) as client:
        with anyio.fail_after(10), pytest.raises(MCPError) as exc:
            await client.session.send_request(
                mcp_types.SubscriptionsListenRequest(
                    params=mcp_types.SubscriptionsListenRequestParams(
                        notifications=mcp_types.SubscriptionFilter(tools_list_changed=True)
                    )
                ),
                mcp_types.SubscriptionsListenResult,
            )
    assert exc.value.error.code == -32601


def test_opt_out_is_instance_local(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fastmcp.settings, "enable_subscriptions_listen", True)
    before = fastmcp.settings.enable_subscriptions_listen
    ours = build_server()
    other = fastmcp.FastMCP("other")
    assert ours._mcp_server.subscriptions is None
    assert "subscriptions/listen" not in ours._mcp_server._request_handlers
    assert fastmcp.settings.enable_subscriptions_listen is before
    assert other._mcp_server.subscriptions is not None
    assert "subscriptions/listen" in other._mcp_server._request_handlers


def test_opt_out_tolerates_global_switch_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fastmcp.settings, "enable_subscriptions_listen", False)
    assert build_server()._mcp_server.subscriptions is None


# --------------------------------------------------------------------------
# Real launch path: `cwms-tools mcp serve` over stdio and streamable HTTP
# --------------------------------------------------------------------------


def _serve_argv(*extra: str) -> list[str]:
    return [sys.executable, "-m", "cwms_tools.cli.app", "mcp", "serve", *extra]


@pytest.mark.parametrize(("mode", "version"), ERAS)
async def test_stdio_serves_same_contract(mode: str, version: str, in_memory: dict) -> None:
    argv = _serve_argv("--transport", "stdio")
    transport = StdioTransport(argv[0], argv[1:], env=dict(os.environ))
    async with Client(transport, mode=mode) as client:
        assert await _snapshot(client, version) == in_memory


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _run_http_server(argv: list[str], port: int, env: dict[str, str] | None = None):
    """Yield the URL of a server subprocess once it accepts connections, then stop it."""
    proc = subprocess.Popen(argv, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        with socket.socket() as s:
            if s.connect_ex(("127.0.0.1", port)) == 0:
                break
        time.sleep(0.1)
    else:  # pragma: no cover
        proc.kill()
        pytest.fail("streamable-http server did not start")
    yield f"http://127.0.0.1:{port}/mcp"
    proc.terminate()
    proc.wait(timeout=10)


@pytest.fixture(scope="module")
def http_server():
    port = _free_port()
    argv = _serve_argv("--transport", "streamable-http", "--host", "127.0.0.1", "--port", str(port))
    yield from _run_http_server(argv, port)


@pytest.mark.parametrize(("mode", "version"), ERAS)
async def test_streamable_http_serves_same_contract(
    http_server: str, mode: str, version: str, in_memory: dict
) -> None:
    async with Client(StreamableHttpTransport(http_server), mode=mode) as client:
        assert await _snapshot(client, version) == in_memory


#: The real server with its one upstream read stubbed, so progress needs no network.
_STUBBED_SERVER = """
import sys
from cwms_tools.core import publishers_index as p
from cwms_tools.mcp.server import build_server
p._gather_ts_ids = lambda *a, **k: []
p.offices_mod.require_known_office = str
build_server().run(transport="streamable-http", host="127.0.0.1", port=int(sys.argv[1]))
"""


@pytest.fixture(scope="module")
def stubbed_http_server(tmp_path_factory: pytest.TempPathFactory):
    port = _free_port()
    cache = str(tmp_path_factory.mktemp("cache"))
    yield from _run_http_server(
        [sys.executable, "-c", _STUBBED_SERVER, str(port)],
        port,
        env={**os.environ, "CWMS_TOOLS_CACHE_DIR": cache},
    )


@pytest.mark.parametrize(("mode", "version"), ERAS)
async def test_streamable_http_delivers_progress_in_order(
    stubbed_http_server: str, mode: str, version: str
) -> None:
    seen: list[tuple[float, float | None]] = []

    async def on_progress(done: float, total: float | None, message: str | None) -> None:
        seen.append((done, total))

    async with Client(StreamableHttpTransport(stubbed_http_server), mode=mode) as client:
        assert client.protocol_version == version
        args = {"parameter": "Elev", "offices": ["SWT", "MVS", "NWDM"]}
        result = await client.call_tool(
            "cwms_publishers_for_parameter", args, progress_handler=on_progress
        )
        await anyio.sleep(0.1)
    assert not result.is_error
    assert seen == [(1, 3), (2, 3), (3, 3)]
