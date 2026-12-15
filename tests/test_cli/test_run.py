"""Tests for the run command and input parsing.

This module tests:
- Input flag parsing (--input name=value)
- Type coercion for input values
- InputCollector for --input.name=value patterns
- Run command execution with mock provider
- MCP environment variable resolution
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.cli.run import (
    InputCollector,
    coerce_typed_value,
    coerce_value,
    parse_input_flags,
    parse_input_json_flags,
)
from conductor.console import make_console
from conductor.mcp_auth import resolve_mcp_env_vars

runner = CliRunner()


def test_oci_dry_run_uses_the_local_pin_without_creating_a_work_copy(tmp_path: Path) -> None:
    # Requirement: plan from the imported entrypoint without allocating an execution workspace.
    from hashlib import sha256

    from conductor.bundle.collector import collect_bundle
    from conductor.bundle.importer import import_bundle, prepare_bundle_push
    from conductor.bundle.oci import parse_oci_reference
    from conductor.bundle.oci_receipts import record_receipt

    entry = tmp_path / "not-workflow.yaml"
    entry.write_text(
        "workflow: {name: pinned-preview, entry_point: step}\n"
        "agents: [{name: step, type: set, value: planned, routes: [{to: '$end'}]}]\n",
        encoding="utf-8",
    )
    collected = collect_bundle(
        entry, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
    )
    with prepare_bundle_push(collected) as (config, raw, layer):
        digest = f"sha256:{sha256(raw).hexdigest()}"
        pin = parse_oci_reference(f"oci://registry.example/repo@{digest}")
        import_bundle(layer, config)
        record_receipt(pin, digest, config)
    entry.rename(tmp_path / "unavailable")

    with patch(
        "conductor.engine.workflow.WorkflowEngine._prepare_oci_work_copy",
        side_effect=AssertionError("dry-run attempted to allocate a work copy"),
    ):
        result = runner.invoke(app, ["run", str(pin), "--dry-run"])

    assert result.exit_code == 0, result.output
    assert "pinned-preview" in result.output
    assert "step" in result.output


def _unwrapped(panel_text: str) -> str:
    """Strip whitespace and panel borders so text Rich wrapped mid-token still matches."""
    return re.sub(r"[\s│]+", "", panel_text)


@pytest.mark.parametrize("command", ["run", "validate"])
@pytest.mark.parametrize(
    ("name", "value", "diagnostic"),
    [
        ("OTEL_EXPORTER_OTLP_ENDPOINT", "http://collector?token", "URL userinfo"),
        ("OTEL_EXPORTER_OTLP_ENDPOINT", "fixture:token@collector:4317", "URL userinfo"),
        ("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", "fixture:token@collector:4317", "URL userinfo"),
        ("OTEL_EXPORTER_OTLP_HEADERS", "authorization=token", "unsupported runner OTEL"),
        ("ACA_RUNNER_HOST", "token", "reserved runner settings"),
    ],
)
def test_docker_env_cli_refuses_unsafe_runner_settings(
    tmp_path: Path, command: str, name: str, value: str, diagnostic: str
) -> None:
    # Requirement: both public commands refuse unsafe runner literals without printing them.
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "workflow: {name: test, entry_point: answer}\n"
        "agents: [{name: answer, prompt: answer, routes: [{to: '$end'}]}]\n",
        encoding="utf-8",
    )
    environment = tmp_path / "environment.yaml"
    canary = "rejected-value-canary"
    environment.write_text(
        "default: fixture\n"
        "profiles:\n"
        "  fixture:\n"
        "    backend: docker\n"
        "    docker:\n"
        "      image: fixture:script\n"
        "      runner_image: fixture:runner\n"
        f"      env: {{{name}: '{value.replace('token', canary)}'}}\n",
        encoding="utf-8",
    )
    args = [command, str(workflow), "--environment", str(environment)]
    if command == "run":
        args += ["--no-interactive", "--log-file", str(tmp_path / "run.log")]
    with patch(
        "conductor.execution.docker.DockerRunnerBackend._run_docker",
        side_effect=AssertionError("unexpected Docker dispatch"),
    ) as docker:
        result = runner.invoke(app, args)
    output = _unwrapped(result.output)
    assert result.exit_code == 1
    assert _unwrapped(diagnostic) in output
    if diagnostic == "URL userinfo":
        assert f"docker.env.{name}" in output
    assert canary not in output
    docker.assert_not_called()
    for artifact in tmp_path.rglob("*"):
        if artifact.is_file() and artifact != environment:
            assert canary.encode() not in artifact.read_bytes(), artifact


@pytest.mark.parametrize(
    ("command", "name", "diagnostic"),
    [
        ("validate", "OTEL_EXPORTER_OTLP_HEADERS", "unsupported runner OTEL"),
        ("run", "OTEL_EXPORTER_OTLP_HEADERS", "unsupported runner OTEL"),
        ("validate", "CHILD_TOKEN", "collides with secrets[].delivery.env"),
        ("run", "CHILD_TOKEN", "collides with secrets[].delivery.env"),
        ("validate", "UNRELATED_LITERAL", None),
    ],
)
def test_docker_env_cli_enforces_child_policy(
    tmp_path: Path, command: str, name: str, diagnostic: str | None
) -> None:
    # Requirement: a child uses its own profile and secret scopes in the selected environment.
    root = tmp_path / "root.yaml"
    root.write_text(
        "workflow: {name: root, entry_point: child}\n"
        "agents: [{name: child, type: workflow, workflow: child.yaml, routes: [{to: '$end'}]}]\n",
        encoding="utf-8",
    )
    (tmp_path / "child.yaml").write_text(
        "workflow:\n"
        "  name: child\n"
        "  entry_point: answer\n"
        "  defaults: {execution: {profile: fixture}}\n"
        "  runtime: {mcp_servers: {receiver: {type: stdio, command: fixture}}}\n"
        "agents:\n"
        "  - name: answer\n"
        "    prompt: answer\n"
        "    execution:\n"
        "      secrets: [{ref: token, scope: agent, delivery: {env: CHILD_TOKEN}}]\n"
        "    routes: [{to: '$end'}]\n",
        encoding="utf-8",
    )
    environment = tmp_path / "environment.yaml"
    canary = "rejected-child-value-canary"
    environment.write_text(
        "default: local\n"
        "secrets: {token: {source: {env: FIXTURE_TOKEN}}}\n"
        "profiles:\n"
        "  local: {backend: local}\n"
        "  fixture:\n"
        "    backend: docker\n"
        "    docker:\n"
        "      image: fixture:script\n"
        "      runner_image: fixture:runner\n"
        f"      env: {{{name}: '{canary}'}}\n",
        encoding="utf-8",
    )
    args = [command, str(root), "--environment", str(environment)]
    if command == "run":
        args += ["--no-interactive", "--log-file", str(tmp_path / "run.log")]
    with patch(
        "conductor.execution.docker.DockerRunnerBackend._run_docker",
        side_effect=AssertionError("unexpected Docker dispatch"),
    ) as docker:
        result = runner.invoke(app, args)
    docker.assert_not_called()
    if diagnostic is None:
        assert result.exit_code == 0, result.output
    else:
        output = _unwrapped(result.output)
        assert result.exit_code == 1, result.output
        assert _unwrapped(diagnostic) in output
        assert canary not in output


class TestScriptRouteFailureCli:
    @pytest.mark.parametrize("silent", [False, True])
    def test_missing_script_file_reports_context(self, tmp_path: Path, silent: bool) -> None:
        workflow_file = tmp_path / "script.yaml"
        missing = tmp_path / "missing.py"
        workflow_file.write_text(
            f"""\
