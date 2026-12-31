"""Agent consumers of a real prepared workspace; root lifecycle is separate."""

from __future__ import annotations

import asyncio
import json
import shutil
import sys
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, ClassVar

import pytest

from conductor.bundle.collector import collect_bundle
from conductor.bundle.store import publish_bundle
from conductor.config.loader import ConfigLoader, load_config
from conductor.config.schema import AgentDef, DialogConfig, ValidatorConfig
from conductor.engine.workflow import WorkflowEngine, _realm_kwargs
from conductor.exceptions import ConfigurationError, ProviderError
from conductor.execution.errors import ExecutionSpecError
from conductor.execution.local import LocalRunnerBackend
from conductor.execution.local_process_scope import LocalProcessScopeController
from conductor.execution.types import BundleRef, RunSpec
from conductor.gates.dialog import DialogHandler
from conductor.providers.base import AgentOutput, AgentProvider
from conductor.providers.capabilities import ProviderCapabilities
from conductor.providers.openai import OpenAIProvider
from conductor.skills.errors import SkillError

_CAPS = OpenAIProvider.CAPABILITIES
assert _CAPS is not None


class RecordingProvider(AgentProvider, abstract=True):
    """Observe eager bytes and native directory contents at the provider boundary."""

    CAPABILITIES: ClassVar[ProviderCapabilities | None] = _CAPS.model_copy(
        update={
            "settings_dir": True,
            "session_continuity": True,
            "plugins": True,
            "plugin_flavor": "claude",
        }
    )

    @property
    def supports_continuation(self) -> bool:
        return True

    def __init__(self, *, native: bool = False) -> None:
        self.native = native
        self.root_required = False
        self.calls: list[dict[str, Any]] = []
        self.opaque = object()
        self.output = AgentOutput(
            content={"result": "ok"},
            raw_response=self.opaque,
            continuation_state=self.opaque,
            billing_mode="subscription",
        )

    @property
    def supports_native_skills(self) -> bool:
        return self.native

    @property
    def skills_require_plugin_root(self) -> bool:
        return self.root_required

    async def execute(self, agent, context, rendered_prompt, **kwargs) -> AgentOutput:
        self.calls.append({"agent": agent, "prompt": rendered_prompt, **kwargs})
        if agent.validator is None and agent.output and "passed" in agent.output:
            return AgentOutput(content={"passed": False, "issues": ["fixture"]}, raw_response="")
        return self.output

    async def execute_dialog_turn(
        self, system_prompt, user_message, history=None, model=None, **kwargs
    ) -> str:
        self.calls.append({"dialog": user_message, **kwargs})
        return "[READY_TO_CONTINUE]"

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


def write_skill(path: Path, token: str) -> None:
    (path / "references").mkdir(parents=True)
    (path / "SKILL.md").write_text(
        f"---\nname: {path.name}\ndescription: Fixture skill\n---\n{token}\n"
    )
    (path / "references/read.md").write_text(token + "_REFERENCE")


FLOW = """\
workflow:
  name: agents
  entry_point: worker
  runtime:
    provider: openai
    skills: [./skills/one]
agents:
  - name: worker
    prompt: '{{ workflow.input.value }}'
    routes: [{to: $end}]
  - name: off
    prompt: off
    skills: []
    routes: [{to: $end}]
parallel:
  - name: parallel
    agents: [worker, off]
    routes: [{to: $end}]
for_each:
  - name: loop
    type: for_each
    source: workflow.input.items
    as: item
    agent:
      name: worker
      prompt: '{{ item }}'
      skills: [./skills/two]
    routes: [{to: $end}]
output:
  result: '{{ worker.output.result }}'
"""


@pytest.mark.parametrize(
    "escape",
    [
        None,
        "cwd",
        "settings",
        "skill",
        "stale",
        "no-checkpoint",
        "missing-source",
        "other-pin",
        "local",
    ],
)
async def test_oci_retained_attach_reads_verified_definitions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, escape: str | None
) -> None:
    # Retained edits survive resume but cannot override definitions or verified source identity.
    from dataclasses import asdict, replace

    from conductor.bundle.collector import _Collector
    from conductor.bundle.importer import import_bundle, prepare_bundle_push, verify_bundle
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
    from conductor.engine.checkpoint import CheckpointManager
    from conductor.engine.workflow import RunContext
    from conductor.exceptions import CheckpointError
    from conductor.execution.errors import WorkspaceAttachError
    from conductor.execution.types import WorkspaceLease

    producer = tmp_path / "producer"
    producer.mkdir()
    root = producer / "flow.yaml"
    root.write_text(
        """\
workflow:
  name: retained-oci
  entry_point: step
  workspace: {mode: shared, persistence: durable}
  bundle: {assets: ['cwd/data', 'settings/data']}
  runtime:
    provider: copilot
    plugins: [./plugin]
    working_dir: cwd
agents:
  - name: step
    provider: copilot
    prompt: from snapshot
    settings_dir: settings
    routes: [{to: '$end'}]
""",
        encoding="utf-8",
    )
    for dirname in ("cwd", "settings"):
        (producer / dirname).mkdir()
        (producer / dirname / "data").write_text("staged", encoding="utf-8")
    plugin = producer / "plugin"
    (plugin / ".github/plugin").mkdir(parents=True)
    (plugin / ".github/plugin/plugin.json").write_text('{"name":"plugin"}', encoding="utf-8")
    (plugin / "agents").mkdir()
    (plugin / "agents/packed.agent.md").write_text(
        "---\nname: packed\ndescription: Packed agent.\n---\npacked\n", encoding="utf-8"
    )
    write_skill(plugin / "skills/review", "PACKED")
    collected = collect_bundle(
        root, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
    )
    with prepare_bundle_push(collected) as (config, _, layer):
        producer.rename(tmp_path / "unavailable")
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
        store = import_bundle(layer, config)
    pin = "oci://registry.example/repo@sha256:" + "f" * 64
    files = OciWorkflowFiles(
        OciWorkflowSource(
            OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
            store,
            config.bindings,
        )
    )

    specs: list[RunSpec] = []
    leases: list[WorkspaceLease] = []

    prepare = LocalRunnerBackend.prepare_run

    async def observe_prepare(backend: LocalRunnerBackend, run: RunSpec) -> WorkspaceLease:
        lease = await prepare(backend, run)
        if lease.location is not None:
            specs.append(run)
            leases.append(lease)
        return lease

    monkeypatch.setattr(LocalRunnerBackend, "prepare_run", observe_prepare)
    monkeypatch.setattr(_Collector, "collect", lambda _: pytest.fail("OCI recollected a bundle"))
    caps = RecordingProvider.CAPABILITIES
    assert caps is not None
    monkeypatch.setattr(
        RecordingProvider, "CAPABILITIES", caps.model_copy(update={"plugin_flavor": "copilot"})
    )
    loaded = ConfigLoader(oci_files=files).load(files.entrypoint)

    def engine(provider: RecordingProvider, *, oci: bool = True) -> WorkflowEngine:
        return WorkflowEngine(
            loaded,
            provider,
            workflow_path=files.entrypoint if oci else None,
            oci_files=files if oci else None,
            run_context=RunContext(run_id="owned-oci-test"),
        )

    initial = engine(RecordingProvider(native=True))
    await initial.run({})
    assert len(specs) == 1 and specs[0].bundle is not None
    assert specs[0].bundle.store_path == str(store)
    identity = initial._execution_session.workspace_identities()["local"]
    assert leases[0].location is not None
    work = Path(leases[0].location) / "work"
    assert (work / "main/cwd/data").read_text(encoding="utf-8") == "staged"
    (work / "main/cwd/data").write_text("retained edit", encoding="utf-8")
    (work / "plugins/plugin/agents/extra.agent.md").write_text(
        "---\nname: extra\ndescription: Not packed.\n---\nuntrusted\n", encoding="utf-8"
    )
    if escape in ("cwd", "settings", "skill"):
        path = (
            work
            / {
                "cwd": "main/cwd",
                "settings": "main/settings",
                "skill": "plugins/plugin/skills/review",
            }[escape]
        )
        path.rename(path.with_name(path.name + "-original"))
        try:
            path.symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("Symlink creation unavailable")
    recorded = asdict(identity)
    if escape == "stale":
        recorded["incarnation"] = "stale"
    checkpoint_path = CheckpointManager.save_checkpoint(
        workflow_path=files.entrypoint,
        context=initial.context,
        limits=initial.limits,
        current_agent="step",
        error=None,
        inputs={},
        run_id="owned-oci-test",
        trigger="periodic",
        workflow_source=files.source.identity,
        resume_contract=initial._resume_contract(specs[0].bundle),
        workspace={
            "policy": "durable",
            "identities": {"local": recorded},
            "executed_backends": ["local"],
        },
    )
    assert checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(checkpoint_path)
    assert checkpoint.workflow_source == files.source.identity
    provider = RecordingProvider(native=True)
    resumed = engine(provider, oci=escape != "local")
    if escape is None:
        await resumed.resume("step", checkpoint=checkpoint)
        assert [item["name"] for item in provider.calls[0]["custom_agents"]] == ["plugin:packed"]
        assert provider.calls[0]["skill_directories"] == [
            str(work / "plugins/plugin/skills/review")
        ]
        assert (work / "main/cwd/data").read_text(encoding="utf-8") == "retained edit"
    elif escape == "stale":
        with pytest.raises(WorkspaceAttachError):
            await resumed.resume("step", checkpoint=checkpoint)
        assert provider.calls == []
    elif escape in ("no-checkpoint", "missing-source", "other-pin", "local"):
        if escape == "missing-source":
            checkpoint = replace(checkpoint, workflow_source=None)
        if escape == "other-pin":
            different_pin = "oci://registry.example/repo@sha256:" + "e" * 64
            checkpoint = replace(
                checkpoint,
                workflow_source=replace(files.source.identity, pinned_ref=different_pin),
            )
        monkeypatch.setattr(
            resumed._execution_session,
            "begin_generation",
            lambda: pytest.fail("Unexpected resume lifecycle before provenance check"),
        )
        monkeypatch.setattr(
            LocalRunnerBackend,
            "attach_run",
            lambda *args, **kwargs: pytest.fail("Unexpected attachment before provenance check"),
        )
        with pytest.raises(CheckpointError, match="checkpoint for the verified source"):
            await resumed.resume(
                "step", checkpoint=None if escape == "no-checkpoint" else checkpoint
            )
        assert provider.calls == []
    else:
        with pytest.raises(ConfigurationError, match="symlink_escape|selected mapping"):
            await resumed.resume("step", checkpoint=checkpoint)
        assert provider.calls == []
    assert len(specs) == 1
    assert verify_bundle(config.bundle_digest).bundle_digest == config.bundle_digest


