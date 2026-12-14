"""#237: `get_profile` reads its depth sensors concurrently, folded in depth order."""

from __future__ import annotations

import threading
from typing import Any

import pytest

from cwms_tools.core import catalog, concurrency, deadline, values
from cwms_tools.core.errors import CwmsToolsError, ErrorCode

_T = 10  # generous wait for events/barriers: only a real hang reaches it

# Deliberately listed out of depth order; the profile must come back shallow -> deep.
_NAMES = ["GWLW_S1-D36,0ft", "GWLW_S1-D3,0ft", "GWLW_S1-D13,0ft"]
_DEPTH_ORDER = ["GWLW_S1-D3,0ft", "GWLW_S1-D13,0ft", "GWLW_S1-D36,0ft"]


@pytest.fixture
def workers(monkeypatch: pytest.MonkeyPatch):
    concurrency._reset_for_tests()

    def configure(n: int) -> None:
        monkeypatch.setenv("CWMS_TOOLS_WORKERS", str(n))
        concurrency._reset_for_tests()

    configure(8)
    yield configure
    concurrency._reset_for_tests()


@pytest.fixture
def live_session(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """A configured session and an empty cache, torn down so no config leaks to other tests."""
    from cwms_tools.core import session
    from cwms_tools.core.cache import Cache, set_cache

    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", "https://example.test/cwms-data/")
    session._state["config"] = None
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield
    cache.close()
    set_cache(None)
    session._state["config"] = None


@pytest.fixture
def sensors(monkeypatch: pytest.MonkeyPatch):
    """Stub the catalog with `_NAMES`; returns a setter for the `get_value` stub."""
    rows = [{"name": n, "parameters": ["Temp-Water"]} for n in _NAMES]
    monkeypatch.setattr(catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows)
    monkeypatch.setattr(values, "_require_profile_parent", lambda *a, **k: None)

    def install(fn: Any) -> None:
        monkeypatch.setattr(values, "get_value", fn)

    return install


def _point(unit: str = "degF", value: float = 1.0) -> dict[str, Any]:
    return {"value": value, "unit": unit, "timestamp": "t", "publisher": "p", "ts_id": "x"}


def _profile() -> dict[str, Any]:
    return values.get_profile("NWDP", "GWLW_S1", "Temp-Water")


def test_reads_overlap_and_output_stays_depth_ordered_with_deterministic_unit(
    workers, sensors, monkeypatch
) -> None:
    """All three reads are in flight at once (barrier) and finish deepest-first.

    The shallowest sensor fails; the unit must still come from the first *successful*
    entry in depth order (D13, degF), not from whichever read finished first (D36).
    """
    gates = {n: threading.Event() for n in _DEPTH_ORDER}
    barrier = threading.Barrier(3, timeout=_T)
    units = {"GWLW_S1-D13,0ft": "degF", "GWLW_S1-D36,0ft": "degC"}
    finished: list[str] = []

    def fake(office, loc, parameter, **_):
        barrier.wait()  # serial code would never get three reads running together
        assert gates[loc].wait(_T), f"{loc} never released"
        if loc == "GWLW_S1-D3,0ft":
            raise CwmsToolsError.of(ErrorCode.NOT_FOUND, "gone")
        return _point(units[loc])

    real_entry = values._profile_entry

    def entry(office, loc, *args, **kwargs):
        row = real_entry(office, loc, *args, **kwargs)
        finished.append(loc)  # recorded once the row exists, then the next gate opens
        order = list(reversed(_DEPTH_ORDER))
        if (i := order.index(loc)) + 1 < len(order):
            gates[order[i + 1]].set()
        return row

    monkeypatch.setattr(values, "_profile_entry", entry)
    gates["GWLW_S1-D36,0ft"].set()  # deepest finishes first
    sensors(fake)
    payload = _profile()

    assert finished == list(reversed(_DEPTH_ORDER))
    assert [e["name"] for e in payload["profile"]] == _DEPTH_ORDER
    assert [e.get("error") for e in payload["profile"]] == ["not_found", None, None]
    assert payload["unit"] == "degF"
    assert payload["sensor_count"] == 3
    assert payload["partial"] is True


def test_peak_concurrency_is_exactly_the_fanout_budget(workers, sensors, monkeypatch) -> None:
    names = [f"GWLW_S1-D{d},0ft" for d in range(1, 13)]
    rows = [{"name": n, "parameters": ["Temp-Water"]} for n in names]
    monkeypatch.setattr(catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows)
    budget = concurrency.fanout_budget()
    assert budget == 4
    barrier = threading.Barrier(budget, timeout=_T)
    lock = threading.Lock()
    entered = [0]
    live = [0]
    peak = [0]

    def fake(office, loc, parameter, **_):
        with lock:
            entered[0] += 1
            first_wave = entered[0] <= budget
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        try:
            if first_wave:
                barrier.wait()  # `budget` reads are provably in flight together
            return _point()
        finally:
            with lock:
                live[0] -= 1

    sensors(fake)
    payload = _profile()
    assert payload["sensor_count"] == 12
    assert peak[0] == budget  # reached, and never exceeded


def test_single_worker_is_serial_and_identical_to_multi_worker(
    workers, sensors, monkeypatch
) -> None:
    def fake(office, loc, parameter, **_):
        if loc == "GWLW_S1-D13,0ft":
            raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "boom", temporary=True)
        return _point("degC" if "D36" in loc else "degF", float(len(loc)))

    sensors(fake)
    parallel = _profile()
    workers(1)
    current = [0]
    peak = [0]
    inner = values.get_value

    def counting(*a, **k):
        current[0] += 1
        peak[0] = max(peak[0], current[0])
        try:
            return inner(*a, **k)
        finally:
            current[0] -= 1

    monkeypatch.setattr(values, "get_value", counting)
    serial = _profile()
    assert serial == parallel
    assert peak[0] == 1
    assert serial["partial_reasons"] == [
        "1 depth sensor(s) failed to read 'Temp-Water' (upstream_error, temporary); "
        "retry one with cwms_get_value"
    ]


