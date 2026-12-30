"""Run-bundle preparation and manifest-driven backend lifecycle tests."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
import textwrap
from collections.abc import Callable, Mapping
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

import conductor.config.environment as environment_module
import conductor.engine.bundle_prep as bundle_prep
import conductor.engine.execution_resolution as resolution_module
from conductor.bundle.collector import CollectedAgentDependencies, CollectedBundle, _Collector
from conductor.bundle.errors import BundleRootEscapeError, BundleUnfetchedError
from conductor.bundle.model import BundleManifest
from conductor.config.environment import (
    AcaProfileOptions,
    DockerProfileOptions,
    EnvironmentDocument,
    ProfileDefinition,
    ResolvedEnvironment,
    builtin_local_environment,
)
from conductor.config.loader import load_config
from conductor.config.schema import WorkflowConfig
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.execution_resolution import ExecutionResolver, ExecutionResolverSession
from conductor.engine.run_manifest import (
    BACKEND_CAPABILITY_PROVIDERS,
    WorkspacePolicy,
    compile_run_manifest,
)
from conductor.engine.workflow import RunContext, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.exceptions import CheckpointError, ConfigurationError, ExecutionError
from conductor.execution import (
    BundleRef,
    CommandResult,
    CommandSpec,
    LocalRunnerBackend,
    RunnerCapabilities,
    RunOutcome,
    RunSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)
from conductor.execution import errors as execution_errors
from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.types import McpServerSpec, McpStdioTarget
from conductor.registry.cache import CACHE_LAYOUT_VERSION, _readiness_marker_payload, _sentinel_path


class StubBackend:
    instances = 0

    def __init__(self, name: str = "docker") -> None:
        type(self).instances += 1
        self.name = name
        self.prepare_calls: list[RunSpec] = []
        self.run_calls: list[CommandSpec] = []
        self.finalize_calls: list[tuple[WorkspaceLease, RunOutcome]] = []

    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            batch=True, sessions=False, shared_workspace=True, snapshots=False
        )

    async def open_mcp_stdio(
        self, spec: McpServerSpec, lease: WorkspaceLease | None
    ) -> McpStdioTarget:
        raise execution_errors.ExecutionSpecError("Test backend does not support direct stdio")

    async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
        self.prepare_calls.append(run)
        return WorkspaceLease(f"{self.name}-lease", self.name, "one")

    async def run_command(
        self,
        spec: CommandSpec,
        lease: WorkspaceLease | None,
        *,
        diagnostics: Any = None,
        on_dispatch: Any = None,
    ) -> CommandResult:
        del lease, diagnostics
        if on_dispatch is not None:
            on_dispatch()
        self.run_calls.append(spec)
        return CommandResult(
            outcome="completed",
            stdout=f"{spec.command}\n",
            stderr="",
            exit_code=0,
            resolved_command=spec.command,
            duration_seconds=0.0,
        )

    async def finalize_run(
        self, lease: WorkspaceLease, outcome: RunOutcome, *, retain: bool = False
    ) -> None:
        self.finalize_calls.append((lease, outcome))


class RecordingLocalBackend(LocalRunnerBackend):
    def __init__(self) -> None:
        super().__init__()
        self.prepare_calls: list[RunSpec] = []

    async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
        self.prepare_calls.append(run)
        return await super().prepare_run(run)


class RecordingDockerBackend(StubBackend):
    def __init__(self, name: str = "docker") -> None:
        super().__init__(name)
        self.attach_calls: list[tuple[RunSpec, WorkspaceIdentity, bool]] = []

    def capabilities(self) -> RunnerCapabilities:
        return replace(super().capabilities(), retained_workspace=True)

    async def prepare_run(self, run: RunSpec) -> WorkspaceLease:
        self.prepare_calls.append(run)
        return WorkspaceLease(run.run_id, self.name, "one")

    async def attach_run(
        self,
        run: RunSpec,
        identity: WorkspaceIdentity,
        *,
        expect_staged: bool = False,
    ) -> WorkspaceLease:
        self.attach_calls.append((run, identity, expect_staged))
        return WorkspaceLease(identity.lease_id, self.name, identity.incarnation)


@pytest.fixture
def docker_environment() -> ResolvedEnvironment:
    document = EnvironmentDocument(
        default="local",
        profiles={
            "local": ProfileDefinition(backend="local"),
            "docker": ProfileDefinition(
                backend="docker",
                docker=DockerProfileOptions(image="python:3.12"),
            ),
        },
    )
    return ResolvedEnvironment(
        document=document,
        name="test",
        source="path",
        path=None,
        digest="sha256:test",
    )


@pytest.fixture(autouse=True)
def docker_capability(monkeypatch: pytest.MonkeyPatch) -> None:
    backend = StubBackend()
    monkeypatch.setitem(BACKEND_CAPABILITY_PROVIDERS, "docker", backend)
    StubBackend.instances = 0


def _write_script_workflow(
    path: Path,
    *,
    profile: str | None = None,
    workflow_default: str | None = None,
) -> Path:
    lines = ["workflow:", f"  name: {path.stem}", "  entry_point: script"]
    if workflow_default is not None:
        lines.extend(["  defaults:", "    execution:", f"      profile: {workflow_default}"])
    lines.extend(["agents:", "  - name: script", "    type: script", "    command: ok"])
    if profile is not None:
        lines.extend(["    execution:", f"      profile: {profile}"])
    lines.extend(
        [
            "    routes:",
            "      - to: $end",
            "output:",
            '  result: "{{ script.output.stdout }}"',
        ]
    )
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def _write_mcp_workflow(path: Path, *, profile: str, mcp_name: str = "mcp") -> Path:
    path.write_text(
        textwrap.dedent(
            f"""\
            workflow:
              name: {path.stem}
              entry_point: done
              runtime:
                mcp_servers:
                  tools:
                    type: stdio
                    command: not-spawned
            agents:
              - name: done
                type: set
                value: ok
                routes:
                  - to: $end
              - name: {mcp_name}
                type: mcp
                server: tools
                tool: read
                execution:
                  profile: {profile}
                routes:
                  - to: $end
            output:
              result: "{{{{ done.output }}}}"
            """
        ),
        encoding="utf-8",
    )
    return path


def _manifest(path: Path, environment: ResolvedEnvironment):
    return compile_run_manifest(load_config(path), workflow_path=path, environment=environment)


def _observe_full_collections(
    monkeypatch: pytest.MonkeyPatch,
) -> list[tuple[Path, CollectedBundle]]:
    """Observe the real operation and return its untouched result to every caller."""
    observations: list[tuple[Path, CollectedBundle]] = []
    original = _Collector.collect

    def observed(collector: _Collector) -> CollectedBundle:
        result = original(collector)
        observations.append((collector.root_workflow, result))
        return result

    monkeypatch.setattr(_Collector, "collect", observed)
    return observations


def _worker_environment(worker: ProfileDefinition) -> ResolvedEnvironment:
    return ResolvedEnvironment(
        document=EnvironmentDocument(
            default="local",
            profiles={"local": ProfileDefinition(backend="local"), "worker": worker},
        ),
        name="test",
        source="path",
        path=None,
        digest="sha256:test",
    )


def _register_worker(monkeypatch: pytest.MonkeyPatch, backend: StubBackend) -> ResolvedEnvironment:
    monkeypatch.setattr(
        environment_module,
        "AVAILABLE_BACKEND_NAMES",
        environment_module.AVAILABLE_BACKEND_NAMES | {backend.name},
    )
    monkeypatch.setitem(BACKEND_CAPABILITY_PROVIDERS, backend.name, backend)
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, backend.name, lambda: backend)
    return _worker_environment(ProfileDefinition(backend=backend.name))


def _forbid_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bundle_prep, "scan_subworkflow_bundle_usage", lambda *a, **kw: pytest.fail("scan")
    )


async def test_shared_backend_root_bundle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: a resolved remote file consumer gets a published bundle without a new scan.
    backend = StubBackend("fictitious")
    environment = _register_worker(monkeypatch, backend)
    workflow = _write_script_workflow(tmp_path / "root.yaml", profile="worker")
    observations = _observe_full_collections(monkeypatch)
    _forbid_scan(monkeypatch)
    engine = WorkflowEngine(
        load_config(workflow), workflow_path=workflow, execution_environment=environment
    )

    assert await engine.run({}) == {"result": "ok\n"}
    assert len(backend.prepare_calls) == 1
    bundle = backend.prepare_calls[0].bundle
    assert bundle is not None
    assert len(observations) == 1
    assert bundle.digest == observations[0][1].manifest.bundle_digest
    published = Path(bundle.store_path) / "tree" / bundle.root / workflow.name
    assert published.read_bytes() == workflow.read_bytes()


def _write_worker_child_workflow(tmp_path: Path) -> tuple[Path, Path]:
    child = _write_script_workflow(tmp_path / "child.yaml", workflow_default="worker")
    root = tmp_path / "root.yaml"
    root.write_text(
        "workflow: {name: root, entry_point: child}\n"
        "agents:\n  - name: child\n    type: workflow\n    workflow: child.yaml\n"
        "    routes: [{to: $end}]\n",
        encoding="utf-8",
    )
    return root, child


async def test_shared_backend_child_bundle_from_precollected_nodes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: frozen child defaults trigger publication without a rescan or recollection.
    environment = _register_worker(monkeypatch, StubBackend("fictitious"))
    root, child = _write_worker_child_workflow(tmp_path)
    observations = _observe_full_collections(monkeypatch)
    manifest = _manifest(root, environment)
    assert manifest._preflight is not None
    manifest._preflight.collect()
    _forbid_scan(monkeypatch)

    bundle = await bundle_prep.prepare_run_bundle(manifest, root, environment)

    assert bundle is not None
    assert len(observations) == 1
    published = Path(bundle.store_path) / "tree" / bundle.root / child.name
    assert published.read_bytes() == child.read_bytes()


async def test_shared_backend_child_bundle_before_for_each_dispatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: the root announces the shared bundle before both for-each children run.
    backend = StubBackend("fictitious")
    environment = _register_worker(monkeypatch, backend)
    child = _write_script_workflow(tmp_path / "child.yaml", workflow_default="worker")
    root = tmp_path / "root.yaml"
    observations = _observe_full_collections(monkeypatch)
    root.write_text(
        "workflow: {name: root, entry_point: children, input: {items: {type: array}}}\n"
        "agents: []\n"
        "for_each:\n  - name: children\n    type: for_each\n"
        "    source: workflow.input.items\n    as: item\n"
        "    agent: {name: child, type: workflow, workflow: child.yaml}\n"
        "    routes: [{to: $end}]\n"
        'output: {result: "{{ children.outputs }}"}\n',
        encoding="utf-8",
    )
    events: list[WorkflowEvent] = []
    emitter = WorkflowEventEmitter()
    emitter.subscribe(events.append)
    engine = WorkflowEngine(
        load_config(root),
        workflow_path=root,
        execution_environment=environment,
        event_emitter=emitter,
    )

    await engine.run({"items": ["one", "two"]})

    started = next(event for event in events if event.type == "workflow_started")
    assert started.data["name"] == "root"
    assert len(backend.prepare_calls) == 1
    assert [call.command for call in backend.run_calls] == ["ok", "ok"]
    bundle = backend.prepare_calls[0].bundle
    assert bundle is not None
    assert started.data["system"]["bundle"]["digest"] == bundle.digest
    assert len(observations) == 1
    published = Path(bundle.store_path) / "tree" / bundle.root / child.name
    assert published.read_bytes() == child.read_bytes()


async def test_shared_backend_retained_resume(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: retained remote execution reattaches with the original published digest.
    backend = RecordingDockerBackend("fictitious")
    environment = _register_worker(monkeypatch, backend)
    workflow = _write_script_workflow(tmp_path / "root.yaml", profile="worker")
    workflow.write_text(
        workflow.read_text().replace(
            "  entry_point: script", "  entry_point: script\n  workspace: {persistence: durable}"
        ),
        encoding="utf-8",
    )
    engine = WorkflowEngine(
        load_config(workflow),
        workflow_path=workflow,
        execution_environment=environment,
        run_context=RunContext(run_id="shared-resume"),
    )
    original_store = engine.context.store

    def interrupt(name: str, value: Mapping[str, str | int]) -> None:
        if name == "script":
            monkeypatch.setattr(engine.context, "store", original_store)
            raise ExecutionError("interrupted after dispatch")
        original_store(name, value)

    monkeypatch.setattr(engine.context, "store", interrupt)
    with pytest.raises(ExecutionError, match="interrupted after dispatch"):
        await engine.run({})
    assert [call.command for call in backend.run_calls] == ["ok"]
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)

    result = await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)

    assert result == {"result": "ok\n"}
    assert len(backend.prepare_calls) == len(backend.attach_calls) == 1
    prepared = backend.prepare_calls[0].bundle
    attached = backend.attach_calls[0][0].bundle
    assert prepared is not None and prepared.digest
    assert attached is not None and attached.digest == prepared.digest
    assert checkpoint.resume_contract is not None
    assert checkpoint.resume_contract["bundle_digest"] == prepared.digest


def _forbid_materialization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        bundle_prep, "materialize_run_bundle", lambda *a, **kw: pytest.fail("materialize")
    )


def _register_batch_only_worker(monkeypatch: pytest.MonkeyPatch) -> ResolvedEnvironment:
    backend = StubBackend("fictitious")
    capabilities = replace(backend.capabilities(), shared_workspace=False)
    monkeypatch.setattr(backend, "capabilities", lambda: capabilities)
    return _register_worker(monkeypatch, backend)


@pytest.mark.parametrize("unused_aca", [False, True], ids=["batch", "unused-aca"])
async def test_nonshared_backend_skips_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unused_aca: bool
) -> None:
    # Requirement: batch alone and an unused ACA profile both leave bundle I/O disabled.
    if unused_aca:
        environment = _worker_environment(
            ProfileDefinition(
                backend="aca", aca=AcaProfileOptions(pool_endpoint="https://pool.invalid")
            )
        )
        workflow = _write_script_workflow(tmp_path / "root.yaml", profile="local")
    else:
        environment = _register_batch_only_worker(monkeypatch)
        workflow = _write_script_workflow(tmp_path / "root.yaml", profile="worker")
    manifest = _manifest(workflow, environment)
    _forbid_scan(monkeypatch)
    _forbid_materialization(monkeypatch)

    assert await bundle_prep.prepare_run_bundle(manifest, workflow, environment) is None


@pytest.mark.parametrize("precollected", [False, True], ids=["scan", "precollected"])
async def test_nonshared_backend_skips_child_bundle_with_unused_shared_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, precollected: bool
) -> None:
    # Requirement: an unused shared profile must not make a batch-only child consume a bundle.
    environment = _register_batch_only_worker(monkeypatch)
    environment.document.profiles["unused"] = ProfileDefinition(
        backend="docker", docker=DockerProfileOptions(image="python:3.12")
    )
    root, _ = _write_worker_child_workflow(tmp_path)
    manifest = _manifest(root, environment)
    assert manifest._preflight is not None
    if precollected:
        manifest._preflight.collect()
    scan = Mock(wraps=bundle_prep.scan_subworkflow_bundle_usage)
    monkeypatch.setattr(bundle_prep, "scan_subworkflow_bundle_usage", scan)
    _forbid_materialization(monkeypatch)

    assert await bundle_prep.prepare_run_bundle(manifest, root, environment) is None
    assert scan.called is not precollected


@pytest.mark.parametrize("steps", [1, 3])
async def test_preflight_collects_once_through_compile_and_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, steps: int
) -> None:
    # Requirement: eligible step count must not multiply full closure collection or change topology.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    skill = tmp_path / "skills/guide"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("---\nname: declared-guide\ndescription: Fixture.\n---\nBODY")
    workflow = tmp_path / "flow.yaml"
    workflow.write_text(
        json.dumps(
            {
                "workflow": {
                    "name": "once",
                    "entry_point": "step0",
                    "workspace": {"persistence": "durable"},
                    "runtime": {"provider": "openai", "skills": ["./skills/guide"]},
                },
                "agents": [
                    {"name": f"step{i}", "prompt": "fixture", "routes": [{"to": "$end"}]}
                    for i in range(steps)
                ],
            }
        )
    )
    observations = _observe_full_collections(monkeypatch)
    environment = builtin_local_environment()
    manifest = _manifest(workflow, environment)
    topologies: list[tuple[CollectedAgentDependencies, ...]] = []

    bundle = await bundle_prep.prepare_run_bundle(
        manifest, workflow, environment, on_topology=topologies.append
    )

    assert bundle is not None
    assert set(manifest.profiles) == {f"step{i}" for i in range(steps)}
    assert len(observations) == 1
    collected = observations[0][1]
    assert topologies[0] is collected.agent_dependencies
    assert json.loads((Path(bundle.store_path) / "bundle.json").read_text()) == (
        collected.manifest.model_dump(mode="json")
    )
    assert collected.manifest.skills_topology == {"guide": "tree/skills/guide/SKILL.md"}
    assert all(
        selection.skills[0].frontmatter_name == "declared-guide" for selection in topologies[0]
    )
    print(f"standalone steps={steps} collections={len(observations)}")


async def test_public_generations_recollect_once_and_refuse_changed_resume_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: generations are fresh, live-created cwd works, and changed source blocks resume.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    (tmp_path / "payload.txt").write_text("ORIGINAL")
    workflow = tmp_path / "flow.yaml"
    workflow.write_text(
        json.dumps(
            {
                "workflow": {
                    "name": "generations",
                    "entry_point": "first",
                    "workspace": {"persistence": "durable"},
                    "bundle": {"assets": ["payload.txt"]},
                },
                "agents": [
                    {
                        "name": "first",
                        "type": "script",
                        "command": sys.executable,
                        "args": [
                            "-c",
                            "from pathlib import Path; Path('created').mkdir(); "
                            "Path('created/payload.txt').write_text(Path('payload.txt').read_text())",
                        ],
                        "routes": [{"to": "second"}],
                    },
                    {
                        "name": "second",
                        "type": "script",
                        "command": sys.executable,
                        "working_dir": "created",
                        "args": [
                            "-c",
                            "from pathlib import Path; p=Path('attempt'); "
                            "n=int(p.read_text()) if p.exists() else 0; "
                            "p.write_text(str(n+1)); print(Path('payload.txt').read_text())",
                        ],
                        "routes": [{"to": "$end"}],
                    },
                ],
                "output": {"result": "{{ second.output.stdout }}"},
            }
        )
    )
    observations = _observe_full_collections(monkeypatch)
    engine = WorkflowEngine(
        load_config(workflow),
        workflow_path=workflow,
        skip_gates=True,
        run_context=RunContext(run_id="generation-fixture"),
    )
    constructor_count = len(observations)
    observations.clear()
    original_store = engine.context.store
    fail_once = True

    def store(name, value):
        nonlocal fail_once
        if name == "second" and fail_once:
            fail_once = False
            raise ExecutionError("fixture failure after real staged dispatch")
        original_store(name, value)

    monkeypatch.setattr(engine.context, "store", store)
    with pytest.raises(ExecutionError):
        await engine.run({})
    first = len(observations)
    assert engine._last_checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(engine._last_checkpoint_path)
    observations.clear()

    result = await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)
    second = len(observations)
    assert "ORIGINAL" in result["result"]
    observations.clear()
    (tmp_path / "payload.txt").write_text("CHANGED_SOURCE")
    with pytest.raises(CheckpointError, match="bundle_digest mismatch"):
        await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)
    third = len(observations)

    assert (constructor_count, first, second, third) == (1, 1, 1, 1)
    print(f"constructor={constructor_count} generation_collections={[first, second, third]}")


def test_late_child_gets_its_own_inherited_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: an unknown child cannot borrow the root's validated closure or retention grants.
    root = _write_script_workflow(tmp_path / "root.yaml")
    root.write_text(
        root.read_text().replace(
            "  entry_point: script", "  entry_point: script\n  workspace: {persistence: durable}"
        )
    )
    session = ExecutionResolverSession(builtin_local_environment())
    observations = _observe_full_collections(monkeypatch)
    ExecutionResolver(load_config(root), session, workflow_path=root, publish_manifest=True)
    observations.clear()
    child = _write_script_workflow(tmp_path / "late.yaml")

    manifest = ExecutionResolver(
        load_config(child), session, workflow_path=child, publish_manifest=False
    ).manifest

    assert manifest.profiles["script"].backend == "local"
    assert [path for path, _ in observations] == [child]
    child.write_text(
        "workflow: {name: late, entry_point: agent, runtime: {provider: hermes}}\n"
        "agents:\n  - name: agent\n    prompt: fixture\n    routes: [{to: $end}]\n"
    )
    with pytest.raises(ConfigurationError, match="managed_local_workspace"):
        ExecutionResolver(load_config(child), session, workflow_path=child, publish_manifest=False)


async def test_failed_generation_preflight_does_not_recollect_for_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, docker_environment: ResolvedEnvironment
) -> None:
    # Requirement: unavailable closure fails once before publication, without retrying collection.
    backend = StubBackend()
    capabilities = backend.capabilities()
    monkeypatch.setattr(
        backend, "capabilities", lambda: replace(capabilities, retained_workspace=True)
    )
    monkeypatch.setitem(BACKEND_CAPABILITY_PROVIDERS, "docker", backend)
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "docker", lambda: backend)
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "outside.txt").write_text("not authorized")
    path = _write_script_workflow(project / "flow.yaml", profile="docker")
    path.write_text(
        path.read_text().replace(
            "  entry_point: script",
            "  entry_point: script\n  workspace: {persistence: durable}\n"
            "  bundle: {assets: [../outside.txt]}",
        )
    )
    attempts = []
    original = _Collector.collect

    def observed(collector):
        attempts.append(collector.root_workflow)
        return original(collector)

    monkeypatch.setattr(_Collector, "collect", observed)
    engine = WorkflowEngine(
        load_config(path), workflow_path=path, execution_environment=docker_environment
    )

    with pytest.raises(BundleRootEscapeError):
        await engine.run({})

    assert attempts == [path]
    assert backend.prepare_calls == []


@pytest.mark.asyncio
async def test_docker_bundle_is_published_and_reused(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: Docker preflight publishes a sentinel-backed CAS entry and reuses it.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    workflow = _write_script_workflow(tmp_path / "workflow.yaml", profile="docker")
    manifest = _manifest(workflow, docker_environment)

    first = await bundle_prep.prepare_run_bundle(manifest, workflow, docker_environment)
    second = await bundle_prep.prepare_run_bundle(manifest, workflow, docker_environment)

    assert first is not None
    assert second == first
    assert first.digest.startswith("sha256:")
    assert (Path(first.store_path) / "bundle.json").is_file()


@pytest.mark.asyncio
async def test_registry_root_bundle_ref_uses_collected_logical_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: materialization identifies the root from collector mapping, not main's presence.
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    root = "registry/team/aaaaaaaaaaaa/nested"
    (home / "cache/registries/team/aaaaaaaaaaaa/nested").mkdir(parents=True)
    workflow = _write_script_workflow(
        home / "cache/registries/team/aaaaaaaaaaaa/nested/workflow.yaml", profile="docker"
    )
    bundle = await bundle_prep.materialize_run_bundle(workflow, docker_environment)

    assert bundle.root == root
    assert (Path(bundle.store_path) / "tree" / root / "workflow.yaml").is_file()


@pytest.mark.asyncio
async def test_environment_without_docker_profile_performs_zero_bundle_io(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: an ordinary local environment returns before every bundle I/O operation.
    environment = ResolvedEnvironment(
        document=EnvironmentDocument(
            default="local", profiles={"local": ProfileDefinition(backend="local")}
        ),
        name="local",
        source="builtin",
        path=None,
        digest="sha256:local",
    )
    workflow = _write_script_workflow(tmp_path / "workflow.yaml")
    manifest = _manifest(workflow, environment)
    monkeypatch.setattr(
        bundle_prep, "collect_bundle", lambda *args, **kwargs: pytest.fail("collect")
    )
    monkeypatch.setattr(
        bundle_prep, "publish_bundle", lambda *args, **kwargs: pytest.fail("publish")
    )
    monkeypatch.setattr(
        bundle_prep, "scan_subworkflow_docker_usage", lambda *args: pytest.fail("scan")
    )
    _forbid_scan(monkeypatch)

    assert await bundle_prep.prepare_run_bundle(manifest, workflow, environment) is None


@pytest.mark.parametrize("persistence", ["durable", "on-failure"])
async def test_retained_local_without_docker_materializes_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    persistence: str,
) -> None:
    # Requirement: retention triggers one offline bundle even without any Docker profile.
    environment = ResolvedEnvironment(
        document=EnvironmentDocument(
            default="local", profiles={"local": ProfileDefinition(backend="local")}
        ),
        name="local",
        source="builtin",
        path=None,
        digest="sha256:local",
    )
    workflow = _write_script_workflow(tmp_path / "workflow.yaml")
    # Backend retention capability activation belongs to the binding implementation.
    manifest = _manifest(workflow, environment).model_copy(
        update={"workspace": WorkspacePolicy(mode="shared", persistence=persistence)}
    )
    calls = 0
    publish = bundle_prep.publish_bundle

    def counted_publish(
        manifest: BundleManifest,
        files: Mapping[str, bytes],
        links: Mapping[str, str],
        *,
        on_warning: Callable[[str], None] | None = None,
    ) -> Path:
        nonlocal calls
        calls += 1
        return publish(manifest, files, links, on_warning=on_warning)

    monkeypatch.setattr(bundle_prep, "publish_bundle", counted_publish)
    topologies: list[tuple[CollectedAgentDependencies, ...]] = []

    bundle = await bundle_prep.prepare_run_bundle(
        manifest, workflow, environment, on_topology=topologies.append
    )

    assert calls == 1
    assert bundle is not None
    assert topologies == [()]
    assert (Path(bundle.store_path) / "tree" / bundle.root / workflow.name).is_file()


async def test_ephemeral_local_and_technical_retained_local_do_not_collect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: neither ephemeral local nor a technical lease opts into file collection.
    environment = replace(
        docker_environment,
        document=EnvironmentDocument(
            default="local", profiles={"local": ProfileDefinition(backend="local")}
        ),
    )
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "workflow:\n  name: technical\n  entry_point: done\n"
        "agents:\n  - name: done\n    type: set\n    value: '1'\n"
        "    routes:\n      - to: $end\n",
        encoding="utf-8",
    )
    manifest = _manifest(workflow, environment)
    monkeypatch.setattr(
        bundle_prep, "collect_bundle", lambda *args, **kwargs: pytest.fail("collect")
    )
    monkeypatch.setattr(
        bundle_prep, "publish_bundle", lambda *args, **kwargs: pytest.fail("publish")
    )

    results = [
        await bundle_prep.prepare_run_bundle(
            manifest.model_copy(
                update={"workspace": WorkspacePolicy(mode="shared", persistence=persistence)}
            ),
            workflow,
            environment,
        )
        for persistence in ("ephemeral", "durable")
    ]

    assert results == [None, None]


async def test_retained_local_workflow_with_set_child_skips_materialization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a retained workflow step is not a file consumer when its child only sets data.
    environment = builtin_local_environment()
    root = tmp_path / "root.yaml"
    root.write_text(
        "workflow: {name: root, entry_point: child, workspace: {persistence: durable}}\n"
        "agents:\n  - name: child\n    type: workflow\n    workflow: child.yaml\n"
        "    routes: [{to: $end}]\n",
        encoding="utf-8",
    )
    (tmp_path / "child.yaml").write_text(
        "workflow: {name: child, entry_point: done}\n"
        "agents:\n  - {name: done, type: set, value: ok, routes: [{to: $end}]}\n",
        encoding="utf-8",
    )
    manifest = _manifest(root, environment)
    _forbid_materialization(monkeypatch)

    assert await bundle_prep.prepare_run_bundle(manifest, root, environment) is None


@pytest.mark.parametrize("child_reference", ["child.yaml", "missing@acme/flows#main"])
async def test_retained_local_scans_child_closure_offline(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
    child_reference: str,
) -> None:
    # Requirement: inherited retention includes local children and refuses cold-cache children.
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    child = _write_script_workflow(tmp_path / "child.yaml")
    root = tmp_path / "root.yaml"
    root.write_text(
        "workflow:\n  name: parent\n  entry_point: child\nagents:\n"
        f"  - name: child\n    type: workflow\n    workflow: {child_reference}\n"
        "    routes:\n      - to: $end\n",
        encoding="utf-8",
    )
    manifest = _manifest(root, docker_environment).model_copy(
        update={"workspace": WorkspacePolicy(mode="shared", persistence="durable")}
    )

    if child_reference == "child.yaml":
        bundle = await bundle_prep.prepare_run_bundle(manifest, root, docker_environment)
        assert bundle is not None
        assert (Path(bundle.store_path) / "tree/main" / child.name).is_file()
    else:
        with pytest.raises(BundleUnfetchedError):
            await bundle_prep.prepare_run_bundle(manifest, root, docker_environment)
        assert not (home / "cache/bundles").exists()
        assert not (home / "workspaces").exists()


async def test_retained_local_escape_fails_before_publication(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: authorizing local retention does not authorize undeclared external files.
    project = tmp_path / "project"
    project.mkdir()
    (tmp_path / "outside.md").write_text("outside", encoding="utf-8")
    workflow = project / "workflow.yaml"
    workflow.write_text(
        "workflow:\n  name: escape\n  entry_point: agent\nagents:\n"
        "  - name: agent\n    prompt: !file ../outside.md\n    routes:\n      - to: $end\n",
        encoding="utf-8",
    )
    manifest = _manifest(workflow, docker_environment).model_copy(
        update={"workspace": WorkspacePolicy(mode="shared", persistence="durable")}
    )
    monkeypatch.setattr(
        bundle_prep, "publish_bundle", lambda *args, **kwargs: pytest.fail("publish")
    )

    with pytest.raises(BundleRootEscapeError):
        await bundle_prep.prepare_run_bundle(manifest, workflow, docker_environment)


@pytest.mark.asyncio
@pytest.mark.parametrize("profile", ["local", "docker"])
async def test_programmatic_docker_environment_requires_file(
    tmp_path: Path,
    docker_environment: ResolvedEnvironment,
    profile: str,
) -> None:
    # Requirement: a Docker-capable environment cannot scan child workflows without a root file.
    workflow = _write_script_workflow(tmp_path / "workflow.yaml", profile=profile)
    manifest = compile_run_manifest(
        load_config(workflow), workflow_path=None, environment=docker_environment
    )

    with pytest.raises(ConfigurationError, match="programmatic engine construction"):
        await bundle_prep.prepare_run_bundle(manifest, None, docker_environment)


@pytest.mark.parametrize("profile_source", ["workflow-default", "environment-default"])
def test_scan_finds_child_docker_from_effective_profile_chain(
    tmp_path: Path,
    docker_environment: ResolvedEnvironment,
    profile_source: str,
) -> None:
    # Requirement: closure scanning uses the compiler's workflow-default/environment-default chain.
    if profile_source == "environment-default":
        document = docker_environment.document.model_copy(update={"default": "docker"})
        environment = ResolvedEnvironment(
            document=document,
            name=docker_environment.name,
            source=docker_environment.source,
            path=None,
            digest=docker_environment.digest,
        )
        child = _write_script_workflow(tmp_path / "child.yaml")
    else:
        environment = docker_environment
        child = _write_script_workflow(tmp_path / "child.yaml", workflow_default="docker")
    root = tmp_path / "root.yaml"
    root.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: root
              entry_point: child
            agents:
              - name: child
                type: workflow
                workflow: child.yaml
                execution:
                  profile: local
                routes:
                  - to: $end
            """
        ),
        encoding="utf-8",
    )

    assert child.is_file()
    assert bundle_prep.scan_subworkflow_docker_usage(root, environment) is True


