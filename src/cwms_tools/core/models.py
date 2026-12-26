"""Pydantic v2 models for cwms-tools.

Two model tiers:

1. **Task-response models** — normalized response shapes this layer
   guarantees. Used directly as MCP tool `outputSchema`s and CLI JSON
   payloads. Strip nulls/defaults in summary mode.
2. **DTO facades** — thin Pydantic models keyed to the upstream CWMS Java
   DTOs (`Location`, `Project`, `LocationLevel`, ...). `extra="allow"` so
   unknown upstream fields pass through unchanged; new upstream fields are
   non-breaking. Surface only at `detail=full` under a nested `raw` field.

Every class/field docstring here is serialized verbatim into every tool's
outputSchema an MCP client preloads (#67) — keep them wire-appropriate (short,
agent-facing) and put maintainer-only rationale in a regular comment instead.
"""

from __future__ import annotations

from enum import StrEnum
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from cwms_tools.core._compact import CompactDumpMixin
from cwms_tools.core.errors import (
    # Runtime imports: Pydantic resolves `ErrorRef.error` at class-build time,
    # and `SearchRepairHint` subclasses `RepairHint`.
    ErrorEnvelope,
    RepairHint,
)

if TYPE_CHECKING:
    from cwms_tools.core.errors import CwmsToolsError

# --------------------------------------------------------------------------
# Shared primitives
# --------------------------------------------------------------------------


_LAST_DATA_DESC = (
    "From the CDA catalog; can lag months or be null. Try `cwms_get_value` before "
    "calling a place inactive."
)

_ALTERNATIVES_DESC = (
    "Other series auto-selection passed over for this parameter (`ts_ids` on "
    "`cwms_describe_place`); pass `ts_id` to choose."
)


class Detail(StrEnum):
    """'summary' (compact, default) or 'full' (verbose fields + quality codes)."""

    SUMMARY = "summary"
    FULL = "full"


class Unit(StrEnum):
    """Unit system. 'EN' is English (ft, cfs); 'SI' is metric (m, cms)."""

    EN = "EN"
    SI = "SI"


class Rollup(StrEnum):
    """History downsample mode: 'raw' returns every point; 'hourly'/'daily' return per-bucket min/max/mean/count aggregates."""  # noqa: E501

    RAW = "raw"
    HOURLY = "hourly"
    DAILY = "daily"


