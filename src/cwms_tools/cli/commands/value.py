"""`cwms-tools value get | history` — value tools."""

from __future__ import annotations

from typing import Annotated

import typer

from cwms_tools.cli.exit_codes import from_error_code
from cwms_tools.cli.render import (
    attach_ghost_office_spec_repair,
    attach_repair_intent,
    command_error_boundary,
    emit,
    emit_error,
    emit_model,
    localize_repair,
    rewrite_error_field,
)
from cwms_tools.core import deadline, shaping, timeutil, values
from cwms_tools.core._compact import surface_payload
from cwms_tools.core.errors import CwmsToolsError, ErrorCode, RepairHint, unexpected_wrapper_error
from cwms_tools.core.models import (
    Detail,
    HistoryResponse,
    ProfileResponse,
    Rollup,
    Unit,
    ValueWithContextResponse,
)
from cwms_tools.core.offices import nw_rollup_target

app = typer.Typer(
    name="value",
    help=(
        "Read CWMS timeseries: the latest value (fast value-only by default) "
        "and a windowed history. The series is chosen by publisher rank; whether it is "
        "observed, computed or forecast is not verified (check `ts_id` and `publisher`). "
        "Use `--with-status` on `get` to classify against applicable thresholds."
    ),
    no_args_is_help=True,
)


def _parse_id(spec: str, *, field: str = "id_spec", position: str = "") -> tuple[str, str, str]:
    """Parse `OFFICE/NAME/PARAMETER`, e.g. `NWDM/FTPK/Elev`.

    A malformed id is not echoed (#285), so `value get` locates it: `field` is
    `id_specs[<index>]`, and `position` says the same in words.
    """
    parts = spec.split("/", 2)
    if len(parts) != 3 or any(not p.strip() for p in parts):
        emit_error(
            CwmsToolsError.of(
                ErrorCode.USAGE_ERROR,
                f"{position}Expected `OFFICE/NAME/PARAMETER` form, e.g. `NWDM/FTPK/Elev`.",
                field=field,
                reason="Pass each id as OFFICE/NAME/PARAMETER, e.g. NWDM/FTPK/Elev.",
            )
        )
    return parts[0].strip(), parts[1].strip(), parts[2].strip()


