"""Contract test: every error code advertised in TOOL_ERROR_CODES is provable.

For each (tool, code) pair there is a provocation — concrete arguments plus
mocked upstream behavior — that makes the live handler return that code.
Set-equality per tool means: an advertised code with no fixture FAILS (the
F1 class of drift), and a provoked code that is not advertised FAILS.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable

import cwms
import pytest
import responses

from cwms_tools.core import batch, places, publishers_index, session, values
from cwms_tools.core.cache import Cache, set_cache
from cwms_tools.core.errors import ErrorCode
from cwms_tools.mcp import server as server_module
from cwms_tools.mcp.resources import TOOL_ERROR_CODES
from cwms_tools.mcp.server import build_server

API_ROOT = "https://example.test/cwms-data/"


@pytest.fixture
def configured(tmp_path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("CWMS_TOOLS_API_ROOT", API_ROOT)
    session._state["config"] = None
    cwms.init_session(api_root=API_ROOT, pool_connections=4)
    session.configure_session()
    cache = Cache(directory=tmp_path / "cache")
    set_cache(cache)
    yield
    cache.close()
    set_cache(None)
    session._state["config"] = None


def _call(server, name, args):
    return asyncio.run(server.call_tool(name, arguments=args))


def _error_code(result) -> str | None:
    structured = result.structured_content or {}
    payload = structured.get("result", structured)
    if payload.get("ok") is False:
        return payload["error"]["code"]
    return None


def _mock_all(mocked, status: int, json_body=None, headers=None) -> None:
    """Catch-all upstream mock: every CDA GET returns `status`."""
    mocked.add(
        responses.GET,
        re.compile(rf"{API_ROOT}.*"),
        json=json_body if json_body is not None else {"detail": "boom"},
        status=status,
        headers=headers or {},
    )


GOOD_ARGS = {
    "cwms_search_places": {"query": "FOSS", "office": "SWT"},
    "cwms_describe_place": {"office": "SWT", "name": "FOSS"},
    "cwms_list_parameters": {"office": "SWT", "name": "FOSS"},
    "cwms_browse_region": {"office": "SWT"},
    "cwms_get_value": {"office": "SWT", "name": "FOSS", "parameter": "Elev"},
    "cwms_get_history": {
        "office": "SWT",
        "name": "FOSS",
        "parameter": "Elev",
        "begin_iso": "2026-05-17T00:00:00Z",
        "end_iso": "2026-05-18T00:00:00Z",
    },
    "cwms_get_profile": {"office": "SWT", "name": "GWLW_S1", "parameter": "Temp-Water"},
}

NW_STUB_ARGS = {
    "cwms_search_places": {"query": "x", "office": "NWO"},
    "cwms_describe_place": {"office": "NWO", "name": "BECR"},
    "cwms_list_parameters": {"office": "NWO", "name": "BECR"},
    "cwms_browse_region": {"office": "NWO"},
    "cwms_get_value": {"office": "NWO", "name": "BECR", "parameter": "Elev"},
    "cwms_get_history": {
        "office": "NWO",
        "name": "BECR",
        "parameter": "Elev",
        "begin_iso": "2026-05-17T00:00:00Z",
        "end_iso": "2026-05-18T00:00:00Z",
    },
    "cwms_get_profile": {"office": "NWO", "name": "BECR", "parameter": "Temp-Water"},
    # #183: an explicit office list of only stubs raises rather than an empty ok.
    "cwms_publishers_for_parameter": {"parameter": "Elev", "offices": ["NWO"]},
}

# (tool, code) -> (args, upstream_status or None for purely-local provocations)
PROVOCATIONS: dict[tuple[str, str], tuple[dict, int | None]] = {}
for tool, stub_args in NW_STUB_ARGS.items():
    PROVOCATIONS[(tool, "ghost_office")] = (stub_args, None)
for tool in ("cwms_search_places", "cwms_browse_region"):
    PROVOCATIONS[(tool, "invalid_cursor")] = (
        {**GOOD_ARGS[tool], "cursor": "garbage-cursor", "limit": 5},
        None,
    )
for tool, args in GOOD_ARGS.items():
    PROVOCATIONS[(tool, "rate_limited")] = (args, 429)
    PROVOCATIONS[(tool, "upstream_error")] = (args, 500)
PROVOCATIONS[("cwms_describe_place", "not_found")] = (GOOD_ARGS["cwms_describe_place"], 404)
PROVOCATIONS[("cwms_list_parameters", "not_found")] = (GOOD_ARGS["cwms_list_parameters"], 404)
PROVOCATIONS[("cwms_get_value", "not_found")] = (GOOD_ARGS["cwms_get_value"], 404)
PROVOCATIONS[("cwms_get_history", "not_found")] = (GOOD_ARGS["cwms_get_history"], 404)
PROVOCATIONS[("cwms_get_history", "invalid_field")] = (
    {**GOOD_ARGS["cwms_get_history"], "begin_iso": "not-a-date"},
    None,
)
PROVOCATIONS[("cwms_get_history", "usage_error")] = (
    {
        **GOOD_ARGS["cwms_get_history"],
        "end_iso": GOOD_ARGS["cwms_get_history"]["begin_iso"],  # empty window
    },
    None,
)
PROVOCATIONS[("cwms_search_places", "usage_error")] = (
    {**GOOD_ARGS["cwms_search_places"], "state": "OK"},  # state with office (#188)
    None,
)
PROVOCATIONS[("cwms_browse_region", "usage_error")] = (
    {"office": "SWT", "south": 1.0},  # partial bbox
    None,
)
DIRECTORY = [{"office-id": "SWT", "long-name": "Tulsa District", "type": "DIS"}]


def _arm_directory(mocked) -> None:
    mocked.add(responses.GET, f"{API_ROOT}offices", json=DIRECTORY, status=200)


# (tool, code) -> callable that registers the exact upstream mocks the provocation needs.
ARMED: dict[tuple[str, str], Callable[[responses.RequestsMock], None]] = {}
for tool in (
    "cwms_search_places",
    "cwms_describe_place",
    "cwms_list_parameters",
    "cwms_browse_region",
    "cwms_get_value",
    "cwms_get_profile",
):
    PROVOCATIONS[(tool, "invalid_field")] = ({**GOOD_ARGS[tool], "office": "XYZ"}, None)
    ARMED[(tool, "invalid_field")] = _arm_directory
PROVOCATIONS[("cwms_get_overview_section", "not_found")] = (
    {"section_id": "no-such-section"},
    None,
)
PROVOCATIONS[("cwms_get_overview_section", "usage_error")] = (
    {"chunk_id": "no-such-chunk"},  # chunk_id without section_id
    None,
)


GHOST_LOCATIONS = {
    "locations": [
        {"office-id": "SWT", "name": "FOSS", "latitude": 35.55, "longitude": -98.97},
    ]
}


def _arm_ghost(mocked) -> None:
    mocked.add(responses.GET, f"{API_ROOT}catalog/TIMESERIES", json={"entries": []}, status=200)
    mocked.add(responses.GET, f"{API_ROOT}catalog/LOCATIONS", json=GHOST_LOCATIONS, status=200)


for tool in ("cwms_get_value", "cwms_get_history"):
    PROVOCATIONS[(tool, "ghost_location")] = (GOOD_ARGS[tool], None)
    ARMED[(tool, "ghost_location")] = _arm_ghost


def _arm_wrong_case_profile_parent(mocked) -> None:
    """The catalog lists the canonical `GWLW_S1` (and its depth children); the
    call asks for `gwlw_s1`, so no child matches and the parent is absent."""
    _arm_directory(mocked)
    mocked.add(
        responses.GET,
        f"{API_ROOT}catalog/LOCATIONS",
        json={
            "entries": [
                {"office": "SWT", "name": "GWLW_S1"},
                {"office": "SWT", "name": "GWLW_S1-D3,0ft"},
            ]
        },
        status=200,
    )
    mocked.add(
        responses.GET,
        f"{API_ROOT}catalog/TIMESERIES",
        json={"entries": [{"name": "GWLW_S1-D3,0ft.Temp-Water.Inst.1Hour.0.IRIDIUM-REV"}]},
        status=200,
    )


PROVOCATIONS[("cwms_get_profile", "not_found")] = (
    {**GOOD_ARGS["cwms_get_profile"], "name": "gwlw_s1"},
    None,
)
ARMED[("cwms_get_profile", "not_found")] = _arm_wrong_case_profile_parent
# Every explicit office fails validation: raise rather than an ok, empty result.
PROVOCATIONS[("cwms_publishers_for_parameter", "invalid_field")] = (
    {"parameter": "Elev", "offices": ["XYZ"]},
    None,
)
ARMED[("cwms_publishers_for_parameter", "invalid_field")] = _arm_directory


# Any argument these tools do not take (#285).
for _tool in ("cwms_get_overview_section", "cwms_list_offices"):
    PROVOCATIONS[(_tool, "invalid_field")] = ({"nope": 1}, None)


PROVOCATIONS[("cwms_get_values", "invalid_field")] = ({"items": []}, None)


#: Advertised codes that upstream mocks cannot provoke: `cwms_list_offices` degrades to a
#: fallback slice on any fetch failure and `cwms_publishers_for_parameter` absorbs per-office
#: failures into `coverage`, so only the per-call deadline (an executor queue past its
#: budget) produces `upstream_error`. Covered in tests/test_upstream_deadline.py by
#: `test_mcp_tool_returns_an_envelope_when_the_deadline_passes_in_the_queue`.
DEADLINE_ONLY: set[tuple[str, str]] = {
    ("cwms_list_offices", "upstream_error"),
    ("cwms_publishers_for_parameter", "upstream_error"),
}


_INTERNAL_PRODUCERS = {
    "cwms_search_places": (places, "search_places"),
    "cwms_describe_place": (places, "describe_place"),
    "cwms_list_parameters": (places, "list_parameters"),
    "cwms_browse_region": (places, "browse_region"),
    "cwms_get_value": (values, "get_value"),
    "cwms_get_values": (batch, "check_items"),
    "cwms_get_history": (values, "get_history"),
    "cwms_get_profile": (values, "get_profile"),
    "cwms_publishers_for_parameter": (publishers_index, "publishers_for_parameter"),
    "cwms_get_overview_section": (server_module, "overview_section_payload"),
    "cwms_list_offices": (server_module, "offices_payload"),
}
_INTERNAL_ARGS = {
    **GOOD_ARGS,
    "cwms_get_values": {"items": [GOOD_ARGS["cwms_get_value"]]},
    "cwms_publishers_for_parameter": {"parameter": "Elev"},
    "cwms_get_overview_section": {"section_id": "fixture"},
    "cwms_list_offices": {},
}
for _tool in _INTERNAL_PRODUCERS:
    PROVOCATIONS[(_tool, "wrapper_bug")] = (_INTERNAL_ARGS[_tool], None)


def _internal_failure(*_args, **_kwargs):
    raise RuntimeError("synthetic internal failure")


def test_every_advertised_code_has_a_provocation() -> None:
    advertised = {(tool, code) for tool, codes in TOOL_ERROR_CODES.items() for code in codes}
    advertised -= DEADLINE_ONLY
    assert advertised == set(PROVOCATIONS), (
        "TOOL_ERROR_CODES and the provocation table drifted. Advertised-but-unprovable "
        f"codes: {sorted(advertised - set(PROVOCATIONS))}; provoked-but-unadvertised: "
        f"{sorted(set(PROVOCATIONS) - advertised)}"
    )


def test_advertised_codes_subset_of_enum() -> None:
    enum_values = {c.value for c in ErrorCode}
    for tool, codes in TOOL_ERROR_CODES.items():
        assert set(codes) <= enum_values, f"{tool} advertises unknown codes"


@pytest.mark.parametrize(("tool", "code"), sorted(PROVOCATIONS))
def test_provocation_returns_advertised_code(
    configured, validating_directory, monkeypatch: pytest.MonkeyPatch, tool: str, code: str
) -> None:
    args, status = PROVOCATIONS[(tool, code)]
    if code == "wrapper_bug":
        module, attr = _INTERNAL_PRODUCERS[tool]
        monkeypatch.setattr(module, attr, _internal_failure)
    server = build_server()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        if (tool, code) in ARMED:
            ARMED[(tool, code)](mocked)
        if status is not None:
            _mock_all(mocked, status, headers={"Retry-After": "0"} if status == 429 else {})
        result = _call(server, tool, args)
    assert _error_code(result) == code


def test_publishers_for_parameter_absorbs_office_errors(configured) -> None:
    """Per-office upstream failures are absorbed: they degrade into
    coverage.offices_error_skipped on an ok:true response. Only an explicit
    office list in which every code fails validation raises (`ghost_office` or
    `invalid_field`; see the provocations above)."""
    server = build_server()
    with responses.RequestsMock(assert_all_requests_are_fired=False) as mocked:
        _mock_all(mocked, 500)
        result = _call(
            server, "cwms_publishers_for_parameter", {"parameter": "Elev", "offices": ["SWT"]}
        )
    structured = result.structured_content or {}
    payload = structured.get("result", structured)
    assert payload["ok"] is True
    assert "SWT" in payload["coverage"]["offices_error_skipped"]
