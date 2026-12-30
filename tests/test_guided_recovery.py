"""Milestone 5: an empty or slow result says what to try next, without overclaiming."""

from __future__ import annotations

import asyncio
import copy
import json
import threading
import time
from datetime import UTC, datetime, timedelta
from typing import Any

import cwms
import pytest
import responses
from fastmcp import Client, Context
from mcp.server.session import ServerSession
from mcp.server.streamable_http import REQUEST_STREAM_BUFFER_SIZE

from cwms_tools.core import (
    catalog,
    overview,
    places,
    progress,
    publishers_index,
    session,
    timeutil,
    values,
)
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.mcp import progress as progress_module
from cwms_tools.mcp import resources
from cwms_tools.mcp.progress import MAX_NOTIFICATIONS, notifications
from cwms_tools.mcp.server import INSTRUCTIONS, build_server
from tests.surface_harness import (
    API_ROOT,
    PLACE,
    SPEC,
    TS_ID,
    _agree,
    cli,
    mcp,
    series_body,
    stub_catalog,
    stub_series,
)

DETAILS = pytest.mark.parametrize("detail", ["summary", "full"])


@pytest.fixture(autouse=True)
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    set_cache(Cache(directory=tmp_path / "cache"))
    yield
    set_cache(None)
    session._state["config"] = None


def _row(name: str, *, kind: str | None = "PROJECT", state: str = "OK") -> dict[str, Any]:
    return {
        "office_id": "SWT",
        "name": name,
        "public_name": None,
        "location_kind": kind,
        "latitude": None,
        "longitude": None,
        "parameter_count": 1,
        "parameters": ["Elev"],
        "publishers": [],
        "last_data_timestamp": None,
        "co_located": [],
        "raw": {"state": state},
    }


# --- #302: several words, no match ------------------------------------------------------


@pytest.mark.parametrize(
    ("query", "shorter"),
    [
        ("Foss Dam", "Foss"),
        ("Foss Lake Oklahoma", "Foss"),
        ("Fort Peck Dam Montana", "Fort Peck"),
        ("Foss, Oklahoma", "Foss"),
        ("Lake Carlyle", "Carlyle"),
        ("Foss Oklahoma", "Foss"),
        ("Fort  Peck", "Fort Peck"),  # spaces count in a match: fix those first
        (" Foss ", "Foss"),
        ("Foss", None),
        ("Lake Dam", None),  # nothing specific is left to search for
        ("", None),
    ],
)
def test_shorter_query(query, shorter) -> None:
    assert places._shorter_query(query) == shorter


def _stub_locations(mocked: responses.RequestsMock) -> None:
    mocked.add(
        responses.GET,
        f"{API_ROOT}catalog/LOCATIONS",
        json={"entries": [{"office": "SWT", "name": "FOSS", "public-name": "Foss Reservoir"}]},
    )
    stub_catalog(mocked)


@DETAILS
@pytest.mark.parametrize(
    ("argv", "scope"),
    [
        (["-o", "SWT"], {"office": "SWT"}),
        (["-o", "SWT", "--parameter", "Elev"], {"office": "SWT", "parameter": "Elev"}),
    ],
)
def test_multi_word_miss_offers_a_shorter_query_that_finds_the_place(detail, argv, scope) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _stub_locations(mocked)
        out = _agree(
            cli(["place", "search", "Foss Dam", *argv, "--detail", detail]),
            mcp("cwms_search_places", {"query": "Foss Dam", **scope, "detail": detail}),
        )
        assert out["results"] == []
        hint = out["query_hint"]
        kept = {"detail": "full"} if detail == "full" else {}
        assert hint["arguments"] == {"query": "Foss", **scope, **kept}
        assert "scope_note" in out  # still not proof of absence
        found = mcp(hint["tool"], hint["arguments"])
    assert [r["name"] for r in found["results"]] == ["FOSS"]
    assert "query_hint" not in found


def test_query_hint_keeps_the_state_scope(monkeypatch) -> None:
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])
    out = places.search_places("Foss Dam", state="ok")
    assert out["query_hint"]["arguments"] == {"query": "Foss", "state": "OK"}


def test_no_query_hint_when_the_words_did_match(monkeypatch) -> None:
    """The parameter filter dropped the match, so the query was fine."""
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [_row("FOSS")])
    monkeypatch.setattr(places.catalog, "enrich_locations", lambda *a, **k: [_row("FOSS")])
    out = places.search_places("Foss Dam", office="SWT", parameter="Stage")
    assert out["results"] == [] and "query_hint" not in out