@asynccontextmanager
async def prepared_agents(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    native: bool = False,
    flow: str = FLOW,
    setup_source: Callable[[Path], None] | None = None,
) -> AsyncIterator[tuple[WorkflowEngine, RecordingProvider]]:
    """Retain the original lease and physically release every owned resource."""
    source = tmp_path / "source"
    source.mkdir()
    home = tmp_path / "home"
    home.mkdir()
    for name in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(name, str(home))
    conductor_home = tmp_path / "conductor"
    monkeypatch.setenv("CONDUCTOR_HOME", str(conductor_home))
    write_skill(source / "skills/one", "STAGED_ONE")
    write_skill(source / "skills/two", "STAGED_TWO")
    if setup_source is not None:
        setup_source(source)
    path = source / "flow.yaml"
    path.write_text(flow)
    config = load_config(path)
    collected = collect_bundle(
        path, environment=None, allow_network=False, on_warning=lambda _: None
    )
    store = publish_bundle(collected.manifest, collected.files, collected.links)
    run = RunSpec(
        tmp_path.name,
        bundle=BundleRef(
            collected.manifest.bundle_digest,
            str(store),
            collected.root,
            collected.source_roots,
            collected.agent_paths,
        ),
        workspace_persistence="durable",
        local_workspace_root=str(conductor_home / "workspaces" / tmp_path.name / "local"),
    )
    backend = LocalRunnerBackend()
    lease = await backend.prepare_run(run)
    binding = backend.local_workspace_binding(lease)
    assert binding is not None
    controller = binding.runtime_context.process_scopes
    assert isinstance(controller, LocalProcessScopeController)
    provider = RecordingProvider(native=native)
    engine = WorkflowEngine(config, provider, workflow_path=path, skip_gates=True)
    engine._execution_session.backends["local"] = backend
    engine._execution_session.leases["local"] = lease
    engine._execution_session.agent_dependencies = collected.agent_dependencies
    engine.context.set_workflow_inputs({"value": "TASK_TOKEN", "items": ["left", "right"]})
    try:
        yield engine, provider
    finally:
        await engine._close_mcp_step_managers()
        result = await controller.await_release()
        if result.status == "released":
            await backend.confirm_workspace_released(lease)
            await backend.finalize_run(lease, "succeeded")
        await controller.close()
        if controller._tasks:
            done, pending = await asyncio.wait(tuple(controller._tasks), timeout=10)
            assert not pending
            for task in done:
                if not task.cancelled():
                    task.result()
        controller._accepting.join(timeout=5)
        assert not controller._accepting.is_alive()
        assert not controller.owners.tasks
        assert not controller._connections and not controller._send_tails


async def invocation(engine: WorkflowEngine, name: str = "worker", **kwargs):
    agent = engine._find_agent(name)
    assert isinstance(agent, AgentDef)
    realm = engine._agent_realm(name)
    assert realm is not None
    mapped = engine._resolve_agent_working_dir(agent, {}, realm)
    executor = await engine._get_executor_for_agent(mapped, realm)
    output = await executor.execute(
        mapped, {"workflow": {"input": {"value": "TASK_TOKEN"}}}, **_realm_kwargs(realm), **kwargs
    )
    return output, mapped, realm, executor


async def test_main_reads_staged_eager_bytes_after_source_removal(tmp_path, monkeypatch):
    # Requirement: the actual main handler uses staged skill/reference bytes, not deleted sources.
    # The same template uses the invocation cwd and the independent source settings mapping.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        shutil.rmtree(tmp_path / "source/skills")
        original = engine.config.agents[0]
        assert isinstance(original, AgentDef)
        original.working_dir = original.settings_dir = "{{ workflow.dir }}"
        original.prompt = "{{ workflow.file }}"
        await engine._execute_loop("worker")
        call = provider.calls[0]
        assert "STAGED_ONE_REFERENCE" in call["prompt"]
        binding = engine._local_workspace_binding()
        assert binding is not None
        assert call["managed_workspace"] is binding.runtime_context
        directory = Path(binding.work_root) / "main"
        assert call["agent"].working_dir == str(directory)
        assert call["agent"].settings_dir == str(directory)
        assert str(directory / "flow.yaml") in call["prompt"]
        assert original.working_dir == original.settings_dir == "{{ workflow.dir }}"
        assert engine._execution_session.executed_backends() == {"local"}


