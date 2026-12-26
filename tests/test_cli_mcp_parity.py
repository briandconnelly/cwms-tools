"""CLI ↔ MCP parity tests (#56, #143).

The CLI and MCP surfaces wrap the *same* `core/` producers and share the
`summary`/`full` `detail` toggle via `core.shaping`, and the null-strip /
float-round serialization step via `core._compact.surface_payload`. These tests
are the guard that the two surfaces cannot silently diverge again (the #45 /
#55 / #143 class): for each tool, the same producer payload is driven through
both surfaces and the emitted data must agree field-for-field, in both detail
modes.

Method: each producer is monkeypatched to return a *producer-shaped* payload —
the raw dict a real producer builds, including the `None`-valued keys real
producers emit (`bbox`, `next_cursor`, per-row `public_name`, ...) and omitting
fields the response model defaults. It is deliberately NOT pre-cleaned through
the response model (#143: pre-cleaning hid the CLI printing nulls that MCP
strips). The two data dicts must compare for *exact* equality after only
peeling the MCP `ok`/`source` envelope and the CLI `value get` batch wrapper —
the deliberate per-surface envelopes. No null normalization, so the guard
cannot mask a field-presence divergence. `test_*_real_producer` tests below go
one level further and stub only the catalog/upstream seam beneath a real
producer.
"""

from __future__ import annotations

import asyncio
import copy
import json
import re
from collections.abc import Callable
from typing import Any, cast

import cwms
import pytest
import responses
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core import models as M
from cwms_tools.core import pagination, places, publishers_index, session, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.mcp.server import build_server

API_ROOT = "https://example.test/cwms-data/"
runner = CliRunner()


@pytest.fixture
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield
    set_cache(None)  # also closes the cache; no separate cache.close() needed
    session._state["config"] = None


def _producer_payload(case: dict) -> dict[str, Any]:
    """The raw producer-shaped payload for `case` — nulls included, defaults
    absent, never round-tripped through the response model (#143)."""
    return copy.deepcopy(case["fields"])


def _branch(structured: dict | None) -> dict:
    if structured is None:
        return {}
    return structured.get("result", structured)


def _mcp_data(name: str, args: dict[str, Any]) -> dict[str, Any]:
    server = build_server()
    result = asyncio.run(server.call_tool(name, arguments=args))
    payload = _branch(result.structured_content)
    payload.pop("ok", None)
    payload.pop("source", None)
    return payload


# --- Per-tool parity cases -------------------------------------------------
#
# Each case carries: the response model + fields used to build the shared
# producer payload, the producer to monkeypatch, the CLI argv and MCP tool/args,
# an extractor for the CLI data dict (identity, except the batch-wrapped
# `value get`), and `has_internal` — does this payload still carry the field the
# summary shaper strips? (the direct #55-class assertion).

