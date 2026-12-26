"""Milestone 5: a success response must not suggest more than was established.

Every read goes through both surfaces (`tests.surface_harness`), which must agree.
"""

from __future__ import annotations

import copy
import json
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import cwms
import pytest
import responses

from cwms_tools.core import levels, offices, places, session, shaping, timeseries, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, RepairIntent, resolve_repair_intent
from cwms_tools.core.models import Detail, StatusClass
from tests.surface_harness import (
    API_ROOT,
    PLACE,
    SPEC,
    TS_ID,
    _agree,
    cli,
    mcp,
    read_with_levels,
    series_body,
    stub_series,
)

DETAILS = pytest.mark.parametrize("detail", ["summary", "full"])
OTHER = "FOSS.Elev.Inst.1Hour.0.Raw-X"
JSON = {"Content-Type": "application/json"}
FLOW = "FOSS.Flow-Out.Inst.1Hour.0.Raw-X"


@pytest.fixture(autouse=True)
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    set_cache(Cache(directory=tmp_path / "cache"))
    yield
    set_cache(None)
    session._state["config"] = None


def _ft(value: float) -> dict[str, Any]:
    return {"value": value, "unit": "ft"}


# --- #294 / #301: `nominal` needs evidence, `unknown` says why ------------------------

NO_FLOOD_SIDE = {"reason": "no_flood_side_level", "levels": []}


def _crossed(*names: str) -> dict[str, Any]:
    return {"reason": "unrecognized_level_crossed", "levels": list(names)}


@DETAILS
@pytest.mark.parametrize(
    ("ladder", "status", "why"),
    [
        # Observation 20 ft. Nothing flood-side evaluated: never nominal.
        ({"Streambed": 5.0}, "unknown", NO_FLOOD_SIDE),
        ({"Top of Inactive": 30.0}, "unknown", NO_FLOOD_SIDE),
        ({"Spillway Crest": 30.0}, "unknown", NO_FLOOD_SIDE),
        ({"Spillway Crest": 10.0}, "unknown", _crossed("Spillway Crest")),
        # A crossed unrecognized level is named even when flood-side evidence is missing too.
        ({"Streambed": 5.0, "Mystery": 10.0}, "unknown", _crossed("Mystery")),
        # The FTPK ladder: the ceiling was evaluated, but not what the sediment level means.
        (
            {"Top of Conservation": 30.0, "Top of Sediment": 10.0},
            "unknown",
            _crossed("Top of Sediment"),
        ),
        # A crossed floor vouches for what lies at or below it, only.
        ({"Flood Stage": 30.0, "Streambed": 15.0, "Mystery": 10.0}, "nominal", None),
        (
            {"Flood Stage": 30.0, "Streambed": 5.0, "A": 12.0, "B": 10.0},
            "unknown",
            _crossed("A", "B"),
        ),
        ({"Flood Stage": 30.0}, "nominal", None),
        ({"Flood Stage": 10.0, "Mystery": 15.0}, "flood", None),
    ],
)
def test_status_needs_flood_side_evidence(detail, ladder, status, why) -> None:
    out = read_with_levels(detail, {name: _ft(v) for name, v in ladder.items()})
    assert out["level_lookup_status"] == "computed"
    assert out["status_class"] == status
    assert out.get("status_unknown") == why
    assert len(out["thresholds_active"]) == len(ladder)


@DETAILS
def test_partial_ladder_has_no_computed_reason(detail) -> None:
    out = read_with_levels(detail, {"Streambed": _ft(5.0), "Flood Stage": _ft(None)})  # ty: ignore[invalid-argument-type]
    assert (out["status_class"], out["level_lookup_status"]) == ("unknown", "partial")
    assert "status_unknown" not in out  # `thresholds_unresolved` already says it
    assert [t["specified_level_id"] for t in out["thresholds_active"]] == ["Streambed"]


def test_status_class_schema_states_the_nominal_rule() -> None:
    doc = " ".join((StatusClass.__doc__ or "").split())
    assert "at least one watch, action or flood level was evaluated" in doc
    assert "status_unknown" in doc


