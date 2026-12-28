"""Unit tests for the TemplateRenderer class.

Tests cover:
- Simple variable substitution
- JSON filter
- Default filter
- Conditional expressions
- Loops
- Missing variables (StrictUndefined)
- Nested access
- Condition evaluation
"""

import json

import pytest

from conductor.exceptions import TemplateError
from conductor.executor.set_step import _yaml_load
from conductor.executor.template import TemplateRenderer


class TestTemplateRendererBasics:
    """Tests for basic template rendering functionality."""

    def test_render_simple_variable(self) -> None:
        """Test rendering a simple variable substitution."""
        renderer = TemplateRenderer()
        result = renderer.render("Hello {{ name }}!", {"name": "World"})
        assert result == "Hello World!"

    def test_render_multiple_variables(self) -> None:
        """Test rendering multiple variables in one template."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ greeting }}, {{ name }}!",
            {"greeting": "Hello", "name": "World"},
        )
        assert result == "Hello, World!"

    def test_render_preserves_trailing_newline(self) -> None:
        """Test that trailing newlines are preserved."""
        renderer = TemplateRenderer()
        result = renderer.render("Hello {{ name }}!\n", {"name": "World"})
        assert result == "Hello World!\n"

    def test_render_empty_context(self) -> None:
        """Test rendering a template with no variables."""
        renderer = TemplateRenderer()
        result = renderer.render("Hello, World!", {})
        assert result == "Hello, World!"


class TestTemplateRendererJsonFilter:
    """Tests for the json filter."""

    def test_json_filter_list(self) -> None:
        """Test serializing a list to JSON."""
        renderer = TemplateRenderer()
        result = renderer.render("{{ items | json }}", {"items": ["a", "b", "c"]})
        assert '"a"' in result
        assert '"b"' in result
        assert '"c"' in result

    def test_json_filter_dict(self) -> None:
        """Test serializing a dict to JSON."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ data | json }}",
            {"data": {"key": "value", "number": 42}},
        )
        assert '"key": "value"' in result
        assert '"number": 42' in result

    def test_json_filter_nested(self) -> None:
        """Test serializing nested objects to JSON."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ data | json }}",
            {"data": {"nested": {"deep": "value"}}},
        )
        assert '"nested"' in result
        assert '"deep": "value"' in result

    def test_json_filter_handles_non_serializable(self) -> None:
        """Test that json filter uses default=str for non-serializable values."""
        renderer = TemplateRenderer()
        # This should not raise, it should convert to string
        result = renderer.render(
            "{{ data | json }}",
            {"data": {"date": "2024-01-01"}},
        )
        assert "2024-01-01" in result


class TestTemplateRendererFromjsonFilter:
    """Tests for the fromjson filter (JSON text to native values)."""

    def test_fromjson_parses_object(self) -> None:
        """Test parsing a JSON object string for key access."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ (text | fromjson).labels }}",
            {"text": '{"labels": ["renovate", "dependencies"]}'},
        )
        assert result == "['renovate', 'dependencies']"

    def test_fromjson_parses_array_with_index(self) -> None:
        """Test parsing a JSON array string for element access."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ (items | fromjson)[1] }}",
            {"items": '["first", "second"]'},
        )
        assert result == "second"

    def test_fromjson_scalars(self) -> None:
        """Test parsing JSON scalar strings."""
        renderer = TemplateRenderer()
        assert renderer.render("{{ n | fromjson }}", {"n": "42"}) == "42"
        assert renderer.render("{{ b | fromjson }}", {"b": "true"}) == "True"
        assert renderer.render("{{ s | fromjson }}", {"s": '"hello"'}) == "hello"

    def test_fromjson_composes_with_default_and_concat(self) -> None:
        """Test the MCP-step argument pattern: parse text, default, append."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ ((text | fromjson).labels | default([])) + ['Conductor::Need human'] }}",
            {"text": '{"labels": ["renovate"]}'},
        )
        assert result == "['renovate', 'Conductor::Need human']"

    def test_fromjson_collection_round_trips_through_tojson_not_bare_repr(self) -> None:
        """Test that a parsed collection must be re-serialized, not interpolated bare.

        Requirement: MCP-step argument coercion YAML-parses the rendered
        string, so a bare ``{{ ... }}`` interpolation of a Python collection
        corrupts it (``None`` becomes the string "None", embedded newlines
        stay repr-escaped), while ``tojson`` emits JSON that parses back into
        the same native value.
        """
        renderer = TemplateRenderer()
        text = '{"labels": [null, "a\\nb"]}'
        bare = renderer.render("{{ (text | fromjson).labels }}", {"text": text})
        assert _yaml_load(bare) == ["None", "a\\nb"]
        via_tojson = renderer.render("{{ (text | fromjson).labels | tojson }}", {"text": text})
        assert _yaml_load(via_tojson) == [None, "a\nb"]

    def test_fromjson_empty_collection_is_truthy_when_interpolated_bare(self) -> None:
        """Test that route conditions must test a collection, not interpolate it.

        Requirement: an empty list rendered bare produces the string "[]",
        which a route condition reads as truthy — conditions must use a
        predicate such as ``length > 0`` on the parsed collection instead.
        """
        renderer = TemplateRenderer()
        text = '{"labels": []}'
        assert renderer.evaluate_condition("{{ (text | fromjson).labels }}", {"text": text})
        assert not renderer.evaluate_condition(
            "{{ (text | fromjson).labels | length > 0 }}", {"text": text}
        )

    def test_fromjson_invalid_json_raises(self) -> None:
        """Test that invalid JSON raises a TemplateError.

        Requirement: the filter's own error contract (specific suggestion,
        original template, and the JSONDecodeError cause) must survive the
        renderer's exception wrapping unchanged.
        """
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError, match="invalid JSON") as exc_info:
            renderer.render("{{ text | fromjson }}", {"text": "not json"})
        error = exc_info.value
        assert error.suggestion == "Check that the source field holds a JSON document"
        assert error.template_string == "{{ text | fromjson }}"
        assert isinstance(error.__cause__, json.JSONDecodeError)

    def test_fromjson_non_string_raises(self) -> None:
        """Test that applying fromjson to a non-string raises a TemplateError.

        Requirement: the filter's specific suggestion must reach the caller
        rather than the renderer's generic "Check template and context" one.
        """
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError, match="expects a JSON string") as exc_info:
            renderer.render("{{ value | fromjson }}", {"value": 42})
        error = exc_info.value
        assert error.suggestion == ("Apply fromjson to a text field such as output.content[0].text")
        assert error.template_string == "{{ value | fromjson }}"