SEARCH = {
    "model": M.SearchPlacesResponse,
    "fields": {
        "query": "FOSS",
        "office": "SWT",
        "parameter": None,
        "repair_hint": None,
        "next_cursor": None,
        "results": [
            {
                "office_id": "SWT",
                "name": "FOSS",
                "public_name": None,
                "depth": None,
                "last_data_timestamp": None,
                # Passthrough DTO: nulls inside it are upstream data, kept by both.
                "raw": {"b": 1, "nearest-city": None},
            }
        ],
    },
    "producer": (places, "search_places"),
    "cli": ["place", "search", "FOSS", "--office", "SWT"],
    "mcp": ("cwms_search_places", {"query": "FOSS", "office": "SWT"}),
    "cli_extract": lambda d: d,
    "has_internal": lambda d: "raw" in d["results"][0],
}
DESCRIBE = {
    "model": M.DescribePlaceResponse,
    "fields": {
        "data_at": None,
        "office_id": "SWT",
        "name": "FOSS",
        "location": {
            "office-id": "SWT",
            "name": "FOSS",
            "description": "verbose",
            "public-name": None,
        },
        # A v1 Project payload as cwms-python >= 1.0.9 returns it: nested
        # location with CDA's 0.0 coordinates, verbose prose, zero costs.
        "project": {
            "location": {"office-id": "SWT", "name": "FOSS", "latitude": 0.0, "longitude": 0.0},
            "project-owner": "BUREAU OF RECLAMATION",
            "sedimentation-desc": "verbose",
            "federal-cost": 0,
        },
        "partial": False,
        "partial_reasons": [],
        "parameters": ["Elev"],
        "parameter_count": 1,
        "publishers": [{"publisher": "Ccp-Rev", "rank": 9, "ts_count": 1, "parameters": ["Elev"]}],
        "ts_ids": ["FOSS.Elev.Inst.15Minutes.0.Ccp-Rev"],
        "last_data_timestamp": None,
        "lock_lookup_status": None,
    },
    "producer": (places, "describe_place"),
    "cli": ["place", "describe", "SWT/FOSS"],
    "mcp": ("cwms_describe_place", {"office": "SWT", "name": "FOSS"}),
    "cli_extract": lambda d: d,
    # Summary must strip BOTH the location prose and the project's nested
    # location/prose on each surface; full keeps them.
    "has_internal": lambda d: (
        "description" in d["location"]
        or "location" in d["project"]
        or "sedimentation-desc" in d["project"]
    ),
}
VALUE = {
    "model": M.ValueWithContextResponse,
    "fields": {
        "ts_id": "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev",
        "office_id": "SWT",
        "location": "FOSS",
        "parameter": "Elev",
        "unit": "ft",
        "value": 1.0,
        "timestamp": "2026-01-01T00:00:00Z",
        "status_class": "unknown",
        "thresholds_active": [
            {
                "specified_level_id": "Flood Stage",
                "value": 1.0,
                "unit": "ft",
                "relation": "above",
                "level_id": "LID",
                "source_workaround": "wa",
                "delta": None,
                "zone": "flood",
            },
            {
                "specified_level_id": "Top of Inactive",
                "value": 0.5,
                "unit": "ft",
                "relation": "above",
                "level_id": "LID2",
                "source_workaround": "wa",
                "delta": None,
                "zone": "nominal",
            },
        ],
        "level_lookup_status": "partial",
        "thresholds_unresolved": [
            {"level_id": "LID3", "reason": "fetch_failed", "temporary": False}
        ],
        "publisher": None,
        "truncation_hint": None,
    },
    "producer": (values, "get_value"),
    "cli": ["value", "get", "SWT/FOSS/Elev"],
    "mcp": ("cwms_get_value", {"office": "SWT", "name": "FOSS", "parameter": "Elev"}),
    "cli_extract": lambda d: d["results"][0]["data"],
    "has_internal": lambda d: "level_id" in d["thresholds_active"][0],
}
HISTORY = {
    "model": M.HistoryResponse,
    "fields": {
        "ts_id": "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev",
        "office_id": "SWT",
        "location": "FOSS",
        "parameter": "Elev",
        "unit": "ft",
        "begin": "2026-01-01T00:00:00Z",
        "end": "2026-01-02T00:00:00Z",
        "rollup": "raw",
        "summary": None,
        "values": [
            {"timestamp": "2026-01-01T00:00:00Z", "value": 1.0, "quality": 3},
            {"timestamp": "2026-01-01T01:00:00Z", "value": None, "quality": 3},
        ],
        "value_count": 2,
        "buckets": None,
        "next_begin": None,
    },
    "producer": (values, "get_history"),
    "cli": [
        "value",
        "history",
        "SWT/FOSS/Elev",
        "--begin",
        "2026-01-01T00:00:00Z",
        "--end",
        "2026-01-02T00:00:00Z",
    ],
    "mcp": (
        "cwms_get_history",
        {
            "office": "SWT",
            "name": "FOSS",
            "parameter": "Elev",
            "begin_iso": "2026-01-01T00:00:00Z",
            "end_iso": "2026-01-02T00:00:00Z",
        },
    ),
    "cli_extract": lambda d: d,
    "has_internal": lambda d: "quality" in d["values"][0],
}
PROFILE = {
    "model": M.ProfileResponse,
    "fields": {
        "office_id": "NWDP",
        "name": "GWLW_S1",
        "parameter": "Temp-Water",
        "unit": "degC",
        "sensor_count": 2,
        "profile": [
            {
                "name": "S1",
                "depth": {"value": 3.0, "unit": "ft"},
                "value": 20.0,
                "timestamp": "2026-01-01T00:00:00Z",
                "ts_id": "TSID",
                "error": None,
            },
            {
                "name": "S2",
                "depth": {"value": 6.0, "unit": "ft"},
                "value": None,
                "timestamp": None,
                "ts_id": "TSID2",
            },
        ],
        "note": None,
    },
    "producer": (values, "get_profile"),
    "cli": ["value", "profile", "NWDP/GWLW_S1/Temp-Water"],
    "mcp": ("cwms_get_profile", {"office": "NWDP", "name": "GWLW_S1", "parameter": "Temp-Water"}),
    "cli_extract": lambda d: d,
    "has_internal": lambda d: "ts_id" in d["profile"][0],
}
PUBLISHERS = {
    "model": M.PublishersForParameterResponse,
    "fields": {
        "parameter": "Elev",
        "publishers": [{"publisher": "Best-MRBWM", "rank": 9, "locations_known": 3}],
        "publisher_count": 1,
        "ts_count": 3,
        "coverage": {
            "offices_requested": ["NWDM"],
            "offices_indexed": ["NWDM"],
            "complete": True,
        },
        "repair": None,
        "_observed_publishers_by_office": {"NWDM": ["Best-MRBWM"]},
    },
    "producer": (publishers_index, "publishers_for_parameter"),
    "cli": ["publisher", "for-parameter", "Elev", "--office", "NWDM"],
    "mcp": ("cwms_publishers_for_parameter", {"parameter": "Elev", "offices": ["NWDM"]}),
    "cli_extract": lambda d: d,
    "has_internal": lambda d: "_observed_publishers_by_office" in d,
}

# `place parameters` and `region browse` have NO CLI `--detail` toggle: they
# always emit the summary shape, routed through `shape_place_detail` to stay in
# lockstep with their MCP peers. `cli_detail: False` tells the test to skip the
# `full` variant and not pass `--detail` on the CLI.
LIST_PARAMETERS = {
    "model": M.ListParametersResponse,
    "fields": {
        "office_id": "SWT",
        "name": "FOSS",
        "ts_count": 1,
        "by_publisher": [
            {"publisher": "Ccp-Rev", "rank": 9, "parameters": ["Elev"], "ts_count": 1}
        ],
        "all_parameters": ["Elev"],
        "last_data_timestamp": None,
        "data_at": None,
    },
    "producer": (places, "list_parameters"),
    "cli": ["place", "parameters", "SWT/FOSS"],
    "mcp": ("cwms_list_parameters", {"office": "SWT", "name": "FOSS"}),
    "cli_extract": lambda d: d,
    "cli_detail": False,
    "has_internal": lambda d: False,  # the shaper is a structural no-op here
}
# `raw` is included to exercise the place shaper's results-strip branch — the
# #56 "region browse no-raw" guard. The real producer omits `raw`, so this
# guards that if it ever leaks, BOTH surfaces strip it (CLI no longer diverges).
BROWSE_REGION = {
    "model": M.BrowseRegionResponse,
    "fields": {
        "office": "SWT",
        "result_count": 1,
        "ghost_count": 0,
        "total_count": 1,
        "truncated": False,
        "has_more": False,
        "bbox": None,
        "state": None,
        "limit": 50,
        "next_cursor": None,
        "results": [
            {
                "office_id": "SWT",
                "name": "FOSS",
                "public_name": None,
                "depth": None,
                "last_data_timestamp": None,
                "raw": {"big": "blob"},
            }
        ],
    },
    "producer": (places, "browse_region"),
    "cli": ["region", "browse", "--office", "SWT"],
    "mcp": ("cwms_browse_region", {"office": "SWT"}),
    "cli_extract": lambda d: d,
    "cli_detail": False,
    "has_internal": lambda d: "raw" in d["results"][0],
}

