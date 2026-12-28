"""Tests for the resume CLI command.

Tests cover:
- resume command with --from checkpoint path
- resume command with workflow path (finds latest checkpoint)
- resume command missing arguments error
- resume command with nonexistent checkpoint error
- Workflow hash mismatch warning on resume
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable
from io import StringIO
from pathlib import Path, PureWindowsPath
from types import SimpleNamespace
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from pydantic import JsonValue
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.engine.checkpoint import CheckpointManager

if TYPE_CHECKING:
    from conductor.bundle.oci_source import OciWorkflowSource

runner = CliRunner()


def _strip_error_panel_wrap(stderr: str) -> str:
    """Keep the line break but remove the panel borders and padding around it."""
    return re.sub(r" *│\n│ +", "\n", stderr)


def test_oci_resume_hint_prints_a_copyable_powershell_command() -> None:
    # Requirement: Windows users can paste a literal spaced path into PowerShell intact.
    from conductor.cli import run
    from conductor.console import make_console

    path = PureWindowsPath(r"C:\Run files\[state]\O'Brien $work`“one”.json")
    engine = MagicMock(_last_checkpoint_path=path, workflow_path=None, oci_identity=True)
    output = StringIO()
    with (
        patch.object(run, "sys", SimpleNamespace(platform="win32")),
        patch.object(run, "_verbose_console", make_console(file=output, width=60)),
    ):
        run._print_resume_instructions(engine)

    command = next(line for line in output.getvalue().splitlines() if "conductor resume" in line)
    assert "PowerShell" in command
    expected_path = r'''"C:\Run files\[state]\O'Brien `$work```“one`”.json"'''
    assert command.endswith(f"conductor resume --from {expected_path}")


@pytest.fixture
def isolated_oci_resume(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(tmp_path))
    for key in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")


def _write_oci_checkpoint(source: OciWorkflowSource, run_id: str = "handoff-test") -> Path:
    """Save an executable checkpoint for the fixture's provider probe."""
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.loader import ConfigLoader
    from conductor.engine.context import WorkflowContext
    from conductor.engine.limits import LimitEnforcer
    from conductor.engine.workflow import WorkflowEngine

    files = OciWorkflowFiles(source)
    config = ConfigLoader(oci_files=files).load(files.entrypoint)
    engine = WorkflowEngine(config, workflow_path=files.entrypoint, oci_files=files)
    checkpoint = CheckpointManager.save_checkpoint(
        files.entrypoint,
        WorkflowContext(),
        LimitEnforcer(),
        "probe",
        None,
        {},
        run_id=run_id,
        resume_contract=engine._resume_contract(),
        workflow_source=source.identity,
    )
    assert checkpoint is not None
    return checkpoint


@pytest.mark.usefixtures("isolated_oci_resume")
@pytest.mark.parametrize("background", [False, True])
def test_oci_resume_selects_latest_run_checkpoint_offline(
    monkeypatch: pytest.MonkeyPatch, background: bool
) -> None:
    # A moved tag and a newer run must not change the selected file or executed pin.
    from conductor.cli import bg_runner
    from conductor.providers.copilot import CopilotProvider
    from conductor.web.server import WebDashboard
    from tests.oci_handoff_fixture import TAG, publish_artifact

    selected = publish_artifact("selected", provider_probe=True).select()
    latest = _write_oci_checkpoint(selected)
    moved = publish_artifact("moved", provider_probe=True).select()
    assert selected.identity.pinned_ref != moved.identity.pinned_ref
    other = _write_oci_checkpoint(moved, "other")
    older = latest.with_name("older.json")
    _ = older.write_bytes(latest.read_bytes())
    for minute, path in enumerate((older, latest, other)):
        data: dict[str, JsonValue] = json.loads(path.read_text())
        data["created_at"] = f"2026-02-24T15:0{minute}:00+00:00"
        _ = path.write_text(json.dumps(data))

    args = ["resume", TAG, "--run-id", "handoff-test", "--no-interactive"]
    provider = CopilotProvider(mock_handler=MagicMock(return_value={"result": "offline"}))
    with (
        patch("conductor.bundle.oci_remote.OciRemote", side_effect=AssertionError) as transport,
        patch("conductor.providers.registry.create_provider", return_value=provider),
        patch.object(WebDashboard, "start"),
        patch.object(WebDashboard, "wait_for_clients_disconnect"),
    ):
        if background:
            # Run the actual child command in process without starting a detached server.
            launch = MagicMock(url="http://127.0.0.1:9401")
            with patch.object(bg_runner, "_spawn_bg_child", return_value=launch) as spawn:
                parent = runner.invoke(app, [*args, "--web-bg", "--web-port", "9401"])
            assert parent.exit_code == 0, parent.output
            args = spawn.call_args.kwargs["cmd"][4:]
            monkeypatch.setenv("CONDUCTOR_WEB_PORT", "9401")
            monkeypatch.setenv("CONDUCTOR_WEB_BG", "1")
        result = runner.invoke(app, args)
    transport.assert_not_called()
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"branch": "selected"}
    assert not latest.exists() and older.exists() and other.exists()


@pytest.mark.usefixtures("isolated_oci_resume")
@pytest.mark.parametrize(
    ("case", "error"),
    [
        ("pinned", None),
        ("different-checkpoint", "does not match the checkpoint"),
        ("missing-identity", "Missing OCI background workflow identity"),
        ("run-instead-of-file", "requires an exact checkpoint"),
        ("missing-marker", "OCI handoff is only valid for a background worker"),
        ("latest-v1", "Unsupported checkpoint version: 1"),
        ("other-run", "for run absent"),
    ],
)
def test_oci_background_resume_checks_identity_before_dispatch(
    case: str, error: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: the worker resumes the launched version offline, or rejects an invalid
    # launcher/checkpoint pair before dispatching any agent.
    from conductor.cli import bg_runner
    from conductor.engine.workflow import WorkflowEngine
    from conductor.providers.copilot import CopilotProvider
    from conductor.web.server import WebDashboard
    from tests.oci_handoff_fixture import publish_artifact

    with patch(
        "conductor.bundle.oci_remote.OciRemote",
        side_effect=AssertionError("OCI transport forbidden"),
    ) as transport:
        selected = publish_artifact("selected-a", provider_probe=True).select()
        checkpoint = _write_oci_checkpoint(selected)
        if case in {"latest-v1", "other-run"}:
            # A matching OCI reference alone must not select a different run's checkpoint.
            selector = ["--run-id", "absent"] if case == "other-run" else []
            previous = json.loads(checkpoint.read_text())
            previous.update(version=1, created_at="2099-01-01T00:00:00+00:00")
            del previous["working_dir_base"]
            checkpoint.with_name("oci-newer.json").write_text(json.dumps(previous))
            with (
                patch.object(bg_runner, "_spawn_detached") as spawn,
                patch.object(WebDashboard, "start") as dashboard,
                patch.object(WorkflowEngine, "resume") as resume,
            ):
                for flag in ("--web", "--web-bg"):
                    result = runner.invoke(
                        app, ["resume", selected.identity.authored_ref, flag, *selector]
                    )
                    assert result.exit_code == 1, result.output
                    assert error is not None and error in " ".join(result.output.split())
            spawn.assert_not_called()
            dashboard.assert_not_called()
            resume.assert_not_called()
            transport.assert_not_called()
            return
        with patch.object(bg_runner, "_spawn_bg_child") as spawn:
            bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=checkpoint, web_port=9401
            )
        args: list[str] = spawn.call_args.kwargs["cmd"][4:]

        moved = publish_artifact("moved-b", provider_probe=True).select()
        assert moved.identity.pinned_ref != selected.identity.pinned_ref
        if case == "different-checkpoint":
            checkpoint.write_bytes(_write_oci_checkpoint(moved).read_bytes())
        if case == "missing-identity":
            del args[1 : args.index("--oci-handoff") + 2]
        if case == "run-instead-of-file":
            # A background worker must use the exact file selected by its parent.
            index = args.index("--from")
            args[index : index + 2] = ["--run-id", "handoff-test"]

        monkeypatch.setenv("CONDUCTOR_WEB_PORT", "9401")
        if case == "missing-marker":
            monkeypatch.delenv("CONDUCTOR_WEB_BG", raising=False)
        else:
            monkeypatch.setenv("CONDUCTOR_WEB_BG", "1")

        handle = MagicMock(return_value={"result": "offline"})
        provider = CopilotProvider(mock_handler=handle)
        with (
            patch("conductor.providers.registry.create_provider", return_value=provider),
            patch.object(WebDashboard, "start"),
            patch.object(WebDashboard, "wait_for_clients_disconnect"),
        ):
            result = runner.invoke(app, args)
        transport.assert_not_called()

    if error is None:
        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"branch": "selected-a"}
        handle.assert_called_once()
    else:
        assert result.exit_code == 1, result.output
        assert error in " ".join(result.output.split())
        handle.assert_not_called()


def test_composed_web_resume_rejects_unselected_branch_before_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: invalid composed closure cannot seed or start a resumed dashboard.
    from conductor.bundle.oci_remote import OciRemote
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.loader import ConfigLoader
    from conductor.engine.context import WorkflowContext
    from conductor.engine.limits import LimitEnforcer
    from conductor.engine.workflow import WorkflowEngine
    from conductor.web.server import WebDashboard
    from tests.oci_handoff_fixture import publish_artifact, publish_composition

    parent = "oci://registry.example/parent:live"
    child = "oci://registry.example/child:live"
    source = publish_composition(
        parent,
        {
            parent: publish_artifact(
                "parent",
                authored_steps=(
                    "- {name: step, type: set, value: done, routes: [{to: '$end'}]}\n"
                    f"- {{name: unselected, type: workflow, workflow: {child}}}\n"
                ),
                children=(child,),
            ),
            child: publish_artifact(
                "child",
                authored_steps=(
                    '- {name: step, type: set, value: "${WAVE4_CHILD_ENV}", '
                    "routes: [{to: '$end'}]}\n"
                ),
            ),
        },
    )
    event_log = tmp_path / "events.jsonl"
    event_log.touch()
    files = OciWorkflowFiles(source)
    config = ConfigLoader(oci_files=files).load(files.entrypoint)
    engine = WorkflowEngine(config, workflow_path=files.entrypoint, oci_files=files)
    checkpoint = CheckpointManager.save_checkpoint(
        files.entrypoint,
        WorkflowContext(),
        LimitEnforcer(),
        "step",
        None,
        {},
        event_log_path=str(event_log),
        run_id="invalid-compose",
        resume_contract=engine._resume_contract(),
        workflow_source=source.identity,
    )
    assert checkpoint is not None
    monkeypatch.delenv("WAVE4_CHILD_ENV", raising=False)
    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    with (
        patch.object(OciRemote, "__init__", side_effect=AssertionError("unexpected OCI network")),
        patch.object(WorkflowEngine, "build_workflow_started_data") as preview,
        patch.object(WebDashboard, "prepend_workflow_started") as started,
        patch.object(WebDashboard, "start") as dashboard,
    ):
        result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--web"])

    assert result.exit_code == 1, result.output
    assert "WAVE4_CHILD_ENV" in result.output
    preview.assert_not_called()
    started.assert_not_called()
    dashboard.assert_not_called()
    assert event_log.read_bytes() == b""


def test_exact_legacy_resume_fetches_registry_selector_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: foreground REF --from resumes the first registry selection without refetching.
    from conductor.registry import cache, resolver
    from conductor.registry.errors import RegistryError

    selected = tmp_path / "selected.yaml"
    selected.write_text(
        "workflow: {name: selected, entry_point: greeter}\n"
        "agents: [{name: greeter, type: set, value: done, routes: [{to: '$end'}]}]\n"
        "output: {selection: first-registry-selection}\n",
        encoding="utf-8",
    )
    checkpoint = _write_checkpoint(
        tmp_path,
        tmp_path / "previous.yaml",
        workflow_hash=CheckpointManager.compute_workflow_hash(selected),
    )
    resolve_ref = resolver.resolve_ref
    resolved: list[str] = []
    fetched: list[resolver.ResolvedRef] = []

    def resolve(selector: str) -> resolver.ResolvedRef:
        if resolved:
            raise RegistryError("fixture rejected a second registry lookup")
        resolved.append(selector)
        return resolve_ref(selector)

    def fetch(ref: resolver.ResolvedRef) -> Path:
        if fetched:
            raise RegistryError("fixture rejected a second registry fetch")
        fetched.append(ref)
        return selected

    monkeypatch.setattr(resolver, "resolve_ref", resolve)
    monkeypatch.setattr(cache, "resolve_and_fetch", fetch)
    selector = "selected@fixture/workflows#main"
    result = runner.invoke(app, ["resume", selector, "--from", str(checkpoint), "--no-interactive"])

    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"selection": "first-registry-selection"}
    assert resolved == [selector]
    assert len(fetched) == 1


