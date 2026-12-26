"""MCP tool registrations.

Tools land here as `register_*` functions invoked from `mcp/server.py`. Each
function takes the FastMCP instance and adds its tools. Keeping the
registration out of the top-level `build_server` keeps that function
declarative and short as more tools land in later milestones.

Every successful tool response carries a `source.fingerprint` field (the
capability fingerprint at call time). Semantic handler failures (the
`CwmsToolsError` → `ErrorRef` paths: not-found, ghost-office, usage/field
validation we perform, upstream errors) carry the structured
`{ok: false, error: {...}}` envelope in `structuredContent` AND set protocol
`isError: true` (via `iserror_aware`); the envelope stays the discriminator.
Malformed-argument errors raised by FastMCP/pydantic *before* a handler runs
(wrong type, missing required arg, out-of-enum value) never reach `iserror_aware`
and surface as plain protocol errors without the envelope.
"""

from __future__ import annotations

import asyncio
import functools
import json
from typing import TYPE_CHECKING, Annotated, Any, Literal

from fastmcp.tools.base import ToolResult
from mcp.types import TextContent
from pydantic import Field, ValidationError

from cwms_tools.core import (
    batch,
    concurrency,
    deadline,
    offices,
    places,
    progress,
    publishers_index,
    shaping,
    timeseries,
    timeutil,
    values,
)
from cwms_tools.core.errors import (
    CwmsToolsError,
    ErrorCode,
    ErrorEnvelope,
    resolve_repair_intent,
    surface_field_name,
    unexpected_wrapper_error,
)
from cwms_tools.core.geo import BBox, first_missing_bbox_field
from cwms_tools.core.models import (
    BatchItem,
    BrowseRegionResponse,
    DescribePlaceResponse,
    Detail,
    ErrorRef,
    HistoryResponse,
    ListParametersResponse,
    ProfileResponse,
    PublishersForParameterResponse,
    Rollup,
    SearchPlacesResponse,
    SourceMeta,
    ValueRequest,
    ValuesResponse,
    ValueWithContextResponse,
)
from cwms_tools.mcp.contract import canonical_fingerprint
from cwms_tools.mcp.output_schema import iserror_output_schema
from cwms_tools.mcp.progress import notifications

if TYPE_CHECKING:
    from collections.abc import Callable
    from datetime import timedelta

    from fastmcp import FastMCP

#: Shared param prose (#67): defined once so every tool's copy stays in sync
#: and short, instead of each repeating a full paragraph in its own schema.
_OFFICE_HINT = "USACE office code, case-insensitive (e.g. SWT). Valid codes: `cwms://offices`."
_NAME_HINT = (
    "Case-sensitive catalog id (FOSS, not 'Foss'), from `cwms_search_places`; "
    "keep commas (UBLW_S1-D21,0ft)."
)
_CURSOR_HINT = (
    "Opaque cursor from a prior `next_cursor`; omit for page one. A stale "
    "cursor returns `invalid_cursor` — retry without it."
)
_PARAMETER_HINT = (
    "Parameter code (e.g. Temp-Water, Elev, Flow-In). Case-sensitive; see `cwms_list_parameters`."
)
_TS_ID_HINT = (
    "Exact series to read, from `cwms_describe_place` `ts_ids`; must match `name` and "
    "`parameter`. Omit to auto-select by publisher rank."
)
_UNIT_HINT = "Unit system: 'EN' (ft, cfs) or 'SI' (m, cms)."


def _source(
    workaround: str | None = None,
    upstream_status: int | None = None,
) -> SourceMeta:
    """Build the per-response provenance, including the capability fingerprint.

    `upstream_status` propagates the HTTP status of any recovered partial-success
    sub-call so agents can see how the response degraded (e.g. 404 from the
    project lookup on a non-project location).
    """
    return SourceMeta(
        fingerprint=canonical_fingerprint(),
        workaround=workaround,
        upstream_status=upstream_status,
    )