def test_scan_finds_cached_registry_child_docker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: scan resolution matches the collector's offline registry-cache semantics.
    sha = "a" * 40
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    cache = home / "cache" / "registries"
    child = cache / "_adhoc" / "acme" / "flows" / sha[:12] / "nested" / "child.yaml"
    child.parent.mkdir(parents=True)
    _write_script_workflow(child, profile="docker")
    metadata = cache / "_adhoc" / "acme" / "flows" / "_meta" / sha[:12]
    metadata.mkdir(parents=True)
    (metadata / "source.json").write_text(
        json.dumps(
            {
                "cache_layout_version": CACHE_LAYOUT_VERSION,
                "registry_type": "github",
                "source": "acme/flows",
                "full_sha": sha,
            }
        ),
        encoding="utf-8",
    )
    (metadata / "index.yaml").write_text(
        "workflows:\n  child:\n    description: ''\n    path: nested/child.yaml\n",
        encoding="utf-8",
    )
    sentinel = _sentinel_path("_adhoc/acme/flows", sha, "child")
    sentinel.parent.mkdir(parents=True, exist_ok=True)
    sentinel.write_text(_readiness_marker_payload({}), encoding="utf-8")
    root = tmp_path / "root.yaml"
    root.write_text(
        textwrap.dedent(
            f"""\
            workflow:
              name: root
              entry_point: child
            agents:
              - name: child
                type: workflow
                workflow: child@acme/flows#{sha}
                execution:
                  profile: local
                routes:
                  - to: $end
            """
        ),
        encoding="utf-8",
    )

    assert bundle_prep.scan_subworkflow_docker_usage(root, docker_environment) is True


