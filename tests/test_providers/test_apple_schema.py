"""Apple native JSON guidance and fail-closed MCP schema translation."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from conductor.config.schema import OutputField
from conductor.exceptions import ValidationError
from conductor.executor.output import validate_output
from conductor.providers._apple.schema import output_schema, tool_schema
from conductor.providers._output_shape import normalize_agent_output


def test_shared_swift_guided_and_repair_frames() -> None:
    frames = json.loads((Path(__file__).parents[1] / "fixtures/apple/frames.json").read_bytes())
    guided, call, _, result = frames["guided"]
    tool = guided["tools"][0]
    assert tool["parameters"] == tool_schema(
        tool["name"],
        {"type": "object", "properties": {"item": {"type": "integer"}}, "required": ["item"]},
    )
    assert call["name"] == tool["name"]
    assert guided["schema"] == output_schema({"answer": OutputField(type="string")})

    # The same wire guide applies when the host adds a length constraint.
    fields = {"answer": OutputField(type="string", maxLength=4)}
    repair, repaired = frames["repair"]
    assert output_schema(fields) == repair["schema"] == guided["schema"]
    with pytest.raises(ValidationError, match="maxLength"):
        validate_output(normalize_agent_output(json.loads(result["text"]), fields), fields)
    validate_output(normalize_agent_output(json.loads(repaired["text"]), fields), fields)
    with pytest.raises(ValidationError, match="answer.*nullable"):
        output_schema({"answer": OutputField(type="string", nullable=True)})


@pytest.mark.parametrize("definitions", ["$defs", "definitions"])
def test_mcp_nested_references_preserve_order_and_do_not_mutate_input(definitions: str) -> None:
    schema: dict[str, Any] = {
        "type": "object",
        "title": "FindArguments",
        "properties": {
            "rows": {
                "type": "array",
                "items": {"$ref": f"#/{definitions}/a~1b~0"},
                "minItems": 0,
                "maxItems": 4,
            },
            "active": {"type": "boolean", "title": "Active", "default": False},
        },
        "required": ["rows"],
        definitions: {
            "a/b~": {
                "type": "object",
                "properties": {
                    "z": {"type": "string", "description": "色", "enum": ["紫", "橙"]},
                    "a": {"type": "integer", "minimum": 0, "maximum": 5},
                },
                "required": ["a"],
                "additionalProperties": False,
            }
        },
    }
    original = deepcopy(schema)
    native = tool_schema("find", schema)
    assert native["x-order"] == ["rows", "active"]
    assert native["required"] == ["rows"]
    assert native["properties"]["active"] == {"type": "boolean"}
    rows = native["properties"]["rows"]
    assert rows["minItems"] == 0 and rows["maxItems"] == 4
    assert rows["items"] == {**original[definitions]["a/b~"], "x-order": ["z", "a"]}
    rows["items"]["properties"]["z"]["enum"].clear()
    assert schema == original


def test_no_argument_tool_and_optional_properties() -> None:
    assert tool_schema("ping", {"type": "object"})["properties"] == {}
    schema = tool_schema("find", {"type": "object", "properties": {"q": {"type": "string"}}})
    assert schema["required"] == []
    assert schema["properties"]["q"] == {"type": "string"}


@pytest.mark.parametrize(
    "param",
    [
        {"type": ["string", "null"]},
        {"anyOf": [{"type": "string"}, {"type": "number"}]},
        {"type": "string", "minLength": 2},
        {"type": "string", "maxLength": 10},
        {"type": "string", "enum": ["blue", None]},
        {"type": "number", "enum": [1, 3]},
        {"type": "boolean", "enum": [True]},
        {"type": "integer", "minimum": 1.5},
        {"type": "number", "maximum": float("inf")},
        {"type": "object", "additionalProperties": {"type": "number"}},
        {"type": "object", "required": ["missing"], "properties": {"q": {"type": "string"}}},
        {"type": "array", "items": {"type": "string"}, "maxItems": 2**63},
        {"type": "array"},
        {"$ref": "#/$defs/missing"},
        {"$ref": "https://example.invalid/never-fetch"},
        {"$ref": "#/$defs/id", "minimum": 3},
    ],
)
def test_unrepresentable_tool_parameters_name_the_offending_path(param: dict[str, Any]) -> None:
    schema = {"type": "object", "properties": {"filters": {"type": "array", "items": param}}}
    with pytest.raises(ValidationError) as error:
        tool_schema("query", schema)
    assert error.value.field_name == "tool query.filters[]"
    assert "never-fetch" not in str(error.value)
    assert error.value.failure_kind is None


def test_refuses_recursive_tools_and_deep_output_without_recursion_errors() -> None:
    ref = {"$ref": "#/$defs/node"}
    with pytest.raises(ValidationError, match="tree.root.*limit"):
        tool_schema("tree", {"type": "object", "properties": {"root": ref}, "$defs": {"node": ref}})

    field = OutputField(type="number")
    for _ in range(12):
        field = OutputField(type="array", items=field)
    with pytest.raises(ValidationError, match="output.rows.*depth"):
        output_schema({"rows": field})