class TestTemplateRendererDefaultFilter:
    """Tests for the default filter."""

    def test_default_filter_with_none(self) -> None:
        """Test default filter returns default when value is None."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": None},
        )
        assert result == "Value: fallback"

    def test_default_filter_with_value(self) -> None:
        """Test default filter returns value when not None."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": "actual"},
        )
        assert result == "Value: actual"

    def test_default_filter_empty_string(self) -> None:
        """Test default filter keeps empty string (only None triggers default)."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": ""},
        )
        assert result == "Value: "

    def test_default_filter_boolean_true_falsey(self) -> None:
        """Test that default filter with boolean=True returns default for falsey values.

        Requirements:
        - When boolean=True, falsey values like None, empty string, 0, False,
          empty list, and empty dict must return the fallback default value.
        """
        renderer = TemplateRenderer()
        falsey_values = [None, "", 0, False, [], {}]
        for val in falsey_values:
            result = renderer.render(
                "Value: {{ value | default('fallback', boolean=True) }}",
                {"value": val},
            )
            assert result == "Value: fallback"

            result_shorthand = renderer.render(
                "Value: {{ value | default('fallback', true) }}",
                {"value": val},
            )
            assert result_shorthand == "Value: fallback"

    def test_default_filter_boolean_true_truthy(self) -> None:
        """Test that default filter with boolean=True returns the truthy value.

        Requirements:
        - When boolean=True, truthy values must be returned unchanged.
        """
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=True) }}",
            {"value": "actual"},
        )
        assert result == "Value: actual"

    def test_default_filter_two_arg_none(self) -> None:
        """Test default filter with two arguments returns default when value is None."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": None},
        )
        assert result == "Value: fallback"

    def test_default_filter_two_arg_empty_string_preserved(self) -> None:
        """Test default filter with two arguments preserves empty string."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": ""},
        )
        assert result == "Value: "

    def test_default_filter_two_arg_zero_preserved(self) -> None:
        """Test default filter with two arguments preserves 0 and returns '0'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": 0},
        )
        assert result == "Value: 0"

    def test_default_filter_two_arg_false_preserved(self) -> None:
        """Test default filter with two arguments preserves False and returns 'False'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": False},
        )
        assert result == "Value: False"

    def test_default_filter_two_arg_empty_list_preserved(self) -> None:
        """Test default filter with two arguments preserves empty list and returns '[]'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": []},
        )
        assert result == "Value: []"

    def test_default_filter_two_arg_empty_dict_preserved(self) -> None:
        """Test default filter with two arguments preserves empty dict and returns '{}'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback') }}",
            {"value": {}},
        )
        assert result == "Value: {}"

    def test_default_filter_boolean_false_none(self) -> None:
        """Test default filter with boolean=False returns default when value is None."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=False) }}",
            {"value": None},
        )
        assert result == "Value: fallback"

    def test_default_filter_boolean_false_empty_string_preserved(self) -> None:
        """Test default filter with boolean=False preserves empty string."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=False) }}",
            {"value": ""},
        )
        assert result == "Value: "

    def test_default_filter_boolean_false_zero_preserved(self) -> None:
        """Test default filter with boolean=False preserves 0 and returns '0'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=False) }}",
            {"value": 0},
        )
        assert result == "Value: 0"

    def test_default_filter_boolean_false_false_preserved(self) -> None:
        """Test default filter with boolean=False preserves False and returns 'False'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=False) }}",
            {"value": False},
        )
        assert result == "Value: False"

    def test_default_filter_boolean_false_empty_list_preserved(self) -> None:
        """Test default filter with boolean=False preserves empty list and returns '[]'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=False) }}",
            {"value": []},
        )
        assert result == "Value: []"

    def test_default_filter_boolean_false_empty_dict_preserved(self) -> None:
        """Test default filter with boolean=False preserves empty dict and returns '{}'."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ value | default('fallback', boolean=False) }}",
            {"value": {}},
        )
        assert result == "Value: {}"

    def test_default_filter_missing_variable_returns_default(self) -> None:
        """Test default filter returns fallback for an undefined variable.

        Requirements:
        - A missing variable guarded by default() must render the fallback instead
          of raising TemplateError under StrictUndefined.
        """
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ missing | default('fallback') }}",
            {},
        )
        assert result == "Value: fallback"

    def test_default_filter_boolean_true_missing_variable_returns_default(self) -> None:
        """Test default filter with boolean=True returns fallback for undefined values.

        Requirements:
        - A missing variable guarded by default(..., boolean=True) or default(..., true)
          must render the fallback instead of evaluating StrictUndefined truthiness.
        """
        renderer = TemplateRenderer()

        result = renderer.render(
            "Value: {{ missing | default('fallback', boolean=True) }}",
            {},
        )
        assert result == "Value: fallback"

        shorthand_result = renderer.render(
            "Value: {{ missing | default('fallback', true) }}",
            {},
        )
        assert shorthand_result == "Value: fallback"

    def test_default_filter_missing_nested_key_returns_default(self) -> None:
        """Test default filter returns fallback for a missing nested dict key.

        Requirements:
        - A missing key on an existing dict guarded by default() must render the
          fallback instead of raising TemplateError.
        """
        renderer = TemplateRenderer()
        result = renderer.render(
            "Value: {{ data.missing | default('fallback') }}",
            {"data": {}},
        )
        assert result == "Value: fallback"


class TestTemplateRendererConditionals:
    """Tests for conditional expressions in templates."""

    def test_if_condition_true(self) -> None:
        """Test if block when condition is true."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% if approved %}Approved{% else %}Rejected{% endif %}",
            {"approved": True},
        )
        assert result == "Approved"

    def test_if_condition_false(self) -> None:
        """Test if block when condition is false."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% if approved %}Approved{% else %}Rejected{% endif %}",
            {"approved": False},
        )
        assert result == "Rejected"

    def test_if_with_comparison(self) -> None:
        """Test if block with comparison operators."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% if score > 5 %}Pass{% else %}Fail{% endif %}",
            {"score": 7},
        )
        assert result == "Pass"

    def test_if_with_nested_access(self) -> None:
        """Test if block accessing nested attributes."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% if output.status == 'ok' %}Success{% endif %}",
            {"output": {"status": "ok"}},
        )
        assert result == "Success"


class TestTemplateRendererLoops:
    """Tests for loop expressions in templates."""

    def test_for_loop_list(self) -> None:
        """Test for loop over a list."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% for item in items %}{{ item }} {% endfor %}",
            {"items": ["a", "b", "c"]},
        )
        assert result == "a b c "

    def test_for_loop_dict(self) -> None:
        """Test for loop over a dict."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% for key, value in data.items() %}{{ key }}={{ value }} {% endfor %}",
            {"data": {"x": 1, "y": 2}},
        )
        assert "x=1" in result
        assert "y=2" in result

    def test_for_loop_with_index(self) -> None:
        """Test for loop with loop index."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{% for item in items %}{{ loop.index }}.{{ item }} {% endfor %}",
            {"items": ["a", "b"]},
        )
        assert result == "1.a 2.b "