@pytest.mark.parametrize("provider_name", ["claude", "openai"])
@pytest.mark.parametrize("plugin_path", [False, True])
async def test_managed_eager_skill_preserves_distinct_frontmatter_identity(
    tmp_path, monkeypatch, provider_name, plugin_path
):
    # Requirement: eager dispatch grants the selected basename while retaining its declared name.
    from unittest.mock import AsyncMock

    from pydantic_ai.messages import ModelMessagesTypeAdapter, UserPromptPart
    from pydantic_ai.models.test import TestModel

    from conductor.providers._pydantic_ai import agent_builder
    from conductor.providers.claude import ClaudeProvider

    entry = "./plugin/skills/local-guide" if plugin_path else "./skills/local-guide"

    def source_files(source: Path) -> None:
        directory = source / entry
        write_skill(directory, "STAGED_BODY {{ literal_skill }}")
        manifest = directory / "SKILL.md"
        manifest.write_text(manifest.read_text().replace("name: local-guide", "name: acme-guide"))
        if plugin_path:
            (source / "plugin/.claude-plugin").mkdir()
            (source / "plugin/.claude-plugin/plugin.json").write_text(
                '{"name":"owner","mcpServers":{"unselected":{"command":"NEVER_RUN"}}}'
            )
            write_skill(source / "plugin/skills/sibling", "UNSELECTED_SIBLING")

    flow = json.dumps(
        {
            "workflow": {
                "name": "eager-identity",
                "entry_point": "worker",
                "runtime": {"provider": provider_name},
            },
            "agents": [
                {
                    "name": "worker",
                    "prompt": "{{ '{{ literal_task }}' }}",
                    "skills": [entry],
                    "tools": [],
                    "routes": [{"to": "$end"}],
                }
            ],
        }
    )
    model = TestModel(custom_output_text="done")
    monkeypatch.setattr(agent_builder, "_resolve_anthropic_model", lambda *a, **kw: model)
    monkeypatch.setattr(agent_builder, "_resolve_openai_model", lambda *a, **kw: model)
    async with prepared_agents(tmp_path, monkeypatch, flow=flow, setup_source=source_files) as (
        engine,
        _,
    ):
        provider_type = ClaudeProvider if provider_name == "claude" else OpenAIProvider
        provider = provider_type(api_key="fixture-key", resolve_environment=False)
        monkeypatch.setattr(provider, "get_max_prompt_tokens", AsyncMock(return_value=128_000))
        monkeypatch.setattr(provider, "get_max_output_tokens", AsyncMock(return_value=4096))
        engine._single_provider = provider
        (tmp_path / "source").rename(tmp_path / "host-unavailable")
        try:
            output, _, realm, _ = await invocation(engine)
            messages = ModelMessagesTypeAdapter.validate_python(output.continuation_state)
            prompts = [
                part.content
                for message in messages
                for part in message.parts
                if isinstance(part, UserPromptPart)
            ]
            assert len(prompts) == 1 and isinstance(prompts[0], str)
            prompt = prompts[0]
            assert prompt.count('<skill name="local-guide">') == 1
            assert "name: acme-guide" in prompt
            assert "STAGED_BODY {{ literal_skill }}" in prompt
            assert "STAGED_BODY {{ literal_skill }}_REFERENCE" in prompt
            assert prompt.endswith("{{ literal_task }}")
            assert "UNSELECTED_SIBLING" not in prompt
            assert '<skill name="acme-guide">' not in prompt
            assert realm.dependencies is not None and realm.binding is not None
            (selected,) = realm.dependencies.skills
            assert selected.name == "local-guide"
            assert selected.frontmatter_name == "acme-guide"
            assert selected.directory == "skills/local-guide"
            assert selected.owner_root is None and realm.dependencies.plugins == ()
            assert model.last_model_request_parameters is not None
            assert model.last_model_request_parameters.function_tools == []
        finally:
            binding = engine._local_workspace_binding()
            assert binding is not None
            await provider.release_workspace(binding.runtime_context.root)
            await provider.close()


@pytest.mark.parametrize("provider_name", ["claude", "openai"])
@pytest.mark.parametrize("replacement", ["one", "renamed"])
async def test_managed_skill_rejects_frontmatter_drift_even_to_its_basename(
    tmp_path, monkeypatch, provider_name, replacement
):
    # Requirement: collection freezes the declared name; changing it to the basename is still drift.
    def source_files(source: Path) -> None:
        manifest = source / "skills/one/SKILL.md"
        manifest.write_text(manifest.read_text().replace("name: one", "name: original-declared"))

    async with prepared_agents(
        tmp_path,
        monkeypatch,
        flow=FLOW.replace("provider: openai", f"provider: {provider_name}"),
        setup_source=source_files,
    ) as (engine, provider):
        binding = engine._local_workspace_binding()
        assert binding is not None
        manifest = Path(binding.work_root) / "skills/one/SKILL.md"
        manifest.write_text(
            manifest.read_text().replace("name: original-declared", f"name: {replacement}")
        )
        (tmp_path / "source").rename(tmp_path / "host-unavailable")

        with pytest.raises(ConfigurationError, match="frozen name"):
            await invocation(engine)
        assert provider.calls == []


async def test_same_incarnation_mutable_payload_is_fresh_without_host_cache_clear(
    tmp_path, monkeypatch
):
    # Requirement: a second invocation in one incarnation reads current selected eager bytes.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        _, _, realm, executor = await invocation(engine)
        assert realm.dependencies is not None and realm.binding is not None
        selected = realm.dependencies.skills[0]
        staged = Path(realm.binding.work_root) / selected.directory / "references/read.md"
        staged.write_text("LIVE_SECOND_REFERENCE")
        agent = engine._find_agent("worker")
        assert isinstance(agent, AgentDef)
        mapped = engine._resolve_agent_working_dir(agent, {}, realm)
        await executor.execute(
            mapped, {"workflow": {"input": {"value": "SECOND"}}}, **_realm_kwargs(realm)
        )
        assert "LIVE_SECOND_REFERENCE" in provider.calls[-1]["prompt"]
        assert "STAGED_ONE_REFERENCE" not in provider.calls[-1]["prompt"]


@pytest.mark.parametrize("kind", ["parallel", "for_each"])
async def test_handler_selections_use_authored_group_not_item_identity(tmp_path, monkeypatch, kind):
    # Requirement: parallel and inline same-named agents retain exact distinct frozen selections.
    async with prepared_agents(tmp_path, monkeypatch, native=True) as (engine, provider):
        if kind == "parallel":
            await engine._execute_parallel_group(engine.config.parallel[0])
            selected = [call for call in provider.calls if call["agent"].name == "worker"]
            assert len(selected) == 1
            assert Path(selected[0]["skill_directories"][0]).name == "one"
            disabled = next(call for call in provider.calls if call["agent"].name == "off")
            assert disabled["skill_directories"] is None
        else:
            await engine._execute_for_each_group(engine.config.for_each[0])
            assert len(provider.calls) == 2
            assert all(Path(call["skill_directories"][0]).name == "two" for call in provider.calls)


@pytest.mark.parametrize("damage", ["missing", "escape", "reference_directory", "frontmatter"])
async def test_invalid_selected_dependency_refuses_before_dispatch(tmp_path, monkeypatch, damage):
    # Requirement: missing/escaping/broken staged dependencies produce zero provider dispatches.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        realm = engine._agent_realm("worker")
        assert realm is not None and realm.binding is not None and realm.dependencies is not None
        skill = Path(realm.binding.work_root) / realm.dependencies.skills[0].directory
        if damage == "missing":
            (skill / "SKILL.md").unlink()
        elif damage == "escape":
            external = tmp_path / "outside"
            external.write_text("HOST_TOKEN")
            (skill / "references/read.md").unlink()
            (skill / "references/read.md").symlink_to(external)
        elif damage == "reference_directory":
            redirected = Path(realm.binding.work_root) / "main/redirected"
            redirected.mkdir()
            external = tmp_path / "outside"
            external.write_text("HOST_TOKEN")
            (redirected / "read.md").symlink_to(external)
            shutil.rmtree(skill / "references")
            (skill / "references").symlink_to(redirected, target_is_directory=True)
        else:
            (skill / "SKILL.md").write_text("---\nname: wrong\n---\n")
        with pytest.raises((ConfigurationError, SkillError)):
            await invocation(engine)
        assert provider.calls == []
        assert not engine._execution_session.executed_backends()


async def test_single_render_and_live_cwd_precede_host_checks(tmp_path, monkeypatch):
    # Requirement: rendered cwd/settings are mapped once without mutating the shared AgentDef.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        agent = engine._find_agent("worker")
        assert isinstance(agent, AgentDef)
        agent.working_dir = "{{ value }}"
        realm = engine._agent_realm("worker")
        assert realm is not None and realm.binding is not None
        literal = "{{ literal }}"
        destination = Path(realm.binding.work_root) / "main" / literal
        destination.mkdir()
        mapped = engine._resolve_agent_working_dir(agent, {"value": literal}, realm)
        assert mapped.working_dir == str(destination)
        assert agent.working_dir == "{{ value }}"
        assert provider.calls == []


async def test_opaque_output_and_continuation_keep_identity(tmp_path, monkeypatch):
    # Requirement: local execution never serializes opaque provider state or billing provenance.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        output, *_ = await invocation(
            engine, continuation_state=provider.opaque, guidance_section="FOLLOWUP_TOKEN"
        )
        assert output is provider.output
        assert (
            output.raw_response is provider.opaque and output.continuation_state is provider.opaque
        )
        assert output.billing_mode == "subscription"
        assert provider.calls[0]["continuation_state"] is provider.opaque
        assert provider.calls[0]["prompt"] == "FOLLOWUP_TOKEN"


async def test_seal_after_resolution_refuses_late_payload(tmp_path, monkeypatch):
    # Requirement: resolving a managed executor before seal cannot admit a new payload after seal.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        agent = engine._find_agent("worker")
        assert isinstance(agent, AgentDef)
        realm = engine._agent_realm("worker")
        assert realm is not None and realm.binding is not None
        mapped = engine._resolve_agent_working_dir(agent, {}, realm)
        executor = await engine._get_executor_for_agent(mapped, realm)
        realm.binding.runtime_context.process_scopes.begin_teardown()
        with pytest.raises(ExecutionSpecError):
            await executor.execute(mapped, {}, **_realm_kwargs(realm))
        assert provider.calls == [] and not engine._execution_session.executed_backends()


