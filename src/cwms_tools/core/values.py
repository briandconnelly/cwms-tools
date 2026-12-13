"""Task-completing logic for `cwms_get_value` and `cwms_get_history`.

These tools combine timeseries reads with the applicable-threshold lookup so
the most common §9 task ("what's the current value of X at place Y?")
resolves in one tool call rather than four.
"""

from __future__ import annotations

import contextvars
import re
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

from cwms_tools.core import catalog, deadline, depth, levels, offices, publishers, timeseries
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.core.models import Rollup

#: Allowed `rollup` modes for `get_history`, derived from the `Rollup` enum so
#: the enum stays the single source of truth (no drift). `raw` returns every
#: point; `hourly`/`daily` return per-bucket min/max/mean/count instead.
ROLLUP_MODES: tuple[str, ...] = tuple(r.value for r in Rollup)

#: Hard cap on raw points returned in `values` under `rollup='raw'` (the
#: default). The upstream 300 000-point page cap (`core.timeseries`) only
#: bounds upstream fetch size, not response size — a naive default call over
#: a long window on a 15-minute series can still return tens of thousands of
#: rows, a context bomb for the caller (#66). `value_count` still reports the
#: true (uncapped) count fetched; only the `values` array is capped.
MAX_RAW_HISTORY_POINTS = 5_000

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
    window: timedelta = timedelta(hours=24),
    unit: str = "EN",
    classify_against_levels: bool = False,
    status_budget_seconds: float | None = None,
) -> dict[str, Any]:
    """Latest value for one (office, location, parameter).

    Threshold classification against CWMS Location Levels is OFF by default.
    The `/levels` endpoint is slow on big offices (the 8 s budget was
    exceeded on every cold-cache call in evaluation; NWDM exceeds 60 s), so
    the value-only path is the fast default. Set
    `classify_against_levels=True` to opt into the slower classified path.

    Response always carries `level_lookup_status` so the caller can
    distinguish "skipped on purpose" from "attempted but unavailable":

    - `"skipped"`: classification was not requested.
    - `"computed"`: thresholds were resolved and applied.
    - `"timed_out"`: the upstream level lookup exceeded the budget; the
      in-flight HTTP continues so the next invocation should warm-hit.
    - `"unavailable"`: the lookup returned but no thresholds matched
      (could be "no levels defined" or a transient upstream failure).

    Thresholds are the level revisions in force at the observation
    timestamp and are evaluated there (seasonal levels at that instant);
    `status_class` semantics follow `StatusClass`. With no usable levels
    the class is `unknown`.

    `status_budget_seconds` (default 8 s) caps how long the threshold
    lookup may run when classification is requested.
    """
    office = offices.require_known_office(office)
    tsid = timeseries.require_canonical_ts_id(office, location, parameter)
    parts = publishers.parse_ts_id(tsid)
    series = timeseries.fetch_latest(tsid, office=office, window=window, unit=unit)
    latest = series.get("latest") or {}
    observation = latest.get("value") if isinstance(latest, dict) else None
    timestamp = latest.get("timestamp") if isinstance(latest, dict) else None

    observed_at = _coerce_dt(timestamp) or datetime.now(tz=UTC)
    thresholds_active: list[dict[str, Any]] = []
    status_class = "unknown"
    level_lookup_status = "skipped"
    if classify_against_levels and observation is not None:
        budget = (
            status_budget_seconds if status_budget_seconds is not None else _STATUS_BUDGET_SECONDS
        )
        thresholds_active, status_class, level_lookup_status = _resolve_thresholds_with_timeout(
            timeout=budget,
            office=office,
            location=location,
            parameter=parameter,
            observation=observation,
            unit=series.get("unit", unit),
            at=observed_at,
        )

    return {
        "ts_id": tsid,
        "office_id": office,
        "location": location,
        "parameter": parameter,
        "publisher": parts.version if parts else None,
        "value": observation,
        "unit": series.get("unit", unit),
        "timestamp": timestamp,
        "status_class": status_class,
        "thresholds_active": thresholds_active,
        "level_lookup_status": level_lookup_status,
        "truncated": series.get("truncated", False),
        "truncation_hint": series.get("truncation_hint"),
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
    if window <= timedelta(0):
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            "window_hours must be a positive number of hours.",
            field="window_hours",
            value=int(window.total_seconds() // 3600),
            reason="Pass a positive look-back window, e.g. window_hours=24.",
        )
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

    profile = [
        _profile_entry(office, loc, parameter, parsed, window=window, unit=unit)
        for loc, parsed in children
    ]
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
    return response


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
    """One profile row: depth metadata plus the sensor's latest observation.

    A per-sensor failure degrades to `value: null` with an `error` code rather
    than failing the whole profile, so one dead sensor doesn't sink the read.
    """
    entry: dict[str, Any] = {"name": location, "depth": parsed_depth}
    try:
        point = get_value(
            office, location, parameter, window=window, unit=unit, classify_against_levels=False
        )
    except CwmsToolsError as err:
        entry.update(value=None, timestamp=None, error=err.envelope.code.value)
        # Internal: read by `get_profile` for its partial reason, then removed.
        entry["_temporary"] = err.envelope.temporary
        return entry
    entry.update(
        value=point.get("value"),
        unit=point.get("unit", unit),
        timestamp=point.get("timestamp"),
        publisher=point.get("publisher"),
        ts_id=point.get("ts_id"),
    )
    return entry


_TZ_HINT = "RFC3339 with timezone; append Z for UTC, e.g. 2026-10-05T00:00:00Z"


_DATE_ONLY = re.compile(r"\d{4}-\d{2}-\d{2}")


def parse_rfc3339(value: str, *, field: str) -> datetime:
    """Parse a surface timestamp argument; reject garbage and timezone-less input (#167)."""
    text = value.strip()
    if text[-1:] in ("z", "Z"):  # RFC3339 s5.6 allows lowercase t/z
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text.replace("t", "T", 1))
    except ValueError as exc:
        raise CwmsToolsError.of(
            ErrorCode.INVALID_FIELD,
            f"Could not parse {field} as RFC3339: {exc}",
            field=field,
            value=value,
            reason=_TZ_HINT,
        ) from exc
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
    unit: str = "EN",
    rollup: str = "raw",
) -> dict[str, Any]:
    """Windowed history for one (office, location, parameter).

    `rollup` controls the value shape (token cost): `raw` (default) returns
    every point up to `MAX_RAW_HISTORY_POINTS`; `hourly`/`daily` server-side
    downsample to per-bucket min/max/mean/count, so a trend question over a
    long window costs a handful of rows instead of hundreds. A `summary`
    block (first/last/min/max/mean/delta/count over the window) is always
    included so the most common "how has X changed?" question needs no
    client-side reduction.
    """
    if rollup not in ROLLUP_MODES:
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            f"Unknown rollup {rollup!r}.",
            field="rollup",
            value=rollup,
            reason=f"Use one of: {', '.join(ROLLUP_MODES)}.",
        )
    office = offices.require_known_office(office)
    require_window(begin, end)
    tsid = timeseries.require_canonical_ts_id(office, location, parameter)
    parts = publishers.parse_ts_id(tsid)
    series = timeseries.fetch_window(tsid, office=office, begin=begin, end=end, unit=unit)
    values = series["values"]
    response: dict[str, Any] = {
        "ts_id": tsid,
        "office_id": office,
        "location": location,
        "parameter": parameter,
        "publisher": parts.version if parts else None,
        "unit": series.get("unit", unit),
        "begin": series["begin"],
        "end": series["end"],
        "rollup": rollup,
        "value_count": len(values),
        "summary": _summarize(values),
        "truncated": series.get("truncated", False),
        "truncation_hint": series.get("truncation_hint"),
        "next_begin": series.get("next_begin"),
    }
    if rollup == "raw":
        upstream_truncated = series.get("truncated", False)
        capped, cap_truncated, cap_next_begin = _cap_raw_points(values)
        response["values"] = capped
        if cap_truncated:
            # The local response cap is always tighter than the upstream
            # page cap (MAX_RAW_HISTORY_POINTS << 300 000), so it takes
            # precedence over series["truncated"]/next_begin when it fires:
            # the caller needs to resume right after the last point actually
            # returned, not after whatever the upstream fetch covered.
            response["truncated"] = True
            response["next_begin"] = cap_next_begin
            response["truncation_hint"] = _raw_cap_truncation_hint(
                upstream_truncated=upstream_truncated, next_begin=cap_next_begin
            )
    else:
        # Rolled-up: omit the raw points (the whole point is fewer rows) and
        # return the per-bucket aggregates instead.
        response["values"] = []
        response["buckets"] = _bucketize(values, rollup)
    return response


