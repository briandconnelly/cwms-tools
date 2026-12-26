"""MCP resources: capability summary, overview index, overview section bodies.

Resources here are registered on the FastMCP server in `mcp/server.py`. They
deliberately return concise summaries by default — bodies are opt-in via
`?detail=full` or the `cwms_get_overview_section` tool fallback.
"""

from __future__ import annotations

from typing import Any

from cwms_tools import ISSUES_URL
from cwms_tools import __version__ as PKG_VERSION
from cwms_tools.core import deadline, fingerprint, offices, overview
from cwms_tools.core._workarounds import active_workarounds
from cwms_tools.core.errors import ErrorCode
from cwms_tools.core.session import current_config
from cwms_tools.mcp.fastmcp_capabilities import (
    FALLBACKS,
    VERIFIED,
    VERIFIED_AGAINST,
    fastmcp_drift,
    installed_fastmcp_version,
)

SERVER_NAME = "cwms-tools"
SERVER_TITLE = "CWMS Tools — agent-friendly tools for the USACE CWMS Data API"

#: Tool name list — kept here so the capability summary stays in sync with
#: the MCP server registration without importing the server module (which
#: would create an import cycle).
TOOL_INVENTORY: list[str] = [
    "cwms_search_places",
    "cwms_describe_place",
    "cwms_list_parameters",
    "cwms_get_value",
    "cwms_get_values",
    "cwms_get_history",
    "cwms_get_profile",
    "cwms_browse_region",
    "cwms_publishers_for_parameter",
    "cwms_get_overview_section",
    "cwms_list_offices",
]

#: Codes that exist in the enum as planned contract but have no emission path
#: yet. Advertised separately so agents don't write dead branches. Moving a
#: code from reserved to live is additive; it lands in a tool's
#: TOOL_ERROR_CODES entry when wired.
# ghost_location left the reserved list in 0.9.0: the value tools emit it (#96).
RESERVED_ERROR_CODES: list[str] = ["publisher_unavailable"]

#: Per-tool error catalog. The codes each tool can return as `error.code`, so an
#: agent can branch per tool instead of against the global enum. Curated from the
#: actual emission paths in `core/*`; part of the capability fingerprint (folded
#: into each tool's definition in `mcp/contract.py`). All CDA-hitting tools can
#: return `upstream_error`/`rate_limited`; office-scoped tools reach the NW-stub
#: guard (`ghost_office`).
TOOL_ERROR_CODES: dict[str, list[str]] = {
    "cwms_search_places": [
        "ghost_office",
        "invalid_cursor",
        "invalid_field",
        "rate_limited",
        "upstream_error",
        "usage_error",
    ],
    "cwms_describe_place": [
        "ghost_office",
        "invalid_field",
        "not_found",
        "rate_limited",
        "upstream_error",
    ],
    "cwms_list_parameters": [
        "ghost_office",
        "invalid_field",
        "not_found",
        "rate_limited",
        "upstream_error",
    ],
    "cwms_browse_region": [
        "ghost_office",
        "invalid_cursor",
        "invalid_field",
        "rate_limited",
        "upstream_error",
        "usage_error",
    ],
    "cwms_get_value": [
        "ghost_location",
        "ghost_office",
        "invalid_field",
        "not_found",
        "rate_limited",
        "upstream_error",
    ],
    "cwms_get_history": [
        "ghost_location",
        "ghost_office",
        "invalid_field",
        "not_found",
        "rate_limited",
        "upstream_error",
        "usage_error",
    ],
    # Per-sensor read failures degrade into the profile rows' `error` field
    # rather than failing the call, so only catalog-level failures (plus the
    # up-front window_hours validation, `invalid_field`) surface here. An empty profile under a
    # parent id absent from the catalog is `not_found` (#163).
    "cwms_get_profile": [
        "ghost_office",
        "invalid_field",
        "not_found",
        "rate_limited",
        "upstream_error",
    ],
    # Per-office failures are absorbed into coverage.offices_error_skipped rather
    # than failing the call, so this tool returns a result (with coverage) instead
    # of an error.code in normal operation. The exceptions: the per-call deadline
    # passing in the executor queue (`upstream_error`, #286), and an explicit `offices`
    # list in which every code fails validation raises — `ghost_office` (with a
    # rollup repair) if any code is an NW district stub (#183), else
    # `invalid_field` (#163).
    "cwms_publishers_for_parameter": ["ghost_office", "invalid_field", "upstream_error"],
    # Reads fail per item, in `results[].error` with the codes of `cwms_get_value`; only a
    # malformed request fails the call, before anything is read (#300).
    "cwms_get_values": ["invalid_field"],
    "cwms_get_overview_section": ["invalid_field", "not_found", "usage_error"],
    # offices_payload() degrades upstream fetch / cache failures to the documented
    # fallback slice with partial: true; the only producer error path is the per-call
    # deadline (executor queue past its budget, #220), reported as upstream_error.
    # `invalid_field` is any argument passed to this argument-less tool (#285).
    "cwms_list_offices": ["invalid_field", "upstream_error"],
}

