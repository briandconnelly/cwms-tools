"""Dependency-free timestamp helpers shared by `values` and `timeseries`.

Imports only `core.errors` among `cwms_tools` modules so both consumers can use it
without an import cycle (`values` imports `timeseries`).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from cwms_tools.core.errors import CwmsToolsError, ErrorCode

#: Longest supported look-back for latest-value reads: 366 days.
MAX_WINDOW_HOURS = 8784


def _invalid_window(value: Any) -> CwmsToolsError:
    return CwmsToolsError.of(
        ErrorCode.INVALID_FIELD,
        f"window_hours must be an integer from 1 to {MAX_WINDOW_HOURS}.",
        field="window_hours",
        value=value if isinstance(value, (int, float, str)) else str(value),
        reason=(
            f"Pass a look-back of 1 to {MAX_WINDOW_HOURS} hours (366 days), e.g. "
            "window_hours=24. For a longer span, read the history of one location and "
            "parameter (from a profile, name one depth sensor, not its parent): "
            "MCP `cwms_get_history` with `begin_iso` and `end_iso`, or "
            "CLI `cwms-tools value history` with `--begin` and `--end`."
        ),
    )


def validate_window_hours(hours: Any) -> int:
    """The look-back in whole hours, or `invalid_field` naming `window_hours`.

    Call on the RAW integer before any `timedelta(hours=...)` construction: a huge
    value overflows `timedelta`, and zero/negative windows read nothing.
    """
    if isinstance(hours, bool) or not isinstance(hours, int):
        raise _invalid_window(hours)
    if not 1 <= hours <= MAX_WINDOW_HOURS:
        raise _invalid_window(hours)
    return hours


def window_from_hours(hours: Any) -> timedelta:
    """Validate `hours` (see `validate_window_hours`), then build the look-back."""
    return timedelta(hours=validate_window_hours(hours))


def require_window_span(window: timedelta) -> timedelta:
    """Validate a look-back `timedelta` for direct core callers.

    Same bounds as `validate_window_hours`: a whole number of hours, 1 to 8784.
    (Every internal caller builds the window from an integer hour count.)
    """
    hours = window.total_seconds() / 3600
    if hours != int(hours) or not 1 <= hours <= MAX_WINDOW_HOURS:
        raise _invalid_window(int(hours) if hours == int(hours) else hours)
    return window


def parse_point_timestamp(point: dict[str, Any]) -> datetime | None:
    """Parse a raw point's ISO `timestamp` to an aware datetime, or `None`.

    Naive timestamps are assumed UTC so aware and naive points stay mutually
    comparable (CWMS emits `...Z`, but a mixed feed must not raise or misorder).
    """
    timestamp = point.get("timestamp")
    if not isinstance(timestamp, str):
        return None
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def timestamp_sort_key(point: dict[str, Any]) -> tuple[int, float]:
    """Sort key: parseable timestamps first, in true chronological order (by
    parsed epoch; a lexicographic string compare misorders mixed fractional-
    second precision like `...:00Z` vs `...:00.5Z`, or mixed zone offsets);
    missing or unparseable timestamps sort last."""
    parsed = parse_point_timestamp(point)
    return (1, 0.0) if parsed is None else (0, parsed.timestamp())


def sort_chronologically(points: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Points with a parseable timestamp, oldest first (each parsed once).

    Unparseable/missing timestamps are excluded (they can't be ordered, so they
    must never become first/last/latest). The sort is stable: points at the
    identical instant keep their input order, so the *last-listed* of a tie is
    the one reported as latest/last.
    """
    keyed: list[tuple[float, dict[str, Any]]] = []
    for point in points:
        parsed = parse_point_timestamp(point)
        if parsed is not None:
            keyed.append((parsed.timestamp(), point))
    keyed.sort(key=lambda kp: kp[0])
    return [p for _, p in keyed]


def latest_point(points: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Chronologically latest point with a parseable timestamp, in one pass.

    Each timestamp is parsed once. Of points at the identical instant the
    last-listed wins (`>=`), matching `sort_chronologically`.
    """
    best: dict[str, Any] | None = None
    best_ts = 0.0
    for point in points:
        parsed = parse_point_timestamp(point)
        if parsed is None:
            continue
        ts = parsed.timestamp()
        if best is None or ts >= best_ts:
            best, best_ts = point, ts
    return best
