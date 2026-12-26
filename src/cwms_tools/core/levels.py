"""Location-level resolution + threshold classification.

Wraps `cwms.levels.location_levels` for listing and reading level
configurations. A constant level's value is read from its configuration; a
seasonal one comes from `get_level_as_timeseries`, where CDA interpolates the
annual curve.

A location can hold several revisions of a level, so we first list candidate
levels and pick the row with the latest `levelDate` ≤ the query window's start,
expirationDate either null or > window start.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import quote

import cwms.levels.location_levels as ll_api

from cwms_tools.core import deadline
from cwms_tools.core.cache import build_cache_key, get_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.core.numeric import finite_float
from cwms_tools.core.session import current_config
from cwms_tools.core.units import physical_unit
from cwms_tools.core.upstream import (
    empty_collection_error,
    require_collection,
    require_record,
    upstream_call,
)

# Keys that mark a level configuration as seasonal: its value must be read as a
# timeseries, not from the configuration.
_SEASONAL_KEYS = ("seasonal-values", "seasonalValues", "interval-months", "intervalMonths")

#: Most `/levels` pages one listing may follow (#226). CDA's default page is 100 rows,
#: so this covers 1000 levels; a listing that needs more is refused, never truncated.
MAX_LEVEL_PAGES = 10

#: Bump when the cached listing's completeness semantics change (#226): pre-pagination
#: entries held only the first page and must not be served as complete.
_LISTING_KEY_REVISION = "paged-v2"

# Spellings of a level row's id across CDA payload versions.
_LEVEL_ID_KEYS = ("location-level-id", "level-id", "locationLevelId")


def list_levels(
    office: str,
    *,
    level_id_mask: str | None = None,
    location: str | None = None,
    parameter: str | None = None,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Return location-level configurations matching the filters.

    `level_id_mask` accepts CDA's `*` glob syntax. When `location` and
    `parameter` are given without an explicit mask, we build the standard
    `<location>.<parameter>.*` mask from them.

    Follows CDA's `next-page` cursor (#226) and raises rather than return or cache a
    listing it could not complete.

    Cached for 24 h in the `levels` namespace. The CWMS `/levels`
    endpoint can be very slow for big offices (NWDM can take a minute
    or more), so caching is what makes `value get` usable for repeat
    queries against the same place/parameter.
    """
    if level_id_mask is None and location and parameter:
        level_id_mask = f"{location}.{parameter}.*"

    cache = get_cache()
    ttl = cache.ttl_for("levels")
    cfg = current_config()
    cache_key = build_cache_key(
        "levels", office, level_id_mask or "", _LISTING_KEY_REVISION, api_root=cfg.api_root
    )
    if use_cache:
        hit = cache.get(cache_key)
        if hit is not None:
            return hit

    rows = _fetch_all_pages(office, level_id_mask)
    cache.set(cache_key, rows, ttl=ttl)
    return rows


def _incomplete_listing_error(office: str, reason: str, *, temporary: bool) -> CwmsToolsError:
    """An unusable `/levels` listing. `temporary` follows `empty_collection_error`: an
    upstream anomaly may clear on retry; exhausting the page budget is deterministic."""
    return CwmsToolsError.of(
        ErrorCode.UPSTREAM_ERROR,
        f"levels listing for {office} is incomplete: {reason}.",
        field="office_id",
        value=office,
        endpoints_called=["/levels"],
        temporary=temporary,
    )


def _page_total(meta: dict[str, Any], office: str) -> tuple[bool, int | None]:
    """`(present, total)` for a page. An absent `total` key is allowed; a present but
    non-integer (null, string, bool, negative) one is a malformed page."""
    if "total" not in meta:
        return False, None
    t = meta["total"]
    if not isinstance(t, int) or isinstance(t, bool) or t < 0:
        raise _incomplete_listing_error(
            office, f"the upstream page total is malformed ({t!r})", temporary=True
        )
    return True, t