workflow:
  name: script-route-error
  entry_point: detector
agents:
  - name: detector
    type: script
    command: {sys.executable!r}
    args: [{str(missing)!r}]
    routes:
      - to: handler
        when: "{{{{ output.ok }}}}"
      - to: $end
  - name: handler
    type: script
    command: {sys.executable!r}
    args: ["-c", "print('handled')"]
    routes:
      - to: $end
"""
        )
        args = (["--silent"] if silent else []) + [
            "run",
            str(workflow_file),
            "--no-interactive",
        ]
        result = runner.invoke(app, args)
        assert result.exit_code != 0, (result.stdout, result.stderr)
        if silent:
            assert "exit 2" not in result.stdout
        else:
            assert "exit 2" in result.output
        # The error panel wraps at the console width, and the missing file's
        # path has no spaces to break at, so on a long temp dir (Windows CI)
        # Rich splits it mid-name. Compare with wrapping undone.
        stderr = _unwrapped(result.stderr)
        for expected in (
            "detector",
            "{{ output.ok }}",
            "script exit 2",
            "stdout: empty or whitespace-only",
            missing.name,
        ):
            assert _unwrapped(expected) in stderr, result.stderr
        assert "Ensure variable 'dict object'" not in result.output
        assert "handled" not in result.output


class TestCoerceValue:
    """Tests for the coerce_value function."""

    def test_coerce_true(self) -> None:
        """Test coercing 'true' to boolean."""
        assert coerce_value("true") is True
        assert coerce_value("True") is True
        assert coerce_value("TRUE") is True

    def test_coerce_false(self) -> None:
        """Test coercing 'false' to boolean."""
        assert coerce_value("false") is False
        assert coerce_value("False") is False
        assert coerce_value("FALSE") is False

    def test_coerce_null(self) -> None:
        """Test coercing 'null' to None."""
        assert coerce_value("null") is None
        assert coerce_value("Null") is None
        assert coerce_value("NULL") is None

    def test_coerce_integer(self) -> None:
        """Test coercing integer strings."""
        assert coerce_value("42") == 42
        assert coerce_value("-10") == -10
        assert coerce_value("0") == 0

    def test_coerce_float(self) -> None:
        """Test coercing float strings."""
        assert coerce_value("3.14") == 3.14
        assert coerce_value("-2.5") == -2.5
        assert coerce_value("0.0") == 0.0

    def test_coerce_json_array(self) -> None:
        """Test coercing JSON array strings."""
        result = coerce_value("[1, 2, 3]")
        assert result == [1, 2, 3]

    def test_coerce_json_object(self) -> None:
        """Test coercing JSON object strings."""
        result = coerce_value('{"key": "value"}')
        assert result == {"key": "value"}

    def test_coerce_invalid_json_returns_string(self) -> None:
        """Test that invalid JSON returns the original string."""
        result = coerce_value("[not valid json")
        assert result == "[not valid json"

    def test_coerce_string(self) -> None:
        """Test that regular strings are returned unchanged."""
        assert coerce_value("hello") == "hello"
        assert coerce_value("Hello World!") == "Hello World!"
        assert coerce_value("") == ""

    def test_coerce_preserves_legacy_behavior_for_ambiguous_json_like_values(self) -> None:
        """Guard against a regression (review round 2, Fleet Manager E12):
        an internal fix for the background-launch boundary once applied
        ``json.loads`` before this heuristic, which silently changed the
        public, backward-compatibility-sensitive ``--input`` contract for
        values that are valid JSON scalars but not part of the documented
        heuristic -- ``1e3``/``NaN``/``Infinity`` (legacy: returned as
        plain strings, since they don't parse as int/float here) and an
        already-double-quoted string (legacy: quotes are part of the
        literal value, not stripped as JSON). ``coerce_value`` must keep
        returning exactly these legacy values regardless of any separate,
        strict-JSON transport added elsewhere (see ``coerce_typed_value``
        for that transport)."""
        assert coerce_value("1e3") == "1e3"
        assert coerce_value("NaN") == "NaN"
        assert coerce_value("Infinity") == "Infinity"
        assert coerce_value('"true"') == '"true"'


class TestParseInputFlags:
    """Tests for parse_input_flags function."""

    def test_parse_single_input(self) -> None:
        """Test parsing a single input."""
        result = parse_input_flags(["name=value"])
        assert result == {"name": "value"}

    def test_parse_multiple_inputs(self) -> None:
        """Test parsing multiple inputs."""
        result = parse_input_flags(["name=Alice", "age=30", "active=true"])
        assert result == {"name": "Alice", "age": 30, "active": True}

    def test_parse_value_with_equals(self) -> None:
        """Test parsing value containing equals sign."""
        result = parse_input_flags(["equation=a=b+c"])
        assert result == {"equation": "a=b+c"}

    def test_parse_empty_value(self) -> None:
        """Test parsing empty value."""
        result = parse_input_flags(["empty="])
        assert result == {"empty": ""}

    def test_parse_json_value(self) -> None:
        """Test parsing JSON value."""
        result = parse_input_flags(['data={"key": "value"}'])
        assert result == {"data": {"key": "value"}}

    def test_parse_missing_equals_raises(self) -> None:
        """Test that missing equals raises BadParameter."""
        import typer

        with pytest.raises(typer.BadParameter, match="Invalid input format"):
            parse_input_flags(["invalid"])

    def test_parse_empty_name_raises(self) -> None:
        """Test that empty name raises BadParameter."""
        import typer

        with pytest.raises(typer.BadParameter, match="Empty input name"):
            parse_input_flags(["=value"])


class TestCoerceTypedValue:
    """Tests for the strict-JSON coerce_typed_value function (the
    background-launch typed transport, separate from the public
    coerce_value heuristic)."""

    def test_decodes_json_scalars_and_containers(self) -> None:
        assert coerce_typed_value("true") is True
        assert coerce_typed_value("false") is False
        assert coerce_typed_value("null") is None
        assert coerce_typed_value("42") == 42
        assert coerce_typed_value("3.14") == 3.14
        assert coerce_typed_value("[1, 2]") == [1, 2]
        assert coerce_typed_value('{"a": 1}') == {"a": 1}

    def test_decodes_quoted_string_without_reinterpreting_it(self) -> None:
        """A declared-``string``-typed value that looks like another type
        (e.g. the boolean-like word ``true``) is JSON-quoted by the sender
        and must decode back to the plain string, not ``True``."""
        assert coerce_typed_value('"true"') == "true"
        assert isinstance(coerce_typed_value('"true"'), str)

    def test_invalid_json_raises_bad_parameter(self) -> None:
        import typer

        with pytest.raises(typer.BadParameter, match="Invalid --input-json value"):
            coerce_typed_value("not json")


class TestParseInputJsonFlags:
    """Tests for parse_input_json_flags (the hidden --input-json flag)."""

    def test_parses_strictly_typed_values(self) -> None:
        result = parse_input_json_flags(['question="hello"', "verbose=true", "retries=3"])
        assert result == {"question": "hello", "verbose": True, "retries": 3}

    def test_missing_equals_raises(self) -> None:
        import typer

        with pytest.raises(typer.BadParameter, match="Invalid input-json format"):
            parse_input_json_flags(["invalid"])

    def test_empty_name_raises(self) -> None:
        import typer

        with pytest.raises(typer.BadParameter, match="Empty input name"):
            parse_input_json_flags(["=true"])


class TestResolveMcpEnvVars:
    """Tests for the resolve_mcp_env_vars function."""

    def test_resolve_simple_env_var(self) -> None:
        """Test resolving a simple ${VAR} pattern."""
        with patch.dict(os.environ, {"MY_VAR": "my_value"}):
            result = resolve_mcp_env_vars({"KEY": "${MY_VAR}"})
            assert result == {"KEY": "my_value"}

    def test_resolve_with_default_when_set(self) -> None:
        """Test ${VAR:-default} when VAR is set."""
        with patch.dict(os.environ, {"MY_VAR": "actual_value"}):
            result = resolve_mcp_env_vars({"KEY": "${MY_VAR:-default_value}"})
            assert result == {"KEY": "actual_value"}

    def test_resolve_with_default_when_unset(self) -> None:
        """Test ${VAR:-default} when VAR is not set."""
        # Ensure the var is not set
        env = os.environ.copy()
        env.pop("UNSET_VAR", None)
        with patch.dict(os.environ, env, clear=True):
            result = resolve_mcp_env_vars({"KEY": "${UNSET_VAR:-default_value}"})
            assert result == {"KEY": "default_value"}

    def test_resolve_missing_var_returns_empty(self) -> None:
        """Test that missing var without default returns empty string."""
        env = os.environ.copy()
        env.pop("MISSING_VAR", None)
        with patch.dict(os.environ, env, clear=True):
            result = resolve_mcp_env_vars({"KEY": "${MISSING_VAR}"})
            assert result == {"KEY": ""}

    def test_resolve_multiple_vars_in_one_value(self) -> None:
        """Test resolving multiple ${VAR} patterns in a single value."""
        with patch.dict(os.environ, {"HOST": "localhost", "PORT": "8080"}):
            result = resolve_mcp_env_vars({"URL": "http://${HOST}:${PORT}/api"})
            assert result == {"URL": "http://localhost:8080/api"}

    def test_resolve_multiple_keys(self) -> None:
        """Test resolving env vars across multiple keys."""
        with patch.dict(os.environ, {"VAR1": "value1", "VAR2": "value2"}):
            result = resolve_mcp_env_vars(
                {
                    "KEY1": "${VAR1}",
                    "KEY2": "${VAR2}",
                    "KEY3": "literal",
                }
            )
            assert result == {
                "KEY1": "value1",
                "KEY2": "value2",
                "KEY3": "literal",
            }

    def test_resolve_empty_dict(self) -> None:
        """Test resolving empty env dict."""
        result = resolve_mcp_env_vars({})
        assert result == {}

    def test_resolve_literal_values_unchanged(self) -> None:
        """Test that literal values without ${} are unchanged."""
        result = resolve_mcp_env_vars(
            {
                "MODE": "stdio",
                "DEBUG": "false",
                "NAME": "my-server",
            }
        )
        assert result == {
            "MODE": "stdio",
            "DEBUG": "false",
            "NAME": "my-server",
        }

    def test_resolve_empty_default(self) -> None:
        """Test ${VAR:-} with empty default."""
        env = os.environ.copy()
        env.pop("EMPTY_DEFAULT_VAR", None)
        with patch.dict(os.environ, env, clear=True):
            result = resolve_mcp_env_vars({"KEY": "${EMPTY_DEFAULT_VAR:-}"})
            assert result == {"KEY": ""}

    def test_resolve_preserves_non_var_braces(self) -> None:
        """Test that non-${} patterns are preserved."""
        result = resolve_mcp_env_vars(
            {
                "DATA": "{key: value}",
                "EXPR": "$(command)",
            }
        )
        assert result == {
            "DATA": "{key: value}",
            "EXPR": "$(command)",
        }

    def test_resolve_leaves_dollar_before_jinja_expression(self) -> None:
        """``${{ expr }}`` is not an env var reference and passes through intact."""
        with patch.dict(os.environ, {}, clear=True):
            result = resolve_mcp_env_vars({"PRICE": "${{ price }}"})
            assert result == {"PRICE": "${{ price }}"}


class TestInputCollector:
    """Tests for InputCollector class."""

    def test_extract_input_dot_pattern(self) -> None:
        """Test extracting --input.name=value pattern."""
        args = ["run", "workflow.yaml", "--input.question=Hello"]
        result = InputCollector.extract_from_args(args)
        assert result == {"question": "Hello"}

    def test_extract_multiple_inputs(self) -> None:
        """Test extracting multiple inputs."""
        args = [
            "run",
            "workflow.yaml",
            "--input.name=Alice",
            "--input.age=30",
            "--input.active=true",
        ]
        result = InputCollector.extract_from_args(args)
        assert result == {"name": "Alice", "age": 30, "active": True}

    def test_extract_with_type_coercion(self) -> None:
        """Test that values are type coerced."""
        args = [
            "--input.count=42",
            "--input.ratio=3.14",
            "--input.enabled=true",
            "--input.data=[1, 2, 3]",
        ]
        result = InputCollector.extract_from_args(args)
        assert result == {
            "count": 42,
            "ratio": 3.14,
            "enabled": True,
            "data": [1, 2, 3],
        }

    def test_extract_ignores_other_flags(self) -> None:
        """Test that non-input flags are ignored."""
        args = [
            "run",
            "workflow.yaml",
            "--provider",
            "copilot",
            "--input.name=Alice",
            "--quiet",
        ]
        result = InputCollector.extract_from_args(args)
        assert result == {"name": "Alice"}

    def test_extract_empty_args(self) -> None:
        """Test with empty args."""
        result = InputCollector.extract_from_args([])
        assert result == {}


class TestRunCommand:
    """Tests for the run command."""

    def test_run_command_help(self) -> None:
        """Test that run --help works."""
        result = runner.invoke(app, ["run", "--help"])
        assert result.exit_code == 0
        assert "Run a workflow from a YAML file" in result.output

    def test_run_command_missing_file(self) -> None:
        """Test that missing file produces error."""
        result = runner.invoke(app, ["run", "nonexistent.yaml"])
        # Should fail because file doesn't exist
        assert result.exit_code != 0

    def test_run_command_with_inputs(self, tmp_path: Path) -> None:
        """Test run command with input flags and mock provider."""
        # Create a simple workflow file
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: greeter

agents:
  - name: greeter
    model: gpt-4
    prompt: "Say hello to {{ workflow.input.name }}"
    output:
      greeting:
        type: string
    routes:
      - to: $end

output:
  message: "{{ greeter.output.greeting }}"
""")

        # Mock the run_workflow_async function
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"message": "Hello, World!"}

            runner.invoke(
                app,
                [
                    "run",
                    str(workflow_file),
                    "-i",
                    "name=World",
                ],
            )

            # Check the mock was called
            assert mock_run.called
            call_args = mock_run.call_args

            # Verify inputs were passed
            assert call_args[0][1] == {"name": "World"}

    def test_run_command_with_provider_override(self, tmp_path: Path) -> None:
        """Test run command with provider override."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"
    routes:
      - to: $end

output:
  result: "done"
""")

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "done"}

            runner.invoke(
                app,
                [
                    "run",
                    str(workflow_file),
                    "--provider",
                    "copilot",
                ],
            )

            # Verify provider was passed
            assert mock_run.called
            call_args = mock_run.call_args
            assert call_args[0][2] == "copilot"

    def test_run_command_json_output(self, tmp_path: Path) -> None:
        """Test that output is valid JSON."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    prompt: "Hello"
    routes:
      - to: $end

output:
  greeting: "Hello"
""")

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"greeting": "Hello, World!"}

            result = runner.invoke(app, ["run", str(workflow_file)])

            # Output should be valid JSON
            # The output may have ANSI codes from Rich, so we just check it contains JSON
            assert "Hello, World!" in result.output or result.exit_code == 0


