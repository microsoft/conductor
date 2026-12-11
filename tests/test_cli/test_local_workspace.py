"""Both synchronous CLI entry points with the real registry and retained filesystem."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from functools import wraps
from hashlib import sha256
from pathlib import Path
from typing import Literal, assert_never

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.config.loader import load_config
from conductor.config.schema import ScriptStepDef
from conductor.engine.checkpoint import CheckpointManager
from conductor.execution.local import LocalRunnerBackend
from conductor.execution.local_process_scope import LocalProcessScopeController
from conductor.execution.types import (
    CommandResult,
    CommandSpec,
    LocalWorkspaceBinding,
    RunOutcome,
    WorkspaceLease,
)
from tests.test_engine.test_local_workspace_lifecycle import Provider, flow
from tests.test_engine.test_local_workspace_lifecycle import (
    retained_capability as retained_capability,
)


@pytest.mark.parametrize(
    "cwd,settings",
    [
        (".", None),
        ("../sibling", None),
        ("../../sibling", None),
        ("external-absolute", None),
        ("impossible-live-root", None),
        (".", "../settings"),
        (".", "../../../settings"),
    ],
)
def test_packed_child_cwd_validate_and_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cwd: str, settings: str | None
) -> None:
    # Requirement: retained OCI validates and runs children against the same verified tree.
    from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
    from conductor.bundle.oci import OciBinding, parse_oci_reference, prepare_oci_config
    from conductor.bundle.oci_receipts import record_receipt
    from conductor.bundle.store import publish_bundle

    home = tmp_path / "conductor"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    environment = tmp_path / "local.yaml"
    environment.write_text("default: local\nprofiles:\n  local: {backend: local}\n")
    root = "tree/main" if settings is not None or cwd != "." else "tree"
    marker = "verified-root-marker" if cwd == "." else "verified-sibling-marker"
    refusal = "escapes its tree" if cwd == "../../sibling" else None
    if cwd == "external-absolute":
        outside = tmp_path / "outside"
        outside.mkdir()
        cwd = outside.as_posix()
        refusal = "outside its tree"
    if cwd == "impossible-live-root":
        # An impossible run ID is not a potential live binding, even before a run is selected.
        cwd = (home / "workspaces" / "run:fixture" / "local" / "work" / "sibling").as_posix()
        refusal = "outside its tree"
    sources: dict[str, tuple[str, Literal["workflow", "subworkflow", "asset"], str]] = {
        f"{root}/root.yaml": (
            "workflow:\n"
            "  name: root\n"
            "  entry_point: call\n"
            "  workspace: {mode: shared, persistence: durable}\n"
            "agents:\n"
            "  - name: call\n"
            "    type: workflow\n"
            "    workflow: ./nested/child.yaml\n"
            "    routes: [{to: '$end'}]\n"
            "output: {marker: '{{ call.output.marker }}'}\n",
            "workflow",
            "workflow:root",
        ),
        f"{root}/nested/child.yaml": (
            "workflow: {name: child, entry_point: read}\n"
            "agents:\n"
            "  - name: read\n"
            "    type: script\n"
            f"    command: {json.dumps(sys.executable)}\n"
            '    args: ["-c", "from pathlib import Path; '
            "print(Path('result.txt').read_text())\"]\n"
            f"    working_dir: {json.dumps(cwd)}\n"
            "    routes: [{to: '$end'}]\n"
            "output: {marker: '{{ read.output.stdout | trim }}'}\n",
            "subworkflow",
            "workflow:child",
        ),
        ("tree/result.txt" if cwd == "." else "tree/sibling/result.txt"): (
            marker,
            "asset",
            "fixture",
        ),
    }
    settings_dispatches: list[Path] = []
    if settings is not None:
        # Requirement: child settings use the child YAML base, while cwd uses the entrypoint.
        from conductor.config.schema import AgentDef
        from conductor.execution.types import ManagedWorkspaceContext
        from conductor.providers.base import AgentOutput
        from tests.test_engine.test_local_workspace_agents import RecordingProvider

        if settings == "../../../settings":
            refusal = "escapes its tree"

        class SettingsProvider(RecordingProvider, abstract=True):
            async def execute(
                self, agent: AgentDef, *args: object, **kwargs: object
            ) -> AgentOutput:
                workspace = kwargs["managed_workspace"]
                assert isinstance(workspace, ManagedWorkspaceContext)
                live = Path(workspace.root) / "work"
                assert agent.working_dir == str(live / "main")
                assert agent.settings_dir == str(live / "main/settings")
                settings_dispatches.append(live)
                contents = (live / "main/settings/result.txt").read_text(encoding="utf-8")
                return AgentOutput(content={"marker": contents}, raw_response="")

        provider = SettingsProvider()

        async def create(**kwargs: object) -> SettingsProvider:
            return provider

        monkeypatch.setattr("conductor.providers.registry.create_provider", create)
        sources[f"{root}/root.yaml"] = (
            sources[f"{root}/root.yaml"][0].replace(
                "  entry_point: call\n",
                "  entry_point: call\n  runtime: {provider: claude-agent-sdk}\n",
            ),
            "workflow",
            "workflow:root",
        )
        sources[f"{root}/nested/child.yaml"] = (
            "workflow: {name: child, entry_point: read}\n"
            "agents:\n"
            "  - name: read\n"
            "    prompt: read fixture\n"
            f"    settings_dir: {json.dumps(settings)}\n"
            "    routes: [{to: '$end'}]\n"
            "output: {marker: '{{ read.output.marker }}'}\n",
            "subworkflow",
            "workflow:child",
        )
        marker = "child-settings-marker"
        sources[f"{root}/settings/result.txt"] = (marker, "asset", "fixture")
        sources["tree/settings/result.txt"] = ("root-relative-decoy", "asset", "fixture")
    files = {path: text.encode() for path, (text, _, _) in sources.items()}
    entries = tuple(
        BundleEntry(
            logical_path=path,
            kind="file",
            size=len(files[path]),
            digest=f"sha256:{sha256(files[path]).hexdigest()}",
            executable=False,
            link_target=None,
            origin_kind=kind,
            origin_detail=detail,
        )
        for path, (_, kind, detail) in sources.items()
    )
    manifest = BundleManifest(
        version=1,
        bundle_digest=compute_bundle_digest(entries, {}, {}),
        entries=entries,
        skills_topology={},
        plugins_topology={},
    )
    publish_bundle(manifest, files, {})
    binding = OciBinding(
        kind="workflow",
        owner=f"{root}/root.yaml",
        ref_digest=f"sha256:{sha256(b'./nested/child.yaml').hexdigest()}",
        targets=(f"{root}/nested/child.yaml",),
    )
    config, raw = prepare_oci_config(manifest, (binding,))
    digest = f"sha256:{sha256(raw).hexdigest()}"
    pin = f"oci://registry.example/packed-cwd@{digest}"
    record_receipt(parse_oci_reference(pin), digest, config)

    runner = CliRunner()
    args = [pin, "--environment", str(environment)]
    validation = runner.invoke(app, ["validate", *args])
    execution = runner.invoke(app, ["--silent", "run", *args, "--no-interactive"])
    if refusal is not None:
        assert validation.exit_code == 1, validation.output
        assert execution.exit_code == 1, execution.output
        assert refusal in validation.output
        assert refusal in execution.output
        assert not list((home / "workspaces").glob("*/local/work"))
        assert not settings_dispatches
    else:
        assert validation.exit_code == 0, validation.output
        assert execution.exit_code == 0, execution.output
        assert json.loads(execution.stdout) == {"marker": marker}


@pytest.mark.parametrize(
    "settings,expected_directory,in_child",
    [
        ("..", None, False),
        ("../oci", None, False),
        ("{{ workflow.dir }}/..", None, False),
        (".", "main", False),
        ("../assets", "assets", False),
        ("../..", None, True),
    ],
)
def test_composed_settings_stay_in_the_authoring_artifact(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    settings: str,
    expected_directory: str | None,
    in_child: bool,
) -> None:
    # Requirement: CLI validation and execution grant only source-owned settings directories.
    from tests.oci_handoff_fixture import publish_artifact, publish_composition
    from tests.test_engine.test_local_workspace_agents import RecordingProvider

    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    provider = RecordingProvider()

    async def create(**kwargs: object) -> RecordingProvider:
        return provider

    monkeypatch.setattr("conductor.providers.registry.create_provider", create)
    root_ref = "oci://registry.example/settings-root:v1"
    child_ref = "oci://registry.example/settings-child:v1"
    observe = (
        "- name: observe\n  prompt: record mapped directory\n"
        f"  settings_dir: {json.dumps(settings)}\n"
    )
    child_step = f"- {{name: child, type: workflow, workflow: '{child_ref}', "
    child_step += "routes: [{to: '$end'}]}\n"
    entry = "child" if in_child else "observe"
    workspace = "" if in_child else "  workspace: {mode: shared, persistence: durable}\n"
    parent = publish_artifact(
        "root",
        authored_root=(
            f"workflow:\n  name: root\n  entry_point: {entry}\n"
            f"{workspace}"
            "  runtime: {provider: claude-agent-sdk}\n"
            "agents: !yamlfile fixture-only/steps.yaml\n"
        ),
        authored_steps=child_step
        if in_child
        else observe + "  routes: [{to: child}]\n" + child_step,
        children=(child_ref,),
    )
    child = (
        publish_artifact(
            "child",
            authored_root=(
                "workflow: {name: child, entry_point: observe}\n"
                "agents: !yamlfile fixture-only/steps.yaml\n"
            ),
            authored_steps=observe + "  routes: [{to: '$end'}]\n",
        )
        if in_child
        else publish_artifact("child", questions=False)
    )
    source = publish_composition(root_ref, {root_ref: parent, child_ref: child})
    runner = CliRunner()
    pin = source.identity.pinned_ref
    validation = runner.invoke(app, ["validate", pin])
    execution = runner.invoke(app, ["--silent", "run", pin, "--no-interactive"])

    if expected_directory is None:
        assert provider.calls == [], execution.output
        assert execution.exit_code == 1, execution.output
        assert "oci_source_escape" in execution.output
        if settings.startswith("{{"):
            assert validation.exit_code == 0, validation.output  # Checked after rendering.
        else:
            assert validation.exit_code == 1, validation.output
            assert "oci_source_escape" in validation.output
    else:
        assert validation.exit_code == execution.exit_code == 0, (
            validation.output,
            execution.output,
        )
        (call,) = provider.calls
        agent = call["agent"]
        assert Path(agent.settings_dir) == Path(agent.working_dir).parent / expected_directory


@pytest.mark.usefixtures("retained_capability")
def test_sync_run_and_resume_share_registry_lifecycle(tmp_path: Path, monkeypatch) -> None:
    # Requirement: sync resume reuses failed-run bytes after runtime release, then deletes the tree.
    path = flow(tmp_path)
    first, second = Provider(fail=True), Provider()
    providers = iter((first, second))

    async def create(**kwargs):
        return next(providers)

    monkeypatch.setattr("conductor.providers.registry.create_provider", create)
    monkeypatch.setattr(CheckpointManager, "get_checkpoints_dir", lambda: tmp_path)
    runner = CliRunner()
    failed = runner.invoke(app, ["--silent", "run", str(path), "--no-interactive"])
    assert failed.exit_code == 1, failed.output
    checkpoint = CheckpointManager.find_latest_checkpoint(path)
    assert checkpoint is not None
    data = CheckpointManager.load_checkpoint(checkpoint)
    assert data.workspace is not None
    root = Path(data.workspace["identities"]["local"]["location"])
    assert root.exists() and first.released == [str(root)] and first.closed
    resumed = runner.invoke(
        app, ["--silent", "resume", str(path), "--from", str(checkpoint), "--no-interactive"]
    )
    assert resumed.exit_code == 0, resumed.output
    assert json.loads(resumed.stdout) == {"result": "ok"}
    assert not root.exists()
    assert second.released == [str(root)] and second.closed


@pytest.mark.parametrize("for_each", [False, True], ids=["ordinary", "for-each"])
def test_composed_retained_cli_resume_keeps_run_base_and_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, for_each: bool
) -> None:
    # Requirement: retained resume runs real child scripts and stdio in the shared
    # root base, while workflow.dir and the checkpoint still select the old child.
    from tests.oci_handoff_fixture import publish_artifact, publish_composition
    from tests.test_engine.test_local_workspace_consumers import MCP_READER

    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    root_ref = "oci://registry.example/root:v1"
    child_ref = "oci://registry.example/child:v1"
    python = json.dumps(sys.executable)
    write = (
        "from pathlib import Path; "
        "Path('result.txt').write_text('parent-initial'); "
        "Path('out').mkdir(exist_ok=True); "
        "Path('out/result.txt').write_text('parent-out')"
    )
    call = f"type: workflow, workflow: '{child_ref}'"
    root_yaml = (
        "workflow:\n  name: root\n  entry_point: write\n"
        "  workspace: {mode: shared, persistence: durable}\n"
        "  runtime: {working_dir: out}\n"
        "agents: !yamlfile fixture-only/steps.yaml\n"
    )
    root_steps = (
        "- name: write\n  type: script\n  working_dir: '.'\n"
        f"  command: {python}\n  args: {json.dumps(['-c', write])}\n"
        "  routes: [{to: retry}]\n"
        "- name: retry\n  type: script\n  working_dir: './resume-only'\n"
        f"  command: {python}\n  args: ['-c', 'print(\"ready\")']\n"
        "  routes: [{to: call}]\n"
    )
    if for_each:
        root_yaml += (
            "for_each:\n  - name: call\n    type: for_each\n    source: seed.output.items\n"
            f"    as: item\n    agent: {{name: child, {call}}}\n    routes: [{{to: '$end'}}]\n"
        )
        root_steps = root_steps.replace("to: call", "to: seed") + (
            "- name: seed\n  type: set\n  value: \"{{ {'items': [1]} }}\"\n  routes: [{to: call}]\n"
        )
    else:
        root_steps += f"- {{name: call, {call}, routes: [{{to: '$end'}}]}}\n"
    parent = publish_artifact(
        "parent", authored_root=root_yaml, authored_steps=root_steps, children=(child_ref,)
    )
    reader = MCP_READER.replace('Path("file")', 'Path("result.txt")')
    child_yaml = (
        "workflow:\n  name: child\n  entry_point: root_read\n"
        "  runtime:\n    mcp_servers:\n      reader:\n"
        f"        command: {python}\n        args: {json.dumps(['-c', reader])}\n"
        "        tools: [read_file]\n"
        "agents: !yamlfile fixture-only/steps.yaml\n"
    )
    read = "from pathlib import Path; print(Path('result.txt').read_text())"
    steps = ""
    for name, cwd, target in (
        ("root_read", None, "child_read"),
        ("child_read", "{{ workflow.dir }}", "out_read"),
        ("out_read", "./out", "mcp_read"),
    ):
        steps += (
            f"- name: {name}\n  type: script\n  command: {python}\n"
            f"  args: {json.dumps(['-c', read])}\n  routes: [{{to: {target}}}]\n"
        )
        if cwd is not None:
            steps += f"  working_dir: {json.dumps(cwd)}\n"
    observations = [
        "{{ root_read.output.stdout | trim }}",
        "{{ child_read.output.stdout | trim }}",
        "{{ out_read.output.stdout | trim }}",
        "{{ mcp_read.output.content[0].text }}",
    ]
    report = (
        "from pathlib import Path; import json, sys; "
        "Path('observed.json').write_text(json.dumps(sys.argv[1:]))"
    )
    steps += (
        "- {name: mcp_read, type: mcp, server: reader, tool: read_file, routes: [{to: report}]}\n"
        f"- name: report\n  type: script\n  command: {python}\n"
        f"  args: {json.dumps(['-c', report, *observations])}\n  routes: [{{to: '$end'}}]\n"
    )
    initial = publish_artifact(
        "original",
        authored_root=child_yaml,
        authored_steps=steps,
        packed={"result.txt": "child-original", "out/result.txt": "child-out"},
    )
    source = publish_composition(root_ref, {root_ref: parent, child_ref: initial})
    runner = CliRunner()
    validated = runner.invoke(app, ["validate", source.identity.pinned_ref])
    assert validated.exit_code == 0, validated.output
    failed = runner.invoke(app, ["--silent", "run", source.identity.pinned_ref, "--no-interactive"])
    assert failed.exit_code == 1, failed.output
    (checkpoint,) = CheckpointManager.get_checkpoints_dir().glob("oci-*.json")
    raw = json.loads(checkpoint.read_text(encoding="utf-8"))
    assert raw["version"] == 2
    data = CheckpointManager.load_checkpoint(checkpoint)
    assert data.current_agent == "retry"
    assert data.workflow_source == source.identity
    assert data.resume_contract is not None
    assert data.resume_contract["bundle_digest"] == parent.pulled.config.bundle_digest
    assert data.workspace is not None
    workspace = Path(data.workspace["identities"]["local"]["location"])
    run_base = workspace / "work/main"
    assert (run_base / "result.txt").read_text(encoding="utf-8") == "parent-initial"
    (run_base / "resume-only").mkdir()
    (run_base / "result.txt").write_text("parent-retained", encoding="utf-8")
    replacement = publish_artifact(
        "replacement",
        authored_root=child_yaml,
        authored_steps=steps,
        packed={"result.txt": "child-replacement"},
    )
    moved = publish_composition(root_ref, {root_ref: parent, child_ref: replacement})
    assert moved.identity.composition_digest != source.identity.composition_digest
    resumed = runner.invoke(
        app, ["--silent", "resume", "--from", str(checkpoint), "--no-interactive"]
    )
    assert resumed.exit_code == 0, resumed.output
    observed = json.loads((run_base / "observed.json").read_text(encoding="utf-8"))
    assert observed == ["parent-retained", "child-original", "parent-out", "parent-retained"]
    print({"for_each": for_each, "version": raw["version"], "observations": observed})


@pytest.mark.parametrize("persistence", ["on-failure", "durable"])
def test_real_scripts_resume_exact_failure_checkpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persistence: Literal["on-failure", "durable"]
) -> None:
    # Requirement: real CLI resume attaches the released incarnation without restaging live edits.
    # Given: the bundled-asset example, with no provider or capability replacement.
    examples = Path(__file__).parents[2] / "examples"
    example = examples / "local-retained-workspace.yaml"
    asset = examples / "local-retained-workspace-input.txt"
    config = load_config(example)
    assert config.workflow.workspace is not None
    config.workflow.workspace.persistence = persistence
    commands = {
        tuple(step.args): step.name for step in config.agents if isinstance(step, ScriptStepDef)
    }
    source = tmp_path / "source"
    source.mkdir()
    path = source / example.name
    path.write_text(config.model_dump_json(exclude_none=True), encoding="utf-8")
    (source / asset.name).write_bytes(asset.read_bytes())
    original = {p: p.read_bytes() for p in (example, asset, path, source / asset.name)}
    expected = b"This input came from the bundled asset.\nCreated in the retained copy.\n"
    edited = expected + b"Edited between CLI invocations.\n"
    bindings: list[LocalWorkspaceBinding] = []
    leases: list[WorkspaceLease] = []
    backends: list[LocalRunnerBackend] = []
    completed: list[str] = []
    finalized: list[bool] = []
    checkpoints: list[Path] = []
    native_invocations: list[tuple[tuple[str, ...], int]] = []
    faulted = False
    run_command = LocalRunnerBackend.run_command
    finalize_run = LocalRunnerBackend.finalize_run

    class BeforeReadFailure(RuntimeError):
        """One deterministic failure before the reader starts its subprocess."""

    def capture_save[**P](save: Callable[P, Path | None]) -> Callable[P, Path | None]:
        @wraps(save)
        def capture(*args: P.args, **kwargs: P.kwargs) -> Path | None:
            saved = save(*args, **kwargs)
            assert saved is not None
            checkpoints.append(saved)
            return saved

        return capture

    async def fail_before_read(
        backend: LocalRunnerBackend,
        spec: CommandSpec,
        lease: WorkspaceLease | None,
        *,
        diagnostics: Callable[[str], None] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> CommandResult:
        nonlocal faulted
        assert backend.capabilities().retained_workspace
        assert lease is not None
        binding = backend.local_workspace_binding(lease)
        assert binding is not None
        live = Path(binding.work_root) / "main"
        assert Path(spec.working_dir or "") == live
        step_name = commands[spec.args]
        if step_name == "read_file" and not faulted:
            assert completed == ["write_file"]
            assert (live / "generated.txt").read_bytes() == expected
            faulted = True
            raise BeforeReadFailure
        bindings.append(binding)
        leases.append(lease)
        backends.append(backend)
        result = await run_command(
            backend, spec, lease, diagnostics=diagnostics, on_dispatch=on_dispatch
        )
        assert result.outcome == "completed" and result.exit_code == 0
        completed.append(step_name)
        return result

    async def observe_finalize(
        backend: LocalRunnerBackend,
        lease: WorkspaceLease,
        outcome: RunOutcome,
        *,
        retain: bool = False,
    ) -> None:
        binding = backend.local_workspace_binding(lease)
        assert binding is not None
        controller = binding.runtime_context.process_scopes
        assert isinstance(controller, LocalProcessScopeController)
        proof = await controller.owners.wait_terminal()
        assert proof.status == "released" and controller._closed
        assert not controller.owners.tasks and not controller.owners.quarantined
        assert len(controller.proofs) == 1
        native = controller.proofs[0]
        assert native.kernel_empty and native.streams_drained and native.custodian_reaped
        assert native.done and native.facade_exited
        assert all(task.done() for task in controller._tasks)
        assert not controller._connections and not controller._send_tails
        for scope in controller._scopes.values():
            assert scope.process is not None and scope.process.returncode == 0
            assert not scope.resources
            native_invocations.append((scope.launch.argv, scope.process.pid))
        controller._accepting.join(timeout=5)
        assert not controller._accepting.is_alive()
        root = Path(binding.workspace_root)
        assert json.loads((root / "identity.json").read_text())["runtime_state"] == "idle"
        assert (root / "work/main/generated.txt").read_bytes() == (
            expected if not finalized else edited
        )
        finalized.append(retain)
        await finalize_run(backend, lease, outcome, retain=retain)

    monkeypatch.setattr(
        CheckpointManager,
        "save_checkpoint",
        staticmethod(capture_save(CheckpointManager.save_checkpoint)),
    )
    monkeypatch.setattr(LocalRunnerBackend, "run_command", fail_before_read)
    monkeypatch.setattr(LocalRunnerBackend, "finalize_run", observe_finalize)
    runner = CliRunner()

    # When: writer completes, the reader boundary fails once, then a fresh CLI resumes that save.
    failed = runner.invoke(app, ["--silent", "run", str(path), "--no-interactive"])
    assert failed.exit_code == 1, failed.output
    assert faulted and finalized == [True] and len(checkpoints) == 1
    checkpoint = checkpoints[0]
    data = CheckpointManager.load_checkpoint(checkpoint)
    assert data.trigger == "failure" and data.current_agent == "read_file"
    assert data.context["execution_history"] == ["write_file"]
    assert data.context["agent_outputs"]["write_file"]["exit_code"] == 0
    assert data.workspace is not None and data.resume_contract is not None
    assert data.workspace["executed_backends"] == ["local"]
    identity = data.workspace["identities"]["local"]
    first = bindings[0]
    root = Path(first.workspace_root)
    assert identity["incarnation"] == first.incarnation and identity["location"] == str(root)
    assert json.loads((root / "identity.json").read_text())["runtime_state"] == "idle"
    cas = Path(first.bundle.store_path)
    cached = {p.relative_to(cas): p.read_bytes() for p in cas.rglob("*") if p.is_file()}
    assert cached[Path("tree/main") / asset.name] == original[asset]
    assert Path("tree/main/generated.txt") not in cached
    assert data.resume_contract["bundle_digest"] == first.bundle.digest
    (root / "work/main/generated.txt").write_bytes(edited)
    resumed = runner.invoke(
        app, ["--silent", "resume", str(path), "--from", str(checkpoint), "--no-interactive"]
    )

    # Then: the real reader observes edited bytes; cleanup follows positive native proof only.
    assert resumed.exit_code == 0, resumed.output
    assert json.loads(resumed.stdout) == {"result": edited.decode().strip()}
    assert completed == ["write_file", "read_file"]
    assert backends[0] is not backends[1] and leases[0] is not leases[1]
    assert bindings[1].incarnation == first.incarnation
    assert bindings[1].workspace_root == first.workspace_root
    assert finalized == [True, persistence == "durable"]
    assert checkpoints == [checkpoint]
    assert {p: p.read_bytes() for p in original} == original
    assert not (source / "generated.txt").exists()
    assert {p.relative_to(cas): p.read_bytes() for p in cas.rglob("*") if p.is_file()} == cached
    match persistence:
        case "durable":
            assert (root / "work/main/generated.txt").read_bytes() == edited
            assert json.loads((root / "identity.json").read_text())["runtime_state"] == "idle"
        case "on-failure":
            assert not root.exists()
        case unreachable:
            assert_never(unreachable)
    print(
        json.dumps(
            {
                "failure_checkpoint": str(checkpoint),
                "incarnation": first.incarnation,
                "native_commands": completed,
                "native_invocations": native_invocations,
                "policy": persistence,
                "source_cas_unchanged": True,
                "native_barriers": len(finalized),
            }
        )
    )
