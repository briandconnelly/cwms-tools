"""#280: an upstream value that is not a finite number is surfaced, never computed on."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import cwms
import pytest
import responses

from cwms_tools.core import catalog, levels, session, timeseries
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.core.numeric import finite_float
from tests.surface_harness import (
    API_ROOT,
    cli,
    mcp,
    read_history,
    read_value,
    series_body,
    stub_catalog,
    stub_series,
)

DETAILS = pytest.mark.parametrize("detail", ["summary", "full"])
BAD = [float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", "n/a", True, 10**400, 1e305]
BAD_VALUES = pytest.mark.parametrize("bad", BAD, ids=[repr(b)[:12] for b in BAD])
BEGIN = datetime(2026, 5, 1, tzinfo=UTC)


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


@pytest.mark.parametrize(("raw", "expected"), [(1, 1.0), ("2.5", 2.5), (-1e300, -1e300), (0, 0.0)])
def test_finite_float_accepts(raw: Any, expected: float) -> None:
    assert finite_float(raw) == expected


@pytest.mark.parametrize("raw", [*BAD, None, [], {}])
def test_finite_float_rejects(raw: Any) -> None:
    assert finite_float(raw) is None


def _rows(values: list[Any], *, end: datetime | None = None) -> list[list[Any]]:
    """Hourly rows, the last one at `end` (default: just now)."""
    last = end or datetime.now(tz=UTC) - timedelta(minutes=5)
    n = len(values)
    return [
        [int((last - timedelta(hours=n - 1 - i)).timestamp() * 1000), v, 0]
        for i, v in enumerate(values)
    ]


def _value(detail: str, rows: list[Any], **kwargs: Any) -> dict[str, Any]:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        stub_catalog(mocked)
        stub_series(mocked, series_body(rows))
        return read_value(detail, **kwargs)


@DETAILS
@BAD_VALUES
def test_a_malformed_latest_value_is_an_error_not_an_older_reading(detail, bad) -> None:
    out = _value(detail, _rows([7.0, bad]), with_status=True)
    assert out["error"]["code"] == "upstream_error"
    assert out["error"]["request_id"]
    assert "not a finite number" in out["error"]["message"]


@DETAILS
@BAD_VALUES
def test_an_older_malformed_value_does_not_affect_the_latest(detail, bad) -> None:
    assert _value(detail, _rows([bad, 7.0]))["value"] == 7.0


@DETAILS
def test_a_genuine_null_is_still_skipped(detail) -> None:
    assert _value(detail, _rows([7.0, None]))["value"] == 7.0
    assert _value(detail, _rows([None, None]))["value"] is None


@DETAILS
def test_a_tie_with_a_malformed_value_keeps_the_last_listed(detail) -> None:
    at = _rows([1.0])[0][0]
    assert _value(detail, [[at, "NaN", 0], [at, 7.0, 0]])["value"] == 7.0
    assert "error" in _value(detail, [[at, 7.0, 0], [at, "NaN", 0]])


def _history(detail: str, rollup: str, rows: list[Any]) -> dict[str, Any]:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        stub_catalog(mocked)
        stub_series(mocked, series_body(rows))
        return read_history(detail, "2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z", rollup)


@DETAILS
@BAD_VALUES
@pytest.mark.parametrize("rollup", ["raw", "hourly", "daily"])
def test_history_keeps_valid_points_and_counts_malformed_ones(detail, rollup, bad) -> None:
    out = _history(detail, rollup, _rows([1.0, None, bad, 3.0], end=BEGIN + timedelta(hours=5)))
    assert (out["value_count"], out["malformed_count"]) == (4, 1)
    assert out["summary"] == {
        "count": 2,
        "first": 1.0,
        "first_timestamp": "2026-05-01T02:00:00Z",
        "last": 3.0,
        "last_timestamp": "2026-05-01T05:00:00Z",
        "min": 1.0,
        "max": 3.0,
        "mean": 2.0,
        "delta": 2.0,
    }
    if rollup == "raw":
        assert [p["value"] for p in out["values"]] == [1.0, None, None, 3.0]
        assert [p.get("malformed", False) for p in out["values"]] == [False, False, True, False]
    else:
        assert sum(b["count"] for b in out["buckets"]) == 2


@DETAILS
@pytest.mark.parametrize("rollup", ["raw", "daily"])
def test_history_of_only_malformed_points_has_no_summary(detail, rollup) -> None:
    out = _history(detail, rollup, _rows(["NaN", "NaN"], end=BEGIN + timedelta(hours=5)))
    assert out["summary"] is None
    assert out["malformed_count"] == 2


@DETAILS
def test_clean_history_omits_the_malformed_fields(detail) -> None:
    out = _history(detail, "raw", _rows([1.0, None], end=BEGIN + timedelta(hours=5)))
    assert "malformed_count" not in out
    assert not any("malformed" in p for p in out["values"])


@DETAILS
def test_the_largest_accepted_values_summarize_to_finite_json(detail) -> None:
    out = _history(detail, "daily", _rows([1e300, -1e300, 1e300], end=BEGIN + timedelta(hours=5)))
    assert out["summary"]["min"] == -1e300


@DETAILS
@pytest.mark.parametrize("quality", ["bad", float("nan"), 1.5, None, True])
def test_a_malformed_quality_code_is_unknown_not_a_crash(detail, quality) -> None:
    rows = _rows([1.0], end=BEGIN + timedelta(hours=5))
    rows[0][2] = quality
    point = _history(detail, "raw", rows)["values"][0]
    assert point["value"] == 1.0
    assert "quality" not in point


@DETAILS
@pytest.mark.parametrize("row", [[1777593600000], "x", None, {}])
def test_an_unusable_row_is_an_upstream_error_not_a_dropped_point(detail, row) -> None:
    out = _history(detail, "raw", [*_rows([1.0], end=BEGIN), row])
    assert out["error"]["code"] == "upstream_error"
    assert out["error"]["temporary"] is True


@DETAILS
@pytest.mark.parametrize("stamp", [float("inf"), True, None])
def test_a_latest_read_does_not_skip_a_row_with_an_unusable_timestamp(detail, stamp) -> None:
    """That row may be the newest one, so an older reading cannot be called the latest."""
    out = _value(detail, [*_rows([7.0]), [stamp, "NaN", 0]])
    assert out["error"]["code"] == "upstream_error"


@DETAILS
def test_a_malformed_profile_sensor_is_an_error_row(detail, monkeypatch) -> None:
    names = {"S1-D3,0ft": _rows([5.0, 7.0]), "S1-D9,0ft": _rows([5.0, "NaN"])}
    monkeypatch.setattr(
        catalog,
        "enrich_locations",
        lambda *_a, **_k: [{"name": n, "parameters": ["Temp-Water"]} for n in names],
    )
    monkeypatch.setattr(
        timeseries,
        "select_series",
        lambda _o, loc, p, **_k: timeseries.SelectedSeries(f"{loc}.{p}.Inst.0.0.X"),
    )

    def fetch_window(ts_id: str, **_k: Any) -> dict[str, Any]:
        raw = next(v for n, v in names.items() if ts_id.startswith(n))
        rows = timeseries._values_from_payload({"values": raw})
        return {"ts_id": ts_id, "unit": "F", "measured_unit": "F", "values": rows}

    monkeypatch.setattr(timeseries, "fetch_window", fetch_window)
    from_cli = cli(["value", "profile", "NWDP/S1/Temp-Water", "--detail", detail])
    from_mcp = mcp(
        "cwms_get_profile",
        {"office": "NWDP", "name": "S1", "parameter": "Temp-Water", "detail": detail},
    )
    assert from_cli == from_mcp
    good, bad = from_mcp["profile"]
    assert good["value"] == 7.0
    assert (bad["value"], bad["error"]) == (None, "upstream_error")
    assert from_mcp["partial"] is True


@pytest.mark.parametrize("observation", [float("nan"), float("inf"), None])
def test_classify_never_uses_a_non_finite_number(observation) -> None:
    threshold = {"specified_level_id": "Top of Flood", "value": 10.0}
    assert levels.classify(observation, [threshold])[0] == "unknown"
    status, annotated = levels.classify(5.0, [{**threshold, "value": float("nan")}])
    assert (status, annotated) == ("unknown", [])


def test_malformed_latest_error_is_not_temporary(monkeypatch) -> None:
    monkeypatch.setattr(
        timeseries,
        "fetch_window",
        lambda *_a, **_k: {"values": timeseries._values_from_payload({"values": _rows(["NaN"])})},
    )
    with pytest.raises(CwmsToolsError) as exc:
        timeseries.fetch_latest("X", office="SWT")
    assert exc.value.envelope.code is ErrorCode.UPSTREAM_ERROR
    assert exc.value.envelope.temporary is False