# Every tool uses the same internal-error boundary.
for _codes in TOOL_ERROR_CODES.values():
    _codes.append("wrapper_bug")

#: Per-tool latency class (local | cached | network | slow). `slow` flags paths
#: that routinely exceed ~1s: the levels-classified value path and the
#: potentially 400k-point history pull. `cwms_get_value` is `network` for the
#: default fast path; its `--with-status` path (big offices often hit the
#: 8 s cap) is documented in the tool description and `level_lookup_status`.
TOOL_LATENCY: dict[str, str] = {
    "cwms_search_places": "network",
    "cwms_describe_place": "network",
    "cwms_list_parameters": "network",
    "cwms_get_value": "network",
    "cwms_get_values": "slow",
    "cwms_get_history": "slow",
    "cwms_get_profile": "slow",
    "cwms_browse_region": "network",
    "cwms_publishers_for_parameter": "network",
    "cwms_get_overview_section": "local",
    "cwms_list_offices": "cached",
}

#: Resource inventory — also kept here for the capability summary. Only resources
#: actually registered on `build_server()` belong here, otherwise the capability
#: summary advertises endpoints that 404 (Codex review M9 #4). `cwms://offices`
#: (office-code discovery) is now registered. The companion `cwms://parameters`
#: is still deferred — tracked separately (different data semantics, cache
#: behavior, and payload size).
#:
#: `error_codes` mirrors `TOOL_ERROR_CODES` for the resource-side JSON-RPC
#: carrier (`error.data.machine_code`) — part of the capability fingerprint
#: (folded in directly since `canonical_fingerprint()` hashes this list), so a
#: change to a resource's error contract (e.g. #64's `section_not_found`/
#: `chunk_not_found` -> `not_found` unification) is a fingerprint-bumping change.
RESOURCE_INVENTORY: list[dict[str, Any]] = [
    {"uri": "cwms://capabilities", "mime_type": "application/json", "error_codes": []},
    {"uri": "cwms://offices", "mime_type": "application/json", "error_codes": ["upstream_error"]},
    {"uri": "cwms://overview", "mime_type": "application/json", "error_codes": []},
    {
        "uri": "cwms://overview/{section_id}{?detail}",
        "mime_type": "application/json",
        "error_codes": ["not_found"],
    },
    {
        "uri": "cwms://overview/{section_id}/chunk/{chunk_id}",
        "mime_type": "application/json",
        "error_codes": ["not_found"],
    },
]

#: NW Division district stubs publish no operational data in CDA; data lands at
#: the regional rollups instead. Surfaced in the `cwms://offices` guidance block
#: and used to build the `ghost_office` same-tool retry repair (#69). Canonical
#: home is `core.offices`; re-exported here for existing importers of this name.
NW_ROLLUP_TARGETS = offices.NW_ROLLUP_TARGETS


ISSUE_REPORTING = (
    "A defect in cwms-tools itself is a malformed envelope, a repair hint that "
    "cannot be followed, a response that contradicts its outputSchema, or a "
    "tool handler that raises an unexpected exception instead of returning "
    "the {ok: false} envelope. Not a defect: an argument rejected as "
    "invalid_field (see error_handling), "
    "a ghost record or NW district stub (expected CDA shape, answered by the "
    "repair hint), a CDA outage or 5xx correctly reported as upstream_error, a "
    "rate_limited reply, or a cwms-python bug already listed in "
    "active_workarounds. Offer issues_url to the user with the symbolic "
    "error code (a tool failure's error.code, a resource-read failure's "
    "error.data.machine_code), request_id, fingerprint, and version rather "
    "than filing unasked. The tracker is public."
)


