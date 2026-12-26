"""Task-completing logic for the four place tools (M4).

This module is the layer between the MCP/CLI adapters and the per-resource
wrappers in `core.catalog`, `core.locations`, `core.projects`, and
`core.publishers`. It produces the response shapes declared in
`core.models` — task-response models, not raw upstream DTOs.
"""

from __future__ import annotations

import itertools
from collections import Counter
from typing import Any

from cwms_tools.core import (
    catalog,
    concurrency,
    depth,
    locations,
    locks,
    offices,
    pagination,
    progress,
    projects,
    publishers,
)
from cwms_tools.core.errors import CwmsToolsError, ErrorCode, RepairIntent
from cwms_tools.core.geo import BBox, GeoPoint, filter_by_bbox

DEFAULT_SEARCH_LIMIT: int = 50
DEFAULT_BROWSE_LIMIT: int = 50

#: Most rows one search or browse page returns (#232). Measured 2026-12-24 at 200 rows,
#: full detail: 160-475 KB in SWT, NWDP, SAM, MVS and LRN. It bounds rows, not bytes:
#: at full detail `co_located` has no cap, and NWDM pages reach 3 MB where rows list 700
#: siblings. Summary carries only `co_located_count` (#296).
MAX_PAGE_LIMIT: int = 200


def _fanout_budget() -> int:
    """How many uncached offices we will fetch per `search_places` call.

    Delegates to the shared `concurrency.fanout_budget()` so this and
    `publishers_for_parameter` enforce one identical cap; kept as a thin
    module-local seam that tests monkeypatch.
    """
    return concurrency.fanout_budget()


def _normalize_office_arg(office: str | list[str] | None) -> list[str] | None:
    """Return the explicit office list, or None to mean "use the implicit scope"."""
    if office is None:
        return None
    if isinstance(office, str):
        return [office]
    seen: set[str] = set()
    out: list[str] = []
    for o in office:
        if o not in seen:
            seen.add(o)
            out.append(o)
    return out


def _normalize_state_arg(state: str | None, *, office: str | list[str] | None) -> str | None:
    """Validate `state` before any upstream call (#188): upper-cased code, or None.

    `state` with `office` (even `[]`) is a `usage_error` rather than a silent
    intersection; an unknown or blank code is `invalid_field`."""
    if state is None:
        return None
    if office is not None:
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            "Pass `state` or `office`, not both.",
            field="state",
            value=state,
            reason="`state` selects the offices to search; drop one of the two.",
        )
    return _validate_state_code(state)


def _validate_state_code(state: str) -> str:
    """Upper-cased two-letter state code; an unknown or blank code is `invalid_field`.

    Shared by search (`_normalize_state_arg`, which adds office exclusivity) and
    browse (#229, where `state` is a row filter that combines with `office`)."""
    offices.offices_for_state(state)  # raises invalid_field for an unknown code
    return state.strip().upper()


def validate_limit(limit: int, cursor: str | None = None) -> None:
    """Refuse a page size outside 1..`MAX_PAGE_LIMIT` before any upstream work (#232).

    The MCP handlers also call this before queueing, so a busy worker pool cannot turn
    a bad limit into a timeout.

    The suggested retry repeats the caller's `cursor`, so a malformed one is reported
    first (`invalid_cursor`): otherwise the retry would echo it and fail again (#285).
    """
    if type(limit) is int and 1 <= limit <= MAX_PAGE_LIMIT:
        return
    if cursor is not None:
        pagination.decode_cursor(cursor)
    raise CwmsToolsError.of(
        ErrorCode.INVALID_FIELD,
        f"limit must be from 1 to {MAX_PAGE_LIMIT}.",
        field="limit",
        value=limit,
        reason="No single call returns every row. Follow `next_cursor` while `has_more` is true.",
        repair_intent=RepairIntent("page_with_cursor", {"limit": MAX_PAGE_LIMIT}),
    )


def validate_search_request(
    *,
    office: str | list[str] | None,
    state: str | None,
    limit: int,
    cursor: str | None = None,
) -> str | None:
    """Local checks for a search, shared with the MCP pre-queue check; returns the state code.

    Scope before `limit`: the bad-limit retry repeats the caller's scope arguments, so
    it must not be offered for a scope that can never run (#305).
    """
    state_code = _normalize_state_arg(state, office=office)
    validate_limit(limit, cursor)
    return state_code


