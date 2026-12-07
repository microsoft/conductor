"""Schema and static validation of ``human_gate`` / ``questions`` timeouts (#700)."""

from __future__ import annotations

from typing import Any

import pytest
from pydantic import ValidationError as PydanticValidationError

from conductor.config.schema import (
    HumanGateStepDef,
    QuestionsStepDef,
    QuestionsTimeout,
    WorkflowConfig,
    resolve_gate_timeout_seconds,
)
from conductor.config.validator import validate_workflow_config
from conductor.exceptions import ConfigurationError


def _errors_and_warnings(config: WorkflowConfig) -> tuple[list[str], list[str]]:
    try:
        return [], validate_workflow_config(config)
    except ConfigurationError as exc:
        return str(exc).splitlines(), []


def _gate(**timeout: Any) -> dict[str, Any]:
    return {
        "name": "review",
        "type": "human_gate",
        "prompt": "Approve?",
        "options": [
            {"label": "Approve", "value": "approve", "route": "$end"},
            {
                "label": "Request changes",
                "value": "changes",
                "route": "$end",
                "prompt_for": "feedback",
            },
        ],
        "timeout": timeout,
    }


def _questions(questions: list[dict[str, Any]], **timeout: Any) -> dict[str, Any]:
    return {
        "name": "ask",
        "type": "questions",
        "questions": questions,
        "timeout": timeout,
        "routes": [{"to": "$end"}],
    }


def _workflow(*agents: dict[str, Any], inputs: dict[str, Any] | None = None) -> WorkflowConfig:
    return WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "wf",
                "entry_point": agents[0]["name"],
                "input": inputs or {},
            },
            "agents": list(agents),
        }
    )


class TestDurationParsing:
    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            ("30s", 30.0),
            ("1.5m", 90.0),
            ("2h", 7200.0),
            ("500ms", 0.5),
            (45, 45.0),
            (2.5, 2.5),
            ("", None),
            ("   ", None),
            (0, None),
            ("0s", None),
            (None, None),
        ],
    )
    def test_accepts_durations_and_disabling_values(self, value: Any, expected: Any) -> None:
        assert resolve_gate_timeout_seconds(value) == expected

    @pytest.mark.parametrize("value", ["soon", "-5s", -1, float("inf"), float("nan"), True])
    def test_rejects_invalid_values(self, value: Any) -> None:
        with pytest.raises(ValueError):
            resolve_gate_timeout_seconds(value)


class TestHumanGateSchema:
    def test_valid_timeout_with_required_fallback_text(self) -> None:
        step = HumanGateStepDef.model_validate(
            _gate(after="5m", choose="changes", additional_input={"feedback": "No reply."})
        )
        assert step.timeout is not None
        assert step.timeout.choose == "changes"

    def test_templated_after_is_deferred(self) -> None:
        step = HumanGateStepDef.model_validate(
            _gate(after="{{ workflow.input.t }}", choose="approve")
        )
        assert step.timeout is not None and step.timeout.after == "{{ workflow.input.t }}"

    def test_unknown_fallback_option_rejected(self) -> None:
        with pytest.raises(PydanticValidationError, match="does not match any option"):
            HumanGateStepDef.model_validate(_gate(after="5m", choose="merge"))

    def test_fallback_option_with_prompt_for_requires_text(self) -> None:
        with pytest.raises(PydanticValidationError, match="additional_input"):
            HumanGateStepDef.model_validate(_gate(after="5m", choose="changes"))

    def test_text_for_wrong_field_rejected(self) -> None:
        with pytest.raises(PydanticValidationError, match="feedback"):
            HumanGateStepDef.model_validate(
                _gate(after="5m", choose="changes", additional_input={"notes": "x"})
            )

    def test_text_for_option_without_prompt_for_rejected(self) -> None:
        with pytest.raises(PydanticValidationError, match="prompt_for"):
            HumanGateStepDef.model_validate(
                _gate(after="5m", choose="approve", additional_input={"feedback": "x"})
            )

    @pytest.mark.parametrize("after", ["later", "-1m", -3])
    def test_invalid_literal_after_rejected(self, after: Any) -> None:
        with pytest.raises(PydanticValidationError, match="after"):
            HumanGateStepDef.model_validate(_gate(after=after, choose="approve"))

    def test_unknown_timeout_field_rejected(self) -> None:
        with pytest.raises(PydanticValidationError, match="snooze"):
            HumanGateStepDef.model_validate(_gate(after="5m", choose="approve", snooze="1m"))

    def test_disabled_literal_after_is_allowed(self) -> None:
        step = HumanGateStepDef.model_validate(_gate(after="", choose="approve"))
        assert step.timeout is not None


