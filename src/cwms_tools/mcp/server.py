"""FastMCP server construction. Tools register here; resources too.

Importing this module is side-effect-free — `build_server()` is the only
factory and it returns a freshly-configured FastMCP instance. The CLI
`mcp serve` subcommand imports this factory and runs it.

Task tools (place, value, region, publisher) register via the helpers
in `cwms_tools.mcp.tools`; the discovery resources and the
`cwms_get_overview_section` fallback tool are registered directly here.
"""

from __future__ import annotations

import math
import re
from typing import TYPE_CHECKING, Annotated, Any, Literal, NoReturn

import fastmcp
from fastmcp import FastMCP
from fastmcp.exceptions import McpError, ValidationError
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from pydantic import BaseModel, ConfigDict, Field
from pydantic import ValidationError as PydanticValidationError

if TYPE_CHECKING:
    from collections.abc import Iterable

    from fastmcp.tools.base import ToolResult
    from mcp.types import CallToolRequestParams, ReadResourceRequestParams

from cwms_tools import ISSUES_URL
from cwms_tools import __version__ as PKG_VERSION
from cwms_tools.core import deadline, overview
from cwms_tools.core._compact import CompactDumpMixin
from cwms_tools.core.concurrency import run_sync
from cwms_tools.core.errors import CwmsToolsError, ErrorCode, RepairHint
from cwms_tools.core.models import (
    Detail,
    ErrorRef,
    OfficesResponse,
    SourceMeta,
    SuccessResponse,
)
from cwms_tools.mcp.contract import canonical_fingerprint
from cwms_tools.mcp.output_schema import iserror_output_schema
from cwms_tools.mcp.resources import (
    CAPABILITIES_SECTION,
    SERVER_NAME,
    SERVER_TITLE,
    capabilities_payload,
    capabilities_section_payload,
    offices_payload,
    overview_chunk_payload,
    overview_index_payload,
    overview_section_payload,
)
from cwms_tools.mcp.tools import (
    error_ref,
    error_result,
    iserror_aware,
    register_place_tools,
    register_publisher_tools,
    register_value_tools,
    stamp_envelope,
)

#: Last line of `INSTRUCTIONS`. Some clients deliver only a prefix, so the text names this
#: line near the top and an agent can tell whether its copy was cut (#286).
INSTRUCTIONS_FINAL_LINE = "END OF CWMS-TOOLS INSTRUCTIONS"

INSTRUCTIONS = f"""\
{SERVER_TITLE}. Read-only; no forecast endpoints or attachments.
Start with `cwms://capabilities`. If this text does not end with the line \
"{INSTRUCTIONS_FINAL_LINE}", your copy was cut: that resource has the full contract. \
Without resource support, call `cwms_get_overview_section` with `section_id='capabilities'`.

RULES
- Place tools (`cwms_describe_place`, `cwms_list_parameters`, `cwms_get_value`, \
`cwms_get_history`, `cwms_get_profile`, and each item of `cwms_get_values`) need an \
`office` code AND the case-sensitive catalog `name` (FTPK, not 'Fort Peck'; FOSS, not 'Foss Lake').
- `parameter` codes are case-sensitive (Elev, Flow-In).
- Check the returned `ts_id` and `publisher` before calling a value observed. The series is \
chosen by parameter and publisher rank unless you pass an exact `ts_id`; whether it is \
observed, computed or forecast is not verified.
- Offer to report a defect in cwms-tools itself; never file unasked, the tracker is public.

ROUTING
- Name only: `cwms_search_places` (gives office + catalog id), then `cwms_describe_place` or \
`cwms_list_parameters`, then `cwms_get_value` / `cwms_get_history`.
- Office, id and parameter known: `cwms_get_value`, or `cwms_get_values` for up to 25.
- Office codes, NW rollups, region hints: `cwms://offices` or `cwms_list_offices`.

REFERENCES
- `cwms://capabilities`: tools, resources, error codes, limits, fingerprint, and what this \
server does not do.
- `cwms://overview`: index of the CWMS orientation document; sections at \
`cwms://overview/{{section_id}}{{?detail}}`. Without resource support, \
`cwms_get_overview_section` returns the same content.
- Defects: {ISSUES_URL} (`issues_url`; guidance in `issue_reporting` on \
`cwms://capabilities`). Include the error code, `request_id`, `fingerprint` and `version`. \
Ghost records, NW stubs and a CDA failure reported as `upstream_error` are not defects.

{INSTRUCTIONS_FINAL_LINE}"""