@app.command("get")
@command_error_boundary
def get(
    id_specs: Annotated[
        list[str],
        typer.Argument(
            help=(
                "One or more ids, each OFFICE/NAME/PARAMETER with the case-sensitive "
                "catalog id as NAME (from `place search`; SWT/FOSS/Elev, not SWT/Foss/Elev). "
                "Examples: "
                "`NWDM/FTPK/Elev`, "
                "`NWDP/UBLW_S1-D21,0ft/Temp-Water` (depth-tagged sensor with "
                "comma in the name)."
            )
        ),
    ],
    window_hours: Annotated[
        int,
        typer.Option(
            "--window-hours",
            help="How far back to search for the most recent value, in hours (1 to 8784).",
        ),
    ] = 24,
    unit: Annotated[
        Unit,
        typer.Option(
            "--unit",
            help="Unit system: 'EN' (English: ft, cfs) or 'SI' (metric: m, cms).",
        ),
    ] = Unit.EN,
    with_status: Annotated[
        bool,
        typer.Option(
            "--with-status/--no-status",
            help=(
                "Classify the value against the applicable CWMS Location "
                "Levels. OFF by default. The lookup is a paged /levels listing (every "
                "page is read) plus one read per level (observed ~1.5 s on SWT/FOSS; large offices "
                "often hit the 8 s budget): on timeout "
                "the value is still returned with "
                "`level_lookup_status: 'timed_out'` and no thresholds. When ON "
                "the response carries `status_class` plus `level_lookup_status` "
                "(computed, partial, unresolved, timed_out, busy, no_levels or lookup_failed). "
                "`partial` means some applicable levels did not resolve: "
                "`status_class` is then `unknown`, `thresholds_active` holds the "
                "resolved ones and `thresholds_unresolved` names the rest with a "
                "reason. `unresolved`: levels exist but none is in the value's unit (never "
                "converted). `no_levels`: nothing resolved and no upstream failure (a retry "
                "will not change it); `lookup_failed`: the upstream lookup failed (a retry may "
                "help when `level_lookup_temporary` is true). An incomplete listing "
                "(a failed later page, bad cursor or total) is `lookup_failed`, never "
                "`computed`, and is not "
                "the same as `partial` (individual levels unresolved)."
            ),
        ),
    ] = False,
    ts_id: Annotated[
        str | None,
        typer.Option(
            "--ts-id",
            help=(
                "Exact timeseries to read, one of the `ts_ids` from `place describe`; its "
                "location and parameter must match the id. An unpublished one is an "
                "error, never replaced by another series. Omit to select by publisher rank "
                "(`ts_id_alternatives_count` counts the others). Needs exactly one id."
            ),
        ),
    ] = None,
    detail: Annotated[
        Detail,
        typer.Option(
            "--detail",
            help="'summary' drops chatty per-threshold internals; 'full' keeps them.",
        ),
    ] = Detail.SUMMARY,
) -> None:
    """Get the latest value for one or more place/parameters.

    Default path is value-only and fast. Pass `--with-status` to also
    classify against applicable thresholds (adds a lookup; big offices often hit the
    8 s budget; the response always carries `level_lookup_status` so you can see
    what happened).

    With multiple ids the response is a batch envelope: per-item results
    land inline, `partial: true` is set when any item failed, and the
    process exits non-zero on partial failure. Every id is syntax-checked
    before any fetch: a malformed id aborts the whole command with exit 2, a
    structured error on stderr and empty stdout, and no upstream calls.

    Example: `cwms-tools value get NWDP/UBLW_S1-D21,0ft/Temp-Water --unit SI`
    """
    results: list[dict] = []
    ok_count = 0
    failed_count = 0
    last_exit_code = 0
    # A malformed id is a whole-command usage error: `_parse_id` emits the
    # envelope to stderr and exits before any aggregate is written. Parse every
    # id (syntax only) before the first producer call so a bad id anywhere
    # costs zero network calls (#228).
    total = len(id_specs)
    parsed = [
        (
            spec,
            *_parse_id(
                spec,
                field=f"id_specs[{i}]",
                position=f"Id {i + 1} of {total}: " if total > 1 else "",
            ),
        )
        for i, spec in enumerate(id_specs)
    ]
    if ts_id is not None and total > 1:
        emit_error(
            CwmsToolsError.of(
                ErrorCode.USAGE_ERROR,
                "--ts-id names one series, so it needs exactly one id.",
                field="ts_id",
                reason="Run `value get` once per series. Nothing was read.",
            )
        )
    for spec, office, name, parameter in parsed:
        try:
            # Each batch item gets its own per-call budget (#220).
            window = timeutil.window_from_hours(window_hours)
            with deadline.scope():
                payload = values.get_value(
                    office,
                    name,
                    parameter,
                    ts_id=ts_id,
                    window=window,
                    unit=unit.value,
                    classify_against_levels=with_status,
                )
            payload = surface_payload(
                ValueWithContextResponse, shaping.shape_value_detail(payload, detail)
            )
            results.append({"id": spec, "ok": True, "data": payload})
            ok_count += 1
        except CwmsToolsError as err:
            # #68: per-item errors here bypass `emit_error()` (this is the
            # success-shaped batch envelope, not a whole-command failure). No
            # `--office` flag on this command — `id_specs` (the declared CLI
            # argument, per `cli/commands/schema.py`) is the retryable arg.
            rewrite_error_field(err, when="office_id", to="id_specs")
            rewrite_error_field(err, when="name", to="id_specs")
            rewrite_error_field(err, when="parameter", to="id_specs")
            # #69: repair retries just THIS failed spec (not the whole
            # original id_specs list, which would re-run already-ok items),
            # office rolled up into a fresh OFFICE/NAME/PARAMETER spec.
            # Targets the CLI invocation, not the MCP tool (#69 review):
            # `id_specs` isn't a real `cwms_get_value` MCP argument.
            office_id = err.envelope.details.value if err.envelope.details else None
            if err.envelope.code is ErrorCode.GHOST_OFFICE and isinstance(office_id, str):
                target = nw_rollup_target(office_id)
                err.envelope.repair = RepairHint(
                    next_step="retry_with_rollup_office",
                    tool="cwms-tools value get",
                    arguments={
                        "id_specs": [f"{target}/{name}/{parameter}"],
                        **({"ts_id": ts_id} if ts_id is not None else {}),
                        "window_hours": window_hours,
                        "unit": unit.value,
                        "with_status": with_status,
                        "detail": detail.value,
                    },
                )
            attach_repair_intent(
                err,
                tool="cwms-tools value get",
                args={
                    **({"ts_id": ts_id} if ts_id is not None else {}),
                    "window_hours": window_hours,
                    "unit": unit.value,
                    "with_status": with_status,
                    "detail": detail.value,
                },
                spec_key="id_specs",
                spec_fields={"office": office, "name": name, "parameter": parameter},
                spec_as_list=True,
            )
            localize_repair(err)
            results.append({"id": spec, "ok": False, "error": err.envelope.model_dump(mode="json")})
            failed_count += 1
            last_exit_code = from_error_code(err.envelope.code)
        except (typer.Exit, typer.Abort, typer.BadParameter, BrokenPipeError):
            raise
        except Exception:
            envelope = unexpected_wrapper_error().envelope
            results.append({"id": spec, "ok": False, "error": envelope.model_dump(mode="json")})
            failed_count += 1
            last_exit_code = from_error_code(envelope.code)

    partial = failed_count > 0
    output = {
        "partial": partial,
        "summary": {"requested": len(id_specs), "ok": ok_count, "failed": failed_count},
        "results": results,
    }
    emit(output)
    if partial:
        raise typer.Exit(code=last_exit_code or 1)


