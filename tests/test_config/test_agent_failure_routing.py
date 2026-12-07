"""Configuration and static validation of ``on_failure`` routing (issue #698)."""

from __future__ import annotations

import textwrap

import pytest

from conductor.config.loader import load_config_string
from conductor.config.schema import (
    AgentDef,
    OnFailureDef,
    ParallelGroup,
    WorkflowConfig,
    on_failure_errors,
)
from conductor.config.validator import INPUT_REF_PATTERN, validate_workflow_config
from conductor.exceptions import ConfigurationError


def _yaml(body: str, *, mode: str = "accumulate", output: str | None = None) -> str:
    out = output if output is not None else '  summary: "{{ fallback.output.summary }}"'
    return (
        textwrap.dedent(
            f"""\
            workflow:
              name: failure-routing
              entry_point: analyzer
              runtime:
                provider: copilot
              context:
                mode: {mode}
            """
        )
        + textwrap.dedent(body)
        + "output:\n"
        + out
        + "\n"
    )


_BASIC = """\
agents:
  - name: analyzer
    prompt: "Analyze"
    output:
      summary: {type: string}
    on_failure:
      to: fallback
    routes:
      - to: "$end"
  - name: fallback
    input: [analyzer.error?]
    prompt: "Recover from {{ analyzer.error.kind }}: {{ analyzer.error.message }}"
    output:
      summary: {type: string}
    routes:
      - to: "$end"
"""


def _config_error(content: str) -> str:
    with pytest.raises(ConfigurationError) as exc_info:
        load_config_string(content)
    return str(exc_info.value)


class TestSchema:
    def test_valid_on_failure_loads(self) -> None:
        config = load_config_string(_yaml(_BASIC))
        analyzer = config.agents[0]
        assert isinstance(analyzer, AgentDef)
        assert analyzer.on_failure == OnFailureDef(to="fallback")
        assert config.failure_routes == {"analyzer": "fallback"}

    def test_end_target_is_allowed(self) -> None:
        config = load_config_string(_yaml(_BASIC.replace("to: fallback", 'to: "$end"')))
        assert config.failure_routes == {"analyzer": "$end"}

    @pytest.mark.parametrize("extra", ["when: '{{ true }}'", "output: {a: b}", "retry: {}"])
    def test_extra_fields_are_forbidden(self, extra: str) -> None:
        body = _BASIC.replace("      to: fallback\n", f"      to: fallback\n      {extra}\n")
        assert "on_failure" in _config_error(_yaml(body))

    def test_unknown_target_is_rejected(self) -> None:
        message = _config_error(_yaml(_BASIC.replace("to: fallback", "to: nowhere")))
        assert "unknown" in message and "nowhere" in message

    def test_continue_target_is_rejected(self) -> None:
        assert "$continue" in _config_error(
            _yaml(_BASIC.replace("to: fallback", 'to: "$continue"'))
        )

    @pytest.mark.parametrize(
        "step",
        [
            """\
  - name: gate
    type: human_gate
    prompt: "?"
    options:
      - {label: ok, value: ok, route: "$end"}
    on_failure: {to: fallback}
""",
            """\
  - name: script
    type: script
    command: echo
    on_failure: {to: fallback}
    routes: [{to: "$end"}]
""",
            """\
  - name: child
    type: workflow
    workflow: child.yaml
    on_failure: {to: fallback}
    routes: [{to: "$end"}]
""",
        ],
    )
    def test_non_agent_steps_reject_on_failure(self, step: str) -> None:
        assert "on_failure" in _config_error(_yaml(_BASIC + step))

    def test_parallel_member_is_rejected(self) -> None:
        body = _BASIC + textwrap.dedent(
            """\
            parallel:
              - name: group
                agents: [analyzer, fallback]
            """
        )
        assert "parallel group cannot declare on_failure" in _config_error(_yaml(body))

    def test_parallel_group_cannot_declare_on_failure(self) -> None:
        body = _BASIC + textwrap.dedent(
            """\
            parallel:
              - name: group
                agents: [analyzer, fallback]
                on_failure: {to: fallback}
            """
        )
        assert "on_failure" in _config_error(_yaml(body))

    def test_for_each_inline_agent_is_rejected(self) -> None:
        body = _BASIC + textwrap.dedent(
            """\
            for_each:
              - name: each
                type: for_each
                source: analyzer.output.items
                as: item
                agent:
                  name: worker
                  prompt: "{{ item }}"
                  on_failure: {to: fallback}
                routes: [{to: "$end"}]
            """
        )
        assert "inline agent 'worker' cannot declare on_failure" in _config_error(_yaml(body))

    def test_model_copy_bypass_is_caught_by_shared_check(self) -> None:
        config = load_config_string(_yaml(_BASIC))
        analyzer = config.agents[0].model_copy(
            update={"on_failure": OnFailureDef.model_construct(to="nowhere")}
        )
        copied = config.model_copy(update={"agents": [analyzer, config.agents[1]]})
        assert any("nowhere" in e for e in on_failure_errors(copied))
        with pytest.raises(ConfigurationError, match="nowhere"):
            validate_workflow_config(copied)

        member = config.model_copy(
            update={"parallel": [ParallelGroup(name="group", agents=["analyzer", "fallback"])]}
        )
        assert any("parallel group" in e for e in on_failure_errors(member))