@pytest.mark.asyncio
async def test_unfetched_subworkflow_is_a_typed_hard_error(
    tmp_path: Path, docker_environment: ResolvedEnvironment
) -> None:
    # Requirement: an unknown offline child triggers collection and preserves BundleUnfetchedError.
    root = tmp_path / "root.yaml"
    root.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: root
              entry_point: child
            agents:
              - name: child
                type: workflow
                workflow: missing@acme/flows#main
                execution:
                  profile: local
                routes:
                  - to: $end
            """
        ),
        encoding="utf-8",
    )

    with pytest.raises(BundleUnfetchedError, match="not available for bundling") as caught:
        await bundle_prep.prepare_run_bundle(
            _manifest(root, docker_environment), root, docker_environment
        )
    assert "plugin fetch" in str(caught.value)


@pytest.mark.asyncio
async def test_uncached_plugin_source_is_incomplete_before_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: plugin-source cache misses use descriptor.incomplete and never publish.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: incomplete
              entry_point: script
              runtime:
                plugin_sources:
                  acme:
                    source: acme/plugins
            agents:
              - name: script
                type: script
                command: ok
                execution:
                  profile: docker
                routes:
                  - to: $end
            """
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        bundle_prep, "publish_bundle", lambda *args, **kwargs: pytest.fail("publish")
    )

    with pytest.raises(ConfigurationError, match="plugin-source:acme") as caught:
        await bundle_prep.prepare_run_bundle(
            _manifest(workflow, docker_environment), workflow, docker_environment
        )
    assert "bundle build" in str(caught.value)


