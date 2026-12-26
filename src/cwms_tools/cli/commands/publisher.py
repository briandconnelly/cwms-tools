"""`cwms-tools publisher for-parameter` — bounded publisher-by-parameter index."""

from __future__ import annotations

from typing import Annotated

import typer

from cwms_tools.cli.render import command_error_boundary, emit_error, emit_model, localize_repair
from cwms_tools.core import offices, publishers_index, shaping
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.core.models import Detail, PublishersForParameterResponse

app = typer.Typer(
    name="publisher",
    help=(
        "Queries about CWMS publishers — the operational teams and data "
        "pipelines that produce timeseries (the version segment of a ts_id)."
    ),
    no_args_is_help=True,
)


@app.command("for-parameter")
@command_error_boundary
def for_parameter(
    parameter: Annotated[
        str,
        typer.Argument(help="Case-sensitive parameter code (Elev, not elev; Flow-In)."),
    ],
    office: Annotated[
        list[str] | None,
        typer.Option(
            "--office",
            "-o",
            help=(
                "Office code (e.g. NWDM, SWT; list valid codes with "
                "`cwms-tools offices`). Repeat to index several. Omit to "
                "answer from already-cached offices only; "
                "`coverage.complete` is false until every curated office is "
                "indexed, so follow `repair` to index the rest."
            ),
        ),
    ] = None,
    detail: Annotated[
        Detail,
        typer.Option(
            "--detail",
            help=(
                "'summary' drops the internal `_observed_publishers_by_office` "
                "diagnostic; 'full' keeps it."
            ),
        ),
    ] = Detail.SUMMARY,
) -> None:
    """List the publishers that report a parameter, with explicit coverage.

    A per-call budget caps how many uncached offices are fetched.
    Offices beyond the budget land in `coverage.offices_skipped_for_budget`;
    rerun this command with those names passed as repeated `--office`
    arguments to continue the index in chunks.
    """
    try:
        payload = publishers_index.publishers_for_parameter(
            parameter,
            offices=list(office) if office else None,
        )
    except CwmsToolsError as err:
        if err.envelope.code is ErrorCode.GHOST_OFFICE and office:
            # Same-command retry with each stub swapped for its rollup (#183).
            err.envelope.repair = offices.ghost_offices_repair(
                list(office),
                tool="cwms-tools publisher for-parameter",
                args={"parameter": parameter, "office": list(office), "detail": detail.value},
                key="office",
            )
        emit_error(localize_repair(err))
    emit_model(PublishersForParameterResponse, shaping.shape_publishers_detail(payload, detail))