def _cap_raw_points(
    values: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], bool, str | None]:
    """Cap raw points to `MAX_RAW_HISTORY_POINTS`, oldest-first.

    Points are sorted by timestamp before capping — the upstream fetch is
    normally already chronological, but sorting defensively guarantees the
    kept prefix really is the earliest N points, so `next_begin` (derived
    from the last *kept* point) can't skip an out-of-order point that would
    otherwise have sorted past the naive slice boundary. Points with a
    missing/unparseable timestamp sort last (can't be ordered), so they
    don't displace genuinely-earliest data ahead of the cap.

    Returns `(points, was_capped, next_begin)`. `next_begin` is one
    millisecond after the last *returned* point's timestamp (mirroring
    `core.timeseries._next_begin`'s seam-avoidance), so a follow-up call
    with `begin_iso=next_begin` has no duplicate or skipped point. It is
    `None` only when every kept point lacks a parseable timestamp.
    """
    if len(values) <= MAX_RAW_HISTORY_POINTS:
        return values, False, None
    ordered = sorted(values, key=_timestamp_sort_key)
    capped = ordered[:MAX_RAW_HISTORY_POINTS]
    return capped, True, _next_begin_from_points(capped)


def _parse_point_timestamp(point: dict[str, Any]) -> datetime | None:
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