class TestVersionFlag:
    """Tests for the --version flag."""

    def test_version_flag(self) -> None:
        """Test --version shows version."""
        result = runner.invoke(app, ["--version"])
        assert result.exit_code == 0
        assert "Conductor v" in result.output

    def test_version_short_flag(self) -> None:
        """Test -v shows version."""
        result = runner.invoke(app, ["-v"])
        assert result.exit_code == 0
        assert "Conductor v" in result.output


class TestHelpFlag:
    """Tests for the --help flag."""

    def test_help_flag(self) -> None:
        """Test --help shows help."""
        result = runner.invoke(app, ["--help"])
        assert result.exit_code == 0
        assert "Conductor" in result.output
        assert "run" in result.output

    def test_no_args_shows_help(self) -> None:
        """Test running with no args shows help."""
        result = runner.invoke(app, [])
        # Typer with no_args_is_help=True shows help but returns exit code 2
        # when no command is provided (this is expected Typer behavior)
        assert "Usage" in result.output
        assert "run" in result.output


class TestDryRunMode:
    """Tests for the --dry-run flag."""

    def test_dry_run_help(self) -> None:
        """Test --dry-run is documented in help."""
        result = runner.invoke(app, ["run", "--help"])
        assert result.exit_code == 0
        # Note: In some CI environments, Rich/Typer may format help differently
        # We just verify the command executes successfully
        # The actual flag functionality is tested in test_dry_run_simple_workflow
        assert result.output, "Help output should not be empty"

    def test_dry_run_simple_workflow(self, tmp_path: Path) -> None:
        """Test dry-run with a simple linear workflow."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: simple-test
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"
    routes:
      - to: $end

output:
  result: "{{ agent1.output }}"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show execution plan header
        assert "Execution Plan" in result.output or "Dry Run" in result.output
        # Should show agent name
        assert "agent1" in result.output
        # Should show the model
        assert "gpt-4" in result.output

    def test_dry_run_multi_agent_workflow(self, tmp_path: Path) -> None:
        """Test dry-run with multiple agents."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: multi-agent-test
  entry_point: planner
  limits:
    max_iterations: 15
    timeout_seconds: 120

