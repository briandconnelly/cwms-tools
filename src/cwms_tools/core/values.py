"""Task-completing logic for `cwms_get_value` and `cwms_get_history`.

These tools combine timeseries reads with the applicable-threshold lookup so
the most common §9 task ("what's the current value of X at place Y?")
resolves in one tool call rather than four.
"""

from __future__ import annotations

import contextvars
import re
import threading
import time
from bisect import bisect_left
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

from cwms_tools.core import (
    catalog,
    concurrency,
    deadline,
    depth,
    levels,
    offices,
    progress,
    publishers,
    timeseries,
    timeutil,
    units,
)
from cwms_tools.core.errors import CwmsToolsError, ErrorCode, RepairIntent
from cwms_tools.core.models import Rollup
from cwms_tools.core.numeric import finite_float

#: Allowed `rollup` modes for `get_history`, derived from the `Rollup` enum so
#: the enum stays the single source of truth (no drift). `raw` returns every
#: point; `hourly`/`daily` return per-bucket min/max/mean/count instead.
ROLLUP_MODES: tuple[str, ...] = tuple(r.value for r in Rollup)

#: Hard cap on raw points returned in `values` under `rollup='raw'` (the
#: default). A naive default call over a long window on a 15-minute series can
#: otherwise return tens of thousands of rows, a context bomb for the caller
#: (#66). `value_count` still reports the true (uncapped) count fetched; only
#: the `values` array is capped.
MAX_RAW_HISTORY_POINTS = 5_000

#: Most upstream rows one history read may cover, in any rollup (#278): over 11 years of
#: 15-minute data. A larger window is refused before its rows are processed. This bounds
#: work and memory (one page of about 34 bytes per row, then one dict per row), not time.
#: `get_value` is outside it: its window is limited to 366 days instead.
MAX_HISTORY_POINTS = 400_000

#: Most `hourly`/`daily` buckets returned (#278): 208 days of hours, 13.7 years of days.
#: Counts non-empty buckets, so a sparse series may cover a longer window.
MAX_HISTORY_BUCKETS = 5_000

# How long the threshold/status lookup is allowed to take before the caller
# is given back an unclassified value. CWMS's `/levels` endpoint is
# unreliably slow for big offices (NWDM reliably exceeds 60s). The chosen
# budget tries to balance "computed-most-of-the-time-on-warm-cache" against
# "an interactive caller never waits indefinitely". Tunable per call via `status_budget_seconds`.
_STATUS_BUDGET_SECONDS: float = 8.0


def get_value(
    office: str,
    location: str,
    parameter: str,
    *,
    ts_id: str | None = None,
    window: timedelta = timedelta(hours=24),
    unit: str = "EN",
    classify_against_levels: bool = False,
    status_budget_seconds: float | None = None,
    sibling_repair: bool = True,
) -> dict[str, Any]:
    """Latest value for one (office, location, parameter).

    `ts_id` names the exact series to read; it must match `location` and `parameter`
    and be published there, else this raises rather than read another series (#295).
    Omitted, the series is chosen by publisher rank, and `ts_id_alternatives_count`
    says how many others were passed over.

    Threshold classification against CWMS Location Levels is OFF by default.
    The `/levels` endpoint is slow on big offices (the 8 s budget was
    exceeded on every cold-cache call in evaluation; NWDM exceeds 60 s), so
    the value-only path is the fast default. Set
    `classify_against_levels=True` to opt into the slower classified path.

    Response always carries `level_lookup_status` so the caller can
    distinguish "skipped on purpose" from "attempted but incomplete":

    - `"skipped"`: classification was not requested.
    - `"computed"`: thresholds were resolved and applied.
    - `"busy"`: `MAX_PENDING_LOOKUPS` other lookups were running for the whole budget, so
      this one never started. A retry may help.
    - `"timed_out"`: the upstream level lookup exceeded the budget. The shared lookup
      keeps running under its own deadline; a retry joins it, and a completely-read level
      listing is cached and may make it faster. A caller whose wait expires before
      pagination finishes gets this status, not `lookup_failed`.
    - `"partial"`: some applicable levels resolved and some did not (an
      upstream fetch failed, a row was malformed, or the variety carries no
      numeric value). `status_class` is `unknown` (a reassuring class built on
      incomplete data is never reported); the resolved thresholds stay in
      `thresholds_active` so a crossed one is still visible, and
      `thresholds_unresolved` names the rest with a reason each.
    - `"unresolved"`: levels apply but none could be compared, at least one because its
      unit or the observation's is missing or they differ (`thresholds_unresolved` reason
      `unit_mismatch`, #277). Units are never converted. When the observation has no unit
      the levels are not read, so no entry carries a value.
    - `"no_levels"`: the listing succeeded, nothing resolved and no level read
      failed upstream (none defined, or none carries a finite number);
      `thresholds_unresolved` may be non-empty. Retrying will not change it.
    - `"lookup_failed"`: the upstream lookup failed: the listing failed or could not be
      read completely (a failed later page, repeated or malformed cursor, exhausted page
      budget, `total` mismatch; unlike `partial`, no level was evaluated), or nothing
      resolved and at least one level read failed (even beside non-numeric
      levels). `level_lookup_temporary` says whether a retry may help (the
      upstream error's `temporary` flag; any failed read being temporary
      counts); each `fetch_failed` entry carries its own `temporary`.

    Thresholds are the level revisions in force at the observation
    timestamp and are evaluated there (seasonal levels at that instant);
    `status_class` semantics follow `StatusClass`. With no usable levels
    the class is `unknown`. When it is `unknown` although the lookup was `computed`,
    `status_unknown` gives the reason and the levels responsible (#301).

    `status_budget_seconds` (default 8 s) caps how long the threshold
    lookup may run when classification is requested.

    `sibling_repair=False` skips the office-wide sibling lookup that enriches a
    `ghost_location` error (the code is unchanged); only the profile uses it.
    """
    timeutil.require_window_span(window)
    if ts_id is not None:
        timeseries.check_ts_id(ts_id, location=location, parameter=parameter)
    office = offices.require_known_office(office)
    tsid, alternatives = timeseries.select_series(
        office, location, parameter, ts_id=ts_id, sibling_repair=sibling_repair
    )
    parts = publishers.parse_ts_id(tsid)
    series = timeseries.fetch_latest(tsid, office=office, window=window, unit=unit)
    latest = series.get("latest") or {}
    observation = latest.get("value") if isinstance(latest, dict) else None
    timestamp = latest.get("timestamp") if isinstance(latest, dict) else None

    observed_at = _coerce_dt(timestamp) or datetime.now(tz=UTC)
    thresholds_active: list[dict[str, Any]] = []
    thresholds_unresolved: list[dict[str, Any]] = []
    level_lookup_temporary: bool | None = None
    status_class = "unknown"
    level_lookup_status = "skipped"
    if classify_against_levels and observation is not None:
        budget = (
            status_budget_seconds if status_budget_seconds is not None else _STATUS_BUDGET_SECONDS
        )
        (
            thresholds_active,
            status_class,
            level_lookup_status,
            thresholds_unresolved,
            level_lookup_temporary,
        ) = _resolve_thresholds_with_timeout(
            timeout=budget,
            office=office,
            location=location,
            parameter=parameter,
            observation=observation,
            # Not `unit`: that falls back to the requested system when CDA names none.
            unit=series.get("measured_unit") or "",
            at=observed_at,
        )

    note = None
    if observation is None:
        note = f"No value in the last {_window_text(window)}. "
        if window < timedelta(hours=timeutil.MAX_WINDOW_HOURS):
            note += (
                f"Try a larger `window_hours` (up to {timeutil.MAX_WINDOW_HOURS}). A value "
                "found that way is old, not current: report its `timestamp`."
            )
        else:
            note += (
                "This is the longest window here; read an earlier one with cwms_get_history "
                "and this `ts_id`."
            )
    status_unknown = (
        levels.explain_unknown(thresholds_active)
        if level_lookup_status == "computed" and status_class == "unknown"
        else None
    )
    return {
        "ts_id": tsid,
        "ts_id_alternatives_count": alternatives or None,
        "office_id": office,
        "location": location,
        "parameter": parameter,
        "publisher": parts.version if parts else None,
        "value": observation,
        "unit": series.get("unit", unit),
        "timestamp": timestamp,
        "note": note,
        "status_class": status_class,
        "status_unknown": status_unknown,
        "thresholds_active": thresholds_active,
        "level_lookup_status": level_lookup_status,
        "thresholds_unresolved": thresholds_unresolved,
        "level_lookup_temporary": level_lookup_temporary,
        # Kept for the response contract: a latest-value read is always complete.
        "truncated": False,
        "truncation_hint": None,
    }


