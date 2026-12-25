"""The error contract agents branch on (#285).

Argument errors carry the envelope, free-form input that failed parsing is never
echoed, `retry_after_ms` is always present, and every tool result carries `ok`.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import jsonschema
import pytest
from fastmcp import Client
from fastmcp.exceptions import ValidationError
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.core import offices, pagination, values
from cwms_tools.core.errors import CwmsToolsError, ErrorCode, ErrorEnvelope
from cwms_tools.mcp.output_schema import COMPACT_ERROR_SCHEMA
from cwms_tools.mcp.resources import TOOL_ERROR_CODES, capability_contract_payload
from cwms_tools.mcp.server import build_server

SECRET = "secret-token-like-input"
PLACE = {"office": "SWT", "name": "FOSS", "parameter": "Elev"}
WINDOW = {"begin_iso": "2026-05-17T00:00:00Z", "end_iso": "2026-05-18T00:00:00Z"}
runner = CliRunner()


def _call(tool: str, args: dict[str, Any]) -> Any:
    """Call over the real protocol, so the result is what a client receives."""

    async def run() -> Any:
        async with Client(build_server()) as client:
            return await client.call_tool(tool, args, raise_on_error=False)

    return asyncio.run(run())


def _error(tool: str, args: dict[str, Any]) -> dict[str, Any]:
    result = _call(tool, args)
    assert result.is_error
    assert result.structured_content is not None, result.content
    payload = result.structured_content["result"]
    jsonschema.validate(payload, COMPACT_ERROR_SCHEMA)
    assert json.loads(result.content[0].text) == payload
    assert payload["ok"] is False
    assert payload["error"]["source"]["fingerprint"]
    assert payload["error"]["protocol_request_id"]
    return payload["error"]


def _cli_error(argv: list[str]) -> dict[str, Any]:
    result = runner.invoke(app, argv)
    assert result.exit_code == 2
    assert result.stdout == ""
    return json.loads(result.stderr)["error"]


# --- Argument errors -------------------------------------------------------


def test_missing_arguments_are_all_named_in_one_envelope() -> None:
    err = _error("cwms_get_value", {"office": "SWT"})
    assert err["code"] == "invalid_field"
    assert err["details"]["field"] == "name"
    assert "`name`" in err["message"] and "`parameter`" in err["message"]
    assert err["temporary"] is False


@pytest.mark.parametrize(
    ("tool", "args", "field", "allowed"),
    [
        ("cwms_get_value", {**PLACE, "unit": SECRET}, "unit", ("EN", "SI")),
        ("cwms_get_value", {**PLACE, "detail": SECRET}, "detail", ("summary", "full")),
        (
            "cwms_get_history",
            {**PLACE, **WINDOW, "rollup": SECRET},
            "rollup",
            ("raw", "hourly", "daily"),
        ),
    ],
)
def test_out_of_enum_argument_lists_allowed_values(tool, args, field, allowed) -> None:
    err = _error(tool, args)
    assert err["code"] == "invalid_field"
    assert err["details"]["field"] == field
    assert "value" not in err["details"]
    assert all(f"'{v}'" in err["details"]["reason"] for v in allowed)


def test_unknown_argument_is_named_with_the_valid_ones() -> None:
    err = _error("cwms_get_value", {**PLACE, "location": SECRET})
    assert err["code"] == "invalid_field"
    assert err["details"]["field"] == "location"
    assert "window_hours" in err["details"]["reason"]


def test_unknown_argument_on_a_tool_without_arguments() -> None:
    err = _error("cwms_list_offices", {"office": "SWT"})
    assert err["details"]["field"] == "office"
    assert "takes no arguments" in err["details"]["reason"]


def test_misnamed_argument_reports_both_the_missing_and_the_unknown_name() -> None:
    err = _error("cwms_describe_place", {"office": "SWT", "location": "FOSS"})
    assert "`name`" in err["message"] and "`location`" in err["message"]


def test_union_argument_is_reported_once_under_its_own_name() -> None:
    err = _error("cwms_search_places", {"query": "FOSS", "office": {"a": SECRET}})
    assert err["details"]["field"] == "office"
    assert err["message"].count("`office`") == 1


@pytest.mark.parametrize(
    "name", [f"{SECRET} with spaces", "x" * 65, "sk-" + "a1" * 20], ids=["prose", "long", "key"]
)
def test_unknown_argument_name_that_is_not_a_plain_name_is_not_echoed(name) -> None:
    err = _error("cwms_get_value", {**PLACE, name: 1})
    assert name not in json.dumps(err)
    assert "field" not in err["details"]
    assert "window_hours" in err["details"]["reason"]


def test_rejected_number_is_echoed_and_rejected_text_is_not() -> None:
    assert _error("cwms_get_value", {**PLACE, "window_hours": 1.5})["details"]["value"] == 1.5
    err = _error("cwms_get_value", {**PLACE, "window_hours": SECRET})
    assert err["details"]["field"] == "window_hours"
    assert "value" not in err["details"]


def test_rejected_integer_too_large_for_a_float_still_gets_the_envelope() -> None:
    assert _error("cwms_get_value", {**PLACE, "unit": 10**310})["details"]["value"] == 10**310


@pytest.mark.parametrize(
    ("office", "reason"),
    [
        (["SWT", None], "Input should be a valid string."),
        ({"a": 1}, "Input should be a valid string or Input should be a valid list."),
    ],
)
def test_union_argument_reason_matches_the_supplied_shape(office, reason) -> None:
    err = _error("cwms_search_places", {"query": "FOSS", "office": office})
    assert err["details"]["reason"] == reason


def test_rejected_list_item_is_located_by_index() -> None:
    err = _error("cwms_search_places", {"query": "FOSS", "office": ["SWT", None]})
    assert "`office[1]`" in err["message"]
    assert err["details"]["field"] == "office"


def test_unknown_argument_matching_an_internal_alias_keeps_its_own_name() -> None:
    """`office_id` is what producers call `office`; here it is the rejected argument."""
    err = _error("cwms_get_value", {**PLACE, "office_id": "SWT"})
    assert err["details"]["field"] == "office_id"


@pytest.mark.parametrize("tool", sorted(TOOL_ERROR_CODES))
def test_every_tool_answers_a_bad_argument_with_the_envelope(tool) -> None:
    assert _error(tool, {"nope": 1})["code"] == "invalid_field"
    assert "invalid_field" in TOOL_ERROR_CODES[tool]


async def test_validation_error_without_a_pydantic_cause_is_not_relabelled() -> None:
    """Only argument validation is `invalid_field`; anything else keeps its own error."""
    from cwms_tools.mcp.server import _ArgumentErrors

    async def fail(_context: Any) -> Any:
        raise ValidationError("something else")

    with pytest.raises(ValidationError, match="something else"):
        await _ArgumentErrors().on_call_tool(None, fail)  # ty: ignore[invalid-argument-type]


# --- No echo of free-form input that failed parsing ------------------------


def _assert_not_echoed(err: dict[str, Any]) -> None:
    text = json.dumps(err).lower()
    assert SECRET not in text
    assert "value" not in err.get("details", {})
    assert "pydantic" not in text


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("cwms_get_history", {**PLACE, **WINDOW, "begin_iso": SECRET}),
        ("cwms_get_history", {**PLACE, **WINDOW, "end_iso": SECRET}),
        ("cwms_search_places", {"query": "FOSS", "cursor": SECRET}),
        ("cwms_browse_region", {"office": "SWT", "cursor": SECRET}),
        ("cwms_browse_region", {"office": "SWT", "south": SECRET}),
        ("cwms_describe_place", {"office": "SWT", "name": "FOSS", "include_locks": SECRET}),
        ("cwms_publishers_for_parameter", {"parameter": "Elev", "offices": SECRET}),
        ("cwms_get_value", {**PLACE, "unit": SECRET}),
    ],
)
def test_mcp_never_echoes_unparseable_input(monkeypatch, tool, args) -> None:
    monkeypatch.setattr(offices, "require_known_office", lambda office, **_: office)
    _assert_not_echoed(_error(tool, args))


@pytest.mark.parametrize(
    "argv",
    [
        ["value", "history", "SWT/FOSS/Elev", "--begin", SECRET, "--end", WINDOW["end_iso"]],
        ["value", "history", "SWT/FOSS/Elev", "--begin", WINDOW["begin_iso"], "--end", SECRET],
        ["value", "get", SECRET],
        ["value", "profile", SECRET],
        ["place", "describe", SECRET],
        ["place", "parameters", SECRET],
        ["place", "search", "FOSS", "--cursor", SECRET],
        ["mcp", "serve", "--transport", SECRET],
    ],
)
def test_cli_never_echoes_unparseable_input(argv) -> None:
    _assert_not_echoed(_cli_error(argv))


def test_core_rollup_guard_does_not_echo() -> None:
    begin = values.parse_rfc3339(WINDOW["begin_iso"], field="begin")
    end = values.parse_rfc3339(WINDOW["end_iso"], field="end")
    with pytest.raises(CwmsToolsError) as exc:
        values.get_history("SWT", "FOSS", "Elev", begin=begin, end=end, rollup=SECRET)
    _assert_not_echoed(exc.value.envelope.model_dump(mode="json"))


@pytest.mark.parametrize("member", ["kind", "req", "off", "total", "order", "offices"])
def test_a_forged_cursor_member_is_not_echoed(member) -> None:
    cursor = {"v": 1, "kind": "k", "req": "r", "off": 0, "total": 1, "order": "o", "offices": []}
    cursor[member] = SECRET
    decoded = pagination.decode_cursor(pagination.encode_cursor(cursor))

    def check() -> None:
        pagination.validate_continuation(decoded, kind="k", req="r")
        pagination.ensure_total(decoded, total=1)
        pagination.ensure_order(decoded, order="o")
        pagination.coerce_offices(decoded)

    with pytest.raises(CwmsToolsError) as exc:
        check()
    assert exc.value.envelope.code is ErrorCode.INVALID_CURSOR
    _assert_not_echoed(exc.value.envelope.model_dump(mode="json"))


def test_a_malformed_id_in_a_batch_is_located_by_position() -> None:
    """The id itself is not echoed, so the caller needs to know which one it was."""
    err = _cli_error(["value", "get", "A/B/C", SECRET, "D/E/F"])
    _assert_not_echoed(err)
    assert "id 2 of 3" in err["message"].lower()
    assert err["details"]["field"] == "id_specs[1]"


@pytest.mark.parametrize("argv", [["value", "history"], ["value", "profile"]])
def test_a_malformed_single_id_names_the_declared_argument(argv) -> None:
    window = ["--begin", WINDOW["begin_iso"], "--end", WINDOW["end_iso"]]
    err = _cli_error([*argv, SECRET, *(window if "history" in argv else [])])
    assert err["details"]["field"] == "id_spec"


@pytest.mark.parametrize(
    ("tool", "args", "argv"),
    [
        ("cwms_search_places", {"query": "FOSS"}, ["place", "search", "FOSS"]),
        ("cwms_browse_region", {"office": "SWT"}, ["region", "browse", "--office", "SWT"]),
    ],
)
def test_a_limit_repair_never_carries_a_malformed_cursor(tool, args, argv) -> None:
    mcp_err = _error(tool, {**args, "limit": 0, "cursor": SECRET})
    cli_err = _cli_error([*argv, "--limit", "0", "--cursor", SECRET])
    for err in (mcp_err, cli_err):
        assert err["code"] == "invalid_cursor"
        _assert_not_echoed(err)


def test_an_unknown_office_inside_a_cursor_is_rejected_without_echo(monkeypatch) -> None:
    monkeypatch.setattr(offices, "_in_cooldown", lambda _root: False)
    monkeypatch.setattr(offices, "directory_for_validation", lambda **_: (["SWT"], False))
    cursor = pagination.encode_cursor(
        {
            "v": 1,
            "kind": "search_places",
            "req": pagination.request_hash({"q": "FOSS", "parameter": None}),
            "off": 0,
            "total": 1,
            "order": "o",
            "offices": [SECRET],
        }
    )
    err = _error("cwms_search_places", {"query": "FOSS", "cursor": cursor})
    assert err["code"] == "invalid_cursor"
    _assert_not_echoed(err)


def test_a_timestamp_that_parsed_is_still_echoed() -> None:
    err = _error("cwms_get_history", {**PLACE, **WINDOW, "begin_iso": "2026-05-17"})
    assert err["details"]["value"] == "2026-05-17"


# --- `retry_after_ms` ------------------------------------------------------


def test_retry_after_ms_is_present_and_null_on_mcp_and_cli_errors() -> None:
    mcp_err = _error("cwms_get_history", {**PLACE, **WINDOW, "begin_iso": "nope"})
    cli_err = _cli_error(
        ["value", "history", "SWT/FOSS/Elev", "--begin", "nope", "--end", WINDOW["end_iso"]]
    )
    for err in (mcp_err, cli_err):
        assert err["temporary"] is False
        assert err["retry_after_ms"] is None
    assert mcp_err["message"].replace("begin_iso", "begin") == cli_err["message"]


def test_retry_after_ms_is_present_on_resource_errors() -> None:
    from mcp import MCPError

    async def run() -> None:
        async with Client(build_server()) as client:
            await client.read_resource("cwms://overview/does-not-exist")

    with pytest.raises(MCPError) as exc:
        asyncio.run(run())
    data = exc.value.error.data
    assert data is not None and data["temporary"] is False
    assert "retry_after_ms" in data and data["retry_after_ms"] is None


def test_retry_after_ms_is_present_on_a_failed_batch_item(monkeypatch) -> None:
    def fail(*_a: Any, **_k: Any) -> Any:
        raise CwmsToolsError.of(ErrorCode.UPSTREAM_ERROR, "down", temporary=True)

    monkeypatch.setattr(values, "get_value", fail)
    out = json.loads(runner.invoke(app, ["value", "get", "SWT/FOSS/Elev"]).stdout)
    err = out["results"][0]["error"]
    assert "retry_after_ms" in err and err["retry_after_ms"] is None


def test_retry_after_ms_is_null_unless_temporary() -> None:
    fatal = ErrorEnvelope(code=ErrorCode.UPSTREAM_ERROR, message="x", retry_after_ms=5)
    assert fatal.model_dump()["retry_after_ms"] is None
    transient = ErrorEnvelope(
        code=ErrorCode.UPSTREAM_ERROR, message="x", temporary=True, retry_after_ms=5
    )
    assert transient.model_dump()["retry_after_ms"] == 5


def test_error_schema_requires_the_always_present_fields() -> None:
    error = COMPACT_ERROR_SCHEMA["properties"]["error"]
    assert {"temporary", "retry_after_ms"} <= set(error["required"])
    assert error["properties"]["retry_after_ms"]["type"] == ["integer", "null"]


# --- `ok` ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("tool", "args"),
    [
        ("cwms_get_overview_section", {}),
        ("cwms_get_overview_section", {"section_id": "orientation"}),
        (
            "cwms_get_overview_section",
            {"section_id": "orientation", "chunk_id": "orientation-001"},
        ),
        ("cwms_list_offices", {}),
    ],
)
def test_discovery_tools_carry_ok_on_success(monkeypatch, tool, args) -> None:
    monkeypatch.setattr(
        offices, "list_offices", lambda **_: ([{"name": "SWT", "long_name": "Tulsa"}], False)
    )
    if "chunk_id" in args:
        section = _call(tool, {"section_id": args["section_id"]}).structured_content["result"]
        args = {**args, "chunk_id": section["chunks"][0]["chunk_id"]}
    result = _call(tool, args)
    assert not result.is_error, result.content
    assert result.structured_content["result"]["ok"] is True


async def test_every_output_branch_requires_ok() -> None:
    for tool in await build_server().list_tools():
        assert tool.output_schema is not None
        for branch in tool.output_schema["properties"]["result"]["anyOf"]:
            assert "ok" in branch["required"], tool.name
            assert "const" in branch["properties"]["ok"], tool.name


# --- Disclosure ------------------------------------------------------------


def test_capabilities_disclose_the_contract() -> None:
    contract = capability_contract_payload()
    handling = contract["error_handling"]
    assert "invalid_field" in handling["tools"]
    assert "without this envelope" not in handling["tools"]
    assert "never echoed" in handling["value_echo"]
    assert "retry_after_ms" in contract["response_shape"]