def test_explain_unknown_agrees_with_classify() -> None:
    status, annotated = levels.classify(1.0, [])
    assert (status, levels.explain_unknown(annotated)) == ("unknown", None)


# --- #295: an exact series, or an error -----------------------------------------------


def _reads(
    detail: str,
    ts_id: str | None,
    *,
    kind: str = "value",
    catalog: tuple[str, ...] = (OTHER, TS_ID, FLOW),
) -> tuple[dict[str, Any], list[str]]:
    """The payload both surfaces agree on, and the series ids that were fetched."""
    window = ("2026-05-01T00:00:00Z", "2026-05-02T00:00:00Z")
    extra = {} if ts_id is None else {"ts_id": ts_id}
    argv = [] if ts_id is None else ["--ts-id", ts_id]
    at = int(datetime(2026, 5, 1, 3, tzinfo=UTC).timestamp() * 1000)
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(
            responses.GET,
            f"{API_ROOT}catalog/TIMESERIES",
            json={"entries": [{"name": t} for t in catalog]},
        )
        mocked.add(responses.GET, f"{API_ROOT}catalog/LOCATIONS", json={"entries": []})
        stub_series(mocked, series_body([[at, 7.0, 0]]))
        if kind == "value":
            out = _agree(
                cli(["value", "get", SPEC, "--detail", detail, *argv]),
                mcp("cwms_get_value", {**PLACE, "detail": detail, **extra}),
            )
        else:
            out = _agree(
                cli(
                    [
                        "value",
                        "history",
                        SPEC,
                        "--begin",
                        window[0],
                        "--end",
                        window[1],
                        "--detail",
                        detail,
                        *argv,
                    ]
                ),
                mcp(
                    "cwms_get_history",
                    {
                        **PLACE,
                        "begin_iso": window[0],
                        "end_iso": window[1],
                        "detail": detail,
                        **extra,
                    },
                ),
            )
        urls = [urlparse(str(c.request.url)) for c in mocked.calls]
    return out, [parse_qs(u.query)["name"][0] for u in urls if u.path.endswith("/timeseries")]


KINDS = pytest.mark.parametrize("kind", ["value", "history"])


@DETAILS
@KINDS
def test_auto_selection_counts_the_series_it_passed_over(detail, kind) -> None:
    out, fetched = _reads(detail, None, kind=kind)
    assert out["ts_id"] == TS_ID  # by rank, as before
    assert out["ts_id_alternatives_count"] == 1  # the Flow-Out series is not an alternative
    assert set(fetched) == {TS_ID}


@DETAILS
@KINDS
def test_a_lone_series_reports_no_alternatives(detail, kind) -> None:
    out, _ = _reads(detail, None, kind=kind, catalog=(TS_ID, TS_ID, FLOW))
    assert "ts_id_alternatives_count" not in out


@DETAILS
@KINDS
def test_exact_ts_id_reads_that_series(detail, kind) -> None:
    out, fetched = _reads(detail, OTHER, kind=kind)
    assert (out["ts_id"], out["publisher"]) == (OTHER, "Raw-X")
    assert "ts_id_alternatives_count" not in out
    assert set(fetched) == {OTHER}


@KINDS
def test_unpublished_ts_id_is_not_found_and_reads_nothing(kind) -> None:
    out, fetched = _reads("summary", "FOSS.Elev.Inst.1Day.0.Gone", kind=kind)
    err = out["error"]
    assert (err["code"], err["details"]["field"]) == ("not_found", "ts_id")
    assert TS_ID in err["details"]["reason"] and OTHER in err["details"]["reason"]
    assert FLOW not in err["details"]["reason"]
    assert err["repair"]["tool"] == "cwms_describe_place"
    assert fetched == []


@KINDS
@pytest.mark.parametrize(
    ("ts_id", "echoed"),
    [
        ("FTPK.Elev.Inst.1Hour.0.Best-MRBWM", True),  # another place
        (FLOW, True),  # another parameter
        ("foss.Elev.Inst.15Minutes.0.Ccp-Rev", True),  # ids are case-sensitive
        ("not a series", False),
        ("FOSS.Elev..15Minutes.0.Ccp-Rev", False),
        ("", False),
    ],
)
def test_mismatched_ts_id_fails_before_any_request(kind, ts_id, echoed) -> None:
    out, fetched = _reads("summary", ts_id, kind=kind)
    err = out["error"]
    assert (err["code"], err["details"]["field"]) == ("invalid_field", "ts_id")
    assert err["details"].get("value") == (ts_id if echoed else None)
    assert fetched == []