CASES = [SEARCH, DESCRIBE, VALUE, HISTORY, PROFILE, PUBLISHERS, LIST_PARAMETERS, BROWSE_REGION]
CASE_IDS = [
    "search",
    "describe",
    "value",
    "history",
    "profile",
    "publishers",
    "list_parameters",
    "browse_region",
]


def _cli_data(case: dict, argv: list[str]) -> dict[str, Any]:
    result = runner.invoke(app, argv)
    assert result.exit_code == 0, result.stdout + (result.stderr or "")
    return case["cli_extract"](json.loads(result.stdout))


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.parametrize("detail", ["summary", "full"])
def test_cli_mcp_parity(case: dict, detail: str, configured, monkeypatch) -> None:
    has_detail: bool = case.get("cli_detail", True)
    if not has_detail and detail == "full":
        pytest.skip("CLI command has no --detail toggle; only the summary shape exists")

    raw = _producer_payload(case)
    module, attr = case["producer"]
    monkeypatch.setattr(module, attr, lambda *a, **k: copy.deepcopy(raw))

    cli_argv = [*case["cli"], "--detail", detail] if has_detail else list(case["cli"])
    mcp_name, mcp_args = case["mcp"]

    cli_data = _cli_data(case, cli_argv)
    mcp_data = _mcp_data(mcp_name, {**mcp_args, "detail": detail})

    # 1. Exact field-for-field parity between the two surfaces — including
    #    semantic-null (`_keep_null`) fields. No normalization, so the guard
    #    cannot mask a divergence where one surface omits a field the other
    #    emits (e.g. `history.summary: null`). The producer payload is raw
    #    (Nones included, not pre-cleaned through a model), and each surface
    #    serializes it independently through the tool's response model — MCP
    #    via its handler, the CLI via `core._compact.surface_payload` (#143) —
    #    so any null-strip or default drift between them fails here.
    assert cli_data == mcp_data

    # 2. The summary shaper actually fired on BOTH surfaces (the #55-class guard):
    #    the internal field is present only in `full`, on each surface independently.
    want_internal: bool = detail == "full"
    check: Callable[[dict], bool] = case["has_internal"]
    assert check(cli_data) is want_internal
    assert check(mcp_data) is want_internal


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_value_partial_fields_agree_on_both_surfaces(detail: str, configured, monkeypatch) -> None:
    """#221: `partial`, the `unknown` class and `thresholds_unresolved` survive both sinks."""
    raw = _producer_payload(VALUE)
    monkeypatch.setattr(values, "get_value", lambda *a, **k: copy.deepcopy(raw))
    cli = _cli_data(VALUE, ["value", "get", "SWT/FOSS/Elev", "--detail", detail])
    mcp = _mcp_data(
        "cwms_get_value",
        {"office": "SWT", "name": "FOSS", "parameter": "Elev", "detail": detail},
    )
    for data in (cli, mcp):
        assert data["level_lookup_status"] == "partial"
        assert data["status_class"] == "unknown"
        assert data["thresholds_unresolved"] == [
            {"level_id": "LID3", "reason": "fetch_failed", "temporary": False}
        ]
        assert len(data["thresholds_active"]) == 2
    assert cli == mcp


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_value_lookup_failed_temporary_agrees_on_both_surfaces(
    detail: str, configured, monkeypatch
) -> None:
    raw = _producer_payload(VALUE)
    raw.update(
        status_class="unknown",
        thresholds_active=[],
        level_lookup_status="lookup_failed",
        level_lookup_temporary=False,
        thresholds_unresolved=[{"level_id": "LID3", "reason": "fetch_failed", "temporary": False}],
    )
    monkeypatch.setattr(values, "get_value", lambda *a, **k: copy.deepcopy(raw))
    cli = _cli_data(VALUE, ["value", "get", "SWT/FOSS/Elev", "--detail", detail])
    mcp = _mcp_data(
        "cwms_get_value",
        {"office": "SWT", "name": "FOSS", "parameter": "Elev", "detail": detail},
    )
    assert cli == mcp
    assert cli["level_lookup_temporary"] is False
    assert cli["thresholds_unresolved"][0]["temporary"] is False


# Enriched catalog rows as `catalog.enrich_locations` returns them — including
# the `None`s a real row carries (no public name, no coordinates, no data yet).
_KIND_ROWS = [
    {
        "office_id": "SWT",
        "name": name,
        "public_name": None,
        "location_kind": kind,
        "latitude": None,
        "longitude": None,
        "parameter_count": count,
        "parameters": ["Elev"] if count else [],
        "publishers": [],
        "last_data_timestamp": None,
        "co_located": [],
        "raw": {"state": "OK", "nearest-city": None},
    }
    for name, kind, count in [("FOSS", "PROJECT", 2), ("CHOU-Lock", "LOCK", 0), ("GAGE", None, 1)]
]


def _stub_catalog(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        places.catalog,
        "enrich_locations",
        lambda office, use_cache=True, **_: copy.deepcopy(_KIND_ROWS),
    )