async def test_validator_rerun_preserves_binding_but_grader_is_isolated(tmp_path, monkeypatch):
    # Requirement: grader and continuation rerun retain cwd/context without settings/session/MCP.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        output, mapped, realm, executor = await invocation(engine)
        assert realm.binding is not None
        mapped = mapped.model_copy(
            update={
                "validator": ValidatorConfig(criteria="fixture"),
                "session_key": "primary",
                "settings_dir": mapped.working_dir,
            }
        )
        await engine._apply_validator(mapped, output, 0, {}, executor, None, None, realm=realm)
        grader, rerun = provider.calls[-2:]
        assert grader["agent"].settings_dir is None and grader["agent"].session_key is None
        assert grader["agent"].working_dir == mapped.working_dir
        assert grader["suppress_mcp_servers"] is True and grader["tools"] == []
        assert grader["managed_workspace"] is realm.binding.runtime_context
        assert rerun["continuation_state"] is provider.opaque
        assert rerun["managed_workspace"] is realm.binding.runtime_context


async def test_refused_grader_is_fail_open_without_executed_accounting(tmp_path, monkeypatch):
    # Requirement: a refused grading dispatch is fail-open but creates no successful usage row.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        agent = engine._find_agent("worker")
        assert isinstance(agent, AgentDef)
        agent.validator = ValidatorConfig(criteria="fixture")
        realm = engine._agent_realm("worker")
        assert realm is not None and realm.binding is not None
        mapped = engine._resolve_agent_working_dir(agent, {}, realm)
        executor = await engine._get_executor_for_agent(mapped, realm)
        realm.binding.runtime_context.process_scopes.begin_teardown()
        result = await engine._apply_validator(
            mapped, provider.output, 0, {}, executor, None, None, realm=realm
        )
        assert result is provider.output and provider.calls == []
        assert not engine._execution_session.executed_backends()
        assert engine.usage_tracker.get_summary().agents == []


async def test_tty_dialog_turn_uses_mapped_context(tmp_path, monkeypatch):
    # Requirement: tty dialog turns keep explicit mapped cwd and the prepared ownership context.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        _, agent, realm, _ = await invocation(engine)
        assert realm.binding is not None
        agent = agent.model_copy(update={"dialog": DialogConfig(trigger_prompt="fixture")})
        handler = DialogHandler()

        async def engagement():
            return "engage"

        replies = iter(["TURN_TOKEN", "yes"])

        async def user_input(**kwargs):
            return next(replies)

        monkeypatch.setattr(handler, "_ask_engagement", engagement)
        monkeypatch.setattr(handler, "_get_user_input", user_input)
        await handler.handle_dialog(
            agent,
            {},
            "fixture",
            provider,
            managed_workspace=realm.binding.runtime_context,
            working_dir=agent.working_dir,
            on_dispatch=engine._mark_local_workspace_dispatch,
        )
        assert provider.calls[-1]["managed_workspace"] is realm.binding.runtime_context
        assert provider.calls[-1]["working_dir"] == agent.working_dir


def plugin_source(source: Path) -> None:
    plugin = source / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "toolkit"}))
    (plugin / ".mcp.json").write_text(
        json.dumps(
            {"mcpServers": {"fixture": {"command": "OPAQUE_EXEC", "args": ["/authored/raw"]}}}
        )
    )
    (plugin / "agents").mkdir()
    (plugin / "agents/helper.md").write_text(
        "---\nname: helper\ndescription: fixture\ntools: [LiteralTool]\n---\nSTAGED_AGENT"
    )
    write_skill(plugin / "skills/task", "STAGED_PLUGIN")


PLUGIN_FLOW = """\
workflow:
  name: plugins
  entry_point: worker
  runtime: {provider: copilot}
agents:
  - name: worker
    prompt: task
    skills: []
    plugins: [./plugin]
    routes: [{to: $end}]
  - name: narrow
    prompt: narrow
    skills: [./plugin/skills/task]
    routes: [{to: $end}]
  - name: quiet
    prompt: quiet
    skills: []
    plugins: [{name: ./plugin, skills: false, agents: false, mcp: false}]
    routes: [{to: $end}]
"""


@pytest.mark.skipif(sys.platform != "linux", reason="Native peers use Linux scope custody")
@pytest.mark.parametrize("provider_name", ["claude-agent-sdk", "copilot"])
@pytest.mark.parametrize("inline", [True, False])
@pytest.mark.parametrize("off_first", [True, False])
async def test_shared_plugin_mcp_switches_reach_native_provider_wire(
    tmp_path, monkeypatch, provider_name, inline, off_first
):
    # Requirement: actual SDK sessions share one staged skill root without sharing MCP grants.
    if provider_name == "claude-agent-sdk":
        pytest.importorskip("claude_agent_sdk")
    from conductor.providers import claude_agent_sdk as claude
    from conductor.providers.copilot import CopilotProvider
    from tests.test_providers.managed_claude_sdk_fixture import native_harness

    def source_files(source: Path) -> None:
        plugin = source / "plugin"
        (plugin / ".claude-plugin").mkdir(parents=True)
        servers = {"fixture": {"command": "OPAQUE_EXEC", "args": ["/authored/raw"]}}
        (plugin / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": "toolkit", "mcpServers": servers if inline else "servers.json"})
        )
        (plugin / "servers.json").write_text(json.dumps({"mcpServers": servers}))
        write_skill(plugin / "skills/task", "STAGED_PLUGIN")

    agent_order = ("off", "on") if off_first else ("on", "off")
    definitions = [
        {
            "name": name,
            "prompt": "fixture",
            "skills": [],
            "plugins": [{"name": "./plugin", "mcp": name == "on"}],
            **(
                {"tools": ["fixture__lookup"] if name == "on" else ["view"]}
                if provider_name == "copilot"
                else {}
            ),
            "routes": [{"to": "$end"}],
        }
        for name in agent_order
    ]
    flow = json.dumps(
        {
            "workflow": {
                "name": "shared-native-plugin",
                "entry_point": definitions[0]["name"],
                "runtime": {"provider": provider_name},
            },
            "agents": definitions,
            **({"tools": ["fixture__lookup", "view"]} if provider_name == "copilot" else {}),
        }
    )
    run = tmp_path / "run"
    run.mkdir()
    options = []
    payloads = []
    original_options = claude.ClaudeAgentOptions
    original_write = claude._write_mcp_config

    def capture_options(**kwargs):
        option = original_options(**kwargs)
        options.append(option)
        return option

    def capture_payload(servers):
        path = original_write(servers)
        payloads.append(json.loads(Path(path).read_text()))
        return path

    monkeypatch.setattr(claude, "ClaudeAgentOptions", capture_options)
    monkeypatch.setattr(claude, "_write_mcp_config", capture_payload)
    async with native_harness(tmp_path / "peer", monkeypatch) as peer:
        receipt = tmp_path / "receipts"
        receipt.mkdir()
        fixture = tmp_path / "copilot-peer"
        fixture.write_text(
            f"#!{sys.executable}\n"
            + Path(__file__)
            .parents[1]
            .joinpath("test_providers/managed_copilot_fixture.py")
            .read_text()
        )
        fixture.chmod(0o700)
        monkeypatch.setenv("COPILOT_CLI_PATH", str(fixture))
        monkeypatch.setenv("COPILOT_FIXTURE_RECEIPT", str(receipt))
        async with prepared_agents(
            run, monkeypatch, native=True, flow=flow, setup_source=source_files
        ) as (engine, _):
            workflow_servers = {"workflow-only": {"type": "stdio", "command": "WF_OPAQUE"}}
            provider = (
                claude.ClaudeAgentSdkProvider(mcp_servers=workflow_servers)
                if provider_name == "claude-agent-sdk"
                else CopilotProvider(mcp_servers=workflow_servers, github_token="fixture-token")
            )
            engine._single_provider = provider
            binding = engine._local_workspace_binding()
            assert binding is not None
            root = Path(binding.work_root) / "plugins/toolkit"
            expected_skills = [str(root / "skills/task")]
            (run / "source/plugin").rename(run / "retired-plugin")
            original_agents = [agent.model_dump() for agent in engine.config.agents]
            try:
                for name in agent_order:
                    await invocation(engine, name)
                assert [agent.model_dump() for agent in engine.config.agents] == original_agents
                if provider_name == "claude-agent-sdk":
                    assert [o.plugins for o in options] == [
                        [{"type": "local", "path": str(root)}],
                        [{"type": "local", "path": str(root)}],
                    ]
                    assert all(o.strict_mcp_config and o.setting_sources == [] for o in options)
                    assert all(o.skills == ["toolkit:task"] for o in options)
                    for name, option, payload in zip(agent_order, options, payloads, strict=True):
                        enabled = name == "on"
                        assert set(payload["mcpServers"]) == (
                            {"workflow-only", "fixture"} if enabled else {"workflow-only"}
                        )
                        assert set(option.allowed_tools) == (
                            {"mcp__workflow-only__*", "mcp__fixture__*"}
                            if enabled
                            else {"mcp__workflow-only__*"}
                        )
                    main = [event for event in peer.events if event["event"] == "main"]
                    assert len(main) == 2
                    assert all("--strict-mcp-config" in event["argv"] for event in main)
                    assert all(str(root) in event["argv"] for event in main)
                else:
                    wires = [
                        json.loads(line)
                        for path in receipt.glob("*.jsonl")
                        for line in path.read_text().splitlines()
                    ]
                    creates = [
                        wire["params"] for wire in wires if wire.get("method") == "session.create"
                    ]
                    assert len(creates) == 2
                    by_name = {config["sessionId"]: config for config in creates}
                    assert len(by_name) == 2
                    for name in agent_order:
                        config = by_name[provider.get_session_ids()[name]]
                        assert config["skills"]["directories"] == expected_skills
                        assert "directories" not in config.get("plugins", {})
                        assert not config.get("enableConfigDiscovery")
                        assert set(config["mcp"]["servers"]) == (
                            {"workflow-only", "fixture"} if name == "on" else {"workflow-only"}
                        )
                        assert config["tools"]["availableTools"] == (
                            ["mcp:fixture-lookup"] if name == "on" else ["view"]
                        )
            finally:
                await provider.release_workspace(binding.runtime_context.root)
                await provider.close()