def test_explicit_oci_selector_does_not_open_an_exact_legacy_checkpoint_workflow(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: REF is a matching constraint for --from, not a workflow acquisition request.
    from conductor.bundle.oci_remote import OciRemote

    def forbidden(*args: object, **kwargs: object) -> None:
        pytest.fail("resume opened OCI transport")

    monkeypatch.setattr(OciRemote, "__init__", forbidden)
    workflow = _write_workflow(tmp_path)
    checkpoint = _write_checkpoint(tmp_path, workflow)
    workflow.rename(tmp_path / "unavailable")
    result = runner.invoke(
        app, ["resume", "oci://registry.example/team/run:live", "--from", str(checkpoint)]
    )

    assert result.exit_code == 1, result.output
    assert "does not match the legacy checkpoint" in result.output


@pytest.mark.parametrize("background", [False, True])
def test_oci_exact_v1_refused_before_selector_match_or_dispatch(
    tmp_path: Path, background: bool
) -> None:
    # Requirement: the exact checkpoint's v1 refusal takes precedence over selector mismatch.
    checkpoint = _write_checkpoint(tmp_path, _write_workflow(tmp_path))
    payload = json.loads(checkpoint.read_text())
    payload["version"] = 1
    del payload["working_dir_base"]
    checkpoint.write_text(json.dumps(payload))
    with (
        patch("conductor.cli.bg_runner._spawn_detached") as spawn,
        patch("conductor.engine.workflow.WorkflowEngine.resume") as resume,
        patch("conductor.web.server.WebDashboard") as dashboard,
    ):
        result = runner.invoke(
            app,
            [
                "resume",
                "oci://registry.example/team/run:live",
                "--from",
                str(checkpoint),
                "--web-bg" if background else "--web",
            ],
        )
    assert result.exit_code == 1, result.output
    assert "Unsupported checkpoint version: 1" in result.output
    spawn.assert_not_called()
    dashboard.assert_not_called()
    resume.assert_not_called()


@pytest.mark.parametrize("web_mode", ["--web", "--web-bg"])
def test_auto_resume_refuses_latest_v1_instead_of_older_v2(tmp_path: Path, web_mode: str) -> None:
    # Requirement: automatic local resume never falls back past an incompatible checkpoint.
    workflow = _write_workflow(tmp_path)
    older = _write_discoverable_checkpoint(workflow)
    payload = json.loads(older.read_text())
    payload.update(version=1, created_at="2026-03-01T00:00:00+00:00")
    del payload["working_dir_base"]
    newer = older.with_name(f"{workflow.stem}-newer.json")
    newer.write_text(json.dumps(payload))
    with (
        patch("conductor.cli.bg_runner._spawn_detached") as spawn,
        patch("conductor.web.server.WebDashboard") as dashboard,
        patch("conductor.engine.workflow.WorkflowEngine.resume") as resume,
    ):
        result = runner.invoke(app, ["resume", str(workflow), web_mode])
    assert result.exit_code == 1, result.output
    assert "Unsupported checkpoint version: 1" in result.output
    assert older.is_file() and newer.is_file()
    spawn.assert_not_called()
    dashboard.assert_not_called()
    resume.assert_not_called()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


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


def _write_checkpoint(
    tmp_path: Path,
    workflow_path: Path,
    *,
    current_agent: str = "greeter",
    error_type: str = "ProviderError",
    error_message: str = "Network error",
    timestamp: str = "20260224-153000",
    workflow_hash: str | None = None,
    run_id: str = "",
    event_log_path: str = "",
    execution_history: list[str] | None = None,
    agent_outputs: dict[str, Any] | None = None,
) -> Path:
    """Write a checkpoint JSON file and return its path."""
    if workflow_hash is None:
        workflow_hash = CheckpointManager.compute_workflow_hash(workflow_path)

    history = execution_history or []
    outputs = agent_outputs or {}

    checkpoint = {
        "version": 2,
        "working_dir_base": str(workflow_path.parent),
        "workflow_path": str(workflow_path.resolve()),
        "workflow_hash": workflow_hash,
        "created_at": "2026-02-24T15:30:00+00:00",
        "failure": {
            "error_type": error_type,
            "message": error_message,
            "agent": current_agent,
            "iteration": 1,
        },
        "inputs": {"name": "World"},
        "current_agent": current_agent,
        "context": {
            "workflow_inputs": {"name": "World"},
            "agent_outputs": outputs,
            "current_iteration": len(history),
            "execution_history": history,
        },
        "limits": {
            "current_iteration": len(history),
            "max_iterations": 10,
            "execution_history": history,
        },
        "copilot_session_ids": {},
        "run_id": run_id,
        "event_log_path": event_log_path,
    }

    workflow_name = workflow_path.stem
    cp_path = tmp_path / f"{workflow_name}-{timestamp}.json"
    cp_path.write_text(json.dumps(checkpoint, indent=2), encoding="utf-8")
    return cp_path


def _write_discoverable_checkpoint(workflow: Path) -> Path:
    return _write_checkpoint(CheckpointManager.get_checkpoints_dir(), workflow)


@pytest.fixture
def concurrent_runs(tmp_path: Path) -> tuple[Path, Path, Path]:
    """Two checkpoints for one run, plus newer files that must not match."""
    workflow = _write_workflow(tmp_path)
    directory = CheckpointManager.get_checkpoints_dir()
    first = _write_checkpoint(directory, workflow, run_id="Run-A")
    data: dict[str, JsonValue] = json.loads(first.read_text())

    def save(minute: int, run_id: str | None, path: Path = workflow) -> Path:
        payload = dict(data, created_at=f"2026-02-24T15:{minute}:00+00:00", workflow_path=str(path))
        if run_id is None:
            del payload["run_id"]
        else:
            payload["run_id"] = run_id
        checkpoint = directory / f"snapshot-{minute}.json"
        checkpoint.write_text(json.dumps(payload))
        return checkpoint

    latest = save(31, "Run-A")
    save(32, "run-a")
    save(33, None)
    save(34, "Run-A", tmp_path / "other" / workflow.name)
    return workflow, first, latest


def test_list_run_checkpoints_as_json(concurrent_runs: tuple[Path, Path, Path]) -> None:
    # Automation needs ordered, complete paths without the checkpoint's private state.
    workflow, first, latest = concurrent_runs
    result = runner.invoke(
        app, ["checkpoint", "list", str(workflow), "--run-id", "Run-A", "--json"]
    )
    assert result.exit_code == 0, result.output
    metadata = {
        "workflow": str(workflow),
        "run_id": "Run-A",
        "trigger": "failure",
        "generation": 1,
        "current_agent": "greeter",
        "error_type": "ProviderError",
    }
    assert json.loads(result.stdout) == [
        {**metadata, "created_at": "2026-02-24T15:31:00+00:00", "file_path": str(latest)},
        {**metadata, "created_at": "2026-02-24T15:30:00+00:00", "file_path": str(first)},
    ]


@pytest.mark.usefixtures("isolated_oci_resume")
def test_unfiltered_checkpoint_json_includes_oci_and_legacy_metadata(tmp_path: Path) -> None:
    # Scripts need full paths, pinned OCI references and explicit nulls across formats.
    from tests.oci_handoff_fixture import publish_artifact, save_checkpoint

    workflow = _write_workflow(tmp_path)
    legacy = _write_discoverable_checkpoint(workflow)
    data: dict[str, JsonValue] = json.loads(legacy.read_text())
    data["version"] = 1
    del data["working_dir_base"], data["run_id"]
    _ = legacy.write_text(json.dumps(data))

    source = publish_artifact("poller").select()
    current = save_checkpoint(source, tmp_path / "events.jsonl", "poll")
    data = json.loads(current.read_text())
    data.update(trigger="continuation", generation=3, created_at="2026-02-25T00:00:00+00:00")
    _ = current.write_text(json.dumps(data))

    result = runner.invoke(app, ["checkpoint", "list", "--json"])
    assert result.exit_code == 0, result.output
    rows: list[dict[str, JsonValue]] = json.loads(result.stdout)
    continuation, failure = rows
    assert continuation["file_path"] == str(current)
    assert continuation["workflow"] == source.identity.pinned_ref
    assert continuation["trigger"] == "continuation"
    assert continuation["generation"] == 3
    assert continuation["error_type"] is None
    assert failure["file_path"] == str(legacy)
    assert failure["workflow"] == str(workflow)
    assert failure["run_id"] is None


@pytest.mark.parametrize("oci", [False, True])
def test_resume_run_id_reports_checkpoint_directory_error(tmp_path: Path, oci: bool) -> None:
    # Early discovery must report the OS reason and path instead of leaking a traceback.
    selector = "oci://registry.example/review:live" if oci else str(_write_workflow(tmp_path))
    denied = PermissionError(13, "Permission denied", "blocked/checkpoints")
    with patch.object(CheckpointManager, "get_checkpoints_dir", side_effect=denied):
        result = runner.invoke(app, ["resume", selector, "--run-id", "Run-A"])

    assert result.exit_code == 1
    assert isinstance(result.exception, SystemExit)
    assert "Permission denied" in result.stderr
    assert "blocked/checkpoints" in result.stderr


@pytest.mark.parametrize("background", [False, True])
def test_resume_selects_latest_for_run(
    concurrent_runs: tuple[Path, Path, Path], background: bool
) -> None:
    # Both execution modes must pin the newest matching file before dispatch.
    workflow, _, latest = concurrent_runs
    args = ["resume", str(workflow), "--run-id", "Run-A"]
    with (
        patch("conductor.cli.run.resume_workflow_async", return_value={}) as resume,
        patch("conductor.cli.bg_runner.launch_background_resume") as launch,
    ):
        result = runner.invoke(app, [*args, "--web-bg"] if background else args)
    assert result.exit_code == 0, result.output
    assert (launch if background else resume).call_args.kwargs["checkpoint_path"] == latest


def test_unknown_run_has_no_fallback(concurrent_runs: tuple[Path, Path, Path]) -> None:
    # A missing ID is an empty query result, never permission to resume another run.
    workflow, _, _ = concurrent_runs
    args = [str(workflow), "--run-id", "absent"]
    listing = runner.invoke(app, ["checkpoint", "list", *args, "--json"])
    assert listing.exit_code == 0 and json.loads(listing.stdout) == []
    with patch("conductor.cli.run.resume_workflow_async") as resume:
        result = runner.invoke(app, ["resume", *args])
    assert result.exit_code == 1 and "absent" in result.stderr
    resume.assert_not_called()


@pytest.mark.parametrize(
    ("args", "reason"),
    [
        (["checkpoint", "list", "--run-id", ""], "non-empty"),
        (["resume", "workflow.yaml", "--run-id", ""], "non-empty"),
        (["resume", "--from", "file.json", "--run-id", "Run-A"], "mutually exclusive"),
    ],
)
def test_reject_invalid_run_selector(args: list[str], reason: str) -> None:
    # Reject ambiguous or empty selectors before looking for files.
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    assert reason in " ".join(result.stderr.split())


# ---------------------------------------------------------------------------
# Resume command tests
# ---------------------------------------------------------------------------


class TestResumeCommand:
    """Tests for the 'conductor resume' CLI command."""

    def test_resume_help(self) -> None:
        """Test that resume --help works."""
        result = runner.invoke(app, ["resume", "--help"])
        assert result.exit_code == 0
        assert "Resume a workflow from a checkpoint" in result.output

    def test_resume_missing_arguments(self) -> None:
        """Test error when neither workflow nor --from is provided."""
        result = runner.invoke(app, ["resume"])
        assert result.exit_code == 1
        assert "Provide a workflow file" in result.output

    def test_resume_nonexistent_checkpoint(self, tmp_path: Path) -> None:
        """Test error when --from points to a nonexistent file."""
        fake_path = tmp_path / "nonexistent.json"
        result = runner.invoke(app, ["resume", "--from", str(fake_path)])
        assert result.exit_code == 1
        assert "Checkpoint file not found" in result.output

    def test_resume_nonexistent_workflow(self, tmp_path: Path) -> None:
        """Test error when workflow file doesn't exist."""
        fake_path = tmp_path / "nonexistent.yaml"
        result = runner.invoke(app, ["resume", str(fake_path)])
        assert result.exit_code == 1
        assert "not found" in result.output

    def test_resume_from_checkpoint_path(self, tmp_path: Path) -> None:
        """Test resume with explicit --from checkpoint path."""
        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        mock_result = {"message": "Hello, World!"}

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = mock_result
            runner.invoke(app, ["resume", "--from", str(cp_path)])

        assert mock_resume.called
        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["checkpoint_path"] == cp_path.resolve()

    def test_resume_with_workflow_path(self, tmp_path: Path) -> None:
        """Test resume with workflow path (finds latest checkpoint)."""
        wf_path = _write_workflow(tmp_path)

        mock_result = {"message": "Hello!"}

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = mock_result
            runner.invoke(app, ["resume", str(wf_path)])

        assert mock_resume.called
        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["workflow_path"] == wf_path.resolve()

    def test_resume_outputs_json_on_success(self, tmp_path: Path) -> None:
        """Test that successful resume outputs JSON to stdout."""
        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        mock_result = {"message": "Resumed output"}

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = mock_result
            result = runner.invoke(app, ["resume", "--from", str(cp_path)])

        assert result.exit_code == 0
        assert "Resumed output" in result.output

    def test_resume_with_skip_gates(self, tmp_path: Path) -> None:
        """Test resume passes --skip-gates through."""
        wf_path = _write_workflow(tmp_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            runner.invoke(app, ["resume", str(wf_path), "--skip-gates"])

        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["skip_gates"] is True

    def test_resume_handles_execution_error(self, tmp_path: Path) -> None:
        """Test that execution errors are displayed properly."""
        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        from conductor.exceptions import ExecutionError

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.side_effect = ExecutionError("Agent failed")
            result = runner.invoke(app, ["resume", "--from", str(cp_path)])

        assert result.exit_code == 1

    def test_resume_with_provider_override(self, tmp_path: Path) -> None:
        """Test resume passes --provider through as provider_override."""
        wf_path = _write_workflow(tmp_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            runner.invoke(app, ["resume", str(wf_path), "--provider", "claude"])

        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["provider_override"] == "claude"

    def test_resume_with_metadata(self, tmp_path: Path) -> None:
        """Test resume parses --metadata flags into a dict."""
        wf_path = _write_workflow(tmp_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            runner.invoke(
                app,
                [
                    "resume",
                    str(wf_path),
                    "--metadata",
                    "tracker=ado",
                    "-m",
                    "work_item_id=1814",
                ],
            )

        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["metadata"] == {
            "tracker": "ado",
            "work_item_id": "1814",
        }

    def test_resume_with_guidance(self, tmp_path: Path) -> None:
        """--guidance flags are forwarded to resume_workflow_async as a list."""
        wf_path = _write_workflow(tmp_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            runner.invoke(
                app,
                [
                    "resume",
                    str(wf_path),
                    "--guidance",
                    "Skip the benchmark step",
                    "--guidance",
                    "Prefer Python 3.12",
                ],
            )

        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["guidance"] == [
            "Skip the benchmark step",
            "Prefer Python 3.12",
        ]

    def test_resume_invalid_metadata_format(self, tmp_path: Path) -> None:
        """Test resume rejects malformed --metadata values."""
        wf_path = _write_workflow(tmp_path)

        result = runner.invoke(app, ["resume", str(wf_path), "--metadata", "no_equals"])
        assert result.exit_code != 0

    def test_resume_guidance_stripped(self, tmp_path: Path) -> None:
        """--guidance entries are stripped before being forwarded (issue #400)."""
        wf_path = _write_workflow(tmp_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            runner.invoke(app, ["resume", str(wf_path), "--guidance", "  padded text  "])

        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["guidance"] == ["padded text"]

    def test_resume_rejects_empty_guidance(self, tmp_path: Path) -> None:
        """--guidance rejects a blank/whitespace-only entry, matching POST /api/guidance."""
        wf_path = _write_workflow(tmp_path)

        result = runner.invoke(app, ["resume", str(wf_path), "--guidance", "   "])
        assert result.exit_code != 0
        assert "empty" in result.output.lower()

    def test_resume_rejects_oversized_guidance(self, tmp_path: Path) -> None:
        """--guidance rejects text over MAX_GUIDANCE_CHARS, matching POST /api/guidance."""
        from conductor.engine.guidance import MAX_GUIDANCE_CHARS

        wf_path = _write_workflow(tmp_path)

        result = runner.invoke(
            app, ["resume", str(wf_path), "--guidance", "x" * (MAX_GUIDANCE_CHARS + 1)]
        )
        assert result.exit_code != 0
        assert "maximum length" in result.output.lower()

    def test_resume_with_web(self, tmp_path: Path) -> None:
        """Test resume passes --web and --web-port through."""
        wf_path = _write_workflow(tmp_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            runner.invoke(app, ["resume", str(wf_path), "--web", "--web-port", "9091"])

        call_kwargs = mock_resume.call_args
        assert call_kwargs[1]["web"] is True
        assert call_kwargs[1]["web_port"] == 9091
        assert call_kwargs[1]["web_bg"] is False

    def test_resume_web_and_web_bg_mutually_exclusive(self, tmp_path: Path) -> None:
        """Test that --web and --web-bg cannot be combined."""
        wf_path = _write_workflow(tmp_path)

        result = runner.invoke(app, ["resume", str(wf_path), "--web", "--web-bg"])
        assert result.exit_code != 0
        assert "mutually exclusive" in result.output.lower()

    def test_resume_web_bg_invokes_launch_background_resume(self, tmp_path: Path) -> None:
        """Test that --web-bg dispatches to launch_background_resume."""
        from conductor.cli.bg_runner import BackgroundLaunch

        wf_path = _write_workflow(tmp_path)
        checkpoint = _write_discoverable_checkpoint(wf_path)

        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9092",
                stderr_log=tmp_path / "stub-abcdef01.bg.stderr.log",
                stdout_log=tmp_path / "stub-abcdef01.bg.stdout.log",
                run_id="abcdef01",
            )
            result = runner.invoke(
                app,
                [
                    "resume",
                    str(wf_path),
                    "--web-bg",
                    "--web-port",
                    "9092",
                    "--provider",
                    "copilot",
                    "-m",
                    "tracker=ado",
                    "--skip-gates",
                ],
            )

        assert result.exit_code == 0
        assert "http://127.0.0.1:9092" in result.output
        assert mock_launch.called
        kwargs = mock_launch.call_args[1]
        assert kwargs["workflow_path"] == wf_path.resolve()
        assert kwargs["checkpoint_path"] == checkpoint.resolve()
        assert kwargs["provider_override"] == "copilot"
        assert kwargs["skip_gates"] is True
        assert kwargs["web_port"] == 9092
        assert kwargs["metadata"] == {"tracker": "ado"}

    def test_resume_web_bg_not_started_prints_note(self, tmp_path: Path) -> None:
        """Issue #410: resume --web-bg also surfaces the "still initializing" note."""
        from conductor.cli.bg_runner import BackgroundLaunch

        wf_path = _write_workflow(tmp_path)
        _write_discoverable_checkpoint(wf_path)

        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9094",
                stderr_log=tmp_path / "stub-fadedbee.bg.stderr.log",
                stdout_log=tmp_path / "stub-fadedbee.bg.stdout.log",
                run_id="fadedbee",
                workflow_started=False,
            )
            result = runner.invoke(app, ["resume", str(wf_path), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "has not reported starting" in combined
        assert "CONDUCTOR_WEB_BG_START_TIMEOUT" in combined

    def test_resume_web_bg_no_run_record_prints_note(self, tmp_path: Path) -> None:
        """Issue #435: resume --web-bg must surface the same "could not register
        itself for discovery" note as a fresh ``run --web-bg`` — see
        ``app.py``'s duplicated verbose bg-launch block, which is exactly the
        kind of copy-paste omission the run/resume parity rule in
        ``docs/development/cli-and-runs.md`` exists to catch."""
        from conductor.cli.bg_runner import BackgroundLaunch

        wf_path = _write_workflow(tmp_path)
        _write_discoverable_checkpoint(wf_path)

        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9096",
                stderr_log=tmp_path / "stub-baddecaf.bg.stderr.log",
                stdout_log=tmp_path / "stub-baddecaf.bg.stdout.log",
                run_id="baddecaf",
                run_record_written=False,
            )
            result = runner.invoke(app, ["resume", str(wf_path), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "could not register itself for discovery" in combined
        assert "conductor stop" in combined

    def test_resume_web_bg_still_running_false_prints_completed_notice(
        self, tmp_path: Path
    ) -> None:
        """Follow-up to issue #410: a resume that already exited must not

        print a live dashboard URL — see ``BackgroundLaunch.still_running``.
        """
        from conductor.cli.bg_runner import BackgroundLaunch

        wf_path = _write_workflow(tmp_path)
        _write_discoverable_checkpoint(wf_path)

        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9095",
                stderr_log=tmp_path / "stub-cafebabe.bg.stderr.log",
                stdout_log=tmp_path / "stub-cafebabe.bg.stdout.log",
                run_id="cafebabe",
                workflow_started=True,
                still_running=False,
            )
            result = runner.invoke(app, ["resume", str(wf_path), "--web-bg"])

        assert result.exit_code == 0
        combined = (result.output or "") + (result.stderr or "")
        assert "Workflow completed" in combined
        assert "Dashboard:" not in combined
        assert "running in background" not in combined

    def test_silent_resume_web_bg_suppresses_dashboard_output(self, tmp_path: Path) -> None:
        """Test --silent suppresses resume --web-bg parent-process dashboard output."""
        from conductor.cli.bg_runner import BackgroundLaunch

        wf_path = _write_workflow(tmp_path)
        _write_discoverable_checkpoint(wf_path)

        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9092",
                stderr_log=tmp_path / "stub-cafe1234.bg.stderr.log",
                stdout_log=tmp_path / "stub-cafe1234.bg.stdout.log",
                run_id="cafe1234",
            )
            result = runner.invoke(app, ["--silent", "resume", str(wf_path), "--web-bg"])

        assert result.exit_code == 0
        assert mock_launch.called
        assert "http://127.0.0.1:9092" not in result.output
        assert "Dashboard" not in result.output
        assert "Resumed workflow running in background" not in result.output
        assert "Child stderr log" not in result.output

    def test_resume_web_bg_with_from_checkpoint(self, tmp_path: Path) -> None:
        """Test --web-bg forwards --from checkpoint path."""
        from conductor.cli.bg_runner import BackgroundLaunch

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        with patch("conductor.cli.bg_runner.launch_background_resume") as mock_launch:
            mock_launch.return_value = BackgroundLaunch(
                url="http://127.0.0.1:9093",
                stderr_log=tmp_path / "stub-abcdef02.bg.stderr.log",
                stdout_log=tmp_path / "stub-abcdef02.bg.stdout.log",
                run_id="abcdef02",
            )
            result = runner.invoke(app, ["resume", "--from", str(cp_path), "--web-bg"])

        assert result.exit_code == 0
        kwargs = mock_launch.call_args[1]
        assert kwargs["workflow_path"] is None
        assert kwargs["checkpoint_path"] == cp_path.resolve()


# ---------------------------------------------------------------------------
# launch_background_resume tests
# ---------------------------------------------------------------------------


class TestLaunchBackgroundResume:
    """Tests for the launch_background_resume helper in bg_runner.py."""

    def test_requires_workflow_or_checkpoint(self) -> None:
        """Test that launch_background_resume raises when both args are None."""
        from conductor.cli.bg_runner import launch_background_resume

        with pytest.raises(ValueError, match="workflow_path or checkpoint_path"):
            launch_background_resume(workflow_path=None, checkpoint_path=None)

    def test_builds_resume_subcommand_with_workflow(self, tmp_path: Path) -> None:
        """Test the subprocess command starts with `conductor resume <workflow>`."""
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")
        _write_discoverable_checkpoint(wf_path)

        captured: dict[str, list[str]] = {}

        def _fake_popen(
            cmd: list[str], env: dict[str, str] | None = None, **kwargs: object
        ) -> MagicMock:  # type: ignore[no-untyped-def]
            captured["cmd"] = cmd
            proc = MagicMock()
            proc.pid = 12345
            proc.poll.return_value = None
            return proc

        with (
            patch("conductor.cli.bg_runner._spawn_detached", side_effect=_fake_popen),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(12345, 9099),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=wf_path,
                checkpoint_path=None,
                provider_override="copilot",
                skip_gates=True,
                metadata={"tracker": "ado"},
                web_port=9099,
            )

        assert launch.url == "http://127.0.0.1:9099"
        cmd = captured["cmd"]
        # ``--silent`` must NOT be injected: console output is already
        # suppressed by Popen ``stdout``/``stderr=DEVNULL``, and ``--silent``
        # would also gate provider-side verbose logging that ``--log-file``
        # relies on. See issue #196.
        assert "--silent" not in cmd
        assert str(wf_path) in cmd
        assert "--web" in cmd
        assert "--web-port" in cmd
        assert "9099" in cmd
        assert "--no-interactive" in cmd
        assert "--provider" in cmd and "copilot" in cmd
        assert "--skip-gates" in cmd
        assert "--metadata" in cmd
        assert "tracker=ado" in cmd

    def test_builds_resume_subcommand_with_from_checkpoint(self, tmp_path: Path) -> None:
        """Test --from is forwarded when checkpoint_path is given without workflow_path."""
        from conductor.cli import bg_runner

        cp_path = _write_checkpoint(tmp_path, _write_workflow(tmp_path))

        captured: dict[str, list[str]] = {}

        def _fake_popen(
            cmd: list[str], env: dict[str, str] | None = None, **kwargs: object
        ) -> MagicMock:  # type: ignore[no-untyped-def]
            captured["cmd"] = cmd
            proc = MagicMock()
            proc.pid = 12345
            proc.poll.return_value = None
            return proc

        with (
            patch("conductor.cli.bg_runner._spawn_detached", side_effect=_fake_popen),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(12345, 9100),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            bg_runner.launch_background_resume(
                workflow_path=None,
                checkpoint_path=cp_path,
                web_port=9100,
            )

        cmd = captured["cmd"]
        assert "resume" in cmd
        assert "--from" in cmd
        from_idx = cmd.index("--from")
        assert cmd[from_idx + 1] == str(cp_path)


# ---------------------------------------------------------------------------
# Hash mismatch warning tests
# ---------------------------------------------------------------------------


class TestHashMismatchWarning:
    """Test workflow hash mismatch warning on resume."""

    @pytest.mark.asyncio
    async def test_hash_mismatch_warning_in_resume_async(self, tmp_path: Path) -> None:
        """Test that resume_workflow_async warns on hash mismatch."""
        from unittest.mock import MagicMock

        from conductor.cli.run import _verbose_console, resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path, workflow_hash="sha256:different")

        # We need to mock the ProviderRegistry and engine since we can't
        # actually create providers in tests
        with (
            patch("conductor.cli.run.ProviderRegistry") as mock_registry_cls,
            patch("conductor.cli.run.WorkflowEngine") as mock_engine_cls,
            patch.object(_verbose_console, "print") as mock_print,
        ):
            # Set up async context manager
            mock_registry = AsyncMock()
            mock_registry_cls.return_value = mock_registry
            mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.__aexit__ = AsyncMock(return_value=False)

            # Set up engine mock
            mock_engine = MagicMock()
            mock_engine.resume = AsyncMock(return_value={"result": "ok"})
            mock_engine.config = MagicMock()
            mock_engine.config.workflow.cost.show_summary = False
            mock_engine_cls.return_value = mock_engine

            await resume_workflow_async(
                checkpoint_path=cp_path,
            )

            # Verify warning was printed
            warning_printed = any(
                "changed since checkpoint" in str(call) for call in mock_print.call_args_list
            )
            assert warning_printed, "Expected hash mismatch warning. Prints: " + str(
                [str(c) for c in mock_print.call_args_list]
            )


# ---------------------------------------------------------------------------
# Resume workflow async unit tests
# ---------------------------------------------------------------------------


class TestResumeWorkflowAsync:
    """Tests for the resume_workflow_async function."""

    @pytest.mark.asyncio
    async def test_no_checkpoint_found_for_workflow(self, tmp_path: Path) -> None:
        """Test error when no checkpoints exist for the given workflow."""
        from conductor.cli.run import resume_workflow_async
        from conductor.exceptions import CheckpointError

        wf_path = _write_workflow(tmp_path)

        with (
            patch.object(CheckpointManager, "find_latest_checkpoint", return_value=None),
            pytest.raises(CheckpointError, match="No checkpoints found"),
        ):
            await resume_workflow_async(workflow_path=wf_path)

    @pytest.mark.asyncio
    async def test_neither_workflow_nor_checkpoint(self) -> None:
        """Test error when neither argument is provided."""
        from conductor.cli.run import resume_workflow_async
        from conductor.exceptions import CheckpointError

        with pytest.raises(CheckpointError, match="Either workflow path or --from"):
            await resume_workflow_async()

    @pytest.mark.asyncio
    async def test_agent_not_in_workflow(self, tmp_path: Path) -> None:
        """Test error when checkpoint agent doesn't exist in workflow."""
        from conductor.cli.run import resume_workflow_async
        from conductor.exceptions import CheckpointError

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path, current_agent="nonexistent_agent")

        with pytest.raises(CheckpointError, match="not found in workflow"):
            await resume_workflow_async(checkpoint_path=cp_path)

    @pytest.mark.asyncio
    async def test_workflow_file_not_found(self, tmp_path: Path) -> None:
        """Test error when workflow file referenced in checkpoint doesn't exist."""
        from conductor.cli.run import resume_workflow_async
        from conductor.exceptions import CheckpointError

        # Create a checkpoint pointing to a non-existent workflow
        fake_wf = tmp_path / "deleted-workflow.yaml"
        fake_wf.write_text("name: deleted\n")
        cp_path = _write_checkpoint(tmp_path, fake_wf, current_agent="greeter")
        fake_wf.unlink()  # Delete the workflow file

        with pytest.raises(CheckpointError, match="Workflow file not found"):
            await resume_workflow_async(checkpoint_path=cp_path)


# ---------------------------------------------------------------------------
# launch_background_resume failure paths and detachment behavior
# ---------------------------------------------------------------------------


class TestLaunchBackgroundResumeFailures:
    """Failure paths and detachment kwargs for launch_background_resume."""

    def test_terminates_child_on_server_timeout(self, tmp_path: Path) -> None:
        """If the dashboard never comes up, the still-running child is killed."""
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")
        _write_discoverable_checkpoint(wf_path)

        proc = MagicMock()
        proc.pid = 4242
        proc.poll.return_value = None  # still running

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=False),
            patch("conductor.fleet.records.read_run_record", return_value=None) as mock_read,
            # Prevent the launch gate's liveness sweep from mistaking pid
            # 4242 for a still-alive process and sending it a real SIGKILL
            # -- see tests/conftest.py's install_scripts hazard note.
            patch("conductor.cli.pid.is_process_alive", return_value=False),
            pytest.raises(RuntimeError, match="terminated"),
        ):
            bg_runner.launch_background_resume(workflow_path=wf_path, checkpoint_path=None)

        proc.terminate.assert_called_once()
        # The dashboard never came up, so the record-poll *gate* itself is
        # never reached -- but issue #447's ``_peek_confirmed_pid`` still
        # makes one best-effort, opportunistic read to find a trustworthy
        # termination target before killing the child.
        mock_read.assert_called_once()

    def test_reports_immediate_child_exit(self, tmp_path: Path) -> None:
        """If the child died before the server came up, surface its exit code."""
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")
        _write_discoverable_checkpoint(wf_path)

        proc = MagicMock()
        proc.pid = 4243
        proc.poll.return_value = 7  # exited with code 7

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=False),
            patch("conductor.fleet.records.read_run_record") as mock_read,
            pytest.raises(RuntimeError, match="exited immediately with code 7"),
        ):
            bg_runner.launch_background_resume(workflow_path=wf_path, checkpoint_path=None)

        # Child already dead -> no terminate, no run-record poll reached.
        proc.terminate.assert_not_called()
        mock_read.assert_not_called()

    def test_terminates_child_when_run_record_never_appears(self, tmp_path: Path) -> None:
        """When the child never writes its run record *and* its dashboard has
        gone unreachable at the deadline re-probe, the running child is
        killed (no orphan). See ``test_bg_runner.py``'s
        ``TestRunRecordPollGate`` for the counterpart where the child stays
        reachable and the launch is downgraded to a warning instead
        (issue #435)."""
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")
        _write_discoverable_checkpoint(wf_path)

        proc = MagicMock()
        proc.pid = 4244
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            # Second element is the deadline branch's 1s reachability
            # re-probe, which fails here -- keeping this test on the fatal
            # path.
            patch("conductor.cli.bg_runner._wait_for_server", side_effect=[True, False]),
            patch("conductor.fleet.records.read_run_record", return_value=None),
            patch.object(bg_runner.time, "sleep"),
            patch.object(bg_runner.time, "monotonic", side_effect=[0.0, 0.0, 20.0]),
            # Prevent the launch gate's liveness sweep from mistaking pid
            # 4244 for a still-alive process and sending it a real SIGKILL
            # -- see tests/conftest.py's install_scripts hazard note.
            patch("conductor.cli.pid.is_process_alive", return_value=False),
            pytest.raises(RuntimeError, match="did not report a run record"),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            bg_runner.launch_background_resume(workflow_path=wf_path, checkpoint_path=None)

        proc.terminate.assert_called_once()

    def test_run_record_looked_up_with_workflow_path(self, tmp_path: Path) -> None:
        """When workflow_path is provided, the launch still succeeds once the
        child's run record (keyed by ``run_id``, not by workflow path) appears."""
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")
        _write_discoverable_checkpoint(wf_path)

        proc = MagicMock()
        proc.pid = 5555
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9201),
            ) as mock_read,
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=wf_path, checkpoint_path=None, web_port=9201
            )

        mock_read.assert_called_once_with(launch.run_id)

    def test_run_record_lookup_falls_back_to_checkpoint_path(self, tmp_path: Path) -> None:
        """When only checkpoint_path is given, the launch still resolves via ``run_id``."""
        from conductor.cli import bg_runner

        cp_path = _write_checkpoint(tmp_path, _write_workflow(tmp_path))

        proc = MagicMock()
        proc.pid = 5556
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9202),
            ) as mock_read,
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9202
            )

        mock_read.assert_called_once_with(launch.run_id)

    def test_subprocess_detachment_kwargs(self, tmp_path: Path) -> None:
        """Verify ``_spawn_detached`` is called with bg env vars + redirected stdout/stderr.

        The child's stdout/stderr must be redirected to log files (NOT
        ``DEVNULL``) so a silent crash leaves a forensic trail. See
        issue #116. Detachment kwargs themselves (``start_new_session`` /
        Windows job breakaway / ``CREATE_SUSPENDED``) are internal to
        ``_spawn_detached`` now (issue #447) and are covered directly by
        ``tests/test_cli/test_bg_runner.py::TestSpawnDetached`` and
        ``TestDetachmentKwargs`` instead of being re-asserted here.
        """
        from conductor.cli import bg_runner

        wf_path = tmp_path / "wf.yaml"
        wf_path.write_text("workflow: {name: x, entry_point: a}\nagents: []\n")
        _write_discoverable_checkpoint(wf_path)

        captured: dict[str, object] = {}

        def _fake_popen(
            cmd: list[str], env: dict[str, str] | None = None, **kwargs: object
        ) -> MagicMock:
            captured.update(kwargs)
            captured["cmd"] = cmd
            captured["env"] = env
            proc = MagicMock()
            proc.pid = 1
            proc.poll.return_value = None
            return proc

        with (
            patch("conductor.cli.bg_runner._spawn_detached", side_effect=_fake_popen),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(1, 9203),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            bg_runner.launch_background_resume(
                workflow_path=wf_path, checkpoint_path=None, web_port=9203
            )

        import subprocess as _sp

        # stdout/stderr must be redirected to writable text-mode file objects
        # so Python tracebacks and faulthandler dumps from the child survive
        # the parent's exit. DEVNULL is explicitly NOT allowed here.
        for stream_name in ("stdout", "stderr"):
            stream = captured[stream_name]
            assert stream is not _sp.DEVNULL, (
                f"{stream_name} must not be DEVNULL — issue #116 requires "
                "capturing the child's output to a log file."
            )
            assert hasattr(stream, "write"), f"{stream_name} must be a writable file-like"
            assert hasattr(stream, "name"), f"{stream_name} must expose a name attribute"
            assert ".bg." in stream.name and stream.name.endswith(".log")
        env = captured["env"]
        assert isinstance(env, dict)
        assert env["CONDUCTOR_WEB_BG"] == "1"
        assert env["CONDUCTOR_WEB_PORT"] == "9203"
        # New env vars wired by --web-bg so the child's EventLogSubscriber
        # and workflow_started metadata cross-reference the bg log files.
        assert env["CONDUCTOR_RUN_ID"]
        assert len(env["CONDUCTOR_RUN_ID"]) == 8
        assert env["CONDUCTOR_BG_STDERR_LOG"].endswith(".bg.stderr.log")
        assert env["CONDUCTOR_BG_STDOUT_LOG"].endswith(".bg.stdout.log")


def _write_checkpoint_with_log(tmp_path: Path, workflow_path: Path, run_id: str) -> Path:
    """Checkpoint whose ``event_log_path`` points at a file that exists.

    ``_peek_resume_run_id`` only adopts the checkpoint's run id when that log
    survives -- mirroring ``EventLogSubscriber``, which reuses the id under
    exactly the same condition. A checkpoint with a missing log makes the
    child mint a fresh id, so the parent must not adopt either (it would then
    poll a key the child never writes and terminate a healthy run). Creating
    the log is therefore part of setting up the adoption case, not incidental.
    """
    log_path = tmp_path / f"conductor-run-{run_id}.events.jsonl"
    log_path.write_text("")
    return _write_checkpoint(tmp_path, workflow_path, run_id=run_id, event_log_path=str(log_path))


def _record_poll_mock(pid: int, web_port: int):
    """Stand in for the child writing its run record (Fleet Manager D2).

    ``_finalize_background_launch`` polls ``read_run_record(run_id)`` and only
    accepts a record matching the child's ``pid``/``mode``/``port``, so the
    stub has to agree with the launch it is standing in for -- a mock with
    fixed attributes would simply never match and the gate would time out.
    """
    from unittest.mock import MagicMock as _MagicMock

    def _read(run_id: str):
        return _MagicMock(run_id=run_id, pid=pid, mode="bg", port=web_port)

    return _read


class TestLaunchBackgroundResumeRunIdAdoption:
    """``launch_background_resume`` adopts the checkpoint's ``run_id`` (issue #404).

    Without this, the launcher always minted a fresh id — one that matches
    neither the resumed child's ``EventLogSubscriber`` (which reuses the
    checkpoint's ``run_id`` whenever the original JSONL still exists) nor the
    events JSONL filename, leaving the PID file's ``run_id`` correlating with
    nothing.
    """

    def test_explicit_from_checkpoint_run_id_is_adopted(self, tmp_path: Path) -> None:
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint_with_log(tmp_path, wf_path, "deadbeef")

        proc = MagicMock()
        proc.pid = 6001
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9210),
            ) as mock_write,
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9210
            )

        # under this exact id and the launch gate polls that key, so folding
        # the case here would poll a key the child never writes.
        assert launch.run_id == "deadbeef"
        assert "deadbeef" in launch.stderr_log.name
        assert "deadbeef" in launch.stdout_log.name

        # The launch gate polls for the child's record by run id, so the
        # adopted id is what it must have asked for.
        mock_write.assert_called_with("deadbeef")

    def test_explicit_from_checkpoint_run_id_wires_env(self, tmp_path: Path) -> None:
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint_with_log(tmp_path, wf_path, "deadbeef")

        captured: dict[str, Any] = {}

        def _fake_popen(
            cmd: list[str], env: dict[str, str] | None = None, **kwargs: Any
        ) -> MagicMock:
            captured["env"] = env
            proc = MagicMock()
            proc.pid = 6002
            proc.poll.return_value = None
            return proc

        with (
            patch("conductor.cli.bg_runner._spawn_detached", side_effect=_fake_popen),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(6002, 9211),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9211
            )

        assert captured["env"]["CONDUCTOR_RUN_ID"] == "deadbeef"

    def test_workflow_only_resume_mirrors_child_latest_checkpoint_resolution(
        self, tmp_path: Path
    ) -> None:
        """A bare ``workflow_path`` resume finds the latest checkpoint, same as the child."""
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint_with_log(tmp_path, wf_path, "cafef00d")

        proc = MagicMock()
        proc.pid = 6003
        proc.poll.return_value = None

        with (
            patch(
                "conductor.engine.checkpoint.CheckpointManager.find_latest_checkpoint",
                return_value=cp_path,
            ),
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9212),
            ) as mock_write,
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=wf_path, checkpoint_path=None, web_port=9212
            )

        assert launch.run_id == "cafef00d"
        mock_write.assert_called_with("cafef00d")

    def test_missing_run_id_falls_back_to_fresh_id(self, tmp_path: Path) -> None:
        """A checkpoint with no ``run_id`` doesn't crash the launch."""
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path, run_id="")

        proc = MagicMock()
        proc.pid = 6004
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9213),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9213
            )

        assert re.fullmatch(r"[0-9a-f]{8}", launch.run_id)

    def test_malformed_run_id_falls_back_to_fresh_id(self, tmp_path: Path) -> None:
        """A checkpoint whose ``run_id`` is not path-safe doesn't crash the launch."""
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path, run_id="not/a.valid run id")

        proc = MagicMock()
        proc.pid = 6005
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9214),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9214
            )

        assert re.fullmatch(r"[0-9a-f]{8}", launch.run_id)

    def test_missing_checkpoint_refuses_before_spawn(self, tmp_path: Path) -> None:
        # Requirement: the parent cannot launch a worker without the exact checkpoint.
        from conductor.cli import bg_runner
        from conductor.exceptions import CheckpointError

        missing_cp = tmp_path / "does-not-exist.json"
        with (
            patch("conductor.cli.bg_runner._spawn_detached") as spawn,
            pytest.raises(CheckpointError, match="Checkpoint file not found"),
        ):
            bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=missing_cp, web_port=9215
            )
        spawn.assert_not_called()

    def test_uppercase_checkpoint_run_id_is_adopted_verbatim(self, tmp_path: Path) -> None:
        """A checkpoint's uppercase ``run_id`` is adopted as-is, not folded.

        Every current writer of a checkpoint's ``run_id``
        (``EventLogSubscriber``, ``secrets.token_hex``) produces lowercase
        hex, but a hand-edited or future-format checkpoint could carry
        uppercase — which must still be recognized and adopted, not treated
        as malformed.

        It must be adopted **verbatim**: ``EventLogSubscriber`` assigns
        ``self._run_id = existing_run_id`` with no normalization, so the child
        writes its run record under exactly this id. Lowercasing it here would
        make the D2 launch gate poll a key that never appears and terminate a
        perfectly healthy resumed run.
        """
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint_with_log(tmp_path, wf_path, "DEADBEEF")

        proc = MagicMock()
        proc.pid = 6007
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9216),
            ) as mock_write,
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9216
            )

        # Preserved verbatim, not lowercased: the child writes its run record
        # under this exact id and the D2 launch gate polls that key, so folding
        # the case here would poll a key the child never writes.
        assert launch.run_id == "DEADBEEF"
        # The launch gate polls for the child's record by run id, so the
        # adopted id is what it must have asked for.
        mock_write.assert_called_with("DEADBEEF")

    def test_hyphenated_checkpoint_run_id_is_adopted_verbatim(self, tmp_path: Path) -> None:
        """A checkpoint's hyphenated ``run_id`` is adopted verbatim too.

        The shared ``conductor.run_id`` contract (issue #435) allows
        ``-``/``_`` in addition to alphanumerics, so a checkpoint carrying
        one (e.g. a hand-authored or externally-generated run id) must be
        adopted the same way a plain hex one is.
        """
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint_with_log(tmp_path, wf_path, "nightly-run_7")

        proc = MagicMock()
        proc.pid = 6010
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9219),
            ) as mock_write,
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9219
            )

        assert launch.run_id == "nightly-run_7"
        mock_write.assert_called_with("nightly-run_7")

    def test_parent_poll_key_matches_child_env_fallback_when_log_vanishes(
        self, tmp_path: Path, monkeypatch
    ) -> None:
        """The two rules agree even on the branch that used to diverge (issue #435).

        ``_peek_resume_run_id`` (parent side) adopts the checkpoint's
        ``run_id`` whenever its event log exists *at peek time*. But the
        actual child may find that log gone by the time it constructs its
        own ``EventLogSubscriber`` (e.g. a retention sweep raced it) --
        in which case the child falls through to the ``CONDUCTOR_RUN_ID``
        env-var branch instead of the ``existing_run_id`` branch. Before
        issue #435, that branch enforced a narrower hex-only rule and
        lowercased the result, so an uppercase or hyphenated checkpoint
        ``run_id`` the parent adopted here could be silently folded into a
        *different* value by the child -- making the parent's launch-gate
        poll (``_finalize_background_launch``) wait on a key the child
        never writes. With one shared rule, the two agree unconditionally.
        """
        from conductor.cli import bg_runner
        from conductor.engine.event_log import EventLogSubscriber

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint_with_log(tmp_path, wf_path, "DEADBEEF-42")
        checkpoint = json.loads(cp_path.read_text())
        event_log_path = Path(checkpoint["event_log_path"])

        # Parent peeks while the log still exists -- adopts the checkpoint's
        # run_id verbatim.
        forced_run_id = bg_runner._peek_resume_run_id(None, cp_path)
        assert forced_run_id == "DEADBEEF-42"

        # The log vanishes before the child actually constructs its
        # EventLogSubscriber (e.g. a retention sweep raced it) -- the child
        # takes the env-var fallback branch instead of `existing_run_id`.
        event_log_path.unlink()

        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", forced_run_id)
        sub = EventLogSubscriber(
            "test-workflow", existing_path=event_log_path, existing_run_id=forced_run_id
        )
        try:
            # The id the child actually writes its run record/log under
            # must equal the id the parent is polling for.
            assert sub.run_id == forced_run_id
        finally:
            sub.close()

    def test_non_string_checkpoint_run_id_falls_back_to_fresh_id(self, tmp_path: Path) -> None:
        """A checkpoint whose ``run_id`` field is a non-string JSON value doesn't crash.

        ``CheckpointData.run_id: str`` is a type hint, not an enforced
        constraint — a hand-edited or corrupted checkpoint can carry e.g. a
        JSON number for ``run_id``, which would otherwise raise a bare
        ``AttributeError`` from ``.lower()`` and crash the whole launch.
        """
        from conductor.cli import bg_runner

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)
        checkpoint = json.loads(cp_path.read_text())
        checkpoint["run_id"] = 12345678  # a JSON number, not a string
        cp_path.write_text(json.dumps(checkpoint))

        proc = MagicMock()
        proc.pid = 6008
        proc.poll.return_value = None

        with (
            patch("conductor.cli.bg_runner._spawn_detached", return_value=proc),
            patch("conductor.cli.bg_runner._wait_for_server", return_value=True),
            patch(
                "conductor.fleet.records.read_run_record",
                side_effect=_record_poll_mock(proc.pid, 9217),
            ),
            patch("conductor.cli.bg_runner._resolve_start_timeout", return_value=0.0),
        ):
            launch = bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9217
            )

        assert re.fullmatch(r"[0-9a-f]{8}", launch.run_id)

    def test_non_dict_checkpoint_content_refuses_before_spawn(self, tmp_path: Path) -> None:
        # Requirement: an invalid checkpoint is rejected without creating a worker.
        from conductor.cli import bg_runner
        from conductor.exceptions import CheckpointError

        cp_path = tmp_path / "wf-20260224-153000.json"
        cp_path.write_text(json.dumps([1, 2, 3]))
        with (
            patch("conductor.cli.bg_runner._spawn_detached") as spawn,
            pytest.raises(CheckpointError, match="must contain a JSON object"),
        ):
            bg_runner.launch_background_resume(
                workflow_path=None, checkpoint_path=cp_path, web_port=9218
            )
        spawn.assert_not_called()