class TestQuestionsSchema:
    @pytest.mark.parametrize("nested_step", [False, True])
    def test_copied_unknown_choice_rejected_on_nested_revalidation(self, nested_step: bool) -> None:
        timeout = QuestionsTimeout(after="1m", choose="recommended").model_copy(
            update={"choose": "first"}
        )
        step = QuestionsStepDef.model_validate(
            _questions([{"text": "Q?", "default": "a"}], after="1m", choose="recommended")
        )
        agent = (
            step.model_copy(update={"timeout": timeout})
            if nested_step
            else {**step.model_dump(), "timeout": timeout}
        )

        with pytest.raises(PydanticValidationError, match="choose"):
            WorkflowConfig.model_validate(
                {"workflow": {"name": "wf", "entry_point": "ask"}, "agents": [agent]}
            )

    def test_valid_choices(self) -> None:
        for choose in ("recommended", "skip_all"):
            step = QuestionsStepDef.model_validate(
                _questions([{"text": "Q?", "default": "a"}], after="1m", choose=choose)
            )
            assert step.timeout is not None and step.timeout.choose == choose

    def test_unknown_choice_rejected(self) -> None:
        with pytest.raises(PydanticValidationError, match="choose"):
            QuestionsStepDef.model_validate(
                _questions([{"text": "Q?"}], after="1m", choose="first")
            )

    def test_additional_input_not_accepted(self) -> None:
        with pytest.raises(PydanticValidationError, match="additional_input"):
            QuestionsStepDef.model_validate(
                _questions(
                    [{"text": "Q?"}], after="1m", choose="skip_all", additional_input={"a": "b"}
                )
            )


class TestUnrelatedStepTypes:
    @pytest.mark.parametrize(
        "step",
        [
            {"name": "w", "type": "wait", "duration": "1s"},
            {"name": "s", "type": "set", "value": "x"},
            {"name": "a", "prompt": "hi"},
        ],
    )
    def test_gate_timeout_rejected_elsewhere(self, step: dict[str, Any]) -> None:
        with pytest.raises(PydanticValidationError):
            _workflow({**step, "timeout": {"after": "5m", "choose": "x"}})

    def test_script_numeric_timeout_unchanged(self) -> None:
        config = _workflow({"name": "s", "type": "script", "command": "true", "timeout": 5})
        assert config.agents[0].timeout == 5  # type: ignore[union-attr]


class TestStaticValidation:
    def test_recommended_requires_defaults_on_inline_questions(self) -> None:
        config = _workflow(
            _questions(
                [{"id": "a", "text": "A?", "default": "x"}, {"id": "b", "text": "B?"}],
                after="1m",
                choose="recommended",
            )
        )
        errors, _ = _errors_and_warnings(config)
        assert any("'b'" in e and "default" in e for e in errors)

    def test_misleading_label_does_not_count_as_a_default(self) -> None:
        config = _workflow(
            _questions(
                [{"id": "a", "text": "A?", "choices": ["x (Recommended)", "y"]}],
                after="1m",
                choose="recommended",
            )
        )
        errors, _ = _errors_and_warnings(config)
        assert any("default" in e for e in errors)

    def test_skip_all_rejects_required_questions_without_default(self) -> None:
        config = _workflow(
            _questions([{"id": "a", "text": "A?", "required": True}], after="1m", choose="skip_all")
        )
        errors, _ = _errors_and_warnings(config)
        assert any("'a'" in e and "skip_all" in e for e in errors)

    def test_templated_policy_only_warns(self) -> None:
        config = _workflow(
            _questions(
                [{"id": "a", "text": "A?"}],
                after="{{ workflow.input.t }}",
                choose="recommended",
            ),
            inputs={"t": {"type": "string", "default": ""}},
        )
        errors, warnings = _errors_and_warnings(config)
        assert not any("default" in e for e in errors)
        assert any("'a'" in w for w in warnings)

    def test_disabled_policy_is_not_checked(self) -> None:
        config = _workflow(_questions([{"id": "a", "text": "A?"}], after="", choose="recommended"))
        errors, warnings = _errors_and_warnings(config)
        assert not any("timeout" in m for m in errors + warnings)

    def test_dynamic_source_is_left_to_execution(self) -> None:
        config = _workflow(
            {"name": "producer", "type": "set", "value": "[]", "routes": [{"to": "ask"}]},
            {
                "name": "ask",
                "type": "questions",
                "source": "producer.output.items",
                "timeout": {"after": "1m", "choose": "recommended"},
                "routes": [{"to": "$end"}],
            },
        )
        errors, _ = _errors_and_warnings(config)
        assert not any("timeout" in e for e in errors)

    def test_templates_in_timeout_are_checked(self) -> None:
        config = _workflow(
            _gate(after="{{ nobody.output.timeout }}", choose="approve"),
        )
        errors, _ = _errors_and_warnings(config)
        assert any("timeout.after" in e for e in errors)