def get_profile(
    office: str,
    name: str,
    parameter: str,
    *,
    window: timedelta = timedelta(hours=24),
    unit: str = "EN",
    use_cache: bool = True,
) -> dict[str, Any]:
    """Read every depth-tagged sensor of one string in a single call (#26/#27).

    `name` is the parent "string" location (e.g. `GWLW_S1`). This finds the
    co-located depth-tagged sensors that publish `parameter` (e.g.
    `GWLW_S1-D3,0ft`, `-D13,0ft`, ...), fetches each one's latest value, and
    returns them as a profile sorted shallow→deep with structured
    `depth: {value, unit}` per sensor — so a stratification question is one
    round-trip instead of one call per depth, with no need to decode the
    cryptic `D<n>,0ft` tag.
    """
    timeutil.require_window_span(window)
    office = offices.require_known_office(office)
    # `enrich_locations(like=...)` still fetches the full per-office locations
    # catalog (cached) and filters it client-side, but the `like` scopes the
    # potentially-large timeseries-catalog enrichment to this string's depth
    # children (`<parent>-D...`) instead of the whole office. That client-side
    # filter is a plain substring match (no regex); the server-side ts `like` is
    # built from re.escape'd, anchored row names; and the `startswith(prefix)`
    # filter below is the precise selector — so the parent name can't widen or
    # inject into the upstream query.
    prefix = f"{name}-D"
    enriched = catalog.enrich_locations(office, like=prefix, use_cache=use_cache)
    children: list[tuple[str, dict[str, Any]]] = []
    # Depth sensors whose catalog lookup failed (#190): unknown, so they are
    # reported rather than silently left out of the profile.
    unchecked: dict[str, int] = {}
    for row in enriched:
        loc = row["name"]
        if not loc.startswith(prefix):
            continue
        parsed = depth.parse_depth(loc)
        if parsed is None:
            continue
        reason = row.get("enrichment_incomplete")
        if reason:
            unchecked[reason] = unchecked.get(reason, 0) + 1
            continue
        if parameter not in row.get("parameters", []):
            continue
        children.append((loc, parsed))
    children.sort(key=lambda c: depth.depth_sort_key(c[0]))
    if not children and not unchecked:
        _require_profile_parent(office, name, use_cache=use_cache)

    profile = _read_sensors(office, children, parameter, window=window, unit=unit)
    # Top-level `unit` mirrors the other value tools: the actual measurement
    # unit of the readings (e.g. degF, ft), taken from the first sensor read
    # successfully; fall back to the requested unit system if every read failed.
    measured_unit = next((e["unit"] for e in profile if e.get("unit")), unit)
    response: dict[str, Any] = {
        "office_id": office,
        "name": name,
        "parameter": parameter,
        "unit": measured_unit,
        "sensor_count": len(profile),
        "profile": profile,
    }
    # Sensors whose read failed keep their `error` row; the profile is then
    # incomplete too, so `partial: false` never sits beside an error row. Only
    # a temporary failure is worth retrying unchanged; any other is pointed at
    # the single-sensor read, whose error carries the repair.
    failed: dict[tuple[str, bool], int] = {}
    for entry in profile:
        temporary = entry.pop("_temporary", False)
        if code := entry.get("error"):
            failed[code, temporary] = failed.get((code, temporary), 0) + 1
    reasons = [
        f"{n} depth sensor(s) not checked for {parameter!r} ({reason}); "
        "read one with cwms_get_value"
        for reason, n in unchecked.items()
    ] + [
        f"{n} depth sensor(s) failed to read {parameter!r} "
        + (
            f"({code}, temporary); retry one with cwms_get_value"
            if temporary
            else f"({code}); read one with cwms_get_value for its repair"
        )
        for (code, temporary), n in failed.items()
    ]
    if reasons:
        response["partial"] = True
        response["partial_reasons"] = reasons
    if not unchecked and not profile:
        response["note"] = (
            f"No depth-tagged sensors under {name!r} publish {parameter!r} in {office}. "
            "Confirm the parent string id and parameter with cwms_list_parameters / "
            "cwms_search_places, or read a single sensor with cwms_get_value."
        )
    # A failed read is null too, but `partial_reasons` already covers it.
    empty = sum(1 for e in profile if e["value"] is None and "error" not in e)
    if empty:
        response["note"] = (
            f"{empty} of {len(profile)} sensors have no value in the last {_window_text(window)}. "
        ) + (
            f"Try a larger `window_hours` (up to {timeutil.MAX_WINDOW_HOURS}). Values found that "
            "way are old, not current, and may differ in time: compare each `timestamp`."
            if window < timedelta(hours=timeutil.MAX_WINDOW_HOURS)
            else "This is the longest window here; read earlier ones with cwms_get_history."
        )
    return response


