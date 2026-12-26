"""Drive one read through the real producers on both surfaces, stubbing only HTTP.

Each call asserts that CLI and MCP agree field for field (AGENTS.md, "CLI <-> MCP
parity") and that the output is strict JSON, then returns the shared payload.
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import responses
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core.cache import get_cache
from cwms_tools.mcp.server import build_server

API_ROOT = "https://example.test/cwms-data/"
TS_ID = "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev"
SPEC = "SWT/FOSS/Elev"
PLACE = {"office": "SWT", "name": "FOSS", "parameter": "Elev"}
_runner = CliRunner()


def _reject_constant(name: str) -> Any:
    raise AssertionError(f"output is not strict JSON: {name}")


def strict_loads(text: str) -> Any:
    return json.loads(text, parse_constant=_reject_constant)


def series_body(rows: list[Any], *, units: Any = "ft", **extra: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"values": rows, "value-columns": [], **extra}
    if units is not None:
        body["units"] = units
    return body


def stub_catalog(mocked: responses.RequestsMock) -> None:
    mocked.add(responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]})


def stub_series(mocked: responses.RequestsMock, body: dict[str, Any]) -> None:
    # json.dumps emits bare NaN/Infinity, which is what a sloppy upstream would send.
    mocked.add(
        responses.GET,
        re.compile(rf"{re.escape(API_ROOT)}timeseries\?.*"),
        body=json.dumps(body),
        content_type="application/json",
    )


def cli(argv: list[str]) -> dict[str, Any]:
    result = _runner.invoke(app, ["--machine", *argv])
    out = strict_loads(result.stdout or result.stderr)
    if argv[:2] == ["value", "get"] and "results" in out:  # its batch envelope
        item = out["results"][0]
        return item["data"] if item["ok"] else {"error": item["error"]}
    return out


def mcp(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = asyncio.run(build_server().call_tool(tool, arguments=args))
    structured = strict_loads(json.dumps(result.structured_content))
    payload = structured.get("result", structured)
    assert payload["ok"] is not result.is_error
    return {k: v for k, v in payload.items() if k not in {"ok", "source"}}


def _agree(cli_out: dict[str, Any], mcp_out: dict[str, Any]) -> dict[str, Any]:
    if "error" in mcp_out:
        assert "error" in cli_out, cli_out
        for key in ("code", "message", "temporary"):
            assert cli_out["error"][key] == mcp_out["error"][key]
        reasons = [out["error"].get("details", {}).get("reason") for out in (cli_out, mcp_out)]
        assert reasons[0] == reasons[1]
    else:
        assert cli_out == mcp_out
    return mcp_out


def read_value(detail: str, *, with_status: bool = False) -> dict[str, Any]:
    get_cache().clear()
    argv = ["value", "get", SPEC, "--detail", detail, "--window-hours", "8784"]
    args = {**PLACE, "detail": detail, "window_hours": 8784, "with_status": with_status}
    return _agree(
        cli([*argv, *(["--with-status"] if with_status else [])]), mcp("cwms_get_value", args)
    )


def read_history(detail: str, begin: str, end: str, rollup: str = "raw") -> dict[str, Any]:
    argv = ["value", "history", SPEC, "--begin", begin, "--end", end]
    args = {**PLACE, "begin_iso": begin, "end_iso": end, "rollup": rollup, "detail": detail}
    return _agree(
        cli([*argv, "--rollup", rollup, "--detail", detail]), mcp("cwms_get_history", args)
    )


def level_id(name: str) -> str:
    return f"FOSS.Elev.Inst.0.{name}"


def read_with_levels(
    detail: str, levels: dict[str, dict[str, Any]], *, observation: float = 20.0, units: Any = "ft"
) -> dict[str, Any]:
    """`levels` maps a specified level name to `{value, unit, seasonal}`."""
    now = datetime.now(tz=UTC)
    listing = [
        {
            "location-level-id": level_id(name),
            "specified-level-id": name,
            "level-date": "2000-01-01T00:00:00Z",
        }
        for name in levels
    ]

    def level(request):
        url = unquote(request.url)
        spec = next(v for k, v in levels.items() if level_id(k) in url)
        unit, value = spec.get("unit"), spec["value"]
        if not spec.get("seasonal"):
            body: dict[str, Any] = {"constant-value": value, "level-units-id": unit}
        elif "/timeseries" in url:
            body = {"units": unit, "values": [[int(now.timestamp() * 1000), value, 0]]}
        else:  # the configuration names a unit even when the value read does not
            body = {"seasonal-values": [{"value": 1}], "level-units-id": "ft"}
        return 200, {"Content-Type": "application/json"}, json.dumps(body)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        stub_catalog(mocked)
        at = int((now - timedelta(minutes=5)).timestamp() * 1000)
        stub_series(mocked, series_body([[at, observation, 0]], units=units))
        mocked.add(responses.GET, f"{API_ROOT}levels", json={"levels": listing})
        mocked.add_callback(responses.GET, re.compile(rf"{API_ROOT}levels/.*"), callback=level)
        return read_value(detail, with_status=True)