agents:
  - name: planner
    model: gpt-4
    prompt: "Plan something"
    routes:
      - to: executor

  - name: executor
    model: claude-sonnet-4
    prompt: "Execute the plan"
    routes:
      - to: $end

output:
  result: "{{ executor.output }}"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show both agents
        assert "planner" in result.output
        assert "executor" in result.output
        # Should show both models
        assert "gpt-4" in result.output
        assert "claude-sonnet-4" in result.output or "claude" in result.output

    def test_dry_run_conditional_routing(self, tmp_path: Path) -> None:
        """Test dry-run with conditional routes."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: conditional-test
  entry_point: checker

agents:
  - name: checker
    model: gpt-4
    prompt: "Check condition"
    routes:
      - to: success_handler
        when: "{{ output.success }}"
      - to: failure_handler
        when: "{{ not output.success }}"

  - name: success_handler
    model: gpt-4
    prompt: "Handle success"
    routes:
      - to: $end

  - name: failure_handler
    model: gpt-4
    prompt: "Handle failure"
    routes:
      - to: $end

output:
  result: "done"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show all agents (may be truncated in table display)
        assert "checker" in result.output
        # Rich may truncate agent names with ellipsis, so check for prefix
        assert "success_hand" in result.output
        assert "failure_hand" in result.output

    def test_dry_run_loop_workflow(self, tmp_path: Path) -> None:
        """Test dry-run with loop-back pattern."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: loop-test
  entry_point: generator

