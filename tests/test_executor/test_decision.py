"""Rendering of ``type: decision`` steps (issue #682)."""

from __future__ import annotations

from typing import Any

import pytest

from conductor.config.schema import DecisionStepDef
from conductor.exceptions import ExecutionError, TemplateError
from conductor.executor.decision import DecisionExecutor


def _step(**overrides: Any) -> DecisionStepDef:
    payload: dict[str, Any] = {
        "name": "triage",
        "type": "decision",
        "context": "{{ ticket }}",
        "questions": {"urgent": {"kind": "boolean", "instructions": "Is it urgent?"}},
    }
    payload.update(overrides)
    return DecisionStepDef.model_validate(payload)


@pytest.fixture
def executor() -> DecisionExecutor:
    return DecisionExecutor()


class TestContextRendering:
    def test_plain_text_preserved_verbatim(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(_step(), {"ticket": "  Line one\n007  "})
        assert prepared.context_kind == "text"
        assert prepared.context == "  Line one\n007  "

    def test_unicode_text(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(_step(), {"ticket": "Ünïcødé — 東京 🚀"})
        assert prepared.context == "Ünïcødé — 東京 🚀"

    def test_tojson_object_becomes_json(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(
            _step(context="{{ ticket | tojson }}"),
            {"ticket": {"title": "Ünïcødé <b>", "id": "007"}},
        )
        assert prepared.context_kind == "json"
        assert prepared.context == {"title": "Ünïcødé <b>", "id": "007"}

    def test_tojson_array_of_objects_becomes_json(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(
            _step(context="{{ rows | tojson }}"), {"rows": [{"a": 1}, {"a": 2}]}
        )
        assert prepared.context_kind == "json"
        assert prepared.context == [{"a": 1}, {"a": 2}]

    @pytest.mark.parametrize("value", ["[1, 2, 3]", '"quoted"', "42", "{not json", "[]"])
    def test_other_text_stays_text(self, executor: DecisionExecutor, value: str) -> None:
        prepared = executor.prepare(_step(), {"ticket": value})
        assert prepared.context_kind == "text"
        assert prepared.context == value

    def test_literal_object_with_nested_templates(self, executor: DecisionExecutor) -> None:
        step = _step(
            context={
                "title": "{{ t.title }}",
                "code": "{{ t.code }}",
                "static": "[1, 2] {not a template}",
                "count": 3,
                "nested": {"labels": ["{{ t.labels | tojson }}", "fixed"]},
            }
        )
        prepared = executor.prepare(
            step, {"t": {"title": "Crash", "code": "007", "labels": ["bug", "p1"]}}
        )
        assert prepared.context_kind == "json"
        assert prepared.context == {
            "title": "Crash",
            "code": "007",
            "static": "[1, 2] {not a template}",
            "count": 3,
            "nested": {"labels": [["bug", "p1"], "fixed"]},
        }

    def test_literal_array_of_objects(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(
            _step(context=[{"id": "{{ a }}"}, {"id": "{{ b }}"}]), {"a": "1", "b": "two"}
        )
        assert prepared.context == [{"id": "1"}, {"id": "two"}]

    def test_empty_rendered_text_rejected(self, executor: DecisionExecutor) -> None:
        with pytest.raises(ExecutionError, match="empty"):
            executor.prepare(_step(), {"ticket": "   "})

    def test_undefined_variable_raises_template_error(self, executor: DecisionExecutor) -> None:
        with pytest.raises(TemplateError):
            executor.prepare(_step(), {})

    def test_template_error_in_structured_leaf_is_not_masked(
        self, executor: DecisionExecutor
    ) -> None:
        with pytest.raises(TemplateError):
            executor.prepare(_step(context={"x": "{{ missing.field }}"}), {})


class TestQuestionRendering:
    def test_question_order_and_rendering(self, executor: DecisionExecutor) -> None:
        step = _step(
            questions={
                "zeta": {
                    "kind": "boolean",
                    "instructions": "Is {{ who }} affected?",
                    "when_true": "{{ who }} is down",
                    "when_false": "Unaffected",
                },
                "team": {
                    "kind": "choice",
                    "instructions": "Which team?",
                    "options": {"web": "Owns {{ area }}", "api": "Backend"},
                },
                "risk": {
                    "kind": "score",
                    "instructions": "Risk?",
                    "levels": [
                        {"label": "Low", "description": "Minor for {{ who }}"},
                        {"label": "High", "description": "Severe"},
                    ],
                },
            }
        )
        prepared = executor.prepare(step, {"ticket": "t", "who": "Ana", "area": "UI"})

        assert [q.name for q in prepared.questions] == ["zeta", "team", "risk"]
        zeta, team, risk = prepared.questions
        assert (zeta.kind, zeta.instructions) == ("boolean", "Is Ana affected?")
        assert (zeta.when_true, zeta.when_false) == ("Ana is down", "Unaffected")
        assert team.options == (("web", "Owns UI"), ("api", "Backend"))
        assert risk.levels == (("Low", "Minor for Ana"), ("High", "Severe"))

    def test_question_template_error_raises(self, executor: DecisionExecutor) -> None:
        step = _step(questions={"q": {"kind": "boolean", "instructions": "{{ nope }}"}})
        with pytest.raises(TemplateError):
            executor.prepare(step, {"ticket": "t"})

    def test_no_workflow_instructions_or_history_injected(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(
            _step(), {"ticket": "t", "context": {"history": ["a", "b"], "iteration": 3}}
        )
        assert prepared.context == "t"
        assert prepared.questions[0].instructions == "Is it urgent?"


class TestModelAndTimeout:
    def test_omitted_model_stays_none(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(_step(), {"ticket": "t"})
        assert prepared.model is None
        assert prepared.timeout_ms == 5000

    def test_templated_model(self, executor: DecisionExecutor) -> None:
        prepared = executor.prepare(
            _step(model="{{ m }}", timeout_ms=750), {"ticket": "t", "m": " dm-1 "}
        )
        assert prepared.model == "dm-1"
        assert prepared.timeout_ms == 750

    def test_empty_rendered_model_rejected(self, executor: DecisionExecutor) -> None:
        with pytest.raises(ExecutionError, match="model"):
            executor.prepare(_step(model="{{ m }}"), {"ticket": "t", "m": ""})
