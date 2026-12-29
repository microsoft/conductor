"""Unit tests for output validation.

Tests cover:
- Type validation for all supported types
- Missing field detection
- Nested object validation
- Array item validation
- JSON parsing from raw responses
"""

import json
import time
from typing import Any

import pytest

from conductor.config.schema import OutputField
from conductor.exceptions import ValidationError
from conductor.executor.output import (
    check_type,
    parse_json_output,
    validate_output,
)


class TestCheckType:
    """Tests for check_type helper function."""

    def test_string_type(self) -> None:
        """Test string type checking."""
        assert check_type("hello", "string") is True
        assert check_type("", "string") is True
        assert check_type(123, "string") is False
        assert check_type(None, "string") is False

    def test_number_type(self) -> None:
        """Test number type checking."""
        assert check_type(42, "number") is True
        assert check_type(3.14, "number") is True
        assert check_type(0, "number") is True
        assert check_type(-1, "number") is True
        assert check_type("42", "number") is False
        # Booleans should not count as numbers
        assert check_type(True, "number") is False
        assert check_type(False, "number") is False

    def test_boolean_type(self) -> None:
        """Test boolean type checking."""
        assert check_type(True, "boolean") is True
        assert check_type(False, "boolean") is True
        assert check_type(1, "boolean") is False
        assert check_type("true", "boolean") is False

    def test_array_type(self) -> None:
        """Test array type checking."""
        assert check_type([], "array") is True
        assert check_type([1, 2, 3], "array") is True
        assert check_type(["a", "b"], "array") is True
        assert check_type({}, "array") is False
        assert check_type("[]", "array") is False

    def test_object_type(self) -> None:
        """Test object type checking."""
        assert check_type({}, "object") is True
        assert check_type({"key": "value"}, "object") is True
        assert check_type([], "object") is False
        assert check_type("{}", "object") is False

    def test_unknown_type(self) -> None:
        """Test unknown type accepts anything."""
        assert check_type("anything", "unknown_type") is True
        assert check_type(123, "unknown_type") is True


class TestValidateOutput:
    """Tests for validate_output function."""

    def test_valid_string_field(self) -> None:
        """Test validation of valid string field."""
        schema = {"answer": OutputField(type="string")}
        content = {"answer": "Hello, world!"}

        # Should not raise
        validate_output(content, schema)

    def test_valid_number_field(self) -> None:
        """Test validation of valid number field."""
        schema = {"count": OutputField(type="number")}
        content = {"count": 42}

        validate_output(content, schema)

    def test_valid_boolean_field(self) -> None:
        """Test validation of valid boolean field."""
        schema = {"is_valid": OutputField(type="boolean")}
        content = {"is_valid": True}

        validate_output(content, schema)

    def test_valid_array_field(self) -> None:
        """Test validation of valid array field."""
        schema = {"items": OutputField(type="array")}
        content = {"items": [1, 2, 3]}

        validate_output(content, schema)

    def test_valid_object_field(self) -> None:
        """Test validation of valid object field."""
        schema = {"data": OutputField(type="object")}
        content = {"data": {"key": "value"}}

        validate_output(content, schema)

    def test_missing_field_raises(self) -> None:
        """Test that missing field raises ValidationError."""
        schema = {"answer": OutputField(type="string")}
        content = {}

        with pytest.raises(ValidationError, match="Missing required output field: answer"):
            validate_output(content, schema)

    def test_wrong_type_raises(self) -> None:
        """Test that wrong type raises ValidationError."""
        schema = {"count": OutputField(type="number")}
        content = {"count": "not a number"}

        with pytest.raises(ValidationError, match="wrong type.*expected number.*got str"):
            validate_output(content, schema)

    def test_multiple_fields(self) -> None:
        """Test validation of multiple fields."""
        schema = {
            "name": OutputField(type="string"),
            "age": OutputField(type="number"),
            "active": OutputField(type="boolean"),
        }
        content = {"name": "Alice", "age": 30, "active": True}

        validate_output(content, schema)

    def test_extra_fields_allowed(self) -> None:
        """Test that extra fields in content are allowed."""
        schema = {"required_field": OutputField(type="string")}
        content = {"required_field": "value", "extra_field": "ignored"}

        validate_output(content, schema)