def stamp_envelope(envelope: ErrorEnvelope) -> ErrorEnvelope:
    """Stamp the capability fingerprint and JSON-RPC request id onto an error envelope.

    The single provenance-stamping path for *both* error carriers (#64): the
    in-band tool envelope via `error_ref()` below, and the JSON-RPC `error.data`
    envelope for resource failures in `mcp/server.py`. Keeping this in one place
    means both carriers carry identical `source.fingerprint`/`protocol_request_id`
    provenance rather than each surface growing its own stamping logic. Also the
    single place both carriers get `field` translated to the surface parameter
    name (#68) — core producers emit whatever internal name suits their own
    domain (e.g. `office_id`); `surface_field_name()` maps it to what an agent
    would actually retry with (e.g. `office`).

    When called from inside a live FastMCP request context, `protocol_request_id`
    is populated with the JSON-RPC message id so agents can correlate the error
    envelope against their client-side logs. The field is absent (None, stripped by
    CompactDumpMixin) when called outside a request context (e.g. direct unit-test
    invocation via `server.call_tool`).
    """
    envelope.source.fingerprint = canonical_fingerprint()
    if envelope.details is not None:
        envelope.details.field = surface_field_name(envelope.details.field)
    try:
        from fastmcp.server.dependencies import get_context  # noqa: PLC0415

        envelope.protocol_request_id = str(get_context().request_id)
    except (ImportError, RuntimeError, AttributeError):
        pass  # not in a request context (e.g. direct unit-test invocation)
    return envelope


def error_ref(err: CwmsToolsError) -> ErrorRef:
    """Build the in-band error envelope with provenance stamped (see `stamp_envelope`)."""
    ref = ErrorRef.from_error(err)
    stamp_envelope(ref.error)
    return ref


def _error_tool_result(ref: ErrorRef) -> ToolResult:
    """Wrap an in-band `{ok: false}` envelope so the failure also sets the
    protocol-level `isError: true` flag (#19), and matches the schema-declared
    `x-fastmcp-wrap-result` carrier shape (#64).

    The structured envelope remains the stable, branchable contract — agents
    discriminate on the `ok` field — and `isError` is an additive signal layered
    on top via FastMCP's `ToolResult(is_error=...)` (since 3.4). The text content
    mirrors the (unwrapped) JSON envelope so non-structured clients see the same
    payload without needing to know about the wrap convention.

    Every `iserror_aware`-decorated tool declares a `SomeResponse | ErrorRef`
    return annotation, a Union FastMCP cannot flatten into a single top-level
    object schema — so FastMCP always sets `x-fastmcp-wrap-result: true` on
    these tools' outputSchema and wraps *success* responses as
    `{"result": ...}`. `ToolResult(structured_content=...)` bypasses that
    automatic wrapping, so this mirrors it explicitly on the error path too
    (FastMCP's own success-path wrapping in `tools/base.py`). A parametrized
    test (`test_mcp_tool_handlers.py`) guards the invariant that every
    `iserror_aware` tool's outputSchema is wrap-flagged, so this assumption
    fails loudly rather than silently if it ever stops holding.
    """
    envelope = ref.model_dump(mode="json")
    return ToolResult(
        content=[TextContent(type="text", text=json.dumps(envelope))],
        structured_content={"result": envelope},
        meta={"fastmcp": {"wrap_result": True}},
        is_error=True,
    )


def error_result(err: CwmsToolsError) -> ToolResult:
    """The tool result for an argument error raised outside a tool handler.

    `details.field` is already the name the caller sent, so it skips the
    producer-name translation: a rejected `office_id` must not be reported as `office`.
    """
    ref = error_ref(err)
    if ref.error.details is not None and err.envelope.details is not None:
        ref.error.details.field = err.envelope.details.field
    return _error_tool_result(ref)


def iserror_aware(fn):
    """Decorate a tool handler so a returned `ErrorRef` becomes a protocol error.

    Handlers keep returning `ErrorRef` (the single internal error currency); this
    wrapper converts that to `ToolResult(is_error=True, ...)` at the protocol
    boundary while leaving success responses untouched. `functools.wraps`
    preserves the signature and return annotation FastMCP introspects to build
    the input/output schemas.
    """

    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        try:
            result = await fn(*args, **kwargs)
        except CwmsToolsError as err:
            result = error_ref(err)
        except Exception:
            result = error_ref(unexpected_wrapper_error())
        if isinstance(result, ErrorRef):
            return _error_tool_result(result)
        return result

    # Runtime marker so tests can assert every registered tool actually has this
    # decorator applied (#64: cwms_get_profile was silently missing it — a gap
    # `functools.wraps`-preserved signatures can't otherwise detect from outside).
    setattr(wrapper, "__iserror_aware__", True)  # noqa: B010
    return wrapper


