"""Tests for the ``conductor checkpoint`` CLI subcommand group.

Covers the ``checkpoint list`` command and its hidden ``checkpoints``
deprecated alias (still works, warns, and forwards to the shared impl).
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Literal, assert_never
from unittest.mock import patch

import pytest
from rich.console import Console
from typer.testing import CliRunner

import conductor.cli.checkpoint as checkpoint_module
from conductor.cli.app import app
from conductor.config.environment import resolve_environment
from conductor.config.loader import load_config
from conductor.engine.checkpoint import CheckpointData, CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.run_manifest import compile_run_manifest, manifest_semantic_digest
from conductor.execution.kubernetes_workspace import reservation_name

runner = CliRunner()


type _Issue = Literal[
    "absent", "empty", "invalid", "numeric", "replaced", "missing-key", "wrong-key", "unconfirmed"
]


@pytest.mark.parametrize(
    ("issue", "reason"),
    [
        ("absent", "run_id"),
        ("empty", "run_id"),
        ("invalid", "run_id"),
        ("numeric", "run_id"),
        ("replaced", "reservation"),
        ("missing-key", "reservation"),
        ("wrong-key", "reservation"),
        ("unconfirmed", "manual"),
    ],
)
def test_kubernetes_resume_refuses_before_log_fallback(
    tmp_path: Path, issue: _Issue, reason: str
) -> None:
    # Requirement: retained roots need their original reservation even before the first lease.
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        """\
workflow:
  name: retained
  entry_point: first
  workspace: {persistence: on-failure}
agents:
  - name: first
    type: set
    value: done
    routes: [{to: $end}]
output: {result: "{{ first.output }}"}
""",
        encoding="utf-8",
    )
    environment = tmp_path / "env.yaml"
    environment.write_text(
        """\
default: shell
profiles:
  shell: {backend: local}
  remote: {backend: kubernetes, kubernetes: {image: step}}
kubernetes:
  context: unused
  namespace: test
  runner_image: runner
  workspace: {size: 1Gi}
""",
        encoding="utf-8",
    )
    run_id = "Root-X"
    resolved = resolve_environment(str(environment), workflow_dir=tmp_path)
    manifest = compile_run_manifest(
        load_config(workflow), workflow_path=workflow, environment=resolved
    )
    path = CheckpointManager.save_checkpoint(
        workflow,
        WorkflowContext(),
        LimitEnforcer(),
        "first",
        None,
        {},
        trigger="periodic",
        run_id=run_id,
        workspace={
            "policy": "on-failure",
            "identities": {},
            "executed_backends": [],
            "kubernetes_target": None,
            "kubernetes_reservation": reservation_name(run_id),
        },
        resume_contract={
            "workflow_digest": manifest.workflow.digest,
            "environment_name": resolved.name,
            "environment_digest": resolved.digest,
            "manifest_digest": manifest_semantic_digest(manifest),
            "bundle_digest": None,
        },
    )
    assert path is not None
    data = json.loads(path.read_bytes())
    workspace = data["workspace"]
    match issue:
        case "absent":
            del data["run_id"]
        case "missing-key":
            del workspace["kubernetes_reservation"]
        case "wrong-key":
            workspace["kubernetes_reservation"] = reservation_name("other")
        case "unconfirmed":
            workspace["kubernetes_create_unconfirmed"] = True
        case "empty" | "invalid" | "numeric" | "replaced":
            data["run_id"] = {
                "empty": "",
                "invalid": "[red]bad[/red]",
                "numeric": 42,
                "replaced": run_id.lower(),
            }[issue]
        case unreachable:
            assert_never(unreachable)
    path.write_text(json.dumps(data), encoding="utf-8")
    before = path.read_bytes()

    result = runner.invoke(
        app, ["resume", "--from", str(path), "--environment", str(environment), "--no-interactive"]
    )

    assert result.exit_code == 1
    assert reason in result.output.lower()
    assert "[red]bad" not in result.output
    assert not list(tmp_path.rglob("*.events.jsonl"))
    assert not (Path(os.environ["CONDUCTOR_HOME"]) / "workspaces" / "claims").exists()
    assert list(path.parent.iterdir()) == [path]
    assert path.read_bytes() == before


@pytest.fixture(autouse=True)
def _wide_checkpoint_consoles(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pin the checkpoint command's consoles to a fixed wide width.

    ``checkpoint list`` renders its table through the module-level
    ``output_console`` in ``conductor.cli.checkpoint`` (and errors through
    ``console``), whose width tracks the ambient terminal. CI runs at a narrow
    non-TTY width that wraps and truncates Rich cells, which would break
    substring assertions on the rendered output. Pinning the width keeps
    rendering deterministic regardless of the environment.
    """
    monkeypatch.setattr(checkpoint_module, "output_console", Console(width=200))
    monkeypatch.setattr(checkpoint_module, "console", Console(stderr=True, width=200))


