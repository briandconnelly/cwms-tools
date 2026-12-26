"""#286: chunk metadata, instructions layout, window bounds and capability facts."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

import jsonschema
import mcp.types as mcp_types
import pytest
from fastmcp import Client

from cwms_tools.core import deadline, overview
from cwms_tools.mcp import contract as contract_module
from cwms_tools.mcp import resources as resources_module
from cwms_tools.mcp.contract import canonical_fingerprint, server_instructions
from cwms_tools.mcp.resources import TOOL_INVENTORY, capability_contract_payload
from cwms_tools.mcp.server import build_server

README = Path(__file__).resolve().parent.parent / "README.md"
FINAL_LINE = "END OF CWMS-TOOLS INSTRUCTIONS"
CHUNKED = [s.section_id for s in overview.all_sections() if s.chunk_count() > 1]


def _read(uri: str) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        async with Client(build_server()) as client:
            contents = await client.read_resource(uri)
            assert isinstance(contents[0], mcp_types.TextResourceContents)
            return json.loads(contents[0].text)

    return asyncio.run(go())


def _section(**args: Any) -> dict[str, Any]:
    """The tool's payload as sent, checked against the schema it advertises."""

    async def go() -> dict[str, Any]:
        async with Client(build_server()) as client:
            result = await client.call_tool("cwms_get_overview_section", args)
            schema = next(
                t.output_schema
                for t in await client.list_tools()
                if t.name == "cwms_get_overview_section"
            )
            assert schema is not None
            assert result.structured_content is not None
            jsonschema.validate(result.structured_content, schema)
            return result.structured_content["result"]

    return asyncio.run(go())


# --------------------------------------------------------------------------
# Chunk reads
# --------------------------------------------------------------------------


def test_the_bundled_document_still_has_chunked_sections() -> None:
    assert CHUNKED  # otherwise the tests below run on nothing


@pytest.mark.parametrize("section_id", CHUNKED)
@pytest.mark.parametrize("surface", ["tool", "resource"])
def test_following_next_chunk_id_reads_the_whole_section(surface, section_id) -> None:
    section = overview.get_section(section_id)
    assert section is not None
    listed = [c["chunk_id"] for c in _section(section_id=section_id)["chunks"]]

    body, visited, chunk_id = "", [], listed[0]
    while chunk_id is not None:
        if surface == "tool":
            page = _section(section_id=section_id, chunk_id=chunk_id)
            meta = page["chunks"][0]
        else:
            page = meta = _read(f"cwms://overview/{section_id}/chunk/{chunk_id}")
        assert (page["title"], page["summary"]) == (section.title, section.summary)
        assert meta["chunk_id"] == chunk_id
        # Absent, not null, on the last chunk (see `response_shape`).
        assert ("next_chunk_id" in page) is meta["has_more"]
        visited.append(chunk_id)
        body += page["body"]
        chunk_id = page.get("next_chunk_id")
    assert visited == listed
    assert body == section.body


@pytest.mark.parametrize("section_id", CHUNKED)
def test_a_full_section_read_points_at_the_second_chunk(section_id) -> None:
    full = _section(section_id=section_id, detail="full")
    assert full["next_chunk_id"] == full["chunks"][1]["chunk_id"]


def test_a_summary_read_omits_absent_fields() -> None:
    assert not {"body", "next_chunk_id"} & set(_section(section_id="gotchas"))


# --------------------------------------------------------------------------
# Server instructions
# --------------------------------------------------------------------------


def test_instructions_name_their_final_line_near_the_top() -> None:
    lines = server_instructions().splitlines()
    assert lines[-1] == FINAL_LINE
    assert lines.count(FINAL_LINE) == 1
    notice = next(i for i, line in enumerate(lines) if FINAL_LINE in line)
    assert notice <= 2
    assert "cwms://capabilities" in lines[notice]