# No `endpoints_called`/`cached` here (#70, deliberate — see #67 on why this
# docstring stays terse: it's serialized into every tool's outputSchema). A
# single tool call can span multiple sub-calls, each independently cached or
# not against a different upstream endpoint, so a flat list/bool would be
# either silently incomplete or ambiguous — worse than not advertising it.
# `core.errors.SourceInfo` (the error-envelope's `source`) is unaffected: it
# records the one endpoint that actually failed, with no such ambiguity.
class SourceMeta(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    fingerprint: str
    workaround: str | None = None
    upstream_status: int | None = Field(
        default=None,
        description="Status of a failed sub-call.",
    )


def _require_ok(schema: dict[str, Any]) -> None:
    """Publish `ok` as required: it has a default, but every result carries it."""
    schema["properties"]["ok"].pop("default", None)
    schema["required"] = ["ok", *schema.get("required", [])]


class SuccessResponse(BaseModel):
    """Base of every tool's success model: `ok: true`, the field agents branch on (#285)."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_require_ok)

    ok: Literal[True] = True


class ErrorRef(BaseModel):
    """The in-band `{ok: false, error: {...}}` envelope returned by tool handlers.

    `error` is the full `ErrorEnvelope` so the published outputSchema documents
    the failure contract (code, details, repair, temporary, retry_after_ms,
    request_id) instead of an opaque object.
    """

    model_config = ConfigDict(extra="forbid")

    ok: Literal[False] = False
    error: ErrorEnvelope

    @classmethod
    def from_error(cls, err: CwmsToolsError) -> ErrorRef:
        """Build the in-band error shape from a `CwmsToolsError`. The single
        source of this conversion for every MCP tool, so all tool errors look
        identical. The envelope is deep-copied so callers may mutate `ref.error`
        (e.g. stamping the capability fingerprint) without aliasing the
        exception's envelope."""
        return cls(error=err.envelope.model_copy(deep=True))


# --------------------------------------------------------------------------
# DTO facades — extra=allow so unknown upstream fields pass through.
# --------------------------------------------------------------------------


class CdaLocation(BaseModel):
    """Facade over the upstream CWMS Location DTO."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    name: str
    office_id: str = Field(alias="office-id")
    location_kind: str | None = Field(default=None, alias="location-kind")
    location_type: str | None = Field(default=None, alias="location-type")
    timezone_name: str | None = Field(default=None, alias="timezone-name")
    horizontal_datum: str | None = Field(default=None, alias="horizontal-datum")
    latitude: float | None = None
    longitude: float | None = None
    published_latitude: float | None = Field(default=None, alias="published-latitude")
    published_longitude: float | None = Field(default=None, alias="published-longitude")
    nation: str | None = None
    state_initial: str | None = Field(default=None, alias="state-initial")
    county_name: str | None = Field(default=None, alias="county-name")
    nearest_city: str | None = Field(default=None, alias="nearest-city")
    public_name: str | None = Field(default=None, alias="public-name")
    long_name: str | None = Field(default=None, alias="long-name")
    description: str | None = None
    active: bool | None = None


class CdaProject(BaseModel):
    """Facade over the upstream CWMS Project DTO."""

    model_config = ConfigDict(extra="allow", populate_by_name=True)

    location: CdaLocation | None = None
    federal_cost: float | None = Field(default=None, alias="federal-cost")
    non_federal_cost: float | None = Field(default=None, alias="non-federal-cost")
    cost_year: int | None = Field(default=None, alias="cost-year")
    cost_unit: str | None = Field(default=None, alias="cost-unit")
    authorizing_law: str | None = Field(default=None, alias="authorizing-law")
    project_owner: str | None = Field(default=None, alias="project-owner")
    hydropower_desc: str | None = Field(default=None, alias="hydropower-desc")
    project_remarks: str | None = Field(default=None, alias="project-remarks")


class TsIdParts(BaseModel):
    """The six dotted segments of a CWMS timeseries id (location, parameter,
    type, interval, duration, version)."""

    model_config = ConfigDict(extra="forbid")

    location: str
    parameter: str
    type: str
    interval: str
    duration: str
    version: str  # the publisher

    @property
    def ts_id(self) -> str:
        return ".".join(
            [self.location, self.parameter, self.type, self.interval, self.duration, self.version]
        )


# --------------------------------------------------------------------------
# Task-response models — extra="forbid" (#74). These used to tolerate
# extras as an "upgrade hatch" for the dict layout core/places.py and
# core/values.py already build, but combined with the capability fingerprint
# gap (#71, now closed) that meant a producer field could appear or drift
# with no schema validation and no fingerprint movement — the outputSchema
# advertised `additionalProperties: true` on every success branch. Every
# field a producer actually emits is now declared explicitly (including
# detail=full-only diagnostics like `ActiveThreshold.source_workaround` and
# `PublishersForParameterResponse.observed_publishers_by_office`); an
# undeclared field is a real bug, not a tolerated extra. DTO facades above
# this line (CdaLocation, CdaProject) are a different tier and keep
# extra="allow" by design — they wrap arbitrary upstream JSON.
# --------------------------------------------------------------------------


# Parses depth-tagged sensor ids (#27), e.g. `GWLW_S1-D3,0ft` (comma is a
# decimal point: 3.0 ft, not 0 ft) and `BECR-D042,5m` (42.5 m).
class SensorDepth(CompactDumpMixin, BaseModel):
    """Structured depth parsed from a depth-tagged sensor id."""

    model_config = ConfigDict(extra="forbid")

    value: float = Field(description="Sensor depth below the surface.")
    unit: str = Field(description="Depth unit: 'ft' or 'm'.")


class PlaceSummary(CompactDumpMixin, BaseModel):
    """One result from `cwms_search_places` / `cwms_browse_region`."""

    model_config = ConfigDict(extra="forbid")

    office_id: str
    name: str
    public_name: str | None = None
    location_kind: str | None = None
    latitude: float | None = None
    longitude: float | None = None
    depth: SensorDepth | None = Field(
        default=None,
        description="Parsed sensor depth (e.g. GWLW_S1-D3,0ft → 3.0 ft); omitted otherwise.",
    )
    parameter_count: int = 0
    parameters: list[str] = Field(
        default_factory=list,
        description="Parameter codes published here (e.g. Temp-Water, Elev). Empty for ghosts.",
    )
    publishers: list[str] = Field(default_factory=list)
    last_data_timestamp: str | None = Field(default=None, description=_LAST_DATA_DESC)
    co_located_count: int | None = None
    co_located: list[str] | None = Field(default=None, description="detail=full only.")
    data_at: list[str] = Field(
        default_factory=list,
        description=(
            "Co-located siblings with data, when this row is a ghost; try "
            "`cwms_list_parameters` on each."
        ),
    )
    enrichment_incomplete: Literal["batch_limit", "pattern_too_long", "upstream_error"] | None = (
        Field(
            default=None,
            description=(
                "Data unchecked: zero counts mean unknown, not ghost; see `partial_reasons`."
            ),
        )
    )
    raw: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Upstream `/catalog/LOCATIONS` entry, kebab-case keys; not the key set of "
            "`cwms_describe_place`'s `location`. detail=full only (search, not browse)."
        ),
    )


# The error envelope's `RepairHint` shape (#177), narrowed: `next_step` is the
# branch key, so its values are an enum, and `message` is always set.
class SearchRepairHint(RepairHint):
    """A retryable next call to recover from a dead-end search (e.g. no office in scope)."""

    # Deliberate Pydantic field narrowing; ty 1.x flags it as a mutable override.
    next_step: Literal[  # ty: ignore[incompatible-mutable-override]
        "no_offices_in_scope",
        "offices_skipped_for_budget",
        "cached_scope_incomplete",
        "match_found_offices_skipped",
    ]
    message: str  # ty: ignore[incompatible-mutable-override]


# What a finished search did not cover; informational, never auto-followed
# (#187). No docstring: it would ship in every `tools/list` output schema.
class ScopeNote(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: str
    message: str
    tool: str


# Separate from `repair_hint`, which only ever widens the office scope (#302).
class QueryHint(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Literal["multi_word_no_match"]
    message: str
    tool: str
    arguments: dict[str, Any]


class SearchPlacesResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    query: str
    office: str | list[str] | None = None
    offices_searched: list[str] = Field(default_factory=list)
    offices_skipped_for_budget: list[str] = Field(
        default_factory=list,
        description=(
            "Not searched: over the per-call fanout budget; pass back in `office` to "
            "widen. Unrelated to `has_more` (rows in searched offices)."
        ),
    )
    state: str | None = None
    offices_not_searched_count: int | None = Field(
        default=None,
        description="`office` omitted: other curated offices, uncached so unsearched.",
    )
    parameter: str | None = None
    nearby_non_matching_count: int | None = Field(
        default=None,
        description=(
            "Confirmed non-matches dropped for not publishing `parameter`. Rows left "
            "unresolved (`sibling_lookup_failed` in `partial_reasons`) may be in neither "
            "`results` nor this count."
        ),
    )
    parameter_suggestions: list[str] | None = Field(
        default=None,
        description=(
            "All matches dropped and `parameter` unpublished in the offices read: "
            "similar published codes, alternatives not corrections."
        ),
    )
    partial: bool = False
    partial_reasons: list[str] = Field(default_factory=list)
    repair_hint: SearchRepairHint | None = Field(
        default=None,
        description=(
            "Offices left to search. `next_step` (enum order): none searched (blank query, "
            "cold cache); budget skips; only cached offices searched, no data match; "
            "either gap after a data match. Re-call with `arguments`; continue unless "
            "`match_found_offices_skipped` (optional)."
        ),
    )
    query_hint: QueryHint | None = Field(
        default=None,
        description="Several words, no name match: a shorter query to try first.",
    )
    scope_note: ScopeNote | None = Field(
        default=None,
        description="No match has data and no `repair_hint` remains. Not proof of absence.",
    )
    results: list[PlaceSummary]
    total_count: int = Field(
        default=0,
        description="Total matches before the `limit` cap was applied.",
    )
    truncated: bool = Field(
        default=False,
        description="Always false; page the rest with `next_cursor`.",
    )
    limit: int = Field(
        default=50,
        description="The applied page size.",
    )
    has_more: bool = Field(
        default=False,
        description="True when more results exist beyond this page; fetch with `next_cursor`.",
    )
    next_cursor: str | None = Field(
        default=None,
        description="Opaque next-page cursor; pass back as `cursor`. Omitted when has_more=false.",
    )
    source: SourceMeta


class PublisherFingerprint(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    publisher: str
    rank: int
    ts_count: int
    parameters: list[str]


class DescribePlaceResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    office_id: str
    name: str
    location: dict[str, Any] = Field(
        description=(
            "Upstream Location DTO, kebab-case keys (`office-id`, `public-name`). "
            "detail=summary keeps the triage subset; detail=full every field."
        ),
    )
    project: dict[str, Any] | None = Field(
        default=None,
        description=(
            "Upstream Project DTO, kebab-case keys. "
            "Null if not a project or the project lookup "
            "failed (see partial_reasons). detail=summary keeps only "
            "project-owner and authorizing-law ({}: a project with neither set); detail=full "
            "every field, "
            "and its nested location's 0.0 lat/lon are placeholders "
            "(use the top-level location)."
        ),
    )
    partial: bool
    partial_reasons: list[str] = Field(
        description=(
            "Why `partial` is set: not_a_project, project_lookup_4xx (stable, cached), "
            "project_lookup_empty (empty upstream body; not cached, a retry may succeed), "
            "project_lookup_temporary (timed out or rate-limited; not cached; wait, then "
            "retry), lock_lookup_failed. `project` is null for the project_* reasons."
        ),
    )
    parameters: list[str]
    parameter_count: int
    publishers: list[PublisherFingerprint]
    ts_ids: list[str]
    last_data_timestamp: str | None = Field(default=None, description=_LAST_DATA_DESC)
    data_at: list[str] | None = Field(
        default=None,
        description=(
            "Only when parameter_count is 0: co-located records (within ~100 m) that "
            "publish data; describe or read one of these instead. An empty list means "
            "no co-located record publishes; null when parameter_count > 0 or when the "
            "sibling lookup failed (see partial_reasons)."
        ),
    )
    lock_lookup_status: Literal["ok", "partial", "failed", "not_applicable"] | None = Field(
        default=None,
        description=(
            "Only with include_locks. `ok` with an empty `locks` means CDA listed no "
            "locks for the project, not that none exist (CDA returns [] for some "
            "lock-and-dam projects); partial/failed also set partial."
        ),
    )
    locks: list[dict[str, Any]] | None = Field(
        default=None,
        description=(
            "Lock records normalized from the upstream DTO: kebab-case keys preserved, "
            "negative dimensions (the -9999 m sentinel, usually unit-converted, e.g. "
            "-32805.118 ft) nulled and named in `invalid_fields`, a failed "
            "lookup is `{name, error}`; detail=summary keeps the dimension subset."
        ),
    )
    lock_upstream_status: int | None = Field(
        default=None,
        description="HTTP status of a failed lock call (source.upstream_status is the project's).",
    )
    source: SourceMeta


class PublisherAtPlace(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    publisher: str
    rank: int
    parameters: list[str]
    ts_count: int


class ListParametersResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    office_id: str
    name: str
    ts_count: int
    by_publisher: list[PublisherAtPlace]
    all_parameters: list[str]
    last_data_timestamp: str | None = Field(default=None, description=_LAST_DATA_DESC)
    data_at: list[str] | None = Field(
        default=None,
        description=(
            "Repair hint: co-located siblings that publish data, when this "
            "location is a ghost (ts_count == 0). Omitted otherwise."
        ),
    )
    source: SourceMeta


class BrowseRegionResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    office: str
    bbox: dict[str, float] | None = None
    state: str | None = None
    kind: str | None = Field(default=None, description="Applied location-kind filter, uppercased.")
    kinds_available: dict[str, int] | None = Field(
        default=None,
        description="The office has no `kind` rows: its kinds and row counts, unfiltered.",
    )
    result_count: int = Field(
        default=0,
        description="Number of rows actually returned in `results` (after the `limit` cap).",
    )
    ghost_count: int = Field(
        default=0,
        description=(
            "Ghost rows (parameter_count == 0) in the full match set (`total_count`), "
            "not just returned rows; do not compute as `result_count - ghost_count`."
        ),
    )
    total_count: int = Field(
        default=0,
        description="Total matches before the `limit` cap was applied.",
    )
    truncated: bool = Field(
        default=False,
        description="Always false; page the rest with `next_cursor`.",
    )
    limit: int = Field(
        default=50,
        description="The applied page size.",
    )
    truncation_hint: str | None = Field(
        default=None,
        description="How to narrow the browse or page further when `has_more` is true.",
    )
    has_more: bool = Field(
        default=False,
        description="True when more results exist beyond this page; fetch with `next_cursor`.",
    )
    next_cursor: str | None = Field(
        default=None,
        description="Opaque next-page cursor; pass back as `cursor`. Omitted when has_more=false.",
    )
    results: list[PlaceSummary]
    source: SourceMeta


class StatusClass(StrEnum):
    """Heuristic, from level names (whole words): the most severe `zone` among
    thresholds at or below the value. flood ('flood'); action ('action', 'warning',
    'surveillance'); watch ('watch', 'monitor', a conservation ceiling such as Top of
    Conservation or Rule Curve, or a flood-pool base). Floors (inactive, bottom, dead)
    are nominal. 'nominal' means at least one watch, action or flood level was evaluated
    and no level above a floor is crossed; it says nothing about low pool or drought.
    'unknown' otherwise: see `level_lookup_status` and `status_unknown`.
    """

    NOMINAL = "nominal"
    WATCH = "watch"
    ACTION = "action"
    FLOOD = "flood"
    UNKNOWN = "unknown"


class LevelLookupStatus(StrEnum):
    """Threshold-classification outcome on `cwms_get_value` responses."""

    SKIPPED = "skipped"
    COMPUTED = "computed"
    TIMED_OUT = "timed_out"
    BUSY = "busy"
    PARTIAL = "partial"
    UNRESOLVED = "unresolved"
    NO_LEVELS = "no_levels"
    LOOKUP_FAILED = "lookup_failed"


class ActiveThreshold(CompactDumpMixin, BaseModel):
    """One applicable threshold and the relation of the current value to it."""

    model_config = ConfigDict(extra="forbid")

    specified_level_id: str
    level_id: str | None = Field(default=None, description="Present only at detail=full.")
    value: float
    unit: str
    relation: Literal["above", "at", "below"]
    delta: float | None = None
    zone: Literal["flood", "action", "watch", "nominal"] | None = Field(
        default=None,
        description="Zone this level implies when crossed; absent for an unrecognized name.",
    )
    source_workaround: str | None = None


class UnresolvedThreshold(CompactDumpMixin, BaseModel):
    """An applicable level whose value could not be resolved (#221)."""

    model_config = ConfigDict(extra="forbid")

    level_id: str
    temporary: bool | None = Field(
        default=None,
        description="fetch_failed only: the upstream error's flag; true means a retry may help.",
    )
    value: float | None = Field(
        default=None, description="unit_mismatch only: the level's number, in `unit`."
    )
    unit: str | None = None
    reason: Literal["fetch_failed", "malformed_row", "no_numeric_value", "unit_mismatch"] = Field(
        description=(
            "fetch_failed: the value read failed upstream (see `temporary`). "
            "malformed_row: the listing row lacked its ids. "
            "no_numeric_value: the level has no finite number here (e.g. a "
            "timeseries or virtual level). "
            "unit_mismatch: its unit or the value's is missing, or they differ; not compared."
        ),
    )


# Why `unknown` despite a complete lookup (#301); short, it ships in `tools/list`.
class StatusUnknown(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    reason: Literal["unrecognized_level_crossed", "no_flood_side_level"]
    levels: list[str] = Field(description="`specified_level_id`s crossed but not recognized.")


class ValueWithContextResponse(CompactDumpMixin, SuccessResponse):
    _keep_null: ClassVar[frozenset[str]] = frozenset({"value", "timestamp"})
    model_config = ConfigDict(extra="forbid")

    ts_id: str
    ts_id_alternatives_count: int | None = Field(default=None, description=_ALTERNATIVES_DESC)
    office_id: str
    location: str
    parameter: str
    publisher: str | None = None
    value: float | None = None
    unit: str
    timestamp: str | None = None
    note: str | None = Field(default=None, description="No value in the window: what to try.")
    status_class: StatusClass
    status_unknown: StatusUnknown | None = Field(
        default=None, description="Why 'unknown' although the lookup was 'computed'."
    )
    thresholds_active: list[ActiveThreshold]
    level_lookup_status: LevelLookupStatus
    thresholds_unresolved: list[UnresolvedThreshold] = Field(
        default_factory=list,
        description=(
            "Applicable levels that did not resolve, with a reason each. Always "
            "non-empty when level_lookup_status is 'partial' (status_class is then "
            "'unknown') or 'unresolved'; may be empty for 'no_levels' or 'lookup_failed'."
        ),
    )
    level_lookup_temporary: bool | None = Field(
        default=None,
        description=(
            "Only with level_lookup_status 'lookup_failed': true when a retry may help "
            "(the upstream error was temporary, e.g. a failed page or malformed "
            "pagination metadata), false for a permanent failure such as a 404 or an "
            "exhausted page budget."
        ),
    )
    truncated: bool = False
    truncation_hint: str | None = None
    source: SourceMeta


#: Text with something in it besides whitespace.
_NonBlank = Annotated[str, Field(pattern=r"\S")]


class ValueRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    office: _NonBlank
    name: _NonBlank
    parameter: _NonBlank
    ts_id: str | None = None


class CrossedThreshold(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    specified_level_id: str
    value: float
    delta: float
    zone: Literal["flood", "action", "watch", "nominal"] | None = None


# The error envelope without its per-call provenance; `ErrorEnvelope`'s own schema is long.
class BatchItemError(CompactDumpMixin, BaseModel):
    _keep_null: ClassVar[frozenset[str]] = frozenset({"retry_after_ms"})
    model_config = ConfigDict(extra="forbid")

    code: str
    message: str
    details: dict[str, Any] | None = None
    repair: dict[str, Any] | None = None
    temporary: bool
    retry_after_ms: int | None


class BatchItem(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    office: str
    name: str
    parameter: str
    ok: bool = Field(description="False: see `error`. True without `value`: none in the window.")
    ts_id: str | None = None
    ts_id_alternatives_count: int | None = None
    publisher: str | None = None
    value: float | None = None
    unit: str | None = None
    timestamp: str | None = None
    status_class: StatusClass | None = None
    status_unknown: StatusUnknown | None = None
    level_lookup_status: LevelLookupStatus | None = None
    level_lookup_temporary: bool | None = None
    thresholds_crossed: list[CrossedThreshold] | None = Field(
        default=None, description="Levels the value is at or above."
    )
    thresholds_not_crossed: list[str] | None = Field(
        default=None,
        description="Levels it is below. One in neither list is not established: "
        "undefined there, or unresolved.",
    )
    thresholds_unresolved: list[str] | None = None
    error: BatchItemError | None = None


class BatchCounts(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    requested: int
    ok: int
    empty: int = Field(description="`ok` items with no value in the window.")
    failed: int
    status_unknown: int | None = None


class ValuesResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    partial: bool = Field(description="True when any item failed.")
    counts: BatchCounts
    results: list[BatchItem] = Field(description="One per item, in request order.")
    source: SourceMeta


class HistoryPoint(CompactDumpMixin, BaseModel):
    _keep_null: ClassVar[frozenset[str]] = frozenset({"value", "timestamp"})
    model_config = ConfigDict(extra="forbid")

    timestamp: str | None = None
    value: float | None = None
    quality: int | None = None
    malformed: bool | None = Field(
        default=None,
        description="True when the upstream value was not a finite number (`value` is null).",
    )


class HistorySummary(CompactDumpMixin, BaseModel):
    """Window-level reduction so 'how has X changed?' needs no client-side math."""

    model_config = ConfigDict(extra="forbid")

    count: int = Field(
        description="Points with a finite value (others excluded).",
    )
    first: float = Field(description="Earliest value.")
    first_timestamp: str
    last: float = Field(description="Latest value.")
    last_timestamp: str
    min: float
    max: float
    mean: float
    delta: float = Field(
        description="`last - first`: change from first_timestamp to last_timestamp, "
        "which can span less than the window."
    )


class HistoryBucket(CompactDumpMixin, BaseModel):
    """One server-side rollup bucket (per hour or day in `bucket_offset`)."""

    model_config = ConfigDict(extra="forbid")

    timestamp: str = Field(
        description=(
            "RFC3339 bucket start (half-open interval), in the response's "
            "`bucket_offset` (the begin offset)."
        )
    )
    min: float
    max: float
    mean: float
    count: int = Field(
        description="Points in this bucket with a finite value.",
    )


class HistoryResponse(CompactDumpMixin, SuccessResponse):
    # Keep `summary` even when null so the key is always present in the response
    # (it is null only when the window holds no numeric observations); callers
    # can rely on `summary` existing rather than probing for it.
    _keep_null: ClassVar[frozenset[str]] = frozenset({"summary"})
    model_config = ConfigDict(extra="forbid")

    ts_id: str
    ts_id_alternatives_count: int | None = Field(default=None, description=_ALTERNATIVES_DESC)
    office_id: str
    location: str
    parameter: str
    publisher: str | None = None
    unit: str
    begin: str
    end: str
    rollup: Rollup = Field(
        description=(
            "The applied rollup, never changed by the server. 'raw': points in `values`, at "
            "most 5,000 (see `truncated`); 'hourly'/'daily': aggregates in `buckets`, at "
            "most 5,000."
        ),
    )
    summary: HistorySummary | None = Field(
        description=("Over the numeric points in the window; null only when there are none."),
    )
    values: list[HistoryPoint] = Field(
        description=(
            "Raw points; empty under 'hourly'/'daily' rollup (see `buckets`). "
            "Capped under 'raw' — see `truncated`."
        ),
    )
    buckets: list[HistoryBucket] | None = Field(
        default=None,
        description="Per-bucket aggregates when `rollup` is 'hourly'/'daily'; omitted for 'raw'.",
    )
    bucket_offset: str | None = Field(
        default=None,
        description=(
            "UTC offset the buckets align to ('Z' or '±HH:MM'): the offset of the "
            "window begin, fixed for the whole window (no DST shift). A daily "
            "bucket is a calendar day in this offset. Omitted for 'raw'."
        ),
    )
    value_count: int = Field(
        description=(
            "Raw point count for the window; may exceed `len(values)` when "
            "rollup buckets or truncation apply."
        ),
    )
    malformed_count: int | None = Field(
        default=None,
        description=(
            "Points in the window whose upstream value was not a finite number: null in "
            "`values`, excluded from `summary` and `buckets`. Omitted when none."
        ),
    )
    truncated: bool = False
    truncation_hint: str | None = None
    next_begin: str | None = Field(
        default=None,
        description=(
            "When `truncated`, the RFC3339 `begin` for the next request to "
            "continue with no value lost or repeated: the first instant left out. Points sharing a "
            "timestamp stay on one page. Omitted otherwise."
        ),
    )
    source: SourceMeta


class ProfileSensor(CompactDumpMixin, BaseModel):
    """One depth sensor's latest reading in a `cwms_get_profile` result."""

    _keep_null: ClassVar[frozenset[str]] = frozenset({"value", "timestamp"})
    model_config = ConfigDict(extra="forbid")

    name: str
    depth: SensorDepth
    value: float | None = None
    unit: str | None = None
    timestamp: str | None = None
    publisher: str | None = None
    ts_id: str | None = None
    error: str | None = Field(
        default=None,
        description=(
            "Error code if this one sensor could not be read; the rest of the profile stands."
        ),
    )


class ProfileResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    office_id: str
    name: str = Field(description="The parent 'string' location (e.g. GWLW_S1).")
    parameter: str
    unit: str = Field(
        description=(
            "Actual unit of the sensor readings (e.g. degF), from the first "
            "successful sensor — not the requested EN/SI system unless all fail."
        ),
    )
    sensor_count: int
    profile: list[ProfileSensor] = Field(
        description="Depth sensors sorted shallow→deep, each with structured depth + latest value.",
    )
    note: str | None = Field(
        default=None,
        description="No sensor matched, or some have no value in the window: what to try.",
    )
    partial: bool = False
    # Depth sensors not checked (#190), so the profile may be missing them, or
    # read and failed (their rows carry `error`).
    partial_reasons: list[str] = Field(default_factory=list)
    source: SourceMeta


class PublisherCoverage(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    publisher: str
    rank: int
    locations_known: int
    freshness: str | None = None


class PublishersCoverage(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    offices_requested: list[str]
    offices_indexed: list[str]
    offices_skipped_for_budget: list[str] = Field(
        default_factory=list,
        description="Offices skipped by the fanout budget; re-run with these in `offices`.",
    )
    offices_error_skipped: list[str] = Field(
        default_factory=list,
        description=(
            "Offices skipped by a catalog fetch error (distinct from budget "
            "skips); retrying may help. Also lists codes rejected by office "
            "validation, which do not appear in `offices_requested`."
        ),
    )
    complete: bool = Field(
        description=(
            "True only when at least one office was indexed and none were skipped "
            "(budget or error). With `offices` omitted, true only when every curated "
            "office was indexed; otherwise follow `repair`."
        ),
    )


class PublishersForParameterResponse(CompactDumpMixin, SuccessResponse):
    # `serialize_by_alias`: the one field below needs to round-trip under its
    # literal underscore-prefixed wire name, which pydantic forbids as a
    # Python attribute name outright — the alias IS the real field name here,
    # not cosmetic, so serialization must honor it without a `by_alias=True`
    # at every dump call site.
    model_config = ConfigDict(extra="forbid", serialize_by_alias=True)

    parameter: str
    parameter_suggestions: list[str] | None = Field(
        default=None,
        description=(
            "No publisher found: similar codes the indexed offices publish, "
            "alternatives not corrections."
        ),
    )
    publishers: list[PublisherCoverage]
    publisher_count: int
    ts_count: int
    coverage: PublishersCoverage
    repair: RepairHint | None = None
    observed_publishers_by_office: dict[str, list[str]] | None = Field(
        default=None,
        alias="_observed_publishers_by_office",
        description="Internal diagnostic: publisher sightings per office; detail=full only.",
    )
    source: SourceMeta


# --------------------------------------------------------------------------
# Office directory (`cwms_list_offices` / `cwms-tools offices`, mirrors
# `cwms://offices`). Lives here, not in `mcp/`, so the CLI can validate through
# the same model without importing the FastMCP server (#158).
# --------------------------------------------------------------------------


class OfficeRecord(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    long_name: str | None = None
    type: str | None = None
    type_label: str | None = None
    reports_to: str | None = None


class RegionHint(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    office: str
    region: str
    examples: list[str]


class DistrictCoverage(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    office: str
    states: list[str]
    basins: list[str]
    proxy_states: list[str] | None = Field(
        default=None,
        description="Not this district's: searched here for `proxy_for`, not a CDA office.",
    )
    proxy_for: str | None = None


class OfficesGuidance(CompactDumpMixin, BaseModel):
    model_config = ConfigDict(extra="forbid")

    nw_regional_rollup: str
    nw_district_stubs: list[str]
    nw_rollup_targets: dict[str, str]
    region_hints: list[RegionHint] = Field(
        default_factory=list,
        description=(
            "Static region → office hints with example catalog ids; a starting "
            "point, not the full directory."
        ),
    )
    coverage: list[DistrictCoverage] = Field(
        default_factory=list,
        description="Static district → states/basins; geography, not proof of data.",
    )


class OfficesResponse(CompactDumpMixin, SuccessResponse):
    model_config = ConfigDict(extra="forbid")

    count: int
    offices: list[OfficeRecord]
    guidance: OfficesGuidance
    partial: bool = Field(
        description="True when a cold-start upstream failure served a fallback slice."
    )


__all__ = [
    "ActiveThreshold",
    "BrowseRegionResponse",
    "CdaLocation",
    "CdaProject",
    "DescribePlaceResponse",
    "Detail",
    "DistrictCoverage",
    "ErrorRef",
    "HistoryPoint",
    "HistoryResponse",
    "LevelLookupStatus",
    "ListParametersResponse",
    "OfficeRecord",
    "OfficesGuidance",
    "OfficesResponse",
    "PlaceSummary",
    "PublisherAtPlace",
    "PublisherCoverage",
    "PublisherFingerprint",
    "PublishersCoverage",
    "PublishersForParameterResponse",
    "ScopeNote",
    "SearchPlacesResponse",
    "SourceMeta",
    "StatusClass",
    "StatusUnknown",
    "SuccessResponse",
    "TsIdParts",
    "UnresolvedThreshold",
    "ValueWithContextResponse",
]