def test_all_sensors_failing(workers, sensors) -> None:
    def fake(office, loc, parameter, **_):
        raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down")

    sensors(fake)
    payload = _profile()
    assert [e["name"] for e in payload["profile"]] == _DEPTH_ORDER
    assert all(e["error"] == "upstream_error" and e["value"] is None for e in payload["profile"])
    assert payload["unit"] == "EN"  # every read failed: the requested unit system
    assert payload["partial"] is True
    assert "_temporary" not in str(payload)


def test_deadline_expiring_mid_profile_marks_unstarted_sensors_like_failed_reads(
    workers, sensors, monkeypatch
) -> None:
    """Serial `get_value` raised the temporary deadline `upstream_error` per sensor, which
    became an error row; items `map_bounded` never starts must come out the same way."""
    workers(1)  # deterministic: D3 runs, spends the budget, D13/D36 are never started
    expired = threading.Event()
    monkeypatch.setattr(deadline, "remaining", lambda: -1.0 if expired.is_set() else 5.0)

    def fake(office, loc, parameter, **_):
        expired.set()
        return _point()

    sensors(fake)
    payload = _profile()
    assert [e.get("error") for e in payload["profile"]] == [
        None,
        "upstream_error",
        "upstream_error",
    ]
    assert [e["value"] for e in payload["profile"][1:]] == [None, None]
    assert payload["partial_reasons"] == [
        "2 depth sensor(s) failed to read 'Temp-Water' (upstream_error, temporary); "
        "retry one with cwms_get_value"
    ]


def test_unexpected_exception_still_fails_the_whole_call(workers, sensors) -> None:
    def fake(office, loc, parameter, **_):
        if loc == "GWLW_S1-D13,0ft":
            raise ValueError("bug")
        return _point()

    sensors(fake)
    with pytest.raises(ValueError, match="bug"):
        _profile()


def test_keyboard_interrupt_is_not_swallowed(workers, sensors) -> None:
    def fake(office, loc, parameter, **_):
        raise KeyboardInterrupt

    sensors(fake)
    with pytest.raises(KeyboardInterrupt):
        _profile()


# --- review follow-ups --------------------------------------------------------


def test_unexpected_exception_stops_later_reads_single_worker(workers, sensors) -> None:
    """Serial code stopped at the first unexpected exception; later sensors never hit upstream."""
    workers(1)
    called: list[str] = []

    def fake(office, loc, parameter, **_):
        called.append(loc)
        if loc == "GWLW_S1-D13,0ft":
            raise ValueError("bug")
        return _point()

    sensors(fake)
    with pytest.raises(ValueError, match="bug"):
        _profile()
    assert called == ["GWLW_S1-D3,0ft", "GWLW_S1-D13,0ft"]