def test_local_ts_id_check_makes_no_upstream_call() -> None:
    with responses.RequestsMock() as mocked:
        cli(["value", "get", SPEC, "--ts-id", FLOW])
        mcp("cwms_get_value", {**PLACE, "ts_id": FLOW})
        assert len(mocked.calls) == 0


def test_exact_ts_id_miss_in_a_stale_catalog_is_checked_again() -> None:
    """The ts catalog is cached for hours: a newer series is not "unpublished"."""
    with responses.RequestsMock() as mocked:
        for ids in ([TS_ID], [TS_ID, OTHER]):
            mocked.add(
                responses.GET,
                f"{API_ROOT}catalog/TIMESERIES",
                json={"entries": [{"name": t} for t in ids]},
            )
        assert timeseries.select_series("SWT", "FOSS", "Elev").ts_id == TS_ID
        chosen = timeseries.select_series("SWT", "FOSS", "Elev", ts_id=OTHER)
        assert chosen == timeseries.SelectedSeries(OTHER)
        # The fresh catalog replaced the stale one, so the next read needs no new request.
        assert timeseries.select_series("SWT", "FOSS", "Elev", ts_id=OTHER) == chosen
        assert len(mocked.calls) == 2


def test_exact_ts_id_miss_in_a_catalog_just_read_is_not_checked_again() -> None:
    with responses.RequestsMock() as mocked:
        mocked.add(
            responses.GET,
            f"{API_ROOT}catalog/TIMESERIES",
            json={"entries": [{"name": TS_ID}]},
        )
        for reads in (1, 2):  # nothing cached; then cached, so read once more
            with pytest.raises(CwmsToolsError) as exc:
                timeseries.select_series("SWT", "FOSS", "Elev", ts_id=OTHER)
            assert exc.value.envelope.code == "not_found"
            assert len(mocked.calls) == reads


def test_malformed_catalog_ids_are_not_alternatives() -> None:
    broken = "FOSS.Elev..1Hour.0.Raw-X"
    out, _ = _reads("summary", None, catalog=(broken, TS_ID))
    assert out["ts_id"] == TS_ID and "ts_id_alternatives_count" not in out
    out, _ = _reads("summary", "FOSS.Elev.Inst.1Day.0.Gone", catalog=(broken, TS_ID))
    assert broken not in out["error"]["details"]["reason"]


def test_long_published_list_is_bounded_and_labelled() -> None:
    published = [f"FOSS.Elev.Inst.1Hour.0.P{i:02d}" for i in range(13)]
    err = timeseries._ts_id_not_found("SWT", "FOSS", "x", published)
    reason = err.envelope.details.reason if err.envelope.details else ""
    assert reason and "P09 and 3 more" in reason and "P10" not in reason


def test_cli_ts_id_needs_exactly_one_id() -> None:
    with responses.RequestsMock() as mocked:
        out = cli(["value", "get", SPEC, "SWT/FOSS/Flow-Out", "--ts-id", TS_ID])
        assert len(mocked.calls) == 0
    assert (out["error"]["code"], out["error"]["details"]["field"]) == ("usage_error", "ts_id")


def test_cli_unpublished_ts_id_repair_is_runnable() -> None:
    with responses.RequestsMock() as mocked:
        mocked.add(
            responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]}
        )
        out = cli(["value", "get", SPEC, "--ts-id", OTHER])
    assert out["error"]["repair"] == {
        "next_step": "list_published_series",
        "tool": "cwms-tools place describe",
        "arguments": {"spec": "SWT/FOSS"},
    }