def _null_paths(value: Any, path: str = "") -> list[str]:
    """Every path to a `None` in `value` (for asserting a payload has none)."""
    if value is None:
        return [path]
    if isinstance(value, dict):
        return [p for k, v in value.items() for p in _null_paths(v, f"{path}.{k}")]
    if isinstance(value, list):
        return [p for i, v in enumerate(value) for p in _null_paths(v, f"{path}[{i}]")]
    return []


@pytest.mark.parametrize("kind", [None, "lock"], ids=["kind_unset", "kind_set"])
def test_browse_region_kind_parity_real_producer(kind, configured, monkeypatch) -> None:
    """#133/#143: parity driven through the REAL `browse_region` producer.

    Only the catalog is stubbed, so the producer's own dict — with its
    `bbox`/`state`/`next_cursor` and per-row nulls — reaches both surfaces.
    """
    _stub_catalog(monkeypatch)
    raw = places.browse_region(office="SWT", kind=kind)
    cli_data = _cli_data(
        BROWSE_REGION, ["region", "browse", "--office", "SWT", *(["--kind", kind] if kind else [])]
    )
    mcp_data = _mcp_data(
        "cwms_browse_region", {"office": "SWT", **({"kind": kind} if kind else {})}
    )

    if kind is None:
        # The key must be ABSENT (not null) at the producer, so the CLI's raw
        # dict and MCP's null-stripped model agree on presence.
        assert "kind" not in raw
        assert "kind" not in cli_data
        assert "kind" not in mcp_data
        assert cli_data["total_count"] == 3
    else:
        assert raw["kind"] == cli_data["kind"] == mcp_data["kind"] == "LOCK"
        assert [r["name"] for r in cli_data["results"]] == ["CHOU-Lock"]
    # #143: the producer really does emit nulls ...
    assert {"bbox", "state", "next_cursor"} <= {k for k, v in raw.items() if v is None}
    # ... and neither surface prints them: exact equality, no normalization.
    assert _null_paths(cli_data) == []
    assert cli_data == mcp_data


def test_search_places_parity_real_producer(configured, monkeypatch) -> None:
    """#143: search through the real producer; nulls inside the `raw`
    passthrough DTO (full detail) are upstream data and survive on both."""
    _stub_catalog(monkeypatch)
    for detail in ("summary", "full"):
        cli_data = _cli_data(
            SEARCH, ["place", "search", "FOSS", "--office", "SWT", "--detail", detail]
        )
        mcp_data = _mcp_data(
            "cwms_search_places", {"query": "FOSS", "office": "SWT", "detail": detail}
        )
        assert cli_data == mcp_data
        assert cli_data["results"], "stub catalog should match FOSS"
        assert "public_name" not in cli_data["results"][0]
        if detail == "full":
            assert cli_data["results"][0]["raw"]["nearest-city"] is None


def test_list_parameters_parity_real_producer(configured, monkeypatch) -> None:
    """#143: a data-bearing location's producer emits `data_at: None` and
    `last_data_timestamp: None`; neither surface prints them."""
    monkeypatch.setattr(
        places.catalog,
        "ts_ids_for_location",
        lambda office, name, use_cache=True: ["FOSS.Elev.Inst.15Minutes.0.Ccp-Rev"],
    )
    monkeypatch.setattr(
        places.catalog, "freshness_for_location", lambda office, name, use_cache=True: None
    )
    raw = places.list_parameters("SWT", "FOSS")
    assert raw["data_at"] is None and raw["last_data_timestamp"] is None
    cli_data = _cli_data(LIST_PARAMETERS, ["place", "parameters", "SWT/FOSS"])
    mcp_data = _mcp_data("cwms_list_parameters", {"office": "SWT", "name": "FOSS"})
    assert _null_paths(cli_data) == []
    assert cli_data == mcp_data


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_search_places_budget_repair_hint_parity_real_producer(
    detail: str, configured, monkeypatch
) -> None:
    """#161: the continuation hint must reach both surfaces identically."""
    _stub_catalog(monkeypatch)
    monkeypatch.setattr(places, "_fanout_budget", lambda: 1)
    argv = ["place", "search", "FOSS", "-o", "SWT", "-o", "NWDM", "-o", "NWDP", "--detail", detail]
    cli_data = _cli_data(SEARCH, argv)
    mcp_data = _mcp_data(
        "cwms_search_places",
        {"query": "FOSS", "office": ["SWT", "NWDM", "NWDP"], "detail": detail},
    )
    assert cli_data == mcp_data
    assert cli_data["partial"] is True
    assert cli_data["repair_hint"]["arguments"]["office"] == ["NWDM", "NWDP"]
    # FOSS has data, so the continuation is the optional one (#191).
    assert cli_data["repair_hint"]["next_step"] == "match_found_offices_skipped"
    # #177: the error envelope's repair shape, plus `message`, on both surfaces.
    assert set(cli_data["repair_hint"]) == {"next_step", "message", "tool", "arguments"}


