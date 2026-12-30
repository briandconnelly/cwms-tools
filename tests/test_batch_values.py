"""`cwms_get_values`: many places in one call, each with its own outcome (#300)."""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import pytest
from fastmcp import Client, Context

from cwms_tools.core import batch, concurrency, deadline, levels, timeseries, values
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.core.models import BatchItem
from cwms_tools.mcp import progress as mcp_progress
from cwms_tools.mcp.server import build_server
from tests.surface_harness import _runner, app, strict_loads

if TYPE_CHECKING:
    from collections.abc import Callable

STAMP = "2026-12-25T00:00:00+00:00"
#: Allowance for slow CI runners. Without the deadline, each timed test takes at least 10 s.
SLACK_S = 5.0


def _item(name: str, office: str = "SWT", **extra: Any) -> dict[str, Any]:
    return {"office": office, "name": name, "parameter": "Elev", **extra}


def _call(args: dict[str, Any]) -> tuple[bool, dict[str, Any]]:
    result = asyncio.run(build_server().call_tool("cwms_get_values", arguments=args))
    structured = strict_loads(json.dumps(result.structured_content))
    return bool(result.is_error), structured.get("result", structured)


def _ok(items: list[dict[str, Any]], **args: Any) -> dict[str, Any]:
    is_error, out = _call({"items": items, **args})
    assert not is_error, out
    assert out["ok"] is True
    return out