def _write_workflow(tmp_path: Path, name: str = "test-workflow") -> Path:
    """Write a minimal workflow YAML file and return its path."""
    wf = tmp_path / f"{name}.yaml"
    wf.write_text(
        f"""\
workflow:
  name: {name}
  entry_point: greeter

agents:
  - name: greeter
    model: gpt-4
    prompt: "Hello"
    output:
      greeting:
        type: string
    routes:
      - to: $end

output:
  message: "{{{{ greeter.output.greeting }}}}"
"""
    )
    return wf


def _sample_checkpoints() -> list[CheckpointData]:
    """Two failure checkpoints for list-rendering assertions."""
    return [
        CheckpointData(
            version=1,
            workflow_path="/path/to/workflow-a.yaml",
            workflow_hash="sha256:abc",
            created_at="2026-02-24T15:30:00+00:00",
            failure={
                "error_type": "ProviderError",
                "message": "Network error",
                "agent": "researcher",
                "iteration": 2,
            },
            inputs={"topic": "AI"},
            current_agent="researcher",
            context={},
            limits={},
            file_path=Path("/tmp/conductor/checkpoints/workflow-a-20260224-153000.json"),
        ),
        CheckpointData(
            version=1,
            workflow_path="/path/to/workflow-b.yaml",
            workflow_hash="sha256:def",
            created_at="2026-02-24T16:00:00+00:00",
            failure={
                "error_type": "TimeoutError",
                "message": "Timed out",
                "agent": "synthesizer",
                "iteration": 5,
            },
            inputs={},
            current_agent="synthesizer",
            context={},
            limits={},
            file_path=Path("/tmp/conductor/checkpoints/workflow-b-20260224-160000.json"),
        ),
    ]