@pytest.mark.parametrize("detail", ["summary", "full"])
@pytest.mark.parametrize("hit", [True, False])
def test_search_places_cold_discovery_parity_real_producer(
    detail: str, hit: bool, configured, monkeypatch
) -> None:
    """#231: a bare search on a cold cache seeds the same curated batch and the
    same continuation on both surfaces, with or without a match. The stubbed
    producer never writes the cache, so each surface starts cold."""
    if hit:
        _stub_catalog(monkeypatch)
    else:
        monkeypatch.setattr(places.catalog, "enrich_locations", lambda office, **_: [])
    monkeypatch.setattr(places, "_fanout_budget", lambda: 2)
    cli_data = _cli_data(SEARCH, ["place", "search", "FOSS", "--detail", detail])
    mcp_data = _mcp_data("cwms_search_places", {"query": "FOSS", "detail": detail})
    assert cli_data == mcp_data
    assert "office" not in cli_data
    assert cli_data["offices_searched"] == ["NWDM", "NWDP"]
    assert bool(cli_data["results"]) is hit
    hint = cli_data["repair_hint"]
    assert hint["next_step"] == (
        "match_found_offices_skipped" if hit else "offices_skipped_for_budget"
    )
    assert hint["arguments"]["office"][:2] == ["SWT", "MVS"]
    assert "NWDM" not in hint["arguments"]["office"]


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_search_places_state_parity_real_producer(detail: str, configured, monkeypatch) -> None:
    """#188: `state` resolves the same office scope, echo and continuation on
    both surfaces."""
    _stub_catalog(monkeypatch)
    monkeypatch.setattr(places, "_fanout_budget", lambda: 1)
    argv = ["place", "search", "FOSS", "--state", "tx", "--detail", detail]
    cli_data = _cli_data(SEARCH, argv)
    mcp_data = _mcp_data("cwms_search_places", {"query": "FOSS", "state": "tx", "detail": detail})
    assert cli_data == mcp_data
    assert cli_data["state"] == "TX" and "office" not in cli_data
    assert cli_data["offices_searched"] == ["SWT"]
    assert cli_data["repair_hint"]["arguments"]["office"] == ["SWG", "SWF", "SPA"]
    assert "state" not in cli_data["repair_hint"]["arguments"]


def test_browse_region_state_normalized_echo_parity_real_producer(configured, monkeypatch) -> None:
    """#229: a lowercase `state` is echoed upper-cased and filters identically on both."""
    _stub_catalog(monkeypatch)
    cli_data = _cli_data(BROWSE_REGION, ["region", "browse", "--office", "SWT", "--state", "ok"])
    mcp_data = _mcp_data("cwms_browse_region", {"office": "SWT", "state": "ok"})
    assert cli_data == mcp_data
    assert cli_data["state"] == "OK" and cli_data["total_count"] == 3


def test_browse_region_cursor_parity_real_producer(configured, monkeypatch) -> None:
    """#229: CLI and MCP mint the same cursor; it continues across surfaces and state case."""
    _stub_catalog(monkeypatch)
    base = ["region", "browse", "--office", "SWT", "--limit", "1"]
    cli1 = _cli_data(BROWSE_REGION, [*base, "--state", "OK"])
    mcp1 = _mcp_data("cwms_browse_region", {"office": "SWT", "state": "OK", "limit": 1})
    assert cli1["next_cursor"] and cli1["next_cursor"] == mcp1["next_cursor"]
    cursor = cli1["next_cursor"]
    mcp2 = _mcp_data(
        "cwms_browse_region", {"office": "SWT", "state": "ok", "limit": 1, "cursor": cursor}
    )
    cli2 = _cli_data(BROWSE_REGION, [*base, "--state", "ok", "--cursor", cursor])
    assert cli2 == mcp2
    assert mcp2["state"] == "OK" and mcp2["results"][0]["name"] != cli1["results"][0]["name"]


def test_browse_region_legacy_cursor_parity_real_producer(configured, monkeypatch) -> None:
    """#229: a cursor without `order` is rejected identically on both surfaces."""
    _stub_catalog(monkeypatch)
    legacy = pagination.encode_cursor(
        {
            "v": pagination.CURSOR_VERSION,
            "kind": "browse_region",
            "off": 1,
            "req": places._browse_request_hash(office="SWT", bbox=None, state="OK", kind=None),
            "total": 3,
        }
    )
    result = runner.invoke(
        app,
        [
            "region",
            "browse",
            "--office",
            "SWT",
            "--state",
            "OK",
            "--limit",
            "1",
            "--cursor",
            legacy,
        ],
    )
    assert result.exit_code == 2
    cli_err = json.loads(result.stderr)["error"]
    structured = asyncio.run(
        build_server().call_tool(
            "cwms_browse_region",
            arguments={"office": "SWT", "state": "OK", "limit": 1, "cursor": legacy},
        )
    ).structured_content
    mcp_err = _branch(structured)["error"]
    assert cli_err["code"] == mcp_err["code"] == "invalid_cursor"
    assert cli_err["message"] == mcp_err["message"]
    assert cli_err["details"] == mcp_err["details"]