@pytest.fixture
def series(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Name -> observation, None (empty window), an exception, or a function to call."""
    readings: dict[str, Any] = {}

    def select(office: str, name: str, parameter: str, *, ts_id: str | None = None, **_: Any):
        return ts_id or f"{name}.{parameter}.Inst.1Hour.0.Best", 2

    def latest(ts_id: str, **_: Any) -> dict[str, Any]:
        reading = readings[ts_id.split(".", maxsplit=1)[0]]
        if callable(reading):
            reading = reading()
        if isinstance(reading, Exception):
            raise reading
        found = None if reading is None else {"value": reading, "timestamp": STAMP}
        return {"latest": found, "unit": "ft", "measured_unit": "ft"}

    monkeypatch.setattr(values.offices, "require_known_office", str)
    monkeypatch.setattr(timeseries, "select_series", select)
    monkeypatch.setattr(timeseries, "fetch_latest", latest)
    return readings


@pytest.fixture
def level_values(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Level name -> number (None: no numeric value), in force at every place."""
    defined: dict[str, Any] = {}

    def listing(office: str, *, location: str, parameter: str) -> list[dict[str, Any]]:
        return [
            {
                "location-level-id": f"{location}.{parameter}.Inst.0.{name}",
                "specified-level-id": name,
                "level-date": "2000-01-01T00:00:00Z",
            }
            for name in defined
        ]

    def fetch(level_id: str, **_: Any) -> dict[str, Any]:
        value = defined[level_id.rsplit(".", 1)[1]]
        if isinstance(value, Exception):
            raise value
        return {"value": value, "unit": "ft"}

    monkeypatch.setattr(levels, "list_levels", listing)
    monkeypatch.setattr(levels, "fetch_level_value", fetch)
    return defined


# --- results --------------------------------------------------------------------------


def test_each_item_keeps_its_own_outcome_in_request_order(series) -> None:
    limited = CwmsToolsError.of(
        ErrorCode.RATE_LIMITED, "slow down", temporary=True, retry_after_ms=1500
    )
    series |= {"A": 1.0, "B": None, "C": limited, "D": RuntimeError("bug"), "E": 0.0}
    out = _ok([_item(n) for n in "EDCBA"])
    assert [r["name"] for r in out["results"]] == list("EDCBA")
    e, d, c, b, a = out["results"]
    assert (e["value"], a["value"]) == (0.0, 1.0)
    assert a["ts_id"] == "A.Elev.Inst.1Hour.0.Best"
    assert a["timestamp"] == STAMP
    assert b["ok"] is True
    assert "value" not in b
    assert (c["ok"], c["error"]["code"], c["error"]["retry_after_ms"]) == (
        False,
        "rate_limited",
        1500,
    )
    assert c["error"]["temporary"] is True
    assert d["error"]["code"] == "wrapper_bug"
    assert "bug" not in d["error"]["message"].split()  # an internal message is not exposed
    assert out["counts"] == {"requested": 5, "ok": 3, "empty": 1, "failed": 2}
    assert out["partial"] is True


def test_a_malformed_reading_fails_only_its_own_item(series, monkeypatch) -> None:
    series |= {"A": 1.0, "B": 2.0}
    latest = timeseries.fetch_latest

    def numeric_unit(ts_id: str, **kwargs: Any) -> dict[str, Any]:
        out = latest(ts_id, **kwargs)
        return {**out, "unit": 42} if ts_id.startswith("B") else out

    monkeypatch.setattr(timeseries, "fetch_latest", numeric_unit)
    a, b = _ok([_item("A"), _item("B")])["results"]
    assert a["value"] == 1.0
    assert b["error"]["code"] == "wrapper_bug"


@pytest.mark.parametrize("broken", [{}, {"thresholds_active": [{}]}])
def test_an_unusable_payload_fails_only_its_own_item(
    broken, series, level_values, monkeypatch
) -> None:
    series["A"] = 1.0
    real = values.get_value

    def get_value(office: str, name: str, *args: Any, **kwargs: Any) -> dict[str, Any]:
        out = real(office, "A", *args, **kwargs)
        return out if name == "A" else ({**out, **broken} if broken else {})

    monkeypatch.setattr(values, "get_value", get_value)
    a, b = _ok([_item("A"), _item("B")], with_status=True)["results"]
    assert a["value"] == 1.0
    assert (b["name"], b["error"]["code"]) == ("B", "wrapper_bug")


def test_without_status_no_item_mentions_thresholds(series, level_values) -> None:
    series["A"] = 1.0
    out = _ok([_item("A")])
    assert not {k for k in out["results"][0] if "threshold" in k or "status" in k}
    assert out["partial"] is False


def test_crossed_not_crossed_and_unresolved_stay_apart(series, level_values) -> None:
    series |= {"High": 100.0, "Low": 10.0, "Empty": None}
    level_values |= {"Top of Flood": 200.0, "Top of Conservation": 50.0}
    out = _ok([_item(n) for n in ("High", "Low", "Empty")], with_status=True)
    high, low, empty = out["results"]
    assert high["thresholds_crossed"] == [
        {
            "level_id": "High.Elev.Inst.0.Top of Conservation",
            "value": 50.0,
            "delta": 50.0,
            "zone": levels.level_zone("Top of Conservation"),
        }
    ]
    assert high["thresholds_not_crossed"] == ["High.Elev.Inst.0.Top of Flood"]
    assert low["thresholds_crossed"] == []
    assert low["thresholds_not_crossed"] == [
        "Low.Elev.Inst.0.Top of Flood",
        "Low.Elev.Inst.0.Top of Conservation",
    ]
    # No value: nothing was compared, so nothing may read as "not crossed".
    assert empty["thresholds_not_crossed"] == []
    assert (empty["status_class"], empty["level_lookup_status"]) == ("unknown", "skipped")
    assert out["counts"]["status_unknown"] == 1


def test_levels_that_share_a_name_can_be_told_apart(series, monkeypatch) -> None:
    """Live, `Top of Dam` at SPK's Oroville Dam exists for two durations."""
    series["A"] = 100.0
    numbers = {"A.Elev.Inst.0.Top of Dam": 90.0, "A.Elev.Inst.1Hour.Top of Dam": 110.0}
    rows = [
        {
            "location-level-id": level_id,
            "specified-level-id": "Top of Dam",
            "level-date": "2000-01-01T00:00:00Z",
        }
        for level_id in numbers
    ]
    monkeypatch.setattr(levels, "list_levels", lambda *a, **k: rows)
    monkeypatch.setattr(
        levels, "fetch_level_value", lambda i, **k: {"value": numbers[i], "unit": "ft"}
    )
    item = _ok([_item("A")], with_status=True)["results"][0]
    assert [t["level_id"] for t in item["thresholds_crossed"]] == ["A.Elev.Inst.0.Top of Dam"]
    assert item["thresholds_not_crossed"] == ["A.Elev.Inst.1Hour.Top of Dam"]


def test_an_unresolved_level_is_never_not_crossed(series, level_values) -> None:
    series["A"] = 10.0
    level_values |= {"Top of Flood": 200.0, "Top of Conservation": None}
    out = _ok([_item("A")], with_status=True)
    item = out["results"][0]
    assert item["thresholds_not_crossed"] == ["A.Elev.Inst.0.Top of Flood"]
    assert item["thresholds_unresolved"] == ["A.Elev.Inst.0.Top of Conservation"]
    assert (item["status_class"], item["level_lookup_status"]) == ("unknown", "partial")
    assert out["counts"]["status_unknown"] == 1


def test_a_value_exactly_at_a_level_has_crossed_it(series, level_values) -> None:
    series["A"] = 50.0
    level_values["Top of Conservation"] = 50.0
    item = _ok([_item("A")], with_status=True)["results"][0]
    assert item["thresholds_crossed"][0]["delta"] == 0.0


def test_a_failed_item_repairs_through_the_single_tool(monkeypatch) -> None:
    out = _ok([_item("BECR", office="NWO")], unit="SI", window_hours=48, with_status=True)
    error = out["results"][0]["error"]
    assert error["code"] == "ghost_office"
    assert error["repair"]["tool"] == "cwms_get_value"
    assert error["repair"]["arguments"] == {
        "office": "NWDM",
        "name": "BECR",
        "parameter": "Elev",
        "window_hours": 48,
        "unit": "SI",
        "with_status": True,
    }
    assert out["counts"] == {
        "requested": 1,
        "ok": 0,
        "empty": 0,
        "failed": 1,
        "status_unknown": 0,
    }


def test_the_exact_series_is_read(series) -> None:
    series["A"] = 1.0
    exact = "A.Elev.Inst.15Minutes.0.Raw"
    assert _ok([_item("A", ts_id=exact)])["results"][0]["ts_id"] == exact


@pytest.mark.parametrize("with_status", [False, True])
def test_items_match_the_cli_value_get(with_status, series, level_values) -> None:
    series |= {"A": 100.0, "B": 10.0, "C": None}
    level_values |= {"Top of Flood": 200.0, "Top of Conservation": 50.0}
    argv = ["--machine", "value", "get", "SWT/A/Elev", "SWT/B/Elev", "SWT/C/Elev"]
    result = _runner.invoke(app, [*argv, *(["--with-status"] if with_status else [])])
    cli_out = strict_loads(result.stdout)
    mcp_out = _ok([_item(n) for n in "ABC"], with_status=with_status)
    fields = [*batch.SHARED_FIELDS, *(batch.STATUS_FIELDS if with_status else [])]
    for ours, theirs in zip(mcp_out["results"], cli_out["results"], strict=True):
        for field in fields:
            assert ours.get(field) == theirs["data"].get(field), field
    assert mcp_out["partial"] == cli_out["partial"]
    for key in ("requested", "ok", "failed"):
        assert mcp_out["counts"][key] == cli_out["summary"][key]


def test_every_shared_field_is_published() -> None:
    assert {*batch.SHARED_FIELDS, *batch.STATUS_FIELDS} <= set(BatchItem.model_fields)


# --- requests refused before any read ---------------------------------------------------


@pytest.mark.parametrize(
    ("items", "field"),
    [
        ([], "items"),
        ([_item("A")] * (batch.MAX_ITEMS + 1), "items"),
        ([_item("A"), {"office": "SWT", "name": "B"}], "items[1].parameter"),
        ([_item("A"), _item("  ")], "items[1].name"),
        ([_item("A"), _item("B", window_hours=3)], "items[1].window_hours"),
        ([_item("A"), _item("B", ts_id="nonsense")], "items[1].ts_id"),
        ([_item("A"), _item("B", ts_id="A.Elev.Inst.1Hour.0.Best")], "items[1].ts_id"),
        ([_item("A"), "SWT/B/Elev"], "items"),
    ],
)
def test_a_malformed_batch_reads_nothing(items, field, monkeypatch) -> None:
    reads: list[Any] = []
    monkeypatch.setattr(values, "get_value", lambda *a, **k: reads.append(a))
    is_error, out = _call({"items": items})
    assert reads == []
    assert is_error
    assert out["error"]["code"] == "invalid_field"
    assert out["error"]["details"]["field"] == field


@pytest.mark.parametrize("window", [0, 8785])
def test_a_bad_window_reads_nothing(window, monkeypatch) -> None:
    reads: list[Any] = []
    monkeypatch.setattr(values, "get_value", lambda *a, **k: reads.append(a))
    is_error, out = _call({"items": [_item("A")], "window_hours": window})
    assert reads == []
    assert is_error
    assert out["error"]["code"] == "invalid_field"
    assert out["error"]["details"]["field"] == "window_hours"


def test_rejected_text_is_not_echoed_and_the_message_stays_short() -> None:
    secret = "hunter2 token"
    bad = [{"office": 1, "name": 2, "parameter": 3, secret: secret}] * batch.MAX_ITEMS
    is_error, out = _call({"items": bad})
    assert is_error
    text = json.dumps(out)
    assert "hunter2" not in text
    assert "and 95 more" in out["error"]["message"]
    assert len(out["error"]["message"]) < 400


# --- time and capacity ------------------------------------------------------------------


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch):
    def configure(count: int, budget_s: float) -> None:
        concurrency._reset_for_tests()
        monkeypatch.setenv("CWMS_TOOLS_WORKERS", str(count))
        monkeypatch.setenv("CWMS_TOOLS_DEADLINE", str(budget_s))

    yield configure
    concurrency._reset_for_tests()


