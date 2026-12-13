"""Look-back validation (#223) and truncated latest-value reads (#240).

Both surfaces share `core.timeutil.validate_window_hours` and the tail re-read in
`core.timeseries.fetch_latest`; these tests pin the structured `invalid_field`
envelope (no upstream call) and that a read cut at the upstream page cap is never
reported, nor classified, as the latest value.
"""

from __future__ import annotations

import asyncio
import json
import re
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import cwms
import pytest
import responses
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core import catalog, session, timeseries, timeutil, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.mcp.server import build_server

API_ROOT = "https://example.test/cwms-data/"
runner = CliRunner()

TS_ID = "FOSS.Elev.Inst.1Hour.0.Best"
TS_URL = re.compile(rf"{re.escape(API_ROOT)}timeseries\?.*")
BAD_HOURS = [0, -1, 8785, 10**20]
FAKE_CAP = 5
JSON_H = {"Content-Type": "application/json"}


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


@pytest.fixture
def small_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timeseries, "_UPSTREAM_PAGE_SIZE_CAP", FAKE_CAP)


def _payload(points: Sequence[tuple[datetime, float | None]]) -> dict:
    return {
        "name": TS_ID,
        "units": "ft",
        "value-columns": [{"name": "date-time"}, {"name": "value"}, {"name": "quality-code"}],
        "values": [[int(t.timestamp() * 1000), v, 0] for t, v in points],
    }


def _catalog(mocked) -> None:
    mocked.add(responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]})


class Upstream:
    """Timeseries callback: a long read is cut at the cap, tail reads follow `tails`.

    `tails` is consumed in order, one per tail request; each is `"truncated"`,
    `"empty"`, or a `(age, value)` pair for a single point `age` before the end.
    """

    def __init__(self, tails: list) -> None:
        self.tails = list(tails)
        self.requests: list[tuple[datetime, datetime]] = []

    def __call__(self, request):
        q = parse_qs(urlparse(request.url).query)
        begin = datetime.fromisoformat(q["begin"][0].replace("Z", "+00:00"))
        end = datetime.fromisoformat(q["end"][0].replace("Z", "+00:00"))
        self.requests.append((begin, end))
        if len(self.requests) == 1:
            # Cap-sized, ending hours before the requested end: the newest points are missing.
            old = end - timedelta(hours=5)
            pts = [(old - timedelta(minutes=i), 100.0 + i) for i in range(FAKE_CAP)]
            return 200, JSON_H, json.dumps(_payload(pts))
        kind = self.tails.pop(0)
        if kind == "truncated":
            pts = [(end - timedelta(hours=1) + timedelta(seconds=i), 1.0) for i in range(FAKE_CAP)]
        elif kind == "empty":
            pts = []
        else:
            age, value = kind
            pts = [(end - age, value)]
        return 200, JSON_H, json.dumps(_payload(pts))


def _arm(mocked, upstream: Upstream) -> None:
    _catalog(mocked)
    mocked.add_callback(responses.GET, TS_URL, callback=upstream)


def _levels_calls(mocked) -> list:
    return [c for c in mocked.calls if "/levels" in (c.request.url or "")]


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


# --------------------------------------------------------------------------
# #240: truncated latest-value reads
# --------------------------------------------------------------------------


def test_stale_truncated_point_is_not_reported_as_latest_and_not_classified(
    configured, small_cap
) -> None:
    upstream = Upstream(["truncated", "truncated"])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm(mocked, upstream)
        with pytest.raises(CwmsToolsError) as exc:
            values.get_value("SWT", "FOSS", "Elev", classify_against_levels=True)
        assert not _levels_calls(mocked)
    env = exc.value.envelope
    assert env.code is ErrorCode.UPSTREAM_ERROR
    assert env.temporary is True
    assert env.retry_after_ms
    assert len(upstream.requests) == 3  # long read + tail + shrunken tail


def test_tail_reread_recovers_latest_anchored_at_original_end(configured, small_cap) -> None:
    upstream = Upstream([(timedelta(minutes=10), 42.0)])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm(mocked, upstream)
        payload = values.get_value("SWT", "FOSS", "Elev")
    assert payload["value"] == 42.0
    assert payload["truncated"] is False
    (_, long_end), (tail_begin, tail_end) = upstream.requests
    assert tail_end == long_end  # anchored at the ORIGINAL end, not a fresh now
    assert tail_end - tail_begin == timedelta(hours=3)  # 3 x the 1Hour cadence