def _fetch_all_pages(office: str, level_id_mask: str | None) -> list[dict[str, Any]]:
    """Every row of the `/levels` listing, following CDA's `next-page` cursor (#226).

    Bounded by `MAX_LEVEL_PAGES`, repeated-cursor detection and the per-call deadline.
    Raises (so nothing is cached and nothing classifies) when a page fails, a cursor is
    malformed or repeats, the budget runs out, `total` is malformed or changes between
    pages, or the final row count differs from `total`. When the first page carries no
    `total`, completeness cannot be checked beyond the cursor chain.
    """
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    cursor: str | None = None
    total: int | None = None
    for page_no in range(MAX_LEVEL_PAGES):
        deadline.check()
        with upstream_call(
            "/levels", operation=f"levels listing for {office} mask={level_id_mask!r}"
        ):
            data = ll_api.get_location_levels(
                office_id=office, level_id_mask=level_id_mask, page=cursor
            )
        payload = data.json if hasattr(data, "json") else data
        page_rows = _level_entries(payload)
        # A non-record element is an upstream anomaly like a missing collection: refuse
        # the whole listing before it is cached (or reaches `level_id_of`).
        if page_rows is None or not all(isinstance(r, dict) for r in page_rows):
            raise empty_collection_error(
                endpoint="/levels", operation="levels listing", field="office_id", value=office
            )
        rows.extend(page_rows)
        meta = payload if isinstance(payload, dict) else {}
        present, page_total = _page_total(meta, office)
        if page_no == 0:
            total = page_total
        elif page_total != total:
            raise _incomplete_listing_error(
                office,
                f"the upstream page total changed from {total} to "
                f"{page_total if present else 'absent'} between pages",
                temporary=True,
            )
        nxt = meta.get("next-page")
        if nxt is None:
            if total is not None and len(rows) != total:
                raise _incomplete_listing_error(
                    office,
                    f"received {len(rows)} levels but the upstream total is {total}",
                    temporary=True,
                )
            return rows
        if not isinstance(nxt, str) or not nxt:
            raise _incomplete_listing_error(
                office, f"the upstream next-page cursor is malformed ({nxt!r})", temporary=True
            )
        if nxt in seen or nxt == cursor:
            raise _incomplete_listing_error(
                office, "the upstream page cursor repeated", temporary=True
            )
        seen.add(nxt)
        cursor = nxt
    raise _incomplete_listing_error(
        office,
        f"more than {MAX_LEVEL_PAGES} pages ({len(rows)} levels so far)",
        temporary=False,
    )


def resolve_applicable_level(
    office: str,
    *,
    location: str,
    parameter: str,
    at: datetime,
) -> dict[str, Any] | None:
    """Pick the level row whose `levelDate` is the latest <= `at`.

    Honors `expirationDate`: a row is applicable only if expirationDate is
    null OR > `at`. Returns None when no row matches.
    """
    rows = list_levels(office, location=location, parameter=parameter)
    survivors = applicable_revisions(rows, at=at)
    if not survivors:
        return None
    return max(
        survivors,
        key=lambda r: _coerce_dt(r.get("level-date") or r.get("levelDate")) or at,
    )


def applicable_revisions(rows: list[dict[str, Any]], *, at: datetime) -> list[dict[str, Any]]:
    """One row per `level_id`: the revision in force at `at`.

    CDA's `/levels` listing returns every revision of a level (#162: FOSS had
    a 1900 and a 1961 row for most ids). Keep, per id, the latest `level-date`
    <= `at` whose `expiration-date` is null or > `at`. Undated rows are
    skipped; equal dates keep listing order; output keeps first-seen id order.
    If the newest revision has expired, an older unexpired revision is kept
    (CWMS may have superseded it); known limitation.
    """
    best: dict[str, tuple[datetime, dict[str, Any]]] = {}
    order: list[str] = []
    for row in rows:
        level_id = level_id_of(row)
        if level_id is None:
            continue
        level_date = _coerce_dt(row.get("level-date") or row.get("levelDate"))
        if level_date is None or level_date > at:
            continue
        exp = _coerce_dt(row.get("expiration-date") or row.get("expirationDate"))
        if exp is not None and exp <= at:
            continue
        current = best.get(level_id)
        if current is None:
            order.append(level_id)
            best[level_id] = (level_date, row)
        elif level_date > current[0]:
            best[level_id] = (level_date, row)
    return [best[level_id][1] for level_id in order]