@pytest.mark.parametrize("count", [1, 2, 8])
def test_finished_items_survive_a_blocked_one(count, series, workers) -> None:
    workers(count, 0.6)
    release = threading.Event()

    def blocked() -> float:
        release.wait(10)
        return 9.0

    names = [f"P{i}" for i in range(6)]
    series |= dict.fromkeys(names, 1.0)

    series |= {"P3": blocked}
    started = time.monotonic()
    try:
        out = _ok([_item(n) for n in names])
    finally:
        elapsed = time.monotonic() - started
        release.set()
    assert elapsed < 0.6 + SLACK_S
    outcomes = [r["ok"] for r in out["results"]]
    if concurrency.fanout_budget() == 1:  # P4 and P5 never got to start
        assert outcomes == [True, True, True, False, False, False]
    else:
        assert outcomes == [True, True, True, False, True, True]
    for r in out["results"]:
        if not r["ok"]:
            assert (r["error"]["code"], r["error"]["temporary"]) == ("upstream_error", True)
            assert r["error"]["retry_after_ms"] == deadline.TIMEOUT_RETRY_AFTER_MS


def test_a_stalled_client_does_not_extend_the_deadline(series, workers, monkeypatch) -> None:
    workers(2, 0.3)
    release = threading.Event()
    series |= {"A": 1.0, "B": lambda: release.wait(10) and 1.0}

    async def stalled(*_: Any, **__: Any) -> None:
        await asyncio.sleep(30)

    monkeypatch.setattr(mcp_progress, "_FLUSH_S", 10.0)  # far beyond timing noise
    monkeypatch.setattr(Context, "report_progress", stalled)
    started = time.monotonic()
    try:
        out = _ok([_item("A"), _item("B")])
    finally:
        elapsed = time.monotonic() - started
        release.set()
    assert elapsed < 0.3 + SLACK_S
    assert [r["ok"] for r in out["results"]] == [True, False]


