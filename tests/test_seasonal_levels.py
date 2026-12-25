"""Seasonal levels are evaluated by CDA at the observation's instant.

When `get_location_level` returns a configuration with `seasonal-values` /
`interval-months`, the value comes from `get_level_as_timeseries`, which
interpolates the annual curve. These tests pin the query that produces it.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

import cwms
import pytest
import responses

from cwms_tools.core import levels, session, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode

API_ROOT = "https://example.test/cwms-data/"


@pytest.fixture
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield
    cache.close()
    set_cache(None)
    session._state["config"] = None


def test_seasonal_level_is_read_as_a_timeseries(configured) -> None:
    seasonal_config = {
        "location-level-id": "FOSS.Elev.Inst.0.Rule Curve",
        "office-id": "SWT",
        "specified-level-id": "Rule Curve",
        "level-date": "2026-01-01T00:00:00Z",
        # The seasonal marker: any of these keys routes to the timeseries read.
        "seasonal-values": [
            {"value": 1648.0, "offset-months": 0},
            {"value": 1645.0, "offset-months": 6},
        ],
        "interval-months": 12,
    }
    ts_payload = {
        "units": "ft",
        "values": [[1748793600000, 1645.0, 0]],
    }
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        # get_location_level → returns the seasonal config.
        mocked.add(
            responses.GET,
            re.compile(rf"{API_ROOT}levels/.*"),
            json=seasonal_config,
            status=200,
        )
        # get_level_as_timeseries → /levels/{id}/timeseries.
        # `responses` will match by URL prefix — both calls hit /levels/<...>
        # but the second one has /timeseries appended. Add it second so the
        # matcher prefers the more specific pattern.
        mocked.add(
            responses.GET,
            re.compile(rf"{API_ROOT}levels/.*/timeseries.*"),
            json=ts_payload,
            status=200,
        )

        result = levels.fetch_level_value(
            "FOSS.Elev.Inst.0.Rule Curve",
            office="SWT",
            effective_date=datetime(2026, 5, 17, tzinfo=UTC),
            unit="ft",
        )

    assert result["variety"] == "seasonal"
    assert result["source_workaround"] is None
    assert result["value"] == 1645.0
    assert "level_config" in result


@pytest.mark.parametrize("unit", ["EN", "ft"])
def test_constant_level_is_read_from_its_configuration(configured, unit) -> None:
    constant_config = {
        "location-level-id": "FOSS.Elev.Inst.0.Spillway Crest",
        "office-id": "SWT",
        "specified-level-id": "Spillway Crest",
        "level-date": "2026-01-01T00:00:00Z",
        "constant-value": 1675.0,
        "level-units-id": "ft",
    }
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(
            responses.GET,
            re.compile(rf"{API_ROOT}levels/.*"),
            json=constant_config,
            status=200,
        )

        result = levels.fetch_level_value(
            "FOSS.Elev.Inst.0.Spillway Crest",
            office="SWT",
            effective_date=datetime(2026, 5, 17, tzinfo=UTC),
            unit=unit,
        )

    assert result["variety"] == "constant"
    assert result["value"] == 1675.0
    assert result["unit"] == "ft"
    assert result["source_workaround"] is None


def test_seasonal_read_queries_the_evaluation_time_not_the_revision_date(configured) -> None:
    """#162 (Codex): a 1961 revision of an annual rule curve was being read at
    its 1961 date (February's value) regardless of today's date."""
    seasonal_config = {
        "location-level-id": "FOSS.Elev.Inst.0.Rule Curve",
        "office-id": "SWT",
        "specified-level-id": "Rule Curve",
        "level-date": "1961-02-13T06:00:00Z",
        "seasonal-values": [{"value": 1648.0, "offset-months": 0}],
        "interval-months": 12,
    }
    at = datetime(2026, 10, 12, 14, tzinfo=UTC)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(
            responses.GET, re.compile(rf"{API_ROOT}levels/.*"), json=seasonal_config, status=200
        )
        mocked.add(
            responses.GET,
            re.compile(rf"{API_ROOT}levels/.*/timeseries.*"),
            json={"units": "ft", "values": [[int(at.timestamp() * 1000), 1640.0, 0]]},
            status=200,
        )
        result = levels.fetch_level_value(
            "FOSS.Elev.Inst.0.Rule Curve",
            office="SWT",
            effective_date=datetime(1961, 2, 13, 6, tzinfo=UTC),
            at=at,
            unit="ft",
        )
        ts_call = next(c for c in mocked.calls if "/timeseries" in (c.request.url or ""))
        url = ts_call.request.url or ""
    assert "effective-date" not in url  # CDA ignores it here and picks the revision itself
    assert "begin=2026-10-12T14" in url
    assert "end=2026-10-12T15" in url
    assert result["evaluated_at"] == at.isoformat()


SEASONAL = {
    "office-id": "SWT",
    "specified-level-id": "Rule Curve",
    "level-date": "2026-01-01T00:00:00Z",
    "seasonal-values": [{"value": 1648.0, "offset-months": 0}],
    "interval-months": 12,
}
AT = datetime(2026, 5, 17, tzinfo=UTC)


def _mock_seasonal(mocked: responses.RequestsMock) -> None:
    mocked.add(responses.GET, re.compile(rf"{API_ROOT}levels/.*"), json=SEASONAL)
    mocked.add(
        responses.GET,
        re.compile(rf"{API_ROOT}levels/.*/timeseries.*"),
        json={"units": "ft", "values": [[1748793600000, 1645.0, 0]]},
    )


def test_level_id_is_one_encoded_path_segment(configured) -> None:
    """cwms-python puts the id into the path as is, so `#` would cut the URL short."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _mock_seasonal(mocked)
        levels.fetch_level_value(
            "FOSS.Elev.Inst.0.Pool #2/A", office="SWT", effective_date=AT, unit="ft"
        )
        paths = [(c.request.url or "").split("?")[0] for c in mocked.calls]
    encoded = f"{API_ROOT}levels/FOSS.Elev.Inst.0.Pool%20%232%2FA"
    assert paths == [encoded, f"{encoded}/timeseries"]


@pytest.mark.parametrize("unit", ["EN", "SI", "en"])
def test_seasonal_read_refuses_a_unit_system(configured, unit) -> None:
    """CDA labels metric values `EN` here, so a unit system cannot be compared safely."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _mock_seasonal(mocked)
        with pytest.raises(CwmsToolsError) as info:
            levels.fetch_level_value(
                "FOSS.Elev.Inst.0.Rule Curve", office="SWT", effective_date=AT, unit=unit
            )
        assert not [c for c in mocked.calls if "/timeseries" in (c.request.url or "")]
    assert info.value.envelope.code is ErrorCode.UPSTREAM_ERROR
    assert info.value.envelope.temporary is False


def test_observation_without_a_unit_leaves_the_seasonal_threshold_unresolved(
    configured, monkeypatch
) -> None:
    """A unit system never stands in for the observation's unit (#277)."""
    level_id = "FOSS.Elev.Inst.0.Rule Curve"
    row = {**SEASONAL, "location-level-id": level_id}
    monkeypatch.setattr(levels, "list_levels", lambda *_a, **_k: {"levels": [row]})
    monkeypatch.setattr(levels, "applicable_revisions", lambda *_a, **_k: [row])
    monkeypatch.setattr(levels, "unidentified_applicable_rows", lambda *_a, **_k: 0)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _mock_seasonal(mocked)
        args = {"office": "SWT", "location": "FOSS", "parameter": "Elev", "at": AT}
        unresolved = values._resolve_raw(**args, unit="EN")
        assert len(mocked.calls) == 0  # nothing to compare, so no level is read
        resolved = values._resolve_raw(**args, unit="ft")  # Control
    assert unresolved.candidates == ()
    assert [o.reason for o in unresolved.outcomes] == [values.REASON_UNIT_MISMATCH]
    assert [c["value"] for c in resolved.candidates] == [1645.0]
