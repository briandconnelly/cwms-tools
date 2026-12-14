"""Unexpected internal errors should follow the public error contract."""

from __future__ import annotations

import json

import pytest
from fastmcp import Client
from typer.testing import CliRunner

from cwms_tools.cli.app import app
from cwms_tools.cli.commands import offices
from cwms_tools.cli.exit_codes import WRAPPER_BUG
from cwms_tools.core import values
from cwms_tools.mcp.server import build_server

_PRIVATE_DETAIL = "synthetic producer detail"


def _producer_crash(*_args, **_kwargs):
    raise RuntimeError(_PRIVATE_DETAIL)


def test_offices_cli_producer_exception_is_a_command_error(monkeypatch) -> None:
    monkeypatch.setattr(offices, "offices_payload", _producer_crash)
    result = CliRunner().invoke(app, ["offices"])
    assert result.exit_code == WRAPPER_BUG
    assert result.stdout == ""
    envelope = json.loads(result.stderr)
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "wrapper_bug"
    assert _PRIVATE_DETAIL not in result.stderr


def test_value_cli_producer_exception_is_an_item_error(monkeypatch) -> None:
    monkeypatch.setattr(values, "get_value", _producer_crash)
    result = CliRunner().invoke(app, ["value", "get", "SWT/TEST/Elev"])
    assert result.exit_code == WRAPPER_BUG
    assert result.stderr == ""
    item = json.loads(result.stdout)["results"][0]
    assert item["ok"] is False
    assert item["error"]["code"] == "wrapper_bug"
    assert _PRIVATE_DETAIL not in result.stdout


def test_value_cli_batch_continues_after_unexpected_exception(monkeypatch) -> None:
    calls: list[str] = []

    def crash_then_succeed(office, name, parameter, **_):
        calls.append(name)
        if name == "CRASH":
            raise RuntimeError(_PRIVATE_DETAIL)
        return {
            "ts_id": "FOSS.Elev.Inst.15Minutes.0.Ccp-Rev",
            "office_id": "SWT",
            "location": "FOSS",
            "parameter": "Elev",
            "unit": "ft",
            "publisher": "Ccp-Rev",
            "value": 1.5,
            "timestamp": "2026-01-01T00:00:00Z",
            "status_class": "unknown",
            "thresholds_active": [],
            "level_lookup_status": "skipped",
        }

    monkeypatch.setattr(values, "get_value", crash_then_succeed)
    result = CliRunner().invoke(app, ["value", "get", "SWT/CRASH/Elev", "SWT/FOSS/Elev"])
    assert calls == ["CRASH", "FOSS"]
    assert result.exit_code == WRAPPER_BUG
    assert result.stderr == ""
    batch = json.loads(result.stdout)
    assert [item["id"] for item in batch["results"]] == ["SWT/CRASH/Elev", "SWT/FOSS/Elev"]
    assert [item["ok"] for item in batch["results"]] == [False, True]
    assert batch["results"][0]["error"]["code"] == "wrapper_bug"
    assert batch["summary"] == {"requested": 2, "ok": 1, "failed": 1}
    assert batch["partial"] is True
    assert _PRIVATE_DETAIL not in result.stdout


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed_payload", [False, True])
async def test_value_mcp_producer_or_validation_exception_is_structured(
    monkeypatch, malformed_payload
) -> None:
    producer = (
        (lambda *a, **k: {"value": _PRIVATE_DETAIL}) if malformed_payload else _producer_crash
    )
    monkeypatch.setattr(values, "get_value", producer)
    async with Client(build_server()) as client:
        result = await client.call_tool(
            "cwms_get_value",
            {"office": "SWT", "name": "TEST", "parameter": "Elev"},
            raise_on_error=False,
        )
    assert result.is_error is True
    assert result.structured_content is not None
    envelope = result.structured_content["result"]
    assert envelope["ok"] is False
    assert envelope["error"]["code"] == "wrapper_bug"
    assert _PRIVATE_DETAIL not in json.dumps(envelope)
