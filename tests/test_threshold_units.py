"""#277: numbers are compared only when both units are known and the same."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import unquote

import cwms
import pytest
import responses

from cwms_tools.core import session, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.units import same_unit
from tests.surface_harness import API_ROOT, read_value, series_body, stub_catalog, stub_series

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


@pytest.mark.parametrize(
    ("a", "b", "same"),
    [
        ("ft", "ft", True),
        ("ft", "FEET", True),
        ("ac-ft", "acre-feet", True),
        ("cfs", "ft3/s", True),
        ("F", "degF", True),
        ("langley/min", "langley/min", True),  # not in the table, but identical
        ("ft", "m", False),
        ("cfs", "kcfs", False),
        ("ac-ft", "KAF", False),
        ("C", "F", False),
        ("kW", "KW", False),  # not in the table: only an exact match counts
        ("EN", "EN", False),
        ("ft", "EN", False),
        ("SI", "m", False),
        (None, None, False),
        ("ft", None, False),
        ("", "", False),
        (" ", "ft", False),
        (3, 3, False),
        ("unknown", "Unknown", False),
        ("none", "none", False),
        ("N/A", "N/A", False),
    ],
)
def test_same_unit(a: Any, b: Any, same: bool) -> None:
    assert same_unit(a, b) is same
    assert same_unit(b, a) is same


def _level_id(name: str) -> str:
    return f"FOSS.Elev.Inst.0.{name}"


def _read(
    detail: str, levels: dict[str, dict[str, Any]], *, observation: float = 20.0, units: Any = "ft"
) -> dict[str, Any]:
    """`levels` maps a specified level name to `{value, unit, seasonal}`."""
    now = datetime.now(tz=UTC)
    listing = [
        {
            "location-level-id": _level_id(name),
            "specified-level-id": name,
            "level-date": "2000-01-01T00:00:00Z",
        }
        for name in levels
    ]

    def level(request):
        url = unquote(request.url)
        spec = next(v for k, v in levels.items() if _level_id(k) in url)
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


SEASONAL = pytest.mark.parametrize("seasonal", [False, True], ids=["constant", "seasonal"])


@DETAILS
@SEASONAL
def test_20_ft_is_not_above_a_10_m_flood_level(detail, seasonal) -> None:
    out = _read(detail, {"Top of Flood": {"value": 10.0, "unit": "m", "seasonal": seasonal}})
    assert out["value"] == 20.0
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "unresolved")
    assert out["thresholds_active"] == []
    # The threshold is still visible, with no relation or delta to misread.
    assert out["thresholds_unresolved"] == [
        {
            "level_id": _level_id("Top of Flood"),
            "reason": "unit_mismatch",
            "value": 10.0,
            "unit": "m",
        }
    ]


@DETAILS
@SEASONAL
@pytest.mark.parametrize("unit", ["ft", "FEET"])
def test_the_same_unit_or_an_alias_is_compared(detail, seasonal, unit) -> None:
    out = _read(detail, {"Top of Flood": {"value": 10.0, "unit": unit, "seasonal": seasonal}})
    assert (out["status_class"], out["level_lookup_status"]) == ("flood", "computed")
    assert out["thresholds_active"][0]["delta"] == 10.0
    assert out["thresholds_active"][0]["unit"] == unit


@DETAILS
@SEASONAL
@pytest.mark.parametrize("unit", [None, "", "EN"])
def test_a_level_without_a_physical_unit_is_unresolved(detail, seasonal, unit) -> None:
    out = _read(detail, {"Top of Flood": {"value": 10.0, "unit": unit, "seasonal": seasonal}})
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "unresolved")
    assert out["thresholds_unresolved"] == [
        {"level_id": _level_id("Top of Flood"), "reason": "unit_mismatch", "value": 10.0}
    ]


@DETAILS
@SEASONAL
@pytest.mark.parametrize("units", [None, "EN"])
def test_an_observation_without_a_unit_is_never_classified(detail, seasonal, units) -> None:
    levels = {"Top of Flood": {"value": 10.0, "unit": "ft", "seasonal": seasonal}}
    out = _read(detail, levels, units=units)
    assert out["value"] == 20.0
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "unresolved")
    assert out["thresholds_unresolved"] == [
        {"level_id": _level_id("Top of Flood"), "reason": "unit_mismatch"}
    ]


@DETAILS
def test_valid_thresholds_survive_beside_an_incompatible_one(detail) -> None:
    out = _read(
        detail,
        {
            "Top of Conservation": {"value": 15.0, "unit": "ft"},
            "Top of Flood": {"value": 10.0, "unit": "m"},
        },
    )
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "partial")
    assert [(t["specified_level_id"], t["delta"]) for t in out["thresholds_active"]] == [
        ("Top of Conservation", 5.0)
    ]
    assert [t["reason"] for t in out["thresholds_unresolved"]] == ["unit_mismatch"]


# -- #280: non-finite thresholds -----------------------------------------------------


@DETAILS
@SEASONAL
@pytest.mark.parametrize(
    "bad", [float("nan"), float("inf"), float("-inf"), "NaN", "Infinity", -1.7e308, True]
)
def test_a_non_finite_threshold_is_unresolved_beside_a_valid_one(detail, seasonal, bad) -> None:
    out = _read(
        detail,
        {
            "Top of Conservation": {"value": 25.0, "unit": "ft"},
            "Top of Flood": {"value": bad, "unit": "ft", "seasonal": seasonal},
        },
    )
    # Without the flood level, "below conservation" would read as nominal.
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "partial")
    assert out["thresholds_unresolved"] == [
        {"level_id": _level_id("Top of Flood"), "reason": "no_numeric_value"}
    ]


@DETAILS
def test_only_non_finite_thresholds_is_no_levels(detail) -> None:
    out = _read(detail, {"Top of Flood": {"value": float("inf"), "unit": "ft"}})
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "no_levels")


def test_the_requested_unit_never_stands_in_for_a_missing_one() -> None:
    """A direct core caller may request `ft`; an unlabeled observation is still unknown."""
    now = datetime.now(tz=UTC)
    row = {"location-level-id": _level_id("Top of Flood"), "specified-level-id": "Top of Flood"}
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        stub_catalog(mocked)
        at = int((now - timedelta(minutes=5)).timestamp() * 1000)
        stub_series(mocked, series_body([[at, 20.0, 0]], units=None))
        mocked.add(
            responses.GET,
            f"{API_ROOT}levels",
            json={"levels": [{**row, "level-date": "2000-01-01T00:00:00Z"}]},
        )
        mocked.add(
            responses.GET,
            re.compile(rf"{API_ROOT}levels/.*"),
            json={"constant-value": 10.0, "level-units-id": "ft"},
        )
        out = values.get_value("SWT", "FOSS", "Elev", unit="ft", classify_against_levels=True)
    assert out["level_lookup_status"] == "unresolved"
