"""Static validation of ``type: decision`` steps (issue #682).

Validation stays offline: no SDK client, process or network is touched.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from conductor.config import load_config, load_config_string
from conductor.config.validator import _collect_template_strings, validate_workflow_config
from conductor.exceptions import ConfigurationError


def _load(body: str):
    return load_config_string(textwrap.dedent(body))


def _decision_workflow(runtime: str = "provider: copilot", extra: str = "") -> str:
    return f"""
workflow:
  name: d
  entry_point: triage
  runtime:
    {runtime}
  input:
    ticket: {{type: string}}
agents:
  - name: triage
    type: decision
    context: "{{{{ workflow.input.ticket }}}}"
    questions:
      urgent: {{kind: boolean, instructions: "Is it urgent?"}}
    routes:
      - to: $end
{extra}
"""


@pytest.fixture(autouse=True)
def _no_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail loudly if validation ever reaches a Copilot client."""
    import conductor.providers.copilot as copilot_module

    def _forbidden(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("static validation must not build an SDK client")

    monkeypatch.setattr(copilot_module.CopilotProvider, "_build_client", _forbidden)


class TestEffectiveRootProvider:
    def test_copilot_root_accepted(self) -> None:
        validate_workflow_config(_load(_decision_workflow()))

    def test_default_root_is_copilot(self) -> None:
        validate_workflow_config(_load(_decision_workflow(runtime="max_tokens: 100")))

    @pytest.mark.parametrize("provider", ["claude", "openai"])
    def test_non_copilot_root_rejected(self, provider: str) -> None:
        with pytest.raises(ConfigurationError, match="root workflow's provider to be 'copilot'"):
            validate_workflow_config(_load(_decision_workflow(runtime=f"provider: {provider}")))

    def test_agent_override_onto_other_provider_allowed(self) -> None:
        config = _load(
            _decision_workflow(
                extra=textwrap.indent(
                    textwrap.dedent(
                        """
                        - name: fallback
                          provider: claude
                          model: claude-sonnet-4
                          prompt: "Classify {{ workflow.input.ticket }}"
                        """
                    ),
                    "  ",
                )
            )
        )
        validate_workflow_config(config)

    def test_byok_root_rejected(self) -> None:
        runtime = "provider:\n      name: copilot\n      base_url: http://localhost:11434/v1"
        with pytest.raises(ConfigurationError, match="BYOK"):
            validate_workflow_config(_load(_decision_workflow(runtime=runtime)))

    def test_external_runtime_url_allowed(self) -> None:
        runtime = "provider:\n      name: copilot\n      runtime_url: localhost:4321"
        validate_workflow_config(_load(_decision_workflow(runtime=runtime)))

    def test_inline_for_each_decision_checked(self) -> None:
        config = _load(
            """
            workflow:
              name: d
              entry_point: batch
              runtime: {provider: claude}
              input:
                items: {type: array}
            agents: []
            for_each:
              - name: batch
                type: for_each
                source: workflow.input.items
                as: item
                agent:
                  name: classify
                  type: decision
                  context: "{{ item | tojson }}"
                  questions:
                    spam: {kind: boolean, instructions: "Spam?"}
                routes:
                  - to: $end
            """
        )
        with pytest.raises(ConfigurationError, match="'classify'"):
            validate_workflow_config(config)


class TestSubworkflowInheritsRoot:
    def _write(self, tmp_path: Path, root_provider: str, child_provider: str) -> Path:
        (tmp_path / "child.yaml").write_text(
            textwrap.dedent(
                f"""
                workflow:
                  name: child
                  entry_point: triage
                  runtime: {{provider: {child_provider}}}
                agents:
                  - name: triage
                    type: decision
                    context: text
                    questions:
                      urgent: {{kind: boolean, instructions: "Urgent?"}}
                """
            )
        )
        parent = tmp_path / "parent.yaml"
        parent.write_text(
            textwrap.dedent(
                f"""
                workflow:
                  name: parent
                  entry_point: sub
                  runtime: {{provider: {root_provider}}}
                agents:
                  - {{name: sub, type: workflow, workflow: ./child.yaml}}
                """
            )
        )
        return parent

    def test_child_decision_uses_root_provider(self, tmp_path: Path) -> None:
        parent = self._write(tmp_path, root_provider="claude", child_provider="copilot")
        with pytest.raises(ConfigurationError, match="'claude'"):
            validate_workflow_config(load_config(parent), workflow_path=parent)

    def test_child_inherits_copilot_root(self, tmp_path: Path) -> None:
        parent = self._write(tmp_path, root_provider="copilot", child_provider="claude")
        validate_workflow_config(load_config(parent), workflow_path=parent)


class TestTemplates:
    def test_collects_every_rendered_field(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: triage}
            agents:
              - name: triage
                type: decision
                model: "{{ workflow.input.model }}"
                context:
                  title: "{{ workflow.input.title }}"
                  items: ["{{ workflow.input.a }}", 3]
                questions:
                  b: {kind: boolean, instructions: "I1", when_true: "T", when_false: "F"}
                  c:
                    kind: choice
                    instructions: "I2"
                    options: {x: "Dx", y: "Dy"}
                  s:
                    kind: score
                    instructions: "I3"
                    levels:
                      - {label: Low, description: "DL"}
                      - {label: High, description: "DH"}
            """
        )
        labels = dict(_collect_template_strings(config.agents[0]))
        assert labels == {
            "agent 'triage' context.title": "{{ workflow.input.title }}",
            "agent 'triage' context.items[0]": "{{ workflow.input.a }}",
            "agent 'triage' model": "{{ workflow.input.model }}",
            "agent 'triage' questions.b.instructions": "I1",
            "agent 'triage' questions.b.when_true": "T",
            "agent 'triage' questions.b.when_false": "F",
            "agent 'triage' questions.c.instructions": "I2",
            "agent 'triage' questions.c.options.x": "Dx",
            "agent 'triage' questions.c.options.y": "Dy",
            "agent 'triage' questions.s.instructions": "I3",
            "agent 'triage' questions.s.levels[0].description": "DL",
            "agent 'triage' questions.s.levels[1].description": "DH",
        }

    def test_unknown_agent_reference_rejected(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: triage}
            agents:
              - name: triage
                type: decision
                context: "{{ ghost.output.text }}"
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
            """
        )
        with pytest.raises(ConfigurationError, match="unknown agent 'ghost'"):
            validate_workflow_config(config)

    def test_unknown_reference_in_option_description_rejected(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: triage}
            agents:
              - name: triage
                type: decision
                context: text
                questions:
                  team:
                    kind: choice
                    instructions: Which team?
                    options: {web: "{{ ghost.output.web }}", api: Backend}
            """
        )
        with pytest.raises(ConfigurationError, match="questions.team.options.web"):
            validate_workflow_config(config)

    def test_human_questions_step_still_collected(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: ask}
            agents:
              - name: ask
                type: questions
                questions:
                  - {id: why, text: "Why {{ ghost.output.x }}?"}
            """
        )
        with pytest.raises(ConfigurationError, match=r"questions\[0\].text"):
            validate_workflow_config(config)

    def test_explicit_mode_workflow_inputs_need_no_declaration(self) -> None:
        config = _load(
            """
            workflow:
              name: d
              entry_point: triage
              context: {mode: explicit}
              input:
                ticket: {type: string}
            agents:
              - name: triage
                type: decision
                context: "{{ workflow.input.ticket }}"
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
            """
        )
        warnings = validate_workflow_config(config)
        assert not any("workflow.input.ticket" in warning for warning in warnings)

    def test_explicit_mode_undeclared_step_output_warns(self) -> None:
        config = _load(
            """
            workflow:
              name: d
              entry_point: read
              context: {mode: explicit}
            agents:
              - name: read
                type: set
                values: {text: "hello"}
                routes: [{to: triage}]
              - name: triage
                type: decision
                context: "{{ read.output.text }}"
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
            """
        )
        warnings = validate_workflow_config(config)
        assert any("read.output" in warning and "triage" in warning for warning in warnings)