def test_browse_region_invalid_state_parity_zero_upstream(configured, monkeypatch) -> None:
    """#229: an unknown state is `invalid_field` on both surfaces, before any upstream call."""

    def boom(*a, **k):
        raise AssertionError("upstream called")

    monkeypatch.setattr(places.catalog, "enrich_locations", boom)
    monkeypatch.setattr(places.offices, "require_known_office", boom)
    result = runner.invoke(app, ["region", "browse", "--office", "SWT", "--state", "ZZ"])
    assert result.exit_code == 2
    cli_err = json.loads(result.stderr)["error"]
    server = build_server()
    structured = asyncio.run(
        server.call_tool("cwms_browse_region", arguments={"office": "SWT", "state": "ZZ"})
    ).structured_content
    mcp_err = _branch(structured)["error"]
    assert cli_err["code"] == mcp_err["code"] == "invalid_field"
    assert cli_err["details"]["field"] == mcp_err["details"]["field"] == "state"
    assert cli_err["details"]["value"] == mcp_err["details"]["value"] == "ZZ"


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_search_places_terminal_scope_note_parity_real_producer(
    detail: str, configured, monkeypatch
) -> None:
    """#187: a finished miss carries the same `scope_note` on both surfaces."""
    monkeypatch.setattr(places.catalog, "enrich_locations", lambda office, **_: [])
    argv = ["place", "search", "Folsom", "-o", "SWT", "--detail", detail]
    cli_data = _cli_data(SEARCH, argv)
    mcp_data = _mcp_data(
        "cwms_search_places", {"query": "Folsom", "office": "SWT", "detail": detail}
    )
    assert cli_data == mcp_data
    assert cli_data["results"] == [] and "repair_hint" not in cli_data
    assert cli_data["scope_note"]["reason"] == "searched_offices_only"
    assert "`cwms-tools offices`" in cli_data["scope_note"]["message"]


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_publishers_cold_cache_repair_parity_real_producer(detail: str, configured) -> None:
    cli_data = _cli_data(PUBLISHERS, ["publisher", "for-parameter", "Elev", "--detail", detail])
    mcp_data = _mcp_data("cwms_publishers_for_parameter", {"parameter": "Elev", "detail": detail})
    assert cli_data == mcp_data
    assert cli_data["coverage"]["complete"] is False
    assert cli_data["repair"]["next_step"] == "index_curated_offices"
    assert set(cli_data["repair"]) <= {"next_step", "message", "tool", "arguments", "alternative"}


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_describe_place_rate_limited_project_parity_real_producer(detail: str, configured) -> None:
    """#291: both surfaces report the temporary failure and keep the location."""
    location = {"office-id": "SWT", "name": "FOSS", "public-name": "Foss Lake"}
    catalog_body = {"entries": [{"office": "SWT", "name": "FOSS.Elev.Inst.1Hour.0.Ccp-Rev"}]}
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        mocked.add(responses.GET, f"{API_ROOT}locations/FOSS", json=location)
        mocked.add(responses.GET, f"{API_ROOT}catalog/TIMESERIES", json=catalog_body)
        mocked.add(responses.GET, f"{API_ROOT}offices", json=[])
        mocked.add(responses.GET, f"{API_ROOT}projects/FOSS", body="slow down", status=429)
        cli_data = _cli_data(DESCRIBE, ["place", "describe", "SWT/FOSS", "--detail", detail])
        mcp_data = _mcp_data(
            "cwms_describe_place", {"office": "SWT", "name": "FOSS", "detail": detail}
        )
    assert cli_data == mcp_data
    assert cli_data["partial"] is True
    assert cli_data["partial_reasons"] == ["project_lookup_temporary"]
    assert "project" not in cli_data  # omitted, not null (#317)
    assert cli_data["location"]["public-name"] == "Foss Lake"
    assert cli_data["parameters"] == ["Elev"]


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_describe_place_data_at_parity(configured, monkeypatch, detail) -> None:
    raw = {
        **_producer_payload(DESCRIBE),
        "parameters": [],
        "parameter_count": 0,
        "publishers": [],
        "ts_ids": [],
        "data_at": ["GARR"],
    }
    monkeypatch.setattr(places, "describe_place", lambda *a, **k: copy.deepcopy(raw))
    cli_data = _cli_data(DESCRIBE, ["place", "describe", "SWT/FOSS", "--detail", detail])
    mcp_data = _mcp_data("cwms_describe_place", {"office": "SWT", "name": "FOSS", "detail": detail})
    assert cli_data == mcp_data and cli_data["data_at"] == ["GARR"]