@pytest.mark.asyncio
async def test_factory_constructs_registered_backend_and_rejects_unknown(
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: tests can register one factory while genuinely unknown names remain errors.
    backend = StubBackend("fictitious")
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "fictitious", lambda: backend)
    session = ExecutionResolverSession(docker_environment)

    await session.ensure_backends(["fictitious"])
    await session.ensure_backends(["fictitious"])
    assert session.backends["fictitious"] is backend
    with pytest.raises(ConfigurationError, match="unknown"):
        await session.ensure_backends(["unknown"])


@pytest.mark.asyncio
async def test_concurrent_late_discovery_serializes_bundle_and_prepare(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: concurrent child discovery creates, bundles, and prepares one backend once.
    backend = StubBackend("fictitious")
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "fictitious", lambda: backend)
    calls = 0
    entered = asyncio.Event()
    release = asyncio.Event()

    async def fake_materialize(
        path: Path | None,
        environment: ResolvedEnvironment,
        *,
        on_topology: Callable[[tuple[CollectedAgentDependencies, ...]], None] | None = None,
        _preflight: resolution_module.RunPreflight | None = None,
    ) -> BundleRef:
        nonlocal calls
        del path, environment
        calls += 1
        entered.set()
        await asyncio.wait_for(release.wait(), timeout=5)
        if on_topology is not None:
            on_topology(())
        return BundleRef("sha256:" + "a" * 64, str(tmp_path / "bundle"))

    monkeypatch.setattr(resolution_module, "materialize_run_bundle", fake_materialize)
    session = ExecutionResolverSession(docker_environment)
    await session.prepare_leases(RunSpec("run", "root"), workflow_path=tmp_path / "root.yaml")

    async with asyncio.TaskGroup() as tasks:
        tasks.create_task(session.ensure_backends(["fictitious"]))
        try:
            await asyncio.wait_for(entered.wait(), timeout=5)
            tasks.create_task(session.ensure_backends(["fictitious"]))
        finally:
            release.set()

    assert calls == 1
    assert backend.prepare_calls == [session._root_run_spec]
    assert session.lease_for_backend("fictitious") is not None