def _window_text(window: timedelta) -> str:
    return f"{window.total_seconds() / 3600:g} h"


class _Skipped(Exception):
    """A sensor read not started because an earlier read failed unexpectedly."""


def _read_sensors(
    office: str,
    children: list[tuple[str, dict[str, Any]]],
    parameter: str,
    *,
    window: timedelta,
    unit: str,
) -> list[dict[str, Any]]:
    """Profile rows for `children` (already depth-sorted), read concurrently.

    Reads are bounded and caller-runs (`concurrency.map_bounded`) and are then folded in depth
    order, so error rows and everything derived from them come out exactly as the serial loop
    produced them: no read depended on an earlier one's result. An unexpected (non-CWMS)
    exception sets a per-call abort flag so reads not yet started are skipped, as the serial
    loop stopped there; the first such exception in depth order among those that ran is raised.

    One deliberate precedence change: `map_bounded` checks the per-call deadline before each
    read starts, so a sensor whose turn begins after expiry gets the temporary deadline
    `upstream_error` even where the serial read would have answered from cache without HTTP
    (e.g. a permanent `not_found` from cached ts ids). "Not determined in time" is true, and
    a retry returns the cached answer.
    """
    abort = threading.Event()
    progress.expect(len(children), "sensors read")

    def read(child: tuple[str, dict[str, Any]]) -> dict[str, Any]:
        if abort.is_set():  # an earlier read failed unexpectedly: the serial loop had stopped
            raise _Skipped
        try:
            return _profile_entry(office, child[0], parameter, child[1], window=window, unit=unit)
        except Exception:
            abort.set()
            raise
        finally:
            progress.step()

    outcomes = concurrency.map_bounded(read, children)
    profile: list[dict[str, Any]] = []
    for (loc, parsed), outcome in zip(children, outcomes, strict=True):
        err = outcome.error
        if err is None:
            profile.append(outcome.unwrap())
        elif isinstance(err, _Skipped):
            continue  # never ran; the unexpected error that set `abort` is raised below
        elif isinstance(err, CwmsToolsError):
            # Only a sensor the map never started (per-call deadline spent): the serial
            # read would have raised this same envelope from `get_value`, so it becomes the
            # same per-sensor error row.
            profile.append(_failed_entry(loc, parsed, err))
        else:  # unexpected: first in depth order among the reads that ran
            raise err
    return profile


def _require_profile_parent(office: str, name: str, *, use_cache: bool) -> None:
    """An empty profile for a parent id the catalog lacks is `not_found`, not an
    empty success (#163): `gwlw_s1` must not look like a sensor-less string.

    A failed catalog read keeps today's empty success; profile is not describe,
    and a transient failure must not turn into a `not_found`.
    """
    try:
        payload = catalog.get_locations_catalog(office, use_cache=use_cache)
    except CwmsToolsError:
        return
    if catalog.location_catalog_row(office, name, payload=payload) is None:
        raise catalog.location_not_found_error(office, name, payload=payload)


def _profile_entry(
    office: str,
    location: str,
    parameter: str,
    parsed_depth: dict[str, Any],
    *,
    window: timedelta,
    unit: str,
) -> dict[str, Any]:
    """One profile row: depth metadata plus the sensor's latest value.

    A per-sensor failure degrades to `value: null` with an `error` code rather
    than failing the whole profile, so one dead sensor doesn't sink the read.
    """
    try:
        point = get_value(
            office,
            location,
            parameter,
            window=window,
            unit=unit,
            classify_against_levels=False,
            sibling_repair=False,  # the row keeps only the error code, never the repair
        )
    except CwmsToolsError as err:
        return _failed_entry(location, parsed_depth, err)
    entry: dict[str, Any] = {"name": location, "depth": parsed_depth}
    entry.update(
        value=point.get("value"),
        unit=point.get("unit", unit),
        timestamp=point.get("timestamp"),
        publisher=point.get("publisher"),
        ts_id=point.get("ts_id"),
    )
    return entry