class TestValidateOutputNested:
    """Tests for nested structure validation."""

    def test_nested_object_validation(self) -> None:
        """Test validation of nested object."""
        schema = {
            "person": OutputField(
                type="object",
                properties={
                    "name": OutputField(type="string"),
                    "age": OutputField(type="number"),
                },
            )
        }
        content = {"person": {"name": "Alice", "age": 30}}

        validate_output(content, schema)

    def test_nested_object_missing_field(self) -> None:
        """Test that missing field in nested object raises."""
        schema = {
            "person": OutputField(
                type="object",
                properties={
                    "name": OutputField(type="string"),
                    "age": OutputField(type="number"),
                },
            )
        }
        content = {"person": {"name": "Alice"}}

        with pytest.raises(ValidationError, match="Missing required output field: age"):
            validate_output(content, schema)

    def test_array_items_validation(self) -> None:
        """Test validation of array items."""
        schema = {
            "numbers": OutputField(
                type="array",
                items=OutputField(type="number"),
            )
        }
        content = {"numbers": [1, 2, 3, 4, 5]}

        validate_output(content, schema)

    def test_array_items_wrong_type(self) -> None:
        """Test that wrong type in array raises."""
        schema = {
            "numbers": OutputField(
                type="array",
                items=OutputField(type="number"),
            )
        }
        content = {"numbers": [1, 2, "three", 4]}

        with pytest.raises(ValidationError, match="Array item 2.*wrong type"):
            validate_output(content, schema)


class TestValidateOutputArrayRecursion:
    """Tests for recursive validation of array item schemas (issue regression)."""

    def test_array_of_objects_valid_passes(self) -> None:
        """Valid array<object> content must pass unchanged (no false positives)."""
        schema = {
            "findings": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={
                        "title": OutputField(type="string"),
                        "score": OutputField(type="number"),
                    },
                ),
            )
        }
        content = {
            "findings": [
                {"title": "first", "score": 1.0},
                {"title": "second", "score": 2.0},
            ]
        }

        validate_output(content, schema)

    def test_array_of_objects_missing_nested_field_raises(self) -> None:
        """Missing required field inside an array item must raise (previously silently accepted)."""
        schema = {
            "findings": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={
                        "title": OutputField(type="string"),
                        "score": OutputField(type="number"),
                    },
                ),
            )
        }
        content = {
            "findings": [
                {"title": "first", "score": 1.0},
                {"title": "second"},
            ]
        }

        with pytest.raises(ValidationError, match="Missing required output field: score"):
            validate_output(content, schema)

    def test_array_of_objects_wrong_nested_type_raises(self) -> None:
        """Wrong-typed nested field inside an array item must raise."""
        schema = {
            "findings": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={
                        "title": OutputField(type="string"),
                        "score": OutputField(type="number"),
                    },
                ),
            )
        }
        content = {
            "findings": [
                {"title": 42, "score": 1.0},
            ]
        }

        with pytest.raises(ValidationError, match="wrong type"):
            validate_output(content, schema)

    def test_nested_array_of_objects_deep_error_raises(self) -> None:
        """array<array<object>> must validate the object level, pinning general recursion."""
        schema = {
            "matrix": OutputField(
                type="array",
                items=OutputField(
                    type="array",
                    items=OutputField(
                        type="object",
                        properties={"v": OutputField(type="number")},
                    ),
                ),
            )
        }
        content = {
            "matrix": [
                [{"v": 1.0}, {"v": "x"}],
            ]
        }

        with pytest.raises(ValidationError, match="wrong type"):
            validate_output(content, schema)

    def test_array_without_items_unchanged(self) -> None:
        """Arrays declared without items keep historical passthrough behavior."""
        schema = {"tags": OutputField(type="array")}
        content = {"tags": [1, "two", {"three": 3}]}

        validate_output(content, schema)

    def test_builder_shaped_deep_schema_invalid_content_raises(self) -> None:
        """A schema at the builder boundary (max_depth=10) must be
        enforceable without RecursionError."""
        from conductor.providers._schema import build_json_schema_field

        # Build 5 array/object pairs: depth 10 leaf string at the innermost level.
        inner: OutputField = OutputField(type="string")
        for _ in range(5):
            inner = OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={"x": inner},
                ),
            )
        schema_root = {"data": inner}

        built = build_json_schema_field(inner)
        assert isinstance(built, dict)

        # Content mirrors the nested structure with a wrong-typed leaf.
        content: dict[str, Any] = {"data": [{"x": [{"x": [{"x": [{"x": [{"x": 123}]}]}]}]}]}

        with pytest.raises(ValidationError, match="wrong type"):
            validate_output(content, schema_root)

    def test_validate_output_does_not_call_check_type_directly(self) -> None:
        """After refactor all value checks must flow through _validate_field."""
        import inspect

        from conductor.executor.output import _validate_field, validate_output

        validate_source = inspect.getsource(validate_output)
        validate_field_source = inspect.getsource(_validate_field)

        assert "check_type(" not in validate_source
        assert "check_type(" in validate_field_source