def test_shrunken_tail_recovers_when_first_tail_is_truncated(configured, small_cap) -> None:
    upstream = Upstream(["truncated", (timedelta(minutes=1), 43.0)])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm(mocked, upstream)
        payload = values.get_value("SWT", "FOSS", "Elev")
    assert payload["value"] == 43.0
    assert upstream.requests[1][1] == upstream.requests[2][1] == upstream.requests[0][1]
    assert (
        upstream.requests[2][1] - upstream.requests[2][0]
        < upstream.requests[1][1] - upstream.requests[1][0]
    )


def test_empty_tail_is_a_structured_error_not_a_stale_value(configured, small_cap) -> None:
    upstream = Upstream(["empty"])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm(mocked, upstream)
        with pytest.raises(CwmsToolsError) as exc:
            values.get_value("SWT", "FOSS", "Elev", classify_against_levels=True)
        assert not _levels_calls(mocked)
    assert exc.value.envelope.code is ErrorCode.UPSTREAM_ERROR
    assert exc.value.envelope.temporary is True


def test_tail_is_never_longer_than_the_original_window(configured, small_cap) -> None:
    """fetch_latest itself clamps the 1 h tail floor to a sub-hour window."""
    upstream = Upstream([(timedelta(minutes=5), 9.0)])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add_callback(responses.GET, TS_URL, callback=upstream)
        out = timeseries.fetch_latest(TS_ID, office="SWT", window=timedelta(minutes=45))
    assert out["latest"]["value"] == 9.0
    (long_begin, long_end), (tail_begin, tail_end) = upstream.requests
    assert tail_begin >= long_begin
    assert tail_end == long_end
    assert tail_end - tail_begin <= timedelta(minutes=45)


def test_exhausted_deadline_stops_tail_rereads(configured, small_cap, monkeypatch) -> None:
    from cwms_tools.core import deadline

    upstream = Upstream([(timedelta(minutes=10), 42.0)])
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm(mocked, upstream)

        def spent() -> None:
            raise deadline.exceeded_error()

        monkeypatch.setattr(deadline, "check", spent)
        with pytest.raises(CwmsToolsError) as exc:
            values.get_value("SWT", "FOSS", "Elev")
    assert exc.value.envelope.code is ErrorCode.UPSTREAM_ERROR
    assert exc.value.envelope.temporary is True
    assert len(upstream.requests) == 1


def test_real_page_cap_sized_response_is_detected(configured) -> None:
    """The unpatched 300 000-point cap: a cap-sized read ending before the end."""
    now = datetime.now(tz=UTC)
    old = now - timedelta(hours=5)
    cap = timeseries._UPSTREAM_PAGE_SIZE_CAP
    big = {
        **_payload([]),
        "values": [
            [int((old - timedelta(seconds=i)).timestamp() * 1000), 1.0, 0] for i in range(cap)
        ],
    }
    calls = {"n": 0}

    def cb(request):
        calls["n"] += 1
        if calls["n"] == 1:
            return 200, JSON_H, json.dumps(big)
        return 200, JSON_H, json.dumps(_payload([(now - timedelta(minutes=3), 55.0)]))

    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add_callback(responses.GET, TS_URL, callback=cb)
        out = timeseries.fetch_latest(TS_ID, office="SWT", window=timedelta(hours=24))
    assert out["latest"]["value"] == 55.0
    assert out["truncated"] is False