async def test_full_plugin_and_private_skill_owner_do_not_share_authority(tmp_path, monkeypatch):
    # Requirement: skill-only native ownership never expands to another agent's full plugin root.
    async with prepared_agents(
        tmp_path,
        monkeypatch,
        native=True,
        flow=PLUGIN_FLOW.replace("provider: copilot", "provider: claude-agent-sdk"),
        setup_source=plugin_source,
    ) as (engine, provider):
        provider.root_required = True
        shutil.rmtree(tmp_path / "source/plugin")
        _, _, full, _ = await invocation(engine)
        _, _, narrow, _ = await invocation(engine, "narrow")
        assert full.binding is not None and narrow.dependencies is not None
        full_call, narrow_call = provider.calls
        assert full_call["custom_agents"][0]["name"] == "toolkit:helper"
        assert full_call["custom_agents"][0]["tools"] == ["LiteralTool"]
        assert full_call["extra_mcp_servers"]["fixture"]["args"] == ["/authored/raw"]
        assert narrow_call["custom_agents"] is None and narrow_call["extra_mcp_servers"] is None
        selected = narrow.dependencies.skills[0]
        assert selected.owner_root is not None and selected.owner_root.startswith("skills/")
        owner = Path(full.binding.work_root) / selected.owner_root
        assert json.loads((owner / ".claude-plugin/plugin.json").read_text()) == {"name": "toolkit"}
        assert not (owner / ".mcp.json").exists() and not (owner / "agents").exists()


async def test_component_switches_do_not_broaden_union_translation(tmp_path, monkeypatch):
    # Requirement: a full plugin staged for a sibling does not override disabled components.
    async with prepared_agents(
        tmp_path, monkeypatch, native=True, flow=PLUGIN_FLOW, setup_source=plugin_source
    ) as (engine, provider):
        await invocation(engine, "quiet")
        call = provider.calls[0]
        assert call["skill_directories"] is None
        assert call["custom_agents"] is None and call["extra_mcp_servers"] is None


@pytest.mark.parametrize("shared", [False, True])
async def test_nested_child_uses_its_workflow_filename_and_namespace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    # Requirement: a child keeps its frozen selection when it selects a declared staged sibling.
    def child_source(source: Path) -> None:
        child = source / "child"
        write_skill(child / "skills/one", "CHILD_STAGED")
        write_skill(child / "skills/two", "CHILD_UNUSED")
        child_flow = FLOW
        if shared:
            child_flow = FLOW.replace(
                "    provider: openai\n",
                "    provider: openai\n    working_dir: '{{ workflow.dir }}/../shared'\n",
            )
        (child / "flow.yaml").write_text(child_flow)

    flow = """\
workflow: {name: parent, entry_point: child}
agents:
  - name: child
    type: workflow
    workflow: ./child/flow.yaml
    routes: [{to: $end}]
"""
    async with prepared_agents(tmp_path, monkeypatch, flow=flow, setup_source=child_source) as (
        engine,
        provider,
    ):
        binding = engine._local_workspace_binding()
        assert binding is not None
        main = Path(binding.work_root) / "main"
        expected = main / "shared" if shared else main
        expected.mkdir(exist_ok=True)
        (expected / "file").write_bytes(b"shared-marker" if shared else b"root-marker")
        recorded: list[bytes] = []
        execute = provider.execute

        async def read_marker(agent, context, rendered_prompt, **kwargs) -> AgentOutput:
            assert agent.working_dir is not None
            recorded.append((Path(agent.working_dir) / "file").read_bytes())
            return await execute(agent, context, rendered_prompt, **kwargs)

        monkeypatch.setattr(provider, "execute", read_marker)
        await engine._execute_loop("child")
        assert len(provider.calls) == 1 and "CHILD_STAGED_REFERENCE" in provider.calls[0]["prompt"]
        assert provider.calls[0]["agent"].working_dir == str(expected)
        assert recorded == [b"shared-marker" if shared else b"root-marker"]


@pytest.mark.parametrize("capability", ["working_dir", "managed_local_workspace"])
async def test_missing_provider_capability_refuses_before_payload(
    tmp_path, monkeypatch, capability
):
    # Requirement: actual managed agents require both capability flags before provider invocation.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        capabilities = RecordingProvider.CAPABILITIES
        assert capabilities is not None
        monkeypatch.setattr(
            RecordingProvider,
            "CAPABILITIES",
            capabilities.model_copy(update={capability: False}),
        )
        with pytest.raises(ConfigurationError):
            await invocation(engine)
        assert provider.calls == [] and not engine._execution_session.executed_backends()


async def test_web_dialog_turn_retains_explicit_namespace_cwd(tmp_path, monkeypatch):
    # Requirement: web dialog turns carry the same explicit mapped namespace as tty turns.
    from unittest.mock import AsyncMock, MagicMock

    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        _, agent, realm, _ = await invocation(engine)
        assert realm.binding is not None
        dashboard = MagicMock()
        dashboard.wait_for_dialog_message = AsyncMock(
            side_effect=[{"content": "WEB_TOKEN"}, {"content": "yes"}]
        )
        handler = DialogHandler(web_dashboard=dashboard)
        await handler.handle_dialog(
            agent,
            {},
            "fixture",
            provider,
            managed_workspace=realm.binding.runtime_context,
            working_dir=agent.working_dir,
            on_dispatch=engine._mark_local_workspace_dispatch,
        )
        assert provider.calls[-1]["dialog"] == "WEB_TOKEN"
        assert provider.calls[-1]["managed_workspace"] is realm.binding.runtime_context
        assert provider.calls[-1]["working_dir"] == agent.working_dir


async def test_dialog_evaluation_uses_prepared_context_before_any_turn(tmp_path, monkeypatch):
    # Requirement: even the dialog trigger evaluation must not start a host-local conversation.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        _, agent, realm, executor = await invocation(engine)
        assert realm.binding is not None
        agent = agent.model_copy(update={"dialog": DialogConfig(trigger_prompt="fixture")})
        await engine._handle_dialog(agent, provider.output, {}, executor, realm)
        call = provider.calls[-1]
        assert call["managed_workspace"] is realm.binding.runtime_context
        assert call["working_dir"] == agent.working_dir


