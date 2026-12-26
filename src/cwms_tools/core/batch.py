"""Compact, per-item results for `cwms_get_values` (#300).

Pure shaping over payloads from `values.get_value`, the same producer that
`cwms_get_value` and the CLI's `value get` use, so shared fields cannot drift.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from cwms_tools.core import timeseries
from cwms_tools.core.errors import CwmsToolsError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from cwms_tools.core.errors import ErrorEnvelope
    from cwms_tools.core.models import ValueRequest

#: Most items one call accepts. Bounded by time: with the default 8 workers a call reads 4
#: at once, and a classified item can take the whole 8 s status budget, so 25 fit in the
#: default 60 s deadline.
MAX_ITEMS = 25

#: Fields an item shares, unchanged, with a `value get` / `cwms_get_value` response.
SHARED_FIELDS = (
    "ts_id",
    "ts_id_alternatives_count",
    "publisher",
    "value",
    "unit",
    "timestamp",
)
#: Shared too, but only when classification was requested.
STATUS_FIELDS = (
    "status_class",
    "status_unknown",
    "level_lookup_status",
    "level_lookup_temporary",
)


def check_items(items: Sequence[ValueRequest]) -> None:
    """Refuse a batch holding a `ts_id` for another place, before anything is read."""
    for i, item in enumerate(items):
        if item.ts_id is None:
            continue
        try:
            timeseries.check_ts_id(item.ts_id, location=item.name, parameter=item.parameter)
        except CwmsToolsError as err:
            if err.envelope.details is not None:
                err.envelope.details.field = f"items[{i}].ts_id"
            raise


def _identity(item: ValueRequest) -> dict[str, Any]:
    return {"office": item.office, "name": item.name, "parameter": item.parameter}


def value_item(item: ValueRequest, payload: dict[str, Any], *, with_status: bool) -> dict[str, Any]:
    """One successful read, with thresholds split so that nothing unknown looks "not crossed".

    Levels go by full id: two at one place can share a `specified_level_id`.
    """
    out = {**_identity(item), "ok": True, **{k: payload[k] for k in SHARED_FIELDS}}
    if not with_status:
        return out
    active = payload["thresholds_active"]
    return {
        **out,
        **{k: payload[k] for k in STATUS_FIELDS},
        "thresholds_crossed": [
            {k: t.get(k) for k in ("level_id", "value", "delta", "zone")}
            for t in active
            if t["relation"] != "below"
        ],
        "thresholds_not_crossed": [t["level_id"] for t in active if t["relation"] == "below"],
        "thresholds_unresolved": [t["level_id"] for t in payload["thresholds_unresolved"]],
    }


def error_item(item: ValueRequest, envelope: ErrorEnvelope) -> dict[str, Any]:
    """One failed read: the usual envelope without the per-call provenance."""
    error = envelope.model_dump(mode="json")
    kept = ("code", "message", "details", "repair", "temporary", "retry_after_ms")
    return {
        **_identity(item),
        "ok": False,
        "error": {k: error[k] for k in kept if k in error},
    }


def summarize(results: list[dict[str, Any]], *, with_status: bool) -> dict[str, Any]:
    """The batch response around `results`, which are in request order."""
    ok = [r for r in results if r["ok"]]
    failed = len(results) - len(ok)
    counts = {
        "requested": len(results),
        "ok": len(ok),
        "empty": sum(r["value"] is None for r in ok),
        "failed": failed,
    }
    if with_status:
        counts["status_unknown"] = sum(r["status_class"] == "unknown" for r in ok)
    return {"partial": failed > 0, "counts": counts, "results": results}


__all__ = [
    "MAX_ITEMS",
    "SHARED_FIELDS",
    "STATUS_FIELDS",
    "check_items",
    "error_item",
    "summarize",
    "value_item",
]