@pytest.mark.parametrize("change", ["name", "parameter"])
def test_repair_for_another_series_drops_the_exact_ts_id(change) -> None:
    hint = resolve_repair_intent(
        RepairIntent("x", {change: "NEW"}), tool="t", args={**PLACE, "ts_id": TS_ID}
    )
    assert "ts_id" not in hint.arguments and hint.arguments[change] == "NEW"
    assert hint.message and "ts_id" in hint.message


def test_repair_for_the_same_series_keeps_the_exact_ts_id() -> None:
    hint = resolve_repair_intent(
        RepairIntent("x", {"rollup": "daily"}), tool="t", args={**PLACE, "ts_id": TS_ID}
    )
    assert hint.arguments["ts_id"] == TS_ID and hint.message is None


def test_rollup_office_repair_keeps_the_exact_ts_id_on_both_surfaces() -> None:
    ts_id = "FTPK.Elev.Inst.1Hour.0.Best-MRBWM"
    m = mcp(
        "cwms_get_value", {"office": "NWO", "name": "FTPK", "parameter": "Elev", "ts_id": ts_id}
    )
    c = cli(["value", "get", "NWO/FTPK/Elev", "--ts-id", ts_id])
    for out, target in ((m, ("office", "NWDM")), (c, ("id_specs", ["NWDM/FTPK/Elev"]))):
        args = out["error"]["repair"]["arguments"]
        assert args["ts_id"] == ts_id and args[target[0]] == target[1]


def test_cli_parameter_repair_drops_the_exact_ts_id() -> None:
    with responses.RequestsMock() as mocked:
        mocked.add(
            responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]}
        )
        out = cli(["value", "get", "SWT/FOSS/elev", "--ts-id", TS_ID.replace("Elev", "elev")])
    repair = out["error"]["repair"]
    assert repair["arguments"]["id_specs"] == [SPEC]
    assert "ts_id" not in repair["arguments"] and "ts_id" in repair["message"]


def test_raw_continuation_text_pins_the_series() -> None:
    assert "`ts_id`" in values._raw_cap_truncation_hint(5000)


# --- #298: `delta` says which span it covers ------------------------------------------


@DETAILS
@pytest.mark.parametrize("rollup", ["raw", "hourly", "daily"])
def test_summary_times_are_the_points_not_the_window(detail, rollup) -> None:
    begin, end = "2026-05-01T00:00:00Z", "2026-05-11T00:00:00Z"
    rows = [
        [int(datetime(2026, 5, day, 6, tzinfo=UTC).timestamp() * 1000), v, 0]
        for day, v in ((9, 4.0), (8, 1.0), (10, None))  # late start, out of order, null last
    ]
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(
            responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]}
        )
        stub_series(mocked, series_body(rows))
        out = _agree(
            cli(
                [
                    "value",
                    "history",
                    SPEC,
                    "--begin",
                    begin,
                    "--end",
                    end,
                    "--rollup",
                    rollup,
                    "--detail",
                    detail,
                ]
            ),
            mcp(
                "cwms_get_history",
                {**PLACE, "begin_iso": begin, "end_iso": end, "rollup": rollup, "detail": detail},
            ),
        )
    s = out["summary"]
    assert (s["first"], s["last"], s["delta"]) == (1.0, 4.0, 3.0)
    assert s["first_timestamp"] == "2026-05-08T06:00:00Z"
    assert s["last_timestamp"] == "2026-05-09T06:00:00Z"


# --- #296 / #297 / #305: search and browse ---------------------------------------------


def _row(name: str, count: int = 1, *, public: str | None = None, **extra: Any) -> dict[str, Any]:
    return {
        "office_id": "SWT",
        "name": name,
        "public_name": public,
        "location_kind": "SITE",
        "latitude": None,
        "longitude": None,
        "parameter_count": count,
        "parameters": ["Elev"][:count],
        "publishers": [],
        "last_data_timestamp": None,
        "co_located": [],
        "raw": {"state": "OK"},
        **extra,
    }


def _stub_rows(monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]]) -> None:
    monkeypatch.setattr(places.catalog, "enrich_locations", lambda *a, **k: copy.deepcopy(rows))