@pytest.mark.asyncio
async def test_programmatic_late_discovery_requires_root_workflow_file(
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: defensive late materialization reports the eager path's programmatic error.
    monkeypatch.setitem(
        resolution_module.BACKEND_FACTORIES,
        "fictitious",
        lambda: StubBackend("fictitious"),
    )
    session = ExecutionResolverSession(docker_environment)
    await session.prepare_leases(RunSpec("run", "root"))

    with pytest.raises(ConfigurationError, match="programmatic engine construction"):
        await session.ensure_backends(["fictitious"])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_before_checkpoint", [False, True])
async def test_docker_mcp_run_and_resume_share_prepared_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
    cancel_before_checkpoint: bool,
) -> None:
    # Requirement: failure/cancellation checkpoints restore the prepared workspace bundle.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    monkeypatch.setitem(BACKEND_CAPABILITY_PROVIDERS, "docker", DockerRunnerBackend())
    docker_backend = RecordingDockerBackend()
    local_backend = RecordingLocalBackend()
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "docker", lambda: docker_backend)
    workflow = _write_mcp_workflow(tmp_path / "workflow.yaml", profile="docker")
    workflow.write_text(
        workflow.read_text().replace(
            "  entry_point: done\n",
            "  entry_point: done\n  workspace: {persistence: durable}\n",
        ),
        encoding="utf-8",
    )
    session = ExecutionResolverSession(docker_environment, default_backend=local_backend)
    engine = WorkflowEngine(
        load_config(workflow),
        workflow_path=workflow,
        run_context=RunContext(run_id="docker-mcp-bundle"),
        _execution_session=session,
    )
    if cancel_before_checkpoint:
        entered_loop = asyncio.Event()
        original_loop = engine._execute_loop

        async def pause_after_preparation(_current_agent_name: str) -> dict[str, Any]:
            engine._current_agent_name = _current_agent_name
            entered_loop.set()
            await asyncio.Event().wait()
            raise AssertionError("unreachable after cancellation")

        monkeypatch.setattr(engine, "_execute_loop", pause_after_preparation)
        run_task = asyncio.create_task(engine.run({}))
        await asyncio.wait_for(entered_loop.wait(), timeout=5)
        run_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run_task
        monkeypatch.setattr(engine, "_execute_loop", original_loop)
        checkpoint_path = engine.handle_dashboard_stop("fixture cancellation after preparation")
        assert checkpoint_path is not None
    else:
        original_store = engine.context.store
        fail_once = True

        def fail_after_first_preparation(name: str, value: Any) -> None:
            nonlocal fail_once
            if name == "done" and fail_once:
                fail_once = False
                raise ExecutionError("fixture stop after preparation")
            original_store(name, value)

        monkeypatch.setattr(engine.context, "store", fail_after_first_preparation)
        with pytest.raises(ExecutionError, match="fixture stop"):
            await engine.run({})
        checkpoint_path = engine._last_checkpoint_path
    assert checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(checkpoint_path)

    result = await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)

    assert result == {"result": "ok"}
    assert len(docker_backend.prepare_calls) == 1
    assert len(docker_backend.attach_calls) == 1
    assert len(local_backend.prepare_calls) == 2
    attached = docker_backend.attach_calls[0][0]
    assert attached.workspace_persistence == "durable"
    for run in (docker_backend.prepare_calls[0], attached, *local_backend.prepare_calls):
        assert run.bundle is not None