class TestParseJsonOutput:
    """Tests for parse_json_output function."""

    def test_parse_simple_object(self) -> None:
        """Test parsing simple JSON object."""
        raw = '{"answer": "Hello"}'
        result = parse_json_output(raw)

        assert result == {"answer": "Hello"}

    def test_parse_with_whitespace(self) -> None:
        """Test parsing JSON with leading/trailing whitespace."""
        raw = '  \n{"answer": "Hello"}  \n'
        result = parse_json_output(raw)

        assert result == {"answer": "Hello"}

    def test_parse_from_markdown_code_block(self) -> None:
        """Test parsing JSON from markdown code block."""
        raw = """Here is the answer:
```json
{"answer": "Hello", "value": 42}
```
"""
        result = parse_json_output(raw)

        assert result == {"answer": "Hello", "value": 42}

    def test_parse_from_code_block_without_language(self) -> None:
        """Test parsing JSON from code block without language specifier."""
        raw = """
```
{"result": "success"}
```
"""
        result = parse_json_output(raw)

        assert result == {"result": "success"}

    def test_parse_with_text_before_json(self) -> None:
        """Test parsing when JSON is preceded by text."""
        raw = 'Here is the result: {"answer": "test"}'
        result = parse_json_output(raw)

        assert result == {"answer": "test"}

    def test_parse_array_wraps_in_result(self) -> None:
        """Test that parsing an array wraps it in a result key."""
        raw = '["a", "b", "c"]'
        result = parse_json_output(raw)

        assert result == {"result": ["a", "b", "c"]}

    def test_parse_invalid_json_raises(self) -> None:
        """Test that invalid JSON raises ValidationError."""
        raw = "This is not JSON at all"

        with pytest.raises(ValidationError, match="Failed to parse JSON"):
            parse_json_output(raw)

    def test_parse_nested_json(self) -> None:
        """Test parsing nested JSON structure."""
        raw = '{"person": {"name": "Alice", "tags": ["dev", "py"]}}'
        result = parse_json_output(raw)

        assert result["person"]["name"] == "Alice"
        assert result["person"]["tags"] == ["dev", "py"]

    def test_parse_json_with_triple_backticks_inside_string(self) -> None:
        """Triple-backticks inside a string field must not truncate the JSON.

        Reproduces brainstorm Issue #1: the non-greedy fence-extraction regex
        closed at the first inner ``` instead of the actual closing fence,
        producing invalid JSON and triggering parse-recovery loops.
        """
        raw = '```json\n{"code": "use ```fenced``` blocks", "n": 1}\n```'
        result = parse_json_output(raw)

        assert result == {"code": "use ```fenced``` blocks", "n": 1}

    def test_parse_json_with_multiple_fenced_blocks_first_wins(self) -> None:
        """When the response contains multiple fenced JSON blocks, the first
        valid block wins.

        Pins the behavior chosen for the multi-block trade-off raised in PR
        review (greedy regex would have captured everything between the first
        and last fence and failed to parse). The current implementation tries
        each non-greedy candidate in order and returns the first that parses.
        """
        raw = '```json\n{"a": 1}\n```\n\nupdated answer:\n\n```json\n{"a": 2}\n```'
        result = parse_json_output(raw)

        assert result == {"a": 1}

    def test_parse_json_with_trailing_prose(self) -> None:
        """Trailing explanation after a valid JSON object must be ignored."""
        raw = '{"a": 1}\nHope this helps!'
        assert parse_json_output(raw) == {"a": 1}

    def test_parse_json_with_preceding_braces(self) -> None:
        """Non-JSON braces in leading prose must not block later valid JSON."""
        raw = 'The set {x} gives: {"a": 1}'
        assert parse_json_output(raw) == {"a": 1}

    def test_parse_json_with_preceding_bracket_and_object(self) -> None:
        """A bracketed citation before a JSON object must not be returned as the payload."""
        raw = 'Note [1]: {"a": 1}'
        assert parse_json_output(raw) == {"a": 1}

    def test_parse_json_strips_leading_think_block(self) -> None:
        """Leading <think>...</think> blocks must be stripped before JSON extraction."""
        raw = '<think>maybe {"a": 0}</think>\n{"a": 1}'
        assert parse_json_output(raw) == {"a": 1}

    def test_parse_json_array_with_trailing_prose(self) -> None:
        """Top-level JSON arrays with surrounding prose still wrap in {'result': ...}."""
        raw = 'Here is the list: [{"a": 1}, {"b": 2}]\nDone.'
        assert parse_json_output(raw) == {"result": [{"a": 1}, {"b": 2}]}

    def test_parse_json_truncated_outer_object_does_not_return_nested_object(self) -> None:
        """A truncated outer JSON object must fail instead of returning a nested object."""
        raw = '{"person": {"name": "Alice"}, "answer": "trun'
        with pytest.raises(ValidationError, match="Failed to parse JSON"):
            parse_json_output(raw)

    def test_parse_json_truncated_outer_object_does_not_return_nested_array(self) -> None:
        """A truncated outer JSON object must fail instead of returning a nested array."""
        raw = '{"a": [1, 2], "b": "unterminated'
        with pytest.raises(ValidationError, match="Failed to parse JSON"):
            parse_json_output(raw)

    def test_parse_json_malformed_outer_object_does_not_return_nested_object(self) -> None:
        """A malformed outer JSON object must fail instead of returning a later nested object."""
        raw = '{"a": invalid, "b": {"c": 1}}'
        with pytest.raises(ValidationError, match="Failed to parse JSON"):
            parse_json_output(raw)

    @pytest.mark.parametrize("template", ["{}", "```json\n{}\n```"], ids=["plain", "fenced"])
    @pytest.mark.parametrize("key", ["person", "'person'"], ids=["unquoted", "single-quoted"])
    def test_parse_json_malformed_first_key_does_not_return_nested_object(
        self, template: str, key: str
    ) -> None:
        """An outer object that fails at its first key must not yield a nested object."""
        raw = template.replace("{}", f'{{{key}: {{"name": "Alice"}}}}')
        with pytest.raises(ValidationError, match="Failed to parse JSON"):
            parse_json_output(raw)

    def test_parse_json_citation_does_not_override_truncated_object(self) -> None:
        """A citation must not be returned when the payload after it is truncated."""
        raw = 'Note [1]: {"result": [2,'
        with pytest.raises(ValidationError, match="Failed to parse JSON") as exc_info:
            parse_json_output(raw)
        assert isinstance(exc_info.value.__cause__, json.JSONDecodeError)

    @pytest.mark.parametrize("fragment", ["{x, y}", "[see docs]", "[the user's note]"])
    def test_parse_json_skips_bracketed_prose(self, fragment: str) -> None:
        """Bracketed prose without JSON structure must not block a later object."""
        assert parse_json_output(f'Given {fragment}: {{"a": 1}}') == {"a": 1}