# --------------------------------------------------------------------------
# Pydantic output schemas for the discovery tool. (Each tool's schemas live
# next to the tool's implementation; capabilities and overview share these
# because their shape is fixed in M3.)
# --------------------------------------------------------------------------


class OverviewChunkRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    chunk_id: str
    byte_range: list[int]
    sha256: str
    has_more: bool


class OverviewSectionResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    section_id: str
    title: str
    summary: str
    size_bytes: int
    sha256: str
    chunks: list[OverviewChunkRef]
    body: str | None = None
    next_chunk_id: str | None = None
    source: SourceMeta


class CapabilitiesSectionResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    section_id: Literal["capabilities"]
    capabilities: dict[str, Any]
    omitted: list[str] | None = Field(
        default=None, description="Keys left out; `detail=full` has them."
    )
    source: SourceMeta


class OverviewIndexEntry(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    section_id: str
    title: str
    summary: str
    size_bytes: int
    sha256: str
    chunk_count: int


class OverviewIndexResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    document_sha256: str
    sections: list[OverviewIndexEntry]
    source: SourceMeta


def _overview_source() -> SourceMeta:
    """Provenance for `cwms_get_overview_section`'s success responses (#70) —
    this tool predates the M9 envelope rework and was the one success path
    not carrying `source.fingerprint`, despite this module's own contract."""
    return SourceMeta(fingerprint=canonical_fingerprint())


# JSON-RPC error code for "resource not found": INVALID_PARAMS per SEP-2164,
# matching FastMCP 4's own `resources/read` miss (was -32002 before MCP SDK v2).
_RESOURCE_NOT_FOUND = -32602


def _disable_subscriptions_listen(mcp: FastMCP) -> None:
    """Stop this server, and only this one, from serving `subscriptions/listen`.

    The catalog is static (tools and resources never change at runtime), so on
    2026-07-28 connections the server advertises no `listChanged`/`subscribe`
    and answers `subscriptions/listen` with -32601, as it did before FastMCP
    4.2.5 began serving listen by default. FastMCP offers only a process-global
    switch (`settings.enable_subscriptions_listen`), which would also change
    unrelated servers in the process, so this undoes the per-instance wiring
    instead: the SDK advertises listen exactly when its handler is registered,
    and `FastMCP.notify_*` is a no-op without a subscription bus.

    Relies on two private attributes; fails loudly at build time, and the
    protocol-era tests fail, if a FastMCP upgrade moves them.
    """
    low = mcp._mcp_server
    handlers = low._request_handlers
    if "subscriptions/listen" not in handlers or not hasattr(low, "subscriptions"):
        if fastmcp.settings.enable_subscriptions_listen:
            msg = (
                "FastMCP's subscriptions/listen wiring moved; update _disable_subscriptions_listen"
            )
            raise RuntimeError(msg)
        return
    del handlers["subscriptions/listen"]
    low.subscriptions = None


_RESOURCE_INTERNAL_ERROR = -32603


def _raise_resource_not_found(
    *, field: str, offending_value: str, message: str, repair: RepairHint
) -> NoReturn:
    """Resource-side failure: a JSON-RPC error carrying the same envelope tools use.

    `resources/read` is a non-tool RPC method, so its semantic failures surface
    through the JSON-RPC envelope rather than an error-shaped success body — but
    `error.data` carries the identical `ErrorEnvelope` tool failures use in
    `structuredContent`, with only the two renames the JSON-RPC carrier requires
    (`code`->`machine_code`, `message`->`human_message`, since native `code`/
    `message` already occupy those keys). One error, one shape, regardless of
    which carrier surfaces it (#64).

    `error.data.uri` (SEP-2164) is added by `_ResourceMissUri`, the one place
    that sees the exact URI the client requested.
    """
    _raise_resource_error(
        CwmsToolsError.of(
            ErrorCode.NOT_FOUND,
            message,
            field=field,
            value=offending_value,
            repair=repair,
        ),
        rpc_code=_RESOURCE_NOT_FOUND,
    )


def _raise_resource_error(err: CwmsToolsError, *, rpc_code: int) -> NoReturn:
    """Raise `err` as a JSON-RPC error whose `data` is its stamped envelope (renamed)."""
    envelope = stamp_envelope(err.envelope)
    data = envelope.model_dump(mode="json")
    data["machine_code"] = data.pop("code")
    data["human_message"] = data.pop("message")
    raise McpError(code=rpc_code, message=envelope.message, data=data)


class _ResourceMissUri(Middleware):
    """Add the requested URI to resource-miss errors as `error.data.uri`.

    SEP-2164 asks a not-found error to name the URI that failed, and FastMCP's
    own miss does. Resource handlers only receive the extracted template
    parameters, so the URI is recorded here, exactly as sent — query string
    (`{?detail}` is part of the template) and percent-encoding included.
    """

    async def on_read_resource(
        self,
        context: MiddlewareContext[ReadResourceRequestParams],
        call_next: CallNext[ReadResourceRequestParams, Any],
    ) -> Any:
        try:
            return await call_next(context)
        except McpError as exc:
            data = exc.error.data
            if isinstance(data, dict) and "machine_code" in data:
                data["uri"] = str(context.message.uri)
            raise


#: Most problems one rejected call names, so a wholly malformed batch stays short.
_MAX_PROBLEMS = 5


def _nested_path(loc: tuple[int | str, ...]) -> str | None:
    """`items[2].ts_id` for a problem inside an object of a list argument, else None.

    A union argument's location names a type, not an index, in second place.
    """
    if len(loc) < 3 or not isinstance(loc[1], int):
        return None
    name = str(loc[2])
    return f"{loc[0]}[{loc[1]}]" + (f".{name}" if _PLAIN_ARGUMENT_NAME.fullmatch(name) else "")


#: What an argument name looks like. Anything else sent as one may be misplaced
#: input, so it is described rather than echoed.
_PLAIN_ARGUMENT_NAME = re.compile(r"[A-Za-z_]{1,40}")


def _argument_error(exc: PydanticValidationError, *, valid: Iterable[str]) -> CwmsToolsError:
    """`invalid_field` for a call whose arguments do not fit the tool's schema (#285).

    `details` describes the first problem and `message` names up to `_MAX_PROBLEMS`,
    then counts the rest. Received
    text is never repeated, only numbers: text that failed validation could be
    anything, a misplaced secret included.
    """
    expected_names = ", ".join(valid)
    names_hint = (
        f"Valid arguments: {expected_names}." if expected_names else "This tool takes no arguments."
    )
    # One group per argument: a union argument reports an error for each branch.
    by_name: dict[Any, list[Any]] = {}
    for error in exc.errors(include_url=False):
        loc = error["loc"]
        name = (_nested_path(loc) or loc[0]) if loc else None
        by_name.setdefault(name, []).append(error)
    problems: list[str] = []
    first: dict[str, Any] = {}
    for name, errors in by_name.items():
        # The branch that got furthest into the input is the one the caller meant.
        depth = max(len(e["loc"]) for e in errors)
        errors = [e for e in errors if len(e["loc"]) == depth]  # noqa: PLW2901
        error = errors[0]
        field = name if isinstance(name, str) else None
        value = None
        if error["type"] == "unexpected_keyword_argument":
            if field is not None and not _PLAIN_ARGUMENT_NAME.fullmatch(field):
                field = None
            problem = f"`{field}` is not an argument" if field else "an argument name is unknown"
            reason = names_hint
        elif error["type"] == "missing_argument":
            problem = f"`{field}` is required"
            reason = names_hint
        else:
            index = error["loc"][-1]
            item = f"[{index}]" if depth > 1 and isinstance(index, int) else ""
            unknown = error["type"] == "extra_forbidden"
            problem = f"`{field}{item}` " + ("is not a known field" if unknown else "is not valid")
            expected = error.get("ctx", {}).get("expected")
            reason = (
                f"Allowed values: {expected}."
                if expected
                else f"{' or '.join(dict.fromkeys(e['msg'] for e in errors))}."
            )
            received = error["input"]
            if isinstance(received, int) or (
                isinstance(received, float) and math.isfinite(received)
            ):
                value = received
        problems.append(problem)
        if not first:
            first = {"field": field, "value": value, "reason": reason}
    if (more := len(problems) - _MAX_PROBLEMS) > 0:
        problems = [*problems[:_MAX_PROBLEMS], f"and {more} more"]
    return CwmsToolsError.of(
        ErrorCode.INVALID_FIELD, f"Invalid arguments: {'; '.join(problems)}.", **first
    )


class _ArgumentErrors(Middleware):
    """Answer arguments rejected before the handler runs with the error envelope (#285)."""

    async def on_call_tool(
        self,
        context: MiddlewareContext[CallToolRequestParams],
        call_next: CallNext[CallToolRequestParams, ToolResult],
    ) -> ToolResult:
        try:
            return await call_next(context)
        except ValidationError as exc:
            cause = exc.__cause__
            if not isinstance(cause, PydanticValidationError) or context.fastmcp_context is None:
                raise
            tool = await context.fastmcp_context.fastmcp.get_tool(context.message.name)
            valid = tool.parameters.get("properties", {}) if tool is not None else {}
            return error_result(_argument_error(cause, valid=valid))


def _overview_index_result(chunk_id: str | None) -> OverviewIndexResponse | ErrorRef:
    """`cwms_get_overview_section` without a `section_id`."""
    if chunk_id is not None:
        return error_ref(
            CwmsToolsError.of(
                ErrorCode.USAGE_ERROR,
                "chunk_id requires section_id.",
                field="chunk_id",  # never looked up, so its text is not echoed
                reason=("Pass section_id along with chunk_id, or omit both to get the index."),
            )
        )
    return OverviewIndexResponse.model_validate(
        {**overview_index_payload(), "source": _overview_source()}
    )


def _capabilities_result(
    detail: Detail, chunk_id: str | None
) -> CapabilitiesSectionResponse | ErrorRef:
    """`cwms_get_overview_section` with the reserved `section_id` (#307)."""
    if chunk_id is not None:
        return error_ref(
            CwmsToolsError.of(
                ErrorCode.USAGE_ERROR,
                "The capabilities section has no chunks.",
                field="chunk_id",  # never looked up, so its text is not echoed
                reason="Omit chunk_id; use detail=full for the whole section.",
                repair=RepairHint(
                    next_step="read_capabilities",
                    tool="cwms_get_overview_section",
                    arguments={"section_id": CAPABILITIES_SECTION, "detail": "full"},
                ),
            )
        )
    return CapabilitiesSectionResponse.model_validate(
        {
            **capabilities_section_payload(full=detail is Detail.FULL),
            "source": _overview_source(),
        }
    )


def build_server() -> FastMCP:
    """Build a fresh FastMCP server with all v0.1.0 resources and tools registered.

    Returns a new server every call so tests can stand up isolated instances
    without leaking registration state across tests.
    """
    mcp = FastMCP(
        name=SERVER_NAME,
        instructions=INSTRUCTIONS,
        version=PKG_VERSION,
        middleware=[_ResourceMissUri(), _ArgumentErrors()],
    )
    _disable_subscriptions_listen(mcp)

    # ----------------------------------------------------------------------
    # Resources
    # ----------------------------------------------------------------------

    @mcp.resource(
        "cwms://capabilities",
        name="capabilities",
        title="Server capability summary",
        mime_type="application/json",
    )
    async def _capabilities() -> dict[str, Any]:
        """Structured server summary: name, version, fingerprint, tools, resources,
        error codes, negative scope, protocol, deadline, caching and pagination
        facts, and active wrapper-bug workarounds."""
        return capabilities_payload()

    @mcp.resource(
        "cwms://offices",
        name="offices",
        title="USACE office directory",
        mime_type="application/json",
    )
    async def _offices() -> dict[str, Any]:
        """USACE office directory for office-code discovery.

        Lists every office (name, long name, type, reporting parent) plus the
        NW regional-rollup guidance and `region_hints` (region → office with
        example ids). Network-backed (cached 7 days); degrades
        to a documented fallback slice with `partial: true` when upstream is
        unreachable on a cold start.
        """
        try:
            with deadline.scope():
                return await run_sync(offices_payload)
        except CwmsToolsError as err:
            _raise_resource_error(err, rpc_code=_RESOURCE_INTERNAL_ERROR)

    @mcp.resource(
        "cwms://overview",
        name="overview-index",
        title="CWMS orientation document index",
        mime_type="application/json",
    )
    async def _overview_index() -> dict[str, Any]:
        """Index of the bundled CWMS orientation document.

        Returns one record per section with title, summary, size, and chunk
        count. Bodies are fetched separately to keep the index cheap.
        """
        return overview_index_payload()

    @mcp.resource(
        "cwms://overview/{section_id}{?detail}",
        name="overview-section",
        title="CWMS orientation document section",
        mime_type="application/json",
    )
    async def _overview_section(
        section_id: str,
        detail: str = "summary",
    ) -> dict[str, Any]:
        """One section of the bundled CWMS orientation document.

        `detail=summary` (default) returns metadata and the chunk list;
        `detail=full` includes the section body inline (or the first chunk
        when the section is large enough to be chunked).
        """
        payload = overview_section_payload(section_id, detail=detail)
        if payload is None:
            _raise_resource_not_found(
                field="section_id",
                offending_value=section_id,
                message=(
                    f"No overview section {section_id!r}. Valid sections: "
                    f"{', '.join(overview.section_ids())}."
                ),
                repair=RepairHint(
                    next_step="list_overview_sections",
                    tool="cwms_get_overview_section",
                    arguments={},
                ),
            )
        return payload

    @mcp.resource(
        "cwms://overview/{section_id}/chunk/{chunk_id}",
        name="overview-chunk",
        title="CWMS orientation document section chunk",
        mime_type="application/json",
    )
    async def _overview_chunk(section_id: str, chunk_id: str) -> dict[str, Any]:
        """One body chunk of an overview section, with the section's title and summary.

        Chunk ids come from the `chunks` list returned by the section
        endpoint; `next_chunk_id` names the following chunk and is present
        whenever `has_more` is true. Ids are stable for the same server
        fingerprint (visible at `cwms://capabilities.fingerprint`); after a
        fingerprint change, re-read the section for current ids.
        """
        payload = overview_chunk_payload(section_id, chunk_id)
        if payload is None:
            _raise_resource_not_found(
                field="chunk_id",
                offending_value=chunk_id,
                message=(
                    f"No chunk {chunk_id!r} in section {section_id!r}; re-read the "
                    "section for current chunk ids."
                ),
                repair=RepairHint(
                    next_step="reread_section_for_current_chunk_ids",
                    tool="cwms_get_overview_section",
                    arguments={"section_id": section_id, "detail": "summary"},
                ),
            )
        return payload

    # ----------------------------------------------------------------------
    # Tools
    # ----------------------------------------------------------------------

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": False,
            "title": "Get overview section",
        },
        output_schema=iserror_output_schema(
            OverviewSectionResponse, OverviewIndexResponse, CapabilitiesSectionResponse
        ),
    )
    @iserror_aware
    async def cwms_get_overview_section(
        section_id: Annotated[
            str | None,
            "Stable slug from the `cwms://overview` index (e.g. 'orientation', "
            "'gotchas'), or 'capabilities'. Omit to get the index itself.",
        ] = None,
        detail: Annotated[
            Detail,
            "`summary`: metadata + chunk list. `full`: section body (or first "
            "chunk). For 'capabilities', the main keys or all. Ignored when "
            "`section_id` is omitted.",
        ] = Detail.SUMMARY,
        chunk_id: Annotated[
            str | None,
            "Returns just that chunk; ids come from `next_chunk_id` or a "
            "section read's `chunks`. Requires `section_id`.",
        ] = None,
    ) -> OverviewSectionResponse | OverviewIndexResponse | CapabilitiesSectionResponse | ErrorRef:
        """Read the bundled CWMS orientation document, or this server's capabilities.

        The primary escape hatch for clients that can't browse MCP resources:
        no args = the `cwms://overview` index; `section_id` = that section
        (matches `cwms://overview/{section_id}`); + `chunk_id` = one chunk's
        body; `section_id='capabilities'` = `cwms://capabilities` (error codes,
        limits). Missing section/chunk returns `{ok: false, error: {...}}`
        (code `not_found`).
        """
        if section_id is None:
            return _overview_index_result(chunk_id)

        if section_id == CAPABILITIES_SECTION:
            return _capabilities_result(detail, chunk_id)

        if chunk_id is not None:
            chunk = overview_chunk_payload(section_id, chunk_id)
            if chunk is None:
                return error_ref(
                    CwmsToolsError.of(
                        ErrorCode.NOT_FOUND,
                        f"No chunk {chunk_id!r} in section {section_id!r}.",
                        field="chunk_id",
                        value=chunk_id,
                        repair=RepairHint(
                            next_step="reread_section_for_current_chunk_ids",
                            tool="cwms_get_overview_section",
                            arguments={"section_id": section_id, "detail": "summary"},
                        ),
                    )
                )
            return OverviewSectionResponse(
                section_id=chunk["section_id"],
                title=chunk["title"],
                summary=chunk["summary"],
                size_bytes=chunk["byte_range"][1] - chunk["byte_range"][0],
                sha256=chunk["sha256"],
                chunks=[
                    OverviewChunkRef(
                        chunk_id=chunk["chunk_id"],
                        byte_range=chunk["byte_range"],
                        sha256=chunk["sha256"],
                        has_more=chunk["has_more"],
                    )
                ],
                body=chunk["body"],
                next_chunk_id=chunk.get("next_chunk_id"),
                source=_overview_source(),
            )

        payload = overview_section_payload(section_id, detail=detail.value)
        if payload is None:
            return error_ref(
                CwmsToolsError.of(
                    ErrorCode.NOT_FOUND,
                    f"No overview section {section_id!r}. Valid sections: "
                    f"{', '.join(overview.section_ids())}.",
                    field="section_id",
                    value=section_id,
                    repair=RepairHint(
                        next_step="list_overview_sections",
                        tool="cwms_get_overview_section",
                        arguments={},
                    ),
                )
            )
        return OverviewSectionResponse.model_validate({**payload, "source": _overview_source()})

    @mcp.tool(
        annotations={
            "readOnlyHint": True,
            "openWorldHint": True,
            "title": "List USACE offices",
        },
        output_schema=iserror_output_schema(OfficesResponse),
    )
    @iserror_aware
    async def cwms_list_offices() -> OfficesResponse | ErrorRef:
        """List USACE office codes for the `office` argument, with NW regional-rollup guidance.

        Fallback for clients that can't browse MCP resources — same content
        as `cwms://offices`, including NW rollup guidance (query NWDM/NWDP,
        not the NWO/NWK/NWS/NWP/NWW stubs).
        """
        try:
            with deadline.scope():
                payload = await run_sync(offices_payload)
        except CwmsToolsError as err:
            return error_ref(err)
        return OfficesResponse.model_validate(payload)

    # ----------------------------------------------------------------------
    # Task tools — registered via per-milestone helpers.
    # ----------------------------------------------------------------------
    register_place_tools(mcp)
    register_value_tools(mcp)
    register_publisher_tools(mcp)

    return mcp


__all__ = ["INSTRUCTIONS", "INSTRUCTIONS_FINAL_LINE", "build_server"]
