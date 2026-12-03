"""Schema coverage for ``type: decision`` steps (issue #682)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from conductor.config.loader import load_config_string
from conductor.config.schema import (
    DECISION_RESERVED_OUTPUT_KEYS,
    DecisionBooleanQuestion,
    DecisionChoiceQuestion,
    DecisionScoreQuestion,
    DecisionStepDef,
    WorkflowConfig,
)
from conductor.exceptions import ConfigurationError


def _step(**overrides: Any) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "name": "triage",
        "type": "decision",
        "context": "{{ workflow.input.ticket }}",
        "questions": {"urgent": {"kind": "boolean", "instructions": "Is it urgent?"}},
    }
    payload.update(overrides)
    return payload


def _question(**overrides: Any) -> dict[str, Any]:
    return _step(questions={"q": overrides})


def _level(label: str) -> dict[str, str]:
    return {"label": label, "description": f"{label} level"}


TWO_OPTIONS = {"a": "A", "b": "B"}
BOOLEAN: dict[str, Any] = {"kind": "boolean", "instructions": "x"}
CHOICE: dict[str, Any] = {"kind": "choice", "instructions": "x", "options": TWO_OPTIONS}
SCORE: dict[str, Any] = {"kind": "score", "instructions": "x", "levels": [_level("L"), _level("H")]}


class TestQuestionVariants:
    def test_boolean_with_optional_descriptions(self) -> None:
        step = DecisionStepDef.model_validate(
            _question(
                kind="boolean",
                instructions="Is it a bug?",
                when_true="Broken behavior",
                when_false="A request",
            )
        )
        question = step.questions["q"]
        assert isinstance(question, DecisionBooleanQuestion)
        assert question.when_true == "Broken behavior"
        assert question.when_false == "A request"

    def test_choice_preserves_option_order(self) -> None:
        step = DecisionStepDef.model_validate(
            _question(
                kind="choice",
                instructions="Which team?",
                options={"web": "Frontend", "api": "Backend", "infra/ops": "Platform"},
            )
        )
        question = step.questions["q"]
        assert isinstance(question, DecisionChoiceQuestion)
        assert list(question.options) == ["web", "api", "infra/ops"]

    def test_score_preserves_level_order(self) -> None:
        levels = [
            {"label": "Low", "description": "Cosmetic"},
            {"label": "Medium", "description": "Degraded"},
            {"label": "High", "description": "Outage"},
        ]
        step = DecisionStepDef.model_validate(
            _question(kind="score", instructions="Severity?", levels=levels)
        )
        question = step.questions["q"]
        assert isinstance(question, DecisionScoreQuestion)
        assert [level.label for level in question.levels] == ["Low", "Medium", "High"]

    def test_kind_is_required(self) -> None:
        with pytest.raises(PydanticValidationError):
            DecisionStepDef.model_validate(_question(instructions="No kind"))

    @pytest.mark.parametrize(
        ("question", "field"),
        [
            ({**BOOLEAN, "options": TWO_OPTIONS}, "options"),
            ({**CHOICE, "when_true": "y"}, "when_true"),
            ({**SCORE, "options": TWO_OPTIONS}, "options"),
            ({**BOOLEAN, "levels": []}, "levels"),
        ],
        ids=["boolean-options", "choice-when_true", "score-options", "boolean-levels"],
    )
    def test_incompatible_fields_rejected(self, question: dict[str, Any], field: str) -> None:
        with pytest.raises(PydanticValidationError) as exc_info:
            DecisionStepDef.model_validate(_step(questions={"q": question}))
        assert any(
            error["loc"][-1] == field and error["type"] == "extra_forbidden"
            for error in exc_info.value.errors()
        )

    @pytest.mark.parametrize(
        ("question", "match"),
        [
            ({**BOOLEAN, "instructions": "  "}, "instructions"),
            ({**CHOICE, "options": {"a": "A"}}, "at least two"),
            ({**CHOICE, "options": {"a b": "A", "c": "C"}}, "option value"),
            ({**CHOICE, "options": {"a": "", "c": "C"}}, "description"),
            ({**SCORE, "levels": [_level("L")]}, "at least two"),
            ({**SCORE, "levels": [_level("L"), _level("L")]}, "duplicated"),
            ({**SCORE, "levels": [_level("{{ x }}"), _level("H")]}, "never rendered"),
        ],
        ids=[
            "blank-instructions",
            "one-option",
            "bad-option-value",
            "blank-option",
            "one-level",
            "duplicate-level",
            "templated-label",
        ],
    )
    def test_question_invariants(self, question: dict[str, Any], match: str) -> None:
        with pytest.raises(PydanticValidationError, match=match):
            DecisionStepDef.model_validate(_step(questions={"q": question}))


class TestStepFields:
    def test_defaults(self) -> None:
        step = DecisionStepDef.model_validate(_step())
        assert step.timeout_ms == 5000
        assert step.model is None
        assert step.routes == []

    @pytest.mark.parametrize("value", [250, 5000, 30000])
    def test_timeout_bounds_inclusive(self, value: int) -> None:
        assert DecisionStepDef.model_validate(_step(timeout_ms=value)).timeout_ms == value

    @pytest.mark.parametrize("value", [249, 30001, 0, -1, 1000.0, "1000", True])
    def test_timeout_strict_integer_range(self, value: Any) -> None:
        with pytest.raises(PydanticValidationError, match="timeout_ms"):
            DecisionStepDef.model_validate(_step(timeout_ms=value))

    @pytest.mark.parametrize("name", sorted(DECISION_RESERVED_OUTPUT_KEYS))
    def test_reserved_question_names(self, name: str) -> None:
        with pytest.raises(PydanticValidationError, match="reserved"):
            DecisionStepDef.model_validate(
                _step(questions={name: {"kind": "boolean", "instructions": "x"}})
            )

    @pytest.mark.parametrize("name", ["1st", "has-dash", "has space", "x" * 65])
    def test_question_name_must_be_identifier(self, name: str) -> None:
        with pytest.raises(PydanticValidationError, match="identifier"):
            DecisionStepDef.model_validate(
                _step(questions={name: {"kind": "boolean", "instructions": "x"}})
            )

    def test_questions_required_and_non_empty(self) -> None:
        payload = _step()
        del payload["questions"]
        with pytest.raises(PydanticValidationError):
            DecisionStepDef.model_validate(payload)
        with pytest.raises(PydanticValidationError, match="at least one question"):
            DecisionStepDef.model_validate(_step(questions={}))

    def test_context_required(self) -> None:
        payload = _step()
        del payload["context"]
        with pytest.raises(PydanticValidationError):
            DecisionStepDef.model_validate(payload)

    @pytest.mark.parametrize(
        "context",
        ["Plain text", {"id": 1, "tags": ["a"]}, [{"id": 1}, {"id": 2}], {}],
        ids=["text", "object", "array-of-objects", "empty-object"],
    )
    def test_valid_context_shapes(self, context: Any) -> None:
        assert DecisionStepDef.model_validate(_step(context=context)).context == context

    @pytest.mark.parametrize(
        "context",
        ["", "   ", [], [1, 2], [{"id": 1}, "x"], 42, None],
        ids=["empty", "blank", "empty-array", "scalars", "mixed", "number", "null"],
    )
    def test_invalid_context_shapes(self, context: Any) -> None:
        with pytest.raises(PydanticValidationError, match="context"):
            DecisionStepDef.model_validate(_step(context=context))

    @pytest.mark.parametrize(
        "field", ["prompt", "provider", "tools", "output", "execution", "system_prompt"]
    )
    def test_agent_only_fields_forbidden(self, field: str) -> None:
        with pytest.raises(PydanticValidationError) as exc_info:
            DecisionStepDef.model_validate(_step(**{field: "x"}))
        assert any(error["type"] == "extra_forbidden" for error in exc_info.value.errors())

    def test_blank_model_rejected(self) -> None:
        with pytest.raises(PydanticValidationError, match="model"):
            DecisionStepDef.model_validate(_step(model=" "))


class TestYamlLoading:
    def test_duplicate_question_names_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="duplicate key"):
            load_config_string(
                """