def test_no_query_hint_when_no_office_could_be_read(monkeypatch) -> None:
    def fail(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down", temporary=True)

    monkeypatch.setattr(places.locations, "search", fail)
    out = places.search_places("Foss Dam", office=["SWT", "MVS"])
    assert out["partial"] is True and "query_hint" not in out


def test_query_hint_carries_the_validated_offices(monkeypatch) -> None:
    monkeypatch.setattr(
        places.offices, "directory_for_validation", lambda **k: (["SWT", "MVS"], False)
    )
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])
    out = places.search_places("Foss Dam", office=["swt", "SWT", "BOGUS", ""])
    assert out["query_hint"]["arguments"]["office"] == out["office"] == ["SWT"]


def test_query_hint_claims_nothing_about_an_office_that_failed(monkeypatch) -> None:
    def search(office: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        if office == "MVS":
            raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down", temporary=True)
        return []

    monkeypatch.setattr(places.locations, "search", search)
    out = places.search_places("Foss Dam", office=["SWT", "MVS"])
    assert out["offices_searched"] == ["SWT", "MVS"]
    assert "MVS: upstream_error" in out["partial_reasons"]
    assert "in the offices read successfully" in out["query_hint"]["message"]


def test_query_hint_stands_beside_the_scope_hint(monkeypatch) -> None:
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])
    out = places.search_places("Foss Dam")
    assert out["repair_hint"]["arguments"]["query"] == "Foss Dam"
    assert "office" not in out["query_hint"]["arguments"]


# --- #303: empty windows and kinds ------------------------------------------------------


@DETAILS
@pytest.mark.parametrize("rows", [[], [None]], ids=["no-rows", "null-row"])
@pytest.mark.parametrize("hours", [24, timeutil.MAX_WINDOW_HOURS])
def test_empty_value_window_says_what_to_try(detail, rows, hours) -> None:
    at = int((datetime.now(tz=UTC) - timedelta(hours=1)).timestamp() * 1000)
    with responses.RequestsMock() as mocked:
        stub_catalog(mocked)
        stub_series(mocked, series_body([[at, v, 5] for v in rows]))
        out = _agree(
            cli(["value", "get", SPEC, "--window-hours", str(hours), "--detail", detail]),
            mcp("cwms_get_value", {**PLACE, "window_hours": hours, "detail": detail}),
        )
    assert out["value"] is None and out["timestamp"] is None
    assert f"last {hours} h" in out["note"]
    if hours == timeutil.MAX_WINDOW_HOURS:
        assert "cwms_get_history" in out["note"] and "larger" not in out["note"]
    else:
        assert "window_hours" in out["note"] and "not current" in out["note"]


@DETAILS
def test_a_value_has_no_note(detail) -> None:
    at = int((datetime.now(tz=UTC) - timedelta(hours=1)).timestamp() * 1000)
    with responses.RequestsMock() as mocked:
        stub_catalog(mocked)
        stub_series(mocked, series_body([[at, 0.0, 0]]))
        out = _agree(
            cli(["value", "get", SPEC, "--detail", detail]),
            mcp("cwms_get_value", {**PLACE, "detail": detail}),
        )
    assert out["value"] == 0.0 and "note" not in out


@DETAILS
@pytest.mark.parametrize("total", [1, "pasted-secret", -1, True, 1.5, None])
def test_an_incomplete_window_is_an_error_not_an_empty_one(detail, total) -> None:
    with responses.RequestsMock() as mocked:
        stub_catalog(mocked)
        stub_series(mocked, series_body([], total=total))
        out = _agree(
            cli(["value", "get", SPEC, "--detail", detail]),
            mcp("cwms_get_value", {**PLACE, "detail": detail}),
        )
    assert (out["error"]["code"], out["error"]["temporary"]) == ("upstream_error", True)
    assert "pasted-secret" not in json.dumps(out)


def _profile(monkeypatch, readings: dict[str, float | CwmsToolsError | None], **kwargs: Any):
    rows = [{**_row(n), "parameters": ["Temp-Water"]} for n in readings]
    monkeypatch.setattr(values.catalog, "enrich_locations", lambda *a, **k: copy.deepcopy(rows))

    def get_value(office: str, location: str, *args: Any, **kw: Any) -> dict[str, Any]:
        reading = readings[location]
        if isinstance(reading, CwmsToolsError):
            raise reading
        stamp = None if reading is None else "2026-05-01T00:00:00Z"
        return {"value": reading, "unit": "F", "timestamp": stamp, "publisher": "P", "ts_id": "T"}

    monkeypatch.setattr(values, "get_value", get_value)
    return values.get_profile("SWT", "S1", "Temp-Water", **kwargs)