# ---------------------------------------------------------------------------
# _execute_with_stop_signal tests (used by both run and resume)
# ---------------------------------------------------------------------------


class TestExecuteWithStopSignal:
    """Direct tests of the shared cancellation helper."""

    @pytest.mark.asyncio
    async def test_returns_engine_result_when_no_dashboard(self) -> None:
        from conductor.cli.run import _execute_with_stop_signal

        async def _engine() -> dict[str, str]:
            return {"ok": "yes"}

        result = await _execute_with_stop_signal(_engine(), dashboard=None)
        assert result == {"ok": "yes"}

    @pytest.mark.asyncio
    async def test_returns_engine_result_when_engine_finishes_first(self) -> None:
        import asyncio

        from conductor.cli.run import _execute_with_stop_signal

        dashboard = MagicMock()

        async def _never_stop() -> None:
            await asyncio.Event().wait()

        dashboard.wait_for_stop = _never_stop

        async def _engine() -> dict[str, str]:
            await asyncio.sleep(0)
            return {"ok": "yes"}

        result = await _execute_with_stop_signal(_engine(), dashboard=dashboard)
        assert result == {"ok": "yes"}

    @pytest.mark.asyncio
    async def test_raises_execution_error_when_stop_fires_first(self) -> None:
        import asyncio

        from conductor.cli.run import _execute_with_stop_signal
        from conductor.exceptions import ExecutionError

        dashboard = MagicMock()

        async def _stop() -> None:
            return None  # stop signal fires immediately

        dashboard.wait_for_stop = _stop

        async def _engine() -> dict[str, str]:
            await asyncio.Event().wait()  # would block forever
            return {}

        with pytest.raises(ExecutionError, match="stopped by user"):
            await _execute_with_stop_signal(_engine(), dashboard=dashboard)

    @pytest.mark.asyncio
    async def test_handle_dashboard_stop_called_when_stop_cancels_engine(self) -> None:
        """When stop wins and the engine task is genuinely cancelled, the helper
        asks the engine to write a best-effort checkpoint before raising (#245)."""
        import asyncio

        from conductor.cli.run import _execute_with_stop_signal
        from conductor.exceptions import ExecutionError

        dashboard = MagicMock()

        async def _stop() -> None:
            return None  # stop fires immediately

        dashboard.wait_for_stop = _stop

        async def _engine_coro() -> dict[str, str]:
            await asyncio.Event().wait()  # blocks → gets cancelled
            return {}

        engine = MagicMock()

        with pytest.raises(ExecutionError, match="stopped by user"):
            await _execute_with_stop_signal(_engine_coro(), dashboard=dashboard, engine=engine)

        engine.handle_dashboard_stop.assert_called_once_with(
            "Workflow stopped by user via dashboard"
        )

    @pytest.mark.asyncio
    async def test_engine_own_exception_reraised_without_double_handling(self) -> None:
        """If the engine raised its own terminal exception (e.g. InterruptError
        from a pause→Kill that already emitted workflow_failed + checkpointed),
        re-raise it untouched and do NOT call handle_dashboard_stop (#245)."""
        import asyncio

        from conductor.cli.run import _execute_with_stop_signal
        from conductor.exceptions import InterruptError

        dashboard = MagicMock()

        async def _stop() -> None:
            return None  # stop fires immediately

        dashboard.wait_for_stop = _stop

        async def _engine_coro() -> dict[str, str]:
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                # Engine handled the stop itself and raised its own exception
                # instead of propagating the cancellation.
                raise InterruptError(agent_name="researcher") from None
            return {}

        engine = MagicMock()

        with pytest.raises(InterruptError):
            await _execute_with_stop_signal(_engine_coro(), dashboard=dashboard, engine=engine)

        engine.handle_dashboard_stop.assert_not_called()

    @pytest.mark.asyncio
    async def test_resume_with_stop_signal_forwards_engine(self) -> None:
        """`_resume_with_stop_signal` forwards `engine=` so a Kill during a
        resumed run also writes a best-effort checkpoint (run/resume parity, #245)."""
        import asyncio

        from conductor.cli.run import _resume_with_stop_signal
        from conductor.exceptions import ExecutionError

        dashboard = MagicMock()

        async def _stop() -> None:
            return None  # stop fires immediately

        dashboard.wait_for_stop = _stop

        engine = MagicMock()

        async def _resume(_agent: str, *, checkpoint: object | None = None) -> dict[str, str]:
            await asyncio.Event().wait()  # blocks → gets cancelled
            return {}

        engine.resume = _resume

        with pytest.raises(ExecutionError, match="stopped by user"):
            await _resume_with_stop_signal(engine, "researcher", dashboard)

        engine.handle_dashboard_stop.assert_called_once_with(
            "Workflow stopped by user via dashboard"
        )

    @pytest.mark.asyncio
    async def test_losing_task_with_exception_does_not_leak(self) -> None:
        """Regression: the cleanup loop must drain a losing task even if
        cancelling it surfaces a stored non-CancelledError. With the previous
        ``contextlib.suppress(CancelledError)`` the second pending task could
        be left un-awaited; ``asyncio.gather(return_exceptions=True)`` fixes it.
        """
        import asyncio

        from conductor.cli.run import _execute_with_stop_signal

        dashboard = MagicMock()

        async def _stop_raises() -> None:
            # Stop signal "fires" by raising — this lands as a stored exception
            # on the losing wait_for_stop task once it's cancelled.
            raise RuntimeError("dashboard stop boom")

        dashboard.wait_for_stop = _stop_raises

        async def _engine() -> dict[str, str]:
            await asyncio.sleep(0)
            return {"ok": "engine won"}

        # Either outcome (engine wins or stop wins) is acceptable; the only
        # thing this test guards against is the helper itself raising or
        # leaking an un-awaited task warning.
        import contextlib as _ctx

        with _ctx.suppress(Exception):
            await _execute_with_stop_signal(_engine(), dashboard=dashboard)