def capability_contract_payload() -> dict[str, Any]:
    """Static, non-circular agent-facing capability prose (#71).

    This is the subset of `capabilities_payload()` that is fixed by the code
    (not runtime config) and does not embed the fingerprint itself — so it can
    safely feed `canonical_fingerprint()` without recursion. Excluded on
    purpose: `fingerprint`/`fingerprint_scope` (the hash we're computing),
    `prerequisites.api_root`/`user_agent` and the `fastmcp` diagnostics block
    (runtime-resolved, not source-controlled prose), and `active_workarounds`
    (environment-detected, not agent-selection guidance). `compute()` hashes
    `api_root`, `user_agent` and the workarounds separately. A prose rewrite to
    anything below — e.g. `does_not` or `error_handling` — changes what an
    agent decides to do next, so it must move the fingerprint.
    """
    return {
        "name": SERVER_NAME,
        "title": SERVER_TITLE,
        "description": (
            "Read-only tools for the USACE Corps Water Management System "
            "(CWMS) Data API. Returns task-completing answers — a current "
            "value with status context, a place description with project "
            "metadata when available, an office-scoped catalog browse — "
            "instead of mirroring the underlying REST endpoints."
        ),
        "does_not": [
            "Write, store, or delete any CWMS data.",
            "Read the CDA forecast endpoints (specs, instances).",
            "Verify that a selected timeseries is observed data (see data_provenance).",
            "Serve USGS, NOAA, or any non-CWMS data sources.",
            "Decode DSS or XML forecast file attachments.",
            "Pre-warm caches or scan the catalog in the background.",
        ],
        "first_call": {
            # `requires` is scoped to the place-specific tools; discovery has
            # its own, looser prerequisites (#171 review).
            "applies_to": [
                "cwms_describe_place",
                "cwms_list_parameters",
                "cwms_get_value",
                "cwms_get_history",
                "cwms_get_profile",
            ],
            "requires": ["office", "name"],
            "discovery": (
                "cwms_search_places needs only `query` (a name fragment); `office` "
                "is optional and it takes no `name`. Use it to get office + catalog id."
            ),
            "office": (
                "USACE office code, case-insensitive (cwms://offices; NW Division uses NWDM/NWDP)."
            ),
            "name": (
                "Case-sensitive catalog id (FOSS, not 'Foss' or 'Foss Lake'); "
                "from cwms_search_places."
            ),
            "parameter": "Case-sensitive code (Elev, Flow-In); from cwms_list_parameters.",
            "typical_chain": [
                "cwms_search_places",
                "cwms_describe_place | cwms_list_parameters",
                "cwms_get_value | cwms_get_history",
            ],
            "one_shot": "cwms_get_value",
            "several_places": (
                "cwms_get_values: up to 25 items, each with its own `office`, `name` and "
                "`parameter`, and its own result."
            ),
            "not_available": "Forecast endpoints and attachments (see does_not, data_provenance).",
        },
        "data_provenance": (
            "cwms_get_value, cwms_get_values, cwms_get_history and cwms_get_profile read an "
            "ordinary timeseries chosen by parameter and publisher rank. On all but "
            "cwms_get_profile, `ts_id_alternatives_count` counts the other series that "
            "matched, and passing `ts_id` reads exactly that one or fails. CWMS can store "
            "computed or forecast values in such a series, and its provenance is not "
            "verified here: check the returned ts_id (its type and version segments) "
            "and publisher before calling a value observed. On cwms_get_profile, "
            "ts_id needs detail=full."
        ),
        "protocol": {
            "verified_revisions": ["2026-07-28", "2025-11-25"],
            "transports": ["stdio", "streamable-http"],
            "negotiation": (
                "Per connection, on either transport: 2026-07-28 is sessionless "
                "(server/discover), 2025-11-25 uses the initialize handshake. Older "
                "handshake revisions are not tested."
            ),
        },
        "fingerprint_covers": (
            "More than schemas, despite the `fingerprint_scope` name. Included: tool and "
            "resource definitions with their descriptions, error codes, the server "
            "instructions, the static guidance in this resource and in cwms://offices, the "
            "bundled overview document, the CLI contract, the cwms-tools and cwms-python "
            "versions, the FastMCP version this release was verified against, active "
            "workarounds, and deployment settings (API root, User-Agent, connection pool "
            "size, whether an operator email is set). Not included: CWMS data, cache "
            "contents, timeout overrides, and the installed FastMCP version. Two "
            "deployments of one release can therefore differ."
        ),
        "read_only_hint": (
            "readOnlyHint is true on every tool: none changes CWMS data. Tools that read "
            "CWMS may still create or update this server's own on-disk cache of catalogs, "
            "place metadata, offices and levels. Timeseries values are not cached."
        ),
        "call_deadline": {
            "default_seconds": deadline.DEFAULT_DEADLINE_S,
            "env": "CWMS_TOOLS_DEADLINE",
            "applies_to": (
                "Each call to a tool that reads CWMS, and each cwms://offices read: queueing, "
                "requests and retries together. Not cwms_get_overview_section, which is "
                "local. The operator may have changed the default."
            ),
            "on_expiry": (
                "Usually `upstream_error` with `temporary: true` and a `retry_after_ms`. "
                "Tools that report partial results may return those instead."
            ),
        },
        "pagination": (
            "cwms_search_places and cwms_browse_region return `next_cursor` while "
            "`has_more` is true. A cursor has no fixed expiry and stores no rows: each call "
            "rebuilds the result, from cached catalogs when they are fresh. Repeat the "
            "original arguments with `cursor` added (`limit` and `detail` may change); a "
            "search cursor keeps the offices page one searched. The call returns "
            "`invalid_cursor` if the query or filters differ, if the rebuilt result has "
            "different places or a different order (in a search over many offices, one "
            "failing or recovering between pages can cause this), or if such a search needs "
            "more uncached catalogs than one call may read. Restart without `cursor`. If the "
            "result cannot be rebuilt, the call returns that failure instead, such as "
            "`upstream_error`. Changes that keep the same places in the same order are not "
            "detected."
        ),
        # Latency class is agent-selection guidance same as description/error
        # codes: a tool moving from cached/local to network/slow changes
        # whether an agent should call it eagerly, so it must move the
        # fingerprint too (Codex review of #71).
        "tool_latency": TOOL_LATENCY,
        "auth": "None. The CWMS Data API's read endpoints are public.",
        "error_codes": sorted(c.value for c in ErrorCode if c.value not in RESERVED_ERROR_CODES),
        "error_codes_reserved": list(RESERVED_ERROR_CODES),
        "error_handling": {
            "tools": (
                "Tool failures (invalid arguments, not-found, ghost-office, usage "
                "errors, upstream errors) return the in-band "
                "envelope {ok: false, error: {...}} in structuredContent AND set "
                "protocol isError:true. Discriminate on the `ok` field, which every tool "
                "result carries — that is the "
                "stable, branchable contract across MCP clients; isError is an additive "
                "signal layered on top, not the discriminator. A missing, unknown, "
                "wrong-type or out-of-enum argument is `invalid_field`: `message` names "
                "the rejected arguments (five at most, then a count), `details` describes "
                "the first. Only a call "
                "to an unknown tool, or a malformed request, is a plain protocol "
                "error without the envelope. The error object's full field "
                "set is documented in the error branch of each tool's outputSchema; "
                "key repair fields: code, message, details (field, value, reason), "
                "repair (next_step, tool, arguments, alternative, message), temporary, "
                "retry_after_ms, rate_limit_remaining, request_id, protocol_request_id, "
                "source. Success responses that suggest a next call use the same repair "
                "shape: `repair_hint` on cwms_search_places (`message` always set) and "
                "`repair` on cwms_publishers_for_parameter; call `tool` with `arguments` "
                "either way. One exception: `parameter_suggestions` on both tools "
                "is a bare list of similar published codes (advisory alternatives, not "
                "corrections); to use one, re-call with it as `parameter`."
            ),
            "value_echo": (
                "`details.value` repeats numbers, timestamps that parsed, and ids or "
                "codes that were looked up and not found (office, name, parameter, "
                "state, section). Text that failed parsing or validation (a timestamp, "
                "cursor, enum value or wrong-type argument) is never echoed, because it "
                "could be anything; `value` is then omitted and `details.field` names the "
                "argument. An unknown argument is named only if its name is short and plain "
                "(letters and underscores). A same-tool `repair` repeats your "
                "other arguments as sent."
            ),
            "level_lookup_status": (
                "With `with_status`, `partial` means some applicable levels did not "
                "resolve: `status_class` is `unknown` (never a reassuring class from "
                "incomplete data), `thresholds_active` keeps the resolved ones and "
                "`thresholds_unresolved` lists `{level_id, reason}` for the rest, with "
                "`value`/`unit` when a level was read but not comparable. "
                "`unresolved`: levels apply but none could be compared, because "
                "a unit is missing or differs from the value's (reason `unit_mismatch`; "
                "units are never converted). "
                "`no_levels`: the listing succeeded, nothing resolved and no read failed "
                "upstream; retrying will not change it. `lookup_failed`: the listing "
                "failed or was incomplete (never cached; unlike `partial`, no level was "
                "evaluated), or nothing resolved and at least one read failed (even beside "
                "non-numeric levels); `level_lookup_temporary` (and `temporary` on each "
                "`fetch_failed` entry) says whether a retry may help (true) or the "
                "failure is permanent, e.g. a 404 (false). "
                "With `computed`, `status_class` can still be `unknown`; `status_unknown` "
                "then gives `reason`: `unrecognized_level_crossed` (the value is at or above "
                "the named `levels`, whose names carry no known meaning) or "
                "`no_flood_side_level` (no watch, action or flood level was evaluated, so "
                "nothing supports `nominal`). "
                "Items of cwms_get_values list full level ids instead: `thresholds_crossed` "
                "and `thresholds_not_crossed` for `thresholds_active`, and "
                "`thresholds_unresolved` without reasons; use cwms_get_value for those."
            ),
            "busy": (
                "`level_lookup_status: 'busy'`: other level lookups held every place for the "
                "whole 8 s budget, so this one never started. Retry later."
            ),
            "timed_out_retry": (
                "On `level_lookup_status: 'timed_out'` in a long-lived MCP server, "
                "the levels lookup keeps running in the background and, on successful "
                "completion, the complete levels listing is cached for about 24 h, so "
                "a later `with_status` call often classifies. An incomplete listing "
                "(a failed later page, a repeated or malformed cursor, an exhausted "
                "page budget, a `total` mismatch) is never cached and gives "
                "`lookup_failed`, not `timed_out`. A one-shot CLI process exits and "
                "does not keep the lookup."
            ),
            "resources": (
                "resources/read failures surface as JSON-RPC errors carrying the "
                "SAME ErrorEnvelope tool failures use in error.data, with only two "
                "renames (code->machine_code, message->human_message, since native "
                "code/message already occupy those keys), plus `uri` naming the "
                "resource that was not found (SEP-2164; JSON-RPC code -32602) — no "
                "separate resource-side vocabulary, and no `recoverable` flag."
            ),
            "code_lists": (
                "error_codes lists codes an MCP tool can emit today; error_codes_reserved "
                "are codes with no MCP emission path yet; tool_error_codes maps each tool to "
                "the subset it can return."
            ),
        },
        "response_shape": (
            "Optional fields are omitted from responses instead of being sent "
            "as null; treat a missing key as null. Exceptions, sent as explicit nulls: "
            "`value` and `timestamp` on a `cwms_get_value` reading, a history point and a "
            "profile sensor (a `cwms_get_values` item omits them); history's `summary` when "
            "no point is numeric; `retry_after_ms` on every error, null when no delay is "
            "known or `temporary` is false; and nulls inside upstream records passed "
            "through (`location`, `project`, `locks`, `raw`). A null `value` means no value, "
            "unless the same reading has "
            "`malformed: true` (history: the upstream value was not a finite number) or "
            "`error` (profile: that sensor could not be read). Measurements are rounded "
            "to six significant figures, inside upstream records too; coordinates and costs "
            "are not."
        ),
        "deprecations": [],
        "deprecation_policy": (
            "Deprecated tools, resources, and error codes remain discoverable "
            "for at least one release at the same major version with an entry "
            "here naming the replacement and the removal version. Removal "
            "bumps the fingerprint. Entry shape: "
            "{name, kind, replacement, removed_in}."
        ),
        "completions": {
            "supported": False,
            "reason": (
                "The installed FastMCP exposes no completion handler; the overview index "
                "is the discovery path for resource-template variables."
            ),
            "discover_section_ids_via": "cwms://overview",
        },
        "discovery_hint": (
            "For the bundled CWMS orientation document, read "
            "`cwms://overview` (an index of sections) and then either "
            "`cwms://overview/{section_id}` or `cwms_get_overview_section` "
            "for a specific section. Both honor `detail=summary|full`. Without resource "
            "support, that tool with `section_id='capabilities'` returns this summary "
            "(the main keys, or everything at `detail=full`)."
        ),
        # Where a defect in cwms-tools itself goes, and how to tell one from an
        # upstream condition. Agent-facing guidance like `error_handling`, so it
        # is fingerprinted (#155).
        "issues_url": ISSUES_URL,
        "issue_reporting": ISSUE_REPORTING,
    }