def test_reads_at_once_leave_workers_for_other_calls(series, workers) -> None:
    workers(8, 30)
    lock = threading.Lock()
    state = {"now": 0, "peak": 0}

    def tracked() -> float:
        with lock:
            state["now"] += 1
            state["peak"] = max(state["peak"], state["now"])
        time.sleep(0.02)
        with lock:
            state["now"] -= 1
        return 1.0

    names = [f"P{i}" for i in range(batch.MAX_ITEMS)]
    series |= dict.fromkeys(names, tracked)
    assert _ok([_item(n) for n in names])["counts"]["ok"] == batch.MAX_ITEMS
    assert 1 < state["peak"] <= concurrency.fanout_budget()


def test_more_items_than_lookup_places_all_classify(
    series, level_values, workers, monkeypatch
) -> None:
    """16 workers read 8 items at once, twice the lookups the registry admits."""
    workers(16, 30)
    fetch: Callable[..., Any] = levels.fetch_level_value

    def slow_fetch(*args: Any, **kwargs: Any) -> Any:
        time.sleep(0.05)
        return fetch(*args, **kwargs)

    monkeypatch.setattr(levels, "fetch_level_value", slow_fetch)
    level_values["Top of Flood"] = 200.0
    names = [f"P{i}" for i in range(12)]
    series |= dict.fromkeys(names, 1.0)
    out = _ok([_item(n) for n in names], with_status=True)
    assert {r["level_lookup_status"] for r in out["results"]} == {"computed"}