async def test_final_admission_rechecks_after_awaited_plugin_credentials(tmp_path, monkeypatch):
    # Requirement: a seal during awaited dependency resolution refuses the later provider payload.
    from conductor.executor import agent as executor_module

    async with prepared_agents(
        tmp_path, monkeypatch, native=True, flow=PLUGIN_FLOW, setup_source=plugin_source
    ) as (engine, provider):
        entered = asyncio.Event()
        release = asyncio.Event()
        original = executor_module.resolve_mcp_servers

        async def held(servers):
            entered.set()
            await release.wait()
            return await original(servers)

        monkeypatch.setattr(executor_module, "resolve_mcp_servers", held)
        task = asyncio.create_task(invocation(engine))
        try:
            async with asyncio.timeout(10):
                await entered.wait()
                binding = engine._local_workspace_binding()
                assert binding is not None
                binding.runtime_context.process_scopes.begin_teardown()
                release.set()
                with pytest.raises(ExecutionSpecError):
                    await task
        finally:
            release.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
        assert provider.calls == [] and not engine._execution_session.executed_backends()


async def test_new_incarnation_does_not_reuse_previous_payload_view(tmp_path, monkeypatch):
    # Requirement: equal bundle digests in different incarnations never share mutable skill bytes.
    roots = [tmp_path / "left", tmp_path / "right"]
    incarnations = []
    digests = []
    for index, root in enumerate(roots):
        root.mkdir()
        with monkeypatch.context() as scoped:
            async with prepared_agents(root, scoped) as (engine, provider):
                binding = engine._local_workspace_binding()
                assert binding is not None
                incarnations.append(binding.incarnation)
                digests.append(binding.bundle.digest)
                realm = engine._agent_realm("worker")
                assert realm is not None and realm.dependencies is not None
                path = Path(binding.work_root) / realm.dependencies.skills[0].directory / "SKILL.md"
                path.write_text(f"---\nname: one\ndescription: fixture\n---\nINCARNATION_{index}\n")
                await invocation(engine)
                assert f"INCARNATION_{index}" in provider.calls[0]["prompt"]
                assert f"INCARNATION_{1 - index}" not in provider.calls[0]["prompt"]
    assert incarnations[0] != incarnations[1] and digests[0] == digests[1]


@pytest.mark.parametrize("absolute", [True, False])
async def test_plugin_config_path_is_checked_before_any_host_read(tmp_path, monkeypatch, absolute):
    # Requirement: typed MCP config paths never read unselected host bytes, even with mcp disabled.
    import os

    async with prepared_agents(
        tmp_path, monkeypatch, native=True, flow=PLUGIN_FLOW, setup_source=plugin_source
    ) as (engine, provider):
        realm = engine._agent_realm("quiet")
        assert realm is not None and realm.binding is not None and realm.dependencies is not None
        root = Path(realm.binding.work_root) / realm.dependencies.plugins[0][1]
        host = tmp_path / "host-config.json"
        host.write_text('{"mcpServers": {"host": {"command": "HOST_EXEC"}}}')
        declared = str(host) if absolute else os.path.relpath(host, root)
        (root / ".claude-plugin/plugin.json").write_text(
            json.dumps({"name": "toolkit", "mcpServers": declared})
        )
        original = Path.read_text

        def read_text(path, *args, **kwargs):
            assert path != host, "Host plugin configuration must never be read."
            return original(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", read_text)
        with pytest.raises(ConfigurationError):
            await invocation(engine, "quiet")
        assert provider.calls == [] and not engine._execution_session.executed_backends()


async def test_authored_absolute_plugin_config_uses_its_staged_file(tmp_path, monkeypatch):
    # Requirement: selected absolute MCP config references survive removal of their original source.
    def setup(source: Path) -> None:
        plugin_source(source)
        (source / "plugin/.claude-plugin/plugin.json").write_text(
            json.dumps({"name": "toolkit", "mcpServers": str(source / "plugin/.mcp.json")})
        )

    flow = """\
workflow: {name: plugin, entry_point: worker, runtime: {provider: copilot}}
agents:
  - name: worker
    prompt: fixture
    plugins: [./plugin]
    routes: [{to: $end}]
"""
    async with prepared_agents(
        tmp_path, monkeypatch, native=True, flow=flow, setup_source=setup
    ) as (engine, provider):
        shutil.rmtree(tmp_path / "source/plugin")
        await invocation(engine)
        assert provider.calls[0]["extra_mcp_servers"]["fixture"]["command"] == "OPAQUE_EXEC"


@pytest.mark.parametrize("managed", [False, True])
async def test_registry_failure_preserves_original_error(tmp_path, monkeypatch, managed):
    # Requirement: actual provider acquisition propagates its error, never metadata's fallback None.
    async with prepared_agents(tmp_path, monkeypatch) as (engine, provider):
        agent = engine._find_agent("worker")
        assert isinstance(agent, AgentDef)
        realm = engine._agent_realm("worker") if managed else None
        error = ProviderError("REGISTRY_SENTINEL")
        expected_context = None
        if realm is not None:
            assert realm.binding is not None
            expected_context = realm.binding.runtime_context

        class BrokenRegistry:
            async def get_provider(self, definition, *, managed_workspace=None):
                assert managed_workspace is expected_context
                raise error

        monkeypatch.setattr(engine, "_registry", BrokenRegistry())
        with pytest.raises(ProviderError) as caught:
            await engine._get_executor_for_agent(agent, realm)
        assert caught.value is error and provider.calls == []
        assert not engine._execution_session.executed_backends()


async def test_oci_docker_working_dir_maps_generated_directory(tmp_path, monkeypatch):
    # Requirement: a directory generated by an earlier Docker step exists only in the live
    # container workspace, so OCI Docker working_dir mapping must not consult the immutable
    # CAS; invalid input is still refused lexically before any execution.
    from conductor.bundle.importer import import_bundle, prepare_bundle_push
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
    from conductor.engine.workflow import RunContext

    producer = tmp_path / "producer"
    producer.mkdir()
    root = producer / "flow.yaml"
    root.write_text(
        """\
workflow:
  name: oci-cwd
  entry_point: step
  runtime: {provider: openai}
agents:
  - name: step
    prompt: fixture
    routes: [{to: '$end'}]
""",
        encoding="utf-8",
    )
    collected = collect_bundle(
        root, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
    )
    with prepare_bundle_push(collected) as (config, _, layer):
        producer.rename(tmp_path / "unavailable")
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
        store = import_bundle(layer, config)
    pin = "oci://registry.example/repo@sha256:" + "e" * 64
    files = OciWorkflowFiles(
        OciWorkflowSource(
            OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
            store,
            config.bindings,
        )
    )
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        oci_files=files,
        run_context=RunContext(run_id="oci-docker-cwd"),
    )

    snapshot = sorted(path.relative_to(store).as_posix() for path in store.rglob("*"))
    # Inert stand-in for a directory a setup step created in the live volume only: the CAS
    # tree never gains it, yet the mapping must still succeed for the Docker realm.
    generated = tmp_path / "live-volume" / "main" / "generated"
    generated.mkdir(parents=True)

    assert engine._oci_container_directory("generated") == "/workspace/main/generated"
    assert engine._oci_container_directory("/workspace/main/generated") == (
        "/workspace/main/generated"
    )
    assert sorted(path.relative_to(store).as_posix() for path in store.rglob("*")) == snapshot

    for invalid in ("../../escape", "/etc"):
        with pytest.raises(ConfigurationError):
            engine._oci_container_directory(invalid)


OCI_PLUGIN_FLOW = """\
workflow:
  name: oci-root-plugin
  entry_point: step
  workspace: {mode: shared, persistence: durable}
  bundle: {assets: ['cwd/data']}
  runtime:
    provider: copilot
    plugins: [./plugin]
    working_dir: cwd
agents:
  - name: step
    prompt: from snapshot
    routes: [{to: '$end'}]
"""


def claude_plugin_source(producer: Path) -> None:
    """A Claude-flavor plugin with one skill and one subagent, plus a cwd asset."""
    (producer / "cwd").mkdir()
    (producer / "cwd/data").write_text("staged", encoding="utf-8")
    plugin = producer / "plugin"
    (plugin / ".claude-plugin").mkdir(parents=True)
    (plugin / ".claude-plugin/plugin.json").write_text('{"name":"toolkit"}', encoding="utf-8")
    (plugin / "agents").mkdir()
    (plugin / "agents/helper.md").write_text(
        "---\nname: helper\ndescription: Packed helper.\n---\npacked\n", encoding="utf-8"
    )
    write_skill(plugin / "skills/review", "PACKED")