def capabilities_payload() -> dict[str, Any]:
    """Build the structured capability summary served at `cwms://capabilities`.

    Per `agent-friendly-mcp` §2: states what the server does, what it does
    NOT do, prerequisites, the capability fingerprint (with scope), the tool
    and resource inventories, the FastMCP capability verdict, and the active
    workarounds. A single-read should be enough for an agent to plan against.

    The fingerprint comes from `canonical_fingerprint()` — the same value the
    CLI `fingerprint` command and every tool response's `source.fingerprint`
    report — so a client can cache by it across surfaces.
    """
    # Lazy import: contract imports this module for RESOURCE_INVENTORY.
    from cwms_tools.mcp.contract import canonical_fingerprint  # noqa: PLC0415

    cfg = current_config()
    fp = canonical_fingerprint()
    contract = capability_contract_payload()
    return {
        "name": contract["name"],
        "title": contract["title"],
        "version": PKG_VERSION,
        "fingerprint": fp,
        "fingerprint_scope": fingerprint.FINGERPRINT_SCOPE,
        "fingerprint_covers": contract["fingerprint_covers"],
        "description": contract["description"],
        "does_not": contract["does_not"],
        "first_call": contract["first_call"],
        "data_provenance": contract["data_provenance"],
        "protocol": contract["protocol"],
        "read_only_hint": contract["read_only_hint"],
        "call_deadline": contract["call_deadline"],
        "pagination": contract["pagination"],
        "prerequisites": {
            "auth": contract["auth"],
            "api_root": cfg.api_root,
            "user_agent": cfg.user_agent,
        },
        "tools": TOOL_INVENTORY,
        "tool_error_codes": TOOL_ERROR_CODES,
        "tool_latency": contract["tool_latency"],
        "resources": RESOURCE_INVENTORY,
        "error_codes": contract["error_codes"],
        "error_codes_reserved": contract["error_codes_reserved"],
        "error_handling": contract["error_handling"],
        "response_shape": contract["response_shape"],
        "deprecations": contract["deprecations"],
        "deprecation_policy": contract["deprecation_policy"],
        "active_workarounds": active_workarounds(),
        "completions": contract["completions"],
        "fastmcp": {
            "installed_version": installed_fastmcp_version(),
            "verified_against": VERIFIED_AGAINST,
            "drift": fastmcp_drift(),
            "verified": list(VERIFIED.keys()),
            "fallbacks": list(FALLBACKS.keys()),
        },
        "discovery_hint": contract["discovery_hint"],
        "issues_url": contract["issues_url"],
        "issue_reporting": contract["issue_reporting"],
    }


