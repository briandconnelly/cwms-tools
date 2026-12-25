"""#232: `limit` is 1..MAX_PAGE_LIMIT for search and browse, identically on both surfaces."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from cwms_tools.core import concurrency, places
from cwms_tools.core.errors import CwmsToolsError, ErrorCode
from cwms_tools.mcp.server import build_server
from tests.surface_harness import cli, mcp

ROWS = 450
#: command prefix, MCP tool, and the MCP arguments equal to that prefix
SURFACES = [
    pytest.param(
        ["place", "search", "Site", "--office", "SWT"],
        "cwms_search_places",
        {"query": "Site", "office": "SWT"},
        id="search",
    ),
    pytest.param(
        ["region", "browse", "--office", "SWT", "--state", "OK"],
        "cwms_browse_region",
        {"office": "SWT", "state": "OK"},
        id="browse",
    ),
]
both = pytest.mark.parametrize(("argv", "tool", "args"), SURFACES)


@pytest.fixture
def big_office(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    names = [f"Site_{i:04d}" for i in range(ROWS)]
    rows: list[dict[str, Any]] = [
        {
            "office_id": "SWT",
            "name": name,
            "state": "OK",
            "parameter_count": 1,
            "parameters": ["Elev"],
            "publishers": ["Ccp-Rev"],
            "co_located": [],
            "raw": {"state-initial": "OK"},
        }
        for name in names
    ]
    monkeypatch.setattr(places.catalog, "enrich_locations", lambda *a, **k: rows)
    monkeypatch.setattr(places, "_filter_browse_rows", lambda rows, **k: rows)
    monkeypatch.setattr(places, "_gather_enriched", lambda *a, **k: (list(rows), [], []))
    monkeypatch.setattr(places, "_run_fanout", lambda *a, **k: (["SWT"], [], []))
    return names


@pytest.fixture
def no_upstream(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("an invalid limit must be refused before any upstream work")

    monkeypatch.setattr(places, "_resolve_scope", boom)
    monkeypatch.setattr(places.offices, "require_known_office", boom)
    monkeypatch.setattr(places.catalog, "enrich_locations", boom)


def _page(argv: list[str], tool: str, args: dict[str, Any], **extra: Any) -> dict[str, Any]:
    flags = [part for k, v in extra.items() for part in (f"--{k}", str(v))]
    out = cli([*argv, *flags])
    assert out == mcp(tool, {**args, **extra})
    return out


@both
@pytest.mark.parametrize("limit", [-1, 0, 201, 10**9])
def test_a_limit_out_of_range_is_refused_before_upstream(
    no_upstream, argv, tool, args, limit
) -> None:
    cli_error = cli([*argv, "--limit", str(limit)])["error"]
    mcp_error = mcp(tool, {**args, "limit": limit})["error"]
    for error in (cli_error, mcp_error):
        assert (error["code"], error["temporary"]) == ("invalid_field", False)
        assert (error["details"]["field"], error["details"]["value"]) == ("limit", limit)
        assert "1 to 200" in error["message"]
        assert "next_cursor" in error["details"]["reason"]
    assert cli_error["details"] == mcp_error["details"]
    assert cli_error["message"] == mcp_error["message"]


@both
def test_the_repair_runs_as_sent_and_keeps_the_filters(big_office, argv, tool, args) -> None:
    first = _page(argv, tool, args, limit=100)
    cursor = first["next_cursor"]
    cli_repair = cli([*argv, "--limit", "0", "--cursor", cursor])["error"]["repair"]
    mcp_repair = mcp(tool, {**args, "limit": 0, "cursor": cursor})["error"]["repair"]
    assert cli_repair["next_step"] == mcp_repair["next_step"] == "page_with_cursor"
    assert mcp_repair["tool"] == tool
    assert mcp_repair["arguments"].items() >= {**args, "limit": 200, "cursor": cursor}.items()

    fixed = dict(cli_repair["arguments"])
    positional = [fixed.pop("query")] if "query" in fixed else []
    flags = [
        part
        for key, value in fixed.items()
        for one in (value if isinstance(value, list) else [value])
        for part in (f"--{key}", str(one))
    ]
    replayed = cli([*cli_repair["tool"].split()[1:], *positional, *flags])
    assert replayed == mcp(mcp_repair["tool"], mcp_repair["arguments"])
    assert [r["name"] for r in replayed["results"]] == big_office[100:300]


@both
def test_every_row_is_reachable_at_the_maximum(big_office, argv, tool, args) -> None:
    seen: list[str] = []
    sizes = []
    extra: dict[str, Any] = {"limit": 200}
    while True:
        page = _page(argv, tool, args, **extra)
        assert (page["limit"], page["total_count"], page["truncated"]) == (200, ROWS, False)
        seen += [r["name"] for r in page["results"]]
        sizes.append(len(page["results"]))
        if not page["has_more"]:
            break
        extra["cursor"] = page["next_cursor"]
    assert seen == big_office
    assert sizes == [200, 200, 50]


def test_the_browse_hint_does_not_offer_an_unlimited_read(big_office) -> None:
    hint = places.browse_region(office="SWT", limit=1)["truncation_hint"]
    assert "next_cursor" in hint
    assert "0" not in hint.replace(str(ROWS), "")


@pytest.mark.parametrize("limit", [None, True, 0, 201])
@pytest.mark.parametrize(
    "call",
    [
        lambda n: places.search_places("x", limit=n),
        lambda n: places.browse_region(office="SWT", limit=n),
    ],
    ids=["search", "browse"],
)
def test_core_itself_has_no_unlimited_path(no_upstream, call, limit) -> None:
    with pytest.raises(CwmsToolsError) as exc:
        call(limit)
    assert exc.value.envelope.code is ErrorCode.INVALID_FIELD


@both
def test_mcp_refuses_a_bad_limit_without_queueing(
    no_upstream, monkeypatch, argv, tool, args
) -> None:
    """On a saturated pool, queued work times out as `upstream_error` before core runs."""

    async def boom(*a: Any, **k: Any) -> Any:
        raise AssertionError("an invalid limit must not take a worker")

    monkeypatch.setattr(concurrency, "run_sync", boom)
    error = mcp(tool, {**args, "limit": 0})["error"]
    assert error["code"] == "invalid_field"
    assert error["repair"]["arguments"]["limit"] == 200


@both
def test_both_schemas_publish_the_bounds(argv, tool, args) -> None:
    command = next(
        c for c in cli(["schema"])["commands"] if c["path"] == "cwms-tools " + " ".join(argv[:2])
    )
    option = next(o for o in command["options"] if o["name"] == "--limit")
    tools = {t.name: t for t in asyncio.run(build_server().list_tools())}
    published = tools[tool].parameters["properties"]["limit"]
    for schema in (option, published):
        assert (schema["minimum"], schema["maximum"], schema["default"]) == (1, 200, 50)