def _failed_entry(
    location: str, parsed_depth: dict[str, Any], err: CwmsToolsError
) -> dict[str, Any]:
    """The profile row for a sensor whose read failed (`value: null` plus the error code)."""
    entry: dict[str, Any] = {"name": location, "depth": parsed_depth}
    entry.update(value=None, timestamp=None, error=err.envelope.code.value)
    # Internal: read by `get_profile` for its partial reason, then removed.
    entry["_temporary"] = err.envelope.temporary
    return entry


_TZ_HINT = "RFC3339 with timezone; append Z for UTC, e.g. 2026-10-05T00:00:00Z"


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_rfc3339(value: str, *, field: str) -> datetime:
    """Parse a surface timestamp argument; reject garbage and timezone-less input (#167).

    Text that does not parse could be anything, so the error omits it, along with
    the parser's own message, which quotes it (#285). A naive timestamp did parse
    and is echoed.
    """
    text = value.strip()
    if text[-1:] in ("z", "Z"):  # RFC3339 s5.6 allows lowercase t/z
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text.replace("t", "T", 1))
    except ValueError:
        raise CwmsToolsError.of(
            ErrorCode.INVALID_FIELD,
            f"Could not parse {field} as RFC3339.",
            field=field,
            reason=_TZ_HINT,
        ) from None
    if parsed.tzinfo is None:
        if _DATE_ONLY.fullmatch(text):
            fix = f"A full date-time with timezone is required, e.g. {text}T00:00:00Z."
        else:
            fix = (
                "No timezone was given, so the instant is ambiguous; "
                f"append Z for UTC, e.g. {text}Z."
            )
        raise CwmsToolsError.of(
            ErrorCode.INVALID_FIELD,
            f"{field} has no timezone: {value!r}.",
            field=field,
            value=value,
            reason=fix,
        )
    return parsed


def require_window(
    begin: datetime, end: datetime, *, begin_field: str = "begin", end_field: str = "end"
) -> None:
    """Reject naive datetimes and empty/inverted windows before any upstream call (#167)."""
    for name, dt in ((begin_field, begin), (end_field, end)):
        if dt.tzinfo is None:
            raise CwmsToolsError.of(
                ErrorCode.INVALID_FIELD,
                f"{name} has no timezone.",
                field=name,
                value=dt.isoformat(),
                reason=_TZ_HINT,
            )
    if end <= begin:
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            f"{end_field} must be after {begin_field}.",
            field=end_field,
            value=end.isoformat(),
            reason=(
                f"Got {begin_field}={begin.isoformat()} and {end_field}={end.isoformat()}; "
                f"set {end_field} later than {begin_field} "
                "(an empty or inverted window has no data)."
            ),
        )


def get_history(
    office: str,
    location: str,
    parameter: str,
    *,
    begin: datetime,
    end: datetime,
    ts_id: str | None = None,
    unit: str = "EN",
    rollup: str = "raw",
) -> dict[str, Any]:
    """Windowed history for one (office, location, parameter).

    `ts_id` works as on `get_value`: exactly that series, or an error (#295).

    A window with more than `MAX_HISTORY_POINTS` upstream rows, or a rollup with more
    than `MAX_HISTORY_BUCKETS` buckets, is a `usage_error`: a successful `summary` always
    covers the full requested window (#278).

    `rollup` controls the value shape (token cost): `raw` (default) returns
    every point up to `MAX_RAW_HISTORY_POINTS`; `hourly`/`daily` server-side
    downsample to per-bucket min/max/mean/count, so a trend question over a
    long window costs a handful of rows instead of hundreds. A `summary`
    block (first/last with their times, min/max/mean/delta/count) is always
    included so the most common "how has X changed?" question needs no
    client-side reduction.
    """
    if rollup not in ROLLUP_MODES:
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            "Unknown rollup.",
            field="rollup",
            reason=f"Use one of: {', '.join(ROLLUP_MODES)}.",
        )
    if ts_id is not None:
        timeseries.check_ts_id(ts_id, location=location, parameter=parameter)
    office = offices.require_known_office(office)
    require_window(begin, end)
    bucket_tz = _bucket_timezone(begin) if rollup != "raw" else None
    tsid, alternatives = timeseries.select_series(office, location, parameter, ts_id=ts_id)
    parts = publishers.parse_ts_id(tsid)
    asked_begin, asked_end = _whole_seconds(begin, end)
    series = timeseries.fetch_window(
        tsid,
        office=office,
        begin=asked_begin,
        end=asked_end,
        unit=unit,
        max_points=MAX_HISTORY_POINTS,
    )
    values = _points_in_window(series["values"], begin=begin, end=end)
    response: dict[str, Any] = {
        "ts_id": tsid,
        "ts_id_alternatives_count": alternatives or None,
        "office_id": office,
        "location": location,
        "parameter": parameter,
        "publisher": parts.version if parts else None,
        "unit": series.get("unit", unit),
        "begin": series["begin"],
        "end": series["end"],
        "rollup": rollup,
        "value_count": len(values),
        "malformed_count": sum(1 for v in values if v.get("malformed")) or None,
        "summary": _summarize(values),
        "truncated": False,
        "truncation_hint": None,
        "next_begin": None,
    }
    if rollup == "raw":
        response["values"], next_begin = _cap_raw_points(values, begin=begin, end=end)
        if next_begin is not None:
            response["truncated"] = True
            response["next_begin"] = next_begin
            response["truncation_hint"] = _raw_cap_truncation_hint(len(response["values"]))
    else:
        # Rolled-up: omit the raw points (the whole point is fewer rows) and
        # return the per-bucket aggregates instead.
        # Buckets align to begin's fixed UTC offset (#266).
        assert bucket_tz is not None
        response["values"] = []
        buckets = _bucketize(values, rollup, bucket_tz)
        if buckets is None:
            raise _too_many_buckets_error(rollup, begin, end)
        response["buckets"] = buckets
        response["bucket_offset"] = _format_offset(bucket_tz)
    return response