#: `cwms_get_overview_section` section id that returns the capability summary, for
#: clients without resource support (#307). Not a section of the overview document.
CAPABILITIES_SECTION = "capabilities"

#: What that section keeps at `detail=summary`: what an agent needs to choose a call and
#: act on its result. The rest is mostly long prose; `omitted` names it.
_CAPABILITIES_SUMMARY_KEYS = (
    "name",
    "version",
    "fingerprint",
    "description",
    "does_not",
    "first_call",
    "call_deadline",
    "pagination",
    "tool_error_codes",
    "tool_latency",
    "issues_url",
)


def capabilities_section_payload(*, full: bool) -> dict[str, Any]:
    """`cwms://capabilities` as a tool section: all of it, or the keys used most."""
    everything = capabilities_payload()
    if full:
        return {"section_id": CAPABILITIES_SECTION, "capabilities": everything}
    return {
        "section_id": CAPABILITIES_SECTION,
        "capabilities": {k: everything[k] for k in _CAPABILITIES_SUMMARY_KEYS},
        "omitted": [k for k in everything if k not in _CAPABILITIES_SUMMARY_KEYS],
    }


def offices_payload() -> dict[str, Any]:
    """Build the `cwms://offices` directory served for office-code discovery.

    The `office` argument on every CDA-hitting tool expects a USACE office
    code; without this resource those codes are out-of-band knowledge. The
    payload lists every office (name, long name, type, reporting parent) plus
    the NW regional-rollup guidance — the main trap the resource exists to
    prevent (query NWDM/NWDP, not the NWO/NWK/NWS/NWP/NWW district stubs).

    Backed by `core.offices.list_offices` (cached 7 days). On a degraded cold
    start — no cache, upstream unreachable — it returns the documented
    fallback slice with `partial: true` rather than failing the read.
    """
    records, used_fallback = offices.list_offices()
    return {
        "count": len(records),
        "offices": records,
        "guidance": offices.static_guidance(),
        "partial": used_fallback,
    }