class TestCheckpointListCommand:
    """Tests for the 'conductor checkpoint list' CLI command."""

    def test_lifecycle_fields_do_not_change_table_columns(self) -> None:
        # Requirement: new checkpoint protocol fields leave the six CLI columns intact.
        with patch.object(
            CheckpointManager, "list_checkpoint_metadata", return_value=_sample_checkpoints()
        ):
            result = runner.invoke(app, ["checkpoint", "list"])

        assert result.exit_code == 0
        header = next(line for line in result.output.splitlines() if "Timestamp" in line)
        columns = [cell.strip() for cell in re.split(r"[┃│|]", header)[1:-1]]
        assert columns == ["Workflow", "Timestamp", "Trigger", "Agent", "Error Type", "File"]

    def test_help(self) -> None:
        """`checkpoint list --help` works."""
        result = runner.invoke(app, ["checkpoint", "list", "--help"])
        assert result.exit_code == 0
        assert "List available workflow checkpoints" in result.output

    def test_no_checkpoints(self, tmp_path: Path) -> None:
        """Output when no checkpoints exist."""
        with patch.object(CheckpointManager, "list_checkpoint_metadata", return_value=[]):
            result = runner.invoke(app, ["checkpoint", "list"])

        assert result.exit_code == 0
        assert "No checkpoints found" in result.output

    def test_with_multiple(self, tmp_path: Path) -> None:
        """List multiple checkpoints."""
        with patch.object(
            CheckpointManager, "list_checkpoint_metadata", return_value=_sample_checkpoints()
        ):
            result = runner.invoke(app, ["checkpoint", "list"])

        assert result.exit_code == 0
        assert "workflow-a" in result.output
        assert "workflow-b" in result.output
        assert "researcher" in result.output
        assert "synthesizer" in result.output
        assert "ProviderError" in result.output
        assert "TimeoutError" in result.output
        assert "2 checkpoint(s)" in result.output

    def test_shows_periodic_trigger(self, tmp_path: Path) -> None:
        """Periodic checkpoints render a 'periodic' trigger and no error type."""
        checkpoints = [
            CheckpointData(
                version=1,
                workflow_path="/path/to/workflow-a.yaml",
                workflow_hash="sha256:abc",
                created_at="2026-02-24T15:30:00+00:00",
                failure={
                    "error_type": None,
                    "message": None,
                    "agent": "researcher",
                    "iteration": 2,
                },
                inputs={},
                current_agent="researcher",
                context={},
                limits={},
                file_path=Path("/tmp/conductor/checkpoints/workflow-a-20260224-153000.json"),
                trigger="periodic",
            ),
        ]

        with patch.object(CheckpointManager, "list_checkpoint_metadata", return_value=checkpoints):
            result = runner.invoke(app, ["checkpoint", "list"])

        assert result.exit_code == 0
        assert "periodic" in result.output
        assert "researcher" in result.output
        # No error type for a periodic checkpoint — rendered as an em dash.
        assert "—" in result.output

    def test_filtered_by_workflow(self, tmp_path: Path) -> None:
        """Filter checkpoints by workflow path."""
        wf_path = _write_workflow(tmp_path, "my-workflow")

        with patch.object(
            CheckpointManager, "list_checkpoint_metadata", return_value=[]
        ) as mock_list:
            result = runner.invoke(app, ["checkpoint", "list", str(wf_path)])

        assert result.exit_code == 0
        mock_list.assert_called_once()
        call_arg = mock_list.call_args[0][0]
        assert call_arg == wf_path.resolve()

    def test_nonexistent_workflow(self, tmp_path: Path) -> None:
        """Error when filtering by a nonexistent workflow file."""
        fake_path = tmp_path / "nonexistent.yaml"
        result = runner.invoke(app, ["checkpoint", "list", str(fake_path)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_no_checkpoints_for_workflow(self, tmp_path: Path) -> None:
        """Message when no checkpoints exist for a specific workflow."""
        wf_path = _write_workflow(tmp_path, "specific-workflow")

        with patch.object(CheckpointManager, "list_checkpoint_metadata", return_value=[]):
            result = runner.invoke(app, ["checkpoint", "list", str(wf_path)])

        assert result.exit_code == 0
        assert "No checkpoints found for workflow" in result.output


class TestCheckpointsDeprecatedAlias:
    """The hidden ``checkpoints`` alias still works, warns, and forwards."""

    def test_alias_warns_and_forwards(self) -> None:
        """`checkpoints` emits a deprecation notice and forwards to the impl."""
        with patch.object(CheckpointManager, "list_checkpoint_metadata", return_value=[]):
            result = runner.invoke(app, ["checkpoints"])

        assert result.exit_code == 0
        # Collapse Rich line-wrapping before matching the message.
        normalized = " ".join(result.output.split())
        assert "deprecated" in normalized
        assert "removed in a future release" in normalized
        assert "conductor checkpoint list" in normalized
        # Forwarded to the shared impl.
        assert "No checkpoints found" in normalized

    def test_alias_matches_new_command(self, tmp_path: Path) -> None:
        """Alias renders the same table as ``checkpoint list`` — forwarding parity."""
        with patch.object(
            CheckpointManager, "list_checkpoint_metadata", return_value=_sample_checkpoints()
        ):
            alias = runner.invoke(app, ["checkpoints"])
            canonical = runner.invoke(app, ["checkpoint", "list"])

        assert alias.exit_code == canonical.exit_code == 0
        for token in ("workflow-a", "workflow-b", "ProviderError", "2 checkpoint(s)"):
            assert token in alias.output
            assert token in canonical.output
        # The canonical command does not print the deprecation notice.
        assert "deprecated" not in canonical.output

    def test_alias_forwards_workflow_arg_and_failure_exit_code(self, tmp_path: Path) -> None:
        """Alias forwards a positional workflow arg and propagates a non-zero exit.

        Drives the alias down a failure path (nonexistent workflow -> exit 1),
        closing the argument-forwarding and failure-parity gaps left open by the
        success-only parity test above.
        """
        fake_path = tmp_path / "nonexistent.yaml"
        alias = runner.invoke(app, ["checkpoints", str(fake_path)])
        canonical = runner.invoke(app, ["checkpoint", "list", str(fake_path)])

        assert alias.exit_code == canonical.exit_code == 1
        assert "not found" in alias.output
        assert "not found" in canonical.output

    def test_alias_warning_routes_to_stderr(self) -> None:
        """The deprecation notice goes to stderr; the table data goes to stdout."""
        with patch.object(CheckpointManager, "list_checkpoint_metadata", return_value=[]):
            result = runner.invoke(app, ["checkpoints"])

        assert result.exit_code == 0
        # Warning is on stderr so it never pollutes piped stdout data.
        assert "deprecated" in " ".join(result.stderr.split())
        # Data is emitted on stdout only.
        assert "No checkpoints found" in result.stdout
        assert "No checkpoints found" not in result.stderr

    def test_alias_hidden_from_help(self) -> None:
        """The deprecated alias is registered and invokable, but marked hidden."""
        import click
        import typer

        group = typer.main.get_command(app)
        assert isinstance(group, click.Group)
        ctx = click.Context(group)
        alias = group.get_command(ctx, "checkpoints")
        assert alias is not None  # still invokable
        assert alias.hidden is True  # but out of --help
        # The canonical group stays visible.
        canonical = group.get_command(ctx, "checkpoint")
        assert canonical is not None
        assert canonical.hidden is False


class TestContinuationCheckpointListing:
    """Continuation triggers and generations are visible (#669)."""

    def test_continuation_trigger_and_generation_shown(self) -> None:
        cp = CheckpointData(
            version=1,
            workflow_path="/path/to/poller.yaml",
            workflow_hash="sha256:abc",
            created_at="2026-02-24T17:00:00+00:00",
            failure={"error_type": None, "message": None, "agent": "poll", "iteration": 0},
            inputs={},
            current_agent="poll",
            context={},
            limits={},
            file_path=Path("/tmp/conductor/checkpoints/poller-20260224-170000.json"),
            trigger="continuation",
            generation=7,
        )
        with patch.object(CheckpointManager, "list_checkpoint_metadata", return_value=[cp]):
            result = runner.invoke(app, ["checkpoint", "list"])
        assert result.exit_code == 0
        assert "continuation" in result.output
        assert "gen 7" in result.output

    def test_help_distinguishes_clean_boundaries(self) -> None:
        result = runner.invoke(app, ["checkpoint", "list", "--help"])
        assert result.exit_code == 0
        assert "clean boundary" in result.output