workflow:
  name: d
  entry_point: triage
agents:
  - name: triage
    type: decision
    context: text
    questions:
      urgent: {kind: boolean, instructions: "A?"}
      urgent: {kind: boolean, instructions: "B?"}
"""
            )

    def test_duplicate_option_values_rejected(self) -> None:
        with pytest.raises(ConfigurationError, match="duplicate key"):
            load_config_string(
                """
workflow:
  name: d
  entry_point: triage
agents:
  - name: triage
    type: decision
    context: text
    questions:
      team:
        kind: choice
        instructions: Which team?
        options:
          web: Frontend
          web: Also frontend
"""
            )


class TestRevalidation:
    def _config(self, step: Any) -> None:
        WorkflowConfig.model_validate(
            {"workflow": {"name": "t", "entry_point": "triage"}, "agents": [step]}
        )

    def test_valid_copy_accepted(self) -> None:
        step = DecisionStepDef.model_validate(_step())
        self._config(step.model_copy(update={"timeout_ms": 1000}))

    @pytest.mark.parametrize(
        ("update", "match"),
        [
            ({"timeout_ms": 40_000}, "timeout_ms"),
            ({"timeout_ms": True}, "timeout_ms"),
            ({"context": ""}, "context"),
            ({"model": ""}, "model"),
        ],
    )
    def test_invalid_copy_rejected(self, update: dict[str, Any], match: str) -> None:
        step = DecisionStepDef.model_validate(_step())
        with pytest.raises(PydanticValidationError, match=match):
            self._config(step.model_copy(update=update))

    def test_reserved_name_in_copied_questions_rejected(self) -> None:
        step = DecisionStepDef.model_validate(_step())
        questions = {"ok": step.questions["urgent"]}
        with pytest.raises(PydanticValidationError, match="reserved"):
            self._config(step.model_copy(update={"questions": questions}))

    def test_mutated_nested_question_rejected(self) -> None:
        step = DecisionStepDef.model_validate(
            _question(kind="choice", instructions="x", options={"a": "A", "b": "B"})
        )
        bad = step.questions["q"].model_copy(update={"options": {"a": "A"}})
        with pytest.raises(PydanticValidationError, match="at least two"):
            self._config(step.model_copy(update={"questions": {"q": bad}}))

    @pytest.mark.parametrize(
        "question",
        [
            {"kind": "boolean", "instructions": "x"},
            {"kind": "choice", "instructions": "x", "options": {"a": "A", "b": "B"}},
            {
                "kind": "score",
                "instructions": "x",
                "levels": [
                    {"label": "low", "description": "L"},
                    {"label": "high", "description": "H"},
                ],
            },
        ],
    )
    def test_copied_question_discriminator_rejected(self, question: dict[str, Any]) -> None:
        step = DecisionStepDef.model_validate(_question(**question))
        bad = step.questions["q"].model_copy(
            update={"kind": "choice" if question["kind"] == "boolean" else "boolean"}
        )
        with pytest.raises(PydanticValidationError, match="kind must be"):
            self._config(step.model_copy(update={"questions": {"q": bad}}))
