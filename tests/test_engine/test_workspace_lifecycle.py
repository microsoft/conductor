"""Resume gates and lifecycle decisions at the engine boundary."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path
from typing import Literal
from unittest.mock import AsyncMock, patch

import pytest

from conductor.config.environment import (
    DockerProfileOptions,
    EnvironmentDocument,
    ProfileDefinition,
    ResolvedEnvironment,
    builtin_local_environment,
)
from conductor.config.loader import load_config
from conductor.config.schema import (
    AgentDef,
    ForEachDef,
    OutputField,
    ParallelGroup,
    RestartConfig,
    RouteDef,
    ScriptStepDef,
    StepDef,
    StepExecutionConfig,
    ValidatorConfig,
    WorkflowConfig,
    WorkflowDef,
    WorkflowStepDef,
    WorkspaceConfig,
)
from conductor.engine.checkpoint import CheckpointData, CheckpointManager
from conductor.engine.execution_resolution import BACKEND_FACTORIES
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.engine.workspace_claim import (
    WorkspaceClaimError,
    acquire_workspace_claim,
    workspace_claim_path,
)
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import (
    CheckpointError,
    ConfigurationError,
    ExecutionError,
    TemplateError,
    WorkflowTerminated,
)
from conductor.execution import (
    AgentResult,
    AgentSpec,
    BundleRef,
    CommandResult,
    CommandSpec,
    RunnerCapabilities,
    RunOutcome,
    RunSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.execution import errors as execution_errors
from conductor.execution.docker import _CLI_TIMEOUT_RC, DockerRunnerBackend, _RunnerState
from conductor.execution.docker_paths import DockerAgentPathMapping
from conductor.execution.errors import WorkspaceAttachError
from conductor.execution.types import McpServerSpec, McpStdioTarget
from conductor.providers.copilot import CopilotProvider
from tests.test_execution.test_workspace_retention import (
    bundle as retained_bundle,
)
from tests.test_execution.test_workspace_retention import (
    commands as docker_commands,
)
from tests.test_execution.test_workspace_retention import (
    install_docker_processes,
    lifecycle_engine,
    restore,
)
from tests.test_mcp.fixtures.docker_realm import create_realm


@pytest.mark.parametrize("mode", ["ps", "rm", "lost", "normal"])
async def test_docker_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Requirement: a stale read must not touch B; a sent write fences resume until confirmed.
    realm = create_realm(tmp_path, monkeypatch)
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(CheckpointManager, "get_checkpoints_dir", lambda: tmp_path)
    store = tmp_path / "state.json"
    source = tmp_path / "source"
    source.mkdir()
    path = source / "workflow.yaml"
    path.write_text(
        """workflow:
  name: handoff
  entry_point: first
  workspace: {persistence: on-failure}
  runtime:
    mcp_servers: {alpha: {command: peer}, beta: {command: peer}}
agents:
  - {name: first, type: mcp, server: alpha, tool: receive, routes: [{to: middle}]}
  - {name: middle, type: set, value: ok, routes: [{to: second}]}
  - {name: second, type: mcp, server: beta, tool: receive, routes: [{to: $end}]}
