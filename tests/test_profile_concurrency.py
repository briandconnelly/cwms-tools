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
    workers, sensors
) -> None:
    """All three reads are in flight at once (barrier), and complete deepest-first.

    The shallowest sensor fails; the unit must still come from the first *successful*
    entry in depth order (D13, degF), not from whichever read finished first (D36).
    """
    gates = {n: threading.Event() for n in _DEPTH_ORDER}
    barrier = threading.Barrier(3, timeout=_T)
    units = {"GWLW_S1-D13,0ft": "degF", "GWLW_S1-D36,0ft": "degC"}

    def fake(office, loc, parameter, **_):
        barrier.wait()  # serial code would never get three reads running together
        gates[loc].wait(_T)
        if loc == "GWLW_S1-D3,0ft":
            raise CwmsToolsError.of(ErrorCode.NOT_FOUND, "gone")
        return _point(units[loc])

    gates["GWLW_S1-D36,0ft"].set()  # deepest finishes first, releasing the next-shallower
    sensors(_chain(fake, gates))
    payload = _profile()

    assert [e["name"] for e in payload["profile"]] == _DEPTH_ORDER
    assert [e.get("error") for e in payload["profile"]] == ["not_found", None, None]
    assert payload["unit"] == "degF"
    assert payload["sensor_count"] == 3
    assert payload["partial"] is True


def _chain(fake, gates):
    """Wrap `fake` so completion order is deepest -> shallowest."""
    order = list(reversed(_DEPTH_ORDER))

    def run(office, loc, parameter, **kw):
        try:
            return fake(office, loc, parameter, **kw)
        finally:
            i = order.index(loc)
            if i + 1 < len(order):
                gates[order[i + 1]].set()

    return run


def test_peak_concurrency_stays_within_fanout_budget(workers, sensors, monkeypatch) -> None:
    names = [f"GWLW_S1-D{d},0ft" for d in range(1, 13)]
    rows = [{"name": n, "parameters": ["Temp-Water"]} for n in names]
    monkeypatch.setattr(catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows)
    lock = threading.Lock()
    live = [0]
    peak = [0]
    started = threading.Event()

    def fake(office, loc, parameter, **_):
        with lock:
            live[0] += 1
            peak[0] = max(peak[0], live[0])
        try:
            started.wait(0.01)  # hold briefly so overlap, if allowed, is observed
            return _point()
        finally:
            with lock:
                live[0] -= 1

    sensors(fake)
    payload = _profile()
    assert payload["sensor_count"] == 12
    assert peak[0] <= concurrency.fanout_budget() == 4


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