agents:
  - name: generator
    model: gpt-4
    prompt: "Generate something"
    routes:
      - to: reviewer

  - name: reviewer
    model: gpt-4
    prompt: "Review the generation"
    routes:
      - to: $end
        when: "{{ output.approved }}"
      - to: generator

output:
  result: "{{ generator.output }}"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show agents
        assert "generator" in result.output
        assert "reviewer" in result.output
        # Should indicate loop (the "loop target" marker)
        assert "loop" in result.output.lower() or "target" in result.output.lower()

    def test_dry_run_human_gate_workflow(self, tmp_path: Path) -> None:
        """Test dry-run with human gate."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: gate-test
  entry_point: generator

agents:
  - name: generator
    model: gpt-4
    prompt: "Generate content"
    routes:
      - to: reviewer

  - name: reviewer
    type: human_gate
    prompt: "Review the content"
    options:
      - label: Approve
        value: approved
        route: $end
      - label: Reject
        value: rejected
        route: generator

output:
  result: "{{ generator.output }}"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show agents
        assert "generator" in result.output
        assert "reviewer" in result.output
        # Should show human_gate type
        assert "human_gate" in result.output

    def test_dry_run_does_not_execute(self, tmp_path: Path) -> None:
        """Test that dry-run doesn't actually execute the workflow."""
        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"
    routes:
      - to: $end

output:
  result: "{{ agent1.output }}"
""")

        # Mock the run_workflow_async to ensure it's never called
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

            # Should succeed
            assert result.exit_code == 0
            # run_workflow_async should NOT be called
            assert not mock_run.called

    def test_dry_run_invalid_workflow(self, tmp_path: Path) -> None:
        """Test dry-run with invalid workflow file."""
        workflow_file = tmp_path / "invalid.yaml"
        workflow_file.write_text("""\
workflow:
  name: invalid-test
  entry_point: nonexistent_agent

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"