class TestTemplateRendererMissingVariables:
    """Tests for StrictUndefined behavior with missing variables."""

    def test_missing_variable_raises_template_error(self) -> None:
        """Test that missing variables raise TemplateError."""
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{{ missing }}", {})
        assert "missing" in str(exc_info.value).lower()

    def test_missing_nested_variable_raises_template_error(self) -> None:
        """Test that missing nested variables raise TemplateError."""
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{{ data.missing }}", {"data": {}})
        assert "missing" in str(exc_info.value).lower()

    def test_template_error_has_suggestion(self) -> None:
        """Test that TemplateError includes a suggestion."""
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{{ undefined_var }}", {})
        assert exc_info.value.suggestion is not None

    @pytest.mark.parametrize(
        ("template", "context", "missing"),
        [
            ("{{ missing }}", {}, "missing"),
            ("{{ output }}", {}, "output"),
        ],
    )
    def test_root_variable_metadata(self, template: str, context: dict, missing: str) -> None:
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render(template, context)
        error = exc_info.value
        assert error.template_string == template
        assert error.undefined_variable == missing
        assert error.suggestion == f"Ensure variable '{missing}' is defined in the context"
        assert error.__cause__ is not None

    @pytest.mark.parametrize(
        ("template", "context"),
        [
            ("{{ output.ok }}", {"output": {}}),
            ("{{ output['ok'] }}", {"output": {}}),
            ("{{ output[4] }}", {"output": [1]}),
        ],
    )
    def test_missing_member_does_not_infer_root(self, template: str, context: dict) -> None:
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render(template, context)
        error = exc_info.value
        assert error.template_string == template
        assert error.undefined_variable is None
        assert "key, attribute, or index" in error.suggestion
        assert "dict object" not in error.suggestion
        assert "list object" not in error.suggestion
        assert "unknown" not in error.suggestion

    def test_unrecognized_undefined_message_uses_generic_advice(self) -> None:
        from jinja2 import UndefinedError

        renderer = TemplateRenderer()

        def fail(value: object) -> object:
            raise UndefinedError("surprising 'quoted' shape")

        renderer.env.filters["fail"] = fail
        template = "{{ value | fail }}"
        with pytest.raises(TemplateError) as exc_info:
            renderer.render(template, {"value": 1})
        error = exc_info.value
        assert "surprising 'quoted' shape" in error.args[0]
        assert error.template_string == template
        assert error.undefined_variable is None
        assert "available context" in error.suggestion

    def test_syntax_error_has_template_metadata(self) -> None:
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{{ output. }}", {"output": {}})
        assert exc_info.value.template_string == "{{ output. }}"