"""
    )
    run_id = "handoff"
    volume = f"conductor-ws-{run_id}"
    environment = _engine(tmp_path)._execution_session.environment

    def engine(backend: DockerRunnerBackend) -> WorkflowEngine:
        instance = WorkflowEngine(
            load_config(path),
            workflow_path=path,
            execution_environment=environment,
            run_context=RunContext(run_id=run_id),
        )
        instance._execution_session.backends["docker"] = backend
        return instance

    old = realm.backend
    new = DockerRunnerBackend(old._docker_binary)
    first, second = engine(old), engine(new)
    held, respond, proceed = asyncio.Event(), asyncio.Event(), asyncio.Event()
    listed: list[str] = []
    old_commands: list[tuple[str, ...]] = []
    old_cli, new_cli = old._run_docker, new._run_docker
    loop = asyncio.get_running_loop()
    clock = loop.time

    async def inventory(argv: Sequence[str], **kwargs) -> tuple[int, str, str]:
        old_commands.append(tuple(argv))
        if argv[0] == "ps" and mode == "ps":
            assert not json.loads(store.read_text())["containers"]
            held.set()
            await respond.wait()
        result = await old_cli(argv, **kwargs)
        if argv[0] == "ps":
            listed.extend(result[1].split())
        return result

    async def removal(argv: Sequence[str], **kwargs) -> tuple[int, str, str]:
        result = await new_cli(argv, **kwargs)
        if tuple(argv[:2]) == ("volume", "rm") and mode == "rm":
            held.set()
            await respond.wait()
        return result

    monkeypatch.setattr(old, "_run_docker", inventory)
    monkeypatch.setattr(new, "_run_docker", removal)
    if mode == "lost":
        new._cli_env["FAKE_DOCKER_SCENARIO"] = "volume-removal-committed-unconfirmed"
    primary = ExecutionError("interrupted at middle")
    original: list[tuple[str, str]] = []

    def interrupt(*args, **kwargs) -> None:
        ((name, container),) = json.loads(store.read_text())["containers"].items()
        original.append((name, container["Id"]))
        raise primary

    monkeypatch.setattr(first.set_executor, "execute", interrupt)
    root = asyncio.create_task(first.run({}))
    try:
        if mode == "ps":
            await asyncio.wait_for(held.wait(), 15)
            monkeypatch.setattr(loop, "time", lambda: clock() + 31)
        with pytest.raises(ExecutionError, match="interrupted at middle"):
            await asyncio.wait_for(asyncio.shield(root), 15)
        assert not workspace_claim_path(run_id).exists()
        assert first._last_checkpoint_path is not None
        checkpoint = CheckpointManager.load_checkpoint(first._last_checkpoint_path)
        assert checkpoint.trigger == "failure" and checkpoint.current_agent == "middle"
        assert checkpoint.failure["message"] == str(primary)
        retained = json.loads(store.read_text())
        assert volume in retained["markers"] and volume in retained["volumes"]
        restore(second, checkpoint)
        validated: asyncio.Future[McpStdioTarget] = loop.create_future()
        open_target = new.open_mcp_stdio

        async def open_peer(spec: McpServerSpec, lease: WorkspaceLease) -> McpStdioTarget:
            target = await open_target(spec, lease)

            async def validate() -> None:
                await target.validate_started()
                validated.set_result(target)
                if mode == "ps":
                    await proceed.wait()

            return replace(target, validate_started=validate)

        monkeypatch.setattr(new, "open_mcp_stdio", open_peer)
        root = asyncio.create_task(second.resume(checkpoint.current_agent, checkpoint=checkpoint))
        peer = await asyncio.wait_for(validated, 15)
        ((name, identifier),) = original
        assert peer.identity != name and peer.args[-1] != identifier
        if mode == "ps":
            before = json.loads(store.read_text())
            assert before["containers"][peer.identity]["Id"] == peer.args[-1]
            assert before["markers"] == retained["markers"]
            assert before["volumes"] == retained["volumes"]
            assert old_commands[-1][0] == "ps"
            respond.set()
            await asyncio.wait_for(asyncio.gather(*first._execution_session._resource_tasks), 5)
            assert listed == [peer.identity]
            assert old_commands[-1][0] == "ps"
            assert json.loads(store.read_text()) == before
            proceed.set()
        if mode == "rm":
            await asyncio.wait_for(held.wait(), 15)
            monkeypatch.setattr(loop, "time", lambda: clock() + 31)
        await asyncio.wait_for(asyncio.shield(root), 15)
        assert second._last_checkpoint_path is None
        assert not json.loads(store.read_text())["volumes"]
        if mode in {"rm", "lost"}:
            with pytest.raises(WorkspaceClaimError, match="held by PID"):
                acquire_workspace_claim(run_id)
        if mode == "rm":
            respond.set()
            await asyncio.wait_for(asyncio.gather(*second._execution_session._resource_tasks), 5)
        if mode != "lost":
            acquire_workspace_claim(run_id).release()
            with pytest.raises(WorkspaceAttachError, match="missing"):
                await engine(new).resume("middle", checkpoint=checkpoint)
            assert json.loads(store.read_text())["volume_creates"] == 1
        assert "SECRET_DAEMON_VALUE" not in caplog.text
    finally:
        respond.set()
        proceed.set()
        async with asyncio.timeout(15):
            await asyncio.gather(root, return_exceptions=True)
            for attempt in (first, second):
                await asyncio.gather(*attempt._execution_session._resource_tasks)


@pytest.mark.parametrize(
    ("rc", "suffix", "released"),
    [
        pytest.param(1, "", True, id="exact"),
        pytest.param(1, "-other", False, id="wrong-name"),
        pytest.param(1, "\nconnection lost", False, id="extra-error"),
        pytest.param(_CLI_TIMEOUT_RC, "", False, id="timeout"),
    ],
)
async def test_docker_volume_removal_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, rc: int, suffix: str, released: bool
) -> None:
    # Requirement: only exact absence after a failed removal permits reuse; never retry the write.
    backend, _, _, log = install_docker_processes(tmp_path, monkeypatch)
    engine = lifecycle_engine(tmp_path, entry="stop")
    engine._execution_session.backends["docker"] = backend
    original = backend._run_docker

    async def removal(argv: Sequence[str]) -> tuple[int, str, str]:
        result = await original(argv)
        if tuple(argv[:2]) == ("volume", "rm"):
            return rc, "", f"Error response from daemon: no such volume: {argv[-1]}{suffix}"
        return result

    monkeypatch.setattr(backend, "_run_docker", removal)
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle", return_value=retained_bundle(tmp_path)
        ),
        pytest.raises(WorkflowTerminated),
    ):
        await engine.run({})

    removals = [cmd[-1] for cmd in docker_commands(log) if cmd[:2] == ["volume", "rm"]]
    assert removals == ["conductor-ws-retention-engine"]
    if released:
        acquire_workspace_claim("retention-engine").release()
    else:
        with pytest.raises(WorkspaceClaimError, match="held by PID"):
            acquire_workspace_claim("retention-engine")


async def test_docker_handoff_ephemeral_claim_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # Requirement: failed emergency protection must be actionable without hiding the step failure.
    backend, _, _, _ = install_docker_processes(tmp_path, monkeypatch)
    engine = lifecycle_engine(tmp_path, persistence=None)
    engine._execution_session.backends["docker"] = backend
    original = backend._run_docker

    async def lost(argv: Sequence[str], **kwargs) -> tuple[int, str, str]:
        result = await original(argv, **kwargs)
        if tuple(argv[:2]) == ("volume", "rm"):
            raise ConnectionError("response lost")
        return result

    monkeypatch.setattr(backend, "_run_docker", lost)
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle", return_value=retained_bundle(tmp_path)
        ),
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        patch.object(engine.context, "store", side_effect=ExecutionError("step interrupted")),
        patch(
            "conductor.engine.execution_resolution.acquire_workspace_claim",
            side_effect=PermissionError,
        ),
        pytest.raises(ExecutionError, match="step interrupted"),
    ):
        await engine.run({})
    assert not workspace_claim_path("retention-engine").exists()
    assert any(
        "retention-engine" in msg and "manual verification" in msg for msg in caplog.messages
    )


def _engine(
    tmp_path: Path,
    *,
    persistence: Literal["durable", "on-failure"] = "durable",
    restart: Literal["rerun", "fail"] = "rerun",
    command: str = "true",
) -> WorkflowEngine:
    path = tmp_path / "workflow.yaml"
    document = EnvironmentDocument(
        default="docker",
        profiles={
            "docker": ProfileDefinition(
                backend="docker", docker=DockerProfileOptions(image="busybox:latest")
            )
        },
    )
    environment = ResolvedEnvironment(
        document=document, name="test", source="path", path=None, digest="sha256:env"
    )
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="test", entry_point="script", workspace=WorkspaceConfig(persistence=persistence)
        ),
        agents=[
            ScriptStepDef(
                name="script",
                command=command,
                timeout=None,
                execution=StepExecutionConfig(profile="docker"),
                restart=RestartConfig(mode=restart),
                routes=[RouteDef(to="$end")],
            )
        ],
    )
    path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    return WorkflowEngine(
        config,
        workflow_path=path,
        execution_environment=environment,
        run_context=RunContext(run_id="lifecycle-test"),
    )


def _checkpoint(engine: WorkflowEngine) -> CheckpointData:
    assert engine.workflow_path is not None
    return CheckpointData(
        version=2,
        working_dir_base=str(engine.workflow_path.parent),
        workflow_path=str(engine.workflow_path),
        workflow_hash="sha256:ok",
        created_at="2026-01-01T00:00:00Z",
        failure={},
        inputs={},
        current_agent="script",
        context={},
        limits={},
        run_id="lifecycle-test",
        resume_contract=engine._resume_contract(),
        workspace={
            "policy": "durable",
            "identities": {
                "docker": {
                    "backend": "docker",
                    "lease_id": "lifecycle-test",
                    "incarnation": "first",
                    "location": None,
                }
            },
            "executed_backends": [],
        },
    )


def _docker_agent_engine(tmp_path: Path) -> WorkflowEngine:
    """Build an agent-only workflow with a retained Docker workspace."""
    base = _engine(tmp_path)
    document = base._execution_session.environment.document.model_copy(deep=True)
    assert document.profiles["docker"].docker is not None
    document.profiles["docker"].docker.runner_image = "conductor-runner:test"
    environment = ResolvedEnvironment(
        document=document, name="test", source="path", path=None, digest="sha256:agent-env"
    )
    agents: list[StepDef] = [
        AgentDef(
            name="agent",
            provider="copilot",
            prompt="Work in the retained workspace.",
            tools=[],
            execution=StepExecutionConfig(profile="docker"),
            routes=[RouteDef(to="$end")],
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        )
    ]
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="agent-retention",
            entry_point="agent",
            workspace=WorkspaceConfig(persistence="durable"),
        ),
        agents=agents,
    )
    assert base.workflow_path is not None
    base.workflow_path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    return WorkflowEngine(
        config,
        workflow_path=base.workflow_path,
        execution_environment=environment,
        run_context=RunContext(run_id="agent-retention"),
    )


def _agent_bundle(tmp_path: Path) -> BundleRef:
    """Add the topology required by agent path mapping to the retained bundle."""
    bundle = retained_bundle(tmp_path)
    (Path(bundle.store_path) / "bundle.json").write_text(
        json.dumps({"entries": [], "skills_topology": {}, "plugins_topology": {}}),
        encoding="utf-8",
    )
    return replace(bundle, source_roots=((str(tmp_path), "main"),))


async def _select_fake_docker_cwd(
    _backend: DockerRunnerBackend, _runner: _RunnerState, mapping: DockerAgentPathMapping
) -> AgentSpec:
    """The retention fake provides a staged main root but cannot execute a Python probe."""
    return replace(mapping.spec, working_dir=mapping.working_dir_candidates[0])


@pytest.mark.parametrize("missing_marker", [False, True])
async def test_agent_dispatch_failure_preserves_retained_workspace_on_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, missing_marker: bool
) -> None:
    # Requirement: dispatched agents require an intact marker on resume, without restaging.
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    _, binary, store, log = install_docker_processes(tmp_path, monkeypatch)
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: DockerRunnerBackend(binary))
    bundle = _agent_bundle(tmp_path)
    volume = store / "volumes" / "conductor-ws-agent-retention"
    written = volume / "agent-written.txt"
    calls = 0

    async def stream(*args, **kwargs) -> AgentResult:
        nonlocal calls
        calls += 1
        if calls == 1:
            written.write_text("agent changes", encoding="utf-8")
            raise ExecutionError("failed after dispatch")
        assert written.read_text(encoding="utf-8") == "agent changes"
        return AgentResult(content={"result": "resumed"})

    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=bundle,
        ),
        patch.object(
            DockerRunnerBackend,
            "_bridge_health",
            new_callable=AsyncMock,
            return_value={"ready": True, "protocol_version": 2, "features": ["interrupt"]},
        ),
        patch("conductor.execution.docker.stream_agent", side_effect=stream),
        patch.object(DockerRunnerBackend, "_select_agent_working_dir", _select_fake_docker_cwd),
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
    ):
        engine = _docker_agent_engine(tmp_path)
        with pytest.raises(ExecutionError, match="failed after dispatch"):
            await engine.run({})
        assert engine._last_checkpoint_path is not None
        checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        assert checkpoint.workspace is not None
        assert checkpoint.workspace["executed_backends"] == ["docker"]
        if missing_marker:
            (volume / ".conductor-staged").unlink()
        start = len(docker_commands(log))
        resumed = _docker_agent_engine(tmp_path)
        if missing_marker:
            with pytest.raises(WorkspaceAttachError):
                await resumed.resume("agent", checkpoint=checkpoint)
            assert calls == 1
        else:
            assert await resumed.resume("agent", checkpoint=checkpoint) == {}
            assert calls == 2
        later = docker_commands(log)[start:]
        assert not any(argv[:2] == ["volume", "create"] for argv in later)
        assert not any(argv[0] == "cp" and argv[1] == "-a" for argv in later)
        assert written.read_text(encoding="utf-8") == "agent changes"


async def test_agent_predispatch_failure_does_not_record_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a failed runner handshake cannot mark an agent backend as executed.
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    _, binary, _store, _log = install_docker_processes(tmp_path, monkeypatch)
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: DockerRunnerBackend(binary))
    engine = _docker_agent_engine(tmp_path)
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=_agent_bundle(tmp_path),
        ),
        patch.object(
            DockerRunnerBackend,
            "_bridge_health",
            new_callable=AsyncMock,
            side_effect=ConfigurationError("handshake refused"),
        ),
        patch("conductor.execution.docker.stream_agent", new_callable=AsyncMock) as dispatch,
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ConfigurationError, match="handshake refused"),
    ):
        await engine.run({})
    dispatch.assert_not_awaited()
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert checkpoint.workspace is not None
    assert checkpoint.workspace["executed_backends"] == []


async def test_agent_grader_and_retry_record_each_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: grading bypasses AgentExecutor but records dispatch like primary and retry.
    monkeypatch.setenv("GITHUB_TOKEN", "test-token")
    _, binary, _store, _log = install_docker_processes(tmp_path, monkeypatch)
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: DockerRunnerBackend(binary))
    engine = _docker_agent_engine(tmp_path)
    agent = engine.config.agents[0]
    assert isinstance(agent, AgentDef)
    agent.validator = ValidatorConfig(criteria="The result must be complete.", max_retries=1)
    assert engine.workflow_path is not None
    engine.workflow_path.write_text(engine.config.model_dump_json(by_alias=True), encoding="utf-8")
    dispatch_records: list[int] = []

    async def stream(*args, **kwargs) -> AgentResult:
        dispatch_records.append(record.call_count)
        spec = args[3]
        if spec.name.endswith(" (validator)"):
            return AgentResult(content={"passed": False, "issues": ["incomplete"]})
        return AgentResult(content={"result": "done"})

    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=_agent_bundle(tmp_path),
        ),
        patch.object(
            DockerRunnerBackend,
            "_bridge_health",
            new_callable=AsyncMock,
            return_value={"ready": True, "protocol_version": 2, "features": ["interrupt"]},
        ),
        patch("conductor.execution.docker.stream_agent", side_effect=stream),
        patch.object(DockerRunnerBackend, "_select_agent_working_dir", _select_fake_docker_cwd),
        patch.object(
            engine._execution_session,
            "record_backend_execution",
            wraps=engine._execution_session.record_backend_execution,
        ) as record,
    ):
        await engine.run({})
    assert dispatch_records == [1, 2, 3]
    assert all(call.args == ("docker",) for call in record.call_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "field",
    [
        "workflow_digest",
        "environment_name",
        "environment_digest",
        "manifest_digest",
    ],
)
async def test_digest_gate_refuses_before_backend_or_dispatch(tmp_path: Path, field: str) -> None:
    # Requirement: each resume identity field is checked before backend preparation or dispatch.
    engine = _engine(tmp_path)
    checkpoint = _checkpoint(engine)
    assert checkpoint.resume_contract is not None
    checkpoint.resume_contract[field] = "recorded-other"
    with (
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock) as prep,
        patch.object(engine, "_execute_loop", new_callable=AsyncMock) as dispatch,
        pytest.raises(CheckpointError, match=field) as rejected,
    ):
        await engine.resume("script", checkpoint=checkpoint)
    assert "recorded-other" in str(rejected.value)
    assert "--environment" in str(rejected.value)
    assert "current" in str(rejected.value)
    prep.assert_not_awaited()
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_retained_resume_requires_checkpoint_and_new_contract(tmp_path: Path) -> None:
    # Requirement: direct callers cannot bypass lifecycle checks using an old checkpoint.
    engine = _engine(tmp_path)
    with pytest.raises(CheckpointError, match="checkpoint data"):
        await engine.resume("script")
    checkpoint = _checkpoint(engine)
    checkpoint.resume_contract = None
    with pytest.raises(CheckpointError, match="fresh run"):
        await engine.resume("script", checkpoint=checkpoint)


async def test_retained_v1_refused_before_attach(tmp_path: Path) -> None:
    # Requirement: programmatic resume cannot attach a workspace from a v1 checkpoint.
    engine = _engine(tmp_path)
    checkpoint = replace(_checkpoint(engine), version=1, working_dir_base=None)
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim") as claim,
        patch.object(engine._execution_session, "prepare_leases") as attach,
        patch.object(engine, "_execute_loop") as execute,
        pytest.raises(CheckpointError, match="Unsupported checkpoint version: 1"),
    ):
        await engine.resume("script", checkpoint=checkpoint)
    claim.assert_not_called()
    attach.assert_not_called()
    execute.assert_not_called()


@pytest.mark.asyncio
async def test_failure_checkpoint_without_retained_identity_rejects_resume(tmp_path: Path) -> None:
    # Requirement: a failure checkpoint without a required identity never attaches a new volume.
    engine = _engine(tmp_path)
    checkpoint = _checkpoint(engine)
    assert checkpoint.workspace is not None
    checkpoint.workspace["identities"] = {}
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim") as claim,
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock) as prep,
        pytest.raises(CheckpointError, match="missing an identity"),
    ):
        await engine.resume("script", checkpoint=checkpoint)
    claim.assert_not_called()
    prep.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_fail_blocks_attach_before_any_dispatch(tmp_path: Path) -> None:
    # Requirement: a failed in-flight step with restart=fail cannot attach its workspace.
    engine = _engine(tmp_path, restart="fail")
    checkpoint = _checkpoint(engine)
    with (
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock) as prep,
        patch.object(engine, "_execute_loop", new_callable=AsyncMock) as dispatch,
        pytest.raises(CheckpointError, match="script.*restart.mode: fail"),
    ):
        await engine.resume("script", checkpoint=checkpoint)
    prep.assert_not_awaited()
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("group_kind", ["parallel", "for_each"])
@pytest.mark.parametrize("inherited", [False, True])
async def test_group_member_restart_fail_blocks_failure_resume(
    tmp_path: Path, group_kind: str, inherited: bool
) -> None:
    # Requirement: an interrupted group cannot rerun any member configured to fail on restart.
    base = _engine(tmp_path)
    config = base.config
    config.workflow.entry_point = "group"
    if inherited:
        config.workflow.defaults.restart = RestartConfig(mode="fail")
    member = ScriptStepDef(
        name="member",
        command="true",
        timeout=None,
        execution=StepExecutionConfig(profile="docker"),
        restart=None if inherited else RestartConfig(mode="fail"),
    )
    if group_kind == "parallel":
        config.agents.append(member)
        config.parallel = [ParallelGroup(name="group", agents=["script", "member"])]
    else:
        config.for_each = [
            ForEachDef.model_validate(
                {
                    "name": "group",
                    "type": "for_each",
                    "source": "workflow.input.items",
                    "as": "item",
                    "agent": member,
                }
            )
        ]
    assert base.workflow_path is not None
    base.workflow_path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    engine = WorkflowEngine(
        config,
        workflow_path=base.workflow_path,
        execution_environment=base._execution_session.environment,
        run_context=RunContext(run_id="lifecycle-test"),
    )
    checkpoint = _checkpoint(engine)
    checkpoint.current_agent = "group"
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim") as claim,
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock) as prep,
        patch.object(engine, "_execute_loop", new_callable=AsyncMock) as dispatch,
        pytest.raises(CheckpointError, match="group.*member.*restart.mode: fail"),
    ):
        await engine.resume("group", checkpoint=checkpoint)
    claim.assert_not_called()
    prep.assert_not_awaited()
    dispatch.assert_not_awaited()


@pytest.mark.asyncio
async def test_periodic_group_checkpoint_skips_member_restart_policy(tmp_path: Path) -> None:
    # Requirement: a step-boundary checkpoint has no interrupted member to reject.
    base = _engine(tmp_path, restart="fail")
    base.config.workflow.entry_point = "group"
    base.config.for_each = [
        ForEachDef.model_validate(
            {
                "name": "group",
                "type": "for_each",
                "source": "workflow.input.items",
                "as": "item",
                "agent": base.config.agents[0],
            }
        )
    ]
    assert base.workflow_path is not None
    base.workflow_path.write_text(base.config.model_dump_json(by_alias=True), encoding="utf-8")
    engine = WorkflowEngine(
        base.config,
        workflow_path=base.workflow_path,
        execution_environment=base._execution_session.environment,
        run_context=RunContext(run_id="lifecycle-test"),
    )
    checkpoint = _checkpoint(engine)
    checkpoint.current_agent = "group"
    checkpoint.trigger = "periodic"
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim"),
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock),
        patch.object(engine._execution_session, "prepare_leases", new_callable=AsyncMock),
        patch.object(engine._execution_session, "finalize_leases", new_callable=AsyncMock),
        patch.object(engine, "_execute_loop", new_callable=AsyncMock, return_value={}) as dispatch,
        patch("conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock),
    ):
        await engine.resume("group", checkpoint=checkpoint)
    dispatch.assert_awaited_once_with("group")


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("failure", [RuntimeError("execution failed"), asyncio.CancelledError()])
async def test_claim_release_does_not_replace_active_outcome(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, resumed: bool, failure: BaseException
) -> None:
    # Requirement: claim cleanup records a failure while preserving the run's exception.
    engine = _engine(tmp_path)
    checkpoint = _checkpoint(engine)
    claim_error = RuntimeError("claim release failed")
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim") as acquire,
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock),
        patch.object(engine._execution_session, "prepare_leases", new_callable=AsyncMock),
        patch.object(engine._execution_session, "finalize_leases", new_callable=AsyncMock),
        patch.object(engine, "_execute_loop", new_callable=AsyncMock, side_effect=failure),
        patch("conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock),
        pytest.raises(type(failure)) as raised,
    ):
        acquire.return_value.run_id = "lifecycle-test"
        acquire.return_value.path = tmp_path / "claim.json"
        acquire.return_value.release.side_effect = claim_error
        if resumed:
            await engine.resume("script", checkpoint=checkpoint)
        else:
            await engine.run({})
    assert raised.value is failure
    acquire.return_value.release.assert_called_once()
    assert "lifecycle-test" in caplog.text
    assert "claim release failed" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_claim_release_failure_propagates_after_success(
    tmp_path: Path, resumed: bool
) -> None:
    # Requirement: a claim release failure is visible when execution succeeded.
    engine = _engine(tmp_path)
    checkpoint = _checkpoint(engine)
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim") as acquire,
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock),
        patch.object(engine._execution_session, "prepare_leases", new_callable=AsyncMock),
        patch.object(engine._execution_session, "finalize_leases", new_callable=AsyncMock),
        patch.object(engine, "_execute_loop", new_callable=AsyncMock, return_value={}),
        patch("conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock),
        pytest.raises(RuntimeError, match="claim release failed"),
    ):
        acquire.return_value.release.side_effect = RuntimeError("claim release failed")
        if resumed:
            await engine.resume("script", checkpoint=checkpoint)
        else:
            await engine.run({})
    acquire.return_value.release.assert_called_once()


@pytest.mark.asyncio
async def test_first_docker_use_after_set_checkpoint_is_not_marked_staged(
    tmp_path: Path,
) -> None:
    # Requirement: a set-step history never implies a Docker marker already exists.
    engine = _engine(tmp_path)
    checkpoint = _checkpoint(engine)
    checkpoint.trigger = "periodic"
    checkpoint.context["execution_history"] = [{"agent_name": "set"}]
    with (
        patch("conductor.engine.workflow.acquire_workspace_claim"),
        patch("conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock),
        patch.object(engine._execution_session, "ensure_backends", new_callable=AsyncMock),
        patch.object(engine._execution_session, "prepare_leases", new_callable=AsyncMock) as prep,
        patch.object(engine._execution_session, "finalize_leases", new_callable=AsyncMock),
        patch.object(engine, "_execute_loop", new_callable=AsyncMock, return_value={}),
    ):
        await engine.resume("script", checkpoint=checkpoint)
    assert prep.await_args is not None
    assert prep.await_args.kwargs["expect_staged"] == {"docker": False}


def test_second_generation_checkpoint_keeps_prior_executed_backend(tmp_path: Path) -> None:
    # Requirement: a resumed failure on an engine-local step cannot erase Docker execution.
    engine = _engine(tmp_path)
    engine._execution_session.restore_executed_backends(["docker"])
    engine._execution_session.record_backend_execution("local")
    engine._current_agent_name = "script"
    with patch("conductor.engine.workflow.CheckpointManager.save_checkpoint") as save:
        engine._write_checkpoint(RuntimeError("failed"), trigger="failure")
    assert save.call_args.kwargs["workspace"]["executed_backends"] == ["docker", "local"]
    assert save.call_args.kwargs["interrupted_step"] == {
        "name": "script",
        "status": "unknown",
        "attempt_id": None,
    }


def test_agent_attempt_event_field_requires_restart_and_retained_backend(tmp_path: Path) -> None:
    # Requirement: legacy agent events omit attempt_id until both contract arms apply.
    original = _engine(tmp_path)
    agent = AgentDef(
        name="worker",
        model="gpt-4",
        prompt="Return a value",
        output={"value": OutputField(type="string")},
        restart=RestartConfig(mode="rerun"),
        routes=[RouteDef(to="$end")],
    )
    original.config.workflow.entry_point = agent.name
    original.config.workflow.workspace = None
    original.config.agents = [agent]
    assert original.workflow_path is not None
    original.workflow_path.write_text(
        original.config.model_dump_json(by_alias=True), encoding="utf-8"
    )
    engine = WorkflowEngine(
        original.config,
        workflow_path=original.workflow_path,
        execution_environment=builtin_local_environment(),
    )
    engine._mint_attempt(agent.name)
    with (
        patch.object(engine, "_workspace_persistence", return_value="durable"),
        patch.object(
            engine._execution_resolver, "backend_for_step", return_value=_RetainedDocker()
        ),
    ):
        assert engine._agent_attempt_field(agent, agent.name) == {
            "attempt_id": engine._in_flight_attempts[agent.name]
        }
        assert (
            engine._agent_attempt_field(agent.model_copy(update={"restart": None}), agent.name)
            == {}
        )
    assert engine._agent_attempt_field(agent, agent.name) == {}


@pytest.mark.asyncio
async def test_subworkflow_view_inherits_root_retained_identity(tmp_path: Path) -> None:
    # Requirement: a child uses the root's physical lease and incarnation, not a new volume.
    root = _engine(tmp_path, persistence="on-failure")
    backend = _RetainedDocker()
    root._execution_session.backends["docker"] = backend
    await root._execution_session.prepare_leases(
        RunSpec("lifecycle-test", workspace_persistence="on-failure")
    )
    child_config = WorkflowConfig(
        workflow=WorkflowDef(name="child", entry_point="script"),
        agents=[
            ScriptStepDef(
                name="script",
                command="true",
                timeout=None,
                execution=StepExecutionConfig(profile="docker"),
            )
        ],
    )
    child_path = tmp_path / "child.yaml"
    child_path.write_text(child_config.model_dump_json(by_alias=True), encoding="utf-8")
    child = WorkflowEngine(
        child_config,
        workflow_path=child_path,
        _subworkflow_depth=1,
        _execution_session=root._execution_session,
    )
    assert (
        child._execution_session.workspace_identities()
        == root._execution_session.workspace_identities()
    )
    assert child._execution_session.lease_for_backend(
        "docker"
    ) is root._execution_session.lease_for_backend("docker")
    await root._execution_session.finalize_leases("failed", retain=True)


@pytest.mark.asyncio
async def test_legacy_agent_started_event_omits_attempt_id(tmp_path: Path) -> None:
    # Requirement: agent event payload stays byte-compatible without a retained restart contract.
    path = tmp_path / "legacy.yaml"
    agent = AgentDef(
        name="worker",
        model="gpt-4",
        prompt="Return a value",
        output={"value": OutputField(type="string")},
        routes=[RouteDef(to="$end")],
    )
    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    config = WorkflowConfig(
        workflow=WorkflowDef(name="legacy", entry_point="worker"), agents=[agent]
    )
    path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    engine = WorkflowEngine(
        config,
        CopilotProvider(mock_handler=lambda _agent, _prompt, _context: {"value": "ok"}),
        workflow_path=path,
        event_emitter=emitter,
    )
    await engine.run({})
    started = [event for event in events if event.type == "agent_started"]
    assert len(started) == 1
    assert "attempt_id" not in started[0].data


class _RetainedDocker:
    """Stateful fake preserving one volume and its marker across engine instances."""

    def __init__(self) -> None:
        self.volume = False
        self.marker = False
        self.fail_command = True
        self.outcomes: list[tuple[RunOutcome, bool]] = []
        self.attempts: list[str | None] = []

    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            batch=True,
            sessions=False,
            shared_workspace=False,
            snapshots=False,
            retained_workspace=True,
        )

    async def open_mcp_stdio(
        self, spec: McpServerSpec, lease: WorkspaceLease | None
    ) -> McpStdioTarget:
        raise execution_errors.ExecutionSpecError("Test backend does not support direct stdio")

    async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
        assert not self.volume
        assert run.workspace_persistence == "on-failure"
        self.volume = True
        return WorkspaceLease(run.run_id, "docker", "incarnation", "volume")

    async def attach_run(
        self, run: RunSpec, identity: WorkspaceIdentity, *, expect_staged: bool = False
    ) -> WorkspaceLease:
        assert self.volume and identity.lease_id == run.run_id
        if expect_staged and not self.marker:
            raise ExecutionError("missing marker")
        return WorkspaceLease(run.run_id, "docker", identity.incarnation, "volume")

    async def run_command(
        self,
        spec: CommandSpec,
        lease: WorkspaceLease | None,
        *,
        diagnostics=None,
        on_dispatch=None,
    ) -> CommandResult:
        assert lease is not None and self.volume
        if on_dispatch is not None:
            on_dispatch()
        self.marker = True
        self.attempts.append(spec.attempt_id)
        if self.fail_command:
            raise ExecutionError("fake command failure")
        return CommandResult(outcome="completed", stdout="ok", exit_code=0)

    async def finalize_run(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, retain: bool = False
    ) -> None:
        self.outcomes.append((outcome, retain))
        if not retain:
            self.volume = False


@pytest.mark.parametrize("child", [False, True])
async def test_docker_root_claim(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, child: bool
) -> None:
    # Requirement: even first use in a child must respect a live ephemeral handoff.
    backend, _, store, log = install_docker_processes(tmp_path, monkeypatch)
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    engine = lifecycle_engine(tmp_path, persistence=None)
    if child:
        parent = tmp_path / "parent.yaml"
        config = WorkflowConfig(
            workflow=WorkflowDef(name="parent", entry_point="child"),
            agents=[
                WorkflowStepDef(
                    name="child", workflow="workflow.yaml", routes=[RouteDef(to="$end")]
                )
            ],
        )
        parent.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
        engine = WorkflowEngine(
            config,
            CopilotProvider(mock_handler=lambda *_: {}),
            workflow_path=parent,
            execution_environment=engine._execution_session.environment,
            run_context=RunContext(run_id="retention-engine"),
        )
    owner = acquire_workspace_claim("retention-engine")
    try:
        with (
            patch(
                "conductor.engine.workflow.prepare_run_bundle",
                return_value=retained_bundle(tmp_path),
            ),
            patch.object(backend, "prepare_run", wraps=backend.prepare_run) as prepare,
            pytest.raises((WorkspaceClaimError, ExecutionError), match="held by PID"),
        ):
            await engine.run({})
        prepare.assert_not_awaited()
        assert not log.exists() and not store.exists()
        assert json.loads(owner.path.read_text())["token"] == owner.token
    finally:
        owner.release()


async def test_docker_root_claim_retained_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: each retained root owns one claim until exit, including failed dispatch.
    _, binary, store, log = install_docker_processes(tmp_path, monkeypatch)
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: DockerRunnerBackend(binary))
    engine = lifecycle_engine(tmp_path)
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle", return_value=retained_bundle(tmp_path)
        ),
        patch(
            "conductor.engine.workflow.acquire_workspace_claim", wraps=acquire_workspace_claim
        ) as acquire,
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
    ):
        with (
            patch.object(engine.context, "store", side_effect=RuntimeError("interrupted")),
            pytest.raises(RuntimeError, match="interrupted"),
        ):
            await engine.run({})
        acquire.assert_called_once_with("retention-engine")
        volume = store / "volumes" / "conductor-ws-retention-engine"
        assert (volume / ".conductor-staged").exists()
        assert engine._last_checkpoint_path is not None
        checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
        resumed = lifecycle_engine(tmp_path)
        restore(resumed, checkpoint)
        acquire.reset_mock()
        await resumed.resume("first", checkpoint=checkpoint)
        acquire.assert_called_once_with("retention-engine")
    assert not volume.exists()
    assert sum(cmd[:2] == ["volume", "create"] for cmd in docker_commands(log)) == 1
    acquire_workspace_claim("retention-engine").release()


@pytest.mark.asyncio
async def test_failed_run_retains_docker_and_successful_resume_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a real engine failure retains a staged volume for attach and success removes it.
    backend = _RetainedDocker()
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    bundle = BundleRef("sha256:bundle", str(tmp_path), source_roots=((str(tmp_path), "main"),))
    engine = _engine(tmp_path, persistence="on-failure")
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=bundle,
        ),
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="fake command failure"),
    ):
        await engine.run({})
    assert backend.volume is True
    assert backend.outcomes == [("failed", True)]
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert checkpoint.workspace is not None
    assert checkpoint.workspace["executed_backends"] == ["docker"]
    assert checkpoint.interrupted_step is not None
    assert backend.attempts[0] is not None
    assert checkpoint.interrupted_step["attempt_id"] == backend.attempts[0]

    backend.fail_command = False
    resumed = _engine(tmp_path, persistence="on-failure")
    with patch(
        "conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock, return_value=bundle
    ):
        await resumed.resume("script", checkpoint=checkpoint)
    assert backend.outcomes == [("failed", True), ("succeeded", False)]
    assert backend.volume is False
    assert backend.attempts[0] != backend.attempts[1]


@pytest.mark.asyncio
async def test_asset_only_bundle_change_rejects_resume_before_backend(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: an asset-only bundle change rejects attach without deleting retained storage.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    asset = tmp_path / "asset.txt"
    asset.write_text("before", encoding="utf-8")
    path = tmp_path / "workflow.yaml"
    base = _engine(tmp_path)
    environment = base._execution_session.environment
    backend = _RetainedDocker()
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    path.write_text(
        """workflow:
  name: asset-test
  entry_point: script
  workspace:
    persistence: on-failure
  bundle:
    assets: [asset.txt]