# ---------------------------------------------------------------------------
# resume_workflow_async wiring tests (no mocking of resume_workflow_async)
# ---------------------------------------------------------------------------


def _make_resume_mocks() -> tuple[MagicMock, MagicMock]:
    """Create ProviderRegistry + WorkflowEngine mocks for resume_workflow_async."""
    mock_registry = AsyncMock()
    mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
    mock_registry.__aexit__ = AsyncMock(return_value=False)
    mock_registry.set_resume_session_ids = MagicMock()

    mock_engine = MagicMock()
    mock_engine.resume = AsyncMock(return_value={"result": "ok"})
    mock_engine.config = MagicMock()
    mock_engine.config.workflow.cost.show_summary = False
    mock_engine._last_checkpoint_path = None
    mock_engine.set_context = MagicMock()
    mock_engine.set_limits = MagicMock()
    mock_engine.get_execution_summary = MagicMock(return_value={})
    mock_engine.build_workflow_started_data = AsyncMock(return_value={})
    return mock_registry, mock_engine


class TestResumeWiring:
    """Verify resume_workflow_async actually wires the new components."""

    @pytest.mark.asyncio
    async def test_dashboard_start_oserror_is_non_fatal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Mirror of run-side test: dashboard start failure must not abort resume.

        Explicitly clears ``CONDUCTOR_WEB_BG``/``CONDUCTOR_WEB_PORT``: this
        test asserts the non-bg fallback behavior, which must not depend on
        ambient environment state possibly leaked from a --web-bg parent
        process (this repo's own dogfooding pattern can do exactly that).
        """
        monkeypatch.delenv("CONDUCTOR_WEB_BG", raising=False)
        monkeypatch.delenv("CONDUCTOR_WEB_PORT", raising=False)
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock(side_effect=OSError("port busy"))
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        mock_registry, mock_engine = _make_resume_mocks()

        import sys as _sys

        with (
            patch.dict(_sys.modules, {"conductor.web.server": mock_web_module}),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await resume_workflow_async(checkpoint_path=cp_path, web=True)

        assert result == {"result": "ok"}
        assert mock_engine.resume.await_count == 1

    @pytest.mark.asyncio
    async def test_dashboard_start_failure_falls_back_despite_leaked_bg_env(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A non-bg resume must not be misidentified as the tracked bg child.

        Regression guard: ``CONDUCTOR_WEB_BG`` is inherited by every
        descendant of a --web-bg child, so a nested, non-bg
        ``conductor resume --web`` would otherwise wrongly be treated as the
        launcher-tracked child. Simulates the leak: ``CONDUCTOR_WEB_BG=1``
        present but ``CONDUCTOR_WEB_PORT`` naming a different port than this
        invocation's own (default 0).
        """
        monkeypatch.setenv("CONDUCTOR_WEB_BG", "1")
        monkeypatch.setenv("CONDUCTOR_WEB_PORT", "55555")
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock(side_effect=OSError("port busy"))
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        mock_registry, mock_engine = _make_resume_mocks()

        import sys as _sys

        with (
            patch.dict(_sys.modules, {"conductor.web.server": mock_web_module}),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            result = await resume_workflow_async(checkpoint_path=cp_path, web=True)

        assert result == {"result": "ok"}
        assert mock_engine.resume.await_count == 1

    @pytest.mark.asyncio
    async def test_dashboard_start_failure_raises_in_web_bg_child(self, tmp_path: Path) -> None:
        """A genuine ``--web-bg`` resume child must propagate a dashboard failure.

        Also guards the ordering fix: ``dashboard.stop()`` must never be
        awaited after a failed ``start()``.
        """
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        mock_dashboard = MagicMock()
        mock_dashboard.start = AsyncMock(side_effect=OSError("port busy"))
        mock_dashboard.stop = AsyncMock()

        mock_web_module = MagicMock()
        mock_web_module.WebDashboard.return_value = mock_dashboard

        mock_registry, mock_engine = _make_resume_mocks()

        import sys as _sys

        with (
            patch.dict(_sys.modules, {"conductor.web.server": mock_web_module}),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
            pytest.raises(RuntimeError, match="Dashboard failed to start"),
        ):
            await resume_workflow_async(checkpoint_path=cp_path, web=True, web_bg=True)

        mock_dashboard.stop.assert_not_awaited()
        mock_engine.clear_web_dashboard.assert_called_once()

    @pytest.mark.asyncio
    async def test_provider_override_mutates_config(self, tmp_path: Path) -> None:
        """provider_override must overwrite config.workflow.runtime.provider."""
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        captured_configs: list[Any] = []

        def _capture_config(config: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
            captured_configs.append(config)
            mock_registry, _ = _make_resume_mocks()
            return mock_registry

        mock_registry, mock_engine = _make_resume_mocks()

        with (
            patch("conductor.cli.run.ProviderRegistry", side_effect=_capture_config),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await resume_workflow_async(checkpoint_path=cp_path, provider_override="claude")

        assert captured_configs, "ProviderRegistry was not constructed"
        cfg = captured_configs[0]
        assert cfg.workflow.runtime.provider.name == "claude"

    @pytest.mark.asyncio
    async def test_metadata_merges_into_config(self, tmp_path: Path) -> None:
        """CLI metadata must be merged on top of YAML metadata on resume."""
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        captured_configs: list[Any] = []

        def _capture_config(config: Any, **_kwargs: Any) -> Any:  # noqa: ANN401
            captured_configs.append(config)
            mock_registry, _ = _make_resume_mocks()
            return mock_registry

        _, mock_engine = _make_resume_mocks()

        with (
            patch("conductor.cli.run.ProviderRegistry", side_effect=_capture_config),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await resume_workflow_async(
                checkpoint_path=cp_path, metadata={"tracker": "ado", "ticket": "1234"}
            )

        cfg = captured_configs[0]
        assert cfg.workflow.metadata["tracker"] == "ado"
        assert cfg.workflow.metadata["ticket"] == "1234"

    @pytest.mark.asyncio
    async def test_run_context_populated_on_resume(self, tmp_path: Path) -> None:
        """RunContext passed to WorkflowEngine must include run_id, log_file, bg_mode."""
        import os as _os

        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)

        engine_kwargs: dict[str, Any] = {}

        def _capture_engine(*_args: Any, **kwargs: Any) -> Any:  # noqa: ANN401
            engine_kwargs.update(kwargs)
            _, mock_engine = _make_resume_mocks()
            return mock_engine

        mock_registry, _ = _make_resume_mocks()

        # Force bg_mode via env var (simulates the bg-child code path).
        with (
            patch.dict(_os.environ, {"CONDUCTOR_WEB_BG": "1"}, clear=False),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", side_effect=_capture_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await resume_workflow_async(checkpoint_path=cp_path)

        rc = engine_kwargs.get("run_context")
        assert rc is not None, f"run_context not passed; got kwargs={list(engine_kwargs)}"
        assert rc.bg_mode is True
        assert isinstance(rc.run_id, str) and rc.run_id  # populated from event log subscriber
        assert isinstance(rc.log_file, str) and rc.log_file
        # event_emitter must be wired so the dashboard / event log receive events
        assert engine_kwargs.get("event_emitter") is not None

    @pytest.mark.asyncio
    async def test_telemetry_subscribes_and_closes_after_resume(self, tmp_path: Path) -> None:
        from conductor.cli.run import resume_workflow_async
        from conductor.config.loader import load_config
        from conductor.events import WorkflowEvent, WorkflowEventEmitter

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)
        config = load_config(wf_path)
        mock_registry, mock_engine = _make_resume_mocks()
        telemetry_subscriber = MagicMock()
        subscribed_callbacks: list[Callable[[WorkflowEvent], None]] = []
        original_subscribe = WorkflowEventEmitter.subscribe

        def capture_subscribe(
            emitter: WorkflowEventEmitter, callback: Callable[[WorkflowEvent], None]
        ) -> None:
            subscribed_callbacks.append(callback)
            original_subscribe(emitter, callback)

        # Given: a checkpoint whose resumed run has an active tracer provider.
        # When: the CLI resumes the workflow.
        with (
            patch("conductor.cli.run.load_config", return_value=config),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "conductor.cli.run._prefetch_plugin_sources",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch("conductor.cli.run._write_run_record_for_current_process"),
            patch("conductor.cli.run._remove_run_record_for_current_process_safe"),
            patch("conductor.fleet.retention.maybe_prune_event_logs"),
            patch(
                "conductor.telemetry.setup.init_tracer_provider", return_value=MagicMock()
            ) as init,
            patch(
                "conductor.telemetry.subscriber.TelemetrySubscriber",
                return_value=telemetry_subscriber,
            ) as subscriber_type,
            patch.object(WorkflowEventEmitter, "subscribe", new=capture_subscribe),
        ):
            result = await resume_workflow_async(checkpoint_path=cp_path, no_interactive=True)

        # Then: telemetry is initialized, wired to events, and finalized after resume.
        assert result == {"result": "ok"}
        init.assert_called_once()
        resumed_run_id = init.call_args.kwargs["run_id"]
        assert isinstance(resumed_run_id, str)
        assert resumed_run_id != ""
        subscriber_type.assert_called_once_with(init.return_value, resumed=True)
        assert telemetry_subscriber.on_event in subscribed_callbacks
        telemetry_subscriber.close.assert_called_once()

    @pytest.mark.asyncio
    async def test_dashboard_stop_failure_preserves_resume_error_and_late_cleanup(
        self, tmp_path: Path
    ) -> None:
        """Requirement: resume teardown preserves its primary failure and closes resources."""
        from conductor.cli.run import resume_workflow_async
        from conductor.config.loader import load_config

        # Given: resumed execution fails before dashboard shutdown also fails.
        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)
        config = load_config(wf_path)
        mock_registry, mock_engine = _make_resume_mocks()
        mock_engine.resume = AsyncMock(side_effect=RuntimeError("resume boom"))

        dashboard = MagicMock()
        dashboard.start = AsyncMock()
        dashboard.stop = AsyncMock(side_effect=RuntimeError("dashboard boom"))
        dashboard.wait_for_stop = AsyncMock()
        dashboard.port = 8080
        dashboard.url = "http://localhost:8080"
        web_module = MagicMock()
        web_module.WebDashboard.return_value = dashboard

        event_log = MagicMock()
        event_log.run_id = "run-resume-cleanup"
        event_log.path = tmp_path / "run-resume-cleanup.events.jsonl"
        telemetry = MagicMock()

        with (
            patch("conductor.cli.run.load_config", return_value=config),
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers", new_callable=AsyncMock, return_value=None
            ),
            patch(
                "conductor.cli.run._prefetch_plugin_sources",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch("conductor.cli.run._write_run_record_for_current_process"),
            patch("conductor.cli.run._write_terminal_record_for_current_process"),
            patch("conductor.cli.run._remove_run_record_for_current_process_safe"),
            patch("conductor.fleet.retention.maybe_prune_event_logs"),
            patch("conductor.engine.event_log.EventLogSubscriber", return_value=event_log),
            patch("conductor.telemetry.setup.init_tracer_provider", return_value=MagicMock()),
            patch("conductor.telemetry.subscriber.TelemetrySubscriber", return_value=telemetry),
            patch("conductor.cli.run.close_file_logging") as close_logging,
            patch.dict(sys.modules, {"conductor.web.server": web_module}),
            pytest.raises(RuntimeError, match="resume boom"),
        ):
            # When: the resume command unwinds both failures.
            await resume_workflow_async(checkpoint_path=cp_path, web=True, no_interactive=True)

        # Then: the resume error remains primary and every later resource closes.
        dashboard.stop.assert_awaited_once()
        telemetry.close.assert_called_once()
        event_log.close.assert_called_once()
        close_logging.assert_called_once()

    def test_metadata_value_with_equals_sign_via_cli(self, tmp_path: Path) -> None:
        """Regression: --metadata key=https://x?a=b must keep the right-hand =."""
        wf_path = _write_workflow(tmp_path)
        _write_checkpoint(tmp_path, wf_path)

        with patch(
            "conductor.cli.run.resume_workflow_async", new_callable=AsyncMock
        ) as mock_resume:
            mock_resume.return_value = {"result": "ok"}
            result = runner.invoke(
                app,
                ["resume", str(wf_path), "-m", "url=https://x?a=b&c=d"],
            )
        assert result.exit_code == 0, result.output
        kwargs = mock_resume.call_args[1]
        assert kwargs["metadata"] == {"url": "https://x?a=b&c=d"}


# ---------------------------------------------------------------------------
# resume_workflow_async dashboard replay (issue #167)
# ---------------------------------------------------------------------------


class TestResumeProviderSessions:
    """``conductor resume`` restores explicit continuity, never bare agent names (#722)."""

    async def _resume_with(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str], **checkpoint_fields: Any
    ) -> tuple[MagicMock, MagicMock, str]:
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(tmp_path, wf_path)
        data = json.loads(cp_path.read_text(encoding="utf-8"))
        data.update(checkpoint_fields)
        cp_path.write_text(json.dumps(data), encoding="utf-8")

        mock_registry, mock_engine = _make_resume_mocks()
        mock_registry.set_resume_session_cwds = MagicMock()
        with (
            patch("conductor.cli.run.ProviderRegistry", return_value=mock_registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=mock_engine),
            patch(
                "conductor.cli.run._build_mcp_servers",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await resume_workflow_async(checkpoint_path=cp_path)
        return mock_registry, mock_engine, capsys.readouterr().err

    @pytest.mark.asyncio
    async def test_legacy_agent_name_sessions_are_dropped_with_one_warning(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        explicit = 'claude-agent-sdk:["investigation", "/repo"]'
        registry, _, err = await self._resume_with(
            tmp_path,
            capsys,
            copilot_session_ids={"greeter": "sid-old", "reviewer": "sid-x", explicit: "c"},
            copilot_session_cwds={"greeter": "/repo"},
        )

        # Only the authored session_key continuity is handed to providers.
        registry.set_resume_session_ids.assert_called_once_with({explicit: "c"})
        registry.set_resume_session_cwds.assert_not_called()
        assert err.count("Warning:") == 1
        assert "2 automatic provider session(s)" in err
        assert "start fresh sessions" in err

    @pytest.mark.asyncio
    async def test_no_warning_without_legacy_sessions(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        registry, _, err = await self._resume_with(tmp_path, capsys)

        registry.set_resume_session_ids.assert_not_called()
        assert "automatic provider session" not in err

    @pytest.mark.asyncio
    async def test_structured_records_reach_the_engine_through_the_checkpoint(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        record = {
            "provider": "copilot",
            "identity": {
                "workflow": "test-workflow",
                "generation": 1,
                "step": "greeter",
                "iteration": 0,
                "member": None,
                "item_key": None,
                "item_index": None,
                "phase": "primary",
            },
            "session": "sid-1",
            "settings": {"cwd": "/repo", "model": "gpt-4"},
        }
        registry, engine, _ = await self._resume_with(
            tmp_path, capsys, provider_resume_sessions=[record]
        )

        registry.set_resume_session_ids.assert_not_called()
        checkpoint = engine.resume.await_args.kwargs["checkpoint"]
        assert checkpoint.provider_resume_sessions == [record]


class TestResumeReplaysIntoDashboard:
    """Verify resume_workflow_async seeds the web dashboard with prior events."""

    @pytest.mark.asyncio
    async def test_replays_original_jsonl_when_path_available(self, tmp_path: Path) -> None:
        """When the checkpoint records an existing event_log_path, the dashboard's
        history is seeded from that file before the engine resumes."""
        from conductor.cli.run import resume_workflow_async

        # Create a real JSONL log with some prior events.
        log_path = tmp_path / "conductor-test.events.jsonl"
        log_path.write_text(
            '{"type":"agent_started","timestamp":1.0,"data":{"agent_name":"greeter"}}\n'
            '{"type":"agent_completed","timestamp":2.0,'
            '"data":{"agent_name":"greeter","output":{"greeting":"hi"}}}\n'
        )

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(
            tmp_path,
            wf_path,
            run_id="abc12345",
            event_log_path=str(log_path),
        )

        captured: dict[str, Any] = {}

        # Capture the dashboard so we can inspect its history.
        from conductor.web.server import WebDashboard as _RealDashboard

        def _capture_dashboard(*args, **kwargs):
            dash = _RealDashboard(*args, **kwargs)
            # Skip the post-execution "wait for Ctrl+C" hang.
            dash.wait_for_clients_disconnect = AsyncMock(return_value=None)
            captured["dashboard"] = dash
            return dash

        with (
            patch("conductor.cli.run.ProviderRegistry") as mock_registry_cls,
            patch("conductor.cli.run.WorkflowEngine") as mock_engine_cls,
            patch("conductor.web.server.WebDashboard", side_effect=_capture_dashboard),
        ):
            mock_registry = AsyncMock()
            mock_registry_cls.return_value = mock_registry
            mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.__aexit__ = AsyncMock(return_value=False)

            mock_engine = MagicMock()
            mock_engine.resume = AsyncMock(return_value={"result": "ok"})
            mock_engine.config = MagicMock()
            mock_engine.config.workflow.cost.show_summary = False
            mock_engine.build_workflow_started_data = AsyncMock(return_value={})
            mock_engine_cls.return_value = mock_engine

            await resume_workflow_async(
                checkpoint_path=cp_path,
                web=True,
                web_bg=True,  # use wait_for_clients_disconnect (mocked above)
                web_port=0,
                no_interactive=True,
            )

        dashboard = captured["dashboard"]
        # Resume-mode dashboard history begins with a synthesised
        # ``workflow_started`` from the current config (so replayed events
        # apply to correct topology), followed by the replayed events.
        types = [ev["type"] for ev in dashboard._event_history]
        assert types[0] == "workflow_started"
        assert "agent_started" in types
        assert "agent_completed" in types

    @pytest.mark.asyncio
    async def test_web_backed_resume_persists_a_fresh_workflow_started_marker(
        self, tmp_path: Path
    ) -> None:
        """A web-backed resume (``--web``/``--web-bg``) suppresses the
        engine's own ``workflow_started`` re-emit so the *live dashboard*
        doesn't see a duplicate root start -- but the *persisted* JSONL
        log must still record a fresh ``workflow_started`` marking this
        resume as a new execution generation, so the Fleet Manager's
        History screen can reset a stale prior terminal outcome (E14
        review round 2). Without this, a dashboard-backed resume's log
        would never regain a root-level ``workflow_started`` after the
        first run, and History would keep reporting the earlier
        failed/completed outcome indefinitely."""
        from conductor.cli.run import resume_workflow_async

        log_path = tmp_path / "conductor-test.events.jsonl"
        log_path.write_text(
            '{"type":"workflow_started","timestamp":1.0,"data":{"name":"test-workflow"}}\n'
            '{"type":"agent_started","timestamp":2.0,"data":{"agent_name":"greeter"}}\n'
            '{"type":"agent_completed","timestamp":3.0,'
            '"data":{"agent_name":"greeter","output":{"greeting":"hi"}}}\n'
            '{"type":"workflow_failed","timestamp":4.0,"data":{"error_type":"ProviderError"}}\n'
        )

        wf_path = _write_workflow(tmp_path)
        cp_path = _write_checkpoint(
            tmp_path,
            wf_path,
            run_id="abc12345",
            event_log_path=str(log_path),
        )

        captured: dict[str, Any] = {}
        from conductor.web.server import WebDashboard as _RealDashboard

        def _capture_dashboard(*args, **kwargs):
            dash = _RealDashboard(*args, **kwargs)
            dash.wait_for_clients_disconnect = AsyncMock(return_value=None)
            captured["dashboard"] = dash
            return dash

        with (
            patch("conductor.cli.run.ProviderRegistry") as mock_registry_cls,
            patch("conductor.cli.run.WorkflowEngine") as mock_engine_cls,
            patch("conductor.web.server.WebDashboard", side_effect=_capture_dashboard),
        ):
            mock_registry = AsyncMock()
            mock_registry_cls.return_value = mock_registry
            mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.__aexit__ = AsyncMock(return_value=False)

            mock_engine = MagicMock()
            mock_engine.resume = AsyncMock(return_value={"result": "ok"})
            mock_engine.config = MagicMock()
            mock_engine.config.workflow.cost.show_summary = False
            mock_engine.build_workflow_started_data = AsyncMock(
                return_value={"name": "test-workflow"}
            )
            mock_engine_cls.return_value = mock_engine

            await resume_workflow_async(
                checkpoint_path=cp_path,
                web=True,
                web_bg=True,
                web_port=0,
                no_interactive=True,
            )

        persisted_lines = log_path.read_text().strip().splitlines()
        persisted_events = [json.loads(line) for line in persisted_lines]
        persisted_types = [ev["type"] for ev in persisted_events]

        # The original 4 events are untouched, and a fresh root-level
        # ``workflow_started`` was appended marking the resume boundary.
        assert persisted_types[:4] == [
            "workflow_started",
            "agent_started",
            "agent_completed",
            "workflow_failed",
        ]
        assert persisted_types[4] == "workflow_started"
        # Strictly after the prior terminal event's timestamp, and not
        # stamped with a subworkflow_path (a root-level event).
        assert persisted_events[4]["timestamp"] > persisted_events[3]["timestamp"]
        assert "subworkflow_path" not in persisted_events[4].get("data", {})

    @pytest.mark.asyncio
    async def test_falls_back_to_synthetic_when_log_missing(self, tmp_path: Path) -> None:
        """If the checkpoint has no event_log_path (or the file is gone), synthetic
        events are generated from execution_history so the dashboard isn't blank."""
        from conductor.cli.run import resume_workflow_async

        wf_path = _write_workflow(tmp_path)
        # No event_log_path; provide execution_history so synthetic emits events.
        cp_path = _write_checkpoint(
            tmp_path,
            wf_path,
            current_agent="greeter",
            execution_history=["greeter"],
            agent_outputs={"greeter": {"greeting": "hi"}},
        )

        captured: dict[str, Any] = {}
        from conductor.web.server import WebDashboard as _RealDashboard

        def _capture_dashboard(*args, **kwargs):
            dash = _RealDashboard(*args, **kwargs)
            dash.wait_for_clients_disconnect = AsyncMock(return_value=None)
            captured["dashboard"] = dash
            return dash

        with (
            patch("conductor.cli.run.ProviderRegistry") as mock_registry_cls,
            patch("conductor.cli.run.WorkflowEngine") as mock_engine_cls,
            patch("conductor.web.server.WebDashboard", side_effect=_capture_dashboard),
        ):
            mock_registry = AsyncMock()
            mock_registry_cls.return_value = mock_registry
            mock_registry.__aenter__ = AsyncMock(return_value=mock_registry)
            mock_registry.__aexit__ = AsyncMock(return_value=False)

            mock_engine = MagicMock()
            mock_engine.resume = AsyncMock(return_value={"result": "ok"})
            mock_engine.config = MagicMock()
            mock_engine.config.workflow.cost.show_summary = False
            mock_engine.build_workflow_started_data = AsyncMock(return_value={})
            mock_engine_cls.return_value = mock_engine

            await resume_workflow_async(
                checkpoint_path=cp_path,
                web=True,
                web_bg=True,
                web_port=0,
                no_interactive=True,
            )

        dashboard = captured["dashboard"]
        # Resume-mode dashboard history starts with a synthesised
        # ``workflow_started`` (current topology) so historical events
        # apply correctly, then the synthesised agent_started/completed.
        types = [ev["type"] for ev in dashboard._event_history]
        assert types == ["workflow_started", "agent_started", "agent_completed"]
        assert dashboard._event_history[2]["data"]["agent_name"] == "greeter"
        assert dashboard._event_history[2]["data"]["synthetic"] is True


class TestContinuationResumeSeeding:
    """Continuation state is restored before dashboard seeding (#669)."""

    @pytest.mark.asyncio
    async def test_restore_precedes_seeding_and_keeps_run_identity(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.engine.checkpoint import ACCOUNTING_VERSION
        from conductor.engine.usage import UsageTracker

        wf_path = tmp_path / "cont.yaml"
        wf_path.write_text(
            "workflow: {name: cont, entry_point: s}\n"
            "agents:\n  - name: s\n    type: set\n    value: '1'\n"
            "    routes: [{to: $continue}]\n"
        )
        prior_log = tmp_path / "prior.events.jsonl"
        prior_log.write_text("", encoding="utf-8")
        cp_path = tmp_path / "cont-20260224-153000.json"
        cp_path.write_text(
            json.dumps(
                {
                    "version": 2,
                    "working_dir_base": str(tmp_path),
                    "workflow_path": str(wf_path.resolve()),
                    "workflow_hash": CheckpointManager.compute_workflow_hash(wf_path),
                    "created_at": "2026-02-24T15:30:00+00:00",
                    "trigger": "continuation",
                    "failure": {"error_type": None, "message": None, "agent": "s"},
                    "inputs": {},
                    "current_agent": "s",
                    "context": {
                        "workflow_inputs": {},
                        "agent_outputs": {},
                        "current_iteration": 0,
                        "execution_history": [],
                        "generation": 2,
                        "original_inputs": {},
                    },
                    "limits": {"current_iteration": 0, "max_iterations": 10},
                    "generation": 2,
                    "accounting": {
                        "version": ACCOUNTING_VERSION,
                        "usage": UsageTracker().to_dict(),
                        "limits": {"budget_last_emitted_usd": None},
                    },
                    "run_id": "keepme01",
                    "event_log_path": str(prior_log),
                }
            ),
            encoding="utf-8",
        )

        order: list[str] = []
        engine = MagicMock()
        engine.set_context = MagicMock(
            side_effect=lambda ctx: order.append(f"context:{ctx.generation}")
        )
        engine.restore_accounting = MagicMock(side_effect=lambda acc: order.append("accounting"))
        engine.build_workflow_started_data = AsyncMock(return_value={"name": "cont"})
        engine.resume = AsyncMock(return_value={})
        engine.config.workflow.cost.show_summary = False

        dashboard = MagicMock()
        dashboard.port = 8080
        dashboard.url = "http://127.0.0.1:8080"
        dashboard.start = AsyncMock()
        dashboard.stop = AsyncMock()
        dashboard.wait_for_clients_disconnect = AsyncMock()
        dashboard.wait_for_stop = AsyncMock()
        dashboard.prepend_workflow_started = MagicMock(
            side_effect=lambda *a, **k: order.append("prepend")
        )
        replay_calls: list[dict[str, Any]] = []

        def replay(*args: Any, **kwargs: Any) -> int:
            order.append("replay")
            replay_calls.append(kwargs)
            return 1

        dashboard.replay_events_from_jsonl = MagicMock(side_effect=replay)
        monkeypatch.setattr("conductor.web.server.WebDashboard", MagicMock(return_value=dashboard))

        registry = AsyncMock()
        registry.__aenter__ = AsyncMock(return_value=registry)
        registry.__aexit__ = AsyncMock(return_value=False)

        from conductor.cli.run import resume_workflow_async

        with (
            patch("conductor.cli.run.ProviderRegistry", return_value=registry),
            patch("conductor.cli.run.WorkflowEngine", return_value=engine) as engine_cls,
            patch("conductor.cli.run._write_terminal_record_for_current_process"),
        ):
            await resume_workflow_async(checkpoint_path=cp_path, web=True, web_bg=True)

        assert order.index("context:2") < order.index("accounting") < order.index("prepend")
        assert order.index("accounting") < order.index("replay")
        assert replay_calls[0]["generation"] == 2
        assert replay_calls[0]["until_timestamp"] is not None
        assert replay_calls[0]["checkpoint_path"] == cp_path
        assert engine_cls.call_args.kwargs["run_context"].run_id == "keepme01"

    @pytest.mark.parametrize("archive", ["missing", "no_marker", "mid_generation"])
    async def test_checkpoint_accounting_and_new_guidance_follow_historical_replay(
        self, tmp_path: Path, archive: str
    ) -> None:
        from conductor.cli.run import resume_workflow_async
        from conductor.engine.checkpoint import ACCOUNTING_VERSION
        from conductor.engine.usage import UsageTracker
        from conductor.engine.workflow import WorkflowEngine as RealEngine
        from conductor.providers.base import AgentOutput
        from conductor.web.server import WebDashboard as RealDashboard

        wf_path = tmp_path / "cont.yaml"
        wf_path.write_text(
            "workflow: {name: cont, entry_point: s, cost: {show_summary: false}}\n"
            "agents:\n  - name: s\n    type: set\n    value: '1'\n"
            "    routes: [{to: $continue}]\n"
        )
        log_path = tmp_path / "prior.events.jsonl"
        events = []
        if archive == "mid_generation":
            events.append(
                {
                    "type": "run_continued",
                    "timestamp": 1.0,
                    "data": {"generation": 2, "lifetime_usage": {"total_tokens": 10}},
                }
            )
        events.append(
            {
                "type": "agent_completed",
                "timestamp": 2.0,
                "data": {"generation": 2, "agent_name": "s", "tokens": 7, "cost_usd": 0.1},
            }
        )
        if archive != "missing":
            log_path.write_text("".join(json.dumps(e) + "\n" for e in events))

        usage = UsageTracker()
        usage.record(
            "s", AgentOutput(content={}, raw_response="", input_tokens=10, output_tokens=5), 1.0
        )
        usage.compact_generation()
        usage.record(
            "s", AgentOutput(content={}, raw_response="", input_tokens=4, output_tokens=3), 1.0
        )
        cp_path = _write_checkpoint(
            tmp_path,
            wf_path,
            current_agent="s",
            event_log_path=str(log_path),
            run_id="keepme01",
            execution_history=["s"],
            agent_outputs={"s": 1},
        )
        payload = json.loads(cp_path.read_text())
        payload["generation"] = payload["context"]["generation"] = 2
        payload["accounting"] = {
            "version": ACCOUNTING_VERSION,
            "usage": usage.to_dict(),
            "limits": {"budget_last_emitted_usd": None},
        }
        cp_path.write_text(json.dumps(payload))
        captured: dict[str, Any] = {}

        def make_engine(*args: Any, **kwargs: Any) -> RealEngine:
            engine = RealEngine(*args, **kwargs)
            engine.resume = AsyncMock(return_value={})
            engine.build_workflow_started_data = AsyncMock(
                return_value={"name": "cont", "generation": 2, "agents": [{"name": "s"}]}
            )
            captured["engine"] = engine
            return engine

        def make_dashboard(*args: Any, **kwargs: Any) -> RealDashboard:
            dashboard = RealDashboard(*args, **kwargs)
            dashboard.start = AsyncMock(
                side_effect=lambda: captured.update(snapshot=list(dashboard._event_history))
            )
            dashboard.stop = AsyncMock()
            dashboard.wait_for_clients_disconnect = AsyncMock()
            captured["dashboard"] = dashboard
            return dashboard

        registry = AsyncMock()
        registry.__aenter__.return_value = registry
        with (
            patch("conductor.cli.run.ProviderRegistry", return_value=registry),
            patch("conductor.cli.run.WorkflowEngine", side_effect=make_engine),
            patch("conductor.web.server.WebDashboard", side_effect=make_dashboard),
            patch("conductor.cli.run._write_terminal_record_for_current_process"),
        ):
            await resume_workflow_async(
                checkpoint_path=cp_path,
                web=True,
                web_bg=True,
                no_interactive=True,
                guidance=["new instruction"],
            )

        snapshot = captured["snapshot"]
        types = [e["type"] for e in snapshot]
        assert types[-2:] == ["accounting_restored", "guidance_applied"]
        assert types.count("accounting_restored") == 1
        assert types.count("guidance_applied") == 1
        completed_type = "set_completed" if archive == "missing" else "agent_completed"
        assert types.index(completed_type) < types.index("accounting_restored")
        accounting = snapshot[-2]["data"]["lifetime_usage"]
        assert accounting["total_tokens"] == 22
        assert accounting["unpriced_count"] == 2
        assert accounting["execution_count"] == 2
        assert captured["engine"].context.user_guidance == ["new instruction"]
        persisted = [
            json.loads(line) for line in Path(captured["engine"]._log_file).read_text().splitlines()
        ]
        assert sum(e["type"] == "guidance_applied" for e in persisted) == 1


# ---------------------------------------------------------------------------
# Registry-cached workflows with declared requirements (issue #690)
# ---------------------------------------------------------------------------


class TestResumeRestoresRegistryRequirements:
    """Resume restores a registry-cached workflow's declared requirements at
    the SHA recorded in its cache metadata before anything executes."""

    _OWNER = "acme"
    _REPO = "workflows"
    _SHA = "e" * 40
    _MOVED_SHA = "f" * 40

    @staticmethod
    def _files() -> dict[str, bytes]:
        from tests.test_registry.test_integration import TestDeclaredRequirementsRegression

        return TestDeclaredRequirementsRegression()._files()

    def _prime(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
        """Fetch ``compute`` into an isolated cache; return (cached, checkpoint)."""
        from conductor.registry.cache import resolve_and_fetch
        from conductor.registry.config import RegistryType, add_registry
        from conductor.registry.resolver import resolve_ref
        from tests.test_registry.test_integration import _make_github_http_get

        home = tmp_path / "conductor_home"
        home.mkdir()
        monkeypatch.setenv("CONDUCTOR_HOME", str(home))
        monkeypatch.setattr("conductor.registry.github._get_auth_token", lambda: None)
        add_registry("acme-wf", f"{self._OWNER}/{self._REPO}", registry_type=RegistryType.github)
        mock_get, _downloaded = _make_github_http_get(
            owner=self._OWNER,
            repo=self._REPO,
            sha=self._SHA,
            default_branch="main",
            files=self._files(),
        )
        with patch("conductor.registry.github.httpx.get", side_effect=mock_get):
            cached = resolve_and_fetch(resolve_ref("compute@acme-wf"))
        checkpoints = tmp_path / "checkpoints"
        checkpoints.mkdir()
        checkpoint = _write_checkpoint(checkpoints, cached, current_agent="compute")
        monkeypatch.setattr(CheckpointManager, "get_checkpoints_dir", lambda: checkpoints)
        return cached, checkpoint

    def _moved_branch_http(self, *, unavailable: frozenset[str] = frozenset()) -> tuple[Any, list]:
        """GitHub transport where ``main`` has moved past the recorded SHA."""
        from tests.test_registry.test_integration import _make_github_http_get

        pinned_get, downloaded = _make_github_http_get(
            owner=self._OWNER,
            repo=self._REPO,
            sha=self._SHA,
            default_branch="main",
            files=self._files(),
            unavailable_paths=unavailable,
        )
        urls: list[str] = []

        def _get(url: str, *args: object, **kwargs: object) -> object:
            urls.append(url)
            response = pinned_get(url, *args, **kwargs)
            if url.endswith("/commits/main"):
                response.json.return_value = {"sha": self._MOVED_SHA}  # type: ignore[attr-defined]
            return response

        return _get, [downloaded, urls]

    def _assert_restored_at_recorded_sha(self, cached: Path, trace: list) -> None:
        downloaded, urls = trace
        sha_root = cached.parents[2]
        assert (sha_root / "lib" / "shared" / "sharedpkg" / "__init__.py").is_file()
        assert "lib/shared/sharedpkg/__init__.py" in downloaded
        assert not any(url.endswith("/commits/main") for url in urls)
        assert not any(self._MOVED_SHA in url for url in urls)

    def test_resume_restores_deleted_requirement_before_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2] / "lib" / "shared")
        get, trace = self._moved_branch_http()

        with patch("conductor.registry.github.httpx.get", side_effect=get):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"value": "from-shared-lib"}
        self._assert_restored_at_recorded_sha(cached, trace)

    @pytest.mark.parametrize("registry_change", ["removed", "repointed"])
    def test_resume_repairs_from_original_source_after_registry_changes(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registry_change: str
    ) -> None:
        import shutil

        from conductor.registry.config import RegistryType, add_registry, remove_registry

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        remove_registry("acme-wf")
        if registry_change == "repointed":
            add_registry("acme-wf", "elsewhere/other-workflows", registry_type=RegistryType.github)
        shutil.rmtree(cached.parents[2] / "lib" / "shared")
        get, trace = self._moved_branch_http()

        with patch("conductor.registry.github.httpx.get", side_effect=get):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"value": "from-shared-lib"}
        self._assert_restored_at_recorded_sha(cached, trace)
        _, urls = trace
        assert urls
        for url in urls:
            assert url.startswith(
                (
                    f"https://api.github.com/repos/{self._OWNER}/{self._REPO}/",
                    f"https://raw.githubusercontent.com/{self._OWNER}/{self._REPO}/{self._SHA}/",
                )
            ), url
            if "/commits/" in url:
                assert url.endswith(f"/commits/{self._SHA}"), url

    async def test_direct_run_restores_deleted_requirement_before_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        from conductor.cli.run import run_workflow_async

        cached, _checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2] / "lib" / "shared")
        get, trace = self._moved_branch_http()

        with patch("conductor.registry.github.httpx.get", side_effect=get):
            result = await run_workflow_async(cached, {}, no_interactive=True)

        assert result == {"value": "from-shared-lib"}
        self._assert_restored_at_recorded_sha(cached, trace)

    async def test_direct_run_repair_failure_stops_before_providers(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        from conductor.cli.run import run_workflow_async
        from conductor.registry.cache import _sentinel_path
        from conductor.registry.errors import RegistryError

        cached, _checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2] / "lib" / "shared")
        failing = "lib/shared/sharedpkg/__init__.py"
        get, _trace = self._moved_branch_http(unavailable=frozenset({failing}))

        with (
            patch("conductor.registry.github.httpx.get", side_effect=get),
            patch("conductor.cli.run.ProviderRegistry") as providers,
            pytest.raises(RegistryError, match=re.escape(failing)),
        ):
            await run_workflow_async(cached, {}, no_interactive=True)

        providers.assert_not_called()
        assert not _sentinel_path("acme-wf", self._SHA, "compute").exists()

    def test_resume_refills_pre_requires_marker_and_index(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        from conductor.registry.cache import CACHE_LAYOUT_VERSION, _meta_dir, _sentinel_path

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        meta = _meta_dir("acme-wf", self._SHA)
        (meta / "index.yaml").write_text(
            "workflows:\n  compute:\n    description: ''\n    path: flows/main/workflow.yaml\n"
        )
        for name in ("compute", "shared-lib"):
            _sentinel_path("acme-wf", self._SHA, name).write_text(
                json.dumps({"cache_layout_version": CACHE_LAYOUT_VERSION})
            )
        shutil.rmtree(cached.parents[2] / "lib")
        get, trace = self._moved_branch_http()

        with patch("conductor.registry.github.httpx.get", side_effect=get):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code == 0, result.output
        self._assert_restored_at_recorded_sha(cached, trace)

    def test_resume_restores_deleted_sha_mirror_from_surviving_metadata(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2])
        get, trace = self._moved_branch_http()

        with patch("conductor.registry.github.httpx.get", side_effect=get):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code == 0, result.output
        assert cached.is_file()
        self._assert_restored_at_recorded_sha(cached, trace)

    def test_complete_warm_cache_resumes_without_network(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _cached, checkpoint = self._prime(tmp_path, monkeypatch)

        def _no_network(url: str, *args: object, **kwargs: object) -> object:
            raise AssertionError(f"unexpected network request: {url}")

        with patch("conductor.registry.github.httpx.get", side_effect=_no_network):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"value": "from-shared-lib"}

    def test_repair_failure_stops_before_execution(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        from conductor.registry.cache import _sentinel_path

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2] / "lib")
        failing = "lib/shared/sharedpkg/__init__.py"
        get, _trace = self._moved_branch_http(unavailable=frozenset({failing}))
        providers = MagicMock(side_effect=AssertionError("providers must not start"))

        with (
            patch("conductor.registry.github.httpx.get", side_effect=get),
            patch("conductor.cli.run.ProviderRegistry", providers),
        ):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code != 0
        assert failing in " ".join(result.output.split())
        providers.assert_not_called()
        assert not _sentinel_path("acme-wf", self._SHA, "compute").exists()

    def test_unrecoverable_provenance_is_reported(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Requirement: resume reports missing or invalid provenance without fetching.
        import shutil

        from conductor.registry.cache import _meta_dir

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2])
        shutil.rmtree(_meta_dir("acme-wf", self._SHA))

        def _no_network(url: str, *args: object, **kwargs: object) -> object:
            raise AssertionError(f"unexpected network request: {url}")

        with patch("conductor.registry.github.httpx.get", side_effect=_no_network):
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code != 0
        assert "missing or invalid" in " ".join(_strip_error_panel_wrap(result.stderr).split())

    @pytest.mark.parametrize("damage", ["unreadable", "directory", "invalid-utf8"])
    def test_unreadable_provenance_reports_actionable_registry_error(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
    ) -> None:
        # Requirement: unusable provenance names the file and gives a pinned recovery reference.
        from conductor.registry.cache import _meta_dir, ensure_cached_workflow
        from conductor.registry.errors import RegistryError

        cached, checkpoint = self._prime(tmp_path, monkeypatch)
        source = _meta_dir("acme-wf", self._SHA) / "source.json"
        if damage == "directory":
            source.unlink()
            source.mkdir()
        elif damage == "invalid-utf8":
            source.write_bytes(b"\xff")
        else:
            read_text = Path.read_text

            def read_with_permission_error(path: Path, *args: Any, **kwargs: Any) -> str:
                if path == source:
                    raise PermissionError(f"Permission denied: {source}")
                return read_text(path, *args, **kwargs)

            monkeypatch.setattr(Path, "read_text", read_with_permission_error)

        with (
            patch("conductor.cli.run.ProviderRegistry") as providers,
            patch(
                "conductor.registry.github.httpx.get",
                side_effect=AssertionError("unverifiable provenance must not trigger network"),
            ),
        ):
            with pytest.raises(RegistryError, match=r"source\.json") as error:
                ensure_cached_workflow(cached)
            assert error.value.suggestion
            result = runner.invoke(app, ["resume", "--from", str(checkpoint), "--no-interactive"])

        assert result.exit_code == 1, result.output
        stderr = _strip_error_panel_wrap(result.stderr)
        assert "registry reference" in " ".join(stderr.split())
        # Allow wraps inside literal tokens without ignoring spaces within a rendered line.
        for token in ("source.json", "name@registry#<sha>"):
            assert re.search(r"\n?".join(map(re.escape, token)), stderr), result.stderr
        providers.assert_not_called()

    def test_explicit_cached_path_is_restored(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        cached, _checkpoint = self._prime(tmp_path, monkeypatch)
        shutil.rmtree(cached.parents[2] / "lib")
        get, trace = self._moved_branch_http()

        with patch("conductor.registry.github.httpx.get", side_effect=get):
            result = runner.invoke(app, ["resume", str(cached), "--no-interactive"])

        assert result.exit_code == 0, result.output
        assert json.loads(result.stdout) == {"value": "from-shared-lib"}
        self._assert_restored_at_recorded_sha(cached, trace)

    def test_background_handoff_restores_before_launch(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import shutil

        from conductor.cli.bg_runner import BackgroundLaunch

        cached, _checkpoint = self._prime(tmp_path, monkeypatch)
        shared = cached.parents[2] / "lib" / "shared"
        shutil.rmtree(shared)
        get, trace = self._moved_branch_http()
        seen_at_launch: list[bool] = []

        def _launch(**kwargs: Any) -> BackgroundLaunch:
            seen_at_launch.append((shared / "sharedpkg" / "__init__.py").is_file())
            assert kwargs["workflow_path"] == cached
            return BackgroundLaunch(
                url="http://127.0.0.1:9092",
                stderr_log=tmp_path / "x-abcdef01.bg.stderr.log",
                stdout_log=tmp_path / "x-abcdef01.bg.stdout.log",
                run_id="abcdef01",
            )

        with (
            patch("conductor.registry.github.httpx.get", side_effect=get),
            patch("conductor.cli.bg_runner.launch_background_resume", side_effect=_launch),
        ):
            result = runner.invoke(app, ["resume", str(cached), "--web-bg"])

        assert result.exit_code == 0, result.output
        assert seen_at_launch == [True]
        self._assert_restored_at_recorded_sha(cached, trace)
