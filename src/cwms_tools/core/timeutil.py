"""Dependency-free timestamp helpers shared by `values` and `timeseries`.

Kept free of other `cwms_tools` imports so both modules can use it without an
import cycle (`values` imports `timeseries`).
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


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
    """Points with a parseable timestamp, oldest first.

    Unparseable/missing timestamps are excluded (they can't be ordered, so they
    must never become first/last/latest). The sort is stable: points at the
    identical instant keep their input order, so the *last-listed* of a tie is
    the one reported as latest/last.
    """
    return sorted(
        (p for p in points if parse_point_timestamp(p) is not None),
        key=timestamp_sort_key,
    )