def test_profile_note_counts_empty_reads_not_failed_ones(monkeypatch) -> None:
    down = CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down", temporary=True)
    readings = {"S1-D1,0ft": None, "S1-D2,0ft": 50.0, "S1-D3,0ft": down, "S1-D4,0ft": None}
    out = _profile(monkeypatch, readings)
    assert out["note"].startswith("2 of 4 sensors have no value in the last 24 h.")
    assert out["partial"] is True  # the failed one, as before


@DETAILS
def test_profile_note_parity(detail, monkeypatch) -> None:
    _profile(monkeypatch, {"S1-D1,0ft": None, "S1-D2,0ft": 50.0})  # installs the stubs
    args = {"office": "SWT", "name": "S1", "parameter": "Temp-Water", "detail": detail}
    out = _agree(
        cli(["value", "profile", "SWT/S1/Temp-Water", "--detail", detail]),
        mcp("cwms_get_profile", args),
    )
    assert out["note"].startswith("1 of 2 sensors")


def test_full_profile_has_no_note(monkeypatch) -> None:
    assert "note" not in _profile(monkeypatch, {"S1-D1,0ft": 50.0})


def test_empty_profile_at_the_longest_window_points_at_history(monkeypatch) -> None:
    longest = timedelta(hours=timeutil.MAX_WINDOW_HOURS)
    out = _profile(monkeypatch, {"S1-D1,0ft": None}, window=longest)
    assert "cwms_get_history" in out["note"] and "larger" not in out["note"]
    assert "partial" not in out


BROWSE_ROWS = [
    _row("A"),
    _row("B", kind="project", state="TX"),
    _row("C", kind="LOCK", state="TX"),
    _row("D", kind=None),
    _row("E", kind=" "),
    _row("F", kind=" pump ", state="TX"),
]


@DETAILS
@pytest.mark.parametrize(
    ("kind", "state", "kinds"),
    [
        ("dam", None, {"LOCK": 1, "PROJECT": 2, "PUMP": 1}),
        ("dam", "OK", {"LOCK": 1, "PROJECT": 2, "PUMP": 1}),  # counted before the state filter
        ("lock", "OK", None),  # the kind exists; only the state excluded it
        ("project", None, None),
        (None, "KS", None),
    ],
)
def test_unknown_kind_lists_the_kinds_the_office_has(
    detail, kind, state, kinds, monkeypatch
) -> None:
    monkeypatch.setattr(
        places.catalog, "enrich_locations", lambda *a, **k: copy.deepcopy(BROWSE_ROWS)
    )
    flags = [f for k, v in (("--kind", kind), ("--state", state)) if v for f in (k, v)]
    args = {k: v for k, v in (("kind", kind), ("state", state)) if v}
    out = _agree(
        cli(["region", "browse", "-o", "SWT", *flags, "--detail", detail]),
        mcp("cwms_browse_region", {"office": "SWT", **args, "detail": detail}),
    )
    assert out.get("kinds_available") == kinds
    for listed, count in (kinds or {}).items():  # every kind offered can be browsed
        again = mcp("cwms_browse_region", {"office": "SWT", "kind": listed})
        assert again["total_count"] == count


# --- #309: last_data_timestamp is an observation time -------------------------------------


@pytest.mark.parametrize(
    ("row", "expected"),
    [
        ({"last-update": "2026-05-01T00:00:00Z"}, None),
        ({"extents": [{"last-update": "2026-05-01T00:00:00Z"}]}, None),
        (
            {
                "extents": [{"last-update": "2026-05-01T00:00:00Z"}],
                "latest-time": "2026-04-01T00:00:00Z",
            },
            "2026-04-01T00:00:00Z",
        ),
        # 03:00+03:00 is midnight UTC: earlier, though later as text.
        (
            {
                "extents": [
                    {"latest-time": "2026-05-01T03:00:00+03:00"},
                    {"latest-time": "2026-05-01T01:00:00Z"},
                ]
            },
            "2026-05-01T01:00:00Z",
        ),
        (
            {"extents": [{"latest-time": "zzz"}, {"latest-time": "2026-05-01T01:00:00Z"}]},
            "2026-05-01T01:00:00Z",
        ),
        ({"extents": [None, {"latest-time": 7}]}, None),
        ({}, None),
        # RFC3339 also allows a lowercase t or z, and a space; the text is returned as sent.
        *(
            (
                {"extents": [{"latest-time": "2026-05-01T01:00:00Z"}, {"latest-time": later}]},
                later,
            )
            for later in (
                "2026-05-01t02:00:00+00:00",
                "2026-05-01T02:00:00z",
                "2026-05-01 02:00:00Z",
            )
        ),
        ({"latest-time": "2026-05-01t02:00:00z"}, "2026-05-01t02:00:00z"),
        # A later date without a time is not an observation time.
        (
            {"extents": [{"latest-time": "2026-05-01T01:00:00Z"}, {"latest-time": "2026-05-02"}]},
            "2026-05-01T01:00:00Z",
        ),
    ],
)
def test_row_latest_time_is_the_latest_observation(row, expected) -> None:
    assert catalog._row_latest_time(row) == expected