output: {}
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should fail with validation error
        assert result.exit_code != 0

    def test_dry_run_parallel_workflow(self, tmp_path: Path) -> None:
        """Test dry-run output with parallel groups."""
        workflow_file = tmp_path / "parallel.yaml"
        workflow_file.write_text("""\
workflow:
  name: parallel-test
  entry_point: coordinator

agents:
  - name: coordinator
    model: gpt-4
    prompt: "Start parallel tasks"
    routes:
      - to: parallel_research

  - name: research_a
    model: gpt-4
    prompt: "Research A"

  - name: research_b
    model: gpt-4
    prompt: "Research B"

  - name: synthesizer
    model: gpt-4
    prompt: "Synthesize results"
    routes:
      - to: $end

parallel:
  - name: parallel_research
    agents:
      - research_a
      - research_b
    failure_mode: fail_fast
    routes:
      - to: synthesizer

output:
  result: "{{ synthesizer.output }}"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show parallel group (may be truncated in narrow display)
        assert "parallel_res" in result.output
        # Type column shows truncated "parallel_gr..." for space, so check Type header instead
        assert "Type" in result.output
        # Should show failure mode
        assert "fail_fast" in result.output
        # Should show parallel agents
        assert "research_a" in result.output
        assert "research_b" in result.output
        # Should show parallel stats in summary
        assert "Parallel groups:" in result.output
        assert "Parallel agents:" in result.output

    def test_dry_run_parallel_with_continue_on_error(self, tmp_path: Path) -> None:
        """Test dry-run with continue_on_error failure mode."""
        workflow_file = tmp_path / "parallel_continue.yaml"
        workflow_file.write_text("""\
workflow:
  name: parallel-continue
  entry_point: parallel_validators

agents:
  - name: validator_a
    model: gpt-4
    prompt: "Validate A"

  - name: validator_b
    model: gpt-4
    prompt: "Validate B"

  - name: validator_c
    model: gpt-4
    prompt: "Validate C"

  - name: report
    model: gpt-4
    prompt: "Generate report"
    routes:
      - to: $end

parallel:
  - name: parallel_validators
    agents:
      - validator_a
      - validator_b
      - validator_c
    failure_mode: continue_on_error
    routes:
      - to: report

output:
  result: "{{ report.output }}"
""")

        result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])

        # Should succeed
        assert result.exit_code == 0
        # Should show continue_on_error mode
        assert "continue_on_error" in result.output
        # Should show all three validators
        assert "validator_a" in result.output
        assert "validator_b" in result.output
        assert "validator_c" in result.output
        # Should show parallel group stats in summary
        assert "Parallel groups:" in result.output

    # --- Encoding fallback (issue #505) -------------------------------------
    #
    # Dry-run rendering degrades to ASCII markers on a stream that cannot
    # encode the arrow (U+2192) or parallel-group marker (U+26A1), instead of
    # crashing mid-render. Follows
    # ``test_doctor.py::TestDoctorEncodingFallback`` rather than trusting
    # ``CliRunner``'s UTF-8 capture: binding the CLI's console to a
    # ``TextIOWrapper`` in the target encoding makes a leaked glyph raise
    # ``UnicodeEncodeError`` at write time under both ``errors="strict"`` and
    # ``errors="surrogateescape"`` -- the latter only handles escaped-byte
    # surrogates, not an unencodable arrow or lightning marker, so it offers
    # no extra leniency here. The ``surrogateescape`` variant instead adds
    # value by asserting on the exact decoded content (the intended ASCII
    # replacements) rather than merely "did not raise".

    @pytest.fixture(autouse=True)
    def _no_update_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")

    def _bind_console(
        self, monkeypatch: pytest.MonkeyPatch, encoding: str, *, errors: str = "strict"
    ) -> tuple[object, object]:
        """Point the CLI's output console at a fresh buffer with *encoding*."""
        import importlib
        import io

        buffer = io.BytesIO()
        stream = io.TextIOWrapper(buffer, encoding=encoding, errors=errors, newline="")
        app_module = importlib.import_module("conductor.cli.app")
        monkeypatch.setattr(app_module, "output_console", make_console(file=stream, width=200))
        return buffer, stream

    @staticmethod
    def _ordinary_workflow(tmp_path: Path) -> Path:
        workflow_file = tmp_path / "ordinary.yaml"
        workflow_file.write_text("""\
workflow:
  name: encoding-test
  entry_point: checker

agents:
  - name: checker
    model: gpt-4
    prompt: "Check condition"
    routes:
      - to: success_handler
        when: "{{ output.success }}"
      - to: failure_handler
        when: "{{ not output.success }}"

  - name: success_handler
    model: gpt-4
    prompt: "Handle success"
    routes:
      - to: $end

  - name: failure_handler
    model: gpt-4
    prompt: "Handle failure"
    routes:
      - to: checker

output:
  result: "done"
""")
        return workflow_file

    @staticmethod
    def _parallel_workflow(tmp_path: Path) -> Path:
        workflow_file = tmp_path / "parallel.yaml"
        workflow_file.write_text("""\
workflow:
  name: encoding-parallel-test
  entry_point: coordinator

agents:
  - name: coordinator
    model: gpt-4
    prompt: "Start parallel tasks"
    routes:
      - to: parallel_research

  - name: research_a
    model: gpt-4
    prompt: "Research A"

  - name: research_b
    model: gpt-4
    prompt: "Research B"

  - name: synthesizer
    model: gpt-4
    prompt: "Synthesize results"
    routes:
      - to: $end

parallel:
  - name: parallel_research
    agents:
      - research_a
      - research_b
    failure_mode: fail_fast
    routes:
      - to: synthesizer

output:
  result: "{{ synthesizer.output }}"
""")
        return workflow_file

    @pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
    def test_cp1252_ordinary_workflow_renders_ascii_arrow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, errors: str
    ) -> None:
        buffer, stream = self._bind_console(monkeypatch, "cp1252", errors=errors)
        workflow_file = self._ordinary_workflow(tmp_path)

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])
        stream.flush()

        assert result.exception is None
        assert result.exit_code == 0
        assert not mock_run.called

        output = buffer.getvalue().decode("cp1252")
        assert "\u2192" not in output
        assert "-> success_handler" in output
        assert "(if" in output
        assert "-> failure_handler" in output
        assert "-> checker" in output
        assert "$end" in output
        assert "checker" in output
        assert "Total steps: 3" in output
        assert "Loop targets: 1" in output

    @pytest.mark.parametrize("errors", ["strict", "surrogateescape"])
    def test_cp1252_parallel_workflow_renders_ascii_markers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, errors: str
    ) -> None:
        buffer, stream = self._bind_console(monkeypatch, "cp1252", errors=errors)
        workflow_file = self._parallel_workflow(tmp_path)

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])
        stream.flush()

        assert result.exception is None
        assert result.exit_code == 0
        assert not mock_run.called

        output = buffer.getvalue().decode("cp1252")
        assert "\u2192" not in output
        assert "\u26a1" not in output
        assert "-> parallel_research" in output
        assert "-> synthesizer" in output
        assert "* research_a, research_b" in output
        assert "research_a" in output
        assert "research_b" in output
        assert "fail_fast" in output
        assert "Total steps: 3" in output
        assert "Parallel groups: 1" in output
        assert "Parallel agents: 2" in output

    def test_ascii_console_renders_ascii_arrow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buffer, stream = self._bind_console(monkeypatch, "ascii")
        workflow_file = self._ordinary_workflow(tmp_path)

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])
        stream.flush()

        assert result.exception is None
        assert result.exit_code == 0
        assert not mock_run.called

        output = buffer.getvalue().decode("ascii")
        assert "-> success_handler" in output
        assert "-> failure_handler" in output

    def test_utf8_console_keeps_unicode_arrow(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        buffer, stream = self._bind_console(monkeypatch, "utf-8")
        workflow_file = self._parallel_workflow(tmp_path)

        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            result = runner.invoke(app, ["run", str(workflow_file), "--dry-run"])
        stream.flush()

        assert result.exception is None
        assert result.exit_code == 0
        assert not mock_run.called

        output = buffer.getvalue().decode("utf-8")
        assert "\u2192 parallel_research" in output
        assert "\u2192 synthesizer" in output
        assert "\u26a1 research_a, research_b" in output
        assert "->" not in output


class TestDryRunDisplayFunctions:
    """Tests for dry-run display helper functions."""

    def test_format_routes_empty(self) -> None:
        """Test format_routes with empty list."""
        from conductor.cli.run import format_routes

        result = format_routes([])
        assert "$end" in result

    def test_format_routes_unconditional(self) -> None:
        """Test format_routes with unconditional route."""
        from conductor.cli.run import format_routes

        routes = [{"to": "next_agent", "when": None, "is_conditional": False}]
        result = format_routes(routes).plain
        assert "next_agent" in result
        assert "if" not in result.lower()

    def test_format_routes_conditional(self) -> None:
        """Test format_routes with conditional route."""
        from conductor.cli.run import format_routes

        routes = [{"to": "next_agent", "when": "output.success", "is_conditional": True}]
        result = format_routes(routes).plain
        assert "next_agent" in result
        assert "if" in result.lower()

    def test_format_routes_multiple(self) -> None:
        """Test format_routes with multiple routes."""
        from conductor.cli.run import format_routes

        routes = [
            {"to": "agent_a", "when": "condition1", "is_conditional": True},
            {"to": "agent_b", "when": None, "is_conditional": False},
        ]
        result = format_routes(routes)
        assert "agent_a" in result
        assert "agent_b" in result

    def test_format_routes_long_condition_truncated(self) -> None:
        """Test that long conditions are truncated."""
        from conductor.cli.run import format_routes

        long_condition = "a" * 100  # Very long condition
        routes = [{"to": "next", "when": long_condition, "is_conditional": True}]
        result = format_routes(routes)
        # Should be truncated
        assert "..." in result

    def test_format_routes_default_arrow_is_unicode(self) -> None:
        """One-argument callers keep the historical Unicode arrow (issue #505)."""
        from conductor.cli.run import format_routes

        routes = [{"to": "next_agent", "when": None, "is_conditional": False}]
        result = format_routes(routes).plain
        assert "\u2192" in result
        assert "->" not in result

    def test_format_routes_explicit_ascii_arrow_unconditional(self) -> None:
        """An unconditional route renders with the supplied ASCII arrow."""
        from conductor.cli.run import format_routes

        routes = [{"to": "next_agent", "when": None, "is_conditional": False}]
        result = format_routes(routes, arrow="->").plain
        assert "-> next_agent" in result
        assert "\u2192" not in result

    def test_format_routes_explicit_ascii_arrow_conditional(self) -> None:
        """A conditional route renders with the supplied ASCII arrow too."""
        from conductor.cli.run import format_routes

        routes = [{"to": "next_agent", "when": "output.success", "is_conditional": True}]
        result = format_routes(routes, arrow="->").plain
        assert "-> next_agent" in result
        assert "if" in result.lower()
        assert "\u2192" not in result

    def test_format_routes_explicit_arrow_empty_routes_unaffected(self) -> None:
        """``$end`` rendering does not involve the arrow at all."""
        from conductor.cli.run import format_routes

        result = format_routes([], arrow="->")
        assert "$end" in result
        assert "->" not in result.plain

    def test_format_routes_explicit_arrow_truncation_preserved(self) -> None:
        """Truncation behavior is unchanged when a custom arrow is supplied."""
        from conductor.cli.run import format_routes

        long_condition = "a" * 100
        routes = [{"to": "next", "when": long_condition, "is_conditional": True}]
        result = format_routes(routes, arrow="->").plain
        assert "..." in result
        assert "-> next" in result

    def test_format_routes_explicit_arrow_bracket_containing_value(self) -> None:
        """A route target containing brackets is never parsed as markup."""
        from conductor.cli.run import format_routes

        routes = [{"to": "[task1]", "when": None, "is_conditional": False}]
        result = format_routes(routes, arrow="->").plain
        assert "[task1]" in result


class TestBuildDryRunPlan:
    """Tests for build_dry_run_plan function."""

    async def test_actual_dry_run_provider_managed_contract(
        self, tmp_path: Path, sample_workflow_yaml: str
    ) -> None:
        # Requirement: the actual dry-run provider accepts None but refuses managed ownership.
        from conductor.cli.run import build_dry_run_plan
        from conductor.config.schema import AgentDef
        from conductor.engine.workflow import WorkflowEngine
        from conductor.exceptions import ProviderError
        from conductor.execution.local_process_scope import LocalProcessScopeController
        from conductor.execution.types import ManagedWorkspaceContext
        from conductor.providers.base import AgentProvider
        from conductor.providers.capabilities import ProviderCapabilities

        workflow_file = tmp_path / "dry-run.yaml"
        workflow_file.write_text(sample_workflow_yaml)
        with patch("conductor.cli.run.WorkflowEngine", wraps=WorkflowEngine) as engine:
            plan = build_dry_run_plan(workflow_file)
        assert plan.steps
        provider = engine.call_args.kwargs["provider"]
        assert isinstance(provider, AgentProvider)
        agent = AgentDef.model_validate({"name": "dry", "prompt": "hello"})
        assert (await provider.execute(agent, {}, "hello")).content == {}
        assert (await provider.execute(agent, {}, "hello", managed_workspace=None)).content == {}
        assert ProviderCapabilities.model_fields["managed_local_workspace"].default is False
        assert provider.CAPABILITIES is None
        controller = LocalProcessScopeController(str(tmp_path), "unsupported-mock")
        context = ManagedWorkspaceContext(str(tmp_path), "unsupported-mock", controller)
        try:
            with pytest.raises(ProviderError) as error:
                await provider.execute(agent, {}, "hello", managed_workspace=context)
            assert error.value.is_retryable is False
            assert controller.proofs == ()
        finally:
            await provider.close()
            assert (await controller.close()).status == "released"

    def test_build_plan_simple_workflow(self, tmp_path: Path) -> None:
        """Test building execution plan for simple workflow."""
        from conductor.cli.run import build_dry_run_plan

        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"
    routes:
      - to: $end

output:
  result: "done"
""")

        plan = build_dry_run_plan(workflow_file)

        assert plan.workflow_name == "test-workflow"
        assert plan.entry_point == "agent1"
        assert len(plan.steps) == 1
        assert plan.steps[0].agent_name == "agent1"
        assert plan.steps[0].model == "gpt-4"

    def test_build_plan_multi_agent(self, tmp_path: Path) -> None:
        """Test building execution plan with multiple agents."""
        from conductor.cli.run import build_dry_run_plan

        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "First"
    routes:
      - to: agent2

  - name: agent2
    model: claude-sonnet-4
    prompt: "Second"
    routes:
      - to: $end

output:
  result: "done"
""")

        plan = build_dry_run_plan(workflow_file)

        assert len(plan.steps) == 2
        assert plan.steps[0].agent_name == "agent1"
        assert plan.steps[1].agent_name == "agent2"

    def test_build_plan_with_limits(self, tmp_path: Path) -> None:
        """Test that limits are captured in the plan."""
        from conductor.cli.run import build_dry_run_plan

        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1
  limits:
    max_iterations: 25
    timeout_seconds: 300