class TestParallelGroups:
    def test_sibling_reference_in_context_rejected(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: pg}
            agents:
              - name: a
                type: set
                value: "x"
              - name: b
                type: decision
                context: "{{ a.output }}"
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
            parallel:
              - name: pg
                agents: [a, b]
            """
        )
        with pytest.raises(ConfigurationError, match="same parallel group"):
            validate_workflow_config(config)

    def test_independent_decision_member_accepted(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: pg, input: {t: {type: string}}}
            agents:
              - name: a
                type: set
                value: "x"
              - name: b
                type: decision
                context: "{{ workflow.input.t }}"
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
            parallel:
              - name: pg
                agents: [a, b]
                routes: [{to: $end}]
            """
        )
        validate_workflow_config(config)


class TestContinuation:
    def test_decision_only_workflow_on_external_runtime_rejected(self) -> None:
        config = _load(
            """
            workflow:
              name: d
              entry_point: triage
              runtime:
                provider: {name: copilot, runtime_url: "localhost:4321"}
            agents:
              - name: triage
                type: decision
                context: text
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
                routes:
                  - to: $continue
            """
        )
        with pytest.raises(ConfigurationError, match="decision step"):
            validate_workflow_config(config)

    def test_decision_only_workflow_on_spawned_runtime_accepted(self) -> None:
        config = _load(
            """
            workflow: {name: d, entry_point: triage}
            agents:
              - name: triage
                type: decision
                context: text
                questions:
                  urgent: {kind: boolean, instructions: "Urgent?"}
                routes:
                  - to: $continue
                    when: "{{ not output.ok }}"
                  - to: $end
            """
        )
        validate_workflow_config(config)