@app.command("history")
@command_error_boundary
def history(
    id_spec: Annotated[
        str,
        typer.Argument(
            help=(
                "OFFICE/NAME/PARAMETER with the case-sensitive catalog id (from `place "
                "search`) as NAME. Examples: "
                "`SWT/FOSS/Elev`, `NWDP/UBLW_S1-D21,0ft/Temp-Water` "
                "(depth-tagged WQ sensor)."
            )
        ),
    ],
    begin: Annotated[
        str,
        typer.Option(
            "--begin",
            help=(
                "Window start: RFC 3339 date-time with timezone (Z or ±HH:MM), "
                "e.g. 2026-05-17T00:00:00Z. "
                "Other unambiguous ISO 8601 spellings with an offset are accepted too; "
                "a date alone, or a time without an offset, is rejected."
            ),
        ),
    ],
    end: Annotated[
        str,
        typer.Option(
            "--end",
            help=(
                "Window end: RFC 3339 date-time with timezone (Z or ±HH:MM), "
                "e.g. 2026-05-18T00:00:00Z. "
                "Other unambiguous ISO 8601 spellings with an offset are accepted too; "
                "a date alone, or a time without an offset, is rejected."
            ),
        ),
    ],
    unit: Annotated[
        Unit,
        typer.Option(
            "--unit",
            help="Unit system: 'EN' (English: ft, cfs) or 'SI' (metric: m, cms).",
        ),
    ] = Unit.EN,
    rollup: Annotated[
        Rollup,
        typer.Option(
            "--rollup",
            help=(
                "'raw' returns every point, up to a server-side cap (currently "
                "5,000 — see `truncated`; 30 days of 15-minute data is ~2,900 "
                "points, ~220 KB). For windows longer than about two days use "
                "'hourly'/'daily', which return per-bucket min/max/mean/count "
                "(buckets aligned to --begin's UTC offset; see `bucket_offset`), "
                "at most 5,000 buckets. A window over 400,000 points is refused under "
                "any rollup. The `summary` "
                "key is always present regardless of rollup (null only when the "
                "window has no numeric observations)."
            ),
        ),
    ] = Rollup.RAW,
    ts_id: Annotated[
        str | None,
        typer.Option(
            "--ts-id",
            help=(
                "Exact timeseries to read, one of the `ts_ids` from `place describe`; its "
                "location and parameter must match the id. An unpublished one is an "
                "error, never replaced by another series. Omit to select by publisher rank "
                "(`ts_id_alternatives_count` counts the others)."
            ),
        ),
    ] = None,
    detail: Annotated[
        Detail,
        typer.Option(
            "--detail",
            help="'summary' omits per-point quality codes; 'full' includes them.",
        ),
    ] = Detail.SUMMARY,
) -> None:
    """Read a windowed history of one parameter at one place.

    Sets `truncated: true` with a `truncation_hint` when the raw-point
    response cap (5,000 points under `--rollup raw`) trims `values`; continue
    via `next_begin`, with `--ts-id` set to the returned `ts_id`, until
    `truncated` is false. `summary` still covers the
    full window. For trend questions, read `summary` or pass
    `--rollup hourly|daily` for a compact per-bucket view of the full window.
    Points sharing a timestamp are never split across responses.

    A window over 400,000 points, or needing over 5,000 buckets, exits 2 with
    `usage_error` and no partial result: split it, or go from hourly to daily.
    """
    office, name, parameter = _parse_id(id_spec)
    try:
        begin_dt = values.parse_rfc3339(begin, field="begin")
        end_dt = values.parse_rfc3339(end, field="end")
        values.require_window(begin_dt, end_dt, begin_field="begin", end_field="end")
        values.require_rollup_offset(begin_dt, rollup.value, begin_field="begin")
        payload = values.get_history(
            office,
            name,
            parameter,
            begin=begin_dt,
            end=end_dt,
            ts_id=ts_id,
            unit=unit.value,
            rollup=rollup.value,
        )
        emit_model(HistoryResponse, shaping.shape_history_detail(payload, detail))
    except CwmsToolsError as err:
        # No `--office` flag on this command — `id_spec` (the declared CLI
        # argument, per `cli/commands/schema.py`) is the retryable arg.
        # Repair targets the CLI invocation, not the MCP tool (#69 review):
        # `id_spec`/`begin`/`end` aren't real `cwms_get_history` MCP args
        # (that tool takes separate office/name/begin_iso/end_iso).
        rewrite_error_field(err, when="office_id", to="id_spec")
        rewrite_error_field(err, when="name", to="id_spec")
        rewrite_error_field(err, when="parameter", to="id_spec")
        attach_ghost_office_spec_repair(
            err,
            tool="cwms-tools value history",
            spec_key="id_spec",
            spec_suffix=f"{name}/{parameter}",
            args={
                **({"ts_id": ts_id} if ts_id is not None else {}),
                "begin": begin,
                "end": end,
                "unit": unit.value,
                "rollup": rollup.value,
                "detail": detail.value,
            },
        )
        attach_repair_intent(
            err,
            tool="cwms-tools value history",
            args={
                **({"ts_id": ts_id} if ts_id is not None else {}),
                "begin": begin,
                "end": end,
                "unit": unit.value,
                "rollup": rollup.value,
                "detail": detail.value,
            },
            spec_key="id_spec",
            spec_fields={"office": office, "name": name, "parameter": parameter},
        )
        emit_error(localize_repair(err))