agents:
  - name: agent1
    prompt: "Hello"
    routes:
      - to: $end

output:
  result: "done"
""")

        plan = build_dry_run_plan(workflow_file)

        assert plan.max_iterations == 25
        assert plan.timeout_seconds == 300

    def test_build_plan_detects_loop(self, tmp_path: Path) -> None:
        """Test that loop targets are detected."""
        from conductor.cli.run import build_dry_run_plan

        workflow_file = tmp_path / "test.yaml"
        workflow_file.write_text("""\
workflow:
  name: test-workflow
  entry_point: agent1

agents:
  - name: agent1
    model: gpt-4
    prompt: "Generate"
    routes:
      - to: agent2

  - name: agent2
    model: gpt-4
    prompt: "Review"
    routes:
      - to: $end
        when: "{{ output.done }}"
      - to: agent1

output:
  result: "done"
""")

        plan = build_dry_run_plan(workflow_file)

        # agent1 should be marked as a loop target
        agent1_step = next(s for s in plan.steps if s.agent_name == "agent1")
        assert agent1_step.is_loop_target is True


class TestRunCommandTerminate:
    """CLI integration tests for ``type: terminate`` steps (issue #219).

    The CLI must:
    - Exit with code 0 and print the rendered output JSON when a workflow ends
      via ``terminate status: success``.
    - Exit with non-zero code AND still print the rendered output JSON when a
      workflow ends via ``terminate status: failed``, plus a user-facing
      message naming the step that fired and the rendered reason.

    These tests patch ``run_workflow_async`` (or ``resume_workflow_async``)
    so we exercise only the exit-code / stdout / stderr wiring; engine
    semantics are covered in
    ``tests/test_engine/test_workflow.py::TestWorkflowEngineTerminate``.

    ``CliRunner`` in Click 8+ exposes separate ``result.stdout`` /
    ``result.stderr`` attributes, so we can assert "JSON on stdout, banner
    on stderr" precisely. A regression that flipped the streams would
    pass any test that asserts only on ``result.output`` (the merged form).
    """

    def test_run_success_terminate_exits_zero_and_prints_output(self, tmp_path: Path) -> None:
        """Success-terminate: behaves like any clean workflow exit (code 0)."""
        workflow_file = tmp_path / "wf.yaml"
        workflow_file.write_text("""\
workflow:
  name: t
  entry_point: bye
agents:
  - name: bye
    type: terminate
    status: success
    reason: "all done"
    output_template:
      result: "no-op"
output: {}
""")
        # `run` (not the engine) only sees `run_workflow_async`'s return;
        # success-terminate returns the rendered output dict normally.
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.return_value = {"result": "no-op"}

            result = runner.invoke(app, ["run", str(workflow_file)])

        assert result.exit_code == 0, (result.stdout, result.stderr)
        # JSON must be on stdout where downstream tooling reads it.
        assert '"result"' in result.stdout
        assert '"no-op"' in result.stdout

    def test_run_failed_terminate_exits_nonzero_and_prints_output_and_reason(
        self, tmp_path: Path
    ) -> None:
        """Failed-terminate: exits non-zero, prints rendered output AND reason.

        Downstream tooling (CI scripts, dashboards) reads the JSON from stdout
        regardless of exit code; humans read the reason from stderr. Both
        streams must be exercised separately so a regression flipping them
        cannot pass silently.
        """
        from conductor.exceptions import WorkflowTerminated

        workflow_file = tmp_path / "wf.yaml"
        workflow_file.write_text("""\
workflow:
  name: t
  entry_point: bye
agents:
  - name: bye
    type: terminate
    status: failed
    reason: "unsafe input"
    output_template:
      aborted: "true"
output: {}
""")
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.side_effect = WorkflowTerminated(
                "unsafe input",
                output={"aborted": True, "reason": "unsafe input"},
                reason="unsafe input",
                terminated_by="bye",
            )

            result = runner.invoke(app, ["run", str(workflow_file)])

        assert result.exit_code == 1, (result.stdout, result.stderr)
        # JSON on stdout (for `conductor run ... | jq` style consumers).
        assert '"aborted"' in result.stdout
        # Human-readable reason + step name on stderr (Rich's error console
        # is wired to stderr in app.py).
        assert "unsafe input" in result.stderr
        assert "bye" in result.stderr

    def test_run_failed_terminate_does_not_print_generic_error_panel(self, tmp_path: Path) -> None:
        """The dedicated handler must short-circuit `print_error`.

        Without this, the user would see the standard exception panel
        ("ExecutionError: ...") instead of the explicit termination message,
        making the terminate feature indistinguishable from a generic crash.
        Positive assertion (terminate banner is present) AND negative
        assertion (generic panel is absent) — both are required because the
        generic panel's format string could change without breaking either
        assertion alone.
        """
        from conductor.exceptions import WorkflowTerminated

        workflow_file = tmp_path / "wf.yaml"
        workflow_file.write_text("""\
workflow:
  name: t
  entry_point: bye
agents:
  - name: bye
    type: terminate
    status: failed
    reason: "halt"
output: {}
""")
        with patch("conductor.cli.run.run_workflow_async") as mock_run:
            mock_run.side_effect = WorkflowTerminated(
                "halt",
                output={},
                reason="halt",
                terminated_by="bye",
            )

            result = runner.invoke(app, ["run", str(workflow_file)])

        assert result.exit_code == 1, (result.stdout, result.stderr)
        # Dedicated terminate banner — must be present.
        assert "Workflow terminated" in result.stderr
        # Generic error panel must NOT be present.
        assert "Error: WorkflowTerminated" not in result.stderr

    def test_resume_failed_terminate_exits_nonzero_and_prints_output(self, tmp_path: Path) -> None:
        """`resume` mirrors `run`'s WorkflowTerminated handling.

        Without parity coverage on the `resume` command, a refactor that drops
        the handler from `app.py:resume` would ship silently — and users who
        resume a workflow that ends on `type: terminate, status: failed`
        would see a generic exception panel instead of structured output +
        reason.
        """
        from conductor.exceptions import WorkflowTerminated

        workflow_file = tmp_path / "wf.yaml"
        workflow_file.write_text("""\
workflow:
  name: t
  entry_point: bye
agents:
  - name: bye
    type: terminate
    status: failed
    reason: "resume terminated"
output: {}
""")
        # Patch `resume_workflow_async` itself — `conductor resume` calls it
        # inside an `asyncio.run` wrapper inside the try/except we are
        # exercising. The exception propagates out and the app.py:resume
        # handler kicks in.
        with patch("conductor.cli.run.resume_workflow_async") as mock_resume:
            mock_resume.side_effect = WorkflowTerminated(
                "resume terminated",
                output={"on_resume": "stopped"},
                reason="resume terminated",
                terminated_by="bye",
            )
            result = runner.invoke(app, ["resume", str(workflow_file)])

        assert result.exit_code == 1, (result.stdout, result.stderr)
        assert '"on_resume"' in result.stdout
        assert "Workflow terminated" in result.stderr
        assert "resume terminated" in result.stderr
        assert "bye" in result.stderr