class TestTemplateRendererNestedAccess:
    """Tests for accessing nested data in templates."""

    def test_nested_dict_access(self) -> None:
        """Test accessing nested dict values."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ workflow.input.goal }}",
            {"workflow": {"input": {"goal": "test goal"}}},
        )
        assert result == "test goal"

    def test_deeply_nested_access(self) -> None:
        """Test accessing deeply nested values."""
        renderer = TemplateRenderer()
        result = renderer.render(
            "{{ a.b.c.d.e }}",
            {"a": {"b": {"c": {"d": {"e": "found"}}}}},
        )
        assert result == "found"

    def test_agent_output_access(self) -> None:
        """Test accessing agent output in typical workflow context."""
        renderer = TemplateRenderer()
        context = {
            "workflow": {"input": {"query": "test"}},
            "researcher": {"output": {"findings": "result data"}},
        }
        result = renderer.render(
            "Query: {{ workflow.input.query }}\nFindings: {{ researcher.output.findings }}",
            context,
        )
        assert "Query: test" in result
        assert "Findings: result data" in result


class TestTemplateRendererEvaluateCondition:
    """Tests for the evaluate_condition method."""

    def test_evaluate_condition_true(self) -> None:
        """Test evaluating a true condition."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ output.approved }}",
            {"output": {"approved": True}},
        )
        assert result is True

    def test_evaluate_condition_false(self) -> None:
        """Test evaluating a false condition."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ output.approved }}",
            {"output": {"approved": False}},
        )
        assert result is False

    def test_evaluate_condition_comparison(self) -> None:
        """Test evaluating a comparison condition."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ output.score > 5 }}",
            {"output": {"score": 7}},
        )
        assert result is True

    def test_evaluate_condition_comparison_false(self) -> None:
        """Test evaluating a comparison that returns false."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ output.score > 5 }}",
            {"output": {"score": 3}},
        )
        assert result is False

    def test_evaluate_condition_string_true(self) -> None:
        """Test that string 'true' evaluates to True."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": "true"},
        )
        assert result is True

    def test_evaluate_condition_string_yes(self) -> None:
        """Test that string 'yes' evaluates to True."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": "yes"},
        )
        assert result is True

    def test_evaluate_condition_string_1(self) -> None:
        """Test that string '1' evaluates to True."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": "1"},
        )
        assert result is True

    def test_evaluate_condition_string_false(self) -> None:
        """Test that string 'false' evaluates to False."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": "false"},
        )
        assert result is False

    def test_evaluate_condition_string_no(self) -> None:
        """Test that string 'no' evaluates to False."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": "no"},
        )
        assert result is False

    def test_evaluate_condition_empty_string(self) -> None:
        """Test that empty string evaluates to False."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": ""},
        )
        assert result is False

    @pytest.mark.parametrize("value", [None, 0.0, -0.0])
    @pytest.mark.parametrize("expression", ["{{ value }}", "  {{ value }}\n"])
    def test_evaluate_condition_null_and_float_zero(
        self, expression: str, value: float | None
    ) -> None:
        """Test that null and float zero evaluate to False."""
        renderer = TemplateRenderer()
        assert renderer.evaluate_condition(expression, {"value": value}) is False

    def test_evaluate_condition_none_text_is_truthy(self) -> None:
        """Test that the ordinary text "none" is not read as a null value."""
        renderer = TemplateRenderer()
        assert renderer.evaluate_condition("{{ value }}", {"value": "none"}) is True

    def test_evaluate_condition_truthy_string(self) -> None:
        """Test that non-empty, non-boolean string evaluates to True."""
        renderer = TemplateRenderer()
        result = renderer.evaluate_condition(
            "{{ value }}",
            {"value": "some text"},
        )
        assert result is True

    def test_evaluate_condition_case_insensitive(self) -> None:
        """Test that boolean string evaluation is case insensitive."""
        renderer = TemplateRenderer()
        assert renderer.evaluate_condition("{{ v }}", {"v": "TRUE"}) is True
        assert renderer.evaluate_condition("{{ v }}", {"v": "False"}) is False
        assert renderer.evaluate_condition("{{ v }}", {"v": "YES"}) is True


class TestTemplateRendererSyntaxErrors:
    """Tests for handling syntax errors in templates."""

    def test_invalid_syntax_raises_template_error(self) -> None:
        """Test that invalid template syntax raises TemplateError."""
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{{ invalid syntax }}", {})
        assert "syntax" in str(exc_info.value).lower()

    def test_unclosed_block_raises_template_error(self) -> None:
        """Test that unclosed blocks raise TemplateError."""
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{% if true %}no endif", {})
        assert exc_info.value.suggestion is not None

    def test_unclosed_variable_raises_template_error(self) -> None:
        """Test that unclosed variable tags raise TemplateError."""
        renderer = TemplateRenderer()
        with pytest.raises(TemplateError) as exc_info:
            renderer.render("{{ name", {"name": "test"})
        assert exc_info.value.suggestion is not None


class TestTemplateRendererParallelOutputs:
    """Tests for rendering templates with parallel group outputs."""

    def test_render_parallel_group_output(self) -> None:
        """Test rendering template that accesses parallel group outputs."""
        renderer = TemplateRenderer()
        context = {
            "research_group": {
                "outputs": {
                    "researcher1": {"finding": "Discovery A"},
                    "researcher2": {"finding": "Discovery B"},
                },
                "errors": {},
            }
        }
        result = renderer.render(
            "Results: {{ research_group.outputs.researcher1.finding }} and "
            "{{ research_group.outputs.researcher2.finding }}",
            context,
        )
        assert result == "Results: Discovery A and Discovery B"

    def test_render_parallel_group_with_errors(self) -> None:
        """Test rendering template that checks parallel group errors."""
        renderer = TemplateRenderer()
        context = {
            "validators": {
                "outputs": {
                    "validator1": {"status": "pass"},
                },
                "errors": {
                    "validator2": {
                        "agent_name": "validator2",
                        "message": "Failed to validate",
                    }
                },
            }
        }
        template = (
            "{% if validators.errors %}Found {{ validators.errors | length }} error(s)"
            "{% else %}All passed{% endif %}"
        )
        result = renderer.render(template, context)
        assert "Found 1 error(s)" in result

    def test_render_loop_over_parallel_outputs(self) -> None:
        """Test rendering template that loops over parallel outputs."""
        renderer = TemplateRenderer()
        context = {
            "analyzers": {
                "outputs": {
                    "analyzer_a": {"score": 85},
                    "analyzer_b": {"score": 92},
                    "analyzer_c": {"score": 78},
                },
                "errors": {},
            }
        }
        template = (
            "{% for name, output in analyzers.outputs.items() %}"
            "{{ name }}: {{ output.score }}\n"
            "{% endfor %}"
        )
        result = renderer.render(template, context)
        assert "analyzer_a: 85" in result
        assert "analyzer_b: 92" in result
        assert "analyzer_c: 78" in result

    def test_render_mixed_regular_and_parallel_outputs(self) -> None:
        """Test rendering template with both regular and parallel outputs."""
        renderer = TemplateRenderer()
        context = {
            "workflow": {"input": {"topic": "AI"}},
            "planner": {"output": {"steps": ["research", "analyze"]}},
            "research_team": {
                "outputs": {
                    "researcher1": {"summary": "Finding 1"},
                    "researcher2": {"summary": "Finding 2"},
                },
                "errors": {},
            },
        }
        template = """Topic: {{ workflow.input.topic }}