class TestInputReferences:
    @pytest.mark.parametrize(
        "ref,field",
        [
            ("analyzer.error", None),
            ("analyzer.error.kind", "kind"),
            ("analyzer.error.message?", "message"),
        ],
    )
    def test_pattern_captures_error_namespace(self, ref: str, field: str | None) -> None:
        match = INPUT_REF_PATTERN.match(ref)
        assert match is not None
        assert match.group("err_agent") == "analyzer"
        assert match.group("err_field") == field

    def test_deeper_error_path_stays_shorthand(self) -> None:
        match = INPUT_REF_PATTERN.match("analyzer.error.detail")
        assert match is not None
        assert match.group("shorthand") == "analyzer"

    def test_error_inputs_validate(self) -> None:
        body = _BASIC.replace(
            "input: [analyzer.error?]", "input: [analyzer.error.kind, analyzer.error.message?]"
        )
        validate_workflow_config(load_config_string(_yaml(body)))

    def test_invalid_error_field_is_rejected(self) -> None:
        body = _BASIC.replace("input: [analyzer.error?]", "input: [analyzer.error.detail]")
        with pytest.raises(ConfigurationError, match="exposes only 'kind' and 'message'"):
            validate_workflow_config(load_config_string(_yaml(body)))

    def test_legacy_shorthand_without_on_failure_is_an_output_field(self) -> None:
        # For an agent without on_failure, `a.error` keeps meaning `a.output.error`.
        body = """\
agents:
  - name: analyzer
    prompt: "Analyze"
    output:
      error: {type: string}
    routes:
      - to: fallback
  - name: fallback
    input: [analyzer.error, analyzer.error.code?]
    prompt: "Saw {{ analyzer.output.error }}"
    output:
      summary: {type: string}
    routes:
      - to: "$end"
"""
        warnings = validate_workflow_config(load_config_string(_yaml(body, mode="explicit")))
        assert not [w for w in warnings if "analyzer" in w and "fallback.prompt" in w]


class TestTemplateReferences:
    def test_error_reference_on_non_source_warns(self) -> None:
        body = """\
agents:
  - name: analyzer
    prompt: "Analyze"
    output:
      summary: {type: string}
    routes:
      - to: fallback
  - name: fallback
    prompt: "{{ analyzer.error.message }}"
    output:
      summary: {type: string}
    routes:
      - to: "$end"
"""
        warnings = validate_workflow_config(load_config_string(_yaml(body)))
        assert any("does not declare on_failure" in w for w in warnings)

    def test_non_step_error_root_is_ordinary_data(self) -> None:
        # A for-each loop variable whose items carry an `error` field stays valid.
        body = _BASIC + textwrap.dedent(
            """\
            for_each:
              - name: fixers
                type: for_each
                source: analyzer.output.items
                as: res
                agent:
                  name: fixer
                  prompt: "Fix {{ res.error }} in {{ res.file }}"
                routes: [{to: "$end"}]
            """
        )
        warnings = validate_workflow_config(load_config_string(_yaml(body)))
        assert not [w for w in warnings if "res.error" in w]

    def test_explicit_mode_requires_declared_error(self) -> None:
        body = _BASIC.replace("    input: [analyzer.error?]\n", "")
        warnings = validate_workflow_config(load_config_string(_yaml(body, mode="explicit")))
        assert any("references 'analyzer.error'" in w and "does not declare" in w for w in warnings)

    def test_explicit_mode_field_precision(self) -> None:
        body = _BASIC.replace("input: [analyzer.error?]", "input: [analyzer.error.kind]")
        warnings = validate_workflow_config(load_config_string(_yaml(body, mode="explicit")))
        assert any("analyzer.error.message" in w and "only declares" in w for w in warnings)

    def test_explicit_mode_declared_error_is_quiet(self) -> None:
        warnings = validate_workflow_config(load_config_string(_yaml(_BASIC, mode="explicit")))
        assert not [w for w in warnings if "analyzer.error" in w]


class TestPathCoverage:
    def test_failed_visit_does_not_imply_output(self) -> None:
        body = _BASIC
        output = '  summary: "{{ analyzer.output.summary }}"'
        warnings = validate_workflow_config(load_config_string(_yaml(body, output=output)))
        coverage = [w for w in warnings if "may not run on all paths" in w]
        assert coverage, warnings
        assert "analyzer (failed)" in coverage[0]

    def test_without_on_failure_no_failure_path(self) -> None:
        body = _BASIC.replace("    on_failure:\n      to: fallback\n", "").replace(
            "input: [analyzer.error?]", "input: []"
        )
        body = body.replace("{{ analyzer.error.kind }}: {{ analyzer.error.message }}", "x")
        output = '  summary: "{{ analyzer.output.summary }}"'
        warnings = validate_workflow_config(load_config_string(_yaml(body, output=output)))
        assert not [w for w in warnings if "may not run on all paths" in w]

    def test_failure_edge_reaches_handler_only_path(self) -> None:
        config = load_config_string(_yaml(_BASIC))
        assert isinstance(config, WorkflowConfig)
        warnings = validate_workflow_config(config)
        # fallback runs only on the failure path, so the success path skips it.
        assert any("'fallback' which may not run on all paths" in w for w in warnings)
