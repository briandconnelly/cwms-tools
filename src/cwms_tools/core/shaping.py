"""Shared `detail` response shaping for the CLI and MCP surfaces.

Both surfaces wrap the **same** `core/` producers, and both expose the same
`summary`/`full` `detail` toggle. The pruning that toggle performs used to be
re-implemented in two places — `mcp/tools.py` `_shape_*` and inline in each
`cli/commands/*` command — and the copies drifted into defects (#45, #55).

This module is the single home for that shaping: pure
`(payload, detail) -> dict` functions, copy-on-write (never mutating the
producer payload in place). Each surface imports and calls them, then layers on
its own surface-specific concerns:

- MCP: shape → stamp `source` → `Model.model_validate(...)`.
- CLI: shape → `core._compact.surface_payload(Model, ...)` → `render.emit(...)`.
  `surface_payload` runs the same response model as MCP (null-strip, defaults,
  float rounding) minus the `ok`/`source` envelope (#143).

What stays *out* of this module on purpose: stamping `source`, Pydantic
validation, and pure serialization concerns (null-strip lives in
`core._compact`, float-rounding in `core.rounding`). `Detail` is already a
shared core enum, so this introduces no new presentation coupling.

When you add or change a tool's fields or its `detail` shaping, change it here
once — and extend the CLI↔MCP parity test (`tests/test_cli_mcp_parity.py`) so
the two surfaces cannot silently drift again.
"""

from __future__ import annotations

from typing import Any

from cwms_tools.core.models import Detail

# The triage subset of the Location DTO surfaced in `summary` mode. `full`
# returns every field the producer emitted.
LOCATION_SUMMARY_KEYS: tuple[str, ...] = (
    "office-id",
    "name",
    "location-kind",
    "latitude",
    "longitude",
    "public-name",
    "long-name",
    "horizontal-datum",
    "state-initial",
    "nearest-city",
    "timezone-name",
)

# The triage subset of the (v1, kebab-case) Project DTO surfaced in `summary`
# mode. Left out: the nested `location` — it duplicates the top-level
# `location`, and CDA reports its coordinates as 0.0 where the Location record
# has none — the linked `pump-back-location`/`near-gage-location` records, the
# verbose `*-desc`/`project-remarks` prose, and the cost fields (commonly 0).
# `full` returns the upstream project verbatim.
PROJECT_SUMMARY_KEYS: tuple[str, ...] = (
    "project-owner",
    "authorizing-law",
)

# The per-lock subset surfaced in `summary` mode (#134): identity, the chamber
# dimensions and their units, the nulled-sentinel list, and a failed lookup's
# `error`. Left out: the nested `location` and `project-id` records and the
# high/low-water pool level links. `full` returns every normalized field.
LOCK_SUMMARY_KEYS: tuple[str, ...] = (
    "name",
    "public-name",
    "lock-width",
    "lock-length",
    "normal-lock-lift",
    "maximum-lock-lift",
    "volume-per-lockage",
    "minimum-draft",
    "length-units",
    "volume-units",
    "elevation-units",
    "invalid_fields",
    "error",
)


def shape_place_detail(payload: dict[str, Any], detail: Detail) -> dict[str, Any]:
    """Shape a place response (`search_places` / `describe_place`).

    Summary mode prunes a `location` record to `LOCATION_SUMMARY_KEYS`, a
    describe `project` to `PROJECT_SUMMARY_KEYS`, each describe `locks` entry
    to `LOCK_SUMMARY_KEYS`, and drops the verbose `raw` blob and the unbounded
    `co_located` list from each search or browse `result`. Both modes carry
    `co_located_count`, the size of the list `full` returns (#296). Each branch is a
    no-op when its key is
    absent (or `project` is null), so one function serves both place tools.
    """
    pruned = dict(payload)
    results = pruned.get("results")
    if isinstance(results, list):
        # The producer contract is a list of dict records; a non-dict entry is a
        # core regression we want to surface, not silently drop (so it raises
        # loudly rather than omitting the row).
        pruned["results"] = [_shape_place_row(r, detail) for r in results]
    if detail is Detail.FULL:
        for key in ("repair_hint", "query_hint"):
            hint = pruned.get(key)
            if isinstance(hint, dict):
                # A replayed search keeps the detail asked for; `summary` is the default.
                arguments = {**hint["arguments"], "detail": detail.value}
                pruned[key] = {**hint, "arguments": arguments}
        return pruned
    loc = pruned.get("location")
    if isinstance(loc, dict):
        pruned["location"] = {k: loc.get(k) for k in LOCATION_SUMMARY_KEYS if k in loc}
    project = pruned.get("project")
    if isinstance(project, dict):
        pruned["project"] = {k: project.get(k) for k in PROJECT_SUMMARY_KEYS if k in project}
    lock_records = pruned.get("locks")
    if isinstance(lock_records, list):
        pruned["locks"] = [
            {k: lock[k] for k in LOCK_SUMMARY_KEYS if k in lock} for lock in lock_records
        ]
    return pruned


def _shape_place_row(row: dict[str, Any], detail: Detail) -> dict[str, Any]:
    drop = {"raw", "co_located"} if detail is Detail.SUMMARY else set()
    shaped = {k: v for k, v in row.items() if k not in drop}
    if "co_located" in row:
        shaped["co_located_count"] = len(row["co_located"])
    return shaped


def shape_value_detail(payload: dict[str, Any], detail: Detail) -> dict[str, Any]:
    """Shape a `get_value` response; summary drops `level_id`/`source_workaround`
    internals from each active threshold."""
    if detail is Detail.FULL:
        return dict(payload)
    pruned = dict(payload)
    if isinstance(pruned.get("thresholds_active"), list):
        pruned["thresholds_active"] = [
            {k: v for k, v in t.items() if k not in {"level_id", "source_workaround"}}
            for t in pruned["thresholds_active"]
        ]
    return pruned


def shape_history_detail(payload: dict[str, Any], detail: Detail) -> dict[str, Any]:
    """Shape a `get_history` response; summary drops the per-point `quality` flag."""
    if detail is Detail.FULL:
        return dict(payload)
    pruned = dict(payload)
    if isinstance(pruned.get("values"), list):
        pruned["values"] = [
            {k: v for k, v in row.items() if k != "quality"} for row in pruned["values"]
        ]
    return pruned


def shape_profile_detail(payload: dict[str, Any], detail: Detail) -> dict[str, Any]:
    """Shape a `get_profile` response; summary drops the chatty per-sensor `ts_id`
    (`depth` + value stay)."""
    if detail is Detail.FULL:
        return dict(payload)
    pruned = dict(payload)
    if isinstance(pruned.get("profile"), list):
        pruned["profile"] = [
            {k: v for k, v in sensor.items() if k != "ts_id"} for sensor in pruned["profile"]
        ]
    return pruned


def shape_publishers_detail(payload: dict[str, Any], detail: Detail) -> dict[str, Any]:
    """Shape a `publishers_for_parameter` response; summary drops the internal
    `_observed_publishers_by_office` diagnostic (#55)."""
    if detail is Detail.FULL:
        return dict(payload)
    pruned = dict(payload)
    pruned.pop("_observed_publishers_by_office", None)
    return pruned


__all__ = [
    "LOCATION_SUMMARY_KEYS",
    "LOCK_SUMMARY_KEYS",
    "shape_history_detail",
    "shape_place_detail",
    "shape_profile_detail",
    "shape_publishers_detail",
    "shape_value_detail",
]