def publish_oci_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flow: str, setup):
    """Collect, publish and import an OCI bundle, then return its verified files."""
    from conductor.bundle.importer import import_bundle, prepare_bundle_push
    from conductor.bundle.oci_source import (
        OciWorkflowFiles,
        OciWorkflowIdentity,
        OciWorkflowSource,
    )

    producer = tmp_path / "producer"
    producer.mkdir()
    root = producer / "flow.yaml"
    root.write_text(flow, encoding="utf-8")
    setup(producer)
    collected = collect_bundle(
        root, environment=None, allow_network=False, on_warning=lambda _: None, oci=True
    )
    with prepare_bundle_push(collected) as (config, _, layer):
        producer.rename(tmp_path / "unavailable")
        monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
        store = import_bundle(layer, config)
    pin = "oci://registry.example/repo@sha256:" + "d" * 64
    return OciWorkflowFiles(
        OciWorkflowSource(
            OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
            store,
            config.bindings,
        )
    )


def copilot_flavored_capabilities() -> ProviderCapabilities:
    """The flow declares ``provider: copilot``, so bindings are keyed to its flavor."""
    caps = RecordingProvider.CAPABILITIES
    assert caps is not None
    return caps.model_copy(update={"plugin_flavor": "copilot"})


def publish_foreign_oci_plugin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """A bundle from another producer: its plugin carries a file Conductor's own
    collector would have dropped at publish time, so the runtime skip path in
    ``read_plugin_agents`` is exercised for real."""
    from hashlib import sha256

    from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest
    from conductor.bundle.oci import OciBinding, prepare_oci_config
    from conductor.bundle.oci_source import (
        OciWorkflowFiles,
        OciWorkflowIdentity,
        OciWorkflowSource,
    )

    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
    entry = "tree/main/flow.yaml"
    manifest_path = "tree/plugins/toolkit/.claude-plugin/plugin.json"
    files = {
        entry: (
            b"workflow:\n"
            b"  name: warn\n"
            b"  entry_point: step\n"
            b"  runtime:\n"
            b"    provider: copilot\n"
            b"    plugins: [./plugin]\n"
            b"agents:\n"
            b"  - {name: step, prompt: from snapshot, routes: [{to: '$end'}]}\n"
        ),
        manifest_path: b'{"name":"toolkit"}',
        "tree/plugins/toolkit/agents/helper.md": (
            b"---\nname: helper\ndescription: Packed helper.\n---\npacked\n"
        ),
        "tree/plugins/toolkit/agents/notes.md": b"Just notes.\n",
    }
    entries = tuple(
        BundleEntry(
            logical_path=path,
            kind="file",
            size=len(data),
            digest=f"sha256:{sha256(data).hexdigest()}",
            executable=False,
            link_target=None,
            origin_kind="workflow" if path == entry else "plugin",
            origin_detail="workflow:root" if path == entry else "plugin-path:toolkit",
        )
        for path, data in files.items()
    )
    manifest = BundleManifest(
        version=1,
        bundle_digest=compute_bundle_digest(entries, {}, {}),
        entries=entries,
        skills_topology={},
        plugins_topology={},
    )
    binding = OciBinding(
        kind="plugin",
        owner=entry,
        ref_digest=f"sha256:{sha256(b'./plugin').hexdigest()}",
        targets=(manifest_path,),
        flavor="copilot",
    )
    config, _ = prepare_oci_config(manifest, (binding,))
    store = publish_bundle(manifest, files, {})
    pin = "oci://registry.example/repo@sha256:" + "d" * 64
    return OciWorkflowFiles(
        OciWorkflowSource(
            OciWorkflowIdentity(pin, pin, config.bundle_digest, entry), store, config.bindings
        )
    )


async def test_oci_skipped_plugin_agent_reaches_warning_sink(tmp_path, monkeypatch):
    # Requirement: a Claude-flavor agent file skipped for missing frontmatter during OCI
    # plugin resolution is reported with its filename and reason, not silently omitted.
    from unittest.mock import patch

    from conductor.engine.workflow import RunContext

    files = publish_foreign_oci_plugin(tmp_path, monkeypatch)
    provider = RecordingProvider(native=True)
    monkeypatch.setattr(
        RecordingProvider,
        "CAPABILITIES",
        copilot_flavored_capabilities(),
    )
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        provider,
        workflow_path=files.entrypoint,
        oci_files=files,
        run_context=RunContext(run_id="oci-plugin-warning"),
    )
    seen: list[str] = []
    with patch(
        "conductor.executor.agent._verbose_log",
        side_effect=lambda message, **_: seen.append(message),
    ):
        await engine.run({})
    assert any("notes.md" in message and "documentation" in message for message in seen), seen
    # The skip is non-fatal: the valid subagent still reaches the provider.
    assert [agent["name"] for agent in provider.calls[0]["custom_agents"]] == ["toolkit:helper"]


@pytest.mark.parametrize("damage", [None, "altered", "added"])
async def test_oci_root_required_plugin_projection_is_proven_before_dispatch(
    tmp_path, monkeypatch, damage
):
    # Requirement: a root-required native provider receives an unchanged plugin projection;
    # an altered or additional plugin component refuses resume before any dispatch.
    from dataclasses import asdict

    from conductor.bundle.collector import _Collector
    from conductor.engine.checkpoint import CheckpointData
    from conductor.engine.workflow import RunContext

    files = publish_oci_plugin(tmp_path, monkeypatch, OCI_PLUGIN_FLOW, claude_plugin_source)

    specs = []
    leases = []
    prepare = LocalRunnerBackend.prepare_run

    async def observe_prepare(backend, run):
        lease = await prepare(backend, run)
        if lease.location is not None:
            specs.append(run)
            leases.append(lease)
        return lease

    monkeypatch.setattr(LocalRunnerBackend, "prepare_run", observe_prepare)
    monkeypatch.setattr(_Collector, "collect", lambda _: pytest.fail("OCI recollected a bundle"))
    loaded = ConfigLoader(oci_files=files).load(files.entrypoint)

    def engine(provider: RecordingProvider) -> WorkflowEngine:
        return WorkflowEngine(
            loaded,
            provider,
            workflow_path=files.entrypoint,
            oci_files=files,
            run_context=RunContext(run_id="owned-oci-root-plugin"),
        )

    initial_provider = RecordingProvider(native=True)
    initial_provider.root_required = True
    monkeypatch.setattr(
        RecordingProvider,
        "CAPABILITIES",
        copilot_flavored_capabilities(),
    )
    initial = engine(initial_provider)
    await initial.run({})
    assert len(specs) == 1 and specs[0].bundle is not None
    work = Path(leases[0].location) / "work"
    dispatched = Path(initial_provider.calls[0]["skill_directories"][0])
    assert dispatched.is_relative_to(work)
    plugin_root = dispatched.parents[1]
    assert initial_provider.calls[0]["custom_agents"][0]["name"] == "toolkit:helper"
    if damage is None:
        return
    if damage == "altered":
        (dispatched / "SKILL.md").write_text(
            "---\nname: review\ndescription: Altered after import.\n---\nTAMPERED\n",
            encoding="utf-8",
        )
        match = "entry mismatch"
    else:
        (plugin_root / "smuggled.md").write_text("not in the bundle\n", encoding="utf-8")
        match = "undeclared nodes"
    identity = initial._execution_session.workspace_identities()["local"]
    checkpoint = CheckpointData(
        version=2,
        working_dir_base=str(initial._execution_session.working_dir_base),
        workflow_path=str(files.entrypoint),
        workflow_hash="fixture",
        created_at="2026-01-01T00:00:00Z",
        failure={},
        inputs={},
        current_agent="step",
        context={},
        limits={},
        run_id="owned-oci-root-plugin",
        resume_contract=initial._resume_contract(specs[0].bundle),
        workflow_source=files.source.identity,
        workspace={
            "policy": "durable",
            "identities": {"local": asdict(identity)},
            "executed_backends": ["local"],
        },
    )
    resumed_provider = RecordingProvider(native=True)
    resumed_provider.root_required = True
    resumed = engine(resumed_provider)
    with pytest.raises(ConfigurationError, match=match):
        await resumed.resume("step", checkpoint=checkpoint)
    assert resumed_provider.calls == []


