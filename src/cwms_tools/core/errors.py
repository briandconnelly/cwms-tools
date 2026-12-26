"""Unified error envelope shared across MCP tools, MCP resources, and the CLI.

The symbolic `code` field is the authoritative branch key for agents; numeric
exit codes (CLI) and JSON-RPC error data (MCP resources) derive from it. All
error codes appearing here are part of the capability fingerprint, so changes
must be intentional.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from enum import StrEnum
from typing import Any, ClassVar
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from cwms_tools.core._compact import CompactDumpMixin


class ErrorCode(StrEnum):
    """All error codes the server can emit. Part of the capability fingerprint.

    Codes not yet wired to an emission path are advertised as reserved — see
    RESERVED_ERROR_CODES in cwms_tools.mcp.resources.
    """

    GHOST_LOCATION = "ghost_location"
    GHOST_OFFICE = "ghost_office"
    INVALID_CURSOR = "invalid_cursor"
    PUBLISHER_UNAVAILABLE = "publisher_unavailable"
    NOT_FOUND = "not_found"
    INVALID_FIELD = "invalid_field"
    RATE_LIMITED = "rate_limited"
    UPSTREAM_ERROR = "upstream_error"
    WRAPPER_BUG = "wrapper_bug"
    USAGE_ERROR = "usage_error"


# CLI exit-code map (numeric → ErrorCode). Per agent-friendly-cli §"Errors And Exit Codes".
_EXIT_CODE_MAP: dict[ErrorCode, int] = {
    ErrorCode.USAGE_ERROR: 2,
    ErrorCode.INVALID_CURSOR: 2,
    ErrorCode.NOT_FOUND: 3,
    ErrorCode.GHOST_LOCATION: 12,
    ErrorCode.GHOST_OFFICE: 12,
    ErrorCode.PUBLISHER_UNAVAILABLE: 3,
    ErrorCode.INVALID_FIELD: 2,
    ErrorCode.RATE_LIMITED: 6,
    ErrorCode.UPSTREAM_ERROR: 9,
    ErrorCode.WRAPPER_BUG: 11,
}


def exit_code_for(code: ErrorCode) -> int:
    """Map a symbolic error code to the CLI numeric exit code."""
    return _EXIT_CODE_MAP.get(code, 1)


#: Producer-internal `field` names that don't match the callable parameter
#: name on either surface (MCP tool arg / CLI flag) an agent would retry
#: with. Core producers (`core/catalog.py`, `core/locations.py`, ...) are
#: free to use whatever internal name makes sense for their own domain
#: (e.g. `office_id`, the CDA field name); this map translates to the
#: surface-facing name ONLY at output boundaries (`mcp.tools.error_ref`,
#: `cli.render.emit_error`) so mechanical field-level repair retries with a
#: name the call actually accepts (#68). Core-level tests may still assert
#: the untranslated internal name.
_FIELD_SURFACE_NAMES: dict[str, str] = {
    "office_id": "office",
}


def surface_field_name(field: str | None) -> str | None:
    """Translate a producer-internal `field` name to its surface parameter name."""
    if field is None:
        return field
    return _FIELD_SURFACE_NAMES.get(field, field)


class ErrorDetails(CompactDumpMixin, BaseModel):
    """Field-level diagnostic detail for a failure.

    Only ever constructed when at least one member is meaningful (see
    `CwmsToolsError.of`) — an envelope with nothing field-specific to say
    carries `details: None`, never an empty object. Enforced both at
    construction and on later assignment (`validate_assignment=True`), so a
    direct `ErrorDetails()`/`ErrorDetails(**{})`, or an in-place mutation
    (e.g. `stamp_envelope`/`rewrite_error_field`) that would zero out the
    last remaining member, can't reintroduce the empty-object shape the wire
    contract forbids.
    """

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    field: str | None = None
    value: Any | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def _require_at_least_one_member(self) -> ErrorDetails:
        if self.field is None and self.value is None and self.reason is None:
            raise ValueError("ErrorDetails requires at least one of field/value/reason.")
        return self


class RepairHint(CompactDumpMixin, BaseModel):
    """Next call: `tool` with `arguments`."""

    # One shape for every repair (#177): the error envelope's `repair`, the
    # success-side `repair_hint` on `cwms_search_places` and `repair` on
    # `cwms_publishers_for_parameter`. Field descriptions live in comments, not
    # `Field(description=...)`: this schema is inlined into success-branch
    # output schemas, where every description is paid for in `tools/list`; the
    # error branch uses the hand-authored `COMPACT_ERROR_SCHEMA` instead.
    model_config = ConfigDict(extra="forbid")

    # Short stable slug naming the corrective action; the branch key.
    next_step: str
    # The MCP tool / CLI command to call next.
    tool: str
    # Arguments for the next call, resendable verbatim. Required: an empty
    # dict still serializes (only None is stripped), so it is always sent.
    arguments: dict[str, Any]
    # Free-form fallback action when no single tool call fully recovers.
    alternative: str | None = None
    # Why the call is suggested and when following it is optional.
    message: str | None = None


@dataclass(frozen=True)
class RepairIntent:
    """Internal, surface-agnostic repair: retry the SAME operation with these overrides.

    Core producers know what to change (`{"parameter": "Elev"}`, `{"name":
    "FOSS"}`) but not which surface call failed or what its other arguments
    were; the surface boundary (`mcp.tools._safe`, `cli.render.attach_repair_intent`)
    merges `overrides` into its own wire-format arguments and emits a public
    `RepairHint`. Never serialized: the envelope's `repair` stays a
    self-contained generic fallback for callers that cannot resolve intents.
    """

    next_step: str
    overrides: dict[str, Any]
    alternative: str | None = None


def without_stale_ts_id(
    args: dict[str, Any], overrides: dict[str, Any]
) -> tuple[dict[str, Any], str | None]:
    """`(args, message)`: drop an exact `ts_id` that the overrides contradict (#295).

    A `ts_id` spells out its location and parameter, so a retry under another `name` or
    `parameter` could only fail with it. The message says so, because the retry then
    selects a series automatically. An office change keeps it: the id stays checkable.
    """
    if "ts_id" not in args or not overrides.keys() & {"name", "parameter"}:
        return args, None
    return (
        {k: v for k, v in args.items() if k != "ts_id"},
        "`ts_id` is left out because it names a different series; the retry selects one.",
    )


def resolve_repair_intent(intent: RepairIntent, *, tool: str, args: dict[str, Any]) -> RepairHint:
    """Public same-tool retry hint: the caller's wire args with the intent's overrides applied."""
    kept, message = without_stale_ts_id(args, intent.overrides)
    return RepairHint(
        next_step=intent.next_step,
        tool=tool,
        arguments={**kept, **intent.overrides},
        alternative=intent.alternative,
        message=message,
    )


class SourceInfo(CompactDumpMixin, BaseModel):
    """Provenance: which endpoint(s) were called, fingerprint, any active workaround."""

    model_config = ConfigDict(extra="forbid")

    endpoints_called: list[str] = Field(default_factory=list)
    fingerprint: str | None = None
    workaround: str | None = None


class ErrorEnvelope(CompactDumpMixin, BaseModel):
    """The structured error payload returned by every tool and CLI command on failure.

    Wire shape matches the `agent-friendly-mcp` skill's contract checklist
    §"Failure Recovery" (`details`/`temporary`/`repair.next_step`) so a single
    parser handles MCP and CLI errors.
    """

    # Always sent beside `temporary`: null means "no known delay" (#285).
    _keep_null: ClassVar[frozenset[str]] = frozenset({"retry_after_ms"})
    model_config = ConfigDict(extra="forbid")

    code: ErrorCode
    message: str
    details: ErrorDetails | None = None
    repair: RepairHint | None = None
    temporary: bool = False
    retry_after_ms: int | None = None
    rate_limit_remaining: int | None = None
    request_id: str = Field(default_factory=lambda: uuid4().hex)
    protocol_request_id: str | None = Field(
        default=None,
        description=(
            "The JSON-RPC request id of the tools/call that produced this error, "
            "when the server runtime exposes it. Use to correlate with client-side "
            "logs; `request_id` remains the server-generated correlation id."
        ),
    )
    # Provenance lives solely under `source` (mirroring the success-side #70
    # decision to keep endpoint provenance in one nested place, not also flat).
    source: SourceInfo = Field(default_factory=SourceInfo)

    @model_validator(mode="after")
    def _no_delay_unless_temporary(self) -> ErrorEnvelope:
        """A delay on a failure that will not clear would invite a pointless retry."""
        if not self.temporary:
            self.retry_after_ms = None
        return self


#: `Retry-After` values are capped at one day when parsed.
_MAX_RETRY_AFTER_S = 86_400


def retry_after_ms_from_response(response: Any) -> int | None:
    """Parse a `Retry-After` header into milliseconds, or None.

    Accepts the two RFC 9110 forms: delta-seconds (e.g. `Retry-After: 30`) and
    an HTTP-date. Duck-types the response so this module stays decoupled from
    `requests`. A date in the past clamps to 0; anything over a day is capped at one day.
    """
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    raw = headers.get("Retry-After")
    if not raw:
        return None
    raw = str(raw).strip()
    if raw.isascii() and raw.isdigit():
        # Cap before converting: an absurd value must not overflow a later float
        # division, or hit Python's int-string length limit.
        digits = raw.lstrip("0") or "0"  # zero-padded values ("0000000001") are small
        seconds = _MAX_RETRY_AFTER_S if len(digits) > 9 else min(int(digits), _MAX_RETRY_AFTER_S)
        return seconds * 1000
    try:
        when = parsedate_to_datetime(raw)
    except (TypeError, ValueError, OverflowError):
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    delta_ms = int((when - datetime.now(UTC)).total_seconds() * 1000)
    return min(max(0, delta_ms), _MAX_RETRY_AFTER_S * 1000)


def upstream_error_from_status(
    status: int | None,
    *,
    endpoint: str,
    message: str,
    retry_after_ms: int | None = None,
) -> CwmsToolsError:
    """Classify an upstream HTTP failure by status code.

    - 404 → NOT_FOUND (not temporary)
    - 429 → RATE_LIMITED (temporary; carries `retry_after_ms` when known)
    - other 4xx → UPSTREAM_ERROR (not temporary)
    - 5xx and unknown → UPSTREAM_ERROR (temporary; carries `retry_after_ms` when known)

    Callers that already have an upstream exception (e.g. `cwms.api.ApiError`)
    pull `exc.response.status_code` off it and pass it in, plus
    `retry_after_ms_from_response(exc.response)` for the 429 path. Keeps this
    module decoupled from any specific upstream client.
    """
    if status == 404:
        return CwmsToolsError.of(
            ErrorCode.NOT_FOUND,
            message,
            endpoints_called=[endpoint],
            temporary=False,
        )
    if status == 429:
        return CwmsToolsError.of(
            ErrorCode.RATE_LIMITED,
            message,
            endpoints_called=[endpoint],
            temporary=True,
            retry_after_ms=retry_after_ms,
            reason=(
                "Upstream rate limit hit. Wait retry_after_ms (when set) before "
                "retrying; reduce request fan-out via CWMS_TOOLS_WORKERS."
            ),
        )
    if isinstance(status, int) and 400 <= status < 500:
        return CwmsToolsError.of(
            ErrorCode.UPSTREAM_ERROR,
            message,
            endpoints_called=[endpoint],
            temporary=False,
        )
    return CwmsToolsError.of(
        ErrorCode.UPSTREAM_ERROR,
        message,
        endpoints_called=[endpoint],
        temporary=True,
        retry_after_ms=retry_after_ms,
    )


class CwmsToolsError(Exception):
    """Base exception carrying an `ErrorEnvelope`. Raised by `core/*`; caught at adapters."""

    def __init__(
        self, envelope: ErrorEnvelope, *, repair_intent: RepairIntent | None = None
    ) -> None:
        super().__init__(envelope.message)
        self.envelope = envelope
        self.repair_intent = repair_intent

    @classmethod
    def of(
        cls,
        code: ErrorCode,
        message: str,
        *,
        field: str | None = None,
        value: Any | None = None,
        reason: str | None = None,
        repair: RepairHint | None = None,
        repair_intent: RepairIntent | None = None,
        temporary: bool = False,
        retry_after_ms: int | None = None,
        rate_limit_remaining: int | None = None,
        endpoints_called: list[str] | None = None,
        workaround: str | None = None,
    ) -> CwmsToolsError:
        details = (
            ErrorDetails(field=field, value=value, reason=reason)
            if field is not None or value is not None or reason is not None
            else None
        )
        envelope = ErrorEnvelope(
            code=code,
            message=message,
            details=details,
            repair=repair,
            temporary=temporary,
            retry_after_ms=retry_after_ms,
            rate_limit_remaining=rate_limit_remaining,
            source=SourceInfo(
                endpoints_called=endpoints_called or [],
                workaround=workaround,
            ),
        )
        return cls(envelope, repair_intent=repair_intent)


def unexpected_wrapper_error() -> CwmsToolsError:
    """Represent an internal failure without exposing its details."""
    return CwmsToolsError.of(
        ErrorCode.WRAPPER_BUG, "cwms-tools could not complete the request due to an internal error."
    )


__all__ = [
    "CwmsToolsError",
    "ErrorCode",
    "ErrorDetails",
    "ErrorEnvelope",
    "RepairHint",
    "RepairIntent",
    "SourceInfo",
    "exit_code_for",
    "resolve_repair_intent",
    "surface_field_name",
    "upstream_error_from_status",
]