def test_latest_series_wins_by_instant_in_both_readers() -> None:
    stamps = {
        TS_ID: "2026-05-01T03:00:00+03:00",
        "FOSS.Stor.Inst.1Hour.0.X": "2026-05-01T01:00:00Z",
    }
    entries = [{"name": t, "extents": [{"latest-time": s}]} for t, s in stamps.items()]
    with responses.RequestsMock() as mocked:
        mocked.add(
            responses.GET,
            f"{API_ROOT}catalog/LOCATIONS",
            json={"entries": [{"office": "SWT", "name": "FOSS"}]},
        )
        mocked.add(responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": entries})
        assert catalog.freshness_for_location("SWT", "FOSS") == "2026-05-01T01:00:00Z"
        [row] = catalog.enrich_locations("SWT", like="FOSS")
    assert row["last_data_timestamp"] == "2026-05-01T01:00:00Z"


# --- #307: capabilities without resource support --------------------------------------------


def _section(**args: Any) -> dict[str, Any]:
    return mcp("cwms_get_overview_section", args)


def test_capabilities_section_matches_the_resource() -> None:
    async def resource() -> dict[str, Any]:
        async with Client(build_server()) as client:
            [content] = await client.read_resource("cwms://capabilities")
            return json.loads(content.text)

    everything = asyncio.run(resource())
    full = _section(section_id="capabilities", detail="full")
    assert full == {"section_id": "capabilities", "capabilities": everything}
    compact = _section(section_id="capabilities")
    kept = compact["capabilities"]
    assert kept == {k: everything[k] for k in kept}
    assert {"tool_error_codes", "call_deadline", "pagination", "does_not"} <= set(kept)
    assert sorted([*kept, *compact["omitted"]]) == sorted(everything)
    assert len(json.dumps(kept)) < len(json.dumps(everything)) / 2


def test_capabilities_is_reserved_and_other_branches_still_work() -> None:
    assert resources.CAPABILITIES_SECTION not in overview.section_ids()
    assert "sections" in _section()
    sid = overview.section_ids()[0]
    assert _section(section_id=sid)["section_id"] == sid
    err = _section(section_id="capabilities", chunk_id="x")["error"]
    assert (err["code"], err["details"]["field"]) == ("usage_error", "chunk_id")
    repaired = mcp(err["repair"]["tool"], err["repair"]["arguments"])
    assert "capabilities" in repaired


@pytest.mark.parametrize("scope", [{}, {"section_id": "capabilities"}])
def test_a_chunk_id_that_was_not_looked_up_is_not_echoed(scope) -> None:
    err = _section(**scope, chunk_id="pasted-secret")["error"]
    assert err["details"]["field"] == "chunk_id"
    assert "pasted-secret" not in json.dumps(err)


def test_instructions_name_the_tool_path_before_the_rules() -> None:
    head = INSTRUCTIONS.split("RULES")[0]
    assert "cwms_get_overview_section" in head and "section_id='capabilities'" in head


# --- #308: progress ---------------------------------------------------------------------


def _call_with_progress(
    tool: str, args: dict[str, Any]
) -> tuple[dict[str, Any], list[tuple[float, float | None, str | None]]]:
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(done: float, total: float | None, message: str | None) -> None:
        seen.append((done, total, message))

    async def go() -> dict[str, Any]:
        async with Client(build_server()) as client:
            result = await client.call_tool(
                tool, args, raise_on_error=False, progress_handler=on_progress
            )
            await asyncio.sleep(0.05)  # anything sent after the result would arrive here
            assert result.structured_content is not None
            return result.structured_content["result"]

    return asyncio.run(go()), seen


def test_search_reports_each_office_even_when_one_fails(monkeypatch) -> None:
    def search(office: str, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        if office == "MVS":
            raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down", temporary=True)
        return []

    monkeypatch.setattr(places.locations, "search", search)
    out, seen = _call_with_progress(
        "cwms_search_places", {"query": "x", "office": ["SWT", "MVS", "NWDM"]}
    )
    assert out["ok"] is True
    assert seen == [(i, 3, f"{i} of 3 offices searched") for i in (1, 2, 3)]


def test_publishers_reports_each_office(monkeypatch) -> None:
    monkeypatch.setattr(publishers_index, "_gather_ts_ids", lambda *a, **k: [])
    out, seen = _call_with_progress(
        "cwms_publishers_for_parameter", {"parameter": "Elev", "offices": ["SWT", "MVS"]}
    )
    assert out["ok"] is True
    assert [s[:2] for s in seen] == [(1, 2), (2, 2)]


def test_profile_reports_each_sensor(monkeypatch) -> None:
    names = [f"S1-D{i},0ft" for i in range(1, 5)]
    _profile(monkeypatch, dict.fromkeys(names, 1.0))  # installs the stubs
    out, seen = _call_with_progress(
        "cwms_get_profile", {"office": "SWT", "name": "S1", "parameter": "Temp-Water"}
    )
    assert out["sensor_count"] == 4
    assert [s[2] for s in seen] == [f"{i} of 4 sensors read" for i in (1, 2, 3, 4)]


def test_nothing_is_sent_without_a_progress_token(monkeypatch) -> None:
    """`Client.call_tool` always sends a token, so this calls through the raw session."""
    sent: list[Any] = []
    real = ServerSession.send_progress_notification

    async def spy(self: Any, *args: Any, **kwargs: Any) -> None:
        sent.append(kwargs)
        await real(self, *args, **kwargs)

    monkeypatch.setattr(ServerSession, "send_progress_notification", spy)
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])

    async def ignore(*args: Any) -> None:
        return None

    async def go(callback: Any) -> Any:
        async with Client(build_server()) as client:
            result = await client.session.call_tool(
                "cwms_search_places",
                {"query": "x", "office": ["SWT", "MVS"]},
                progress_callback=callback,
            )
            return result.structured_content

    quiet = asyncio.run(go(None))
    assert sent == []
    loud = asyncio.run(go(ignore))
    assert len(sent) == 2  # the spy does see notifications
    assert quiet == loud


