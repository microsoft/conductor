"""Translate workflow outputs and MCP inputs to Apple's GenerationSchema JSON."""

from __future__ import annotations

import math
import re
from typing import Any

from conductor.config.schema import OutputField
from conductor.exceptions import ValidationError
from conductor.providers._schema import SchemaDepthError, build_json_schema_field

_MAX_DEPTH = 10
# A shallow DAG of shared definitions can still expand exponentially.
_MAX_NODES = 1024
_INT_MAX = (1 << 63) - 1
_ANNOTATIONS = {"title", "description", "default", "examples", "$comment"}
_GUIDES = {
    "object": {"properties", "required", "additionalProperties", "x-order"},
    "array": {"items", "minItems", "maxItems"},
    "string": {"enum", "const", "pattern"},
    "integer": {"minimum", "maximum"},
    "number": {"minimum", "maximum"},
    "boolean": set(),
}


def output_schema(fields: dict[str, OutputField]) -> dict[str, Any]:
    """Build native guidance; validate the original fields after generation."""
    properties = {}
    for name, field in fields.items():
        try:
            properties[name] = build_json_schema_field(field, max_depth=_MAX_DEPTH)
        except SchemaDepthError as exc:
            raise _invalid(f"output.{name}", str(exc)) from exc
    root = {
        "type": "object",
        "properties": properties,
        "required": [name for name, field in fields.items() if field.required],
    }
    return _Converter(root, tool=False).convert(root, "output", title="Answer")


def tool_schema(name: str, schema: dict[str, Any]) -> dict[str, Any]:
    """Translate an MCP input object without modifying the host validation schema."""
    return _Converter(schema, tool=True).convert(
        schema, f"tool {name}", title=name[:1].upper() + name[1:]
    )


def _invalid(path: str, reason: str) -> ValidationError:
    return ValidationError(f"Apple cannot represent {path}: {reason}", field_name=path)


class _Converter:
    def __init__(self, root: dict[str, Any], *, tool: bool) -> None:
        self.root = root
        self.tool = tool
        self.nodes = 0

    def convert(
        self, node: Any, path: str, depth: int = -1, *, title: str | None = None
    ) -> dict[str, Any]:
        self.nodes += 1
        if depth > _MAX_DEPTH or self.nodes > _MAX_NODES:
            raise _invalid(path, "schema exceeds nesting or expansion limit")
        if not isinstance(node, dict):
            raise _invalid(path, "expected a schema object")

        keys = node.keys() - _ANNOTATIONS
        if node is self.root:
            keys -= {"$schema", "$defs", "definitions"}
        if "$ref" in node:
            if keys != {"$ref"}:
                raise _invalid(path, "constraints alongside $ref are unsupported")
            target = self._resolve(node["$ref"], path)
            native = self.convert(target, path, depth + 1, title=title)
        else:
            kind = node.get("type")
            if isinstance(kind, list) or keys.intersection(("anyOf", "oneOf", "allOf")):
                raise _invalid(path, "nullable and union types are unsupported")
            if title is not None and kind != "object":
                raise _invalid(path, "expected an object at the root")
            if not isinstance(kind, str) or kind not in _GUIDES:
                raise _invalid(path, "expected a single supported type, not a union or null")

            # Native decoding silently drops these. Only workflow output can
            # defer them to strict validation and the tool-free repair loop.
            if not self.tool:
                keys -= {"minLength", "maxLength"}
                if kind != "string":
                    keys.discard("enum")
            unsupported = keys - _GUIDES[kind] - {"type"}
            if unsupported:
                raise _invalid(path, f"unsupported guide {next(iter(unsupported))}")

            native = {"type": kind}
            if kind == "object":
                native.update(self._object(node, path, depth))
                if title is not None:
                    native["title"] = title
            elif kind == "array":
                if "items" not in node:
                    raise _invalid(path, "arrays need an items schema")
                native["items"] = self.convert(node["items"], f"{path}[]", depth + 1)
                _bounds(node, native, path, "minItems", "maxItems")
            elif kind in ("number", "integer"):
                _bounds(node, native, path, "minimum", "maximum")
            elif kind == "string":
                _string_guides(node, native, path)

        if "description" in node:
            if not isinstance(node["description"], str):
                raise _invalid(path, "expected a string description")
            native["description"] = node["description"]
        return native

    def _resolve(self, ref: Any, path: str) -> dict[str, Any]:
        # Restrict pointers to one named root definition. Never invoke a
        # resolver that may perform I/O or reinterpret a remote base URI.
        match = (
            re.fullmatch(r"#/(\$defs|definitions)/((?:[^~/%]|~[01])+)", ref)
            if isinstance(ref, str)
            else None
        )
        if not match:
            raise _invalid(path, "expected a local $ref to a named definition")
        definitions = self.root.get(match[1])
        key = match[2].replace("~1", "/").replace("~0", "~")
        if not isinstance(definitions, dict) or key not in definitions:
            raise _invalid(path, "unresolved local $ref")
        return definitions[key]

    def _object(self, node: dict[str, Any], path: str, depth: int) -> dict[str, Any]:
        properties = node.get("properties", {})
        if not isinstance(properties, dict) or not all(isinstance(k, str) for k in properties):
            raise _invalid(path, "expected named properties")
        if node.get("additionalProperties", False) is not False:
            raise _invalid(path, "open-ended additionalProperties are unsupported")
        if (
            not properties
            and node is not self.root
            and node.get("additionalProperties") is not False
        ):
            raise _invalid(path, "objects need declared properties")

        order = node.get("x-order", list(properties))
        required = node.get("required", [])
        for key, names in (("x-order", order), ("required", required)):
            if (
                not isinstance(names, list)
                or not all(isinstance(name, str) and name in properties for name in names)
                or len(set(names)) != len(names)
                or (key == "x-order" and len(names) != len(properties))
            ):
                raise _invalid(path, f"invalid {key} property list")
        return {
            "properties": {
                name: self.convert(properties[name], f"{path}.{name}", depth + 1) for name in order
            },
            "x-order": list(order),
            "required": list(required),
            "additionalProperties": False,
        }


def _bounds(
    node: dict[str, Any], native: dict[str, Any], path: str, lower: str, upper: str
) -> None:
    for key in (lower, upper):
        if key not in node:
            continue
        value = node[key]
        if node["type"] == "number":
            valid = (type(value) is float and math.isfinite(value)) or (
                type(value) is int and abs(value) <= 2**53
            )
        else:
            minimum = 0 if node["type"] == "array" else -_INT_MAX - 1
            valid = type(value) is int and minimum <= value <= _INT_MAX
        if not valid:
            raise _invalid(path, f"invalid or unrepresentable {key}")
        native[key] = value
    if lower in native and upper in native and native[lower] > native[upper]:
        raise _invalid(path, f"{lower} exceeds {upper}")


def _string_guides(node: dict[str, Any], native: dict[str, Any], path: str) -> None:
    if "pattern" in node:
        if not isinstance(node["pattern"], str):
            raise _invalid(path, "expected a string pattern")
        native["pattern"] = node["pattern"]
    if "enum" in node or "const" in node:
        if "const" in node and "enum" in node:
            raise _invalid(path, "cannot combine const and enum")
        choices = node["enum"] if "enum" in node else [node["const"]]
        if (
            not isinstance(choices, list)
            or not choices
            or not all(isinstance(choice, str) for choice in choices)
        ):
            raise _invalid(path, "expected a nonempty string enum")
        native["enum"] = list(choices)
