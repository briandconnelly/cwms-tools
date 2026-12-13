"""#230: first/last/latest selection is chronological, not lexical."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest

from cwms_tools.core import timeseries, timeutil, values

WHOLE = {"timestamp": "2026-05-17T18:00:00Z", "value": 1.0}
FRAC = {"timestamp": "2026-05-17T18:00:00.500Z", "value": 2.0}
# Lexically "…:00.500Z" < "…:00Z" ('.' sorts before 'Z'), so FRAC is wrongly "first".


@pytest.mark.parametrize("pts", [[WHOLE, FRAC], [FRAC, WHOLE]])
def test_summarize_mixed_precision(pts: list[dict[str, Any]]) -> None:
    s = values._summarize(pts)
    assert s is not None
    assert (s["first"], s["last"], s["delta"]) == (1.0, 2.0, 1.0)


@pytest.mark.parametrize("pts", [[WHOLE, FRAC], [FRAC, WHOLE]])
def test_latest_point_mixed_precision(pts: list[dict[str, Any]]) -> None:
    assert timeseries._latest_point(pts) == FRAC


def test_fetch_latest_mixed_precision(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(timeseries, "fetch_window", lambda *a, **k: {"values": [FRAC, WHOLE]})
    out = timeseries.fetch_latest("X.Elev.Inst.1Hour.0.Best", office="O", window=timedelta(hours=1))
    assert out["latest"] == FRAC


def test_mixed_utc_offsets() -> None:
    # 12:00-06:00 == 18:00Z, which is later than 17:30Z despite a lexically smaller string.
    later = {"timestamp": "2026-05-17T12:00:00-06:00", "value": 5.0}
    earlier = {"timestamp": "2026-05-17T17:30:00Z", "value": 3.0}
    assert timeseries._latest_point([later, earlier]) == later
    s = values._summarize([later, earlier])
    assert s is not None
    assert (s["first"], s["last"]) == (3.0, 5.0)


def test_malformed_timestamps_never_selected() -> None:
    bad = {"timestamp": "zzzz-not-a-date", "value": 99.0}  # lexically greatest
    s = values._summarize([WHOLE, bad, FRAC])
    assert s is not None
    assert (s["count"], s["last"], s["max"]) == (2, 2.0, 2.0)
    assert timeseries._latest_point([WHOLE, bad]) == WHOLE
    assert timeseries._latest_point([bad]) is None
    assert values._summarize([bad]) is None


def test_ties_keep_input_order_last_wins() -> None:
    a = {"timestamp": "2026-05-17T18:00:00Z", "value": 1.0}
    b = {"timestamp": "2026-05-17T18:00:00.000Z", "value": 2.0}  # same instant
    assert timeseries._latest_point([a, b]) == b
    assert timeseries._latest_point([b, a]) == a
    s = values._summarize([a, b])
    assert s is not None
    assert (s["first"], s["last"]) == (1.0, 2.0)


def test_timeutil_helpers() -> None:
    assert timeutil.parse_point_timestamp({"timestamp": 5}) is None
    naive = timeutil.parse_point_timestamp({"timestamp": "2026-05-17T18:00:00"})
    assert naive is not None and naive.utcoffset() == timedelta(0)
    assert timeutil.sort_chronologically([{"timestamp": None}, FRAC, WHOLE]) == [WHOLE, FRAC]


def test_timeutil_latest_point() -> None:
    assert timeutil.latest_point([]) is None
    assert timeutil.latest_point([{"timestamp": "bad"}]) is None
    assert timeutil.latest_point([FRAC, WHOLE]) == FRAC