class TestValidateOutputConstraints:
    """Tests for output field constraint validation."""

    def test_nullable_null_passes(self) -> None:
        """A nullable field must accept an explicit null value."""
        schema = {"value": OutputField(type="string", nullable=True)}
        validate_output({"value": None}, schema)

    def test_nullable_null_rejected_when_not_nullable(self) -> None:
        """A non-nullable field must reject an explicit null value."""
        schema = {"value": OutputField(type="string", nullable=False)}
        with pytest.raises(ValidationError, match="Output field 'value' must not be null"):
            validate_output({"value": None}, schema)

    def test_enum_passes_when_value_is_member(self) -> None:
        """A value listed in enum must pass."""
        schema = {"color": OutputField(type="string", enum=["red", "blue"])}
        validate_output({"color": "blue"}, schema)

    def test_enum_rejects_non_member(self) -> None:
        """A value not listed in enum must raise a precise error."""
        schema = {"color": OutputField(type="string", enum=["red", "blue"])}
        with pytest.raises(
            ValidationError,
            match="Output field 'color' must be one of \\['red', 'blue'\\], got 'green'",
        ):
            validate_output({"color": "green"}, schema)

    def test_enum_number_accepts_float_int_equality(self) -> None:
        """A number enum [1] must accept 1.0 using plain Python equality."""
        schema = {"value": OutputField(type="number", enum=[1])}
        validate_output({"value": 1.0}, schema)

    def test_enum_number_rejects_boolean(self) -> None:
        """A number enum [1] rejects True at the type layer (bool is not a number),

        mirroring the _reject_bool BeforeValidator on the pydantic path.
        """
        schema = {"value": OutputField(type="number", enum=[1])}
        with pytest.raises(ValidationError, match="has wrong type"):
            validate_output({"value": True}, schema)

    def test_enum_boolean_only_matches_boolean_enum(self) -> None:
        """A boolean value must only match a boolean enum, not a number enum."""
        schema = {"value": OutputField(type="boolean", enum=[True])}
        validate_output({"value": True}, schema)

    def test_pattern_passes(self) -> None:
        """A string matching the regex pattern must pass."""
        schema = {"value": OutputField(type="string", pattern=r"^a")}
        validate_output({"value": "abc"}, schema)

    def test_pattern_rejects_non_matching(self) -> None:
        """A string not matching the regex pattern must raise a precise error."""
        schema = {"value": OutputField(type="string", pattern=r"^a")}
        with pytest.raises(
            ValidationError,
            match="Output field 'value' does not match pattern '\\^a'",
        ):
            validate_output({"value": "xyz"}, schema)

    def test_min_length_passes(self) -> None:
        """A string meeting minLength must pass."""
        schema = {"value": OutputField(type="string", minLength=2)}
        validate_output({"value": "ab"}, schema)

    def test_min_length_rejects_too_short(self) -> None:
        """A string shorter than minLength must raise a precise error."""
        schema = {"value": OutputField(type="string", minLength=2)}
        with pytest.raises(
            ValidationError,
            match="Output field 'value' is shorter than minLength 2",
        ):
            validate_output({"value": "a"}, schema)

    def test_max_length_passes(self) -> None:
        """A string meeting maxLength must pass."""
        schema = {"value": OutputField(type="string", maxLength=3)}
        validate_output({"value": "abc"}, schema)

    def test_max_length_rejects_too_long(self) -> None:
        """A string longer than maxLength must raise a precise error."""
        schema = {"value": OutputField(type="string", maxLength=3)}
        with pytest.raises(
            ValidationError,
            match="Output field 'value' is longer than maxLength 3",
        ):
            validate_output({"value": "abcd"}, schema)

    def test_array_bounds_without_item_schema(self) -> None:
        # Bounds count entries even when their types are unrestricted.
        schema = {
            "sources": OutputField(type="array", minItems=1),
            "errors": OutputField(type="array", maxItems=0),
        }
        validate_output({"sources": [None], "errors": []}, schema)
        with pytest.raises(ValidationError, match="sources.*minItems 1.*got 0"):
            validate_output({"sources": [], "errors": []}, schema)
        with pytest.raises(ValidationError, match="errors.*maxItems 0.*got 2"):
            validate_output({"sources": [1], "errors": ["a", "b"]}, schema)

    def test_exact_zero_items(self) -> None:
        # Equal zero bounds require an empty array, not an unbounded one.
        schema = {"errors": OutputField(type="array", minItems=0, maxItems=0)}
        validate_output({"errors": []}, schema)
        with pytest.raises(ValidationError, match="errors.*maxItems 0.*got 1"):
            validate_output({"errors": ["unexpected"]}, schema)

    def test_minimum_passes(self) -> None:
        """A number meeting minimum must pass."""
        schema = {"value": OutputField(type="number", minimum=0)}
        validate_output({"value": 0}, schema)

    def test_minimum_rejects_below(self) -> None:
        """A number below minimum must raise a precise error."""
        schema = {"value": OutputField(type="number", minimum=0)}
        with pytest.raises(
            ValidationError,
            match="Output field 'value' is below minimum 0",
        ):
            validate_output({"value": -1}, schema)

    def test_maximum_passes(self) -> None:
        """A number meeting maximum must pass."""
        schema = {"value": OutputField(type="number", maximum=10)}
        validate_output({"value": 10}, schema)

    def test_maximum_rejects_above(self) -> None:
        """A number above maximum must raise a precise error."""
        schema = {"value": OutputField(type="number", maximum=10)}
        with pytest.raises(
            ValidationError,
            match="Output field 'value' is above maximum 10",
        ):
            validate_output({"value": 11}, schema)

    def test_optional_field_absent_is_allowed(self) -> None:
        """An optional object property omitted from content must not raise."""
        schema = {
            "value": OutputField(type="string"),
            "extra": OutputField(type="string", required=False),
        }
        validate_output({"value": "present"}, schema)

    def test_optional_field_present_is_validated(self) -> None:
        """An optional object property present must still pass validation."""
        schema = {
            "value": OutputField(type="string"),
            "extra": OutputField(type="string", required=False, maxLength=3),
        }
        validate_output({"value": "present", "extra": "ok"}, schema)

    def test_optional_field_present_violates_constraints(self) -> None:
        """An optional object property present with a bad value must raise."""
        schema = {
            "value": OutputField(type="string"),
            "extra": OutputField(type="string", required=False, maxLength=3),
        }
        with pytest.raises(ValidationError, match="longer than maxLength 3"):
            validate_output({"value": "present", "extra": "too long"}, schema)

    def test_constraints_inside_array_object_items(self) -> None:
        """Constraints inside array<object> items must be enforced recursively."""
        schema = {
            "items": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={
                        "tag": OutputField(type="string", pattern=r"^[ab]$"),
                        "score": OutputField(type="number", minimum=0, maximum=1),
                    },
                ),
            )
        }
        validate_output(
            {"items": [{"tag": "a", "score": 0.5}, {"tag": "b", "score": 1.0}]},
            schema,
        )

    def test_constraints_inside_array_object_items_rejected(self) -> None:
        """A nested item constraint violation inside array<object> must raise."""
        schema = {
            "items": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={
                        "tag": OutputField(type="string", pattern=r"^[ab]$"),
                        "score": OutputField(type="number", minimum=0, maximum=1),
                    },
                ),
            )
        }
        with pytest.raises(ValidationError, match="does not match pattern"):
            validate_output(
                {"items": [{"tag": "c", "score": 0.5}]},
                schema,
            )

    def test_pattern_timeout_raises_instead_of_hanging(self) -> None:
        """A pathological regex must raise a ValidationError naming the field and
        the configured time limit, and must complete well under the test deadline."""
        schema = {"value": OutputField(type="string", pattern=r"^(a|aa)+$")}
        content = {"value": "a" * 60 + "b"}

        start = time.monotonic()
        with pytest.raises(
            ValidationError,
            match="Output field 'value' pattern match exceeded the 1.0s time limit",
        ):
            validate_output(content, schema)
        elapsed = time.monotonic() - start

        assert elapsed < 5.0

    def test_length_checked_before_pattern(self) -> None:
        """When a string violates both maxLength and pattern, the cheaper length
        check must run first and name the length violation."""
        schema = {"value": OutputField(type="string", pattern=r"^[a-z]+$", maxLength=3)}
        content = {"value": "xyz!"}

        with pytest.raises(ValidationError, match="longer than maxLength 3"):
            validate_output(content, schema)

    def test_array_item_constraint_failure_names_index(self) -> None:
        """A constraint failure on the third array element must name the index in
        the error message, matching the existing array type-error convention."""
        schema = {
            "values": OutputField(
                type="array",
                items=OutputField(type="string", pattern=r"^[ab]$"),
            )
        }
        content = {"values": ["a", "b", "c"]}

        with pytest.raises(
            ValidationError,
            match=r"array item 2 in 'values'.*does not match pattern",
        ):
            validate_output(content, schema)

    def test_undeclared_keys_default_silent(self, caplog: pytest.LogCaptureFixture) -> None:
        """By default undeclared-key warnings are silent (engine step callers
        such as script and set steps must not emit warning noise)."""
        schema = {"declared": OutputField(type="string")}
        content = {"declared": "x", "declred": "typo"}

        with caplog.at_level("WARNING"):
            validate_output(content, schema)

        assert "undeclared fields" not in caplog.text

    def test_undeclared_keys_warn_when_enabled(self, caplog: pytest.LogCaptureFixture) -> None:
        """Extra keys not present in the schema must log a warning naming the
        suspect keys so typos in optional output fields are visible."""
        schema = {"declared": OutputField(type="string")}
        content = {"declared": "x", "declred": "typo"}

        with caplog.at_level("WARNING"):
            validate_output(content, schema, warn_undeclared_keys=True)

        assert "declred" in caplog.text
        assert "undeclared fields not present in the output schema" in caplog.text

    def test_undeclared_keys_nested_object_warns_when_enabled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An undeclared key inside a nested object's ``properties`` warns too,
        proving the flag threads through recursive validation."""
        schema = {
            "person": OutputField(
                type="object",
                properties={"name": OutputField(type="string")},
            )
        }
        content = {"person": {"name": "Alice", "age": 30}}

        with caplog.at_level("WARNING"):
            validate_output(content, schema, warn_undeclared_keys=True)

        assert "age" in caplog.text
        assert "undeclared fields not present in the output schema" in caplog.text

    def test_undeclared_keys_array_item_object_warns_when_enabled(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """An undeclared key inside an object nested in an array item warns too,
        proving the flag threads through array-item recursion."""
        schema = {
            "rows": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    properties={"name": OutputField(type="string")},
                ),
            )
        }
        content = {"rows": [{"name": "Alice", "agge": 30}]}

        with caplog.at_level("WARNING"):
            validate_output(content, schema, warn_undeclared_keys=True)

        assert "agge" in caplog.text
        assert "undeclared fields not present in the output schema" in caplog.text

    def test_declared_keys_do_not_warn(self, caplog: pytest.LogCaptureFixture) -> None:
        """Content whose keys exactly match the schema must not emit a warning."""
        schema = {"declared": OutputField(type="string")}
        content = {"declared": "x"}

        with caplog.at_level("WARNING"):
            validate_output(content, schema, warn_undeclared_keys=True)

        assert "undeclared fields" not in caplog.text

    def test_enum_number_still_rejects_boolean_and_accepts_float(self) -> None:
        """A number enum [1] must reject True via the type check and accept 1.0 via
        plain equality, preserving the pre-existing pinned semantics."""
        schema = {"value": OutputField(type="number", enum=[1])}

        with pytest.raises(ValidationError, match="has wrong type"):
            validate_output({"value": True}, schema)

        # Should not raise
        validate_output({"value": 1.0}, schema)


class TestValidateOutputNullableArrayItems:
    """Regression tests for nullable array items in validate_output."""

    def test_nullable_array_item_null_passes(self) -> None:
        """A nullable string array item must accept None."""
        schema = {
            "values": OutputField(
                type="array",
                items=OutputField(type="string", nullable=True),
            )
        }
        validate_output({"values": [None]}, schema)

    def test_nullable_array_item_mixed_passes(self) -> None:
        """A nullable array must accept both null and non-null values."""
        schema = {
            "values": OutputField(
                type="array",
                items=OutputField(type="string", nullable=True),
            )
        }
        validate_output({"values": [None, "a", None, "b"]}, schema)

    def test_nullable_array_item_false_rejects_null(self) -> None:
        """A non-nullable array item must still reject None with the index-aware message."""
        schema = {
            "values": OutputField(
                type="array",
                items=OutputField(type="string", nullable=False),
            )
        }
        with pytest.raises(
            ValidationError,
            match="Array item 0 in 'values' has wrong type: expected string, got NoneType",
        ):
            validate_output({"values": [None]}, schema)

    def test_nullable_array_item_object_passes(self) -> None:
        """A nullable object array item must accept None."""
        schema = {
            "items": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    nullable=True,
                    properties={"name": OutputField(type="string")},
                ),
            )
        }
        validate_output({"items": [None, {"name": "x"}, None]}, schema)

    def test_nullable_array_item_nested_object(self) -> None:
        """Nullable array items inside a nested object must accept None."""
        schema = {
            "data": OutputField(
                type="object",
                properties={
                    "tags": OutputField(
                        type="array",
                        items=OutputField(type="string", nullable=True),
                    )
                },
            )
        }
        validate_output({"data": {"tags": [None, "ok", None]}}, schema)

    def test_nullable_array_item_constraints_still_enforced(self) -> None:
        """Non-null nullable array items must still validate constraints."""
        schema = {
            "codes": OutputField(
                type="array",
                items=OutputField(type="string", nullable=True, pattern=r"^[ab]$"),
            )
        }
        with pytest.raises(ValidationError, match="does not match pattern"):
            validate_output({"codes": [None, "c", None]}, schema)

    def test_nullable_array_item_required_property_inside_object(self) -> None:
        """A non-null object array item must still enforce required properties."""
        schema = {
            "items": OutputField(
                type="array",
                items=OutputField(
                    type="object",
                    nullable=True,
                    properties={"name": OutputField(type="string")},
                ),
            )
        }
        with pytest.raises(ValidationError, match="Missing required output field: name"):
            validate_output({"items": [{"name": "ok"}, {}]}, schema)

    def test_nullable_array_item_deeply_nested_array(self) -> None:
        """Nullable array items at depth must accept None."""
        schema = {
            "matrix": OutputField(
                type="array",
                items=OutputField(
                    type="array",
                    items=OutputField(type="number", nullable=True),
                ),
            )
        }
        validate_output({"matrix": [[1, None, 3], [None, 2]]}, schema)


class TestValidationErrorValueDescription:
    """The error names the offending value, without echoing secrets.

    `validate_output` also validates `set` and `script` step output, which may
    carry credentials, so containers are described by shape rather than dumped.
    """

    def test_scalar_mismatch_shows_the_value(self) -> None:
        schema = {"count": OutputField(type="number")}

        with pytest.raises(ValidationError, match="received: 'many'"):
            validate_output({"count": "many"}, schema)

    def test_object_is_described_by_keys_not_contents(self) -> None:
        schema = {"decision": OutputField(type="string")}
        secret = {"decision": {"decision": "APPROVE", "api_key": "sk-live-SECRET"}}

        with pytest.raises(ValidationError) as exc_info:
            validate_output(secret, schema)

        message = str(exc_info.value)
        assert "object with keys" in message
        assert "api_key" in message
        assert "sk-live-SECRET" not in message

    def test_array_is_described_by_length(self) -> None:
        schema = {"decision": OutputField(type="string")}

        with pytest.raises(ValidationError, match=r"array of 3 item\(s\)"):
            validate_output({"decision": ["a", "b", "c"]}, schema)

    def test_long_scalar_is_truncated(self) -> None:
        schema = {"count": OutputField(type="number")}

        with pytest.raises(ValidationError) as exc_info:
            validate_output({"count": "x" * 500}, schema)

        assert "..." in str(exc_info.value)

    def test_array_item_mismatch_also_describes_the_value(self) -> None:
        schema = {"tags": OutputField(type="array", items=OutputField(type="string"))}

        with pytest.raises(ValidationError, match="received: 42"):
            validate_output({"tags": ["ok", 42]}, schema)