def _timestamp_sort_key(point: dict[str, Any]) -> tuple[int, float]:
    """Sort key for `_cap_raw_points`: parseable timestamps sort first, in true
    chronological order (by parsed epoch — a lexicographic string compare would
    misorder mixed fractional-second precision like `…:00Z` vs `…:00.5Z`, or
    mixed zone offsets); missing or unparseable timestamps sort last."""
    parsed = _parse_point_timestamp(point)
    return (1, 0.0) if parsed is None else (0, parsed.timestamp())


def _next_begin_from_points(points: list[dict[str, Any]]) -> str | None:
    for point in reversed(points):
        parsed = _parse_point_timestamp(point)
        if parsed is None:
            continue
        return (parsed + timedelta(milliseconds=1)).isoformat().replace("+00:00", "Z")
    return None


def _raw_cap_truncation_hint(*, upstream_truncated: bool, next_begin: str | None) -> str:
    """Build the `truncation_hint` for a raw-mode response the local cap trimmed.

    Three cases: the upstream fetch was also clipped (rollup can't recover
    full-window coverage — see `get_history`'s docstring); a continuation
    timestamp is available (the common case); or, only when every kept point
    lacked a parseable timestamp, no continuation timestamp exists at all.
    """
    if upstream_truncated:
        # The upstream fetch itself was clipped at its page cap before
        # reaching the requested window end, so `summary` (and any
        # `rollup='hourly'/'daily'` retry) can only ever cover that fetched
        # prefix, not the full requested window — don't claim otherwise.
        base = (
            f"response capped at {MAX_RAW_HISTORY_POINTS} raw points, and the "
            "upstream fetch itself hit its page cap before reaching the "
            "requested window end — `summary` reflects only the fetched "
            "prefix, not the full requested window."
        )
        continuation = (
            "Retry with begin_iso=<next_begin> and repeat until `truncated` "
            "is false to cover the rest."
            if next_begin is not None
            else "No continuation timestamp could be derived; narrow the window and re-request."
        )
        return f"{base} {continuation}"
    if next_begin is not None:
        return (
            f"response capped at {MAX_RAW_HISTORY_POINTS} raw points; retry "
            "with begin_iso=<next_begin> to continue, or set "
            "rollup='hourly'/'daily' for a compact per-bucket summary of the "
            "full requested window in one call."
        )
    return (
        f"response capped at {MAX_RAW_HISTORY_POINTS} raw points but no "
        "continuation timestamp could be derived; narrow the window and "
        "re-request, or set rollup='hourly'/'daily' for a compact per-bucket "
        "summary of the full requested window in one call."
    )