async def test_docker_mcp_child_contributes_to_root_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: a compiled Docker-only MCP child is included in the common bundle.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    monkeypatch.setitem(BACKEND_CAPABILITY_PROVIDERS, "docker", DockerRunnerBackend())
    docker_backend = StubBackend("docker")
    local_backend = RecordingLocalBackend()
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "docker", lambda: docker_backend)
    document = docker_environment.document.model_copy(deep=True)
    document.profiles["child-docker"] = ProfileDefinition(
        backend="docker",
        docker=DockerProfileOptions(image="child:image"),
    )
    environment = replace(docker_environment, document=document)
    child = _write_mcp_workflow(tmp_path / "child.yaml", profile="child-docker")
    root = tmp_path / "root.yaml"
    root.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: root
              entry_point: done
            agents:
              - name: done
                type: set
                value: ok
                routes:
                  - to: $end
              - name: root_script
                type: script
                command: not-run
                execution:
                  profile: docker
                routes:
                  - to: $end
              - name: child
                type: workflow
                workflow: child.yaml
                execution:
                  profile: local
                routes:
                  - to: $end
            output:
              result: "{{ done.output }}"
            """
        ),
        encoding="utf-8",
    )
    session = ExecutionResolverSession(environment, default_backend=local_backend)
    engine = WorkflowEngine(
        load_config(root),
        workflow_path=root,
        _execution_session=session,
    )

    result = await engine.run({})

    assert result == {"result": "ok"}
    assert len(docker_backend.prepare_calls) == 1
    assert docker_backend.prepare_calls[0].bundle == local_backend.prepare_calls[0].bundle
    assert docker_backend.run_calls == []
    assert engine._run_bundle is not None
    assert (Path(engine._run_bundle.store_path) / "tree/main" / child.name).is_file()


async def test_local_mcp_needs_no_bundle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: local MCP keeps zero bundle I/O.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    local_backend = RecordingLocalBackend()
    workflow = _write_mcp_workflow(tmp_path / "local.yaml", profile="local")
    session = ExecutionResolverSession(docker_environment, default_backend=local_backend)
    engine = WorkflowEngine(
        load_config(workflow),
        workflow_path=workflow,
        _execution_session=session,
    )

    result = await engine.run({})

    assert result == {"result": "ok"}
    assert engine._run_bundle is None
    assert local_backend.prepare_calls[0].bundle is None


def test_qualified_docker_mcp_identity_selects_its_own_profile(
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: inline and top-level MCP steps resolve their own profiles.
    monkeypatch.setitem(BACKEND_CAPABILITY_PROVIDERS, "docker", DockerRunnerBackend())
    document = docker_environment.document.model_copy(deep=True)
    document.profiles["alternate"] = ProfileDefinition(
        backend="docker",
        docker=DockerProfileOptions(image="alternate:image"),
    )
    environment = replace(docker_environment, document=document)
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "identity",
                "entry_point": "z_top",
                "runtime": {"mcp_servers": {"tools": {"type": "stdio", "command": "not-spawned"}}},
            },
            "agents": [
                {
                    "name": "z_top",
                    "type": "mcp",
                    "server": "tools",
                    "tool": "read",
                    "execution": {"profile": "docker"},
                }
            ],
            "for_each": [
                {
                    "name": "a_group",
                    "type": "for_each",
                    "source": "workflow.input.items",
                    "as": "item",
                    "agent": {
                        "name": "inner",
                        "type": "mcp",
                        "server": "tools",
                        "tool": "read",
                        "execution": {"profile": "alternate"},
                    },
                }
            ],
        }
    )
    manifest = compile_run_manifest(config, workflow_path=None, environment=environment)
    assert manifest.profiles["for_each.a_group.agent"].profile == "alternate"
    assert manifest.profiles["z_top"].profile == "docker"


async def test_root_preflight_bundles_child_docker_before_child_construction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: closure scan prepares bundle metadata before either child constructor runs.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    docker_backend = StubBackend("docker")
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "docker", lambda: docker_backend)
    _write_script_workflow(tmp_path / "child.yaml", profile="docker")
    root = tmp_path / "root.yaml"
    root.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: root
              entry_point: child
            agents:
              - name: child
                type: workflow
                workflow: child.yaml
                execution:
                  profile: local
                routes:
                  - to: $end
            output:
              result: "{{ child.output.result }}"
            """
        ),
        encoding="utf-8",
    )
    events: list[WorkflowEvent] = []
    emitter = WorkflowEventEmitter()
    emitter.subscribe(events.append)
    engine = WorkflowEngine(
        load_config(root),
        workflow_path=root,
        execution_environment=docker_environment,
        event_emitter=emitter,
    )

    result = await engine.run({})

    assert result == {"result": "ok\n"}
    started = next(event for event in events if event.type == "workflow_started")
    assert started.data["system"]["bundle"]["digest"].startswith("sha256:")
    assert len(docker_backend.prepare_calls) == 1
    assert docker_backend.prepare_calls[0].bundle is not None
    # Requirement: the script uses the bundle published by the root workflow.
    assert docker_backend.prepare_calls[0].bundle == engine._run_bundle
    assert [call.command for call in docker_backend.run_calls] == ["ok"]