def search_places(
    query: str,
    *,
    office: str | list[str] | None = None,
    state: str | None = None,
    parameter: str | None = None,
    limit: int = DEFAULT_SEARCH_LIMIT,
    cursor: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """`cwms_search_places` — name resolution with enrichment.

    Returns the SearchPlacesResult shape: ghost-filtered + co-located, ranked
    so usable records (data here or at a `data_at` sibling) come first, and among
    them an exact catalog id, then an exact public name (any case), ahead of partial
    matches (`_match_rank`, #297). Each barren result carries a
    `data_at` repair hint listing co-located siblings that DO publish data
    (the depth-tagged child case from Lake Washington / UBLW_S1 — the parent
    is empty but `UBLW_S1-D21,0ft` holds the actual sensors).

    `office`: a single office code, an explicit list of office codes, or
    `None` to use the cached scope. `None` fans out only across offices
    whose unfiltered locations catalog is already cached this session;
    unbounded discovery is intentionally avoided. When no curated office is
    cached and `query` is not blank, `None` instead seeds the scope from the
    whole curated list (`offices.discovery_office_candidates()`, #231): the
    budget takes the first batch, the rest are reported as budget skips, and
    the continuation is the one that explicit list would get (never
    `cached_scope_incomplete`); `office` is still echoed as `None`. Pass an
    explicit list to widen. New (uncached) offices in the list are capped per call by
    `_fanout_budget()`; offices not fetched are listed under
    `offices_skipped_for_budget` — re-call with those offices in `office`
    to widen. This is the signal for *scope* incompleteness (offices never
    searched at all) and is orthogonal to `truncated`/`has_more` (which
    describe *row* completeness within the offices that WERE searched):
    `truncated: false` never implies every requested office was searched —
    check `offices_skipped_for_budget` for that. When the resolved scope is
    empty (a blank-`query` search with no cached offices, which reads whole
    office catalogs and so never starts discovery), the response carries
    a top-level `repair_hint` (`next_step` `no_offices_in_scope`): a ready-to-use
    retry call naming the curated data-bearing office list (priority order)
    under `repair_hint.arguments.office`. Separately, whenever any office was
    skipped for the fan-out budget (#161), the response sets `partial: true`
    and carries a `repair_hint` (`next_step` `offices_skipped_for_budget`) whose
    `arguments.office` is the budget-skipped offices, followed (when `office` was
    omitted) by the curated offices not yet searched. Once this call has a
    usable match (`_has_actionable_match`), a budget skip instead carries the
    optional `next_step` `match_found_offices_skipped` (#191): same `arguments`, but the
    agent may stop if a result answers the query. The same optional hint follows a usable
    match when only cached offices were searched, naming the other curated offices;
    `offices_not_searched_count` counts them, and `partial` stays unset because the
    offices that were searched are complete (#297). Keep following any other
    `repair_hint`; the chain ends when a response carries no `repair_hint`.
    Budget hints carry no `cursor` or `limit` (a cursor locks the office set
    it was minted for) and are not attached on a cursor continuation. An
    implicit search widens whenever no match is usable
    (`_has_actionable_match`), so barren records in a warm office do not end
    it (#187). A fresh, non-empty search with no usable match and no
    `repair_hint` carries `scope_note` instead: informational, never a
    continuation, saying only `offices_searched` were covered.

    `state`: optional two-letter USPS code (#188), mutually exclusive with
    `office`. It only selects the office scope — the districts whose static
    coverage (`offices.DISTRICT_COVERAGE`) includes it, NW stubs swapped for
    their rollup, in `offices.offices_for_state` order — and searches them as
    an explicit list: budget hints carry the remaining state offices (as
    `office`, without `state`) and never widen outside them. Rows are not
    filtered by their own state, so a match may lie outside it; an exhausted
    state scope is not proof of absence (`scope_note`). On a cursor
    continuation the cursor's locked offices apply; `state` must match the
    one the cursor was minted with.

    `parameter`: optional CWMS parameter code (e.g. `Temp-Water`). When
    set, data-bearing rows that do not publish this parameter are dropped
    from `results`; barren rows are kept only when their `data_at`
    siblings publish the parameter (the depth-sensor repair case). The
    response carries `nearby_non_matching_count` so the agent sees how
    much was filtered without paying for the filtered rows themselves.
    When every match is dropped and no whole-office catalog read this call
    publishes `parameter` (a likely typo, e.g. `Stro` or `elev`), the
    response adds `parameter_suggestions`: similar published codes, advisory
    only (#97). It changes neither `repair_hint`, `scope_note` nor `partial`:
    the code may still be published in an office a later hop searches.
    `nearby_non_matching_count` counts confirmed non-matches only (#224): when
    the whole-office read used for sibling discovery fails, that office is
    reported once as `"<office>: sibling_lookup_failed (<code>)"` in
    `partial_reasons` (`<code>` is the ErrorCode value, or
    `internal_error: <ExcType>` for an unexpected error, never its message) with
    `partial: true`, on the `parameter` path and the no-parameter `data_at`
    path alike; unresolved barren rows there can be absent from both `results`
    and the count.

    `limit` is the page size: 1 to `MAX_PAGE_LIMIT`, default 50. An
    integer out of range is `invalid_field` (#232). It bounds the response,
    not the work behind it: every page gathers and ranks all matches again,
    from cached catalogs when they are still fresh.

    Pagination: when the result set exceeds `limit`, the response sets
    `has_more: true` and returns an opaque `next_cursor` — `total_count`
    reports the full size. Pass `next_cursor` back as `cursor` to fetch the
    next page; the cursor locks the searched office set and the
    query/parameter, so continuation is deterministic. `truncated` stays
    `false` here: unlike a genuine hard cap, every row beyond `limit` is
    still reachable via `next_cursor`, so it never means "unrecoverable"
    for this tool (#73). A stale cursor (changed query/parameter, or a
    catalog that shifted) raises an `invalid_cursor` error — restart
    without `cursor`.
    """
    state_code = validate_search_request(office=office, state=state, limit=limit, cursor=cursor)
    # `state` joins the hash only when set, so a state-free search keeps its
    # hash; a continuation still needs a matching `order` (`ensure_order`).
    req = pagination.request_hash(
        {"q": query, "parameter": parameter, **({"state": state_code} if state_code else {})}
    )
    (
        decoded,
        offset,
        offices_searched,
        offices_skipped,
        partial_reasons,
        asked_single,
        office_echo,
        cold_discovery,
    ) = _resolve_scope(
        office=office if state_code is None else offices.offices_for_state(state_code),
        # A blank query skips the name filter and reads whole office catalogs,
        # so it never starts discovery on its own (#231).
        discover=bool(query.strip()),
        cursor=cursor,
        req=req,
        use_cache=use_cache,
    )
    # With `state`, the caller passed no `office`; `state` is echoed instead.
    office_echo = office_echo if state_code is None else None

    gathered, gather_reasons, temporary_errored = _gather_enriched(
        offices_searched,
        query,
        use_cache=use_cache,
        reraise_single=asked_single and not offices_skipped,
    )
    partial_reasons.extend(gather_reasons)
    partial_reasons.extend(_enrichment_reasons(gathered))
    observed: dict[str, set[str]] = {}
    sibling_failures: dict[str, str] = {}
    enriched, filtered_out = _apply_parameter_filter(
        gathered,
        parameter,
        use_cache=use_cache,
        observed=observed,
        failed=sibling_failures,
    )
    partial_reasons.extend(
        f"{office_id}: sibling_lookup_failed ({cause})"
        for office_id, cause in sibling_failures.items()
    )
    enriched.sort(key=lambda r: _match_rank(r, query))
    total_count = len(enriched)
    # Ordered identities: enrichment that recovers between pages can reorder
    # rows without changing the total, which would skip or repeat rows (#190).
    order = pagination.request_hash({"rows": [[r["office_id"], r["name"]] for r in enriched]})
    if decoded is not None:
        pagination.ensure_total(decoded, total=total_count)  # catalog-shift guard
        pagination.ensure_order(decoded, order=order)

    next_cursor: str | None = None
    next_offset = offset + limit
    page = enriched[offset:next_offset]
    has_more = next_offset < total_count
    if has_more:
        next_cursor = pagination.encode_cursor(
            {
                "v": pagination.CURSOR_VERSION,
                "kind": "search_places",
                "off": next_offset,
                "req": req,
                "offices": offices_searched,
                "total": total_count,
                "order": order,
            }
        )

    results = [
        {
            "office_id": r["office_id"],
            "name": r["name"],
            "public_name": r.get("public_name"),
            "location_kind": r.get("location_kind"),
            "latitude": r.get("latitude"),
            "longitude": r.get("longitude"),
            "depth": depth.parse_depth(r["name"]),
            "parameter_count": r["parameter_count"],
            "parameters": r.get("parameters", []),
            "publishers": r["publishers"],
            "last_data_timestamp": r.get("last_data_timestamp"),
            "co_located": r.get("co_located", []),
            "data_at": r.get("data_at", []),
            "enrichment_incomplete": r.get("enrichment_incomplete"),
            # The unfiltered upstream location DTO (#74) — `shaping.shape_place_detail`
            # strips this in `summary` mode; only `detail=full` keeps it.
            "raw": r.get("raw"),
        }
        for r in page
    ]

    response: dict[str, Any] = {
        "query": query,
        "office": office_echo,
        **({"state": state_code} if state_code is not None else {}),
        "offices_searched": offices_searched,
        "offices_skipped_for_budget": offices_skipped,
        "results": results,
        "total_count": total_count,
        # `limit` never makes rows unrecoverable — `next_cursor` can always
        # page through the rest — so `truncated` stays False here; `has_more`
        # is the pagination signal (#73).
        "truncated": False,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "limit": limit,
    }
    if parameter is not None:
        response["parameter"] = parameter
        response["nearby_non_matching_count"] = filtered_out
        suggestions = _parameter_suggestions(parameter, gathered, enriched, observed)
        if suggestions:
            response["parameter_suggestions"] = suggestions
    actionable = _has_actionable_match(enriched)
    # A cold discovery scope came from the curated list, not the cache, so
    # it continues like the explicit list the old empty-scope hint named.
    implicit_scope = (
        office is None and state_code is None and decoded is None and not cold_discovery
    )
    uncached = (
        [o for o in offices.discovery_office_candidates() if o not in offices_searched]
        if implicit_scope and offices_searched
        else []
    )
    # Coverage the response would otherwise hide: only cached offices were read (#297).
    not_searched = len(set(uncached) - set(offices_skipped))
    if not_searched:
        response["offices_not_searched_count"] = not_searched
    extra_reasons, repair_hint = _continuation(
        query,
        parameter,
        implicit_scope=implicit_scope,
        uncached=uncached,
        offices_searched=offices_searched,
        offices_skipped=offices_skipped,
        temporary_errored=temporary_errored,
        actionable=actionable,
    )
    partial_reasons.extend(extra_reasons)
    if partial_reasons:
        response["partial"] = True
        response["partial_reasons"] = partial_reasons
    # An office whose read failed was not searched, so it says nothing about the words.
    if decoded is None and not gathered and len(gather_reasons) < len(offices_searched):
        response.update(
            _query_hint(query, office=office_echo, state=state_code, parameter=parameter)
        )
    if repair_hint is not None:
        response["repair_hint"] = repair_hint
    elif (
        decoded is None
        and offices_searched
        and not actionable
        and not any(r.get("enrichment_incomplete") for r in enriched)
    ):
        # An unenriched match may hold data, so "nothing has data" is unproven.
        response["scope_note"] = dict(_SCOPE_NOTE)
    return response


#: Words too common in CWMS names to search for alone.
_GENERIC_WORDS = frozenset(
    (  # noqa: SIM905 - a word list
        "a and at below above canal creek dam dams ds gage gauge lake lakes lk lock locks near "
        "of pool power powerhouse project res reservoir river station tailwater the us"
    ).split()
)


def _shorter_query(query: str) -> str | None:
    """A shorter fragment of a multi-word `query` worth trying, or None.

    The first run of words that are not generic ("Fort Peck Dam Montana" -> "Fort Peck").
    When that is the whole query, its last word goes ("Foss Oklahoma" -> "Foss"). Spaces
    count in a match, so a query with extra ones is first retried without them.
    """
    words = query.split()
    if words and " ".join(words) != query:
        return " ".join(words)

    def generic(word: str) -> bool:
        return word.casefold().strip(".,;:()'\"&") in _GENERIC_WORDS | {""}

    run = list(itertools.takewhile(lambda w: not generic(w), itertools.dropwhile(generic, words)))
    if len(run) == len(words):
        run = run[:-1]
    return " ".join(run).strip(".,;:()") or None


def _query_hint(
    query: str,
    *,
    office: str | list[str] | None,
    state: str | None,
    parameter: str | None,
) -> dict[str, Any]:
    """`query_hint` for a multi-word query that matched no name: the same search with
    fewer words (#302). Empty when there is no shorter query worth trying.

    Something to try, not a diagnosis: the place may also be in another office.
    """
    shorter = _shorter_query(query)
    if shorter is None:
        return {}
    scope = {"office": office, "state": state, "parameter": parameter}
    hint = {
        "reason": "multi_word_no_match",
        "message": (
            "No name or description in the offices read successfully contains this exact phrase. "
            "Try the shorter `arguments.query` before searching other offices."
        ),
        "tool": "cwms_search_places",
        "arguments": {"query": shorter, **{k: v for k, v in scope.items() if v is not None}},
    }
    return {"query_hint": hint}


_INCOMPLETE_ADVICE: dict[str, str] = {
    "batch_limit": "too many matches to enrich; narrow the query",
    "pattern_too_long": "id too long to look up; use cwms_list_parameters on it",
}


def _enrichment_reasons(rows: list[dict[str, Any]]) -> list[str]:
    """One `partial_reasons` entry per office with unenriched matches (#190).

    Every distinct cause is kept, with its remedy; an upstream failure keeps
    its error code and whether it was temporary.
    """
    totals: dict[str, int] = {}
    causes: dict[str, dict[str, int]] = {}
    for r in rows:
        office_id = r["office_id"]
        totals[office_id] = totals.get(office_id, 0) + 1
        reason = r.get("enrichment_incomplete")
        if not reason:
            continue
        err = r.get("enrichment_error") or {}
        if reason == "upstream_error":
            code = err.get("code", "upstream_error")
            wait = err.get("retry_after_ms")
            if not err.get("temporary"):
                cause = f"{code}: use cwms_list_parameters on a specific match"
            elif wait:
                cause = f"{code} (temporary): search again after {wait} ms"
            else:
                cause = f"{code} (temporary): search again"
        else:
            cause = f"{reason}: {_INCOMPLETE_ADVICE[reason]}"
        per_office = causes.setdefault(office_id, {})
        per_office[cause] = per_office.get(cause, 0) + 1
    out: list[str] = []
    for office_id, per_office in causes.items():
        count = sum(per_office.values())
        detail = "; ".join(f"{n} {cause}" for cause, n in per_office.items())
        out.append(
            f"{office_id}: enrichment_incomplete ({count} of {totals[office_id]} matches "
            f"not checked for data — {detail})"
        )
    return out


def _is_usable(row: dict[str, Any]) -> bool:
    """The row publishes data itself, or its `data_at` names a sibling that does."""
    return row.get("parameter_count", 0) > 0 or bool(row.get("data_at"))


def _match_rank(row: dict[str, Any], query: str) -> tuple[bool, int, bool, int, str, str]:
    """Sort key: ghosts last, then exact catalog id, exact public name, partial match (#297).

    An exact match on a ghost never outranks data. A row whose data could not be checked
    is not a known ghost: it follows the usable rows of its own tier. Ties keep the
    older order: most parameters, then office and name.
    """
    unusable = not _is_usable(row)
    ghost = unusable and not row.get("enrichment_incomplete")
    tier = catalog.match_tier(row["name"], row.get("public_name"), query)
    return (ghost, tier, unusable, -row["parameter_count"], row["office_id"], row["name"])


def _has_actionable_match(rows: list[dict[str, Any]]) -> bool:
    """True when any match (every page, after the parameter filter) is `_is_usable`.

    One predicate drives both the implicit-scope widening and `scope_note`
    (#187): a warm office matching only barren records must not end the
    search before the office that holds the data is reached."""
    return any(_is_usable(r) for r in rows)


#: Informational, not a continuation: attached when a fresh search found no
#: usable match and has no `repair_hint` left, so a finished chain is not read
#: as "not in CWMS" (#187). Static text, so it never echoes caller input.
_SCOPE_NOTE: dict[str, str] = {
    "reason": "searched_offices_only",
    "message": (
        "No match with data was returned for this query (and `parameter`, when "
        "set) from this call's `offices_searched`. An office whose `partial_reasons` "
        "entry reports a failed search was not actually searched; a "
        "`sibling_lookup_failed` entry means the office was searched but its "
        "co-located siblings could not be checked, so data may sit beside a "
        "returned record. Other CWMS "
        "offices were not searched, so this does not show the place is absent "
        "from CWMS; keep results from earlier `repair_hint` hops. To widen, pass "
        "`office` explicitly: valid codes and region hints are at "
        "`cwms_list_offices` / `cwms://offices` (CLI: `cwms-tools offices`)."
    ),
    "tool": "cwms_list_offices",
}


def _continuation(
    query: str,
    parameter: str | None,
    *,
    implicit_scope: bool,
    uncached: list[str],
    offices_searched: list[str],
    offices_skipped: list[str],
    temporary_errored: list[str],
    actionable: bool,
) -> tuple[list[str], dict[str, Any] | None]:
    """Decide the continuation `partial_reasons` and `repair_hint` for a search.

    `implicit_scope` is true when a fresh search (no cursor) omitted `office` and
    `state` and its scope came from the cache; a cold discovery scope seeded from
    the curated list (#231) is not implicit and continues like an explicit list.
    `actionable` is `_has_actionable_match` over every match: an
    implicit search whose matches are all barren still widens (#187). Hints
    apply to that case, and — for the budget hint — to any fresh search; an
    explicit empty list is a deliberate "search nothing" and is never widened.
    `uncached` is the curated offices an implicit scope left out.
    Precedence: empty scope (#24) > budget continuation (#161) >
    partly-warm cache. After a usable match, either gap gets the optional
    `match_found_offices_skipped` hint instead (#191, #297). The budget hint restarts
    a fresh search (no cursor: a cursor locks the office set it was minted for)
    over the skipped offices; on an implicit scope the curated offices never
    searched ride along after them.
    Temporarily-errored offices are only reported (every hop), never re-carried:
    carrying them would let two persistently failing offices chain forever.
    """
    reasons: list[str] = []
    if temporary_errored:
        reasons.append(
            f"temporary_errors_not_retried: {', '.join(temporary_errored)} failed with a "
            "temporary upstream error and were not searched; retry them with `office`"
        )
    if uncached and not actionable:
        reasons.append(
            f"cached_scope_incomplete: {len(uncached)} curated office(s) not cached and "
            "therefore not searched; follow `repair_hint`"
        )
    if implicit_scope and not offices_searched:
        return reasons, _empty_scope_repair_hint(query, parameter)
    if actionable:
        if offices_skipped or uncached:
            return reasons, _match_found_repair_hint(query, parameter, offices_skipped, uncached)
        return reasons, None
    if offices_skipped:  # always empty on the cursor path, which rejects skips outright
        return reasons, _skipped_scope_repair_hint(query, parameter, offices_skipped, uncached)
    if uncached:
        return reasons, _cached_scope_repair_hint(query, parameter, uncached)
    return reasons, None


def _skipped_scope_repair_hint(
    query: str, parameter: str | None, skipped: list[str], also: list[str]
) -> dict[str, Any]:
    """Build the `repair_hint` for a search that skipped offices for budget.

    `arguments.office` is the skipped offices followed by `also` (deduplicated): the
    curated offices not yet searched when `office` was omitted, otherwise empty.
    """
    offices_next = list(dict.fromkeys([*skipped, *also]))
    args: dict[str, Any] = {"query": query, "office": offices_next}
    if parameter is not None:
        args["parameter"] = parameter
    return {
        "next_step": "offices_skipped_for_budget",
        "message": (
            f"{len(skipped)} office(s) were not searched because of the per-call fan-out "
            "budget. Retry with `office` set to `arguments.office` (the skipped offices, then "
            "any curated offices not yet searched); keep following `repair_hint` while "
            "one is present (one whose `next_step` is `match_found_offices_skipped` is optional). "
            "The chain ends when a response carries no `repair_hint`."
        ),
        "tool": "cwms_search_places",
        "arguments": args,
    }


def _match_found_repair_hint(
    query: str, parameter: str | None, skipped: list[str], uncached: list[str]
) -> dict[str, Any]:
    """Build the optional `repair_hint` for offices left out after a usable match (#191).

    `arguments.office` is the budget-skipped offices, then the curated offices an
    implicit scope left out because they were not cached (#297). Same `arguments` shape
    as the budget hint; the distinct
    `next_step` lets an agent stop without parsing `message`. Continuing stays
    possible because a same-named place can sit in a later office (#191's
    Folsom run found a second one two hops on).
    """
    offices_next = list(dict.fromkeys([*skipped, *uncached]))
    args: dict[str, Any] = {"query": query, "office": offices_next}
    if parameter is not None:
        args["parameter"] = parameter
    why = (
        "because of the per-call fan-out budget"
        if len(skipped) == len(offices_next)
        else "because `office` was omitted and their catalogs are not cached"
        if not skipped
        else "because of the per-call fan-out budget or because their catalogs are not cached"
    )
    return {
        "next_step": "match_found_offices_skipped",
        "message": (
            "A match with data was found in the searched offices (see `results`, and "
            f"`next_cursor` when `has_more`). {len(offices_next)} office(s) were not searched "
            f"{why}. Following this hint is optional: "
            "stop if a result answers the query; call it with `arguments` to look for "
            "same-named places in the other offices."
        ),
        "tool": "cwms_search_places",
        "arguments": args,
    }


def _cached_scope_repair_hint(
    query: str, parameter: str | None, uncached: list[str]
) -> dict[str, Any]:
    """Build the `repair_hint` for a partly-warm cache with no usable match."""
    args: dict[str, Any] = {"query": query, "office": list(uncached)}
    if parameter is not None:
        args["parameter"] = parameter
    return {
        "next_step": "cached_scope_incomplete",
        "message": (
            "Only offices already cached were searched and nothing with data matched. Retry with "
            "`office` set to the curated offices that were not cached (priority order); "
            "keep following `repair_hint` while one is present (one whose `next_step` is "
            "`match_found_offices_skipped` is optional); the chain ends when a "
            "response carries no `repair_hint`."
        ),
        "tool": "cwms_search_places",
        "arguments": args,
    }


def _empty_scope_repair_hint(query: str, parameter: str | None) -> dict[str, Any]:
    """Build the `repair_hint` for an empty-scope `cwms_search_places` result.

    Echoes the caller's `query`/`parameter` and names the curated data-bearing
    office set so the hint is copy-paste retryable as the next call's `office`.
    """
    args: dict[str, Any] = {
        "query": query,
        "office": offices.discovery_office_candidates(),
    }
    if parameter is not None:
        args["parameter"] = parameter
    return {
        "next_step": "no_offices_in_scope",
        "message": (
            "No office catalog is cached yet and a blank query does not start discovery, "
            "so nothing was searched. Retry with a name, or with "
            "`office` set to this curated list (priority order; the budget takes the "
            "first few per call) and keep following `repair_hint` while one is present "
            "(one whose `next_step` is `match_found_offices_skipped` is optional); the chain "
            "ends when a response carries no `repair_hint`."
        ),
        "tool": "cwms_search_places",
        "arguments": args,
    }


def _resolve_scope(
    *,
    office: str | list[str] | None,
    discover: bool,
    cursor: str | None,
    req: str,
    use_cache: bool,
) -> tuple[
    dict[str, Any] | None, int, list[str], list[str], list[str], bool, str | list[str] | None, bool
]:
    """Resolve the office set to search, honoring a continuation cursor.

    Returns `(decoded_cursor, offset, offices_searched, offices_skipped,
    partial_reasons, asked_single, office_echo, cold_discovery)`; `office_echo` is the canonical
    requested scope (single code for a string, deduplicated list for a list,
    `None` when omitted; on the cursor path, the cursor's locked offices); `asked_single` is
    true when the caller asked for exactly one (canonical) office, so a failure there re-raises
    instead of degrading to a partial (#163). `cold_discovery` is true when a fresh search
    omitted `office`, no curated office's locations catalog was cached, and `discover` allowed
    seeding the scope from the whole curated list (#231): `_run_fanout` then takes the first
    budgeted batch and reports the rest as skipped, exactly as for that explicit list. On the
    cursor path the office set is bounded to the
    cursor's locked list — a forged cursor cannot WIDEN the fan-out beyond
    what `coerce_offices` structurally allows (at most `MAX_CURSOR_OFFICES`
    entries) — but that list is then re-run through `_run_fanout` (#72), the
    SAME uncached-office budget the fresh path enforces, so a forged cursor
    naming many never-cached offices cannot bypass the budget either. A
    legitimate cursor only ever locks in `offices_searched` from a prior page
    (see the `next_cursor` encode call below), and those offices are normally
    still cache-hot moments later, so this re-check is a no-op cost-wise for
    the real pagination flow. It DOES introduce one new, narrow failure mode
    versus the pre-#72 behavior (which unconditionally refetched every locked
    office regardless of cache state): if cache TTL evicts more than
    `_fanout_budget()` of the locked offices between pages, some now get
    budget-skipped here. Silently shrinking the searched set and hoping
    `ensure_total` catches the resulting mismatch would be both non-deterministic
    (only fires if the total happens to differ) and could silently under-report
    results if it doesn't — so instead this raises `invalid_cursor` immediately
    whenever continuation budgeting skips ANY previously-locked office,
    labeled distinctly from a genuine catalog-shift.
    """
    if cursor is None:
        requested = _normalize_office_arg(office)
        cold_discovery = False
        if requested is None:
            requested = offices.cached_offices_for_locations()
            if not requested and discover:
                requested = offices.discovery_office_candidates()
                cold_discovery = True
        explicit_empty = office is not None and not requested
        requested, invalid_reasons = _validate_offices(requested)
        asked_single = len(requested) + len(invalid_reasons) == 1
        office_echo: str | list[str] | None
        if office is None:
            office_echo = None
        elif isinstance(office, str):
            office_echo = requested[0] if requested else office
        else:
            office_echo = list(requested)
        offices_searched, offices_skipped, partial_reasons = _run_fanout(
            requested, use_cache=use_cache, explicit_empty=explicit_empty
        )
        return (
            None,
            0,
            offices_searched,
            offices_skipped,
            [*invalid_reasons, *partial_reasons],
            asked_single,
            office_echo,
            cold_discovery,
        )

    decoded = pagination.decode_cursor(cursor)
    # Cheap checks BEFORE upstream fan-out: kind, request hash, offset shape,
    # and a bounded/typed office set (a forged cursor must not widen the fan-out).
    offset = pagination.validate_continuation(decoded, kind="search_places", req=req)
    locked_offices = pagination.coerce_offices(decoded)
    _reject_unknown_cursor_offices(locked_offices)
    offices_searched, offices_skipped, partial_reasons = _run_fanout(
        locked_offices, use_cache=use_cache, explicit_empty=False
    )
    if offices_skipped:
        # A locked office fell out of budget (cache TTL evicted it, or the
        # cursor was forged). Reject outright rather than silently searching
        # a smaller set than the cursor promised.
        raise pagination.invalid_cursor(
            "cursor's locked office set no longer fits the per-call fan-out budget "
            "(cache expired, or the cursor is invalid); restart without `cursor`",
        )
    return (
        decoded,
        offset,
        offices_searched,
        offices_skipped,
        partial_reasons,
        len(offices_searched) == 1,
        _cursor_office_echo(office, locked_offices),
        False,
    )


def _reject_unknown_cursor_offices(locked_offices: list[str]) -> None:
    """Refuse a cursor naming an office no server-issued cursor could hold (#285).

    Page one locks canonical codes, so anything else is forged, and later errors would
    echo it as an office. An NW stub is a known code: the fan-out reports it.
    """
    for office in locked_offices:
        try:
            known = offices.require_known_office(office) == office
        except CwmsToolsError as err:
            known = err.envelope.code is ErrorCode.GHOST_OFFICE
        if not known:
            raise pagination.invalid_cursor("cursor office set is malformed")


def _cursor_office_echo(
    office: str | list[str] | None, locked_offices: list[str]
) -> str | list[str] | None:
    """Canonical scope echo on the cursor path: the cursor's locked (validated)
    offices, never the raw argument's spelling; same shape as the fresh path."""
    if office is None:
        return None
    if isinstance(office, str) and len(locked_offices) == 1:
        return locked_offices[0]
    return list(locked_offices)


def _validate_offices(requested: list[str]) -> tuple[list[str], list[str]]:
    """Canonicalize and deduplicate the requested offices (#163). A single
    invalid office raises (the agent gets the full envelope); in a fan-out it
    becomes a `"<office>: <code>"` partial reason and is dropped (NW stubs
    are kept so the fan-out reports their `ghost_office`). Dedup runs on
    the CANONICAL code (`["SWT", "swt"]` is one office), first occurrence wins."""
    valid: list[str] = []
    reasons: list[str] = []
    first_error: CwmsToolsError | None = None
    for office in requested:
        try:
            canonical = offices.require_known_office(office)
        except CwmsToolsError as err:
            if len(requested) == 1:
                raise
            first_error = first_error or err
            if err.envelope.code is not ErrorCode.GHOST_OFFICE:
                reasons.append(f"{office}: {err.envelope.code.value}")
                continue
            # NW stubs stay in the fan-out so the catalog guard reports
            # `"<office>: ghost_office"` exactly as before validation existed.
            canonical = office.upper()
        if canonical not in valid:
            valid.append(canonical)
    if not valid and first_error is not None:
        # Nothing valid survived an explicit list: raise rather than return an
        # ok:true "no offices in scope" result for offices the caller DID pass.
        raise first_error
    return valid, reasons


def _run_fanout(
    requested: list[str], *, use_cache: bool, explicit_empty: bool
) -> tuple[list[str], list[str], list[str]]:
    """Decide which offices to search; return (searched, skipped, reasons).

    Mirrors `publishers_index.publishers_for_parameter`: cached offices
    are always allowed; uncached offices consume the per-call budget. With
    `use_cache=False` every office is refetched, so none counts as cached.
    `explicit_empty` marks a caller-supplied `office=[]` (vs an empty cached
    scope), which changes the wording of the empty-scope reason.
    Offices that error during the actual search are flagged via
    `partial_reasons` in the parent response.
    """
    budget = _fanout_budget()
    searched: list[str] = []
    skipped: list[str] = []
    reasons: list[str] = []
    for office in requested:
        cached = use_cache and catalog.location_catalog_cached(office)
        if cached or budget > 0:
            searched.append(office)
            if not cached:
                budget -= 1
        else:
            skipped.append(office)
    if not requested:
        reasons.append(
            "no_offices_in_scope: explicit empty office list; nothing was searched"
            if explicit_empty
            else "no_offices_in_scope: no office catalog is cached yet and a blank query "
            "does not start discovery; follow `repair_hint` or pass `office` explicitly"
        )
    if skipped:
        reasons.append(
            f"offices_skipped_for_budget: {len(skipped)} office(s) not searched this call; "
            "follow `repair_hint` to continue"
        )
    return searched, skipped, reasons


def _gather_enriched(
    office_ids: list[str],
    query: str,
    *,
    use_cache: bool,
    reraise_single: bool,
) -> tuple[list[dict[str, Any]], list[str], list[str]]:
    """Run filtered enrichment per office and merge.

    Returns `(rows, error_reasons, temporary_errored)`. A failing office in a
    multi-office fan-out degrades to a `"<office>: <code>"` entry in
    `error_reasons` (surfaced as `partial_reasons` on the response) instead of
    failing the whole call. `error_reasons` entries are free-text diagnostics
    of the form ``"<office>: <token>"``; the token is either an ErrorCode value
    (e.g. ``ghost_office``) or the literal string ``internal_error
    (<ExcType>)`` for unexpected exceptions — ``internal_error`` is
    deliberately *not* an ErrorCode value. `temporary_errored` lists the
    offices whose structured error was marked `temporary` (5xx, connection
    errors); the response reports them but never re-carries them.

    When `reraise_single` is true and the resolved office set has exactly one
    entry, a structured CwmsToolsError re-raises so the full envelope —
    including the ghost-office repair hint — reaches the agent instead of an
    empty result; unexpected exceptions re-raise too. The caller passes false
    when offices were budget-skipped, so a continuation is never swallowed.
    """
    merged: list[dict[str, Any]] = []
    reasons: list[str] = []
    temporary_errored: list[str] = []
    single = reraise_single and len(office_ids) == 1
    # Offices are fetched concurrently (bounded, caller-runs: `concurrency.map_bounded`);
    # the cache-state reads that chose `office_ids` already happened. Results come
    # back in input order, so rows and diagnostics are folded exactly as the serial
    # loop did: there was no early exit on earlier offices' results.
    progress.expect(len(office_ids), "offices searched")

    def search(office_id: str) -> list[dict[str, Any]]:
        try:
            return locations.search(office_id, query, use_cache=use_cache)
        finally:
            progress.step()

    outcomes = concurrency.map_bounded(search, office_ids)
    for office_id, outcome in zip(office_ids, outcomes, strict=True):
        err = outcome.error
        if err is None:
            merged.extend(outcome.unwrap())
        elif isinstance(err, CwmsToolsError):
            if single:
                raise err
            reasons.append(f"{office_id}: {err.envelope.code.value}")
            if err.envelope.temporary:
                temporary_errored.append(office_id)
        else:  # unexpected — keep the fan-out alive but visible
            if single:
                raise err
            reasons.append(f"{office_id}: internal_error ({type(err).__name__})")
    return merged, reasons, temporary_errored


def _parameter_suggestions(
    parameter: str,
    gathered: list[dict[str, Any]],
    kept: list[dict[str, Any]],
    observed: dict[str, set[str]],
) -> list[str] | None:
    """Similar published codes when `parameter` looks like a typo (#97).

    Only when every matched row was dropped (none kept, so none unknown), at
    least one whole-office catalog was read, and no row in those catalogs (or
    the matches in those offices) publishes `parameter`. A valid code published elsewhere in an
    examined office is not a typo, so it gets nothing. Advisory only.
    """
    if not gathered or kept or not observed:
        return None
    vocabulary = set().union(*observed.values())
    # Matched rows only from offices read successfully: a failed office is
    # outside the vocabulary entirely (Copilot review of #198).
    vocabulary.update(
        p for r in gathered if r["office_id"] in observed for p in r.get("parameters") or []
    )
    if parameter in vocabulary:
        return None
    return publishers.similar_parameters(parameter, vocabulary, expand_base=True) or None


def _read_office_rows(
    office_id: str, *, use_cache: bool
) -> tuple[list[dict[str, Any]], str | None]:
    """Whole-office enriched read; `(rows, None)` or `([], cause)` on failure (#224).

    `cause` is the ErrorCode value for an expected error, or
    `internal_error: <ExcType>` for an unexpected one (no message text).
    """
    try:
        return catalog.enrich_locations(office_id, use_cache=use_cache), None
    except CwmsToolsError as err:
        return [], err.envelope.code.value
    except Exception as exc:  # unexpected: stay visible, never leak its text
        return [], f"internal_error: {type(exc).__name__}"


def _apply_parameter_filter(
    enriched: list[dict[str, Any]],
    parameter: str | None,
    *,
    use_cache: bool,
    observed: dict[str, set[str]] | None = None,
    failed: dict[str, str] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """Compute `data_at` per row and apply the optional parameter filter.

    Returns `(kept_rows, dropped_count)`. `dropped_count` is 0 when no
    parameter filter is set. `observed`, when given, is filled with the
    parameter codes of each office whose whole catalog was read successfully
    (a failed read is absent, not empty) — the vocabulary behind
    `parameter_suggestions` (#97), at no extra catalog cost. `failed`, when
    given, is filled with `office -> cause` for each whole-office read that
    failed (#224): rows whose sibling lookup was unresolved are neither
    promoted, and barren rows are not counted as confirmed non-matches in
    `dropped_count` (data-bearing non-matches still are).

    When `parameter` is set, also pulls in *co-located siblings publishing
    the parameter* from the broader (unfiltered) office catalog, even
    when those siblings did not literally match the search query. This
    is what makes the Fremont Bridge probe succeed: `cwms_search_places(
    "Fremont Bridge", parameter="Temp-Water")` surfaces `FBLW_D1-D5,0ft`
    even though that id contains no "Fremont Bridge" string.
    """
    if not enriched:
        return [], 0

    by_office: dict[str, dict[str, dict[str, Any]]] = {}
    for r in enriched:
        by_office.setdefault(r["office_id"], {})[r["name"]] = r
    broader_by_office: dict[str, dict[str, dict[str, Any]]] = {}
    failed_offices: dict[str, str] = failed if failed is not None else {}

    def broader(office_id: str) -> dict[str, dict[str, Any]]:
        cached = broader_by_office.get(office_id)
        if cached is not None:
            return cached
        rows, cause = _read_office_rows(office_id, use_cache=use_cache)
        if cause is not None:
            failed_offices[office_id] = cause
        elif observed is not None:
            observed[office_id] = {p for r in rows for p in r.get("parameters") or []}
        index = {r["name"]: r for r in rows}
        broader_by_office[office_id] = index
        return index

    def annotate_data_at(row: dict[str, Any]) -> None:
        """Set `row["data_at"]` from the broader catalog when this row is barren."""
        if row.get("enrichment_incomplete"):
            # Unknown, not barren (#190): no whole-office fallback fetch.
            row["data_at"] = []
            return
        office_id = row["office_id"]
        in_office_by_name = by_office[office_id]
        siblings = row.get("co_located") or []
        data_at = catalog.sibling_data_at(siblings, in_office_by_name, parameter)
        if not data_at and row.get("parameter_count", 0) == 0:
            broader_by_name = broader(office_id)
            target = broader_by_name.get(row["name"])
            broader_siblings = (target or {}).get("co_located") or siblings
            data_at = catalog.sibling_data_at(broader_siblings, broader_by_name, parameter)
        row["data_at"] = data_at if row.get("parameter_count", 0) == 0 else []

    kept: list[dict[str, Any]] = []
    dropped = 0
    promoted_keys: set[tuple[str, str]] = set()
    promoted_rows: list[dict[str, Any]] = []

    for row in enriched:
        annotate_data_at(row)
        if parameter is None:
            kept.append(row)
            continue
        if parameter in (row.get("parameters") or []) or row.get("enrichment_incomplete"):
            # An unenriched row might publish `parameter`: keep it, flagged,
            # rather than count it as a confirmed non-match (#190).
            kept.append(row)
            continue
        promoted_here = _promote_parameter_siblings(
            row, parameter, broader, promoted_keys, promoted_rows
        )
        if promoted_here and row.get("parameter_count", 0) == 0:
            # Barren parent whose siblings publish the parameter — keep
            # as an explicit discovery hint alongside the promoted siblings.
            row["data_at"] = sorted(promoted_here)
            kept.append(row)
        elif row.get("parameter_count", 0) > 0 or row["office_id"] not in failed_offices:
            # Data-bearing rows are never kept via siblings, so they stay confirmed
            # non-matches; only a barren row in a failed office is unresolved (#224).
            dropped += 1

    _append_unique_promotions(kept, enriched, promoted_rows)
    return kept, dropped


def _promote_parameter_siblings(
    row: dict[str, Any],
    parameter: str,
    broader: Any,
    promoted_keys: set[tuple[str, str]],
    promoted_rows: list[dict[str, Any]],
) -> list[str]:
    """Find broader-catalog siblings publishing `parameter`; append to the
    shared promoted-rows accumulator. Returns the names found, in input
    order, so the caller can populate `data_at` on a barren parent."""
    broader_by_name = broader(row["office_id"])
    target = broader_by_name.get(row["name"])
    co_loc = (target or {}).get("co_located") or row.get("co_located") or []
    found: list[str] = []
    for sibling_name in co_loc:
        key = (row["office_id"], sibling_name)
        if key in promoted_keys:
            continue
        sibling = broader_by_name.get(sibling_name)
        if not sibling:
            continue
        if parameter not in (sibling.get("parameters") or []):
            continue
        promoted_keys.add(key)
        sibling_copy = dict(sibling)
        sibling_copy["data_at"] = []
        promoted_rows.append(sibling_copy)
        found.append(sibling_name)
    return found


def _append_unique_promotions(
    kept: list[dict[str, Any]],
    enriched: list[dict[str, Any]],
    promoted_rows: list[dict[str, Any]],
) -> None:
    """Append promoted siblings to `kept`, skipping any name already
    surfaced as a direct query match or earlier in `kept`."""
    enriched_keys = {(r["office_id"], r["name"]) for r in enriched}
    kept_keys = {(r["office_id"], r["name"]) for r in kept}
    for sibling in promoted_rows:
        key = (sibling["office_id"], sibling["name"])
        if key in enriched_keys or key in kept_keys:
            continue
        kept.append(sibling)
        kept_keys.add(key)


def describe_place(
    office: str,
    name: str,
    *,
    include_locks: bool = False,
    use_cache: bool = True,
) -> dict[str, Any]:
    """`cwms_describe_place` — full Location + Project + publisher fingerprint.

    Combines up to 4 upstream calls (get_location, get_project with fallback,
    get_timeseries_catalog, freshness derivation). When any sub-call fails
    in a way we can recover from, the response carries `partial: true` and
    `partial_reasons: [...]` so the agent sees the truncation.

    `include_locks` (#134) adds `locks`/`lock_lookup_status` (and
    `lock_upstream_status` when a failed lock call carried an HTTP status)
    for PROJECT and LOCK locations — see `core.locks`. A failed or partial
    lock lookup appends `lock_lookup_failed` to `partial_reasons`; it never
    fails the describe. Without it, none of those keys are present.
    """
    office = offices.require_known_office(office)
    location = _get_location_or_not_found(office, name, use_cache=use_cache)
    ts_ids = catalog.ts_ids_for_location(office, name, use_cache=use_cache)
    # CDA resolves /locations/ case-insensitively but the ts filter is exact, so
    # a wrong-case id lands here as an empty ghost; confirm the catalog id exists
    # before the project fetch, so a wrong-case describe stops early.
    loc_payload: dict[str, Any] | None = None
    catalog_failure: str | None = None
    if not ts_ids:
        loc_payload, catalog_failure = _confirm_ghost_in_catalog(office, name, use_cache=use_cache)
    project_resp = projects.get_one(office, name, use_cache=use_cache)
    param_counts = publishers.parameter_counts(ts_ids)
    pub_facts = publishers.aggregate_publishers(ts_ids)
    freshness = catalog.freshness_for_location(office, name, use_cache=use_cache)

    response: dict[str, Any] = {
        "office_id": office,
        "name": name,
        "location": location,
        "project": project_resp.get("project_metadata"),
        "partial": project_resp.get("partial", False),
        # A new list: the project response may be shared by the cache, so never mutate it.
        "partial_reasons": list(project_resp.get("partial_reasons", [])),
        "parameters": sorted(param_counts.keys()),
        "parameter_count": len(param_counts),
        "publishers": [
            {
                "publisher": f.publisher,
                "rank": f.rank,
                "ts_count": f.ts_count,
                "parameters": list(f.parameters),
            }
            for f in pub_facts
        ],
        "ts_ids": ts_ids,
        "last_data_timestamp": freshness,
        "data_at": None,
        "source_workaround": project_resp.get("source_workaround"),
        "upstream_status": project_resp.get("upstream_status"),
    }
    if not ts_ids:
        if catalog_failure is None:
            try:
                response["data_at"] = catalog.data_bearing_siblings(
                    office, name, use_cache=use_cache, loc_payload=loc_payload
                )
            except CwmsToolsError as err:
                catalog_failure = err.envelope.code.value
        if catalog_failure is not None:
            response["partial"] = True
            response["partial_reasons"].append(f"data_at_lookup_failed: {catalog_failure}")
    if include_locks:
        lock_resp = locks.lookup(office, name, location.get("location-kind"), use_cache=use_cache)
        response.update(lock_resp)
        if lock_resp["lock_lookup_status"] in {"failed", "partial"}:
            response["partial"] = True
            response["partial_reasons"].append("lock_lookup_failed")
    return response


def _get_location_or_not_found(office: str, name: str, *, use_cache: bool) -> dict[str, Any]:
    """`/locations/{name}`; a 404 on `name` becomes the catalog-built `not_found`
    with a spelling suggestion, but only when the catalog agrees the name is
    absent — a stale snapshot listing it would suggest the same name (a retry
    loop) — and the original error stands when the catalog read fails."""
    try:
        return locations.get_one(office, name, use_cache=use_cache)
    except CwmsToolsError as err:
        details = err.envelope.details
        if err.envelope.code is ErrorCode.NOT_FOUND and details and details.field == "name":
            try:
                loc_payload = catalog.get_locations_catalog(office, use_cache=use_cache)
            except CwmsToolsError:
                raise err from None
            if catalog.location_catalog_row(office, name, payload=loc_payload) is None:
                raise catalog.location_not_found_error(
                    office,
                    name,
                    payload=loc_payload,
                    endpoints_called=list(err.envelope.source.endpoints_called),
                ) from err
        raise


def _confirm_ghost_in_catalog(
    office: str, name: str, *, use_cache: bool
) -> tuple[dict[str, Any] | None, str | None]:
    """`(locations_catalog, None)` once the ghost's id is confirmed in the catalog.

    Raises `not_found` when the catalog lacks the id (a wrong-case or misspelled
    name). The check is part of the ghost enrichment (#170): if the catalog read
    fails, returns `(None, <error code>)` so `data_at` degrades instead of
    failing the describe; the sibling lookup needs the same catalog, so it is
    skipped too.
    """
    try:
        loc_payload = catalog.get_locations_catalog(office, use_cache=use_cache)
    except CwmsToolsError as err:
        return None, err.envelope.code.value
    if catalog.location_catalog_row(office, name, payload=loc_payload) is None:
        raise catalog.location_not_found_error(
            office,
            name,
            payload=loc_payload,
            endpoints_called=[f"/locations/{name}", "/catalog/TIMESERIES"],
        )
    return loc_payload, None


def list_parameters(
    office: str,
    name: str,
    *,
    use_cache: bool = True,
) -> dict[str, Any]:
    """`cwms_list_parameters` — parameters at a location, grouped by publisher.

    When the location is barren (`ts_count == 0`), the response carries a
    top-level `data_at` field listing co-located siblings that DO publish
    data — this is the common Lake Washington / UBLW_S1 case where the
    parent has no ts ids but a depth-tagged child does. When the location
    is data-bearing, `data_at` is null (no repair needed).
    """
    office = offices.require_known_office(office)
    ts_ids = catalog.ts_ids_for_location(office, name, use_cache=use_cache)
    loc_payload: dict[str, Any] | None = None
    if not ts_ids:
        loc_payload = catalog.get_locations_catalog(office, use_cache=use_cache)
        if catalog.location_catalog_row(office, name, payload=loc_payload) is None:
            raise catalog.location_not_found_error(
                office, name, payload=loc_payload, endpoints_called=["/catalog/TIMESERIES"]
            )
    pub_facts = publishers.aggregate_publishers(ts_ids)
    freshness = catalog.freshness_for_location(office, name, use_cache=use_cache)
    return {
        "office_id": office,
        "name": name,
        "ts_count": len(ts_ids),
        "by_publisher": [
            {
                "publisher": f.publisher,
                "rank": f.rank,
                "parameters": list(f.parameters),
                "ts_count": f.ts_count,
            }
            for f in pub_facts
        ],
        "all_parameters": sorted(publishers.parameter_counts(ts_ids).keys()),
        "last_data_timestamp": freshness,
        "data_at": catalog.data_bearing_siblings(
            office, name, use_cache=use_cache, loc_payload=loc_payload
        )
        if not ts_ids
        else None,
    }


def browse_region(
    *,
    office: str,
    bbox: BBox | None = None,
    state: str | None = None,
    kind: str | None = None,
    limit: int = DEFAULT_BROWSE_LIMIT,
    cursor: str | None = None,
    use_cache: bool = True,
) -> dict[str, Any]:
    """`cwms_browse_region` — enriched catalog filtered by office, bbox, state, or kind.

    Filtering happens client-side because CDA doesn't expose bbox or radius
    queries. Co-location is computed across the office's full catalog before
    bbox filtering so siblings outside the bbox can still be flagged.

    `limit` is the page size: 1 to `MAX_PAGE_LIMIT`, default 50. An integer
    out of range is `invalid_field` (#232). It bounds the response, not the work
    behind it: every page enriches the whole office and sorts all its matches
    again, from cached catalogs when they are still fresh. When rows remain the
    response carries `has_more: true`, `total_count`, `next_cursor`, and a
    `truncation_hint`. `truncated` stays `false`: every row beyond `limit` is
    still reachable via `next_cursor`, so it's never "unrecoverable" for this
    tool (#73). Data-bearing rows sort ahead of ghosts so a short page keeps
    the useful records.

    Pass the opaque `next_cursor` from a prior response as `cursor` to fetch
    the next page. The cursor encodes the request fingerprint; passing a cursor
    from a different request (different office/state/bbox/kind) raises
    ``INVALID_CURSOR``. A cursor also pins the ordered row identities, so a
    result that reordered at the same count, or a cursor minted before that
    guard existed (no `order`), is rejected with ``INVALID_CURSOR``: restart
    without `cursor`.

    `state` is a two-letter USPS code, validated before any upstream call
    (unknown -> `invalid_field`) and echoed upper-cased. Unlike search it
    combines with `office` as a row-level filter.

    `kind` filters on the catalog row's `location_kind` (case-insensitive;
    rows with no kind never match). It reflects the catalog's classification,
    not membership in `/projects`. An empty/blank `kind` is a usage error.
    """
    validate_limit(limit, cursor)

    norm_kind = _normalize_kind(kind)
    # Validate before any upstream work (the office-directory call) and use the
    # canonical code for the filter, the cursor hash, and the echo (#229).
    state_code = _validate_state_code(state) if state is not None else None
    office = offices.require_known_office(office)
    # Hash the upper-cased code: a cursor minted while the office directory was
    # on fallback (`swt` passed through) must still validate after recovery.
    req = _browse_request_hash(office=office.upper(), bbox=bbox, state=state_code, kind=norm_kind)
    decoded: dict[str, Any] | None = None
    offset = 0
    if cursor is not None:
        decoded = pagination.decode_cursor(cursor)
        offset = pagination.validate_continuation(decoded, kind="browse_region", req=req)

    enriched = catalog.enrich_locations(office, use_cache=use_cache)
    rows = _filter_browse_rows(enriched, state=state_code, kind=norm_kind, bbox=bbox)

    # Data-bearing first, then ghosts; stable by office/name. Mirrors
    # `cwms_search_places` so a capped browse keeps the useful rows.
    rows = sorted(rows, key=lambda r: (-r["parameter_count"], r["office_id"], r["name"]))
    total_count = len(rows)
    ghost_count = sum(1 for r in rows if r["parameter_count"] == 0)
    # Hash the complete sorted filtered identity list before slicing, as search
    # does (#190): a same-count reorder between pages would skip/repeat rows.
    order = pagination.request_hash({"rows": [[r["office_id"], r["name"]] for r in rows]})
    if decoded is not None:
        pagination.ensure_total(decoded, total=total_count)  # catalog-shift guard
        pagination.ensure_order(decoded, order=order)  # legacy cursors lack `order`
    rows = rows[offset : offset + limit]
    has_more = offset + limit < total_count
    next_cursor: str | None = None
    if has_more:
        next_cursor = pagination.encode_cursor(
            {
                "v": pagination.CURSOR_VERSION,
                "kind": "browse_region",
                "off": offset + limit,
                "req": req,
                "total": total_count,
                "order": order,
            }
        )

    # Index the FULL office catalog (pre-filter) so a barren row can name
    # co-located siblings that publish data even when those siblings fall
    # outside the bbox/state/kind filter — matching the `data_at` repair hint from
    # search and the co-location-before-filtering note above.
    by_name = {r["name"]: r for r in enriched}

    def _data_at(row: dict[str, Any]) -> list[str]:
        if row.get("parameter_count", 0) != 0:
            return []
        return catalog.sibling_data_at(row.get("co_located") or [], by_name)

    # Drop the verbose `raw` field for region browse responses — agents asking
    # for a region overview don't need every per-row DTO. They can fetch
    # cwms_describe_place for any specific hit.
    response: dict[str, Any] = {
        "office": office,
        "bbox": _bbox_to_dict(bbox),
        "state": state_code,
        "result_count": len(rows),
        "ghost_count": ghost_count,
        "total_count": total_count,
        # See `search_places`'s docstring (#73): `limit` is always pageable
        # via `next_cursor`, so `truncated` stays False; `has_more` is the
        # pagination signal.
        "truncated": False,
        "has_more": has_more,
        "next_cursor": next_cursor,
        "limit": limit,
        "results": [
            {
                "office_id": r["office_id"],
                "name": r["name"],
                "public_name": r.get("public_name"),
                "location_kind": r.get("location_kind"),
                "latitude": r.get("latitude"),
                "longitude": r.get("longitude"),
                "depth": depth.parse_depth(r["name"]),
                "parameter_count": r["parameter_count"],
                "parameters": r.get("parameters", []),
                "publishers": r["publishers"],
                "last_data_timestamp": r.get("last_data_timestamp"),
                "co_located": r.get("co_located", []),
                "data_at": _data_at(r),
            }
            for r in rows
        ],
    }
    if norm_kind is not None:
        # Echo only when set, so an unset filter is an absent key (never null)
        # on both surfaces, which serialize through the same response model.
        response["kind"] = norm_kind
        # Counted before the other filters: a kind the office has, but not in this
        # state or box, is not a wrong `kind` (#303).
        kinds = Counter(k for r in enriched if (k := _row_kind(r)))
        if norm_kind not in kinds and kinds:
            response["kinds_available"] = dict(sorted(kinds.items()))
    if has_more:
        response["truncation_hint"] = (
            f"returned {len(rows)} of {total_count}; fetch the next page with the "
            "`next_cursor`, or narrow the filters"
        )
    return response


def _normalize_kind(kind: str | None) -> str | None:
    """Normalize a browse `kind` filter; a blank string is a usage error."""
    if kind is None:
        return None
    norm = kind.strip().upper()
    if not norm:
        raise CwmsToolsError.of(
            ErrorCode.USAGE_ERROR,
            "kind must be a non-empty location kind (e.g. PROJECT, LOCK, SITE).",
            field="kind",
            value=kind,
            reason="Pass a location kind, or omit kind to browse every kind.",
        )
    return norm


def _row_kind(row: dict[str, Any]) -> str | None:
    """A row's location kind, normalized as `_normalize_kind` does the filter."""
    kind = row.get("location_kind")
    return (kind.strip().upper() or None) if isinstance(kind, str) else None


def _browse_request_hash(
    *, office: str, bbox: BBox | None, state: str | None, kind: str | None
) -> str:
    """Cursor fingerprint for a browse request.

    `kind` joins the hash only when set, so the no-kind hash input is
    byte-identical to the pre-#133 form. (That does not keep old cursors
    usable: browse cursors also need a matching `order`, #229.)
    """
    parts: dict[str, Any] = {"office": office, "bbox": _bbox_to_dict(bbox), "state": state}
    if kind is not None:
        parts["kind"] = kind
    return pagination.request_hash(parts)


def _filter_browse_rows(
    rows: list[dict[str, Any]], *, state: str | None, kind: str | None, bbox: BBox | None
) -> list[dict[str, Any]]:
    """Apply the browse state/kind/bbox filters (an AND) to enriched catalog rows."""
    if state:
        target = state.upper()

        # CDA returns the two-letter state code as `state` on the catalog row
        # and as `state-initial` on the single-location response. Check both
        # so the filter works regardless of which shape arrived.
        def _matches_state(r: dict[str, Any]) -> bool:
            s = _row_state(r)
            return s is not None and s.upper() == target

        rows = [r for r in rows if _matches_state(r)]

    if kind is not None:
        # `kind` is already normalized (uppercased); rows with no kind never match.
        rows = [r for r in rows if _row_kind(r) == kind]

    if bbox is not None:
        geopoints = [
            GeoPoint(office_id=r["office_id"], name=r["name"], latitude=lat, longitude=lon)
            for r in rows
            if isinstance((lat := r.get("latitude")), (int, float))
            and isinstance((lon := r.get("longitude")), (int, float))
        ]
        in_bbox = {(g.office_id, g.name) for g in filter_by_bbox(geopoints, bbox)}
        rows = [r for r in rows if (r["office_id"], r["name"]) in in_bbox]
    return rows


def _bbox_to_dict(bbox: BBox | None) -> dict[str, float] | None:
    if bbox is None:
        return None
    return {"south": bbox.south, "west": bbox.west, "north": bbox.north, "east": bbox.east}


def _row_state(row: dict[str, Any]) -> str | None:
    """Pluck a two-letter state code from a catalog row, tolerating either shape."""
    raw = row.get("raw") or {}
    for key in ("state-initial", "state"):
        v = raw.get(key)
        if isinstance(v, str) and v:
            return v
    return None


__all__ = ["browse_region", "describe_place", "list_parameters", "search_places"]
