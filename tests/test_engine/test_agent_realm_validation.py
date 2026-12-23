"""Static placement and secret delivery contracts for agent realms."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from conductor.config.environment import (
    AcaProfileOptions,
    DockerProfileOptions,
    EnvironmentDocument,
    ProfileDefinition,
    ResolvedEnvironment,
    SecretBinding,
    SecretBindingSource,
)
from conductor.config.schema import (
    AgentDef,
    DialogConfig,
    MCPServerDef,
    ProviderName,
    RouteDef,
    RuntimeConfig,
    ScriptStepDef,
    SecretDelivery,
    StepExecutionConfig,
    StepSecretRef,
    ValidatorConfig,
    WorkflowConfig,
    WorkflowDef,
    WorkflowDefaults,
    WorkflowStepDef,
    WorkspaceConfig,
)
from conductor.config.validator import validate_workflow_config
from conductor.engine import execution_resolution
from conductor.engine import workflow as workflow_module
from conductor.engine.run_manifest import ResolvedRunManifest, RunPreflight, compile_run_manifest
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ConfigurationError
from conductor.execution import (
    AgentEventSink,
    AgentResult,
    AgentSpec,
    RunnerCapabilities,
    WorkspaceLease,
)
from conductor.execution.local import LocalRunnerBackend
from conductor.providers.copilot import CopilotProvider
from conductor.providers.registry import ProviderRegistry


class _RemoteBackend(LocalRunnerBackend):
    """In-memory agent backend for testing dispatch without a daemon."""

    def __init__(self) -> None:
        super().__init__()
        self.specs: list[AgentSpec] = []

    def capabilities(self) -> RunnerCapabilities:
        return RunnerCapabilities(
            batch=False, sessions=False, shared_workspace=False, snapshots=False, agent=True
        )

    async def run_agent(
        self,
        spec: AgentSpec,
        lease: WorkspaceLease | None,
        *,
        on_event: AgentEventSink | None = None,
        interrupt_signal: asyncio.Event | None = None,
        execute_local: Callable[[], Awaitable[AgentResult]] | None = None,
        on_dispatch: Callable[[], None] | None = None,
    ) -> AgentResult:
        assert execute_local is None
        if on_dispatch is not None:
            on_dispatch()
        self.specs.append(spec)
        if "passed" in (spec.output_schema or {}):
            return AgentResult(content={"passed": True, "issues": []})
        return AgentResult(content={"answer": "from-remote"})


def _environment(kind: str) -> ResolvedEnvironment:
    profile = {
        "local": ProfileDefinition(backend="local"),
        "docker": ProfileDefinition(
            backend="docker",
            docker=DockerProfileOptions(image="script:test", runner_image="runner:test"),
        ),
        "docker_missing": ProfileDefinition(
            backend="docker", docker=DockerProfileOptions(image="script:test")
        ),
        "aca": ProfileDefinition(
            backend="aca", aca=AcaProfileOptions(pool_endpoint="https://pool.example.test")
        ),
    }[kind]
    return ResolvedEnvironment(
        document=EnvironmentDocument(
            default="realm",
            profiles={"realm": profile},
            secrets={
                "token": SecretBinding(
                    source=SecretBindingSource(env="CONDUCTOR_REALM_TEST_TOKEN"),
                )
            },
        ),
        name="realm-test",
        source="path",
        path=None,
        digest="sha256:test",
    )


def _config(
    *,
    provider: ProviderName | None = None,
    default_provider: ProviderName = "copilot",
    env_name: str = "MCP_TOKEN",
    with_stdio_mcp: bool = True,
) -> WorkflowConfig:
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="realm-test",
            entry_point="worker",
            runtime=RuntimeConfig(
                provider=default_provider,
                mcp_servers={"echo": MCPServerDef(command="echo")} if with_stdio_mcp else {},
            ),
        ),
        agents=[
            AgentDef(
                name="worker",
                provider=provider,
                prompt="Answer",
                execution=StepExecutionConfig(
                    secrets=[
                        StepSecretRef(
                            ref="token", scope="agent", delivery=SecretDelivery(env=env_name)
                        )
                    ]
                ),
                routes=[RouteDef(to="$end")],
            )
        ],
    )


def _validate(
    config: WorkflowConfig,
    environment: ResolvedEnvironment,
    workflow_path: Path | None = None,
) -> list[str]:
    return validate_workflow_config(
        config,
        workflow_path,
        _environment_context={
            "refs_found": False,
            "environments": {environment.name: environment},
            "explicit": True,
            "root_workflow_dir": None,
            "warned_no_environments": False,
            "warned_no_secret_environments": False,
        },
    )


@pytest.mark.parametrize("kind", ["local", "docker", "docker_missing", "aca"])
@pytest.mark.parametrize("surface", ["bare", "explicit", "compile", "dispatch"])
@pytest.mark.asyncio
async def test_agent_scope_placement_matrix(
    kind: str, surface: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: remote-only delivery is checked statically and never starts a daemon.
    monkeypatch.setenv("CONDUCTOR_REALM_TEST_TOKEN", "test-only-secret")
    config, environment = _config(), _environment(kind)
    if surface == "bare":
        warnings = validate_workflow_config(config)
        assert warnings == [
            "Agent step 'worker' agent-scope delivery requires a remote execution "
            "profile; run conductor validate --environment <name> for the full cross-check",
            "secret references could not be checked against any authored environment; "
            "run conductor validate --environment <name> for the full cross-check",
        ]
        return
    expected = None
    if kind == "local":
        expected = (
            "Agent step 'worker': local agent runtime inherits the control environment; "
            "scoped delivery for local agents is not built — use a remote execution profile "
            "or mcp/script scope."
        )
    elif kind == "docker_missing":
        expected = (
            "Agent step 'worker' resolves to Docker without docker.runner_image."
            "\n\n💡 Suggestion: Set docker.runner_image to an image containing the "
            "Conductor runner."
        )
    if expected is not None:
        if surface == "explicit":
            prefix = "environment 'realm-test': " if kind == "docker_missing" else ""
            expected = (
                f"Workflow configuration validation failed:\n  - {prefix}{expected}"
                "\n\n💡 Suggestion: Fix the validation errors listed above and try again."
            )
        with pytest.raises(ConfigurationError) as failure:
            if surface == "explicit":
                _validate(config, environment)
            elif surface == "compile":
                compile_run_manifest(config, workflow_path=None, environment=environment)
            else:
                WorkflowEngine(config, execution_environment=environment)
        assert str(failure.value) == expected
        return
    if surface == "explicit":
        assert _validate(config, environment) == []
    elif surface == "compile":
        manifest = compile_run_manifest(config, workflow_path=None, environment=environment)
        profile = manifest.profiles["worker"]
        assert profile.inner_provider == "copilot"
        assert profile.realm_image == ("runner:test" if kind == "docker" else None)
        assert [(use.scope, use.delivery_name) for use in manifest.secrets] == [
            ("agent", "MCP_TOKEN")
        ]
        assert "test-only-secret" not in str(manifest.model_dump(mode="json"))
    else:
        backend = _RemoteBackend()
        monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "fixed-test-token")
        monkeypatch.setitem(execution_resolution.BACKEND_FACTORIES, kind, lambda: backend)
        # Bundle materialization belongs to the Docker backend suite, not dispatch.
        monkeypatch.setattr(workflow_module, "prepare_run_bundle", AsyncMock(return_value=None))
        engine = WorkflowEngine(
            config,
            CopilotProvider(mock_handler=lambda *_: {}),
            execution_environment=environment,
        )
        assert await engine.run({}) == {}
        assert len(backend.specs) == 1
        assert backend.specs[0].env_overlay == {"MCP_TOKEN": "test-only-secret"}
        credentials = backend.specs[0].provider_credentials
        assert credentials is not None
        assert credentials["github_token"].get_secret_value() == "fixed-test-token"


@pytest.mark.asyncio
async def test_remote_dispatch_and_validator_never_construct_host_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: remote dispatch and metadata use static configuration, never a host SDK.
    monkeypatch.setenv("CONDUCTOR_REALM_TEST_TOKEN", "test-only-secret")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "fixed-test-token")
    config = _config()
    config.agents[0] = config.agents[0].model_copy(
        update={"validator": ValidatorConfig(criteria="Accurate")}
    )
    config.workflow.runtime.temperature = 0.35
    config.workflow.runtime.default_model = "gpt-4.1"
    config.workflow.runtime.default_reasoning_effort = "high"
    config.workflow.runtime.default_context_tier = "long_context"
    config.workflow.runtime.max_agent_iterations = 9
    config.workflow.runtime.max_session_seconds = 120
    backend = _RemoteBackend()
    monkeypatch.setitem(execution_resolution.BACKEND_FACTORIES, "aca", lambda: backend)
    create = AsyncMock(side_effect=AssertionError("host provider constructed"))
    monkeypatch.setattr("conductor.providers.registry.create_provider", create)

    engine = WorkflowEngine(
        config, registry=ProviderRegistry(config), execution_environment=_environment("aca")
    )
    assert await engine.run({}) == {}
    create.assert_not_awaited()
    assert len(backend.specs) == 2
    spec, grader = backend.specs
    assert (spec.model_provider, spec.model, spec.temperature) == ("copilot", "gpt-4.1", 0.35)
    assert (spec.max_agent_iterations, spec.max_session_seconds) == (9, 120)
    assert (spec.reasoning_effort, spec.context_tier) == ("high", "long_context")
    assert spec.tool_output == config.workflow.runtime.tool_output.model_dump(mode="json")
    assert spec.env_overlay == {"MCP_TOKEN": "test-only-secret"}
    assert grader.env_overlay is None and grader.mcp_servers is None


@pytest.mark.asyncio
async def test_remote_engine_runs_without_a_host_provider_or_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: a remote-only engine needs no host provider object or SDK connection.
    monkeypatch.setenv("CONDUCTOR_REALM_TEST_TOKEN", "test-only-secret")
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "fixed-test-token")
    backend = _RemoteBackend()
    monkeypatch.setitem(execution_resolution.BACKEND_FACTORIES, "aca", lambda: backend)
    config = _config()

    engine = WorkflowEngine(config, execution_environment=_environment("aca"))
    assert engine.provider is None and engine.executor is None
    assert await engine.run({}) == {}
    assert engine.provider is None and engine.executor is None
    assert [spec.model_provider for spec in backend.specs] == ["copilot"]


@pytest.mark.asyncio
async def test_remote_copilot_max_tokens_rejected_before_backend_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: Copilot cannot silently ignore a requested output-token cap in a realm.
    monkeypatch.setenv("CONDUCTOR_REALM_TEST_TOKEN", "test-only-secret")
    config = _config()
    config.workflow.runtime.max_tokens = 512
    backend = _RemoteBackend()
    monkeypatch.setitem(execution_resolution.BACKEND_FACTORIES, "aca", lambda: backend)
    create = AsyncMock(side_effect=AssertionError("host provider constructed"))
    monkeypatch.setattr("conductor.providers.registry.create_provider", create)

    with pytest.raises(ConfigurationError, match="copilot.*max_tokens"):
        _validate(config, _environment("aca"))
    with pytest.raises(ConfigurationError, match="copilot.*max_tokens"):
        compile_run_manifest(config, workflow_path=None, environment=_environment("aca"))
    with pytest.raises(ConfigurationError, match="copilot.*max_tokens"):
        engine = WorkflowEngine(
            config, registry=ProviderRegistry(config), execution_environment=_environment("aca")
        )
        await engine.run({})
    assert backend.specs == []
    create.assert_not_awaited()


@pytest.mark.parametrize("provider", ["claude", "openai"])
@pytest.mark.asyncio
async def test_remote_override_receives_generation_settings_without_host_provider(
    provider: ProviderName, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: remote overrides that support max_tokens receive the root runtime cap.
    monkeypatch.setenv("CONDUCTOR_REALM_TEST_TOKEN", "test-only-secret")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-key")
    monkeypatch.setenv("OPENAI_API_KEY", "openai-key")
    config = _config(provider=provider)
    config.workflow.runtime.temperature = 0.41
    config.workflow.runtime.max_tokens = 2048
    backend = _RemoteBackend()
    monkeypatch.setitem(execution_resolution.BACKEND_FACTORIES, "aca", lambda: backend)
    create = AsyncMock(side_effect=AssertionError("host provider constructed"))
    monkeypatch.setattr("conductor.providers.registry.create_provider", create)

    engine = WorkflowEngine(
        config, registry=ProviderRegistry(config), execution_environment=_environment("aca")
    )
    assert await engine.run({}) == {}
    create.assert_not_awaited()
    assert len(backend.specs) == 1
    assert (backend.specs[0].model_provider, backend.specs[0].temperature) == (provider, 0.41)
    assert backend.specs[0].max_tokens == 2048


@pytest.mark.asyncio
async def test_nested_remote_override_uses_root_registry_settings_without_host_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: inherited and overridden providers use root registry settings.
    child = tmp_path / "child.yaml"
    child.write_text(
        """workflow:
  name: child
  entry_point: first
  runtime:
    provider: claude
    temperature: 0.9
