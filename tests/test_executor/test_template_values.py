"""Tests for the shared template-value renderer (MCP arguments and ``$continue`` carries)."""

from __future__ import annotations

import json

import pytest

from conductor.config.schema import InputDef
from conductor.exceptions import ExecutionError, TemplateError
from conductor.executor import mcp_step
from conductor.executor.template import TemplateRenderer
from conductor.executor.template_values import (
    coerce_auto,
    render_carried_inputs,
    render_template_value,
)

R = TemplateRenderer()
CTX = {"a": {"output": {"n": 7, "s": "007", "items": [1, 2]}}}


class TestRenderTemplateValue:
    def test_recursive_rendering_and_auto_coercion(self) -> None:
        value = {"n": "{{ a.output.n }}", "nested": ["{{ a.output.s }}", 3, None]}
        assert render_template_value(R, value, CTX, "x") == {"n": 7, "nested": [7, 3, None]}

    def test_matches_mcp_argument_rendering(self) -> None:
        value = {"q": "label: {{ a.output.n }}", "b": "true"}
        assert mcp_step._render_arguments(R, value, CTX, "x") == render_template_value(
            R, value, CTX, "x"
        )

    def test_coerce_auto_rules(self) -> None:
        assert coerce_auto("  ", "x") == ""
        assert coerce_auto("null", "x") is None
        assert coerce_auto("[1, 2]", "x") == [1, 2]
        assert coerce_auto("pre-2", "x") == "pre-2"


class TestCarriedInputs:
    SCHEMA = {
        "cursor": InputDef(type="string", required=False, default=""),
        "count": InputDef(type="number", required=False, default=0),
        "flags": InputDef(type="object", required=False, default={}),
        "done": InputDef(type="boolean", required=False, default=False),
    }

    def test_declared_strings_preserve_numeric_looking_cursor(self) -> None:
        out = render_carried_inputs(R, {"cursor": "{{ a.output.s }}"}, CTX, self.SCHEMA, "r")
        assert out == {"cursor": "007"}

    def test_typed_and_native_structures(self) -> None:
        out = render_carried_inputs(
            R,
            {"count": "{{ a.output.n }}", "flags": {"k": "{{ a.output.items }}"}, "done": True},
            CTX,
            self.SCHEMA,
            "r",
        )
        assert out == {"count": 7, "flags": {"k": [1, 2]}, "done": True}
        json.dumps(out)

    def test_type_mismatch_is_contextual(self) -> None:
        with pytest.raises(ExecutionError, match="carried input 'count'.*'number'"):
            render_carried_inputs(R, {"count": "abc"}, CTX, self.SCHEMA, "Route from 'x'")

    def test_undeclared_carry_rejected_when_schema_exists(self) -> None:
        with pytest.raises(ExecutionError, match="not a declared workflow input"):
            render_carried_inputs(R, {"other": "1"}, CTX, self.SCHEMA, "r")

    def test_no_schema_uses_auto_rule(self) -> None:
        assert render_carried_inputs(R, {"x": "{{ a.output.s }}"}, CTX, None, "r") == {"x": 7}

    def test_template_error_names_the_carry(self) -> None:
        with pytest.raises(TemplateError, match="carried input 'cursor'"):
            render_carried_inputs(R, {"cursor": "{{ missing.x }}"}, CTX, self.SCHEMA, "r")
