"""Apple selection, settings isolation and offline preflight."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pydantic import ValidationError as SchemaError

from conductor.cli.run import _apply_provider_override, _build_mcp_servers
from conductor.config.loader import load_config
from conductor.config.schema import AgentDef, ProviderSettings, WorkflowConfig
from conductor.config.validator import validate_workflow_config
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ConfigurationError, ProviderError, ValidationError
from conductor.providers.apple import AppleProvider
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider
from conductor.providers.factory import create_provider
from conductor.providers.registry import ProviderRegistry


def _config(
    agent: dict[str, Any], *, runtime: dict[str, Any] | None = None, **extra: Any
) -> WorkflowConfig:
    return WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "apple-policy",
                "entry_point": "task",
                "runtime": {"provider": "apple", **(runtime or {})},
            },
            "agents": [{"name": "task", "prompt": "answer", "routes": [{"to": "$end"}], **agent}],
            **extra,
        }
    )


@pytest.mark.parametrize(
    "field", ["base_url", "api_key", "auth_token", "runtime_url", "runtime_token", "pool_endpoint"]
)
def test_settings_refuse_endpoints_and_credentials(field: str) -> None:
    with pytest.raises(SchemaError, match=field):
        ProviderSettings.model_validate({"name": "apple", field: "not-used"})


async def test_registry_forwards_shared_options_not_cloud_settings() -> None:
    config = _config(
        {"provider": "apple", "model": "system"},
        runtime={
            "provider": {"name": "openai", "api_key": "not-an-apple-credential"},
            "default_model": "cloud",
            "temperature": 0.6,
            "max_tokens": 120,
            "timeout": 31,
            "max_agent_iterations": 5,
            "max_session_seconds": 42,
            "mcp_servers": {"local": {"command": "example"}},
        },
    )
    validate_workflow_config(config)
    agent = config.agents[0]
    assert isinstance(agent, AgentDef)
    servers = await _build_mcp_servers(config)
    with (
        patch.object(
            AppleProvider, "__init__", autospec=True, side_effect=AppleProvider.__init__
        ) as constructor,
        patch.object(AppleProvider, "validate_connection", return_value=True),
    ):
        async with ProviderRegistry(config, mcp_servers=servers) as registry:
            provider = await registry.get_provider(agent)
            assert provider is await registry.get_provider(agent)
        constructor.assert_called_once_with(
            provider,
            model="cloud",
            temperature=0.6,
            max_tokens=120,
            timeout=31,
            max_agent_iterations=5,
            max_session_seconds=42,
            default_reasoning_effort=None,
            mcp_servers=servers,
            tool_output=config.workflow.runtime.tool_output,
        )


@pytest.mark.parametrize("injected", [True, False])
@pytest.mark.parametrize(
    ("declared", "resolved"),
    [
        ({"command": "example"}, None),
        (None, {"command": "example"}),
        ({"command": "example", "tools": ["a"]}, {"command": "example"}),
        ({"command": "example"}, {"command": "other"}),
        ({"command": "example", "args": ["a"]}, {"command": "example", "args": ["b"]}),
        ({"command": "example", "timeout": 75}, {"command": "example"}),
        ({"command": "example", "timeout": 75}, {"command": "example", "timeout": 250}),
        (
            {"type": "http", "url": "https://example.invalid"},
            {"type": "http", "url": "https://other.invalid"},
        ),
    ],
)
async def test_server_and_filter_mismatch_refused_with_omitted_grants(
    declared: dict[str, Any] | None, resolved: dict[str, Any] | None, injected: bool
) -> None:
    config = _config({}, runtime={"mcp_servers": {"srv": declared} if declared else {}})
    servers = {"srv": resolved} if resolved else {}
    with (
        patch.object(AppleProvider, "execute") as execute,
        patch.object(AppleProvider, "validate_connection") as probe,
        pytest.raises(ConfigurationError, match="Apple MCP server"),
    ):
        if injected:
            await WorkflowEngine(config, AppleProvider(mcp_servers=servers)).run({})
        else:
            async with ProviderRegistry(config, mcp_servers=servers) as registry:
                await WorkflowEngine(config, registry=registry).run({})
    probe.assert_not_called()
    execute.assert_not_called()


@pytest.mark.parametrize(("before", "after"), [("copilot", "apple"), ("apple", "copilot")])
async def test_registry_refuses_default_change_before_dispatch(before: str, after: str) -> None:
    config = _config({}, runtime={"provider": before})
    agent = config.agents[0]
    assert isinstance(agent, AgentDef)
    async with ProviderRegistry(config) as registry:
        engine = WorkflowEngine(config, registry=registry)
        _apply_provider_override(config, after)
        with patch("conductor.providers.registry.create_provider") as create:
            with pytest.raises(ConfigurationError, match="provider.*changed"):
                await engine.run({})
            with pytest.raises(ConfigurationError, match="provider.*changed"):
                await registry.get_provider(agent)
            create.assert_not_called()


async def test_resume_refuses_registry_for_a_different_root_provider() -> None:
    config = _config({}, runtime={"provider": "copilot"})
    async with ProviderRegistry(_config({})) as registry:
        with (
            patch("conductor.providers.registry.create_provider") as create,
            pytest.raises(ConfigurationError, match="provider does not match"),
        ):
            await WorkflowEngine(config, registry=registry).resume("task")
        create.assert_not_called()


async def test_slow_helper_start_does_not_hold_registry_lock() -> None:
    config = _config({"model": "system"})
    started = asyncio.Event()

    async def slow_start(*args: Any) -> None:
        started.set()
        await asyncio.Event().wait()

    with (
        patch("conductor.providers._apple.client.AppleClient._start", side_effect=slow_start),
        patch.object(AppleProvider, "validate_connection", wraps=slow_start) as probe,
        patch.object(CopilotProvider, "validate_connection", return_value=True),
    ):
        async with ProviderRegistry(config) as registry:
            task = asyncio.create_task(WorkflowEngine(config, registry=registry).run({}))
            try:
                await asyncio.wait_for(started.wait(), 3)
                unrelated = AgentDef(name="other", provider="copilot", prompt="other")
                provider = await asyncio.wait_for(registry.get_provider(unrelated), 3)
                assert isinstance(provider, CopilotProvider)
                assert not task.done()
                probe.assert_not_called()
            finally:
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task


@pytest.mark.parametrize("failure", [None, RuntimeError("probe"), asyncio.CancelledError()])
async def test_unsuccessful_factory_probe_releases_helper(failure: BaseException | None) -> None:
    with (
        patch.object(AppleProvider, "validate_connection", return_value=False, side_effect=failure),
        patch.object(AppleProvider, "close") as close,
        pytest.raises(type(failure) if failure is not None else ProviderError),
    ):
        await create_provider("apple")
    close.assert_awaited_once()


async def test_temperature_ceiling_is_live_and_static() -> None:
    config = _config({}, runtime={"temperature": 1.1})
    with pytest.raises(ConfigurationError, match="temperature"):
        validate_workflow_config(config)
    with pytest.raises(ValidationError, match="temperature"):
        await create_provider("apple", validate=False, temperature=1.1)


@pytest.mark.parametrize(
    ("agent", "runtime", "error"),
    [
        ({"model": "other"}, {}, "model: system"),
        ({"validator": {"criteria": "OK?", "model": "cloud"}}, {}, "validator.model"),
        ({"dialog": {"trigger_prompt": "Check"}}, {}, "dialog"),
        ({"context_tier": "default"}, {}, "context_tier"),
        ({"reasoning": {"effort": "{{ 'high' }}"}}, {}, "reasoning"),
        ({}, {"default_reasoning_effort": "high"}, "default_reasoning_effort"),
        ({"output": {"value": {"type": "string", "nullable": True}}}, {}, "output.value"),
        ({"provider": "apple"}, {"provider": "openai", "default_model": "cloud"}, "system"),
    ],
)
async def test_offline_and_direct_engine_refusals(
    agent: dict[str, Any], runtime: dict[str, Any], error: str
) -> None:
    config = _config(agent, runtime=runtime)
    with patch.object(AppleProvider, "validate_connection") as probe:
        with pytest.raises(ConfigurationError, match=error):
            validate_workflow_config(config)
        async with ProviderRegistry(config) as registry:
            with pytest.raises(ValidationError, match=error):
                await WorkflowEngine(config, registry=registry).run({})
        probe.assert_not_called()


@pytest.mark.parametrize("resume", [False, True])
async def test_cli_override_discards_cloud_endpoint_not_inherited_model(resume: bool) -> None:
    config = _config(
        {},
        runtime={
            "provider": {"name": "openai", "base_url": "https://example.invalid"},
            "default_model": "cloud",
        },
    )
    _apply_provider_override(config, "apple")
    assert config.workflow.runtime.provider == ProviderSettings(name="apple")
    async with ProviderRegistry(config) as registry:
        engine = WorkflowEngine(config, registry=registry)
        with pytest.raises(ValidationError, match="system"):
            if resume:
                await engine.resume("task")
            else:
                await engine.run({})


def _nested(tmp_path: Path, root: str, child: str, *, override: bool = False) -> Path:
    path = tmp_path / "root.yaml"
    path.write_text(
        "workflow: {name: root, entry_point: nested, runtime: {" + root + "}}\n"
        "agents:\n"
        "  - {name: nested, type: workflow, workflow: ./child.yaml, routes: [{to: $end}]}\n",
        encoding="utf-8",
    )
    selection = "provider: apple, model: system, " if override else ""
    (tmp_path / "child.yaml").write_text(
        "workflow: {name: child, entry_point: task, runtime: {" + child + "}}\n"
        "agents:\n"
        "  - {name: task, " + selection + "prompt: answer, routes: [{to: $end}]}\n",
        encoding="utf-8",
    )
    return path


@pytest.mark.parametrize(
    ("root", "child", "error"),
    [
        ("provider: apple, default_model: cloud", "default_model: system", "model: system"),
        ("provider: apple, temperature: 1.2", "temperature: 0.2", "temperature"),
        ("provider: copilot", "provider: apple", "inherits the root provider"),
    ],
)
async def test_child_defaults_cannot_hide_cloud_selection(
    tmp_path: Path, root: str, child: str, error: str
) -> None:
    path = _nested(tmp_path, root, child)
    config = load_config(path)
    with patch("conductor.providers.registry.create_provider") as create:
        with pytest.raises(ConfigurationError, match=error):
            validate_workflow_config(config, path)
        async with ProviderRegistry(config) as registry:
            with pytest.raises(ValidationError, match=error):
                await WorkflowEngine(config, registry=registry, workflow_path=path).run({})
        create.assert_not_called()


@pytest.mark.parametrize(
    "child_servers",
    [
        "{srv: {command: example, tools: [read]}}",
        "{srv: {command: other}}",
        "{srv: {command: example, timeout: 75}}",
        "{}",
    ],
)
async def test_child_cannot_replace_root_apple_servers(tmp_path: Path, child_servers: str) -> None:
    path = _nested(
        tmp_path,
        "provider: apple, mcp_servers: {srv: {command: example}}",
        f"mcp_servers: {child_servers}",
    )
    config = load_config(path)
    with pytest.raises(ConfigurationError, match="mcp_servers"):
        validate_workflow_config(config, path)
    async with ProviderRegistry(config, mcp_servers=await _build_mcp_servers(config)) as registry:
        with (
            patch("conductor.providers.registry.create_provider") as create,
            pytest.raises(ConfigurationError, match="mcp_servers"),
        ):
            await WorkflowEngine(config, registry=registry, workflow_path=path).run({})
        create.assert_not_called()


@pytest.mark.parametrize("override", [False, True])
async def test_child_uses_root_apple_defaults_and_local_grants(
    tmp_path: Path, override: bool
) -> None:
    skill = tmp_path / "local"
    skill.mkdir()
    (skill / "SKILL.md").write_text("---\nname: local\ndescription: Local.\n---\nLocal skill\n")
    root = "provider: copilot" if override else "provider: apple"
    path = _nested(
        tmp_path,
        root + ", temperature: 0.5, mcp_servers: {srv: {command: example, timeout: 0}}",
        "temperature: 1.5, default_reasoning_effort: high, skills: [./local]",
        override=override,
    )
    with (tmp_path / "child.yaml").open("a", encoding="utf-8") as child:
        child.write("tools: [srv__read]\n")
    config = load_config(path)
    validate_workflow_config(config, path)
    servers = await _build_mcp_servers(config)
    with (
        patch.object(AppleProvider, "get_max_prompt_tokens", return_value=None),
        patch.object(
            AppleProvider,
            "execute",
            return_value=AgentOutput(content={"text": "ok"}, raw_response="ok", model="system"),
        ) as execute,
    ):
        async with ProviderRegistry(config, mcp_servers=servers) as registry:
            await WorkflowEngine(config, registry=registry, workflow_path=path).run({})
        execute.assert_awaited_once()
        assert execute.await_args is not None
        assert execute.await_args.kwargs["tools"] == ["srv__read"]
        assert "Local skill" in execute.await_args.kwargs["rendered_prompt"]


async def test_explicit_apple_child_under_cloud_root_is_local(tmp_path: Path) -> None:
    path = _nested(
        tmp_path, "provider: copilot, default_model: cloud", "provider: apple", override=True
    )
    config = load_config(path)
    with (
        patch.object(CopilotProvider, "validate_connection") as cloud_probe,
        patch.object(CopilotProvider, "execute") as cloud,
        patch.object(AppleProvider, "validate_connection", return_value=True) as probe,
        patch.object(AppleProvider, "get_max_prompt_tokens", return_value=None),
        patch.object(
            AppleProvider,
            "execute",
            return_value=AgentOutput(content={"text": "ok"}, raw_response="ok", model="system"),
        ) as local,
    ):
        validate_workflow_config(config, path)
        probe.assert_not_called()
        async with ProviderRegistry(config) as registry:
            await WorkflowEngine(config, registry=registry, workflow_path=path).run({})
        cloud_probe.assert_not_called()
        cloud.assert_not_called()
        local.assert_awaited_once()
        assert local.await_args is not None and local.await_args.kwargs["agent"].model == "system"


@pytest.mark.parametrize("role", ["primary", "validator", "default"])
async def test_rendered_model_is_checked_before_even_the_primary(role: str) -> None:
    selection = "{{ 'cloud' }}"
    config = _config(
        {
            "model": selection if role == "primary" else None,
            "validator": {"criteria": "OK?", "model": selection if role == "validator" else None},
        },
        runtime={"default_model": selection if role == "default" else None},
    )
    validate_workflow_config(config)
    async with ProviderRegistry(config) as registry:
        with (
            patch("conductor.providers.registry.create_provider") as create,
            pytest.raises(ValidationError, match="system"),
        ):
            await WorkflowEngine(config, registry=registry).run({})
        create.assert_not_called()


async def test_override_accepts_system_and_no_ambient_cloud_fallback() -> None:
    config = _config(
        {"provider": "apple", "model": "{{ 'system' }}"},
        runtime={"provider": "copilot", "default_model": "cloud"},
    )
    validate_workflow_config(config)
    with (
        patch.object(AppleProvider, "validate_connection", return_value=True),
        patch.object(AppleProvider, "get_max_prompt_tokens", return_value=None),
        patch.object(
            AppleProvider,
            "execute",
            return_value=AgentOutput(content={"text": "ok"}, raw_response="ok", model="system"),
        ) as execute,
    ):
        async with ProviderRegistry(config) as registry:
            await WorkflowEngine(config, registry=registry).run({})
            assert registry.is_provider_active("apple")
            assert not registry.is_provider_active("copilot")
        assert execute.await_args is not None
        assert execute.await_args.kwargs["agent"].model == "system"


@pytest.mark.parametrize(
    ("server", "error"),
    [
        ({"command": "example", "headers": {"Header": "value"}}, "headers"),
        ({"type": "sse", "url": "https://example.invalid", "env": {"NAME": "value"}}, "env"),
        (
            {
                "type": "http",
                "url": "https://example.invalid",
                "secrets": [{"ref": "token", "scope": "mcp", "delivery": {"env": "TOKEN"}}],
            },
            "env",
        ),
    ],
)
async def test_incompatible_delivery_refused_before_auth(
    server: dict[str, Any], error: str
) -> None:
    config = _config({}, runtime={"mcp_servers": {"srv": server}})
    with pytest.raises(ConfigurationError, match=error):
        validate_workflow_config(config)
    with pytest.raises(ConfigurationError, match=error):
        WorkflowEngine(config, AppleProvider())
    with (
        patch("conductor.cli.run.resolve_mcp_server_config", new_callable=AsyncMock) as auth,
        pytest.raises(ConfigurationError, match=error),
    ):
        await _build_mcp_servers(config)
    auth.assert_not_called()