def fetch_level_value(
    level_id: str,
    *,
    office: str,
    effective_date: datetime,
    unit: str,
    at: datetime | None = None,
) -> dict[str, Any]:
    """Read a single level value.

    `effective_date` selects the level revision (the `effective-date` query
    param). `at` is the instant the threshold is evaluated (the observation
    timestamp); it defaults to `effective_date`. Only a seasonal read uses
    `at`, as its query window.

    `unit` should be a real unit such as `ft`. A seasonal level refuses `EN` and
    `SI` with `upstream_error`: the endpoint behind it answers `EN` with metric
    values labelled EN.

    Constant levels return the configured scalar. Every return carries
    `evaluated_at`. `unit` in the result is the one the payload reported, or None: it is
    never assumed from the request (#277). `value` is None when it is not a finite number.
    """
    at = at or effective_date
    with upstream_call(f"/levels/{level_id}", operation=f"level lookup for {office}/{level_id}"):
        data = ll_api.get_location_level(
            level_id=quote(level_id, safe=""),  # cwms-python does not encode it
            office_id=office,
            effective_date=effective_date,
            unit=unit,
        )
    payload = require_record(
        data.json if hasattr(data, "json") else data,
        endpoint=f"/levels/{level_id}",
        operation="level lookup",
        field="level_id",
        value=level_id,
    )

    constant = _constant_value_from(payload)
    if constant is not None:
        return {
            "level_id": level_id,
            "office_id": office,
            "effective_date": effective_date.isoformat(),
            "variety": "constant",
            "value": constant,
            "unit": _reported_unit(payload),
            "source_workaround": None,
            "evaluated_at": at.isoformat(),
        }

    if _is_seasonal(payload):
        return _seasonal_value(
            level_id=level_id,
            office=office,
            effective_date=effective_date,
            unit=unit,
            level_payload=payload,
            at=at,
        )

    # TimeSeries / Virtual / unknown varieties — return the bare payload as a
    # passthrough; future milestones can add proper handling.
    return {
        "level_id": level_id,
        "office_id": office,
        "effective_date": effective_date.isoformat(),
        "variety": "other",
        "value": None,
        "unit": _reported_unit(payload),
        "source_workaround": None,
        "raw": payload,
        "evaluated_at": at.isoformat(),
    }


# Vocabulary -> zone. Terms match as whole words. Rules run in this order: a
# name with "flood" plus a base/bottom/start word, or an explicit conservation
# ceiling, is `watch` (the pool has entered the flood-control zone); floors
# next, so a floor name never reads as a flood crossing; then `flood`, then
# `action` and `watch` last. Anything else is an unrecognized name (zone None)
# and never downgrades a recognized crossing.
_FLOOD_FLOOR_WORDS = ("bottom", "base", "begin", "begins", "beginning", "start", "starts")
_CEILING_TERMS = (
    "top of conservation",
    "top of constant conservation",
    "top of multipurpose",
    "top of normal",
    "top of joint",
    "rule curve",
    "guide curve",
    "bottom of flood",
)
_FLOOR_TERMS = ("inactive", "bottom", "streambed", "dead", "invert", "minimum")
_FLOOD_TERMS = ("flood",)
_ACTION_TERMS = ("action", "warning", "surveillance")
_WATCH_TERMS = ("watch", "monitor")
_SEVERITY = {"nominal": 0, "watch": 1, "action": 2, "flood": 3}


def _word_pattern(terms: tuple[str, ...]) -> re.Pattern[str]:
    return re.compile(rf"\b(?:{'|'.join(re.escape(t) for t in terms)})\b")


_FLOOD_FLOOR_RE = _word_pattern(_FLOOD_FLOOR_WORDS)
_CEILING_RE = _word_pattern(_CEILING_TERMS)
_FLOOR_RE = _word_pattern(_FLOOR_TERMS)
_FLOOD_RE = _word_pattern(_FLOOD_TERMS)
_ACTION_RE = _word_pattern(_ACTION_TERMS)
_WATCH_RE = _word_pattern(_WATCH_TERMS)