async def test_oci_root_required_plugin_with_disabled_mcp_is_refused(tmp_path, monkeypatch):
    # Requirement: skills: true with mcp: false cannot be honored when the provider reaches
    # skills through the whole plugin root, so the OCI dispatch is refused explicitly.
    from conductor.engine.workflow import RunContext

    flow = OCI_PLUGIN_FLOW.replace(
        "    prompt: from snapshot\n",
        "    prompt: from snapshot\n    plugins: [{name: ./plugin, mcp: false}]\n",
    )
    files = publish_oci_plugin(tmp_path, monkeypatch, flow, claude_plugin_source)
    provider = RecordingProvider(native=True)
    provider.root_required = True
    monkeypatch.setattr(
        RecordingProvider,
        "CAPABILITIES",
        copilot_flavored_capabilities(),
    )
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        provider,
        workflow_path=files.entrypoint,
        oci_files=files,
        run_context=RunContext(run_id="oci-plugin-no-mcp"),
    )
    with pytest.raises(ConfigurationError, match="disabled MCP"):
        await engine.run({})
    assert provider.calls == []


@pytest.mark.parametrize("damage", [None, "cwd", "settings", "descendant", "snapshot", "stale"])
async def test_composition_retained_attach_uses_current_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str | None
) -> None:
    # Requirement: retained children share the root cwd but keep their own dependencies.
    from dataclasses import asdict, replace

    from conductor.bundle.oci import prepare_oci_config
    from conductor.bundle.oci_remote import PulledBundle
    from conductor.bundle.oci_source import OciWorkflowFiles
    from conductor.engine.checkpoint import CheckpointManager
    from conductor.engine.workflow import RunContext
    from conductor.exceptions import CheckpointError
    from conductor.execution.errors import WorkspaceAttachError
    from tests.oci_handoff_fixture import Artifact, publish_artifact, publish_composition

    child_yaml = """\
workflow:
  name: same
  entry_point: step
  bundle: {assets: ['cwd/data', 'settings/data']}
  runtime: {provider: copilot, skills: [./skills/review], working_dir: cwd}
agents:
  - name: step
    prompt: from snapshot
    settings_dir: settings
    routes: [{to: batch}]
for_each:
  - name: batch
    type: for_each
    source: step.output.items
    as: item
    agent: {name: step, prompt: '{{ item }}', settings_dir: settings}
    routes: [{to: '$end'}]
"""

    def setup(producer: Path) -> None:
        for name in ("cwd", "settings"):
            (producer / name).mkdir()
            (producer / name / "data").write_text(name, encoding="utf-8")
        write_skill(producer / "skills/review", "PACKED")

    child = publish_oci_plugin(tmp_path, monkeypatch, child_yaml, setup)
    config, _ = prepare_oci_config(child.declared.manifest, child.source.bindings)
    artifact = Artifact(
        PulledBundle("sha256:" + "1" * 64, config, child.source.store_path / "bundle.tar.gz")
    )
    second = Artifact(replace(artifact.pulled, manifest_digest="sha256:" + "2" * 64))
    origin = "oci://registry.example/"
    root_ref, first, alias, peer = (
        origin + name + ":v1" for name in ("root", "first", "alias", "peer")
    )
    parent = publish_artifact(
        "parent",
        authored_root=(
            "workflow:\n  name: parent\n  entry_point: a\n"
            "  workspace: {mode: shared, persistence: durable}\n"
            "  runtime: {provider: copilot}\nagents: !yamlfile fixture-only/steps.yaml\n"
        ),
        authored_steps=(
            f"- {{name: a, type: workflow, workflow: '{first}', routes: [{{to: b}}]}}\n"
            f"- {{name: b, type: workflow, workflow: '{alias}', routes: [{{to: c}}]}}\n"
            f"- {{name: c, type: workflow, workflow: '{peer}', routes: [{{to: '$end'}}]}}\n"
        ),
        children=(first, alias, peer),
        packed={"cwd/data": "parent"},
    )
    files = OciWorkflowFiles(
        publish_composition(
            root_ref, {root_ref: parent, first: artifact, alias: artifact, peer: second}
        )
    )
    monkeypatch.setattr(RecordingProvider, "CAPABILITIES", copilot_flavored_capabilities())
    loaded = ConfigLoader(oci_files=files).load(files.entrypoint)

    def engine(
        provider: RecordingProvider, source_files: OciWorkflowFiles = files
    ) -> WorkflowEngine:
        provider.output.content = {"items": ["inline"]}
        return WorkflowEngine(
            loaded,
            provider,
            workflow_path=source_files.entrypoint,
            oci_files=source_files,
            run_context=RunContext(run_id="owned-oci-composition"),
        )

    first_provider = RecordingProvider(native=True)
    initial = engine(first_provider)
    await initial.run({})
    assert len(first_provider.calls) == 6
    bundle = initial._run_bundle
    assert bundle is not None and bundle.projection_path is not None
    assert not Path(bundle.projection_path).exists()
    identity = initial._execution_session.workspace_identities()["local"]
    directory = Path(first_provider.calls[0]["skill_directories"][0])
    work = next(item for item in directory.parents if item.name == "work")
    one, two = (work / "oci" / (digit * 64) for digit in "12")
    root_cwd = work / "main/cwd"
    assert [Path(call["agent"].working_dir) for call in first_provider.calls] == [root_cwd] * 6
    assert (root_cwd / "data").read_text(encoding="utf-8") == "parent"
    assert (one / "main/cwd/data").read_text(encoding="utf-8") == "cwd"
    checkpoint_path = CheckpointManager.save_checkpoint(
        workflow_path=files.entrypoint,
        context=initial.context,
        limits=initial.limits,
        current_agent="a",
        error=None,
        inputs={},
        run_id="owned-oci-composition",
        trigger="periodic",
        workflow_source=files.source.identity,
        resume_contract=initial._resume_contract(bundle),
        workspace={
            "policy": "durable",
            "identities": {"local": asdict(identity)},
            "executed_backends": ["local"],
        },
    )
    assert checkpoint_path is not None
    checkpoint = CheckpointManager.load_checkpoint(checkpoint_path)
    assert checkpoint.resume_contract is not None
    assert checkpoint.resume_contract["bundle_digest"] == parent.pulled.config.bundle_digest
    provider = RecordingProvider(native=True)
    resumed = engine(provider)
    if damage == "snapshot":
        different = OciWorkflowFiles(
            publish_composition(
                root_ref, {root_ref: parent, first: artifact, alias: artifact, peer: artifact}
            )
        )
        assert different.source.identity.bundle_digest == files.source.identity.bundle_digest
        assert (
            different.source.identity.composition_digest != files.source.identity.composition_digest
        )
        resumed = engine(provider, different)
        with pytest.raises(CheckpointError, match="verified source"):
            await resumed.resume("a", checkpoint=checkpoint)
    elif damage == "stale":
        marker = work.parent / "identity.json"
        identity_data = json.loads(marker.read_text(encoding="utf-8"))
        assert identity_data["bundle_digest"] == bundle.staging_digest != bundle.digest
        identity_data["bundle_digest"] = bundle.digest
        marker.write_text(json.dumps(identity_data), encoding="utf-8")
        with pytest.raises(WorkspaceAttachError):
            await resumed.resume("a", checkpoint=checkpoint)
    elif damage == "cwd":
        root_cwd.rename(root_cwd.with_name("cwd-original"))
        try:
            root_cwd.symlink_to(tmp_path, target_is_directory=True)
        except OSError:
            pytest.skip("Symlink creation unavailable")
        with pytest.raises(ConfigurationError, match="symlink_escape"):
            await resumed.resume("a", checkpoint=checkpoint)
    elif damage is not None:
        logical, error = {
            "settings": ("main/settings", "oci_source_escape"),
            "descendant": ("skills/review/references/read.md", "Unsafe bundle store node"),
        }[damage]
        selected = one / logical
        # A backup inside the skill could be rejected as undeclared before the symlink.
        selected.rename(tmp_path / "original")
        try:
            selected.symlink_to(two / logical, target_is_directory=damage != "descendant")
        except OSError:
            pytest.skip("Symlink creation unavailable")
        with pytest.raises(ConfigurationError, match=error):
            await resumed.resume("a", checkpoint=checkpoint)
    else:
        (root_cwd / "data").write_text("retained", encoding="utf-8")
        await resumed.resume("a", checkpoint=checkpoint)
        assert [Path(call["agent"].working_dir) for call in provider.calls] == [root_cwd] * 6
        assert [Path(call["skill_directories"][0]) for call in provider.calls] == [
            *(one / "skills/review" for _ in range(4)),
            *(two / "skills/review" for _ in range(2)),
        ]
        assert (root_cwd / "data").read_text(encoding="utf-8") == "retained"
    if damage is not None:
        assert provider.calls == []
    if resumed._run_bundle is not None:
        assert not Path(resumed._run_bundle.projection_path or "").exists()