agents:
  - name: script
    type: script
    command: "true"
    execution:
      profile: docker
    routes:
      - to: $end
""",
        encoding="utf-8",
    )
    engine = WorkflowEngine(
        load_config(path),
        workflow_path=path,
        execution_environment=environment,
        run_context=RunContext(run_id="lifecycle-test"),
    )
    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ExecutionError, match="fake command failure"),
    ):
        await engine.run({})
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert checkpoint.resume_contract is not None
    original_digest = checkpoint.resume_contract["bundle_digest"]
    asset.write_text("after", encoding="utf-8")
    resumed = WorkflowEngine(
        load_config(path),
        workflow_path=path,
        execution_environment=environment,
        run_context=RunContext(run_id="lifecycle-test"),
    )
    assert (
        resumed._resume_contract()["workflow_digest"]
        == checkpoint.resume_contract["workflow_digest"]
    )
    with (
        patch.object(
            resumed._execution_session,
            "ensure_backends",
            wraps=resumed._execution_session.ensure_backends,
        ) as prep,
        patch.object(backend, "attach_run", wraps=backend.attach_run) as attach,
        patch.object(resumed, "_execute_loop", new_callable=AsyncMock) as dispatch,
        pytest.raises(CheckpointError, match="bundle_digest mismatch"),
    ):
        await resumed.resume("script", checkpoint=checkpoint)
    prep.assert_not_awaited()
    attach.assert_not_awaited()
    dispatch.assert_not_awaited()
    assert resumed._run_bundle is not None
    assert original_digest != resumed._run_bundle.digest
    assert backend.volume is True and backend.outcomes == [("failed", True)]


@pytest.mark.asyncio
async def test_precreate_verification_failure_does_not_mark_backend_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: attached verification before create cannot claim a Docker command ran.
    class VerifyBeforeCreate(_RetainedDocker):
        reject = True

        async def run_command(
            self,
            spec: CommandSpec,
            lease: WorkspaceLease | None,
            *,
            diagnostics=None,
            on_dispatch=None,
        ) -> CommandResult:
            if self.reject:
                raise WorkspaceAttachError("pre-create verification refused")
            return await super().run_command(
                spec, lease, diagnostics=diagnostics, on_dispatch=on_dispatch
            )

    backend = VerifyBeforeCreate()
    backend.fail_command = False
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    bundle = BundleRef("sha256:bundle", str(tmp_path), source_roots=((str(tmp_path), "main"),))
    engine = _engine(tmp_path, persistence="on-failure")
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=bundle,
        ),
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(ConfigurationError, match="pre-create verification refused"),
    ):
        await engine.run({})

    assert backend.attempts == [] and backend.marker is False
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert checkpoint.workspace is not None
    assert checkpoint.workspace["executed_backends"] == []

    backend.reject = False
    resumed = _engine(tmp_path, persistence="on-failure")
    with patch(
        "conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock, return_value=bundle
    ):
        await resumed.resume("script", checkpoint=checkpoint)
    assert backend.marker is True
    assert len(backend.attempts) == 1


@pytest.mark.asyncio
async def test_plain_docker_run_has_no_attempt_id_or_mint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: Docker commands without a retained policy keep the legacy spec and labels.
    class PlainDocker(_RetainedDocker):
        async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
            assert run.workspace_persistence is None
            self.volume = True
            return WorkspaceLease(run.run_id, "docker", "ephemeral", "volume")

    backend = PlainDocker()
    backend.fail_command = False
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    base = _engine(tmp_path)
    base.config.workflow.workspace = None
    assert base.workflow_path is not None
    base.workflow_path.write_text(base.config.model_dump_json(by_alias=True), encoding="utf-8")
    engine = WorkflowEngine(
        base.config,
        workflow_path=base.workflow_path,
        execution_environment=base._execution_session.environment,
        run_context=RunContext(run_id="plain-docker"),
    )
    bundle = BundleRef("sha256:bundle", str(tmp_path), source_roots=((str(tmp_path), "main"),))
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=bundle,
        ),
        patch.object(engine, "_mint_attempt", wraps=engine._mint_attempt) as mint,
    ):
        await engine.run({})
    mint.assert_not_called()
    assert backend.attempts == [None]


@pytest.mark.asyncio
async def test_template_failure_does_not_mark_docker_executed_before_first_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: render failures cannot make a retained first-use attach require a marker.
    backend = _RetainedDocker()
    backend.fail_command = False
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    bundle = BundleRef("sha256:bundle", str(tmp_path), source_roots=((str(tmp_path), "main"),))
    command = "{{ workflow.input.command }}"
    engine = _engine(tmp_path, persistence="on-failure", command=command)
    with (
        patch(
            "conductor.engine.workflow.prepare_run_bundle",
            new_callable=AsyncMock,
            return_value=bundle,
        ),
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(TemplateError),
    ):
        await engine.run({})

    assert backend.attempts == []
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    assert checkpoint.workspace is not None
    assert checkpoint.workspace["executed_backends"] == []
    assert backend.volume is True and backend.marker is False

    # Resume supplies the missing input without changing the recorded workflow source.
    resumed = _engine(tmp_path, persistence="on-failure", command=command)
    resumed.context.set_workflow_inputs({"command": "true"})
    with patch(
        "conductor.engine.workflow.prepare_run_bundle", new_callable=AsyncMock, return_value=bundle
    ):
        await resumed.resume("script", checkpoint=checkpoint)
    assert len(backend.attempts) == 1
    assert backend.marker is True


@pytest.mark.asyncio
async def test_plain_workflow_failure_checkpoint_keeps_legacy_envelope(tmp_path: Path) -> None:
    # Requirement: without a workspace block, lifecycle fields are absent from file and event.
    path = tmp_path / "legacy.yaml"
    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    config = WorkflowConfig(
        workflow=WorkflowDef(name="legacy", entry_point="script"),
        agents=[ScriptStepDef(name="script", command="{{ missing }}", timeout=None)],
    )
    path.write_text(config.model_dump_json(by_alias=True), encoding="utf-8")
    engine = WorkflowEngine(config, workflow_path=path, event_emitter=emitter)
    with (
        patch.object(CheckpointManager, "get_checkpoints_dir", return_value=tmp_path),
        pytest.raises(TemplateError),
    ):
        await engine.run({})

    assert engine._last_checkpoint_path is not None
    saved = json.loads(engine._last_checkpoint_path.read_text(encoding="utf-8"))
    assert set(saved) == {
        "version",
        "working_dir_base",
        "workflow_path",
        "workflow_hash",
        "created_at",
        "trigger",
        "failure",
        "inputs",
        "current_agent",
        "context",
        "limits",
        "copilot_session_ids",
        "copilot_session_cwds",
        "system",
        "instructions_preamble",
        "run_id",
        "event_log_path",
    }
    checkpoint_events = [event for event in events if event.type == "checkpoint_saved"]
    assert len(checkpoint_events) == 1
    assert "interrupted_step" not in checkpoint_events[0].data


@pytest.mark.parametrize(
    ("persistence", "outcome", "explicit", "retain"),
    [
        ("durable", "succeeded", False, True),
        ("durable", "failed", True, True),
        ("on-failure", "succeeded", False, False),
        ("on-failure", "failed", False, True),
        ("on-failure", "cancelled", False, True),
        ("on-failure", "failed", True, False),
    ],
)
def test_retention_disposition_table(
    tmp_path: Path,
    persistence: Literal["durable", "on-failure"],
    outcome: RunOutcome,
    explicit: bool,
    retain: bool,
) -> None:
    # Requirement: explicit failed termination removes only on-failure workspaces.
    engine = _engine(tmp_path, persistence=persistence)
    engine._explicit_terminal_failure = explicit
    assert engine._compute_workspace_retain(outcome) is retain