def require_rollup_offset(begin: datetime, rollup: str, *, begin_field: str = "begin") -> None:
    """Surface pre-check: reject a begin offset rollup buckets can't align to (#266)."""
    if rollup != "raw":
        _bucket_timezone(begin, field=begin_field)


def _bucket_timezone(begin: datetime, *, field: str = "begin") -> timezone:
    """The fixed UTC offset of `begin`, used to align rollup buckets (#266).

    Rejects an offset finer than a whole minute: RFC3339 cannot spell it, so
    the bucket timestamps and `bucket_offset` could not represent it exactly.
    """
    offset = begin.utcoffset() or timedelta(0)
    if offset % timedelta(minutes=1):
        raise CwmsToolsError.of(
            ErrorCode.INVALID_FIELD,
            f"begin offset {offset} is not a whole number of minutes.",
            field=field,
            value=begin.isoformat(),
            reason="Rollup buckets align to begin's UTC offset; use a ±HH:MM offset or Z.",
        )
    return timezone(offset)


def _format_offset(tz: timezone) -> str:
    """`Z` for UTC, else `±HH:MM`."""
    offset = tz.utcoffset(None)
    if not offset:
        return "Z"
    sign = "-" if offset < timedelta(0) else "+"
    minutes = abs(offset) // timedelta(minutes=1)
    return f"{sign}{minutes // 60:02d}:{minutes % 60:02d}"


def _rfc3339(dt: datetime) -> str:
    """RFC3339 in `dt`'s own offset, `Z` for UTC, to the second."""
    text = dt.isoformat(timespec="seconds")
    return text[:-6] + "Z" if text.endswith("+00:00") else text


def _cap_raw_points(
    values: list[dict[str, Any]], *, begin: datetime, end: datetime
) -> tuple[list[dict[str, Any]], str | None]:
    """Cap raw points to `MAX_RAW_HISTORY_POINTS`, oldest first: `(points, next_begin)`.

    Points sharing a timestamp are all kept and never split across pages (#279): the
    page ends before the first instant that does not fit whole, and `next_begin` is that
    instant, so following it returns every remaining value exactly once (null padding at
    a window edge may be trimmed upstream). `next_begin` is
    None when nothing was cut.

    The window end is inclusive but a window may not be empty, so `next_begin` must be
    before `end`: when only points at `end` remain, the last kept instant moves to the
    next page with them. Raises rather than return a page that cannot be continued.
    """
    if len(values) <= MAX_RAW_HISTORY_POINTS:
        return values, None
    ordered = sorted(values, key=_timestamp_sort_key)
    keys = [_timestamp_sort_key(point) for point in ordered]
    if keys[-1][0]:  # unparseable timestamps sort last and could never be paged to
        raise CwmsToolsError.of(
            ErrorCode.UPSTREAM_ERROR,
            "The window needs more than one page, but some of its points have no usable "
            "timestamp, so no continuation would reach them.",
            reason=f"Narrow the window to at most {MAX_RAW_HISTORY_POINTS:,} points.",
            endpoints_called=["/timeseries"],
        )
    cut = bisect_left(keys, keys[MAX_RAW_HISTORY_POINTS])
    if cut and keys[cut][1] >= end.timestamp():
        cut = bisect_left(keys, keys[cut - 1])
    if not cut:
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            f"More than {MAX_RAW_HISTORY_POINTS:,} points fall at or next to "
            f"{ordered[0]['timestamp']}, too many for one raw page, and a page never splits "
            "points that share a timestamp.",
            field="rollup",
            value="raw",
            reason="Use a rollup, which aggregates every point. Its begin offset must be whole "
            "minutes.",
            repair_intent=_daily_rollup_intent(begin, end),
            endpoints_called=["/timeseries"],
        )
    first_left = _parse_point_timestamp(ordered[cut])
    assert first_left is not None  # every timestamp parsed, checked above
    return ordered[:cut], first_left.isoformat().replace("+00:00", "Z")


def _whole_seconds(begin: datetime, end: datetime) -> tuple[datetime, datetime]:
    """The smallest whole-second window that covers `[begin, end]`.

    CDA drops the fraction of both bounds (measured 2026-12-24): a window beginning at
    03:00:00.5 returns the 03:00:00 point, and one ending at 04:00:00.5 stops at 04:00:00.
    """
    ceiling = end if not end.microsecond else end.replace(microsecond=0) + timedelta(seconds=1)
    return begin.replace(microsecond=0), ceiling


def _points_in_window(
    values: list[dict[str, Any]], *, begin: datetime, end: datetime
) -> list[dict[str, Any]]:
    """The points inside the exact, inclusive window; raises for any nobody asked for.

    `_whole_seconds` asks for up to a second too much at each end. Keeping those points
    would summarize data outside the window and repeat points after a fractional
    `next_begin`. A point beyond even that means the server ignored the bounds.
    """
    first, last = _whole_seconds(begin, end)
    kept = []
    for point in values:
        at = _parse_point_timestamp(point)
        if at is not None and not first <= at <= last:
            raise CwmsToolsError.of(
                ErrorCode.UPSTREAM_ERROR,
                "Upstream returned points from outside the requested window.",
                reason="Retry. If it fails again, the server does not honor the window bounds.",
                endpoints_called=["/timeseries"],
                temporary=True,
            )
        if at is None or begin <= at <= end:
            kept.append(point)
    return kept


def _daily_rollup_intent(begin: datetime, end: datetime) -> RepairIntent | None:
    """Retry with `rollup='daily'`, only when that request cannot be refused itself."""
    if (begin.utcoffset() or timedelta(0)) % timedelta(minutes=1):
        return None  # see `_bucket_timezone`
    if (end - begin).days + 2 > MAX_HISTORY_BUCKETS:
        return None
    return RepairIntent("aggregate_by_day", {"rollup": Rollup.DAILY.value})