SEARCH_ARGS = (["place", "search", "FOSS", "-o", "SWT"], "cwms_search_places", {"query": "FOSS"})
BROWSE_ARGS = (["region", "browse", "-o", "SWT"], "cwms_browse_region", {})


@DETAILS
@pytest.mark.parametrize("call", [SEARCH_ARGS, BROWSE_ARGS], ids=["search", "browse"])
def test_co_located_is_a_count_in_summary_and_a_list_in_full(detail, call, monkeypatch) -> None:
    siblings = [f"FOSS-bl_{i:04d}" for i in range(700)]
    rows = [_row(f"FOSS{i}", co_located=siblings) for i in range(50)] + [_row("FOSS-alone")]
    _stub_rows(monkeypatch, rows)
    argv, tool, args = call
    c = cli([*argv, "--detail", detail, "--limit", "60"])
    m = mcp(tool, {**args, "office": "SWT", "detail": detail, "limit": 60})
    assert c == m
    by_name = {r["name"]: r for r in m["results"]}
    assert by_name["FOSS0"]["co_located_count"] == 700
    assert by_name["FOSS-alone"]["co_located_count"] == 0
    if detail == "full":
        assert by_name["FOSS0"]["co_located"] == siblings
        assert by_name["FOSS-alone"]["co_located"] == []
    else:
        assert not any("co_located" in r for r in m["results"])
        assert len(json.dumps(m)) < 400 * len(rows)


def test_shaping_does_not_change_the_producer_payload() -> None:
    payload = {"results": [_row("A", co_located=["B"])]}
    before = copy.deepcopy(payload)
    for detail in Detail:
        shaping.shape_place_detail(payload, detail)
    assert payload == before


def test_exact_matches_lead_and_ghosts_do_not(monkeypatch) -> None:
    _stub_rows(
        monkeypatch,
        [
            _row("FOSS-busy", 9),
            _row("OTHER", 2, public="foss"),
            _row("Foss", 1),
            _row("FOSS", 0),  # an exact id with no data
            _row("FOSS-parent", 0, data_at=["FOSS-D1"]),
        ],
    )
    monkeypatch.setattr(places, "_apply_parameter_filter", lambda rows, *a, **k: (rows, 0))
    argv, tool, args = SEARCH_ARGS
    out = cli(argv)
    assert out == mcp(tool, {**args, "office": "SWT"})
    names = [r["name"] for r in out["results"]]
    assert names == ["Foss", "OTHER", "FOSS-busy", "FOSS-parent", "FOSS"]


def test_exact_match_is_enriched_first_and_an_unchecked_one_still_leads(monkeypatch) -> None:
    """Live, FTPK sat past the batch limit among 736 matches: unchecked, and ranked last."""
    names = [f"FOSS-{i:03d}" for i in range(60)] + ["FOSS"]
    monkeypatch.setattr(places.catalog, "MAX_TS_LIKE_BATCHES", 1)
    monkeypatch.setattr(places.catalog, "MAX_TS_LIKE_BYTES", 60)
    with responses.RequestsMock() as mocked:
        mocked.add(
            responses.GET,
            f"{API_ROOT}catalog/LOCATIONS",
            json={"entries": [{"office": "SWT", "name": n} for n in names]},
        )
        mocked.add(
            responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]}
        )
        out = places.search_places("foss", office="SWT")
    first = out["results"][0]
    assert (first["name"], first["parameter_count"]) == ("FOSS", 1)
    assert first["enrichment_incomplete"] is None
    unchecked = _row("FOSS", 0, enrichment_incomplete="upstream_error")
    ranked = sorted(
        [_row("FOSS-busy", 9), _row("FOSS-ghost", 0), unchecked],
        key=lambda r: places._match_rank(r, "FOSS"),
    )
    assert [r["name"] for r in ranked] == ["FOSS", "FOSS-busy", "FOSS-ghost"]


def test_ranking_pages_without_loss_or_repeat(monkeypatch) -> None:
    rows = [_row(f"FOSS-{i}", i % 3) for i in range(7)] + [_row("FOSS", 1)]
    _stub_rows(monkeypatch, rows)
    seen: list[str] = []
    cursor: str | None = None
    while True:
        page = places.search_places("foss", office="SWT", limit=3, cursor=cursor)
        seen += [r["name"] for r in page["results"]]
        cursor = page["next_cursor"]
        if not cursor:
            break
    assert seen[0] == "FOSS"
    assert sorted(seen) == sorted(r["name"] for r in rows)


