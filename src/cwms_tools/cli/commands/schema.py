"""`cwms-tools schema` — emit the full machine schema.

The schema is the agent-facing contract: command tree, flags, output classes,
exit codes, error codes, declared env inputs, fingerprint scope. It is a
snapshot in M2-M3; later milestones extend it as commands land.
"""

from __future__ import annotations

from typing import Any

import typer

from cwms_tools import ISSUES_URL
from cwms_tools import __version__ as PKG_VERSION
from cwms_tools.cli.commands.env import READ_VARS, SECRET_VARS
from cwms_tools.cli.render import emit
from cwms_tools.core import fingerprint as fp
from cwms_tools.core import places, timeutil
from cwms_tools.core.errors import ErrorCode, exit_code_for
from cwms_tools.mcp.resources import RESOURCE_INVENTORY, TOOL_INVENTORY

app = typer.Typer(
    name="schema",
    help=(
        "Print the full machine schema for cwms-tools: command tree with "
        "argument hints, exit codes, symbolic error codes, environment "
        "inputs, MCP tool/resource inventory, and the machine-mode profile. "
        "The fingerprint scope is included; the fingerprint value itself "
        "comes from `cwms-tools fingerprint`."
    ),
)


def _machine_profile() -> dict[str, Any]:
    return {
        "flags": ["--machine", "--json"],
        "auto_enabled_when": "stdout is not a TTY",
        "stdin": "not_read",
        "success_stream": "stdout",
        "error_stream": "stderr",
        "error_shape": "{ok: false, error: {code, message, field?, hint?, repair?, ...}}",
        "error_stream_exceptions": [
            "value get (bulk-result): per-item failures appear inline in the "
            "stdout aggregate under results[].error; the process still exits "
            "non-zero on any item failure. Whole-command usage errors (e.g. a "
            "malformed id) still go to stderr."
        ],
    }


def _opt(
    name: str,
    type_: str,
    *,
    default: Any = None,
    enum: list[str] | None = None,
    required: bool = False,
    repeatable: bool = False,
    help: str = "",
    minimum: int | None = None,
    maximum: int | None = None,
) -> dict[str, Any]:
    rec: dict[str, Any] = {
        "name": name,
        "type": type_,
        "required": required,
        "repeatable": repeatable,
    }
    if default is not None:
        rec["default"] = default
    if enum is not None:
        rec["enum"] = enum
    if minimum is not None:
        rec["minimum"] = minimum
    if maximum is not None:
        rec["maximum"] = maximum
    if help:
        rec["help"] = help
    return rec


def _arg(
    name: str,
    type_: str,
    *,
    required: bool = True,
    variadic: bool = False,
    help: str = "",
) -> dict[str, Any]:
    return {"name": name, "type": type_, "required": required, "variadic": variadic, "help": help}