def _too_many_buckets_error(rollup: str, begin: datetime, end: datetime) -> CwmsToolsError:
    intent = _daily_rollup_intent(begin, end) if rollup == Rollup.HOURLY.value else None
    return CwmsToolsError.of(
        ErrorCode.USAGE_ERROR,
        f"The window needs more than {MAX_HISTORY_BUCKETS:,} {rollup} buckets, the most one "
        "response returns.",
        field="rollup",
        value=rollup,
        reason=("Use rollup 'daily', or split" if intent else "Split")
        + " the window into shorter ones and read each.",
        repair_intent=intent,
        endpoints_called=["/timeseries"],
    )


_parse_point_timestamp = timeutil.parse_point_timestamp
_timestamp_sort_key = timeutil.timestamp_sort_key


def _raw_cap_truncation_hint(returned: int) -> str:
    """Build the `truncation_hint` for a raw-mode response the local cap trimmed."""
    return (
        f"returned the first {returned:,} raw points (cap {MAX_RAW_HISTORY_POINTS:,}); retry "
        "with `next_begin` as the new begin (MCP begin_iso, CLI --begin), this response's "
        "`ts_id`, and everything else unchanged to continue the same series, or set "
        "rollup='hourly'/'daily' for per-bucket aggregates of the full requested window "
        f"(at most {MAX_HISTORY_BUCKETS:,} buckets)."
    )


def _summarize(values: list[dict[str, Any]]) -> dict[str, Any] | None:
    """First/last/min/max/mean/delta/count over the non-null observations.

    `first_timestamp`/`last_timestamp` are the times of `first`/`last`, the span `delta`
    covers; in a sparse window that is shorter than the one requested (#298).
    `first`/`last` are by timestamp (earliest/latest), derived independently of
    the input ordering, by parsed instant (not string comparison, which
    misorders mixed-precision `...:00Z` vs `...:00.5Z`). Only observations with
    a numeric value AND a parseable timestamp are considered (consistent with
    `timeseries._latest_point`), so a malformed timestamp can't skew
    first/last. Points at an identical instant keep input order. Returns None
    when the window holds no such observations.
    """
    numeric = [v for v in values if isinstance(v.get("value"), (int, float))]
    ordered = timeutil.sort_chronologically(numeric)
    if not ordered:
        return None
    nums = [float(v["value"]) for v in ordered]
    return {
        "count": len(nums),
        "first": nums[0],
        "first_timestamp": ordered[0]["timestamp"],
        "last": nums[-1],
        "last_timestamp": ordered[-1]["timestamp"],
        "min": min(nums),
        "max": max(nums),
        "mean": sum(nums) / len(nums),
        "delta": nums[-1] - nums[0],
    }


