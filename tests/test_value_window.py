"""Look-back validation (#223).

Both surfaces share `core.timeutil.validate_window_hours`; these tests pin the
structured `invalid_field` envelope (no upstream call).
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import cwms
import pytest
import responses
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core import session, timeseries, timeutil, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.mcp.server import build_server

API_ROOT = "https://example.test/cwms-data/"
runner = CliRunner()

TS_ID = "FOSS.Elev.Inst.1Hour.0.Best"
TS_URL = re.compile(rf"{re.escape(API_ROOT)}timeseries\?.*")
BAD_HOURS = [0, -1, 8785, 10**20]


@pytest.fixture
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield
    set_cache(None)
    session._state["config"] = None


def _payload(points: Sequence[tuple[datetime, float | None]]) -> dict:
    return {
        "name": TS_ID,
        "units": "ft",
        "value-columns": [{"name": "date-time"}, {"name": "value"}, {"name": "quality-code"}],
        "values": [[int(t.timestamp() * 1000), v, 0] for t, v in points],
    }


def _catalog(mocked) -> None:
    mocked.add(responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]})


# --------------------------------------------------------------------------
# #223: validator
# --------------------------------------------------------------------------


@pytest.mark.parametrize("hours", [0, -1, 8785, 10**20, True, 1.5, "24", None])
def test_validate_window_hours_rejects(hours) -> None:
    with pytest.raises(CwmsToolsError) as exc:
        timeutil.validate_window_hours(hours)
    env = exc.value.envelope
    assert env.code is ErrorCode.INVALID_FIELD
    assert env.details is not None
    assert env.details.field == "window_hours"
    assert "8784" in (env.details.reason or "")


@pytest.mark.parametrize("hours", [1, 24, 8784])
def test_validate_window_hours_accepts(hours) -> None:
    assert timeutil.validate_window_hours(hours) == hours
    assert timeutil.window_from_hours(hours) == timedelta(hours=hours)


# --------------------------------------------------------------------------
# #223: no upstream call, every surface
# --------------------------------------------------------------------------


def _expect_invalid_window(env: dict, hours: int) -> None:
    assert env["code"] == "invalid_field"
    assert env["details"]["field"] == "window_hours"
    assert env["details"]["value"] == hours


@pytest.mark.parametrize("hours", [0, -1, 8785])
@pytest.mark.parametrize("fn", ["get_value", "get_profile"])
def test_core_rejects_bad_window_without_upstream(configured, fn, hours) -> None:
    args = ("SWT", "FOSS", "Elev") if fn == "get_value" else ("NWDP", "GWLW_S1", "Temp-Water")
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        with pytest.raises(CwmsToolsError) as exc:
            getattr(values, fn)(*args, window=timedelta(hours=hours))
        assert len(mocked.calls) == 0
    _expect_invalid_window(exc.value.envelope.model_dump(mode="json"), hours)


def _mcp(tool: str, args: dict):
    server = build_server()
    result = asyncio.run(server.call_tool(tool, arguments=args))
    structured = result.structured_content or {}
    return result, structured.get("result", structured)


MCP_VALUE = {"office": "SWT", "name": "FOSS", "parameter": "Elev"}
MCP_PROFILE = {"office": "NWDP", "name": "GWLW_S1", "parameter": "Temp-Water"}


@pytest.mark.parametrize("hours", BAD_HOURS)
@pytest.mark.parametrize(
    ("tool", "base"), [("cwms_get_value", MCP_VALUE), ("cwms_get_profile", MCP_PROFILE)]
)
def test_mcp_rejects_bad_window_without_upstream(configured, tool, base, hours) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        result, payload = _mcp(tool, {**base, "window_hours": hours})
        assert len(mocked.calls) == 0
    assert result.is_error is True
    assert payload["ok"] is False
    _expect_invalid_window(payload["error"], hours)


def _cli_error(argv: list[str]) -> dict:
    result = runner.invoke(app, argv)
    assert result.exit_code == 2, result.stdout + (result.stderr or "")
    out = json.loads(result.stdout or result.stderr)
    if "results" in out:  # value get batch envelope
        item = out["results"][0]
        assert item["ok"] is False
        return item["error"]
    return out["error"]


CLI_VALUE = ["value", "get", "SWT/FOSS/Elev"]
CLI_PROFILE = ["value", "profile", "NWDP/GWLW_S1/Temp-Water"]


@pytest.mark.parametrize("hours", BAD_HOURS)
@pytest.mark.parametrize("argv", [CLI_VALUE, CLI_PROFILE], ids=["value", "profile"])
def test_cli_rejects_bad_window_without_upstream(configured, argv, hours) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        err = _cli_error([*argv, "--window-hours", str(hours)])
        assert len(mocked.calls) == 0
    _expect_invalid_window(err, hours)


@pytest.mark.parametrize("hours", BAD_HOURS)
@pytest.mark.parametrize(
    ("cli", "tool", "base"),
    [(CLI_VALUE, "cwms_get_value", MCP_VALUE), (CLI_PROFILE, "cwms_get_profile", MCP_PROFILE)],
    ids=["value", "profile"],
)
def test_bad_window_error_parity(configured, cli, tool, base, hours) -> None:
    cli_err = _cli_error([*cli, "--window-hours", str(hours)])
    _, payload = _mcp(tool, {**base, "window_hours": hours})
    for key in ("code", "message", "temporary"):
        assert cli_err[key] == payload["error"][key]
    assert cli_err["details"] == payload["error"]["details"]


def test_max_window_is_accepted_on_every_surface(configured) -> None:
    now = datetime.now(tz=UTC)
    point = (now - timedelta(minutes=5), 7.5)
    for runner_fn in ("core", "mcp", "cli"):
        with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
            _catalog(mocked)
            mocked.add(responses.GET, TS_URL, json=_payload([point]))
            if runner_fn == "core":
                value = values.get_value("SWT", "FOSS", "Elev", window=timedelta(hours=8784))
            elif runner_fn == "mcp":
                _, payload = _mcp("cwms_get_value", {**MCP_VALUE, "window_hours": 8784})
                value = payload
            else:
                res = runner.invoke(app, [*CLI_VALUE, "--window-hours", "8784"])
                assert res.exit_code == 0, res.stdout
                value = json.loads(res.stdout)["results"][0]["data"]
        assert value["value"] == 7.5


@pytest.mark.parametrize("detail", ["summary", "full"])
@pytest.mark.parametrize("rollup", ["raw", "daily"])
def test_long_history_truncation_parity(configured, monkeypatch, rollup, detail) -> None:
    """Under the row budget, only the raw response cap reports truncation."""
    end = datetime(2026, 5, 1, tzinfo=UTC)
    last = end - timedelta(minutes=7)
    long_read = _payload([(last - timedelta(minutes=i), 1.0) for i in reversed(range(300_001))])
    monkeypatch.setattr(
        timeseries.cwms_api, "get", lambda *_a, **_k: long_read | {"total": 300_001}
    )
    monkeypatch.setattr(
        timeseries, "select_series", lambda *a, **k: timeseries.SelectedSeries(TS_ID)
    )
    window = ("2025-05-01T00:00:00Z", "2026-05-01T00:00:00Z")
    argv = ["value", "history", "SWT/FOSS/Elev", "--begin", window[0], "--end", window[1]]
    res = runner.invoke(app, ["--machine", *argv, "--rollup", rollup, "--detail", detail])
    assert res.exit_code == 0, res.stdout
    cli = json.loads(res.stdout)
    _, mcp = _mcp(
        "cwms_get_history",
        {
            **MCP_VALUE,
            "begin_iso": window[0],
            "end_iso": window[1],
            "rollup": rollup,
            "detail": detail,
        },
    )
    for payload in (cli, mcp):
        assert payload["value_count"] == 300_001
        assert payload["truncated"] is (rollup == "raw")
        assert ("next_begin" in payload) is (rollup == "raw")
        assert ("truncation_hint" in payload) is (rollup == "raw")
    envelope = ("ok", "source")
    assert {k: v for k, v in cli.items() if k not in envelope} == {
        k: v for k, v in mcp.items() if k not in envelope
    }


@pytest.mark.parametrize("span", [timedelta(minutes=30), timedelta(hours=1, minutes=30)])
def test_core_rejects_sub_hour_and_fractional_spans(span) -> None:
    with pytest.raises(CwmsToolsError) as exc:
        timeutil.require_window_span(span)
    assert exc.value.envelope.code is ErrorCode.INVALID_FIELD


def test_core_get_value_rejects_sub_hour_window_without_upstream(configured) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        with pytest.raises(CwmsToolsError):
            values.get_value("SWT", "FOSS", "Elev", window=timedelta(minutes=30))
        assert len(mocked.calls) == 0


# --------------------------------------------------------------------------
# Wrong-typed window_hours: framework error on the CLI, envelope on MCP; no upstream
# --------------------------------------------------------------------------


@pytest.mark.parametrize("value", ["1.5", "abc"])
@pytest.mark.parametrize("argv", [CLI_VALUE, CLI_PROFILE], ids=["value", "profile"])
def test_cli_wrong_typed_window_is_a_framework_error(configured, argv, value) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        res = runner.invoke(app, [*argv, "--window-hours", value])
        assert len(mocked.calls) == 0
    assert res.exit_code == 2
    assert "Invalid value" in (res.stdout + (res.stderr or ""))


@pytest.mark.parametrize("value", [1.5, "abc"])
@pytest.mark.parametrize(
    ("tool", "base"), [("cwms_get_value", MCP_VALUE), ("cwms_get_profile", MCP_PROFILE)]
)
def test_mcp_wrong_typed_window_returns_the_envelope(configured, tool, base, value) -> None:
    server = build_server()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        result = asyncio.run(server.call_tool(tool, arguments={**base, "window_hours": value}))
        assert len(mocked.calls) == 0
    assert result.is_error
    assert result.structured_content is not None
    err = result.structured_content["result"]["error"]
    assert (err["code"], err["details"]["field"]) == ("invalid_field", "window_hours")


@pytest.mark.parametrize("value", [True, "24"])
def test_mcp_lax_coercion_lets_bool_and_numeric_string_through(configured, value) -> None:
    """Pins FastMCP's lax int coercion: `true` becomes 1 and "24" becomes 24, and both
    reach the upstream (same as every other int argument, e.g. `limit`)."""
    server = build_server()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        asyncio.run(
            server.call_tool("cwms_get_value", arguments={**MCP_VALUE, "window_hours": value})
        )
        assert len(mocked.calls) > 0


def test_schema_exposes_window_hours_bounds() -> None:
    res = runner.invoke(app, ["schema"])
    assert res.exit_code == 0, res.stdout
    found = []

    def walk(node):
        if isinstance(node, dict):
            if node.get("name") == "--window-hours":
                found.append(node)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads(res.stdout))
    assert len(found) == 2
    assert all(o["minimum"] == 1 and o["maximum"] == 8784 for o in found)


# --------------------------------------------------------------------------
# #282: the longer-span advice must be callable on both surfaces
# --------------------------------------------------------------------------


@pytest.mark.parametrize("hours", [0, 8785])
@pytest.mark.parametrize("kind", ["value", "profile"])
@pytest.mark.parametrize("surface", ["cli", "mcp"])
def test_bad_window_names_a_real_history_call(configured, surface, kind, hours) -> None:
    if surface == "cli":
        argv = CLI_VALUE if kind == "value" else CLI_PROFILE
        err = _cli_error([*argv, "--window-hours", str(hours)])
    else:
        base = MCP_VALUE if kind == "value" else MCP_PROFILE
        err = _mcp(f"cwms_get_{kind}", {**base, "window_hours": hours})[1]["error"]
    _expect_invalid_window(err, hours)
    reason = err["details"]["reason"]
    assert "1 to 8784" in reason
    # A profile's parent string has no series of its own: history needs one sensor.
    assert "one location and parameter" in reason
    assert "one depth sensor" in reason

    mcp_advice = re.search(r"MCP `(\w+)` with `(\w+)` and `(\w+)`", reason)
    cli_advice = re.search(r"CLI `cwms-tools ([\w ]+)` with `(--\w+)` and `(--\w+)`", reason)
    assert mcp_advice is not None
    assert cli_advice is not None
    tool = asyncio.run(build_server().get_tool(mcp_advice[1]))
    assert tool is not None
    assert set(mcp_advice.groups()[1:]) <= set(tool.parameters["required"])
    root = json.loads(runner.invoke(app, ["schema"]).stdout)
    command = next(c for c in root["commands"] if c["path"] == f"cwms-tools {cli_advice[1]}")
    required = {o["name"] for o in command["options"] if o.get("required")}
    assert set(cli_advice.groups()[1:]) <= required
    help_text = runner.invoke(app, [*cli_advice[1].split(), "--help"])
    assert help_text.exit_code == 0
