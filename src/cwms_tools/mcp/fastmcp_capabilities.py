"""Captured findings from the FastMCP 3 capability spike (M2).

The plan committed to a set of FastMCP 3 capabilities (outputSchema,
readOnlyHint, instructions, URI template query params, dual transports). This
module records which assumptions held and which need a fallback. Findings are
folded into the capability fingerprint via canonical_fingerprint's
runtime_baseline input so changes are observable.

Verified against fastmcp == 4.2.11 (MCP SDK 2.4.1) on 2026-12-28; previously
4.2.9 (MCP SDK 2.3.0) on 2026-12-13; 4.0.11 on 2026-10-11; originally spiked
against 3.4.2 on 2026-06-10.
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from typing import Final

#: Capabilities verified working with no fallback required.
VERIFIED: Final[dict[str, str]] = {
    "instructions_field": "FastMCP(instructions=...) is honored.",
    "tool_read_only_hint": "tool(annotations={'readOnlyHint': True}) is honored.",
    "tool_output_schema": "output_schema is auto-derived from the pydantic return type.",
    "resource_uri_templates": "Path templates with `{var}` work.",
    "resource_query_params": (
        "RFC 6570 query-form templates like `cwms://overview/{section}{?detail}` are "
        "accepted, so the plan's `?detail=summary|full` toggle is native — no need for "
        "per-detail URI fallback."
    ),
    "protocol_eras": (
        "One server serves both MCP protocol eras, negotiated per connection: "
        "the sessionless 2026-07-28 revision (server/discover) and the "
        "2025-11-25 initialize handshake. Both were verified end to end; older "
        "handshake revisions the SDK accepts were not separately tested."
    ),
    "subscriptions_listen_disabled": (
        "build_server() removes its own server's subscriptions/listen handler "
        "and bus (leaving the global setting alone), so 2026-07-28 connections advertise no "
        "listChanged/subscribe and subscriptions/listen answers -32601: the "
        "catalog is static, as it was before FastMCP 4.2.5 served listen."
    ),
    "transport_stdio": "transport='stdio' is supported.",
    "transport_streamable_http": "transport='streamable-http' is supported.",
    "tool_error_iserror": (
        "tool failures set protocol isError:true while carrying the structured "
        "{ok:false} envelope in structuredContent. Implemented by returning "
        "ToolResult(is_error=True, content=..., structured_content=<envelope>) — "
        "the additive isError signal that arrived in 3.4.x. (raise ToolError(...) "
        "is NOT used: it makes call_tool() raise and strips structuredContent to "
        "a plain text message.) The {ok:false} envelope remains the stable, "
        "branchable contract; isError is layered on top (#19)."
    ),
}

#: Capabilities that needed a documented fallback.
FALLBACKS: Final[dict[str, str]] = {}

#: Pinned version against which VERIFIED/FALLBACKS were measured.
VERIFIED_AGAINST: Final[str] = "4.2.11"


def installed_fastmcp_version() -> str:
    try:
        return version("fastmcp")
    except PackageNotFoundError:  # pragma: no cover
        return "unknown"


def fastmcp_drift() -> bool:
    """Return True if the installed FastMCP differs from the spike's baseline.

    Surfaced as a runtime diagnostic in the `cwms://capabilities` payload so
    consumers can re-run the spike after upgrades. Neither the installed version
    nor this flag is hashed; the fingerprint folds in `VERIFIED_AGAINST` and the
    sorted `VERIFIED` and `FALLBACKS` keys.
    """
    return installed_fastmcp_version() != VERIFIED_AGAINST


__all__ = [
    "FALLBACKS",
    "VERIFIED",
    "VERIFIED_AGAINST",
    "fastmcp_drift",
    "installed_fastmcp_version",
]
