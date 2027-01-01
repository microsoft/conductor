"""Tests for conservative unwrapping of wrapper-shaped scalar output."""

from __future__ import annotations

import pytest

from conductor.config.schema import OutputField
from conductor.exceptions import ValidationError
from conductor.executor.output import validate_output
from conductor.providers._output_shape import normalize_agent_output, unwrap_scalar_wrappers


class TestNormalizeAgentOutput:
    """Non-object responses must become a recoverable ValidationError.

    Without this guard `validate_output` does `field_name not in content` on a
    scalar and raises TypeError, which no provider recovery loop catches.
    """

    def test_bare_scalar_raises_validation_error(self) -> None:
        schema = {"decision": OutputField(type="string")}

        with pytest.raises(ValidationError, match="not an object"):
            normalize_agent_output(42, schema)

    def test_list_raises_validation_error(self) -> None:
        schema = {"decision": OutputField(type="string")}

        with pytest.raises(ValidationError, match="not an object"):
            normalize_agent_output(["decision", 1], schema)

    def test_none_raises_validation_error(self) -> None:
        schema = {"decision": OutputField(type="string")}

        with pytest.raises(ValidationError, match="not an object"):
            normalize_agent_output(None, schema)

    def test_error_names_the_expected_fields(self) -> None:
        schema = {"decision": OutputField(type="string")}

        with pytest.raises(ValidationError) as exc_info:
            normalize_agent_output(42, schema)

        assert "decision" in (exc_info.value.suggestion or "")

    def test_object_passes_through_with_unwrap_applied(self) -> None:
        schema = {"decision": OutputField(type="string")}

        result = normalize_agent_output({"decision": {"decision": "APPROVE"}}, schema)

        assert result == {"decision": "APPROVE"}