def test_instructions_put_rules_before_routing() -> None:
    text = server_instructions()
    assert text.index("\nRULES\n") < text.index("\nROUTING\n")
    rules = text[text.index("\nRULES\n") : text.index("\nROUTING\n")]
    for needle in ("`office`", "`name`", "`parameter`", "`ts_id`", "`publisher`"):
        assert needle in rules, needle
    for needle in ("case-sensitive", "not verified", "unasked", "public"):
        assert needle in rules, needle


def test_instructions_stay_short_because_some_clients_repeat_them() -> None:
    # #316: Codex CLI 0.180.0 in code mode adds the whole text to every tool a model looks
    # up, so each character costs once per tool. Reference detail belongs in
    # `cwms://capabilities`. (Claude Code cut at 2,048 before 2.1.296; this is well inside.)
    assert len(server_instructions()) <= 1400


def test_the_fallback_the_instructions_name_has_what_they_point_to() -> None:
    """#316: the tracker URL and defect guidance left the instructions, so a client
    without resources must be able to reach both through the tool they name."""
    text = server_instructions()
    assert "`issues_url`" in text and "`issue_reporting`" in text
    assert "detail='full'" in text.split("RULES")[0]
    assert "issues_url" in _section(section_id="capabilities")["capabilities"]
    full = _section(section_id="capabilities", detail="full")["capabilities"]
    assert full["issues_url"] and "upstream_error" in full["issue_reporting"]


# --------------------------------------------------------------------------
# window_hours bounds
# --------------------------------------------------------------------------


@pytest.mark.parametrize("tool", ["cwms_get_value", "cwms_get_profile"])
def test_mcp_schemas_publish_the_window_bounds(tool) -> None:
    schema = contract_module.tool_definitions()[tool]["input_schema"]
    window = schema["properties"]["window_hours"]
    assert (window["minimum"], window["maximum"]) == (1, 8784)
    # The handler, not pydantic, refuses the value: see test_value_window.py.


# --------------------------------------------------------------------------
# cwms://capabilities
# --------------------------------------------------------------------------


def test_capabilities_serve_every_contract_field() -> None:
    """`data_provenance` was fingerprinted and cross-referenced but never served."""
    served = _read("cwms://capabilities")
    static = capability_contract_payload()
    auth = static.pop("auth")
    assert served["prerequisites"]["auth"] == auth
    assert {k: served.get(k) for k in static} == static


def test_capabilities_state_protocol_cache_deadline_and_cursor_facts() -> None:
    served = _read("cwms://capabilities")
    assert served["protocol"]["verified_revisions"] == ["2026-07-28", "2025-11-25"]
    assert served["protocol"]["transports"] == ["stdio", "streamable-http"]
    assert "cache" in served["read_only_hint"]
    budget = served["call_deadline"]
    assert (budget["default_seconds"], budget["env"]) == (60.0, "CWMS_TOOLS_DEADLINE")
    assert "upstream_error" in budget["on_expiry"]
    assert "invalid_cursor" in served["pagination"]
    assert "no fixed expiry" in served["pagination"]
    assert "instructions" in served["fingerprint_covers"]


def test_the_new_facts_are_fingerprinted(monkeypatch: pytest.MonkeyPatch) -> None:
    base = canonical_fingerprint()
    original = capability_contract_payload()
    for key in ("protocol", "fingerprint_covers", "read_only_hint", "call_deadline", "pagination"):
        changed = {**original, key: "MUTATED"}
        monkeypatch.setattr(resources_module, "capability_contract_payload", lambda c=changed: c)
        assert canonical_fingerprint() != base, key


def test_a_deadline_override_changes_neither_the_default_nor_the_fingerprint(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _read("cwms://capabilities")
    monkeypatch.setenv("CWMS_TOOLS_DEADLINE", "7")
    assert deadline.overall_deadline() == 7
    after = _read("cwms://capabilities")
    assert after["call_deadline"] == before["call_deadline"]
    assert after["fingerprint"] == before["fingerprint"]


def test_readme_tool_table_lists_every_tool() -> None:
    rows = re.findall(r"^\| `(cwms_\w+)` \|", README.read_text(encoding="utf-8"), re.MULTILINE)
    assert sorted(rows) == sorted(TOOL_INVENTORY)