def test_profile_carries_the_truncation_error_per_sensor(
    configured, small_cap, monkeypatch
) -> None:
    rows = [
        {"name": "GWLW_S1-D3,0ft", "parameters": ["Temp-Water"]},
        {"name": "GWLW_S1-D6,0ft", "parameters": ["Temp-Water"]},
    ]
    monkeypatch.setattr(catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows)
    monkeypatch.setattr(
        catalog,
        "ts_ids_for_location",
        lambda office, loc, use_cache=True: [f"{loc}.Temp-Water.Inst.1Hour.0.Best"],
    )

    good = Upstream([(timedelta(minutes=2), 20.0)])
    bad = Upstream(["empty"])
    pending = [good, bad]
    seen: dict[str, Upstream] = {}

    def route(request):
        # Sensors read concurrently-ish; key the upstream by ts name in the query.
        key = parse_qs(urlparse(request.url).query)["name"][0]
        if key not in seen:
            seen[key] = pending.pop(0)
        return seen[key](request)

    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add_callback(responses.GET, TS_URL, callback=route)
        payload = values.get_profile("NWDP", "GWLW_S1", "Temp-Water")
    statuses = sorted(
        ("value" if e["value"] is not None else e.get("error")) for e in payload["profile"]
    )
    assert statuses == ["upstream_error", "value"]
    assert payload["partial"] is True
    assert "temporary" in payload["partial_reasons"][0]


# --------------------------------------------------------------------------
# CLI <-> MCP parity for the tail-recovered value and the truncation error
# --------------------------------------------------------------------------


def _strip(payload: dict) -> dict:
    return {k: v for k, v in payload.items() if k not in ("ok", "source")}


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_tail_recovered_value_parity(configured, small_cap, detail) -> None:
    def run() -> tuple[dict, dict]:
        upstream = Upstream([(timedelta(minutes=10), 42.0)])
        with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
            _arm(mocked, upstream)
            res = runner.invoke(app, [*CLI_VALUE, "--detail", detail])
        assert res.exit_code == 0, res.stdout
        cli = json.loads(res.stdout)["results"][0]["data"]
        upstream = Upstream([(timedelta(minutes=10), 42.0)])
        with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
            _arm(mocked, upstream)
            _, mcp = _mcp("cwms_get_value", {**MCP_VALUE, "detail": detail})
        return cli, _strip(mcp)

    cli, mcp = run()
    # Timestamps derive from each run's own `now`; compare everything else exactly.
    for payload in (cli, mcp):
        assert payload["value"] == 42.0
        payload.pop("timestamp")
    assert cli == mcp


def test_truncation_error_parity(configured, small_cap) -> None:
    def arm():
        upstream = Upstream(["empty"])
        mocked = responses.RequestsMock(assert_all_requests_are_fired=False)
        mocked.start()
        _arm(mocked, upstream)
        return mocked

    mocked = arm()
    try:
        res = runner.invoke(app, CLI_VALUE)
    finally:
        mocked.stop()
        mocked.reset()
    cli_err = json.loads(res.stdout)["results"][0]["error"]
    mocked = arm()
    try:
        _, payload = _mcp("cwms_get_value", MCP_VALUE)
    finally:
        mocked.stop()
        mocked.reset()
    for key in ("code", "message", "temporary", "retry_after_ms"):
        assert cli_err[key] == payload["error"][key]
    assert cli_err["details"] == payload["error"]["details"]
    assert cli_err["code"] == "upstream_error"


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


@pytest.mark.parametrize(
    ("interval", "expected"),
    [
        ("15Minutes", timedelta(minutes=15)),
        ("~1Day", timedelta(days=1)),
        ("1DayLocal", timedelta(days=1)),
        ("1Month", timedelta(days=31)),
        ("0", None),
        ("1000000000Days", None),
        ("99999999999999Years", None),
        ("1Hourx", None),
        ("x1Hour", None),
        ("0Hours", None),
        ("", None),
    ],
)
def test_interval_span_parsing(interval, expected) -> None:
    assert timeseries._interval_span(f"X.Elev.Inst.{interval}.0.Best") == expected


@pytest.mark.parametrize("interval", ["1000000000Days", "99999999999Years", "bogus"])
def test_unrepresentable_interval_falls_back_to_one_hour_tail(interval) -> None:
    tails = timeseries._tail_windows(f"X.Elev.Inst.{interval}.0.Best", timedelta(hours=24))
    assert tails[0] == timedelta(hours=1)


# --------------------------------------------------------------------------
# Wrong-typed window_hours: pinned framework behaviour (no envelope, no upstream)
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
def test_mcp_wrong_typed_window_is_a_framework_error(configured, tool, base, value) -> None:
    server = build_server()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        with pytest.raises(Exception, match="window_hours"):
            asyncio.run(server.call_tool(tool, arguments={**base, "window_hours": value}))
        assert len(mocked.calls) == 0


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