def test_other_traffic_holding_every_place_gives_busy_not_nominal(
    series, level_values, monkeypatch
) -> None:
    gate = threading.Event()
    listing = levels.list_levels

    def gated(office: str, *, location: str, parameter: str) -> Any:
        if location.startswith("Other"):
            gate.wait(15)
        return listing(office, location=location, parameter=parameter)

    monkeypatch.setattr(levels, "list_levels", gated)
    monkeypatch.setattr(values, "_STATUS_BUDGET_SECONDS", 0.2)
    level_values["Top of Flood"] = 200.0
    series |= {"A": 1.0, "B": 2.0}
    at = datetime(2026, 1, 1, tzinfo=UTC)
    for i in range(values.MAX_PENDING_LOOKUPS):
        values._start_flight(("SWT", f"Other{i}", "Elev", "ft", at))
    try:
        out = _ok([_item("A"), _item("B")], with_status=True)
    finally:
        gate.set()
    assert [r["value"] for r in out["results"]] == [1.0, 2.0]  # the readings are kept
    for r in out["results"]:
        assert (r["level_lookup_status"], r["status_class"]) == ("busy", "unknown")
        assert r["thresholds_not_crossed"] == []
    assert out["counts"]["status_unknown"] == 2
    end = time.monotonic() + 5
    while values.pending_lookups() and time.monotonic() < end:
        time.sleep(0.01)
    assert values.pending_lookups() == 0


def test_progress_counts_items(series) -> None:
    series |= {"A": 1.0, "B": None, "C": RuntimeError("x")}
    seen: list[tuple[float, float | None, str | None]] = []

    async def on_progress(done: float, total: float | None, message: str | None) -> None:
        seen.append((done, total, message))

    async def go() -> None:
        async with Client(build_server()) as client:
            await client.call_tool(
                "cwms_get_values",
                {"items": [_item(n) for n in "ABC"]},
                progress_handler=on_progress,
            )

    asyncio.run(go())
    assert seen == [(i, 3, f"{i} of 3 items read") for i in (1, 2, 3)]