@DETAILS
def test_warm_scope_hit_counts_unsearched_offices_on_both_surfaces(detail, monkeypatch) -> None:
    _stub_rows(monkeypatch, [_row("FOSS")])
    monkeypatch.setattr(places.offices, "cached_offices_for_locations", lambda: ["SWT"])
    out = cli(["place", "search", "FOSS", "--detail", detail])
    assert out == mcp("cwms_search_places", {"query": "FOSS", "detail": detail})
    rest = [o for o in offices.discovery_office_candidates() if o != "SWT"]
    assert out["offices_not_searched_count"] == len(rest)
    assert out["repair_hint"]["next_step"] == "match_found_offices_skipped"
    assert out["repair_hint"]["arguments"]["office"] == rest
    assert out["partial"] is False


def test_hit_with_budget_skip_and_uncached_rest_names_both(monkeypatch) -> None:
    _stub_rows(monkeypatch, [_row("FOSS")])
    monkeypatch.setattr(places.offices, "cached_offices_for_locations", lambda: ["SWT", "MVS"])
    monkeypatch.setattr(places, "_fanout_budget", lambda: 1)
    out = places.search_places("FOSS")
    skipped = out["offices_skipped_for_budget"]
    named = out["repair_hint"]["arguments"]["office"]
    assert skipped == ["MVS"] and named[0] == "MVS"
    assert set(named) == set(offices.discovery_office_candidates()) - {"SWT"}
    assert out["offices_not_searched_count"] == len(named) - 1


@pytest.mark.parametrize("scope", [{"office": "SWT"}, {"state": "OK"}])
def test_explicit_scope_claims_nothing_about_other_offices(scope, monkeypatch) -> None:
    _stub_rows(monkeypatch, [_row("FOSS")])
    out = places.search_places("FOSS", **scope)
    assert "offices_not_searched_count" not in out


def test_bad_limit_with_conflicting_scope_offers_no_doomed_retry() -> None:
    """#305: the limit retry repeated `office` and `state`, which can never run together."""
    m = mcp("cwms_search_places", {"query": "x", "office": "SWT", "state": "OK", "limit": 0})
    c = cli(["place", "search", "x", "--office", "SWT", "--state", "OK", "--limit", "0"])
    for out in (m, c):
        assert (out["error"]["code"], out["error"]["details"]["field"]) == ("usage_error", "state")
        assert "repair" not in out["error"]


def test_bad_limit_with_a_valid_scope_still_offers_a_retry_that_runs(monkeypatch) -> None:
    _stub_rows(monkeypatch, [_row("FOSS")])
    out = mcp("cwms_search_places", {"query": "FOSS", "state": "OK", "limit": 0})
    repair = out["error"]["repair"]
    assert "results" in mcp(repair["tool"], repair["arguments"])


@pytest.mark.parametrize("query", ["", "  "])
def test_a_blank_query_matches_no_name_exactly(query) -> None:
    named = {"office_id": "SWT", "name": "FOSS", "public_name": "Foss Lake", "parameter_count": 20}
    unnamed = {"office_id": "SWT", "name": "X1", "public_name": None, "parameter_count": 1}
    ranked = sorted([unnamed, named], key=lambda r: places._match_rank(r, query))
    assert [r["name"] for r in ranked] == ["FOSS", "X1"]


def test_confirmed_data_leads_unchecked_matches_of_the_same_tier() -> None:
    rows = [
        _row("FOSS-A", 0, enrichment_incomplete="batch_limit"),
        _row("FOSS-B", 0, data_at=["SENSOR"]),
        _row("FOSS-C", 0),
    ]
    ranked = sorted(rows, key=lambda r: places._match_rank(r, "FOSS"))
    assert [r["name"] for r in ranked] == ["FOSS-B", "FOSS-A", "FOSS-C"]