@app.command("profile")
@command_error_boundary
def profile(
    id_spec: Annotated[
        str,
        typer.Argument(
            help=(
                "Parent string + parameter in OFFICE/NAME/PARAMETER form, where "
                "NAME is the case-sensitive catalog id (from `place search`) of the "
                "parent 'string' "
                "(e.g. `NWDP/GWLW_S1/Temp-Water`), "
                "NOT a single depth-tagged sensor."
            )
        ),
    ],
    window_hours: Annotated[
        int,
        typer.Option(
            "--window-hours",
            help=(
                "How far back to search for each sensor's most recent value, in hours (1 to 8784)."
            ),
        ),
    ] = 24,
    unit: Annotated[
        Unit,
        typer.Option(
            "--unit",
            help="Unit system: 'EN' (ft, °F) or 'SI' (m, °C).",
        ),
    ] = Unit.EN,
    detail: Annotated[
        Detail,
        typer.Option(
            "--detail",
            help="'summary' drops the per-sensor ts_id; 'full' keeps it.",
        ),
    ] = Detail.SUMMARY,
) -> None:
    """Read every depth sensor of one string in a single call.

    Returns the sensors sorted shallow→deep, each with structured
    `depth: {value, unit}` and its latest value — a one-shot vertical
    profile instead of one `value get` per depth.

    Example: `cwms-tools value profile NWDP/GWLW_S1/Temp-Water`
    """
    office, name, parameter = _parse_id(id_spec)
    try:
        window = timeutil.window_from_hours(window_hours)
        payload = values.get_profile(office, name, parameter, window=window, unit=unit.value)
        emit_model(ProfileResponse, shaping.shape_profile_detail(payload, detail))
    except CwmsToolsError as err:
        # No `--office` flag on this command — `id_spec` (this command's
        # actual positional argument, matching `history`'s) is the retryable
        # arg. NOTE: `value profile` itself is missing from the machine
        # schema in `cli/commands/schema.py` (#84, found during #68 review).
        # Repair targets the CLI invocation, not the MCP tool (#69 review).
        rewrite_error_field(err, when="office_id", to="id_spec")
        rewrite_error_field(err, when="name", to="id_spec")
        rewrite_error_field(err, when="parameter", to="id_spec")
        attach_ghost_office_spec_repair(
            err,
            tool="cwms-tools value profile",
            spec_key="id_spec",
            spec_suffix=f"{name}/{parameter}",
            args={"window_hours": window_hours, "unit": unit.value, "detail": detail.value},
        )
        attach_repair_intent(
            err,
            tool="cwms-tools value profile",
            args={"window_hours": window_hours, "unit": unit.value, "detail": detail.value},
            spec_key="id_spec",
            spec_fields={"office": office, "name": name, "parameter": parameter},
        )
        emit_error(localize_repair(err))