def test_a_structured_error_follows_its_milestones(monkeypatch) -> None:
    def search(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down", temporary=True)

    monkeypatch.setattr(places.locations, "search", search)
    out, seen = _call_with_progress("cwms_search_places", {"query": "x", "office": "SWT"})
    assert out["error"]["code"] == "upstream_error"
    assert len(seen) <= 1


@pytest.mark.parametrize("count", [1, 9, 10, 11, 32, 250])
def test_notifications_fit_the_transport_buffer(count, monkeypatch) -> None:
    """More than the SDK buffers would let one stalled client block its whole session."""
    assert MAX_NOTIFICATIONS + 1 < REQUEST_STREAM_BUFFER_SIZE
    names = [f"S1-D{i},0ft" for i in range(count)]
    _profile(monkeypatch, dict.fromkeys(names, 1.0))
    _, seen = _call_with_progress(
        "cwms_get_profile", {"office": "SWT", "name": "S1", "parameter": "Temp-Water"}
    )
    assert len(seen) == min(count, MAX_NOTIFICATIONS)
    assert seen[-1][:2] == (count, count)
    assert [s[0] for s in seen] == sorted({s[0] for s in seen})


def test_a_failing_sender_never_replaces_the_result(monkeypatch) -> None:
    from fastmcp.server.context import Context

    async def broken(self: Any, *args: Any, **kwargs: Any) -> None:
        raise RuntimeError("client went away")

    monkeypatch.setattr(Context, "report_progress", broken)
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])
    out, seen = _call_with_progress("cwms_search_places", {"query": "x", "office": ["SWT", "MVS"]})
    assert out["ok"] is True and seen == []


def test_sending_progress_never_outlasts_the_deadline(monkeypatch) -> None:
    async def stuck(*args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(Context, "report_progress", stuck)
    monkeypatch.setattr(progress_module, "_FLUSH_S", 10.0)
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "1")
    started = time.monotonic()
    out, _ = _call_with_progress("cwms_search_places", {"query": "x", "office": "SWT"})
    assert out["ok"] is True
    assert time.monotonic() - started < 1 + 5  # 5 s for slow CI; the unbounded flush takes 10 s