@DETAILS
def test_a_malformed_public_name_does_not_lose_the_office(detail) -> None:
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(
            responses.GET,
            f"{API_ROOT}catalog/LOCATIONS",
            json={
                "entries": [
                    {"office": "SWT", "name": "FOSS-Y", "public-name": 42},
                    {"office": "SWT", "name": "FOSS", "public-name": "Foss Lake"},
                ]
            },
        )
        mocked.add(
            responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": [{"name": TS_ID}]}
        )
        out = cli(["place", "search", "FOSS", "-o", "SWT", "--detail", detail])
        assert out == mcp(
            "cwms_search_places", {"query": "FOSS", "office": "SWT", "detail": detail}
        )
    assert [(r["name"], r.get("public_name")) for r in out["results"]] == [
        ("FOSS", "Foss Lake"),
        ("FOSS-Y", None),
    ]


@DETAILS
def test_search_hint_replay_keeps_the_detail_asked_for(detail, monkeypatch) -> None:
    _stub_rows(monkeypatch, [_row("FOSS", co_located=["FOSS-X"])])
    monkeypatch.setattr(places.offices, "cached_offices_for_locations", lambda: ["SWT"])
    out = mcp("cwms_search_places", {"query": "FOSS", "detail": detail})
    assert out == cli(["place", "search", "FOSS", "--detail", detail])
    hint = out["repair_hint"]
    assert hint["arguments"].get("detail") == ("full" if detail == "full" else None)
    replay = mcp(hint["tool"], hint["arguments"])
    assert ("co_located" in replay["results"][0]) is (detail == "full")


# --- #299 / #304: publishers for a parameter --------------------------------------------


def _publishers(
    parameter: str, by_office: dict[str, list[str] | None], detail: str = "full"
) -> dict[str, Any]:
    """`by_office` maps an office to its ts_ids, or None for a failing catalog."""

    def catalog(request):
        ids = by_office[parse_qs(urlparse(request.url).query)["office"][0]]
        if ids is None:
            return 404, JSON, "{}"
        return 200, JSON, json.dumps({"entries": [{"name": t} for t in ids]})

    with responses.RequestsMock() as mocked:
        mocked.add_callback(responses.GET, f"{API_ROOT}catalog/TIMESERIES", callback=catalog)
        flags = [f for o in by_office for f in ("--office", o)]
        out = _agree(
            cli(["publisher", "for-parameter", parameter, *flags, "--detail", detail]),
            mcp(
                "cwms_publishers_for_parameter",
                {"parameter": parameter, "offices": list(by_office), "detail": detail},
            ),
        )
    return out


def test_observed_publishers_belong_to_their_own_office() -> None:
    out = _publishers(
        "Elev",
        {
            "SWT": ["A.Elev.Inst.1Hour.0.Ccp-Rev"],
            "NWDM": ["B.Elev.Inst.1Hour.0.Best-MRBWM"],
            "MVS": ["C.Stage.Inst.1Hour.0.MVDhist-rev"],
            "MVR": None,
        },
    )
    assert out["_observed_publishers_by_office"] == {
        "SWT": ["Ccp-Rev"],
        "NWDM": ["Best-MRBWM"],
        "MVS": [],
    }
    assert out["coverage"]["offices_error_skipped"] == ["MVR"]


@DETAILS
@pytest.mark.parametrize(
    ("asked", "suggested"), [("elev", ["Elev"]), ("Flow", ["Flow-In", "Flow-Out"]), ("Zzz", None)]
)
def test_zero_match_suggests_published_codes(detail, asked, suggested) -> None:
    ids = [f"FOSS.{p}.Inst.1Hour.0.Ccp-Rev" for p in ("Elev", "Flow-In", "Flow-Out")]
    out = _publishers(asked, {"SWT": ids}, detail)
    assert out["publishers"] == []
    assert out.get("parameter_suggestions") == suggested
    assert out["coverage"]["complete"] is True


def test_a_match_carries_no_suggestions() -> None:
    out = _publishers("Elev", {"SWT": ["FOSS.Elev.Inst.1Hour.0.Ccp-Rev"]})
    assert "parameter_suggestions" not in out