def overview_index_payload() -> dict[str, Any]:
    """Lightweight overview index — summaries only, no bodies."""
    sections = overview.all_sections()
    return {
        "document_sha256": overview.document_sha256(),
        "sections": [
            {
                "section_id": s.section_id,
                "title": s.title,
                "summary": s.summary,
                "size_bytes": s.size_bytes,
                "sha256": s.sha256,
                "chunk_count": s.chunk_count(),
            }
            for s in sections
        ],
    }


def overview_section_payload(
    section_id: str,
    *,
    detail: str = "summary",
) -> dict[str, Any] | None:
    """Section body keyed by stable slug.

    `detail=summary` returns the digest plus chunk metadata only.
    `detail=full` returns the body (or its first chunk if chunked).
    """
    section = overview.get_section(section_id)
    if section is None:
        return None
    chunks = section.chunks()
    payload: dict[str, Any] = {
        "section_id": section.section_id,
        "title": section.title,
        "summary": section.summary,
        "size_bytes": section.size_bytes,
        "sha256": section.sha256,
        "chunks": [
            {
                "chunk_id": c.chunk_id,
                "byte_range": list(c.byte_range),
                "sha256": c.sha256,
                "has_more": c.has_more,
            }
            for c in chunks
        ],
    }
    if detail == "full":
        # Return the body inline only if the section fits in a single chunk.
        # Multi-chunk sections force the agent to fetch chunk-by-chunk so
        # we don't ship megabytes through a single tool/resource read.
        if len(chunks) == 1:
            payload["body"] = section.body
        else:
            payload["body"] = chunks[0].text
            payload["next_chunk_id"] = chunks[1].chunk_id if len(chunks) > 1 else None
    return payload


