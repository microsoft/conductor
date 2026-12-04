"""Rendering for ``type: decision`` workflow steps.

A decision step asks a Copilot decision model typed questions about one shared
context. This executor renders the step's declared templates against the
step's own context and produces a :class:`PreparedDecision`; it performs no
provider or network I/O. File-backed template rendering may read the filesystem
and fail before provider invocation. No workflow instructions, skills, tools or
conversation history are added: the model sees only the rendered context and questions.

Context rendering:

- A string ``context`` is rendered as text. When the whole rendered text is a
  JSON object, or a non-empty JSON array of objects (for example
  ``"{{ ticket | tojson }}"``), it is sent as JSON context; any other text,
  including other JSON values, is sent verbatim as text.
- A literal object or array context is sent as JSON. String leaves are
  rendered; a leaf that is a template and renders to a JSON object or array
  is replaced by the parsed container, and every other leaf keeps its rendered
  text exactly (``"007"`` stays a string).

Template and rendered-shape errors raise; they are authoring errors, not
routable decision failures.
"""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from conductor.config.schema import DecisionBooleanQuestion, DecisionChoiceQuestion
from conductor.exceptions import ExecutionError
from conductor.executor.set_step import _to_json_safe
from conductor.executor.template import TemplateRenderer
from conductor.providers.copilot_decisions import (
    ContextKind,
    DecisionQuestionSpec,
    PreparedDecision,
)
from conductor.templating import is_jinja_template

if TYPE_CHECKING:
    from conductor.config.schema import DecisionQuestionDef, DecisionStepDef


def _parse_json_container(text: str) -> dict[str, Any] | list[Any] | None:
    """Return ``text`` parsed as a JSON object or array, else ``None``."""
    stripped = text.strip()
    if not stripped or stripped[0] not in "{[":
        return None
    try:
        parsed = json.loads(stripped)
    except ValueError:
        return None
    return parsed if isinstance(parsed, dict | list) else None


def _is_json_context(value: Any) -> bool:
    """True for the context shapes ``decisions.ask`` accepts as JSON."""
    if isinstance(value, dict):
        return True
    return isinstance(value, list) and bool(value) and all(isinstance(item, dict) for item in value)


class DecisionExecutor:
    """Renders decision steps into provider-ready requests."""

    def __init__(self) -> None:
        """Initialize the executor with a shared template renderer."""
        self.renderer = TemplateRenderer()

    def prepare(self, step: DecisionStepDef, context: dict[str, Any]) -> PreparedDecision:
        """Render a decision step's context, questions and model.

        Args:
            step: The decision step definition.
            context: The step's workflow context (already filtered by context mode).

        Returns:
            The rendered request.

        Raises:
            TemplateError: If a template fails to render.
            ExecutionError: If a rendered value has an invalid shape.
        """
        label = f"Decision step '{step.name}'"
        context_kind, context_value = self._render_context(step.context, context, label)
        questions = tuple(
            self._render_question(name, question, context, label)
            for name, question in step.questions.items()
        )
        model: str | None = None
        if step.model is not None:
            model = self.renderer.render(step.model, context).strip()
            if not model:
                raise ExecutionError(
                    f"{label}: 'model' rendered to an empty string",
                    suggestion="Omit 'model' to use the runtime's default decision model",
                )
        return PreparedDecision(
            step_name=step.name,
            context_kind=context_kind,
            context=context_value,
            questions=questions,
            model=model,
            timeout_ms=step.timeout_ms,
        )

    def _render_text(self, template: str, context: dict[str, Any], label: str) -> str:
        rendered = self.renderer.render(template, context)
        if not rendered.strip():
            raise ExecutionError(
                f"{label} rendered to an empty string",
                suggestion="Ensure the template produces text for the decision model",
            )
        return rendered

    def _render_context(
        self, raw: Any, context: dict[str, Any], label: str
    ) -> tuple[ContextKind, Any]:
        if isinstance(raw, str):
            rendered = self._render_text(raw, context, f"{label} context")
            parsed = _parse_json_container(rendered)
            if parsed is not None and _is_json_context(parsed):
                return "json", parsed
            return "text", rendered
        value = _to_json_safe(
            self._render_structured(raw, context, f"{label} context"), f"{label} context"
        )
        if not _is_json_context(value):
            raise ExecutionError(
                f"{label} context must render to a JSON object or a non-empty array of "
                f"objects (got {type(value).__name__})",
                suggestion="Use text context, or render objects with the 'tojson' filter",
            )
        return "json", value

    def _render_structured(self, value: Any, context: dict[str, Any], label: str) -> Any:
        if isinstance(value, dict):
            return {
                key: self._render_structured(item, context, f"{label}.{key}")
                for key, item in value.items()
            }
        if isinstance(value, list):
            return [
                self._render_structured(item, context, f"{label}[{index}]")
                for index, item in enumerate(value)
            ]
        if isinstance(value, str):
            if not is_jinja_template(value):
                return str(value)
            rendered = self.renderer.render(value, context)
            parsed = _parse_json_container(rendered)
            return parsed if parsed is not None else rendered
        return value

    def _render_question(
        self, name: str, question: DecisionQuestionDef, context: dict[str, Any], label: str
    ) -> DecisionQuestionSpec:
        where = f"{label} question '{name}'"

        def optional(template: str | None, field: str) -> str | None:
            if template is None:
                return None
            return self._render_text(template, context, f"{where} {field}")

        instructions = self._render_text(question.instructions, context, f"{where} instructions")
        if isinstance(question, DecisionBooleanQuestion):
            return DecisionQuestionSpec(
                name=name,
                kind="boolean",
                instructions=instructions,
                when_true=optional(question.when_true, "when_true"),
                when_false=optional(question.when_false, "when_false"),
            )
        if isinstance(question, DecisionChoiceQuestion):
            return DecisionQuestionSpec(
                name=name,
                kind="choice",
                instructions=instructions,
                options=tuple(
                    (value, self._render_text(desc, context, f"{where} option '{value}'"))
                    for value, desc in question.options.items()
                ),
            )
        return DecisionQuestionSpec(
            name=name,
            kind="score",
            instructions=instructions,
            levels=tuple(
                (
                    level.label,
                    self._render_text(level.description, context, f"{where} level '{level.label}'"),
                )
                for level in question.levels
            ),
        )