def test_first_unexpected_exception_in_depth_order_wins(workers, sensors) -> None:
    """Both failing reads are in flight together; the shallower one is re-raised."""
    barrier = threading.Barrier(2, timeout=_T)

    def fake(office, loc, parameter, **_):
        if loc == "GWLW_S1-D36,0ft":
            return _point()
        barrier.wait()
        raise ValueError(loc)

    sensors(fake)
    with pytest.raises(ValueError, match=r"GWLW_S1-D3,0ft"):
        _profile()


def test_deadline_precedence_over_a_cached_answer_is_pinned(
    workers, monkeypatch, live_session
) -> None:
    """A sensor whose permanent `not_found` would come from cached ts ids, with no HTTP, now
    gets the temporary deadline `upstream_error` if its turn starts after expiry (the map
    checks the deadline before running it). Through the real canonical-id resolution."""
    from cwms_tools.core import timeseries

    workers(1)
    expired = threading.Event()
    monkeypatch.setattr(deadline, "remaining", lambda: -1.0 if expired.is_set() else 5.0)
    rows = [{"name": n, "parameters": ["Temp-Water"]} for n in _DEPTH_ORDER[:2]]
    monkeypatch.setattr(catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows)

    def ts_catalog(*, office_id, like=None, include_extents=False):
        loc = "GWLW_S1-D3,0ft" if "D3," in (like or "") else "GWLW_S1-D13,0ft"
        param = "Temp-Water" if loc == "GWLW_S1-D3,0ft" else "Elev"  # D13: no Temp-Water
        return type("D", (), {"json": {"entries": [{"name": f"{loc}.{param}.Inst.1Hour.0.X"}]}})

    monkeypatch.setattr(catalog.catalog_api, "get_timeseries_catalog", ts_catalog)

    def fetch_latest(tsid, **_):  # D3's read spends the budget
        expired.set()
        return {"latest": {"value": 1.0, "timestamp": "t"}, "unit": "degF"}

    monkeypatch.setattr(timeseries, "fetch_latest", fetch_latest)
    # D13's answer is already cached: serial code would report `not_found` without HTTP.
    catalog.ts_ids_for_location("NWDP", "GWLW_S1-D13,0ft")
    payload = _profile()
    assert [e.get("error") for e in payload["profile"]] == [None, "upstream_error"]
    assert "temporary" in payload["partial_reasons"][0]


def test_profile_reads_never_fetch_the_office_wide_catalog_for_ghost_sensors(
    workers, monkeypatch, live_session
) -> None:
    """A sensor the catalog said publishes the parameter but whose own lookup finds no ts ids
    is a ghost read. Its sibling repair is discarded by the profile (only the code is kept),
    so it must not trigger the unfiltered office-wide ts catalog fetch (one per sensor, no
    single-flight, once concurrent)."""
    names = [*_NAMES, "GWLW_S1"]
    locs = {
        "locations": [
            {"office-id": "NWDP", "name": n, "latitude": 47.65, "longitude": -122.33} for n in names
        ]
    }
    full_fetches: list[int] = []
    lock = threading.Lock()

    def ts_catalog(*, office_id, like=None, include_extents=False):
        if like is None:
            with lock:
                full_fetches.append(1)
            entries = [{"name": f"{n}.Temp-Water.Inst.1Hour.0.X"} for n in _NAMES]
        elif "|" in like:  # the profile's batched enrichment: children publish the parameter
            entries = [{"name": f"{n}.Temp-Water.Inst.1Hour.0.X"} for n in _NAMES]
        else:  # each sensor's own scoped lookup: no ts ids (ghost)
            entries = []
        return type("D", (), {"json": {"entries": entries}})

    monkeypatch.setattr(catalog.catalog_api, "get_timeseries_catalog", ts_catalog)
    monkeypatch.setattr(
        catalog.catalog_api, "get_locations_catalog", lambda **_: type("D", (), {"json": locs})
    )
    payload = _profile()
    assert [e.get("error") for e in payload["profile"]] == ["ghost_location"] * 3
    assert full_fetches == []