def level_zone(specified_level_id: str) -> str | None:
    """The zone a crossed level implies, from its name; None when unrecognized."""
    name = specified_level_id.casefold()
    if _CEILING_RE.search(name) or (_FLOOD_RE.search(name) and _FLOOD_FLOOR_RE.search(name)):
        return "watch"
    if _FLOOR_RE.search(name):
        return "nominal"
    if _FLOOD_RE.search(name):
        return "flood"
    if _ACTION_RE.search(name):
        return "action"
    if _WATCH_RE.search(name):
        return "watch"
    return None


def classify(
    observation: float | None,
    thresholds: list[dict[str, Any]],
) -> tuple[str, list[dict[str, Any]]]:
    """Classify an observation against the active thresholds (#162).

    Returns `(status_class, annotated_thresholds)`. Each threshold is annotated
    with `relation` (above/at/below), `delta`, and `zone` (`level_zone`).
    `status_class` is the most severe zone among crossed (at/above) recognized
    levels -- flood > action > watch > nominal -- so a crossed floor or an
    unrecognized level can never mask a crossed flood stage. `unknown` when
    there is no observation, no thresholds, no level above a floor (watch, action or
    flood zone) was evaluated (#294), only unrecognized levels were
    crossed, or the worst recognized crossing is a floor and a crossed
    unrecognized level lies above it (a floor cannot vouch for what is above
    it); otherwise `nominal`. `explain_unknown` says which. Annotated
    thresholds are sorted by value descending, then name, for determinism.

    Bare numbers are compared: the caller must already have checked that every threshold
    is in the observation's unit (`values._resolve_raw`, #277). A non-finite observation
    is `unknown` and a non-finite threshold is skipped (#280).
    """
    if finite_float(observation) is None or observation is None:
        return "unknown", thresholds
    annotated: list[dict[str, Any]] = []
    for t in thresholds:
        value = finite_float(t.get("value"))
        if value is None:
            continue
        relation = "above" if observation > value else "below" if observation < value else "at"
        annotated.append(
            {
                **t,
                "relation": relation,
                "delta": observation - value,
                "zone": level_zone(str(t.get("specified_level_id", ""))),
            }
        )
    annotated.sort(key=lambda t: (-t["value"], str(t.get("specified_level_id", ""))))
    return _decide(annotated)[0], annotated


#: Why a fully computed lookup still gives `unknown` (#301).
UNKNOWN_UNRECOGNIZED_CROSSED = "unrecognized_level_crossed"
UNKNOWN_NO_FLOOD_SIDE_LEVEL = "no_flood_side_level"


def _decide(annotated: list[dict[str, Any]]) -> tuple[str, dict[str, Any] | None]:
    """`(status_class, why_unknown)` for thresholds annotated by `classify`.

    A crossed unrecognized level is reported before a missing flood-side level when
    both apply: it names something the caller can look at.
    """
    if not annotated:
        return "unknown", None
    crossed = [t for t in annotated if t["relation"] in {"above", "at"}]
    recognized = [t for t in crossed if t["zone"] is not None]
    worst = max((t["zone"] for t in recognized), key=lambda z: _SEVERITY[z], default="nominal")
    if worst != "nominal":
        return worst, None
    # Only floors (or nothing recognized) crossed: a floor vouches for what is at or
    # below it, never for an unrecognized level above it.
    top_floor = max((t["value"] for t in recognized), default=float("-inf"))
    blockers = [
        str(t.get("specified_level_id", ""))
        for t in crossed
        if t["zone"] is None and t["value"] > top_floor
    ]
    if blockers:
        return "unknown", {
            "reason": UNKNOWN_UNRECOGNIZED_CROSSED,
            "levels": list(dict.fromkeys(blockers)),
        }
    if not any(_SEVERITY.get(t["zone"], 0) for t in annotated):
        return "unknown", {"reason": UNKNOWN_NO_FLOOD_SIDE_LEVEL, "levels": []}
    return "nominal", None


def explain_unknown(annotated: list[dict[str, Any]]) -> dict[str, Any] | None:
    """`{reason, levels}` when `classify` gave `unknown` for these thresholds, else None."""
    return _decide(annotated)[1]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------