@pytest.mark.parametrize("detail", ["summary", "full"])
@pytest.mark.parametrize("data_at", [[], None])
def test_describe_place_empty_and_missing_data_at_parity(
    configured, monkeypatch, detail, data_at
) -> None:
    """#317: [] (no co-located record publishes) is sent; a missing list (the lookup
    failed, or the place has series) is left out, as is the absent `project`."""
    raw = {
        **_producer_payload(DESCRIBE),
        "parameters": [],
        "parameter_count": 0,
        "publishers": [],
        "ts_ids": [],
        "data_at": data_at,
        "project": None,
        "last_data_timestamp": None,
        "partial": True,
        "partial_reasons": [
            "not_a_project",
            *(["data_at_lookup_failed: upstream_error"] if data_at is None else []),
        ],
    }
    monkeypatch.setattr(places, "describe_place", lambda *a, **k: copy.deepcopy(raw))
    cli_data = _cli_data(DESCRIBE, ["place", "describe", "SWT/FOSS", "--detail", detail])
    mcp_data = _mcp_data("cwms_describe_place", {"office": "SWT", "name": "FOSS", "detail": detail})
    assert cli_data == mcp_data
    assert not {"project", "last_data_timestamp"} & set(cli_data)
    if data_at is None:
        assert "data_at" not in cli_data
    else:
        assert cli_data["data_at"] == []


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_search_places_unenriched_rows_parity_real_producer(
    detail: str, configured, monkeypatch
) -> None:
    """#190: a degraded search's per-row flag and `partial_reasons` reach both
    surfaces identically, the flag is omitted on complete rows, and the
    internal `enrichment_error` never leaks."""
    rows: list[dict[str, Any]] = copy.deepcopy(_KIND_ROWS)
    rows[0]["enrichment_incomplete"] = "upstream_error"
    rows[0]["enrichment_error"] = {"code": "upstream_error", "temporary": True}
    rows[0]["parameter_count"] = 0
    monkeypatch.setattr(
        places.catalog, "enrich_locations", lambda office, use_cache=True, **_: copy.deepcopy(rows)
    )
    argv = ["place", "search", "FOSS", "-o", "SWT", "--detail", detail]
    cli_data = _cli_data(SEARCH, argv)
    mcp_data = _mcp_data("cwms_search_places", {"query": "FOSS", "office": "SWT", "detail": detail})
    assert cli_data == mcp_data
    assert cli_data["partial"] is True
    assert any("enrichment_incomplete" in r for r in cli_data["partial_reasons"])
    flagged = [r for r in cli_data["results"] if "enrichment_incomplete" in r]
    assert [r["enrichment_incomplete"] for r in flagged] == ["upstream_error"]
    assert len(flagged) < len(cli_data["results"])
    assert "enrichment_error" not in json.dumps(cli_data)


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_profile_unchecked_sensors_parity_real_producer(
    detail: str, configured, monkeypatch
) -> None:
    """#190: unchecked depth sensors surface as `partial` on both surfaces."""
    rows = [
        {"name": "GWLW_S1-D3,0ft", "parameters": ["Temp-Water"]},
        {"name": "GWLW_S1-D9,0ft", "parameters": [], "enrichment_incomplete": "batch_limit"},
    ]
    monkeypatch.setattr(
        values.catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows
    )
    monkeypatch.setattr(
        values,
        "get_value",
        lambda office, loc, parameter, **_: {"value": 20.0, "unit": "degC", "ts_id": "T"},
    )
    argv = ["value", "profile", "NWDP/GWLW_S1/Temp-Water", "--detail", detail]
    cli_data = _cli_data(PROFILE, argv)
    mcp_data = _mcp_data(
        "cwms_get_profile",
        {"office": "NWDP", "name": "GWLW_S1", "parameter": "Temp-Water", "detail": detail},
    )
    assert cli_data == mcp_data
    assert cli_data["partial"] is True
    assert cli_data["partial_reasons"][0].startswith("1 depth sensor(s) not checked")
    assert cli_data["sensor_count"] == 1


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_profile_failed_reads_parity_real_producer(detail: str, configured, monkeypatch) -> None:
    """A failed sensor read keeps its `error` row and sets `partial` alongside
    an unchecked sensor's reason, identically on both surfaces."""
    rows = [
        {"name": "GWLW_S1-D3,0ft", "parameters": ["Temp-Water"]},
        {"name": "GWLW_S1-D6,0ft", "parameters": ["Temp-Water"]},
        {"name": "GWLW_S1-D9,0ft", "parameters": [], "enrichment_incomplete": "batch_limit"},
    ]
    monkeypatch.setattr(
        values.catalog, "enrich_locations", lambda office, like=None, use_cache=True: rows
    )

    def _get_value(office, loc, parameter, **_):
        if loc == "GWLW_S1-D6,0ft":
            raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "sensor read failed")
        return {"value": 20.0, "unit": "degC", "ts_id": "T"}

    monkeypatch.setattr(values, "get_value", _get_value)
    argv = ["value", "profile", "NWDP/GWLW_S1/Temp-Water", "--detail", detail]
    cli_data = _cli_data(PROFILE, argv)
    mcp_data = _mcp_data(
        "cwms_get_profile",
        {"office": "NWDP", "name": "GWLW_S1", "parameter": "Temp-Water", "detail": detail},
    )
    assert cli_data == mcp_data
    assert [e.get("error") for e in cli_data["profile"]] == [None, "upstream_error"]
    assert cli_data["partial"] is True
    assert [r.split(" (")[0] for r in cli_data["partial_reasons"]] == [
        "1 depth sensor(s) not checked for 'Temp-Water'",
        "1 depth sensor(s) failed to read 'Temp-Water'",
    ]
    assert "_temporary" not in json.dumps(cli_data)


@pytest.mark.parametrize("detail", ["summary", "full"])
@pytest.mark.parametrize(
    ("parameter", "suggestions"), [("elev", ["Elev"]), ("Elev", None)], ids=["typo", "valid"]
)
def test_search_places_parameter_suggestions_parity_real_producer(
    parameter: str, suggestions: list[str] | None, detail: str, configured, monkeypatch
) -> None:
    """#97: an unobserved `parameter` gets the same advisory suggestions on both
    surfaces, and a published one gets none (the field is omitted, not empty)."""
    _stub_catalog(monkeypatch)
    argv = ["place", "search", "FOSS", "-o", "SWT", "--parameter", parameter, "--detail", detail]
    cli_data = _cli_data(SEARCH, argv)
    mcp_data = _mcp_data(
        "cwms_search_places",
        {"query": "FOSS", "office": "SWT", "parameter": parameter, "detail": detail},
    )
    assert cli_data == mcp_data
    assert cli_data.get("parameter_suggestions") == suggestions
    assert ("parameter_suggestions" in cli_data) is (suggestions is not None)