agents:
  - name: first
    prompt: first
    routes:
      - to: second
  - name: second
    provider: claude
    prompt: second
    routes:
      - to: $end
""",
        encoding="utf-8",
    )
    root = tmp_path / "root.yaml"
    root.write_text("workflow: root", encoding="utf-8")
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="root",
            entry_point="delegate",
            runtime=RuntimeConfig.model_validate(
                {
                    "provider": {
                        "name": "copilot",
                        "base_url": "https://models.example.test/v1",
                        "api_key": "root-key",
                    },
                    "temperature": 0.4,
                    "max_agent_iterations": 7,
                }
            ),
        ),
        agents=[
            WorkflowStepDef(
                name="delegate",
                workflow="child.yaml",
                execution=StepExecutionConfig(profile="local"),
                routes=[RouteDef(to="$end")],
            )
        ],
    )
    environment = _environment("aca")
    environment.document.profiles["local"] = ProfileDefinition(backend="local")
    backend = _RemoteBackend()
    monkeypatch.setenv("ANTHROPIC_API_KEY", "claude-key")
    monkeypatch.setitem(execution_resolution.BACKEND_FACTORIES, "aca", lambda: backend)
    create = AsyncMock(side_effect=AssertionError("host provider constructed"))
    monkeypatch.setattr("conductor.providers.registry.create_provider", create)

    engine = WorkflowEngine(
        config,
        registry=ProviderRegistry(config),
        workflow_path=root,
        execution_environment=environment,
    )
    assert await engine.run({}) == {}
    create.assert_not_awaited()
    assert [(spec.name, spec.model_provider) for spec in backend.specs] == [
        ("first", "copilot"),
        ("second", "claude"),
    ]
    first, second = backend.specs
    assert first.temperature == second.temperature == 0.4
    assert first.max_agent_iterations == second.max_agent_iterations == 7
    assert first.provider_credentials is not None
    assert first.provider_credentials["base_url"] == "https://models.example.test/v1"
    assert first.provider_credentials["api_key"].get_secret_value() == "root-key"
    assert second.provider_credentials is not None
    assert second.provider_credentials["api_key"].get_secret_value() == "claude-key"
    assert "base_url" not in second.provider_credentials


@pytest.mark.parametrize("kind", ["docker", "aca"])
def test_remote_dialog_rejected_by_validate_and_manifest(kind: str) -> None:
    # Requirement: dialog is local-only until the remote backend can evaluate and converse.
    config = _config()
    config.agents[0] = config.agents[0].model_copy(
        update={"dialog": DialogConfig(trigger_prompt="Clarify the answer")}
    )
    environment = _environment(kind)
    with pytest.raises(ConfigurationError, match="dialog.*remote"):
        _validate(config, environment)
    with pytest.raises(ConfigurationError, match="dialog.*remote"):
        compile_run_manifest(config, workflow_path=None, environment=environment)
    with pytest.raises(ConfigurationError, match="dialog.*remote"):
        WorkflowEngine(config, execution_environment=environment)


@pytest.mark.parametrize("kind", ["docker", "aca"])
def test_remote_session_key_rejected_by_validate_and_manifest(kind: str) -> None:
    # Requirement: a key the remote runner never receives must not start fresh sessions silently.
    config = _config()
    config.agents[0] = config.agents[0].model_copy(update={"session_key": "investigation"})
    environment = _environment(kind)
    with pytest.raises(ConfigurationError, match="session_key.*remote"):
        _validate(config, environment)
    with pytest.raises(ConfigurationError, match="session_key.*remote"):
        compile_run_manifest(config, workflow_path=None, environment=environment)
    with pytest.raises(ConfigurationError, match="session_key.*remote"):
        WorkflowEngine(config, execution_environment=environment)


def test_local_profile_accepts_session_key() -> None:
    # Requirement: only remote placement loses the key; a local profile keeps continuity.
    config = _config()
    config.agents[0] = config.agents[0].model_copy(
        update={"session_key": "investigation", "execution": None}
    )
    _validate(config, _environment("local"))
    compile_run_manifest(config, workflow_path=None, environment=_environment("local"))


@pytest.mark.parametrize(
    "name",
    [
        "base_url",
        "api_key",
        "bearer_token",
        "github_token",
        "GITHUB_TOKEN",
        "GH_TOKEN",
        "COPILOT_GITHUB_TOKEN",
        "COPILOT_PROVIDER_API_KEY",
        "COPILOT_PROVIDER_BEARER_TOKEN",
        "OPENAI_API_KEY",
        "ANTHROPIC_API_KEY",
    ],
)
def test_reserved_agent_delivery_names_are_rejected_before_execution(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: per-call MCP variables cannot shadow model provider credentials.
    monkeypatch.setenv("CONDUCTOR_REALM_TEST_TOKEN", "test-only-secret")
    config, environment = _config(env_name=name), _environment("docker")
    with pytest.raises(ConfigurationError, match="reserved for provider credentials"):
        _validate(config, environment)
    with pytest.raises(ConfigurationError, match="reserved for provider credentials"):
        compile_run_manifest(config, workflow_path=None, environment=environment)


@pytest.mark.parametrize("provider", ["claude-agent-sdk", "hermes"])
def test_unsupported_inner_provider_override_fails_both_static_gates(
    provider: ProviderName,
) -> None:
    # Requirement: an agent override, not just the workflow default, controls inner placement.
    config, environment = _config(provider=provider), _environment("aca")
    with pytest.raises(
        ConfigurationError, match="supported inner providers: copilot, openai, claude"
    ):
        _validate(config, environment)
    with pytest.raises(
        ConfigurationError, match="supported inner providers: copilot, openai, claude"
    ):
        compile_run_manifest(config, workflow_path=None, environment=environment)


def test_legacy_manifest_payload_round_trips_without_realm_fields() -> None:
    # Requirement: older version-one payloads stay readable and script-only dumps stay stable.
    config = WorkflowConfig(
        workflow=WorkflowDef(name="local", entry_point="worker"),
        agents=[AgentDef(name="worker", prompt="Answer", routes=[RouteDef(to="$end")])],
    )
    payload = compile_run_manifest(
        config, workflow_path=None, environment=_environment("local")
    ).model_dump(mode="json")
    assert payload["version"] == 1
    assert "realm_image" not in payload["profiles"]["worker"]
    assert "inner_provider" not in payload["profiles"]["worker"]
    assert ResolvedRunManifest.model_validate(payload).model_dump(mode="json") == payload


def test_script_only_manifest_omits_agent_realm_fields() -> None:
    # Requirement: adding remote-agent audit fields does not alter script-only dumps.
    config = WorkflowConfig(
        workflow=WorkflowDef(name="script", entry_point="run"),
        agents=[ScriptStepDef(name="run", command="echo")],
    )
    profile = compile_run_manifest(
        config, workflow_path=None, environment=_environment("local")
    ).model_dump(mode="json")["profiles"]["run"]
    assert profile == {"profile": "realm", "backend": "local", "inherit_control_environment": True}


@pytest.mark.parametrize("provider", ["claude-agent-sdk", "hermes"])
def test_unsupported_workflow_default_provider_fails_remote_compile(
    provider: ProviderName,
) -> None:
    # Requirement: the workflow default is the effective inner provider without an override.
    config = _config(default_provider=provider)
    with pytest.raises(
        ConfigurationError, match="supported inner providers: copilot, openai, claude"
    ):
        compile_run_manifest(config, workflow_path=None, environment=_environment("docker"))


def _model_limits_config() -> WorkflowConfig:
    runtime = RuntimeConfig.model_validate(
        {
            "default_model": "m",
            "provider": {
                "name": "copilot",
                "base_url": "https://route.example.test",
                "api_key": "k",
                "model_limits": {
                    "m": {
                        "max_context_window_tokens": 1000,
                        "max_prompt_tokens": 800,
                        "max_output_tokens": 200,
                    }
                },
            },
        }
    )
    return WorkflowConfig(
        workflow=WorkflowDef(name="limits", entry_point="worker", runtime=runtime),
        agents=[AgentDef(name="worker", prompt="Answer", routes=[RouteDef(to="$end")])],
    )


@pytest.mark.parametrize("kind", ["docker", "aca"])
def test_copilot_model_limits_refused_for_remote_agents_on_both_static_gates(kind: str) -> None:
    # Requirement: the remote runner protocol cannot carry model budgets, so refuse placement.
    config, environment = _model_limits_config(), _environment(kind)
    with pytest.raises(ConfigurationError, match="does not support runtime.provider.model_limits"):
        _validate(config, environment)
    with pytest.raises(ConfigurationError, match="does not support runtime.provider.model_limits"):
        compile_run_manifest(config, workflow_path=None, environment=environment)


def test_copilot_model_limits_accepted_for_local_agents() -> None:
    # Requirement: local managed sessions forward model budgets themselves.
    config, environment = _model_limits_config(), _environment("local")
    _validate(config, environment)
    compile_run_manifest(config, workflow_path=None, environment=environment)


def _nested_model_limits_configs(
    directory: Path, *, root_limits: bool, child_limits: bool
) -> tuple[WorkflowConfig, WorkflowConfig, Path]:
    root = _model_limits_config()
    root.workflow.name = "root"
    root.workflow.entry_point = "delegate"
    root.workflow.defaults = WorkflowDefaults(execution=StepExecutionConfig(profile="local"))
    root.agents = [
        WorkflowStepDef(
            name="delegate",
            workflow="child.yaml",
            routes=[RouteDef(to="$end")],
        )
    ]
    child = _model_limits_config()
    child.workflow.name = "child"
    child.workflow.defaults = WorkflowDefaults(execution=StepExecutionConfig(profile="realm"))
    if not root_limits:
        root.workflow.runtime.provider = root.workflow.runtime.provider.model_copy(
            update={"model_limits": None}
        )
    if not child_limits:
        child.workflow.runtime.provider = child.workflow.runtime.provider.model_copy(
            update={"model_limits": None}
        )
    root_path = directory / "root.yaml"
    root_path.write_text(json.dumps(root.model_dump(mode="json")), encoding="utf-8")
    (directory / "child.yaml").write_text(
        json.dumps(child.model_dump(mode="json")), encoding="utf-8"
    )
    return root, child, root_path


@pytest.mark.parametrize("kind", ["docker", "aca"])
@pytest.mark.parametrize("root_limits", [False, True], ids=["child-only", "root-only"])
async def test_nested_remote_model_limits_use_root_settings(
    kind: str,
    root_limits: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, _, root_path = _nested_model_limits_configs(
        tmp_path, root_limits=root_limits, child_limits=not root_limits
    )
    environment = _environment(kind)
    environment.document.profiles["local"] = ProfileDefinition(backend="local")
    error = "does not support runtime.provider.model_limits"
    if root_limits:
        with pytest.raises(ConfigurationError, match=error) as failure:
            _validate(config, environment, root_path)
        assert "child.yaml" in str(failure.value)
    else:
        warnings = _validate(config, environment, root_path)
        assert any("model_limits" in warning and "ignored" in warning for warning in warnings)

    engine = WorkflowEngine(
        config,
        registry=ProviderRegistry(config),
        workflow_path=root_path,
        execution_environment=environment,
    )
    run_child = AsyncMock(return_value={})
    monkeypatch.setattr(engine, "_run_child_engine", run_child)
    delegate = config.agents[0]
    assert isinstance(delegate, WorkflowStepDef)
    if root_limits:
        with pytest.raises(ConfigurationError, match=error):
            await engine._execute_subworkflow(delegate, {})
        run_child.assert_not_awaited()
    else:
        await engine._execute_subworkflow(delegate, {})
        run_child.assert_awaited_once()
        child_engine = run_child.await_args.args[0]
        profile = child_engine._execution_resolver.manifest.profiles["worker"]
        assert profile.backend == kind
        assert profile.profile == "realm"
        assert child_engine._execution_session is engine._execution_session


@pytest.mark.parametrize("root_limits", [False, True], ids=["child-only", "root-only"])
def test_retained_workspace_preflight_uses_root_model_limits_for_child_closure(
    root_limits: bool, tmp_path: Path
) -> None:
    config, _, root_path = _nested_model_limits_configs(
        tmp_path, root_limits=root_limits, child_limits=not root_limits
    )
    config.workflow.workspace = WorkspaceConfig(persistence="durable")
    root_path.write_text(json.dumps(config.model_dump(mode="json")), encoding="utf-8")
    environment = _environment("docker")
    environment.document.profiles["local"] = ProfileDefinition(backend="local")
    preflight = RunPreflight(config, root_path, environment)
    if root_limits:
        with pytest.raises(
            ConfigurationError, match="does not support runtime.provider.model_limits"
        ):
            preflight.validate_local()
        with pytest.raises(
            ConfigurationError, match="does not support runtime.provider.model_limits"
        ):
            compile_run_manifest(config, workflow_path=root_path, environment=environment)
    else:
        preflight.validate_local()
        assert {node.path.name for node in preflight.nodes} == {"root.yaml", "child.yaml"}
        manifest = compile_run_manifest(
            config, workflow_path=root_path, environment=environment, _preflight=preflight
        )
        assert manifest.workspace is not None
        assert manifest.workspace.persistence == "durable"


@pytest.mark.parametrize("construction", ["sequential", "for_each"])
@pytest.mark.parametrize(
    ("budgets", "expect_warning"),
    [
        ("child-only", True),
        ("different", True),
        ("equal", False),
        ("root-only", False),
        ("different-provider", True),
    ],
)
async def test_child_construction_warns_once_for_ignored_model_limits(
    construction: str,
    budgets: str,
    expect_warning: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config, child, root_path = _nested_model_limits_configs(
        tmp_path, root_limits=budgets != "child-only", child_limits=budgets != "root-only"
    )
    if budgets == "different":
        limits = child.workflow.runtime.provider.model_limits
        assert limits is not None
        child.workflow.runtime.provider = child.workflow.runtime.provider.model_copy(
            update={
                "model_limits": {"m": limits["m"].model_copy(update={"max_prompt_tokens": 700})}
            }
        )
    elif budgets == "different-provider":
        config.workflow.runtime.provider = RuntimeConfig(provider="openai").provider
    (tmp_path / "child.yaml").write_text(
        json.dumps(child.model_dump(mode="json")), encoding="utf-8"
    )
    environment = _environment("local")
    environment.document.profiles["local"] = ProfileDefinition(backend="local")
    caplog.set_level(logging.WARNING, logger="conductor.engine.workflow")
    engine = WorkflowEngine(
        config,
        registry=ProviderRegistry(config),
        workflow_path=root_path,
        execution_environment=environment,
    )
    run_child = AsyncMock(return_value={})
    monkeypatch.setattr(engine, "_run_child_engine", run_child)
    delegate = config.agents[0]
    assert isinstance(delegate, WorkflowStepDef)
    if construction == "sequential":
        await engine._execute_subworkflow(delegate, {})
    else:
        await engine._execute_subworkflow_with_inputs(delegate, {}, slot_key="batch[0]")

    run_child.assert_awaited_once()
    warnings = [
        record.getMessage()
        for record in caplog.records
        if record.name == "conductor.engine.workflow" and "model_limits" in record.getMessage()
    ]
    assert len(warnings) == int(expect_warning)
    if expect_warning:
        assert str(tmp_path / "child.yaml") in warnings[0]
        assert "runtime.provider.model_limits is ignored" in warnings[0]
        assert (
            "configure budgets on the root workflow's runtime.provider.model_limits" in warnings[0]
        )