@pytest.mark.asyncio
async def test_for_each_child_constructor_discovers_docker_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: the for-each child-constructor path ensures its own manifest's backend.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    docker_backend = StubBackend("docker")
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "docker", lambda: docker_backend)
    _write_script_workflow(tmp_path / "child.yaml", profile="docker")
    root = tmp_path / "root.yaml"
    root.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: root
              entry_point: children
              input:
                items:
                  type: array
            agents: []
            for_each:
              - name: children
                type: for_each
                source: workflow.input.items
                as: item
                agent:
                  name: child
                  type: workflow
                  workflow: child.yaml
                  execution:
                    profile: local
                routes:
                  - to: $end
            output:
              result: "{{ children.outputs }}"
            """
        ),
        encoding="utf-8",
    )
    engine = WorkflowEngine(
        load_config(root),
        workflow_path=root,
        execution_environment=docker_environment,
    )

    await engine.run({"items": ["one", "two"]})

    assert len(docker_backend.prepare_calls) == 1
    assert [call.command for call in docker_backend.run_calls] == ["ok", "ok"]


@pytest.mark.asyncio
async def test_mixed_backends_warn_and_execute_with_stub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    docker_environment: ResolvedEnvironment,
) -> None:
    # Requirement: a root mixed-script manifest logs both backend names at run time.
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    docker_backend = StubBackend("docker")
    monkeypatch.setitem(resolution_module.BACKEND_FACTORIES, "docker", lambda: docker_backend)
    workflow = tmp_path / "mixed.yaml"
    workflow.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: mixed
              entry_point: local_step
            agents:
              - name: local_step
                type: script
                command: local
                execution:
                  profile: local
                routes:
                  - to: docker_step
              - name: docker_step
                type: script
                command: docker
                execution:
                  profile: docker
                routes:
                  - to: $end
            output:
              result: "{{ docker_step.output.stdout }}"
            """
        ),
        encoding="utf-8",
    )
    engine = WorkflowEngine(
        load_config(workflow),
        workflow_path=workflow,
        execution_environment=docker_environment,
    )
    engine._execution_session.backends["local"] = StubBackend("local")

    with caplog.at_level(logging.WARNING, logger="conductor.engine.workflow"):
        result = await engine.run({})

    assert result == {"result": "docker\n"}
    warnings = [
        record.getMessage()
        for record in caplog.records
        if "mixed script execution backends" in record.getMessage()
    ]
    assert warnings == ["Workflow uses mixed script execution backends: docker, local"]
    assert [call.command for call in docker_backend.run_calls] == ["docker"]