def _summarize(values: list[dict[str, Any]]) -> dict[str, Any] | None:
    """First/last/min/max/mean/delta/count over the non-null observations.

    `first`/`last` are by timestamp (earliest/latest), derived independently of
    the input ordering — RFC3339 UTC timestamps sort lexicographically, so an
    out-of-order or unsorted window still yields correct first/last/delta. Only
    observations that have both a numeric value AND a string timestamp are
    considered (consistent with `timeseries._latest_point`), so a value with no
    timestamp can't skew first/last. Timestamps are not re-parsed here — the
    upstream emits RFC3339 UTC strings that sort correctly as-is. Returns None
    when the window holds no such observations.
    """
    numeric = [
        v
        for v in values
        if isinstance(v.get("value"), (int, float)) and isinstance(v.get("timestamp"), str)
    ]
    if not numeric:
        return None
    ordered = sorted(numeric, key=lambda v: v["timestamp"])
    nums = [float(v["value"]) for v in ordered]
    return {
        "count": len(nums),
        "first": nums[0],
        "last": nums[-1],
        "min": min(nums),
        "max": max(nums),
        "mean": sum(nums) / len(nums),
        "delta": nums[-1] - nums[0],
    }


def _bucketize(values: list[dict[str, Any]], rollup: str) -> list[dict[str, Any]]:
    """Group points into UTC hour/day buckets with min/max/mean/count.

    Buckets are half-open intervals floored to the UTC hour (`hourly`) or UTC
    calendar day (`daily`); the bucket `timestamp` is the interval start. Only
    numeric observations contribute; empty buckets are not emitted. Bucketing
    on UTC keeps the boundaries deterministic and independent of the series'
    local timezone.
    """
    buckets: dict[str, dict[str, Any]] = {}
    for point in values:
        value = point.get("value")
        ts = point.get("timestamp")
        if not isinstance(value, (int, float)) or not isinstance(ts, str):
            continue
        key = _bucket_key(ts, rollup)
        if key is None:
            continue
        agg = buckets.get(key)
        fvalue = float(value)
        if agg is None:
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


def _bucket_key(timestamp: str, rollup: str) -> str | None:
    """Floor an RFC3339 UTC timestamp to its hour/day bucket start (RFC3339).

    Returns None for an unparseable timestamp or an unexpected rollup (callers
    validate `rollup` ∈ {hourly, daily}; this stays defensive rather than
    silently treating an unknown mode as daily)."""
    try:
        dt = datetime.fromisoformat(timestamp.replace("Z", "+00:00")).astimezone(UTC)
    except ValueError:
        return None
    if rollup == "hourly":
        floored = dt.replace(minute=0, second=0, microsecond=0)
    elif rollup == "daily":
        floored = dt.replace(hour=0, minute=0, second=0, microsecond=0)
    else:
        return None
    return floored.strftime("%Y-%m-%dT%H:%M:%SZ")