def unidentified_applicable_rows(rows: list[dict[str, Any]], *, at: datetime) -> int:
    """Rows with no level id that are otherwise in force at `at` (#221).

    `applicable_revisions` cannot key these, so it drops them; the caller reports
    them as unresolved instead of letting a valid sibling vouch for the listing.
    """
    n = 0
    for row in rows:
        if level_id_of(row) is not None:
            continue
        level_date = _coerce_dt(row.get("level-date") or row.get("levelDate"))
        if level_date is None or level_date > at:
            continue
        exp = _coerce_dt(row.get("expiration-date") or row.get("expirationDate"))
        if exp is not None and exp <= at:
            continue
        n += 1
    return n


def level_id_of(row: dict[str, Any]) -> str | None:
    """A level row's id, under whichever spelling the payload uses."""
    for key in _LEVEL_ID_KEYS:
        v = row.get(key)
        if isinstance(v, str) and v:
            return v
    return None


def _level_entries(payload: Any) -> list[dict[str, Any]] | None:
    """Rows of a levels payload, or None when no known shape matches.

    A bare dict is one level only if it carries a level id; the `{}` that
    cwms-python returns for an empty body is not a level (#152). A real empty
    listing is `{"levels": []}`.
    """
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return None
    for key in ("entries", "items", "values", "levels"):
        v = payload.get(key)
        if isinstance(v, list):
            return v
    if level_id_of(payload) is not None:
        return [payload]
    return None


def _coerce_dt(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str):
        try:
            parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)
    return None


def _constant_value_from(payload: dict[str, Any]) -> float | None:
    for key in ("constant-value", "constantValue", "level-value", "levelValue"):
        value = finite_float(payload.get(key))
        if value is not None:
            return value
    return None


def _reported_unit(payload: dict[str, Any]) -> str | None:
    return physical_unit(payload.get("level-units-id") or payload.get("levelUnitsId"))


def _is_seasonal(payload: dict[str, Any]) -> bool:
    return any(payload.get(k) for k in _SEASONAL_KEYS)


def _seasonal_value(
    *,
    level_id: str,
    office: str,
    effective_date: datetime,
    unit: str,
    level_payload: dict[str, Any],
    at: datetime | None = None,
) -> dict[str, Any]:
    """A seasonal level's value at `at` (default `effective_date`).

    Reads the one-hour window starting at `at`. CDA picks the revision in force
    itself: the endpoint has no `effective-date` parameter, so `effective_date`
    is only reported back.
    """
    at = at or effective_date
    endpoint = f"/levels/{level_id}/timeseries"
    operation = f"seasonal level value for {office}/{level_id}"
    if unit.upper() in {"EN", "SI"}:
        # `values._resolve_raw` never gets here without a unit; this guards direct callers.
        raise CwmsToolsError.of(
            ErrorCode.UPSTREAM_ERROR,
            f"No {operation}: it needs a unit such as 'ft', but only the unit system "
            f"{unit!r} is known.",
        )
    with upstream_call(endpoint, operation=operation):
        data = ll_api.get_level_as_timeseries(
            location_level_id=quote(level_id, safe=""),  # cwms-python does not encode it
            office_id=office,
            unit=unit,
            begin=at,
            end=at + timedelta(hours=1),
            interval="1Hour",
        )
    payload = require_collection(
        data.json,
        keys=("values",),
        endpoint=endpoint,
        operation=operation,
        field="level_id",
        value=level_id,
    )
    return {
        "level_id": level_id,
        "office_id": office,
        "effective_date": effective_date.isoformat(),
        "variety": "seasonal",
        "value": _first_value_from(payload),
        "unit": physical_unit(payload.get("units") or payload.get("unit")),
        "source_workaround": None,
        "level_config": level_payload,
        "evaluated_at": at.isoformat(),
    }


def _first_value_from(payload: dict[str, Any]) -> float | None:
    values = payload.get("values")
    if isinstance(values, list) and values:
        row = values[0]
        if isinstance(row, list) and len(row) >= 2:
            return finite_float(row[1])
    return None


__all__ = [
    "applicable_revisions",
    "classify",
    "fetch_level_value",
    "level_zone",
    "list_levels",
    "resolve_applicable_level",
]
