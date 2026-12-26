"""#317: a description may say "null" only where the response really carries one.

`CompactDumpMixin` drops a None field unless the model names it in `_keep_null`, so
"null when ..." in a description usually describes a key the agent will never see.
Every mention in `tools/list` is listed here with the null it refers to. A new mention
fails until someone checks it, and a listed one fails once its null stops being kept.
"""

from __future__ import annotations

import asyncio
import re
from typing import Any, cast

import pytest
from pydantic import BaseModel

from cwms_tools.core import errors, models
from cwms_tools.core._compact import CompactDumpMixin
from cwms_tools.core.models import (
    BatchItem,
    DescribePlaceResponse,
    HistoryPoint,
    HistoryResponse,
    ListParametersResponse,
    PlaceSummary,
    ProfileSensor,
)
from cwms_tools.mcp.resources import capability_contract_payload
from cwms_tools.mcp.server import build_server

_NULL = re.compile(r"\bnull(s|ed)?\b", re.IGNORECASE)

#: A model field whose None reaches the wire.
_Kept = tuple[type[CompactDumpMixin], str]
#: A `dict[str, Any]` field passed through verbatim, inner nulls included.
_PASSTHROUGH = "passthrough"

#: (tool, label) -> the null its description means. The label is a property name,
#: "<docstring>", or a model-level label from `_mentions`.
REVIEWED: dict[tuple[str, str], _Kept | str] = {
    ("cwms_describe_place", "locks"): _PASSTHROUGH,
    ("cwms_get_history", "malformed"): (HistoryPoint, "value"),
    ("cwms_get_history", "malformed_count"): (HistoryPoint, "value"),
    ("cwms_get_history", "summary"): (HistoryResponse, "summary"),
    ("cwms_get_profile", "<docstring>"): (ProfileSensor, "value"),
}


def _mentions(node: Any, label: str, out: set[str]) -> None:
    """Record the label of every description under `node` that says null.

    A property's description is filed under the property's name; a model's own
    description under `<schema>` for the root or `$defs.<Model>` for a nested one.
    """
    if isinstance(node, dict):
        text = node.get("description")
        if isinstance(text, str) and _NULL.search(text):
            out.add(label)
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for name, sub in value.items():
                    _mentions(sub, name, out)
            elif key == "$defs" and isinstance(value, dict):
                for name, sub in value.items():
                    _mentions(sub, f"$defs.{name}", out)
            else:
                _mentions(value, label, out)
    elif isinstance(node, list):
        for item in node:
            _mentions(item, label, out)


def _null_mentions() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for tool in asyncio.run(build_server().list_tools()):
        wire = tool.to_mcp_tool().model_dump(by_alias=True, mode="json")
        props: set[str] = set()
        _mentions(wire["outputSchema"], "<schema>", props)
        _mentions(wire["inputSchema"], "<schema>", props)
        found |= {(tool.name, prop) for prop in props}
        if _NULL.search(wire["description"]):
            found.add((tool.name, "<docstring>"))
    return found


def test_the_scan_finds_a_mention_that_is_known_to_be_there() -> None:
    out: set[str] = set()
    schema = {
        "description": "Root: null when empty.",
        "properties": {"a": {"description": "Null if unset."}, "b": {}},
        "$defs": {
            "Inner": {"description": "Nulled on failure.", "properties": {"c": {}}},
            "Quiet": {"description": "Omitted when unset."},
        },
    }
    _mentions(schema, "<schema>", out)
    assert out == {"<schema>", "a", "$defs.Inner"}
    assert ("cwms_get_history", "summary") in _null_mentions()


def test_every_null_mention_in_tools_list_has_been_reviewed() -> None:
    assert _null_mentions() == set(REVIEWED)


@pytest.mark.parametrize("key", [k for k, r in REVIEWED.items() if r != _PASSTHROUGH])
def test_a_reviewed_null_is_one_the_model_keeps(key: tuple[str, str]) -> None:
    model, field = cast("_Kept", REVIEWED[key])
    assert issubclass(model, BaseModel) and field in model.model_fields
    assert field in model._keep_null


def test_nulls_inside_a_passthrough_record_survive_the_dump() -> None:
    lock = {"name": "L", "maximum-lock-lift": None, "invalid_fields": ["maximum-lock-lift"]}
    dumped = _describe(locks=[lock]).model_dump(mode="json")
    assert dumped["locks"] == [lock]