def _arm_paged_failing_listing(mocked) -> None:
    """A real producer's inputs: observation OK, `/levels` page 1 fine, page 2 a 500."""
    ts_ms = 1_779_040_800_000
    mocked.add(
        responses.GET,
        f"{API_ROOT}catalog/TIMESERIES",
        json={"entries": [{"name": "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev"}]},
        status=200,
    )
    mocked.add(
        responses.GET,
        re.compile(rf"{re.escape(API_ROOT)}timeseries.*"),
        json={
            "name": "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev",
            "units": "ft",
            "value-columns": [{"name": "date-time"}, {"name": "value"}, {"name": "quality-code"}],
            "values": [[ts_ms, 1648.21, 0]],
        },
        status=200,
    )
    row = {
        "location-level-id": "FOSS.Elev.Inst.0.Top of Flood",
        "specified-level-id": "Top of Flood",
        "level-date": "2000-01-01T00:00:00Z",
    }
    mocked.add(
        responses.GET,
        f"{API_ROOT}levels",
        json={"levels": [row], "next-page": "C2", "total": 2},
        status=200,
    )
    mocked.add(responses.GET, f"{API_ROOT}levels", status=500)


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_value_incomplete_paged_listing_agrees_on_both_surfaces(detail: str, configured) -> None:
    """#226: a failing page two yields `lookup_failed` on the real producer, on both surfaces."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm_paged_failing_listing(mocked)
        cli = _cli_data(
            VALUE, ["value", "get", "SWT/FOSS/Elev", "--with-status", "--detail", detail]
        )
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm_paged_failing_listing(mocked)
        mcp = _mcp_data(
            "cwms_get_value",
            {
                "office": "SWT",
                "name": "FOSS",
                "parameter": "Elev",
                "with_status": True,
                "detail": detail,
            },
        )
    for data in (cli, mcp):
        assert data["value"] == 1648.21
        assert data["level_lookup_status"] == "lookup_failed"
        assert data["status_class"] == "unknown"
        assert data["thresholds_active"] == []
        assert data["level_lookup_temporary"] is True  # a failed page is an upstream anomaly
        # The listing failed as a whole: no level was read, none is reported "unresolved".
        assert data.get("thresholds_unresolved", []) == []
    assert cli == mcp


@pytest.mark.parametrize("parameter", [None, "Temp-Water"])
@pytest.mark.parametrize("detail", ["summary", "full"])
def test_search_places_sibling_lookup_failure_parity_real_producer(
    detail: str, parameter: str | None, configured, monkeypatch
) -> None:
    """#224: a failed whole-office sibling read gives the same partial payload on
    both surfaces, with the exact reason and no non-match count for the row."""
    rows = copy.deepcopy(_KIND_ROWS)
    barren = [r for r in rows if r["name"] == "CHOU-Lock"]

    def fake(office, *, like=None, use_cache=True, **_):
        if like is None:
            raise RuntimeError("secret CDA detail")
        return copy.deepcopy(barren)

    monkeypatch.setattr(places.catalog, "enrich_locations", fake)
    cli_args = ["place", "search", "CHOU", "-o", "SWT", "--detail", detail]
    mcp_args: dict[str, Any] = {"query": "CHOU", "office": "SWT", "detail": detail}
    if parameter:
        cli_args += ["--parameter", parameter]
        mcp_args["parameter"] = parameter
    cli_data = _cli_data(SEARCH, cli_args)
    mcp_data = _mcp_data("cwms_search_places", mcp_args)
    assert cli_data == mcp_data
    assert cli_data["partial"] is True
    assert cli_data["partial_reasons"] == [
        "SWT: sibling_lookup_failed (internal_error: RuntimeError)"
    ]
    if parameter:
        assert cli_data["nearby_non_matching_count"] == 0
    assert "secret" not in json.dumps(cli_data)


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_history_rollup_offset_parity(detail: str, configured, monkeypatch) -> None:
    """#266: `bucket_offset` and offset-spelled buckets survive both sinks alike."""
    fields = cast("dict[str, Any]", HISTORY["fields"])
    mcp_args = cast("tuple[str, dict[str, Any]]", HISTORY["mcp"])[1]
    raw = {
        **fields,
        "begin": "2026-01-01T00:00:00-08:00",
        "end": "2026-01-02T00:00:00-08:00",
        "rollup": "daily",
        "values": [],
        "buckets": [
            {"timestamp": "2026-01-01T00:00:00-08:00", "min": 1, "max": 2, "mean": 1.5, "count": 2}
        ],
        "bucket_offset": "-08:00",
    }
    monkeypatch.setattr(values, "get_history", lambda *a, **k: copy.deepcopy(raw))
    window = ["--begin", raw["begin"], "--end", raw["end"], "--rollup", "daily"]
    cli = _cli_data(HISTORY, ["value", "history", "SWT/FOSS/Elev", *window, "--detail", detail])
    mcp = _mcp_data(
        "cwms_get_history",
        {
            **mcp_args,
            "begin_iso": raw["begin"],
            "end_iso": raw["end"],
            "rollup": "daily",
            "detail": detail,
        },
    )
    assert cli == mcp
    assert cli["bucket_offset"] == "-08:00"


def _arm_seasonal_level(mocked) -> None:
    """A real producer's inputs: an observation above one seasonal level."""
    level_id = "FOSS.Elev.Inst.0.Top of Conservation"
    ts_ms = 1_779_040_800_000
    row = {
        "location-level-id": level_id,
        "specified-level-id": "Top of Conservation",
        "level-date": "2000-01-01T00:00:00Z",
        "seasonal-values": [{"value": 1642.0, "offset-months": 0}],
        "interval-months": 12,
    }
    root = re.escape(API_ROOT)
    bodies: list[tuple[str | re.Pattern[str], dict[str, Any]]] = [
        (
            f"{API_ROOT}catalog/TIMESERIES",
            {"entries": [{"name": "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev"}]},
        ),
        (re.compile(rf"{root}timeseries.*"), {"units": "ft", "values": [[ts_ms, 1648.21, 0]]}),
        (f"{API_ROOT}levels", {"levels": [row], "total": 1}),
        (re.compile(rf"{root}levels/[^/?]+(\?.*)?$"), row),
        (
            re.compile(rf"{root}levels/[^/?]+/timeseries.*"),
            {"units": "ft", "values": [[ts_ms, 1642.0, 0]]},
        ),
    ]
    for url, body in bodies:
        mocked.add(responses.GET, url, json=body)


@pytest.mark.parametrize("detail", ["summary", "full"])
def test_value_seasonal_threshold_parity_real_producer(detail: str, configured) -> None:
    """A seasonal threshold carries no workaround marker on either surface."""
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _arm_seasonal_level(mocked)
        cli = _cli_data(
            VALUE, ["value", "get", "SWT/FOSS/Elev", "--with-status", "--detail", detail]
        )
        mcp = _mcp_data(
            "cwms_get_value",
            {
                "office": "SWT",
                "name": "FOSS",
                "parameter": "Elev",
                "with_status": True,
                "detail": detail,
            },
        )
    for data in (cli, mcp):
        assert data["level_lookup_status"] == "computed"
        [threshold] = data["thresholds_active"]
        assert threshold["value"] == 1642.0
        assert ("level_id" in threshold) is (detail == "full")
        assert "source_workaround" not in threshold
    assert cli == mcp