def test_the_sender_has_stopped_before_the_block_exits(monkeypatch) -> None:
    started, stopped = asyncio.Event(), False

    class Stuck:
        async def report_progress(self, *args: Any) -> None:
            nonlocal stopped
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(0)  # unwinding can take more than one loop turn
                stopped = True

    monkeypatch.setattr("fastmcp.server.dependencies.get_context", Stuck)

    async def fail_mid_send() -> None:
        async with notifications():
            progress.expect(1, "things")
            progress.step()
            await asyncio.wait_for(started.wait(), 5)
            raise ValueError("handler failed")

    async def go() -> bool:
        with pytest.raises(ValueError, match="handler failed"):
            await fail_mid_send()
        return stopped  # read before `asyncio.run` cancels what is left

    assert asyncio.run(go())


def test_stopping_the_sender_never_outlasts_the_deadline(monkeypatch) -> None:
    class SlowToStop:
        async def report_progress(self, *args: Any) -> None:
            try:
                await asyncio.sleep(30)
            finally:
                await asyncio.sleep(3)

    monkeypatch.setattr("fastmcp.server.dependencies.get_context", SlowToStop)
    monkeypatch.setattr(progress_module, "_FLUSH_S", 10.0)
    monkeypatch.setattr(progress_module.deadline, "remaining", lambda: 0.05)

    async def go() -> float:
        began = time.monotonic()
        async with notifications():
            progress.expect(1, "things")
            progress.step()
        return time.monotonic() - began

    assert asyncio.run(go()) < 1.5


def test_a_stuck_sender_delays_the_result_only_briefly(monkeypatch) -> None:
    from fastmcp.server.context import Context

    async def stuck(self: Any, *args: Any, **kwargs: Any) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(Context, "report_progress", stuck)
    monkeypatch.setattr(places.locations, "search", lambda *a, **k: [])
    started = time.monotonic()
    out, _ = _call_with_progress("cwms_search_places", {"query": "x", "office": ["SWT"]})
    assert out["ok"] is True and time.monotonic() - started < 10


def test_nothing_is_sent_after_a_timeout(monkeypatch) -> None:
    """A worker that outlives the call must not report on a finished request."""
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "1")
    release, finished = threading.Event(), threading.Event()

    def slow(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        release.wait(10)
        return []

    real_step = progress.step

    def step() -> None:
        real_step()
        finished.set()

    monkeypatch.setattr(places.locations, "search", slow)
    monkeypatch.setattr(places.progress, "step", step)
    seen: list[Any] = []

    async def on_progress(*args: Any) -> None:
        seen.append(args)

    async def go() -> dict[str, Any]:
        async with Client(build_server()) as client:
            result = await client.call_tool(
                "cwms_search_places",
                {"query": "x", "office": ["SWT"]},
                raise_on_error=False,
                progress_handler=on_progress,
            )
            release.set()
            assert await asyncio.to_thread(finished.wait, 10)
            await asyncio.sleep(0.05)
            assert result.structured_content is not None
            return result.structured_content["result"]

    out = asyncio.run(go())
    assert out["error"]["code"] == "upstream_error" and out["error"]["temporary"] is True
    assert seen == []


def test_steps_are_monotonic_across_threads_and_stop_at_the_total() -> None:
    sent: list[tuple[int, int, str]] = []
    with progress.scope(lambda *item: sent.append(item)):
        progress.expect(50, "things")
        reporter = progress._current.get()
        assert reporter is not None
        step = reporter.step
        threads = [threading.Thread(target=lambda: [step() for _ in range(10)]) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert [s[0] for s in sent] == list(range(1, 51))
    reporter.step()
    assert len(sent) == 50


def test_progress_is_silent_outside_a_request() -> None:
    progress.expect(3, "things")
    progress.step()

    async def go() -> str:
        async with notifications():
            progress.step()
            return "ok"

    assert asyncio.run(go()) == "ok"


@pytest.mark.parametrize(
    "tool",
    [
        "cwms_search_places",
        "cwms_get_history",
        "cwms_get_profile",
        "cwms_publishers_for_parameter",
    ],
)
def test_slow_tools_say_so(tool) -> None:
    async def describe() -> dict[str, str]:
        return {t.name: t.description or "" for t in await build_server().list_tools()}

    text = " ".join(asyncio.run(describe())[tool].split())
    assert "slow" in text.lower() and "deadline (60 s by default)" in text