Plan: {{ planner.output.steps | json }}
Research findings:
- {{ research_team.outputs.researcher1.summary }}
- {{ research_team.outputs.researcher2.summary }}"""
        result = renderer.render(template, context)
        assert "Topic: AI" in result
        assert "Finding 1" in result
        assert "Finding 2" in result

    def test_render_parallel_output_with_json_filter(self) -> None:
        """Test rendering parallel outputs with json filter."""
        renderer = TemplateRenderer()
        context = {
            "checkers": {
                "outputs": {
                    "syntax_check": {"valid": True, "warnings": []},
                    "style_check": {"valid": False, "issues": ["line too long"]},
                },
                "errors": {},
            }
        }
        result = renderer.render(
            "{{ checkers.outputs | json }}",
            context,
        )
        assert "syntax_check" in result
        assert "style_check" in result
        assert "valid" in result

    def test_render_conditional_on_parallel_errors(self) -> None:
        """Test conditional rendering based on parallel errors."""
        renderer = TemplateRenderer()
        context_with_errors = {
            "tasks": {
                "outputs": {},
                "errors": {
                    "task1": {"message": "Failed"},
                },
            }
        }
        context_no_errors = {
            "tasks": {
                "outputs": {
                    "task1": {"result": "Success"},
                },
                "errors": {},
            }
        }

        template = (
            """{% if tasks.errors %}Failures detected{% else %}All tasks succeeded{% endif %}"""
        )

        result_with_errors = renderer.render(template, context_with_errors)
        assert "Failures detected" in result_with_errors

        result_no_errors = renderer.render(template, context_no_errors)
        assert "All tasks succeeded" in result_no_errors

    def test_render_default_filter_with_parallel_output(self) -> None:
        """Test default filter with potentially None parallel output field."""
        renderer = TemplateRenderer()
        context = {
            "group": {
                "outputs": {
                    "agent1": {"result": "data"},
                    "agent2": {"result": None},  # Field exists but is None
                },
                "errors": {},
            }
        }
        # Access field that's None with default filter
        result = renderer.render(
            "{{ group.outputs.agent2.result | default('N/A') }}",
            context,
        )
        assert result == "N/A"