#: Published, not enforced by pydantic: `places.validate_limit` answers out-of-range
#: values with the structured `invalid_field` envelope instead of a protocol error.
_LIMIT_BOUNDS: dict[str, Any] = {"minimum": 1, "maximum": places.MAX_PAGE_LIMIT}
#: Same, for `timeutil.validate_window_hours`.
_WINDOW_BOUNDS: dict[str, Any] = {"minimum": 1, "maximum": timeutil.MAX_WINDOW_HOURS}


def register_place_tools(mcp: FastMCP) -> None:
    """Register the place-related tools on the FastMCP server."""

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Search places by name",
        },
        output_schema=iserror_output_schema(SearchPlacesResponse),
    )
    @iserror_aware
    async def cwms_search_places(
        query: Annotated[
            str,
            "Name fragment, any case. Its words must appear together, in order, in one name "
            "or description; put geography in `office` or `state`.",
        ],
        office: Annotated[
            str | list[str] | None,
            "Office code(s), case-insensitive. If unknown, omit it: cached "
            "offices are searched, or on a fresh server the first few curated "
            "ones (none for a blank `query`); keep "
            "following `repair_hint` while one is present (`next_step` "
            "`match_found_offices_skipped`: optional). No hint left is not proof "
            "of absence (`scope_note`). If you "
            "know the region, pass it "
            "directly (NWDM Missouri mainstem, NWDP Columbia/Snake, SWT "
            "Oklahoma, MVS St. Louis; full list at `cwms://offices`).",
        ] = None,
        state: Annotated[
            str | None,
            "Two-letter state code (CA, PR): searches the districts covering it "
            "(`cwms://offices` coverage). Not with `office`; rows may lie outside it.",
        ] = None,
        parameter: Annotated[
            str | None,
            "Filter to locations publishing this parameter; ghost parents "
            "with a `data_at` match are kept. Confirmed non-matches counted in "
            "`nearby_non_matching_count`; if all matches drop and no office read "
            "publishes it, may add `parameter_suggestions`.",
        ] = None,
        limit: Annotated[
            int,
            Field(
                description="Page size, 1 to 200. When rows remain, sets `has_more`/"
                "`next_cursor` for the next page.",
                json_schema_extra=_LIMIT_BOUNDS,
            ),
        ] = places.DEFAULT_SEARCH_LIMIT,
        cursor: Annotated[str | None, _CURSOR_HINT] = None,
        detail: Detail = Detail.SUMMARY,
    ) -> SearchPlacesResponse | ErrorRef:
        """Resolve a CWMS place name to ranked location matches.

        For ambiguous name lookup. With a known `office` + `name`, call
        `cwms_describe_place`, `cwms_list_parameters`, or `cwms_get_value`/
        `cwms_get_history` instead.

        Records with data (own, or at a `data_at` sibling) sort first, exact id or
        public-name matches leading. Many uncached offices are slow; the call
        deadline (60 s by default) applies.
        """
        raw = await _safe(
            places.search_places,
            query,
            office=office,
            state=state,
            parameter=parameter,
            limit=limit,
            cursor=cursor,
            _precheck=lambda: places.validate_search_request(
                office=office, state=state, limit=limit, cursor=cursor
            ),
            _repair_call=(
                "cwms_search_places",
                {
                    **({"office": office} if office is not None else {}),
                    **({"state": state} if state is not None else {}),
                    "query": query,
                    **({"parameter": parameter} if parameter is not None else {}),
                    "limit": limit,
                    **({"cursor": cursor} if cursor is not None else {}),
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_place_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return SearchPlacesResponse.model_validate(shaped)

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Describe a place",
        },
        output_schema=iserror_output_schema(DescribePlaceResponse),
    )
    @iserror_aware
    async def cwms_describe_place(
        office: Annotated[str, _OFFICE_HINT],
        name: Annotated[str, _NAME_HINT],
        include_locks: Annotated[
            bool,
            "Add navigation-lock dimensions for a PROJECT (1 list call + 1 per "
            "lock) or LOCK (1 call) location.",
        ] = False,
        detail: Detail = Detail.SUMMARY,
    ) -> DescribePlaceResponse | ErrorRef:
        """Read everything about one place in a single call.

        Location record, project metadata, parameters grouped by publisher,
        and last data timestamp. Sets `partial`/`partial_reasons` when a
        sub-lookup degrades (e.g. the location is not a project).
        """
        raw = await _safe(
            places.describe_place,
            office,
            name,
            include_locks=include_locks,
            _repair_call=(
                "cwms_describe_place",
                {
                    "office": office,
                    "name": name,
                    **({"include_locks": True} if include_locks else {}),
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_place_detail(raw, detail)
        # These carry the project-lookup recovery signal into `source` below;
        # pop rather than leave them (they'd otherwise duplicate
        # source.workaround/source.upstream_status at the top level, #74).
        workaround = shaped.pop("source_workaround", None)
        upstream_status = shaped.pop("upstream_status", None)
        shaped["source"] = _source(
            workaround=workaround,
            upstream_status=upstream_status,
        ).model_dump(mode="json")
        return DescribePlaceResponse.model_validate(shaped)

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "List parameters at a place",
        },
        output_schema=iserror_output_schema(ListParametersResponse),
    )
    @iserror_aware
    async def cwms_list_parameters(
        office: Annotated[str, _OFFICE_HINT],
        name: Annotated[str, _NAME_HINT],
        detail: Detail = Detail.SUMMARY,
    ) -> ListParametersResponse | ErrorRef:
        """List the parameters published at a location, grouped by publisher.

        The cheapest ghost probe: a ghost returns `ts_count: 0` and an empty
        `by_publisher` list.
        """
        raw = await _safe(
            places.list_parameters,
            office,
            name,
            _repair_call=(
                "cwms_list_parameters",
                {"office": office, "name": name, "detail": detail.value},
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_place_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return ListParametersResponse.model_validate(shaped)

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Browse a region's catalog",
        },
        output_schema=iserror_output_schema(BrowseRegionResponse),
    )
    @iserror_aware
    async def cwms_browse_region(
        office: Annotated[str, _OFFICE_HINT],
        south: Annotated[float | None, "Bounding box south latitude, decimal degrees."] = None,
        west: Annotated[float | None, "Bounding box west longitude, decimal degrees."] = None,
        north: Annotated[float | None, "Bounding box north latitude, decimal degrees."] = None,
        east: Annotated[float | None, "Bounding box east longitude, decimal degrees."] = None,
        state: Annotated[
            str | None,
            "Two-letter US state code (e.g. MT, OK), case-insensitive; an unknown code "
            "is `invalid_field`. Row filter combined with `office`.",
        ] = None,
        kind: Annotated[
            str | None,
            "CDA location kind, e.g. PROJECT, LOCK, SITE, STREAM (case-insensitive). "
            "PROJECT follows the catalog, not /projects.",
        ] = None,
        limit: Annotated[
            int,
            Field(
                description="Page size, 1 to 200. Data-bearing rows sort ahead of ghosts. When "
                "rows remain, sets `has_more`/`next_cursor` (`truncated` stays false).",
                json_schema_extra=_LIMIT_BOUNDS,
            ),
        ] = places.DEFAULT_BROWSE_LIMIT,
        cursor: Annotated[str | None, _CURSOR_HINT] = None,
        detail: Detail = Detail.SUMMARY,
    ) -> BrowseRegionResponse | ErrorRef:
        """Browse the locations published by one office, optionally filtered.

        Same enriched per-place records as `cwms_search_places`, with
        `result_count`/`ghost_count`/`total_count` totals.
        The bounding-box filter requires all four corners or none.
        """
        bbox: BBox | None = None
        provided = [v for v in (south, west, north, east) if v is not None]
        if len(provided) not in {0, 4}:
            return error_ref(
                CwmsToolsError.of(
                    ErrorCode.USAGE_ERROR,
                    "When specifying a bounding box, all four of south, west, "
                    "north, east must be provided.",
                    field=first_missing_bbox_field(south, west, north, east),
                    value={
                        "south": south,
                        "west": west,
                        "north": north,
                        "east": east,
                    },
                    reason="Pass all four bbox edges or omit bbox entirely.",
                )
            )
        if south is not None and west is not None and north is not None and east is not None:
            bbox = BBox(south=south, west=west, north=north, east=east)
        raw = await _safe(
            places.browse_region,
            office=office,
            bbox=bbox,
            state=state,
            kind=kind,
            limit=limit,
            cursor=cursor,
            _precheck=lambda: places.validate_limit(limit, cursor),
            _repair_call=(
                "cwms_browse_region",
                {
                    "office": office,
                    **(
                        {"south": south, "west": west, "north": north, "east": east}
                        if bbox is not None
                        else {}
                    ),
                    **({"state": state} if state is not None else {}),
                    **({"kind": kind} if kind is not None else {}),
                    "limit": limit,
                    **({"cursor": cursor} if cursor is not None else {}),
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_place_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return BrowseRegionResponse.model_validate(shaped)


def register_value_tools(mcp: FastMCP) -> None:
    """Register the value-related tools on the FastMCP server."""

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Current value (optional status)",
        },
        output_schema=iserror_output_schema(ValueWithContextResponse),
    )
    @iserror_aware
    async def cwms_get_value(
        office: Annotated[str, _OFFICE_HINT],
        name: Annotated[str, _NAME_HINT],
        parameter: Annotated[str, _PARAMETER_HINT],
        window_hours: Annotated[
            int,
            Field(
                description="How far back to search for the most recent value, in hours "
                "(1 to 8784).",
                json_schema_extra=_WINDOW_BOUNDS,
            ),
        ] = 24,
        unit: Annotated[Literal["EN", "SI"], _UNIT_HINT] = "EN",
        with_status: Annotated[
            bool,
            "Classify vs Location Levels (~1.5 s on SWT/FOSS; big offices often "
            "hit the 8 s cap: value kept, level_lookup_status 'timed_out'). "
            "'partial' = some levels unresolved (status_class 'unknown', see "
            "thresholds_unresolved); 'lookup_failed' includes an incomplete listing.",
        ] = False,
        ts_id: Annotated[str | None, _TS_ID_HINT] = None,
        detail: Detail = Detail.SUMMARY,
    ) -> ValueWithContextResponse | ErrorRef:
        """Latest value for a parameter at a place.

        Value-only and fast by default; `with_status=true` adds a
        threshold lookup (value kept on timeout) and carries `status_class`/
        `thresholds_active`. Auto-selects the timeseries by publisher rank unless
        `ts_id` names it; observed, computed or forecast origin is not verified
        (check `ts_id`, `publisher`).
        """
        try:
            window = timeutil.window_from_hours(window_hours)
            if ts_id is not None:
                timeseries.check_ts_id(ts_id, location=name, parameter=parameter)
        except CwmsToolsError as err:
            return error_ref(err)
        raw = await _safe(
            values.get_value,
            office,
            name,
            parameter,
            ts_id=ts_id,
            window=window,
            unit=unit,
            classify_against_levels=with_status,
            _repair_call=(
                "cwms_get_value",
                {
                    "office": office,
                    "name": name,
                    "parameter": parameter,
                    **({"ts_id": ts_id} if ts_id is not None else {}),
                    "window_hours": window_hours,
                    "unit": unit,
                    "with_status": with_status,
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_value_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return ValueWithContextResponse.model_validate(shaped)

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Latest values at several places",
        },
        output_schema=iserror_output_schema(ValuesResponse),
    )
    @iserror_aware
    async def cwms_get_values(
        items: Annotated[
            list[ValueRequest],
            Field(
                description="Places to read; each field as on `cwms_get_value`.",
                min_length=1,
                max_length=batch.MAX_ITEMS,
            ),
        ],
        window_hours: Annotated[int, Field(json_schema_extra=_WINDOW_BOUNDS)] = 24,
        unit: Literal["EN", "SI"] = "EN",
        with_status: Annotated[bool, "Compare each value with its Location Levels."] = False,
    ) -> ValuesResponse | ErrorRef:
        """Latest values for up to 25 place/parameter items, e.g. to compare lakes.

        Options are as on `cwms_get_value`; items are compact, so use that tool for one
        value's full thresholds. One failed item does not fail the call: check `counts`,
        and retry only failed items. Slow with `with_status`; items unfinished at the call
        deadline (60 s by default) fail with a temporary error.
        """
        window = timeutil.window_from_hours(window_hours)
        batch.check_items(items)
        results = await _read_batch(
            items, window=window, window_hours=window_hours, unit=unit, with_status=with_status
        )
        summary = batch.summarize(results, with_status=with_status)
        summary["source"] = _source().model_dump(mode="json")
        return ValuesResponse.model_validate(summary)

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Windowed history",
        },
        output_schema=iserror_output_schema(HistoryResponse),
    )
    @iserror_aware
    async def cwms_get_history(
        office: Annotated[str, _OFFICE_HINT],
        name: Annotated[str, _NAME_HINT],
        parameter: Annotated[str, _PARAMETER_HINT],
        begin_iso: Annotated[
            str,
            "Window start: "
            "RFC 3339 date-time with timezone (Z or ±HH:MM), e.g. 2026-05-17T00:00:00Z. "
            "Other ISO 8601 forms with an offset work too; "
            "a date alone, or a time without an offset, is rejected.",
        ],
        end_iso: Annotated[
            str,
            "Window end: same format as `begin_iso`, e.g. 2026-05-18T00:00:00Z.",
        ],
        unit: Annotated[Literal["EN", "SI"], _UNIT_HINT] = "EN",
        rollup: Annotated[
            Rollup,
            "Downsample. 'raw' (default) returns points, at most 5,000 per response; for "
            "windows longer than about two days use 'hourly' or 'daily': per-bucket "
            "min/max/mean/count in `buckets`, at most 5,000 buckets.",
        ] = Rollup.RAW,
        ts_id: Annotated[str | None, _TS_ID_HINT] = None,
        detail: Detail = Detail.SUMMARY,
    ) -> HistoryResponse | ErrorRef:
        """Read a series across a bounded time window.

        For a value series over time; for latest value + status, use
        `cwms_get_value` instead (cheaper). Auto-selects the timeseries by
        publisher rank unless `ts_id` names it; observed, computed or forecast
        origin is not verified (check `ts_id`, `publisher`).

        Read `summary` for "how has X changed". For windows longer than about
        two days use `rollup='hourly'` or `'daily'`: `'raw'` returns at most
        5,000 points (30 days of 15-minute data is ~2,900 points, ~220 KB),
        while the rollups return aggregates in `buckets`, aligned to
        begin_iso's UTC offset (`bucket_offset`), fixed across DST (-08:00 =
        PST days). A window over 400,000 points, or needing over 5,000
        buckets, is a `usage_error`: split it (or go hourly to daily).
        `truncated` means only the raw cap trimmed `values`: `summary` still
        covers the full window. Continue via `next_begin` with the returned
        `ts_id`, or use a rollup. Long windows are slow; the call deadline (60 s
        by default) applies.
        """
        try:
            begin = values.parse_rfc3339(begin_iso, field="begin_iso")
            end = values.parse_rfc3339(end_iso, field="end_iso")
            values.require_window(begin, end, begin_field="begin_iso", end_field="end_iso")
            values.require_rollup_offset(begin, rollup.value, begin_field="begin_iso")
            if ts_id is not None:
                timeseries.check_ts_id(ts_id, location=name, parameter=parameter)
        except CwmsToolsError as err:
            return error_ref(err)
        raw = await _safe(
            values.get_history,
            office,
            name,
            parameter,
            begin=begin,
            end=end,
            ts_id=ts_id,
            unit=unit,
            rollup=rollup.value,
            _repair_call=(
                "cwms_get_history",
                {
                    "office": office,
                    "name": name,
                    "parameter": parameter,
                    **({"ts_id": ts_id} if ts_id is not None else {}),
                    "begin_iso": begin_iso,
                    "end_iso": end_iso,
                    "unit": unit,
                    "rollup": rollup.value,
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_history_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return HistoryResponse.model_validate(shaped)

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Depth profile (whole string)",
        },
        output_schema=iserror_output_schema(ProfileResponse),
    )
    @iserror_aware
    async def cwms_get_profile(
        office: Annotated[str, _OFFICE_HINT],
        name: Annotated[
            str,
            "Parent 'string' case-sensitive catalog id (e.g. GWLW_S1) — NOT a single "
            "depth-tagged sensor; finds the sensors hanging off this string.",
        ],
        parameter: Annotated[
            str,
            "Parameter code to read at each depth (commonly Temp-Water). Case-sensitive.",
        ],
        window_hours: Annotated[
            int,
            Field(
                description="How far back to search for each sensor's most recent value, "
                "in hours (1 to 8784).",
                json_schema_extra=_WINDOW_BOUNDS,
            ),
        ] = 24,
        unit: Annotated[Literal["EN", "SI"], "Unit system: 'EN' (ft, °F) or 'SI' (m, °C)."] = "EN",
        detail: Detail = Detail.SUMMARY,
    ) -> ProfileResponse | ErrorRef:
        """Read every depth sensor of one string in a single call.

        For a vertical profile (e.g. water-temperature stratification);
        replaces one `cwms_get_value` call per depth. A dead sensor
        degrades to `value: null` + `error` rather than failing the whole
        profile; `note` explains an empty result. Observed, computed or forecast
        origin is not verified (check each `publisher`). Slow on long strings; the
        call deadline (60 s by default) applies.
        """
        try:
            window = timeutil.window_from_hours(window_hours)
        except CwmsToolsError as err:
            return error_ref(err)
        raw = await _safe(
            values.get_profile,
            office,
            name,
            parameter,
            window=window,
            unit=unit,
            _repair_call=(
                "cwms_get_profile",
                {
                    "office": office,
                    "name": name,
                    "parameter": parameter,
                    "window_hours": window_hours,
                    "unit": unit,
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_profile_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return ProfileResponse.model_validate(shaped)


def register_publisher_tools(mcp: FastMCP) -> None:
    """Register the publisher-related helper tools on the FastMCP server."""

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "Publishers reporting a parameter",
        },
        output_schema=iserror_output_schema(PublishersForParameterResponse),
    )
    @iserror_aware
    async def cwms_publishers_for_parameter(
        parameter: Annotated[str, "Case-sensitive parameter code (Elev, not elev; Flow-In)."],
        offices: Annotated[
            list[str] | None,
            "Office codes to index. Omit to answer from already-cached offices only "
            "— `coverage.complete` is false until every curated office is indexed; "
            "follow `repair` to index the rest.",
        ] = None,
        detail: Detail = Detail.SUMMARY,
    ) -> PublishersForParameterResponse | ErrorRef:
        """List the publishers reporting a parameter, with explicit coverage.

        Indexes `offices`, or only already-cached offices when omitted —
        never fans out to every office. With `offices` omitted,
        `coverage.complete` is false until every curated office is indexed, and
        `repair` names the ones not yet indexed. Budget overflow lands in
        `coverage.offices_skipped_for_budget` with a `repair` hint back here.
        Uncached offices are slow; the call deadline (60 s by default) applies.
        """
        raw = await _safe(
            publishers_index.publishers_for_parameter,
            parameter,
            offices=offices,
            _field_names={"office_id": "offices"},
            _repair_call=(
                "cwms_publishers_for_parameter",
                {
                    "parameter": parameter,
                    **({"offices": offices} if offices is not None else {}),
                    "detail": detail.value,
                },
            ),
        )
        if isinstance(raw, ErrorRef):
            return raw
        shaped = shaping.shape_publishers_detail(raw, detail)
        shaped["source"] = _source().model_dump(mode="json")
        return PublishersForParameterResponse.model_validate(shaped)


# Detail toggle shaping lives in `core.shaping` so the CLI and MCP surfaces apply
# the exact same `summary`/`full` pruning (see #56). Call sites use
# `shaping.shape_*_detail(...)` directly.


async def _read_batch(
    items: list[ValueRequest], *, window: timedelta, window_hours: int, unit: str, with_status: bool
) -> list[dict[str, Any]]:
    """Read every item under one deadline; each result is a value or its own error (#300).

    Every item is its own `run_sync` task, never nested in a worker, so one worker is
    enough and a blocked item cannot hold back finished ones: at the deadline each
    unfinished item gets the deadline error. `fanout_budget()` leaves workers for other calls.
    """
    gate = asyncio.Semaphore(concurrency.fanout_budget())

    async def read(item: ValueRequest) -> dict[str, Any]:
        call = {**item.model_dump(exclude_none=True), "window_hours": window_hours}
        call |= {"unit": unit, "with_status": with_status}
        try:
            async with gate:
                raw = await _safe(
                    values.get_value,
                    item.office,
                    item.name,
                    item.parameter,
                    ts_id=item.ts_id,
                    window=window,
                    unit=unit,
                    classify_against_levels=with_status,
                    _repair_call=("cwms_get_value", call),
                    _own_budget=False,
                )
        except Exception:  # a bug in one item must not discard the others
            raw = error_ref(unexpected_wrapper_error())
        progress.step()
        if not isinstance(raw, ErrorRef):
            shaped = batch.value_item(item, raw, with_status=with_status)
            try:
                BatchItem.model_validate(shaped)
            except ValidationError:  # e.g. an upstream unit that is not text
                raw = error_ref(unexpected_wrapper_error())
            else:
                return shaped
        return batch.error_item(item, raw.error)

    with deadline.scope():
        async with notifications():
            progress.expect(len(items), "items read")
            return list(await asyncio.gather(*(read(item) for item in items)))


async def _safe(
    fn,
    *args,
    _repair_call: tuple[str, dict[str, Any]] | None = None,
    _field_names: dict[str, str] | None = None,
    _precheck: Callable[[], object] | None = None,
    _own_budget: bool = True,
    **kwargs,
) -> dict[str, Any] | ErrorRef:
    """Run a sync core function on the bounded executor; surface known errors structured.

    Returns the raw dict on success, or an `ErrorRef` (with fingerprint stamped)
    on any `CwmsToolsError`. Handlers check `isinstance(raw, ErrorRef)` and
    return it directly.

    `_repair_call`, when given, is `(tool_name, wire_format_args)` for THIS
    handler's own call (args as the agent would actually pass them,
    including `office`) — the single place a `ghost_office` failure gets a same-tool
    retry repair instead of core's old hardcoded `cwms_browse_region` switch
    (#69). Core can't build this itself: it doesn't know which surface/tool
    is calling, and `_safe`'s own `*args`/`**kwargs` are already core-format
    (`timedelta`/`datetime`/`BBox`, not `window_hours`/`begin_iso`/bbox
    floats), so this takes the handler's ORIGINAL wire-format args instead.

    `_field_names` is a per-tool override of `details.field` (producer name ->
    this tool's real argument name), applied before the generic
    `surface_field_name` translation (e.g. `office_id` -> `offices` for the
    tool whose argument is `offices`).

    `_precheck` is argument validation to run before queueing, so a busy
    executor cannot time out a call that was never valid.

    `_own_budget=False` runs under the deadline and progress of the enclosing batch call.
    """
    try:
        if _precheck is not None:
            _precheck()
        if not _own_budget:
            return await concurrency.run_sync(fn, *args, **kwargs)
        with deadline.scope():
            async with notifications():
                return await concurrency.run_sync(fn, *args, **kwargs)
    except CwmsToolsError as err:
        details = err.envelope.details
        if _field_names and details is not None and details.field in _field_names:
            details.field = _field_names[details.field]
        if _repair_call is not None:
            tool, call_args = _repair_call
            office_id = err.envelope.details.value if err.envelope.details else None
            listed = call_args.get("offices")
            if err.envelope.code is ErrorCode.GHOST_OFFICE and isinstance(listed, list):
                # A tool whose office argument is a list (#183).
                err.envelope.repair = offices.ghost_offices_repair(
                    listed, tool=tool, args=call_args, key="offices"
                )
            elif err.envelope.code is ErrorCode.GHOST_OFFICE and isinstance(office_id, str):
                err.envelope.repair = offices.ghost_office_repair(
                    office_id, tool=tool, args=call_args
                )
            elif err.repair_intent is not None:
                err.envelope.repair = resolve_repair_intent(
                    err.repair_intent, tool=tool, args=call_args
                )
        return error_ref(err)


__all__ = [
    "error_ref",
    "error_result",
    "iserror_aware",
    "register_place_tools",
    "register_publisher_tools",
    "register_value_tools",
    "stamp_envelope",
]