def _errs(*codes: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for c in codes:
        ec = ErrorCode(c)
        out.append({"code": c, "exit": exit_code_for(ec)})
    return out


def _commands() -> list[dict[str, Any]]:
    """Structured command surface. Updates here are part of the capability fingerprint."""
    return [
        # Inspection affordances.
        {
            "path": "cwms-tools whoami",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "cached",
            "arguments": [],
            "options": [],
            "error_codes": [],
        },
        {
            "path": "cwms-tools env",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "local",
            "arguments": [],
            "options": [],
            "error_codes": [],
        },
        {
            "path": "cwms-tools config show",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "local",
            "arguments": [],
            "options": [
                _opt(
                    "--resolved",
                    "boolean",
                    default=False,
                    required=True,
                    help="Show the merged effective configuration.",
                )
            ],
            "error_codes": _errs("usage_error"),
        },
        {
            "path": "cwms-tools fingerprint",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "cached",
            "arguments": [],
            "options": [],
            "error_codes": [],
        },
        {
            "path": "cwms-tools schema",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "local",
            "arguments": [],
            "options": [],
            "error_codes": [],
        },
        {
            "path": "cwms-tools offices",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "network",
            "arguments": [],
            "options": [],
            "error_codes": _errs("wrapper_bug"),
            "notes": (
                "Lists the USACE office codes the `--office` option expects, plus "
                "the NW regional-rollup guidance, `region_hints` (region -> office "
                "with example catalog ids) and `coverage` (district -> states/basins). "
                "Network-backed, cached 7 days; "
                "degrades to a documented fallback slice with `partial: true` on "
                "cold-start upstream failure (never errors on upstream failure)."
            ),
        },
        # Place tools (M4).
        {
            "path": "cwms-tools place search",
            "output_class": "list",
            "reads_stdin": False,
            "latency_class": "network",
            "arguments": [_arg("query", "string", help="Name fragment, case-insensitive.")],
            "options": [
                _opt(
                    "--office",
                    "string",
                    repeatable=True,
                    help=(
                        "Office code; repeat to fan out. If unknown, omit it and follow "
                        "`repair_hint` while one is present (optional once its `next_step` is "
                        "`match_found_offices_skipped`; the chain ends when a response "
                        "carries none; see `scope_note`, not proof of absence); if known, "
                        "pass it (NWDM Missouri mainstem, NWDP Columbia/Snake, SWT Oklahoma, "
                        "MVS St. Louis). List codes with `cwms-tools offices`."
                    ),
                ),
                _opt(
                    "--state",
                    "string",
                    help=(
                        "Two-letter state code; searches the districts covering it "
                        "(`guidance.coverage` in `cwms-tools offices`). Not with --office."
                    ),
                ),
                _opt("--parameter", "string", help="Filter to a published parameter."),
                _opt(
                    "--limit",
                    "integer",
                    default=50,
                    minimum=1,
                    maximum=places.MAX_PAGE_LIMIT,
                    help="Results per page, 1 to 200 (invalid_field outside).",
                ),
                _opt("--cursor", "string", help="Pagination cursor from prior next_cursor."),
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
            ],
            "error_codes": _errs(
                "ghost_office",
                "invalid_cursor",
                "invalid_field",
                "rate_limited",
                "upstream_error",
                "usage_error",
                "wrapper_bug",
            ),
            "notes": (
                "`--limit` is the page size. `has_more`/`next_cursor` mark that more "
                "rows remain; `total_count` is always the full match count "
                "(`truncated` stays false). A response with no "
                "match that has data and no `repair_hint` carries `scope_note`: "
                "only `offices_searched` were searched, so it is not proof the "
                "place is absent from CWMS; widen with `--office` (codes and "
                "region hints: `cwms-tools offices`). When every match is "
                "dropped by --parameter and no office catalog read publishes "
                "that code, `parameter_suggestions` may list similar published "
                "codes: alternatives, not corrections; `repair_hint` still applies. "
                "When several words match nothing, `query_hint` suggests a shorter query."
            ),
        },
        {
            "path": "cwms-tools place describe",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "network",
            "arguments": [
                _arg(
                    "spec",
                    "string",
                    help="OFFICE/NAME, NAME a case-sensitive catalog id: SWT/FOSS, not SWT/Foss.",
                )
            ],
            "options": [
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
                _opt(
                    "--include-locks",
                    "boolean",
                    default=False,
                    help=(
                        "Add lock dimensions. PROJECT: 1 list call + 1 per lock; "
                        "LOCK: 1 call. Failures set partial."
                    ),
                ),
            ],
            "error_codes": _errs(
                "ghost_office",
                "invalid_field",
                "not_found",
                "rate_limited",
                "upstream_error",
                "usage_error",
                "wrapper_bug",
            ),
        },
        {
            "path": "cwms-tools place parameters",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "network",
            "arguments": [
                _arg(
                    "spec",
                    "string",
                    help="OFFICE/NAME, NAME a case-sensitive catalog id: SWT/FOSS, not SWT/Foss.",
                )
            ],
            "options": [],
            "error_codes": _errs(
                "ghost_office",
                "invalid_field",
                "not_found",
                "rate_limited",
                "upstream_error",
                "usage_error",
                "wrapper_bug",
            ),
        },
        # Region browse (M4).
        {
            "path": "cwms-tools region browse",
            "output_class": "list",
            "reads_stdin": False,
            "latency_class": "network",
            "arguments": [],
            "options": [
                _opt(
                    "--office",
                    "string",
                    required=True,
                    help="Office code (required). List codes with `cwms-tools offices`.",
                ),
                _opt("--south", "number"),
                _opt("--west", "number"),
                _opt("--north", "number"),
                _opt("--east", "number"),
                _opt(
                    "--state",
                    "string",
                    help=(
                        "Two-letter US state code, case-insensitive; an unknown code is "
                        "invalid_field. Row filter combined with --office."
                    ),
                ),
                _opt(
                    "--kind",
                    "string",
                    help=(
                        "CDA location kind, e.g. PROJECT, LOCK, SITE, STREAM (any case). "
                        "PROJECT follows the catalog, not /projects."
                    ),
                ),
                _opt(
                    "--limit",
                    "integer",
                    default=50,
                    minimum=1,
                    maximum=places.MAX_PAGE_LIMIT,
                    help="Results per page, 1 to 200 (invalid_field outside).",
                ),
                _opt("--cursor", "string", help="Pagination cursor from prior next_cursor."),
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
            ],
            "error_codes": _errs(
                "ghost_office",
                "invalid_cursor",
                "invalid_field",
                "rate_limited",
                "upstream_error",
                "usage_error",
                "wrapper_bug",
            ),
            "notes": (
                "`--limit` is the page size. When `has_more` is true the response "
                "carries `next_cursor` and `truncation_hint`; `total_count` is always "
                "the full match count (`truncated` stays false)."
            ),
        },
        # Value tools (M5).
        {
            "path": "cwms-tools value get",
            "output_class": "bulk-result",
            "reads_stdin": False,
            "latency_class": "slow",
            "supports_partial_failure": True,
            "partial_failure": (
                "non-zero exit on any item failure; per-item errors inline. All ids "
                "are syntax-checked before any fetch: a malformed id aborts the whole "
                "command with exit 2, structured stderr and empty stdout"
            ),
            "arguments": [
                _arg(
                    "id_specs",
                    "string",
                    variadic=True,
                    help="One or more OFFICE/NAME/PARAMETER ids; NAME is case-sensitive.",
                )
            ],
            "options": [
                _opt(
                    "--window-hours",
                    "integer",
                    default=24,
                    minimum=1,
                    maximum=timeutil.MAX_WINDOW_HOURS,
                    help="Look-back in whole hours, 1 to 8784 (invalid_field outside).",
                ),
                _opt("--unit", "string", default="EN", enum=["EN", "SI"]),
                _opt(
                    "--with-status",
                    "boolean",
                    default=False,
                    help="Classify against Location Levels (slow; ~8s budget).",
                ),
                _opt(
                    "--ts-id",
                    "string",
                    help="Exact series (a `ts_ids` entry); must match the id. One id only.",
                ),
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
            ],
            "error_codes": _errs(
                "ghost_location",
                "ghost_office",
                "invalid_field",
                "not_found",
                "rate_limited",
                "upstream_error",
                "usage_error",
                "wrapper_bug",
            ),
            "notes": (
                "Threshold classification against CWMS Location Levels is OFF "
                "by default (the lookup adds a paged /levels listing, every page "
                "read, plus one read per level; big offices often hit the 8 s budget, and on "
                "timeout the "
                "value is still returned). Pass --with-status to opt in; the "
                "response always carries `level_lookup_status` so callers can distinguish "
                "skipped/computed/partial/unresolved/timed_out/busy/no_levels/lookup_failed; "
                "`partial` (individual levels unresolved) forces status_class `unknown` and lists "
                "`thresholds_unresolved`; an incomplete /levels listing is `lookup_failed`."
            ),
        },
        {
            "path": "cwms-tools value history",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "slow",
            "arguments": [
                _arg(
                    "id_spec",
                    "string",
                    help="OFFICE/NAME/PARAMETER; NAME is the case-sensitive catalog id.",
                )
            ],
            "options": [
                _opt(
                    "--begin",
                    "string",
                    required=True,
                    help=(
                        "Window start: RFC 3339 date-time with timezone (Z or ±HH:MM), "
                        "e.g. 2026-05-17T00:00:00Z. "
                        "Other unambiguous ISO 8601 spellings with an offset are accepted too; "
                        "a date alone, or a time without an offset, is rejected."
                    ),
                ),
                _opt(
                    "--end",
                    "string",
                    required=True,
                    help=(
                        "Window end: RFC 3339 date-time with timezone (Z or ±HH:MM), "
                        "e.g. 2026-05-18T00:00:00Z. "
                        "Other unambiguous ISO 8601 spellings with an offset are accepted too; "
                        "a date alone, or a time without an offset, is rejected."
                    ),
                ),
                _opt("--unit", "string", default="EN", enum=["EN", "SI"]),
                _opt(
                    "--rollup",
                    "string",
                    default="raw",
                    enum=["raw", "hourly", "daily"],
                    help=(
                        "'raw' returns every point (server-side 5,000-point cap; "
                        "30 days of 15-minute data is ~2,900 points). For windows "
                        "longer than about two days use 'hourly'/'daily': per-bucket "
                        "min/max/mean/count, at most 5,000 buckets. A window over 400,000 "
                        "points, or too many buckets, is `usage_error`. `summary` is "
                        "always present regardless of rollup."
                    ),
                ),
                _opt(
                    "--ts-id",
                    "string",
                    help="Exact series (a `ts_ids` entry); must match the id.",
                ),
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
            ],
            "error_codes": _errs(
                "ghost_location",
                "ghost_office",
                "wrapper_bug",
                "invalid_field",
                "not_found",
                "rate_limited",
                "upstream_error",
                "usage_error",
            ),
        },
        {
            "path": "cwms-tools value profile",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "slow",
            "arguments": [
                _arg(
                    "id_spec",
                    "string",
                    help=(
                        "Parent string + parameter in OFFICE/NAME/PARAMETER form; "
                        "NAME is the case-sensitive catalog id."
                    ),
                )
            ],
            "options": [
                _opt(
                    "--window-hours",
                    "integer",
                    default=24,
                    minimum=1,
                    maximum=timeutil.MAX_WINDOW_HOURS,
                    help="Look-back in whole hours, 1 to 8784 (invalid_field outside).",
                ),
                _opt("--unit", "string", default="EN", enum=["EN", "SI"]),
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
            ],
            "error_codes": _errs(
                "ghost_office",
                "invalid_field",
                "not_found",
                "rate_limited",
                "upstream_error",
                "usage_error",
                "wrapper_bug",
            ),
            "notes": "Reads every depth sensor of one string in a single call.",
        },
        # Publisher index (M6).
        {
            "path": "cwms-tools publisher for-parameter",
            "output_class": "record",
            "reads_stdin": False,
            "latency_class": "network",
            "arguments": [
                _arg(
                    "parameter",
                    "string",
                    help="Case-sensitive parameter code (Elev, not elev; Flow-In).",
                )
            ],
            "options": [
                _opt(
                    "--office",
                    "string",
                    repeatable=True,
                    help=(
                        "Office code; repeat. Omit to answer from already-cached offices only "
                        "(`coverage.complete` is false until every curated office is indexed); "
                        "follow `repair` to index the rest. List codes with `cwms-tools offices`."
                    ),
                ),
                _opt("--detail", "string", default="summary", enum=["summary", "full"]),
            ],
            "error_codes": _errs(
                "ghost_office", "invalid_field", "rate_limited", "upstream_error", "wrapper_bug"
            ),
        },
        # MCP server (M7).
        {
            "path": "cwms-tools mcp serve",
            "output_class": "stream",
            "reads_stdin": True,
            "latency_class": "async",
            "arguments": [],
            "options": [
                _opt(
                    "--transport",
                    "string",
                    default="stdio",
                    enum=["stdio", "streamable-http"],
                ),
                _opt("--host", "string", default="127.0.0.1"),
                _opt("--port", "integer", default=8765),
                _opt(
                    "--allowed-host",
                    "string",
                    repeatable=True,
                    help="Host header the loopback HTTP server accepts (proxy/tunnel)",
                ),
            ],
            "error_codes": _errs("usage_error"),
            "notes": "stdio transport reserves stdout for the JSON-RPC channel",
        },
    ]


def cli_contract_payload() -> dict[str, Any]:
    """Fingerprint-relevant CLI contract subset (no fingerprint value, to avoid recursion)."""
    return {
        "commands": _commands(),
        "exit_codes": _exit_codes(),
        "machine_profile": _machine_profile(),
        # Agent-visible like the exit map: dropping or renaming it must move
        # the fingerprint (Copilot review of #156).
        "issues_url": ISSUES_URL,
    }


def _schema_payload() -> dict[str, Any]:
    contract = cli_contract_payload()
    return {
        "name": "cwms-tools",
        "version": PKG_VERSION,
        "fingerprint_scope": fp.FINGERPRINT_SCOPE,
        "commands": contract["commands"],
        "exit_codes": contract["exit_codes"],
        "error_codes": sorted(c.value for c in ErrorCode),
        "env_inputs": _env_inputs(),
        "mcp_tools": TOOL_INVENTORY,
        "mcp_resources": RESOURCE_INVENTORY,
        "machine_profile": contract["machine_profile"],
        "issues_url": contract["issues_url"],
    }


def _exit_codes() -> list[dict[str, str | int]]:
    rows: list[dict[str, str | int]] = [
        {"code": "ok", "exit": 0},
        {"code": "generic_error", "exit": 1},
    ]
    rows.extend({"code": ec.value, "exit": exit_code_for(ec)} for ec in ErrorCode)
    return rows


def _env_inputs() -> list[dict[str, str | bool]]:
    return [{"name": name, "secret": name in SECRET_VARS} for name in READ_VARS]


@app.callback(invoke_without_command=True)
def schema_cmd() -> None:
    """Print the full machine schema as JSON."""
    emit(_schema_payload())