async def test_standalone_oci_reuses_verified_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: a standalone OCI source supplies the verified tree without a filesystem scan.
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.loader import ConfigLoader
    from tests.oci_handoff_fixture import publish_artifact

    files = OciWorkflowFiles(publish_artifact("standalone", questions=False).select())
    environment = builtin_local_environment()
    manifest = compile_run_manifest(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        environment=environment,
        oci_files=files,
    )
    _forbid_scan(monkeypatch)
    _forbid_materialization(monkeypatch)

    bundle = await bundle_prep.prepare_run_bundle(
        manifest, files.entrypoint, environment, oci_files=files
    )

    assert bundle is not None
    assert bundle.digest == files.source.identity.bundle_digest
    assert bundle.store_path == str(files.source.store_path)


async def test_composition_refuses_reserved_casefolded_root_before_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: even a case alias of tree/oci in the root refuses projection
    # before workspace staging, without altering the verified source.
    from conductor.bundle.errors import BundleError
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.config.loader import ConfigLoader
    from tests.oci_handoff_fixture import publish_artifact, publish_composition

    root = "oci://registry.example/root:v1"
    child = "oci://registry.example/child:v1"
    parent = publish_artifact(
        "root",
        authored_steps=f"- {{name: step, type: workflow, workflow: '{child}'}}\n",
        children=(child,),
        packed_include="tree/OCI/steps.yaml",
    )
    files = OciWorkflowFiles(
        publish_composition(root, {root: parent, child: publish_artifact("leaf", questions=False)})
    )
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        oci_files=files,
    )
    manifest = files.source.store_path / "bundle.json"
    original = manifest.read_bytes()
    with pytest.raises(BundleError, match="reserved tree/oci"):
        await engine.run({})
    assert not list(tmp_path.rglob("conductor-composition-*"))
    assert manifest.read_bytes() == original
