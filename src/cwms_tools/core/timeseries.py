"""Windowed timeseries fetch with canonical-publisher selection.

Wraps `cwms.timeseries.timeseries.get_timeseries` with `multithread=False`
(we own concurrency at the tool layer — see `core/concurrency.py`). It follows
every `/timeseries` page, so a read is either complete or raises; there is no
upstream row cap to detect (checked live: 342 452 points over two pages).

A read with a row budget (`max_points`, #278) goes through `cwms.api.get` instead,
because the wrapper would download every page before we could count them.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

import cwms.api as cwms_api
import cwms.timeseries.timeseries as ts_api

from cwms_tools.core import catalog, depth, publishers, timeutil
from cwms_tools.core.errors import CwmsToolsError, ErrorCode, RepairHint, RepairIntent
from cwms_tools.core.numeric import finite_float
from cwms_tools.core.units import physical_unit
from cwms_tools.core.upstream import require_collection, upstream_call


def fetch_window(
    ts_id: str,
    *,
    office: str,
    begin: datetime,
    end: datetime,
    unit: str = "EN",
    max_points: int | None = None,
) -> dict[str, Any]:
    """Fetch a windowed timeseries via cwms-python.

    Forces `multithread=False` (the bounded executor at the tool layer owns
    concurrency). With `max_points`, a window holding more rows is refused with
    `usage_error` after at most one page of that size, before any row is normalized.
    """
    if max_points is not None:
        data: Any = _fetch_one_page(
            ts_id, office=office, begin=begin, end=end, unit=unit, max_points=max_points
        )
    else:
        with upstream_call("/timeseries", operation="timeseries fetch", page_selector="values"):
            data = ts_api.get_timeseries(
                ts_id=ts_id,
                office_id=office,
                begin=begin,
                end=end,
                unit=unit,
                multithread=False,
            )
    # A real empty window still carries `values: []`; `{}` is an empty body (#152).
    payload = require_collection(
        data.json if hasattr(data, "json") else data,
        keys=("values",),
        endpoint="/timeseries",
        operation="timeseries fetch",
        field="ts_id",
        value=ts_id,
    )
    total, rows = _row_total(ts_id, payload), len(payload["values"])
    if total > rows:  # never report an incomplete window as empty
        raise _incomplete_window_error(ts_id, f"it holds {rows} of {total} rows")
    return {
        "ts_id": ts_id,
        "office_id": office,
        "unit": payload.get("units") or payload.get("unit") or unit,
        # The unit CDA reported, or None. `unit` above falls back to the requested one
        # for display, which must never be compared against a threshold (#277).
        "measured_unit": physical_unit(payload.get("units") or payload.get("unit")),
        "begin": begin.isoformat(),
        "end": end.isoformat(),
        "values": _values_from_payload(payload),
        "raw": payload,
    }


def _fetch_one_page(
    ts_id: str, *, office: str, begin: datetime, end: datetime, unit: str, max_points: int
) -> dict[str, Any]:
    """The whole window in one `/timeseries` page of at most `max_points` rows (#278).

    CDA reports the window's row count as `total` on every page, so an oversized window
    is known from the first one. The result is complete or this raises: `usage_error`
    when the window is too large, `upstream_error` when the page does not add up to its
    own `total`. A mirror that reports no `total` is trusted when it offers no next page.
    """
    params: dict[str, Any] = {
        "office": office,
        "name": ts_id,
        "unit": unit,
        "begin": begin.isoformat(),
        "end": end.isoformat(),
        "page-size": max_points,
        "trim": True,  # as cwms-python: drop null padding outside the series' extent
    }
    with upstream_call("/timeseries", operation="timeseries fetch"):
        payload = cwms_api.get("timeseries", params, api_version=2)
    payload = require_collection(
        payload,
        keys=("values",),
        endpoint="/timeseries",
        operation="timeseries fetch",
        field="ts_id",
        value=ts_id,
    )
    rows = len(payload["values"])
    # The transfer itself is bounded only as far as the server honors `page-size`; the
    # checks below bound what is normalized and aggregated.
    total = _row_total(ts_id, payload)
    more = payload.get("next-page") is not None
    if max(total, rows) > max_points:
        raise _too_many_points_error(begin, end, total=max(total, rows), max_points=max_points)
    if more or total != rows:
        of = f"{total}" if "total" in payload else "an unreported number of"
        raise _incomplete_window_error(ts_id, f"it holds {rows} of {of} rows")
    return payload


def _row_total(ts_id: str, payload: dict[str, Any]) -> int:
    """The window's row count as CDA reports it, or the rows held when a mirror omits it.

    A malformed one could hold any upstream text, so the error does not quote it.
    """
    total = payload.get("total", len(payload["values"]))
    if type(total) is not int or total < 0:
        raise _incomplete_window_error(ts_id, "its row total is malformed")
    return total


def _incomplete_window_error(ts_id: str, why: str) -> CwmsToolsError:
    return CwmsToolsError.of(
        ErrorCode.UPSTREAM_ERROR,
        f"timeseries fetch: the upstream page for /timeseries is unusable: {why}.",
        field="ts_id",
        value=ts_id,
        reason="Retry. If it fails again, the server may cap its pages: use a shorter window.",
        endpoints_called=["/timeseries"],
        temporary=True,
    )


def _too_many_points_error(
    begin: datetime, end: datetime, *, total: int, max_points: int
) -> CwmsToolsError:
    days = (end - begin) * (max_points / total) / timedelta(days=1)
    reason = (
        "Nothing was summarized. Split the window into shorter ones and read each; a rollup "
        "does not help, because it reads the same points. At this window's average density, "
        f"about {days:.3g} days fit in one read."
    )
    return CwmsToolsError.of(
        ErrorCode.USAGE_ERROR,
        f"The window holds {total:,} points; one history read covers at most {max_points:,}.",
        reason=reason,
        endpoints_called=["/timeseries"],
    )


def fetch_latest(
    ts_id: str,
    *,
    office: str,
    window: timedelta = timedelta(hours=24),
    unit: str = "EN",
) -> dict[str, Any]:
    """Fetch the most recent sample in the last `window`.

    `latest` is the highest-timestamp row that is not null, or None if the window holds
    none. When that row's value is malformed (#280) this raises `upstream_error`: an
    older reading must not be passed off as the current one.
    """
    end = datetime.now(tz=UTC)
    series = fetch_window(ts_id, office=office, begin=end - window, end=end, unit=unit)
    latest = _latest_point(series["values"])
    if latest is not None and latest.get("malformed"):
        raise CwmsToolsError.of(
            ErrorCode.UPSTREAM_ERROR,
            f"The latest value of {ts_id} (at {latest['timestamp']}) is not a finite number.",
            field="ts_id",
            value=ts_id,
            reason=(
                "The upstream sample is malformed, so there is no usable current value. "
                "A history read of this location and parameter still returns the valid "
                "samples before it."
            ),
            endpoints_called=["/timeseries"],
        )
    return {**series, "latest": latest}


class SelectedSeries(NamedTuple):
    """The series a value or history read uses (#295)."""

    ts_id: str
    #: Other published series for the same location and parameter that automatic
    #: selection passed over; 0 when the caller named the series.
    alternatives: int = 0


def check_ts_id(ts_id: str, *, location: str, parameter: str) -> None:
    """Refuse a `ts_id` that cannot belong to `location` and `parameter` (#295).

    Local, so the surfaces run it before any upstream call. Malformed text is not
    echoed (#285).
    """
    parts = publishers.parse_ts_id(ts_id)
    if parts is None:
        raise CwmsToolsError.of(
            ErrorCode.INVALID_FIELD,
            "ts_id is not a six-segment timeseries id.",
            field="ts_id",
            reason=(
                "Expected Location.Parameter.Type.Interval.Duration.Version, e.g. "
                "FTPK.Elev.Inst.1Hour.0.Best-MRBWM. Omit ts_id to select a series "
                "automatically."
            ),
        )
    for argument, given, segment in (
        ("name", location, parts.location),
        ("parameter", parameter, parts.parameter),
    ):
        if segment != given:
            raise CwmsToolsError.of(
                ErrorCode.INVALID_FIELD,
                f"ts_id is for {argument} {segment!r}, not {given!r}.",
                field="ts_id",
                value=ts_id,
                reason=(
                    f"Pass the {argument} the ts_id names, or omit ts_id to select a series "
                    "automatically. Nothing was read."
                ),
            )


#: Most ts_ids listed in the error for an unpublished one.
_MAX_LISTED_TS_IDS = 10


def _ts_id_not_found(
    office: str, location: str, ts_id: str, published: list[str]
) -> CwmsToolsError:
    listed = ", ".join(published[:_MAX_LISTED_TS_IDS])
    more = len(published) - _MAX_LISTED_TS_IDS
    return CwmsToolsError.of(
        ErrorCode.NOT_FOUND,
        f"{office}/{location} does not publish this ts_id.",
        field="ts_id",
        value=ts_id,
        reason=(
            f"Published for this parameter: {listed}"
            + (f" and {more} more" if more > 0 else "")
            + ". No other series was substituted. Pass one of these, or omit ts_id."
        ),
        repair=RepairHint(
            next_step="list_published_series",
            tool="cwms_describe_place",
            arguments={"office": office, "name": location},
        ),
        endpoints_called=["/catalog/TIMESERIES"],
    )


def select_series(
    office: str,
    location: str,
    parameter: str,
    *,
    ts_id: str | None = None,
    use_cache: bool = True,
    sibling_repair: bool = True,
) -> SelectedSeries:
    """The series to read for `(office, location, parameter)`, or a self-repairing error.

    With `ts_id`, exactly that series or an error, never another one (#295). Otherwise
    the canonical (highest-ranked) one, with the number of candidates passed over.

    One catalog fetch (a second when `ts_id` is missing from a cached one), three failure
    branches (#96/#163):
    A. the location publishes other parameters -> `not_found` naming them, with
       a same-tool intent on the closest published code;
    B/C. the location has no timeseries -> first confirm the catalog row exists
       (else `not_found{field:name}` with a spelling suggestion), then
       `ghost_location` pointing at data-bearing co-located siblings (B) or,
       when none exist, at `cwms_search_places` (C).

    The failure path reads each catalog once: the locations catalog fetched for
    the existence check feeds the suggestion and the single office-wide
    enrichment, which both sibling filters (with and without `parameter`) share.

    `sibling_repair=False` is for callers that keep only the error code (the profile's
    per-sensor rows): a ghost location then raises `ghost_location` without the
    office-wide enrichment that builds the sibling repair (no repair, generic text).
    """
    may_be_stale = (
        ts_id is not None and use_cache and catalog.location_ts_ids_cached(office, location)
    )
    ts_ids = catalog.ts_ids_for_location(office, location, use_cache=use_cache)
    if may_be_stale and ts_id not in ts_ids:
        # The catalog is cached for hours, so a series published since then is missing
        # from it. Read it again before saying the id is not published.
        ts_ids = catalog.ts_ids_for_location(office, location, use_cache=False)
    tsid = publishers.pick_canonical(ts_ids, parameter=parameter)
    if tsid is not None:
        published = sorted(
            {t for t in ts_ids if (p := publishers.parse_ts_id(t)) and p.parameter == parameter}
        )
        if ts_id is None:
            return SelectedSeries(tsid, len(published) - 1)
        if ts_id in published:
            return SelectedSeries(ts_id)
        raise _ts_id_not_found(office, location, ts_id, published)
    if ts_ids:
        raise _parameter_not_found(office, location, parameter, ts_ids)
    loc_payload = catalog.get_locations_catalog(office, use_cache=use_cache)
    if catalog.location_catalog_row(office, location, payload=loc_payload) is None:
        raise catalog.location_not_found_error(
            office, location, payload=loc_payload, endpoints_called=["/catalog/TIMESERIES"]
        )
    by_name = (
        catalog.enriched_by_name(office, use_cache=use_cache, loc_payload=loc_payload)
        if sibling_repair
        else {}
    )
    raise _ghost_location_error(office, location, parameter, by_name)


def _closest_parameter(parameter: str, published: list[str]) -> str | None:
    """Case-insensitive exact match first (`elev` -> `Elev`), then difflib."""
    close = publishers.similar_parameters(parameter, published, n=1)
    return close[0] if close else None


def _parameter_not_found(
    office: str, location: str, parameter: str, ts_ids: list[str]
) -> CwmsToolsError:
    published = sorted(publishers.parameter_counts(ts_ids))
    match = _closest_parameter(parameter, published)
    reason = f"This location publishes: {', '.join(published)}. Retry with one of these."
    if match is not None:
        reason += f" Did you mean {match!r}?"
    return CwmsToolsError.of(
        ErrorCode.NOT_FOUND,
        f"No published ts_id at {office}/{location} for parameter {parameter!r}.",
        field="parameter",
        value=parameter,
        reason=reason,
        repair=RepairHint(
            next_step="list_available_parameters",
            tool="cwms_list_parameters",
            arguments={"office": office, "name": location},
        ),
        repair_intent=(
            RepairIntent("use_published_parameter", {"parameter": match}) if match else None
        ),
        endpoints_called=["/catalog/TIMESERIES"],
    )


_GHOST_TRAIL = ["/catalog/TIMESERIES", "/catalog/LOCATIONS"]


def _ghost_location_error(
    office: str, location: str, parameter: str, by_name: dict[str, dict[str, Any]]
) -> CwmsToolsError:
    with_param = catalog.siblings_with_data(by_name, location, parameter)
    any_data = with_param or catalog.siblings_with_data(by_name, location)
    if not any_data:  # Case C: the genuine dead end
        return CwmsToolsError.of(
            ErrorCode.GHOST_LOCATION,
            f"{office}/{location} publishes no timeseries (ghost record), and no "
            "co-located record does either.",
            field="name",
            value=location,
            reason=(
                "The catalog row exists but carries no data, and nothing within "
                "~100 m publishes. Search for the place by name to find the "
                "data-bearing record."
            ),
            repair=RepairHint(
                next_step="search_for_data_bearing_place",
                tool="cwms_search_places",
                arguments={"query": location, "office": office},
            ),
            endpoints_called=list(_GHOST_TRAIL),
        )
    # Case B: siblings carry the data. Prefer the shallowest depth child of THIS
    # string (so the intent is a child of the requested name, not a neighbour);
    # else a single flat sibling; several flat candidates -> no same-tool intent,
    # the search repair lists them all with data_at.
    prefix = f"{location}-D"
    depth_children = sorted(
        (s for s in with_param if s.startswith(prefix) and depth.parse_depth(s) is not None),
        key=depth.depth_sort_key,
    )
    intent: RepairIntent | None = None
    if depth_children:
        intent = RepairIntent(
            "read_data_bearing_sibling",
            {"name": depth_children[0]},
            alternative=(
                f"cwms_get_profile with office={office!r}, name={location!r}, "
                f"parameter={parameter!r} reads every depth of this string in one call."
            ),
        )
    elif len(with_param) == 1:
        intent = RepairIntent("read_data_bearing_sibling", {"name": with_param[0]})
    listed = with_param or any_data
    scope = (
        f"publish {parameter!r}" if with_param else f"publish data (none publishes {parameter!r})"
    )
    return CwmsToolsError.of(
        ErrorCode.GHOST_LOCATION,
        f"{office}/{location} publishes no timeseries (ghost record); co-located "
        "records carry the data.",
        field="name",
        value=location,
        reason=f"Co-located records that {scope}: {', '.join(listed)}.",
        repair=RepairHint(
            next_step="search_for_data_bearing_place",
            tool="cwms_search_places",
            arguments={"query": location, "office": office, "parameter": parameter},
        ),
        repair_intent=intent,
        endpoints_called=list(_GHOST_TRAIL),
    )


def _values_from_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert the upstream `values` array-of-arrays into a list of dicts.

    The upstream format is `[ [date_ms, value, quality], ... ]` keyed by
    the `value-columns` field. Our normalized shape carries `timestamp`
    (RFC3339 UTC), `value` (float|None), and `quality` (int|None). A value that is
    present but not a finite number becomes null and the point carries
    `malformed: True`, so it stays distinct from a genuine null (#280).

    A row that is not `[date, value, ...]` with a readable date raises: it cannot be
    placed in time, so dropping it could hide the latest sample or a gap in a summary.
    """
    raw_values = payload.get("values")
    if not isinstance(raw_values, list):
        return []
    cols = payload.get("value-columns") or payload.get("valueColumns") or []
    col_names = [c.get("name") for c in cols if isinstance(c, dict)]
    out: list[dict[str, Any]] = []
    for row in raw_values:
        timestamp = _ms_to_rfc3339(row[0]) if isinstance(row, list) and row else None
        if timestamp is None or len(row) < 2:
            raise CwmsToolsError.of(
                ErrorCode.UPSTREAM_ERROR,
                "timeseries fetch: upstream returned a malformed row for /timeseries.",
                endpoints_called=["/timeseries"],
                temporary=True,
            )
        value = finite_float(row[1])
        quality = row[2] if len(row) > 2 else None
        _ = col_names  # reserved for future column-aware decoding
        point: dict[str, Any] = {
            "timestamp": timestamp,
            "value": value,
            # Not an integer code: unknown quality, which null already means.
            "quality": quality if type(quality) is int else None,
        }
        if value is None and row[1] is not None:
            point["malformed"] = True
        out.append(point)
    return out


def _latest_point(values: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Chronologically latest non-null point with a parseable timestamp.

    A malformed point counts as non-null, so the caller can see it is the latest.

    Unparseable timestamps are never selected; of points at the identical
    instant the last-listed wins.
    """
    return timeutil.latest_point(
        [v for v in values if v.get("value") is not None or v.get("malformed")]
    )


def _ms_to_rfc3339(ts_ms: Any) -> str | None:
    """Epoch milliseconds as RFC3339, or None unless `ts_ms` is a whole number of them.

    Rounding a fraction could invent a tie, and `True` would become 1970.
    """
    if isinstance(ts_ms, bool) or (isinstance(ts_ms, float) and not ts_ms.is_integer()):
        return None
    try:
        dt = datetime.fromtimestamp(int(ts_ms) / 1000, tz=UTC)
    except (ValueError, TypeError, OSError, OverflowError):
        return None
    return dt.isoformat().replace("+00:00", "Z")


__all__ = [
    "SelectedSeries",
    "check_ts_id",
    "fetch_latest",
    "fetch_window",
    "select_series",
]