def _bucketize(
    values: list[dict[str, Any]], rollup: str, tz: timezone = UTC
) -> list[dict[str, Any]] | None:
    """Group points into hour/day buckets in fixed offset `tz` with min/max/mean/count.

    Buckets are half-open intervals floored to the hour (`hourly`) or calendar
    day (`daily`) in `tz` — the request's begin offset (#266), not the series'
    local timezone, and fixed across DST. The bucket `timestamp` is the
    interval start, spelled in `tz`. Only numeric observations contribute;
    empty buckets are not emitted. Returns None as soon as more than
    `MAX_HISTORY_BUCKETS` are needed.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for point in values:
        value = point.get("value")
        ts = point.get("timestamp")
        if not isinstance(value, (int, float)) or not isinstance(ts, str):
            continue
        key = _bucket_key(ts, rollup, tz)
        if key is None:
            continue
        agg = buckets.get(key)
        fvalue = float(value)
        if agg is None:
            if len(buckets) >= MAX_HISTORY_BUCKETS:
                return None
            buckets[key] = {
                "timestamp": key,
                "min": fvalue,
                "max": fvalue,
                "_sum": fvalue,
                "count": 1,
            }
        else:
            agg["min"] = min(agg["min"], fvalue)
            agg["max"] = max(agg["max"], fvalue)
            agg["_sum"] += fvalue
            agg["count"] += 1
    out: list[dict[str, Any]] = []
    for key in sorted(buckets):
        agg = buckets[key]
        out.append(
            {
                "timestamp": agg["timestamp"],
                "min": agg["min"],
                "max": agg["max"],
                "mean": agg["_sum"] / agg["count"],
                "count": agg["count"],
            }
        )
    return out


def _bucket_key(timestamp: str, rollup: str, tz: timezone = UTC) -> str | None:
    """Floor an RFC3339 timestamp to its hour/day bucket start in `tz` (RFC3339).

    Returns None for an unparseable timestamp or an unexpected rollup (callers
    validate `rollup` ∈ {hourly, daily}; this stays defensive rather than
    silently treating an unknown mode as daily)."""
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(tz)
    except ValueError:
        return None
    if rollup == "hourly":
        floored = dt.replace(minute=0, second=0, microsecond=0)
    elif rollup == "daily":
        floored = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        return None
    return _rfc3339(floored)


@dataclass(frozen=True)
class LevelOutcome:
    """What happened to one applicable level during raw resolution (#221).

    `reason` is None when resolved, else one of `UNRESOLVED_REASONS`.
    """

    level_id: str
    reason: str | None = None
    #: For `fetch_failed`: the upstream envelope's `temporary` flag (a retry may help).
    temporary: bool | None = None
    #: For `unit_mismatch`: what the level reported, so the threshold is not lost.
    value: float | None = None
    unit: str | None = None

    @property
    def ok(self) -> bool:
        return self.reason is None


#: Why a level did not resolve: the value fetch raised upstream, the listing row lacked
#: its ids, the level carries no finite number (unsupported variety, e.g. timeseries
#: or virtual levels, or a non-numeric payload), or its unit is not known to be the
#: observation's.
REASON_FETCH_FAILED = "fetch_failed"
REASON_MALFORMED = "malformed_row"
REASON_NO_NUMERIC_VALUE = "no_numeric_value"
REASON_UNIT_MISMATCH = "unit_mismatch"
_UNIDENTIFIED = "<unidentified>"
UNRESOLVED_REASONS = (
    REASON_FETCH_FAILED,
    REASON_MALFORMED,
    REASON_NO_NUMERIC_VALUE,
    REASON_UNIT_MISMATCH,
)


@dataclass(frozen=True)
class RawThresholds:
    """Raw, observation-independent threshold resolution for one lookup key.

    This is the only thing single-flight shares between callers; classification is
    redone per caller against its own observation.
    """

    candidates: tuple[dict[str, Any], ...] = ()
    outcomes: tuple[LevelOutcome, ...] = ()
    listing_failed: bool = False
    #: When the listing failed: the upstream envelope's `temporary` flag.
    listing_temporary: bool | None = None


#: Distinct `(office, location, parameter, unit, at)` lookups allowed in flight at once.
#: Beyond this a new key waits, within its caller's status budget, for one to finish; if
#: none does it is not started (`busy`).
MAX_PENDING_LOOKUPS = 4


class _Flight:
    """One in-flight raw lookup shared by every caller with the same key."""

    __slots__ = ("done", "error", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: RawThresholds | None = None
        self.error: BaseException | None = None


_flights_lock = threading.Lock()
#: Notified, holding `_flights_lock`, whenever a flight starts or ends.
_flights_changed = threading.Condition(_flights_lock)
_flights: dict[tuple[str, str, str, str, datetime], _Flight] = {}


def pending_lookups() -> int:
    """Number of threshold lookups currently in flight (diagnostics and tests)."""
    with _flights_lock:
        return len(_flights)


def _start_flight(
    key: tuple[str, str, str, str, datetime], *, timeout: float = 0.0
) -> _Flight | None:
    """Join the flight for `key`, starting it if absent.

    At the cap, a new key waits up to `timeout` for a place, or for another caller to start
    the same key. None when neither happens.
    """
    with _flights_lock:
        late = False
        if key not in _flights and len(_flights) >= MAX_PENDING_LOOKUPS:
            give_up = time.monotonic() + timeout
            _flights_changed.wait_for(
                lambda: key in _flights or len(_flights) < MAX_PENDING_LOOKUPS, timeout
            )
            # Waking can take longer than the wait: start nothing the caller gave up on.
            late = time.monotonic() >= give_up
        flight = _flights.get(key)
        if flight is not None:
            return flight
        if late or len(_flights) >= MAX_PENDING_LOOKUPS:
            return None
        flight = _flights[key] = _Flight()
        _flights_changed.notify_all()  # a caller waiting with this same key can join now

    def _finish() -> None:
        # Signal and unregister in one critical section: no window where a new caller
        # sees neither the entry nor the result and starts a duplicate lookup.
        with _flights_lock:
            _flights.pop(key, None)
            flight.done.set()
            _flights_changed.notify_all()

    def _target() -> None:
        try:
            # Shared work gets its own transport deadline, not the first caller's.
            with deadline.scope():
                flight.result = _resolve_raw(
                    office=key[0], location=key[1], parameter=key[2], unit=key[3], at=key[4]
                )
        except Exception as exc:
            flight.error = exc
        finally:
            _finish()

    try:
        # A fresh empty context: never inherit the starting caller's deadline.
        thread = threading.Thread(
            target=contextvars.Context().run,
            args=(_target,),
            name=f"cwms-tools-thresholds-{key[0]}/{key[1]}/{key[2]}",
            daemon=True,
        )
        thread.start()
    except BaseException as exc:
        # Construction or start failed: joiners must not wait out their timeout.
        flight.error = exc
        _finish()
        raise
    return flight


#: `(thresholds_active, status_class, level_lookup_status, thresholds_unresolved,
#: level_lookup_temporary)`.
_Classified = tuple[list[dict[str, Any]], str, str, list[dict[str, Any]], bool | None]


def _resolve_thresholds_with_timeout(
    *,
    timeout: float,
    office: str,
    location: str,
    parameter: str,
    observation: float,
    unit: str,
    at: datetime,
) -> _Classified:
    """Classify `observation`, waiting at most `timeout` for the shared lookup.

    The raw threshold resolution (applicable levels and their values) is single-flight
    per exact `(office, location, parameter, unit, at)`: concurrent or repeated callers
    join one lookup instead of starting another. It runs on a daemon thread (so an
    abandoned lookup never blocks process exit), its upstream requests share the
    `CWMS_TOOLS_WORKERS` permit pool (`concurrency.upstream_slot`), and at most
    `MAX_PENDING_LOOKUPS` distinct keys run at once; a further key waits for a place within
    the same `timeout` and is `busy` if none comes free. The lookup runs under its
    own transport deadline, so it finishes or fails on its own after a caller gives up.
    Only a completely read listing (`levels.list_levels`; an incomplete one raises and is
    never cached) is cached, so a finished background lookup warms the listing,
    not per-level values.
    Each caller classifies against its own observation.

    Returns `(thresholds_active, status_class, level_lookup_status, thresholds_unresolved,
    level_lookup_temporary)`.
    `level_lookup_status` is one of: `computed` (every applicable level resolved),
    `partial` (some did not: class is forced to `unknown`), `timed_out`, `busy`, `unresolved`
    (levels apply but none is known to be in the observation's unit), `no_levels`
    (listing succeeded, nothing resolved, no upstream failure) or `lookup_failed`
    (listing failed or was incomplete, or nothing resolved and at least one read failed
    upstream; the
    fifth element is then the `temporary` flag).
    """
    left = deadline.remaining()
    if left is not None and left <= 0:
        return [], "unknown", "timed_out", [], None  # budget already spent: don't start the lookup
    # Each caller stops waiting at min(its status budget, its own overall deadline), time
    # spent waiting for a place included.
    if left is not None:
        timeout = min(timeout, left)
    give_up = time.monotonic() + timeout
    flight = _start_flight((office, location, parameter, unit, at), timeout=timeout)
    if flight is None:
        return [], "unknown", "busy", [], None
    if not flight.done.wait(max(give_up - time.monotonic(), 0.0)):
        return [], "unknown", "timed_out", [], None
    raw = flight.result
    if flight.error is not None:
        # An unexpected (non-upstream) error is a bug, not a failed lookup: surface it.
        raise flight.error
    if raw is None:  # pragma: no cover - done is set only after result or error
        raise RuntimeError("threshold lookup finished without a result")
    if raw.listing_failed:
        return [], "unknown", "lookup_failed", [], raw.listing_temporary
    return _classify_raw(raw, observation)


def _classify_raw(raw: RawThresholds, observation: float) -> _Classified:
    """Classify one caller's observation against shared raw results (#221)."""
    unresolved: list[dict[str, Any]] = []
    for o in raw.outcomes:
        if o.reason:
            entry: dict[str, Any] = {"level_id": o.level_id, "reason": o.reason}
            if o.reason == REASON_FETCH_FAILED:
                entry["temporary"] = bool(o.temporary)
            if o.value is not None:
                entry["value"] = o.value
            if o.unit is not None:
                entry["unit"] = o.unit
            unresolved.append(entry)
    status_class, thresholds = levels.classify(observation, list(raw.candidates))
    if not thresholds:
        if any(o.reason == REASON_FETCH_FAILED for o in raw.outcomes):
            # Nothing resolved and at least one level failed upstream: a retry may help.
            temps = [bool(o.temporary) for o in raw.outcomes if o.reason == REASON_FETCH_FAILED]
            return [], "unknown", "lookup_failed", unresolved, any(temps)
        if any(o.reason == REASON_UNIT_MISMATCH for o in raw.outcomes):
            return [], "unknown", "unresolved", unresolved, None
        # Nothing usable and nothing failed upstream: none defined, or none carries a
        # finite number. A retry cannot change that.
        return [], "unknown", "no_levels", unresolved, None
    if unresolved:
        # A reassuring class from incomplete data is worse than none: the unresolved
        # level may be the one that was crossed. Keep the resolved relations visible.
        return thresholds, "unknown", "partial", unresolved, None
    return thresholds, status_class, "computed", [], None


def _resolve_raw(
    *,
    office: str,
    location: str,
    parameter: str,
    unit: str,
    at: datetime,
) -> RawThresholds:
    """Find every level matching `<location>.<parameter>.*` and fetch its value at `at`.

    One applicable revision per level id is evaluated. Observation-independent.

    `unit` is the unit CDA reported for the observation, blank when it reported none. A
    level becomes a candidate only when its own reported unit is the same (#277). With no
    usable observation unit nothing can be compared, so no level is read.
    """
    try:
        listing = levels.list_levels(office, location=location, parameter=parameter)
        rows = levels.applicable_revisions(listing, at=at)
    except CwmsToolsError as exc:
        return RawThresholds(listing_failed=True, listing_temporary=exc.envelope.temporary)

    candidates: list[dict[str, Any]] = []
    # In-force rows with no level id never reach `rows`; report them, don't drop them.
    outcomes: list[LevelOutcome] = [
        LevelOutcome(_UNIDENTIFIED, REASON_MALFORMED)
        for _ in range(levels.unidentified_applicable_rows(listing, at=at))
    ]
    for row in rows:
        level_id = levels.level_id_of(row)
        specified = row.get("specified-level-id") or row.get("specifiedLevelId")
        if not isinstance(level_id, str) or not isinstance(specified, str):
            # Applicable but unidentifiable: still an unresolved threshold, not a skip.
            outcomes.append(
                LevelOutcome(str(level_id or specified or _UNIDENTIFIED), REASON_MALFORMED)
            )
            continue
        if units.physical_unit(unit) is None:
            outcomes.append(LevelOutcome(level_id, REASON_UNIT_MISMATCH))
            continue
        revision = _coerce_dt(row.get("level-date") or row.get("levelDate")) or at
        try:
            level_value = levels.fetch_level_value(
                level_id, office=office, effective_date=revision, at=at, unit=unit
            )
        except CwmsToolsError as exc:
            outcomes.append(
                LevelOutcome(level_id, REASON_FETCH_FAILED, temporary=exc.envelope.temporary)
            )
            continue
        value = finite_float(level_value.get("value"))
        if value is None:
            outcomes.append(LevelOutcome(level_id, REASON_NO_NUMERIC_VALUE))
            continue
        level_unit = level_value.get("unit")
        if not units.same_unit(level_unit, unit):
            outcomes.append(
                LevelOutcome(level_id, REASON_UNIT_MISMATCH, value=value, unit=level_unit)
            )
            continue
        outcomes.append(LevelOutcome(level_id))
        candidates.append(
            {
                "specified_level_id": specified,
                "level_id": level_id,
                "value": value,
                "unit": level_unit,
                "source_workaround": level_value.get("source_workaround"),
            }
        )
    return RawThresholds(candidates=tuple(candidates), outcomes=tuple(outcomes))


def _resolve_thresholds(
    *,
    office: str,
    location: str,
    parameter: str,
    observation: float,
    unit: str,
    at: datetime | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Resolve (unshared, synchronous) and classify; evaluated at `at` (default now).

    Partial resolution yields class `unknown` (see `_classify_raw`).
    """
    raw = _resolve_raw(
        office=office,
        location=location,
        parameter=parameter,
        unit=unit,
        at=at or datetime.now(tz=UTC),
    )
    annotated, status_class, *_rest = _classify_raw(raw, observation)
    return annotated, status_class


def _coerce_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            return datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
    return None


__all__ = [
    "get_history",
    "get_profile",
    "get_value",
    "parse_rfc3339",
    "require_rollup_offset",
    "require_window",
]