def overview_chunk_payload(section_id: str, chunk_id: str) -> dict[str, Any] | None:
    """Fetch one chunk of a section body by stable chunk id.

    `title` and `summary` are the section's; `next_chunk_id` is present only when
    `has_more` is true.
    """
    section = overview.get_section(section_id)
    if section is None:
        return None
    chunks = section.chunks()
    index = next((i for i, c in enumerate(chunks) if c.chunk_id == chunk_id), None)
    if index is None:
        return None
    chunk = chunks[index]
    payload: dict[str, Any] = {
        "section_id": section.section_id,
        "title": section.title,
        "summary": section.summary,
        "chunk_id": chunk.chunk_id,
        "byte_range": list(chunk.byte_range),
        "sha256": chunk.sha256,
        "has_more": chunk.has_more,
        "body": chunk.text,
    }
    if chunk.has_more:
        payload["next_chunk_id"] = chunks[index + 1].chunk_id
    return payload


__all__ = [
    "NW_ROLLUP_TARGETS",
    "RESERVED_ERROR_CODES",
    "RESOURCE_INVENTORY",
    "SERVER_NAME",
    "SERVER_TITLE",
    "TOOL_ERROR_CODES",
    "TOOL_INVENTORY",
    "TOOL_LATENCY",
    "capabilities_payload",
    "capability_contract_payload",
    "offices_payload",
    "overview_chunk_payload",
    "overview_index_payload",
    "overview_section_payload",
]