class TestUnwrapMatches:
    """Cases where the unwrap should fire."""

    def test_key_matching_field_name(self) -> None:
        """The reported case: a wrapper echoing the field name, with extra keys."""
        schema = {"decision": OutputField(type="string")}
        content = {"decision": {"decision": "APPROVE", "reasoning": "looks good"}}

        assert unwrap_scalar_wrappers(content, schema) == {"decision": "APPROVE"}

    def test_generic_value_key(self) -> None:
        schema = {"decision": OutputField(type="string")}
        content = {"decision": {"value": "APPROVE"}}

        assert unwrap_scalar_wrappers(content, schema) == {"decision": "APPROVE"}

    def test_unwrap_warning_omits_model_supplied_keys_and_values(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        content = {"answer": {"value": "private\nvalue", "private-key": "metadata"}}
        result = unwrap_scalar_wrappers(content, {"answer": OutputField(type="string")})
        assert result == {"answer": "private\nvalue"}
        assert "answer" in caplog.text
        assert "private" not in caplog.text

    def test_generic_result_key(self) -> None:
        schema = {"answer": OutputField(type="string")}
        content = {"answer": {"result": "42"}}

        assert unwrap_scalar_wrappers(content, schema) == {"answer": "42"}

    def test_number_field(self) -> None:
        schema = {"score": OutputField(type="number")}
        content = {"score": {"score": 0.87}}

        assert unwrap_scalar_wrappers(content, schema) == {"score": 0.87}

    def test_boolean_field(self) -> None:
        schema = {"approved": OutputField(type="boolean")}
        content = {"approved": {"value": False}}

        assert unwrap_scalar_wrappers(content, schema) == {"approved": False}

    def test_field_name_wins_over_generic_key(self) -> None:
        """Field-name match is tried before the generic ``value`` key."""
        schema = {"decision": OutputField(type="string")}
        content = {"decision": {"decision": "APPROVE", "value": "REJECT"}}

        # Two candidates of the expected type is ambiguous — leave it alone.
        assert unwrap_scalar_wrappers(content, schema) is content

    def test_only_the_wrapped_field_is_touched(self) -> None:
        schema = {
            "decision": OutputField(type="string"),
            "summary": OutputField(type="string"),
        }
        content = {"decision": {"decision": "APPROVE"}, "summary": "all good"}

        assert unwrap_scalar_wrappers(content, schema) == {
            "decision": "APPROVE",
            "summary": "all good",
        }

    def test_field_literally_named_value(self) -> None:
        """The field name and a generic key can collide.

        `value` and `result` are idiomatic field names here — `parse_json_output`
        wraps every non-object response as `{"result": ...}` — so the candidate
        slots must be deduped or such a field is rejected as ambiguous against
        itself and never unwrapped.
        """
        schema = {"value": OutputField(type="string")}
        content = {"value": {"value": "APPROVE"}}

        assert unwrap_scalar_wrappers(content, schema) == {"value": "APPROVE"}

    def test_field_literally_named_result(self) -> None:
        schema = {"result": OutputField(type="string")}
        content = {"result": {"result": "APPROVE"}}

        assert unwrap_scalar_wrappers(content, schema) == {"result": "APPROVE"}

    @pytest.mark.parametrize(
        ("field_type", "inner"),
        [
            ("string", "APPROVE"),
            ("number", 0),
            ("number", 0.0),
            ("number", 42),
            ("boolean", False),
            ("boolean", True),
        ],
    )
    def test_unwrapped_result_passes_validation(self, field_type: str, inner: object) -> None:
        """The unwrap must never produce a value validation would then reject.

        Covers every unwrappable type, including the falsy values the sentinel
        exists for and the bool-is-not-a-number rule.
        """
        schema = {"f": OutputField(type=field_type)}  # type: ignore[arg-type]
        content = {"f": {"f": inner, "note": "sibling"}}

        validate_output(unwrap_scalar_wrappers(content, schema), schema)


class TestUnwrapDeclines:
    """Cases where the unwrap must NOT fire, leaving the re-prompt path to run."""

    def test_object_field_is_left_alone(self) -> None:
        """A dict arriving for an ``object`` field is plausibly correct."""
        schema = {"details": OutputField(type="object")}
        content = {"details": {"a": "b"}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_array_field_is_left_alone(self) -> None:
        schema = {"items": OutputField(type="array")}
        content = {"items": {"items": ["a"]}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_ambiguous_multiple_keys_without_match(self) -> None:
        """Two candidates, neither the field name nor a generic key."""
        schema = {"decision": OutputField(type="string")}
        content = {"decision": {"first": "APPROVE", "second": "REJECT"}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_candidate_of_wrong_type(self) -> None:
        """A matching key whose value is itself the wrong type is not used."""
        schema = {"decision": OutputField(type="string")}
        content = {"decision": {"decision": {"nested": "deep"}}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_nested_wrapper_is_not_recursively_unwrapped(self) -> None:
        schema = {"score": OutputField(type="number")}
        content = {"score": {"score": {"value": 1}}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_boolean_not_accepted_for_number(self) -> None:
        """bool is an int subclass in Python; it must not satisfy ``number``."""
        schema = {"score": OutputField(type="number")}
        content = {"score": {"value": True}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_empty_wrapper(self) -> None:
        schema = {"decision": OutputField(type="string")}
        content: dict[str, object] = {"decision": {}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_error_signal_is_not_laundered_into_an_answer(self) -> None:
        """An agent's failure signal must not become the workflow's answer."""
        schema = {"answer": OutputField(type="string")}
        content = {"answer": {"error": "I could not complete the task"}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_sole_key_with_unrelated_name_is_not_unwrapped(self) -> None:
        """A lone key of any name is too weak a signal to act on."""
        schema = {"answer": OutputField(type="string")}
        content = {"answer": {"text": "hello"}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_negated_key_name_does_not_flip_meaning(self) -> None:
        """`{"approved": {"not_approved": false}}` must not become approved=False."""
        schema = {"approved": OutputField(type="boolean")}
        content = {"approved": {"not_approved": False}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_two_generic_keys_are_ambiguous(self) -> None:
        schema = {"summary": OutputField(type="string")}
        content = {"summary": {"value": "N/A", "result": "the real summary"}}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_correct_scalar_is_untouched(self) -> None:
        schema = {"decision": OutputField(type="string")}
        content = {"decision": "APPROVE"}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_missing_field_is_untouched(self) -> None:
        schema = {"decision": OutputField(type="string")}
        content = {"other": "value"}

        assert unwrap_scalar_wrappers(content, schema) is content

    def test_does_not_mutate_input(self) -> None:
        schema = {"decision": OutputField(type="string")}
        content = {"decision": {"decision": "APPROVE"}}

        unwrap_scalar_wrappers(content, schema)

        assert content == {"decision": {"decision": "APPROVE"}}
