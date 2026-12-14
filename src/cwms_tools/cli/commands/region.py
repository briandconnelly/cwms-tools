"""`cwms-tools region browse` — enriched catalog browse filtered by office/bbox/state/kind."""

from __future__ import annotations

from typing import Annotated

import typer

from cwms_tools.cli.render import (
    attach_ghost_office_repair,
    command_error_boundary,
    emit_error,
    emit_model,
    localize_repair,
)
from cwms_tools.core import places, shaping
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.core.geo import BBox, first_missing_bbox_field
from cwms_tools.core.models import BrowseRegionResponse, Detail

app = typer.Typer(
    name="region",
    help=(
        "Browse the catalog of one office, optionally filtered by bounding box, "
        "US state, and/or location kind."
    ),
    no_args_is_help=True,
)


@app.command("browse")
@command_error_boundary
def browse(
    office: Annotated[
        str,
        typer.Option(
            "--office",
            "-o",
            help=(
                "USACE office code (e.g. NWDM, SWT). Required. "
                "List valid codes with `cwms-tools offices`."
            ),
        ),
    ],
    south: Annotated[
        float | None,
        typer.Option(
            "--south",
            help=(
                "Bounding box south latitude in decimal degrees. "
                "Use together with --west, --north, --east or pass none of them."
            ),
        ),
    ] = None,
    west: Annotated[
        float | None,
        typer.Option(
            "--west",
            help="Bounding box west longitude in decimal degrees.",
        ),
    ] = None,
    north: Annotated[
        float | None,
        typer.Option(
            "--north",
            help="Bounding box north latitude in decimal degrees.",
        ),
    ] = None,
    east: Annotated[
        float | None,
        typer.Option(
            "--east",
            help="Bounding box east longitude in decimal degrees.",
        ),
    ] = None,
    state: Annotated[
        str | None,
        typer.Option(
            "--state",
            help=(
                "Two-letter US state code (e.g. MT, OK), case-insensitive; an unknown "
                "code is invalid_field. Row filter combined with --office."
            ),
        ),
    ] = None,
    kind: Annotated[
        str | None,
        typer.Option(
            "--kind",
            help=(
                "CDA location kind, e.g. PROJECT, LOCK, SITE, STREAM (case-insensitive). "
                "Matches the catalog's `location_kind`; PROJECT follows the catalog, "
                "not /projects."
            ),
        ),
    ] = None,
    limit: Annotated[
        int,
        typer.Option(
            "--limit",
            "-n",
            help=(
                "Cap on the number of results (default 50). A no-filter browse of "
                "a large office can return thousands of rows; the cap keeps the "
                "response bounded. Pass `0` for no cap. When the cap kicks in the "
                "response carries `has_more: true`, `total_count`, `next_cursor`, "
                "and a `truncation_hint` (fully pageable — `truncated` stays false)."
            ),
        ),
    ] = places.DEFAULT_BROWSE_LIMIT,
    cursor: Annotated[
        str | None,
        typer.Option(
            "--cursor",
            help=(
                "Opaque pagination cursor from a prior call's `next_cursor`. "
                "Pass it back to fetch the next page; omit for the first page. "
                "A stale cursor returns the `invalid_cursor` error (exit 2) — "
                "re-run without --cursor to restart."
            ),
        ),
    ] = None,
) -> None:
    """Browse the locations published by one office, with optional filters.

    All four bounding-box corners must be set together or none. When
    `--state`, `--kind`, and a bbox are combined, all filters apply. Returns the same
    enriched per-place records as `place search` (including `parameters` and
    the `data_at` repair hint), with `result_count`, `ghost_count`, and
    `total_count` totals at the top. Depth-tagged WQ sensor rows
    (e.g. `GWLW_S1-D3,0ft`) carry a structured `depth: {value, unit}`
    (e.g. `{value: 3.0, unit: "ft"}`).
    """
    if limit < 0:
        emit_error(
            CwmsToolsError.of(
                ErrorCode.USAGE_ERROR,
                "--limit must be a non-negative integer.",
                field="limit",
                value=limit,
                reason="Pass --limit 0 for no cap, or any non-negative integer.",
            )
        )
    provided = [v for v in (south, west, north, east) if v is not None]
    if len(provided) not in {0, 4}:
        emit_error(
            CwmsToolsError.of(
                ErrorCode.USAGE_ERROR,
                "When specifying a bounding box, --south, --west, --north, "
                "--east must all be provided.",
                field=first_missing_bbox_field(south, west, north, east),
                value={"south": south, "west": west, "north": north, "east": east},
                reason="Pass all four bbox edges or omit bbox entirely.",
            )
        )

    bbox: BBox | None = None
    if south is not None and west is not None and north is not None and east is not None:
        bbox = BBox(south=south, west=west, north=north, east=east)

    try:
        payload = places.browse_region(
            office=office,
            bbox=bbox,
            state=state,
            kind=kind,
            limit=None if limit == 0 else limit,
            cursor=cursor,
        )
    except CwmsToolsError as err:
        repair_args: dict[str, object] = {}
        if bbox is not None:
            repair_args.update(south=south, west=west, north=north, east=east)
        if state is not None:
            repair_args["state"] = state
        if kind is not None:
            repair_args["kind"] = kind
        repair_args["limit"] = limit
        if cursor is not None:
            repair_args["cursor"] = cursor
        # CLI repair must name the runnable command, not the MCP tool (#69).
        attach_ghost_office_repair(err, tool="cwms-tools region browse", args=repair_args)
        emit_error(localize_repair(err))
    # `region browse` has no `--detail` toggle; it always emits the summary
    # shape, routed through the shared shaper so it stays in lockstep with the
    # `cwms_browse_region` MCP tool (e.g. both strip `raw` from results).
    emit_model(BrowseRegionResponse, shaping.shape_place_detail(payload, Detail.SUMMARY))