def _resolve_thresholds_with_timeout(
    *,
    timeout: float,
    office: str,
    location: str,
    parameter: str,
    observation: float,
    unit: str,
    at: datetime,
) -> tuple[list[dict[str, Any]], str, str]:
    """Run the threshold lookup with a wall-clock budget.

    Uses a daemon thread (not the bounded executor) so the in-flight
    HTTP request doesn't block process exit when the caller hits
    timeout. The work continues until the upstream returns or the
    process dies; if it returns in time it writes the response to
    cache, which makes the next invocation fast.

    Returns `(thresholds_active, status_class, level_lookup_status)`.
    `level_lookup_status` is one of: `computed`, `timed_out`,
    `unavailable` (lookup completed but found no thresholds).
    """
    left = deadline.remaining()
    if left is not None and left <= 0:
        return [], "unknown", "timed_out"  # budget already spent: don't start the lookup
    box: dict[str, Any] = {"result": None, "error": None}
    done = threading.Event()

    def _target() -> None:
        try:
            box["result"] = _resolve_thresholds(
                office=office,
                location=location,
                parameter=parameter,
                observation=observation,
                unit=unit,
                at=at,
            )
        except Exception as exc:
            box["error"] = exc
        finally:
            done.set()

    # Carry the caller's per-call deadline into the daemon thread (#220); bounding
    # the number of such threads is tracked separately (#238).
    thread = threading.Thread(
        target=contextvars.copy_context().run,
        args=(_target,),
        name=f"cwms-tools-thresholds-{office}/{location}/{parameter}",
        daemon=True,
    )
    thread.start()
    # Never wait past the overall per-call deadline (#220).
    left = deadline.remaining()
    if left is not None:
        timeout = min(timeout, max(left, 0.0))
    if not done.wait(timeout):
        return [], "unknown", "timed_out"
    if box["error"] is not None or box["result"] is None:
        return [], "unknown", "unavailable"
    thresholds, status = box["result"]
    if not thresholds and status == "unknown":
        # `_resolve_thresholds` returns ([], "unknown") when the upstream
        # lookup fails, when no levels are defined, and when none yielded a
        # usable value. Report `unavailable` and let the caller decide
        # whether to retry.
        return thresholds, status, "unavailable"
    return thresholds, status, "computed"


def _resolve_thresholds(
    *,
    office: str,
    location: str,
    parameter: str,
    observation: float,
    unit: str,
    at: datetime | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Find every level matching `<location>.<parameter>.*` and classify.

    One applicable revision per level id is evaluated at `at` (default now).
    """
    at = at or datetime.now(tz=UTC)
    try:
        rows = levels.applicable_revisions(
            levels.list_levels(office, location=location, parameter=parameter), at=at
        )
    except CwmsToolsError:
        return [], "unknown"

    candidates: list[dict[str, Any]] = []
    for row in rows:
        level_id = levels.level_id_of(row)
        specified = row.get("specified-level-id") or row.get("specifiedLevelId")
        if not isinstance(level_id, str) or not isinstance(specified, str):
            continue
        revision = _coerce_dt(row.get("level-date") or row.get("levelDate")) or at
        try:
            level_value = levels.fetch_level_value(
                level_id, office=office, effective_date=revision, at=at, unit=unit
            )
        except CwmsToolsError:
            continue
        value = level_value.get("value")
        if not isinstance(value, (int, float)):
            continue
        candidates.append(
            {
                "specified_level_id": specified,
                "level_id": level_id,
                "value": float(value),
                "unit": level_value.get("unit", unit),
                "source_workaround": level_value.get("source_workaround"),
            }
        )

    status_class, annotated = levels.classify(observation, candidates)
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


__all__ = ["get_history", "get_profile", "get_value", "parse_rfc3339", "require_window"]