def _describe(**fields: Any) -> DescribePlaceResponse:
    base: dict[str, Any] = {
        "office_id": "SWT",
        "name": "FOSS",
        "location": {},
        "partial": False,
        "partial_reasons": [],
        "parameters": [],
        "parameter_count": 0,
        "publishers": [],
        "ts_ids": [],
        "source": {"fingerprint": "f" * 64},
    }
    return DescribePlaceResponse.model_validate(base | fields)


# --- The four descriptions #317 named -------------------------------------------------


def test_describe_place_omits_what_its_descriptions_call_omitted() -> None:
    dumped = _describe().model_dump(mode="json")
    assert not {"project", "data_at", "last_data_timestamp"} & set(dumped)
    # An empty list is a different answer from a missing one, and is kept.
    assert _describe(data_at=[]).model_dump(mode="json")["data_at"] == []
    # So is an empty project: detail=summary of a project with neither field set.
    assert _describe(project={}).model_dump(mode="json")["project"] == {}


@pytest.mark.parametrize("field", ["project", "partial_reasons", "data_at"])
def test_describe_place_descriptions_say_omitted(field: str) -> None:
    text = DescribePlaceResponse.model_fields[field].description or ""
    assert "omitted" in text.lower() and not _NULL.search(text)


@pytest.mark.parametrize("model", [PlaceSummary, DescribePlaceResponse, ListParametersResponse])
def test_last_data_timestamp_is_described_as_omitted(model: type[BaseModel]) -> None:
    text = model.model_fields["last_data_timestamp"].description or ""
    assert "omitted" in text and not _NULL.search(text)


def test_data_at_description_names_the_condition_the_code_uses() -> None:
    # The lookup runs when `ts_ids` is empty, which is not the same as
    # `parameter_count == 0`: an id that does not parse counts no parameter.
    text = DescribePlaceResponse.model_fields["data_at"].description or ""
    assert "`ts_ids` is empty" in text and "[]" in text
    assert "parameter_count" not in text


def test_partial_reasons_lists_every_reason_describe_place_can_add() -> None:
    text = DescribePlaceResponse.model_fields["partial_reasons"].description or ""
    for reason in (
        "not_a_project",
        "project_lookup_4xx",
        "project_lookup_empty",
        "project_lookup_temporary",
        "data_at_lookup_failed",
        "lock_lookup_failed",
    ):
        assert reason in text, reason


# --- `response_shape` in capabilities --------------------------------------------------


#: Every null `response_shape` promises: the model that keeps it, and the words that say so.
_PROMISED: dict[tuple[str, str], str] = {
    ("ValueWithContextResponse", "value"): "`cwms_get_value` reading",
    ("ValueWithContextResponse", "timestamp"): "`cwms_get_value` reading",
    ("HistoryPoint", "value"): "history point",
    ("HistoryPoint", "timestamp"): "history point",
    ("ProfileSensor", "value"): "profile sensor",
    ("ProfileSensor", "timestamp"): "profile sensor",
    ("HistoryResponse", "summary"): "history's `summary`",
    ("BatchItemError", "retry_after_ms"): "`retry_after_ms` on every error",
    ("ErrorEnvelope", "retry_after_ms"): "`retry_after_ms` on every error",
}


def test_response_shape_names_every_kept_null() -> None:
    """Per model, not per field name: a model that stops keeping a null must fail here
    even while another model still keeps a field of the same name."""
    kept = {
        (cls.__name__, field)
        for module in (models, errors)
        for cls in vars(module).values()
        if isinstance(cls, type) and issubclass(cls, CompactDumpMixin)
        for field in cls._keep_null
    }
    assert kept == set(_PROMISED)
    text = capability_contract_payload()["response_shape"]
    for (_, field), words in _PROMISED.items():
        assert f"`{field}`" in text and words in text, words
    assert "upstream records" in text


def test_response_shape_does_not_promise_nulls_on_batch_items() -> None:
    assert not BatchItem._keep_null
    item = BatchItem(office="SWT", name="FOSS", parameter="Elev", ok=True)
    assert not {"value", "timestamp"} & set(item.model_dump(mode="json"))
    assert "`cwms_get_values` item omits them" in capability_contract_payload()["response_shape"]
