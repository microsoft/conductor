"""Tests for structured ``runtime.provider`` plumbing through ``CopilotProvider``.

Covers issue #136: the resolver (env-var fallbacks, activation gate, secret
unwrap) and the central ``_apply_provider_config`` plumbing into both the
main agent session and dialog turns.
"""

from __future__ import annotations

import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from pydantic import SecretStr, ValidationError

from conductor.config.schema import (
    AzureProviderOptions,
    CopilotModelLimits,
    ProviderSettings,
    RuntimeConfig,
)
from conductor.exceptions import ProviderError
from conductor.providers.copilot import CopilotProvider


def _make_provider(**kwargs: Any) -> CopilotProvider:
    return CopilotProvider(**kwargs)


def _spawned_client_kwargs() -> dict[str, Any]:
    """The ``CopilotClient`` arguments for a nested runtime without telemetry."""
    from copilot.client import RuntimeConnection

    return {"mode": "coding-agent", "runtime": RuntimeConnection.for_spawned_stdio()}


def _byok_provider(session_kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return the custom-routing config an SDK 2.x session call carries.

    Custom routing reaches the SDK as one BYOK connection named ``conductor``
    that is also the default provider, with Copilot API models disabled.
    """
    inference = session_kwargs["inference"]
    assert inference["default_provider"] == "conductor"
    assert session_kwargs["github"]["capi"]["enabled"] is False
    (provider,) = inference["providers"]
    assert provider["name"] == "conductor"
    return {key: value for key, value in provider.items() if key != "name"}


class TestResolveSdkProviderConfig:
    """Unit-tests for ``CopilotProvider._resolve_sdk_provider_config``."""

    def test_no_settings_returns_none(self) -> None:
        provider = _make_provider()
        assert provider._resolve_sdk_provider_config() is None

    def test_name_only_returns_none(self) -> None:
        """Default routing (no custom fields) must not forward a provider
        dict to the SDK — that would silently activate based on ambient
        OpenAI env vars."""
        provider = _make_provider(provider_settings=ProviderSettings(name="copilot"))
        assert provider._resolve_sdk_provider_config() is None

    def test_env_vars_alone_do_not_activate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Ambient ``OPENAI_*`` env vars must not divert default Copilot traffic."""
        monkeypatch.setenv("OPENAI_BASE_URL", "http://env-host/v1")
        monkeypatch.setenv("OPENAI_API_KEY", "sk-from-env")
        provider = _make_provider(provider_settings=ProviderSettings(name="copilot"))
        assert provider._resolve_sdk_provider_config() is None

    def test_full_yaml_config_passes_through(self) -> None:
        s = ProviderSettings.model_validate(
            {
                "name": "copilot",
                "type": "openai",
                "wire_api": "completions",
                "base_url": "http://localhost:11434/v1",
                "api_key": "sk-yaml",
            }
        )
        provider = _make_provider(provider_settings=s, model="ollama/llama3")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg == {
            "type": "openai",
            "wire_api": "completions",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-yaml",
        }

    def test_yaml_base_url_then_env_api_key(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """YAML opts in; ``COPILOT_PROVIDER_API_KEY`` fills missing
        ``api_key``. Ambient ``OPENAI_API_KEY`` is intentionally NOT
        used as a fallback (credential-leak risk)."""
        monkeypatch.setenv("COPILOT_PROVIDER_API_KEY", "sk-copilot-env")
        # Ambient OPENAI_API_KEY must NOT be consulted.
        monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-should-not-leak")
        s = ProviderSettings(name="copilot", base_url="http://yaml/v1")
        provider = _make_provider(provider_settings=s, model="custom-model")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg == {
            "type": "openai",  # defaulted because base_url is set
            "base_url": "http://yaml/v1",
            "api_key": "sk-copilot-env",
        }

    def test_openai_api_key_is_not_an_ambient_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression: ambient ``OPENAI_API_KEY`` must not leak into the
        SDK provider config — only the namespaced
        ``COPILOT_PROVIDER_API_KEY`` is a fallback."""
        monkeypatch.delenv("COPILOT_PROVIDER_API_KEY", raising=False)
        monkeypatch.setenv("OPENAI_API_KEY", "sk-do-not-leak")
        s = ProviderSettings(name="copilot", base_url="http://ollama/v1")
        provider = _make_provider(provider_settings=s, model="m")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert "api_key" not in cfg

    def test_copilot_provider_env_var_takes_precedence_over_openai(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``COPILOT_PROVIDER_BASE_URL`` beats ``OPENAI_BASE_URL``."""
        monkeypatch.setenv("OPENAI_BASE_URL", "http://openai/v1")
        monkeypatch.setenv("COPILOT_PROVIDER_BASE_URL", "http://copilot-env/v1")
        monkeypatch.setenv("COPILOT_PROVIDER_API_KEY", "copilot-env-key")
        s = ProviderSettings(name="copilot", api_key="anchor-key", wire_api="completions")
        provider = _make_provider(provider_settings=s, model="m")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert cfg["base_url"] == "http://copilot-env/v1"
        # api_key in YAML wins over env fallback.
        assert cfg["api_key"] == "anchor-key"

    def test_openai_base_url_fallback_alone(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """``OPENAI_BASE_URL`` IS a recognized fallback (URLs are not
        secrets) — but only after YAML opts in via some other field."""
        monkeypatch.delenv("COPILOT_PROVIDER_BASE_URL", raising=False)
        monkeypatch.setenv("OPENAI_BASE_URL", "http://env-only/v1")
        s = ProviderSettings(name="copilot", api_key="anchor-key", type="openai")
        provider = _make_provider(provider_settings=s, model="m")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert cfg["base_url"] == "http://env-only/v1"

    def test_bearer_token_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COPILOT_PROVIDER_BEARER_TOKEN", "bearer-from-env")
        s = ProviderSettings(name="copilot", base_url="http://x/v1")
        provider = _make_provider(provider_settings=s, model="m")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert cfg["bearer_token"] == "bearer-from-env"

    def test_azure_options_nested(self) -> None:
        s = ProviderSettings(
            name="copilot",
            type="azure",
            base_url="https://x.openai.azure.com",
            api_key="azure-key",
            azure=AzureProviderOptions(api_version="2024-10-21"),
        )
        provider = _make_provider(provider_settings=s, model="gpt-4o")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg == {
            "type": "azure",
            "base_url": "https://x.openai.azure.com",
            "api_key": "azure-key",
            "azure": {"api_version": "2024-10-21"},
        }

    def test_headers_passed_through(self) -> None:
        s = ProviderSettings(
            name="copilot",
            type="openai",
            base_url="http://x/v1",
            headers={"X-Custom": "yes", "Authorization": "Bearer foo"},
        )
        provider = _make_provider(provider_settings=s, model="m")
        cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert cfg["headers"] == {"X-Custom": "yes", "Authorization": "Bearer foo"}

    def test_dual_credentials_in_yaml_warns(self, caplog: pytest.LogCaptureFixture) -> None:
        s = ProviderSettings(
            name="copilot",
            base_url="http://x/v1",
            api_key="k",
            bearer_token="t",
        )
        provider = _make_provider(provider_settings=s, model="m")
        with caplog.at_level("WARNING", logger="conductor.providers.copilot"):
            cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert cfg.get("api_key") == "k"
        assert cfg.get("bearer_token") == "t"
        assert any("bearer_token" in r.message for r in caplog.records), (
            "expected a warning about dual api_key+bearer_token"
        )

    def test_dual_credentials_yaml_plus_env_warns(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Regression for silent-failures #5: the dual-credential warning
        must fire on YAML × env mixing (api_key in YAML,
        ``COPILOT_PROVIDER_BEARER_TOKEN`` in env), not just YAML-only.
        """
        monkeypatch.setenv("COPILOT_PROVIDER_BEARER_TOKEN", "bearer-from-env")
        s = ProviderSettings(name="copilot", base_url="http://x/v1", api_key="yaml-key")
        provider = _make_provider(provider_settings=s, model="m")
        with caplog.at_level("WARNING", logger="conductor.providers.copilot"):
            cfg = provider._resolve_sdk_provider_config()
        assert cfg is not None
        assert cfg["api_key"] == "yaml-key"
        assert cfg["bearer_token"] == "bearer-from-env"
        assert any("bearer_token" in r.message for r in caplog.records), (
            "expected a warning when api_key (YAML) and bearer_token (env) both resolve"
        )

    def test_raises_when_routing_resolves_to_empty(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Regression for silent-failures #1: when has_custom_routing()
        is True but every resolved field is falsy (e.g. all expected env
        vars are unset), raise a clear error instead of silently
        dropping the SDK provider kwarg."""
        from conductor.exceptions import ProviderError

        # All COPILOT_PROVIDER_* and OPENAI_BASE_URL absent.
        for var in (
            "COPILOT_PROVIDER_BASE_URL",
            "OPENAI_BASE_URL",
            "COPILOT_PROVIDER_API_KEY",
            "COPILOT_PROVIDER_BEARER_TOKEN",
        ):
            monkeypatch.delenv(var, raising=False)

        # bearer_token from YAML is *intentionally* the only field set;
        # then bypass schema validation via model_construct to simulate a
        # caller (or future schema bug) that lets an empty SecretStr through.
        s = ProviderSettings.model_construct(name="copilot", bearer_token=SecretStr(""))
        provider = _make_provider(provider_settings=s, model="m")
        with pytest.raises(ProviderError, match="no usable fields"):
            provider._resolve_sdk_provider_config()

    def test_default_model_warning_on_custom_routing(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        s = ProviderSettings(name="copilot", base_url="http://ollama/v1")
        with caplog.at_level("WARNING", logger="conductor.providers.copilot"):
            _make_provider(provider_settings=s)  # no model kwarg → warn
        msgs = [r.message.lower() for r in caplog.records]
        assert any("custom copilot provider routing" in m for m in msgs), msgs

    def test_no_default_model_warning_when_user_supplies_model(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Regression for silent-failures #4: the warning must be tied
        to *whether the caller supplied a model*, not to a magic-string
        comparison against the SDK fallback. A user who explicitly
        picks the same model name as the fallback must NOT see the
        warning."""
        s = ProviderSettings(name="copilot", base_url="http://ollama/v1")
        with caplog.at_level("WARNING", logger="conductor.providers.copilot"):
            _make_provider(provider_settings=s, model="gpt-4o")
        msgs = [r.message.lower() for r in caplog.records]
        assert not any("custom copilot provider routing" in m for m in msgs), (
            "explicit model should suppress the default-model warning even "
            "when it matches the SDK fallback"
        )


class TestApplyProviderConfig:
    """``_apply_provider_config`` mutates session kwargs in place."""

    def test_no_settings_leaves_kwargs_unchanged(self) -> None:
        provider = _make_provider()
        kwargs: dict[str, Any] = {"model": "gpt-4o"}
        provider._apply_provider_config(kwargs, "gpt-4o")
        assert "provider" not in kwargs
        assert "byok_model" not in kwargs

    def test_custom_routing_attaches_provider_dict(self) -> None:
        s = ProviderSettings(name="copilot", base_url="http://x/v1", api_key="k")
        provider = _make_provider(provider_settings=s, model="m")
        kwargs: dict[str, Any] = {"model": "m"}
        provider._apply_provider_config(kwargs, "m")
        assert kwargs["provider"] == {
            "type": "openai",
            "base_url": "http://x/v1",
            "api_key": "k",
        }
        assert kwargs["byok_model"] == "m"


class TestSessionKwargsPlumbing:
    """End-to-end: provider config reaches ``create_session`` in both
    main agent execution and dialog turns."""

    def _build_mocked_provider(
        self, captured: dict[str, Any], provider_settings: ProviderSettings | None
    ) -> CopilotProvider:
        provider = CopilotProvider(provider_settings=provider_settings, model="custom-model")
        provider._started = True

        session = AsyncMock()
        captured_callback: dict[str, Any] = {}

        def on_event(callback: Any) -> None:
            captured_callback["cb"] = callback

        session.on = on_event

        async def send(prompt: str) -> None:
            captured["sent_prompt"] = prompt
            cb = captured_callback["cb"]
            # Synthesize a minimal "assistant.message" + "session.idle" pair
            from types import SimpleNamespace

            def make_event(t: str, content: str = "") -> Any:
                ev = SimpleNamespace()
                ev.type = SimpleNamespace(value=t)
                ev.data = SimpleNamespace(message=content, content=content)
                return ev

            cb(make_event("assistant.message", "ok"))
            cb(make_event("session.idle"))

        session.send = send
        session.destroy = AsyncMock()

        async def create_session(**kwargs: Any) -> Any:
            captured["create_session_kwargs"] = kwargs
            return session

        client = AsyncMock()
        client.create_session = create_session
        # resume_session is never called when no resume id is set
        provider._client = client
        return provider

    @pytest.mark.asyncio
    async def test_dialog_turn_attaches_provider_config(self) -> None:
        s = ProviderSettings(
            name="copilot",
            type="openai",
            wire_api="completions",
            base_url="http://localhost:11434/v1",
            api_key="sk-dialog",
        )
        captured: dict[str, Any] = {}
        provider = self._build_mocked_provider(captured, s)
        await provider.execute_dialog_turn(
            system_prompt="be helpful",
            user_message="hi",
            history=[],
        )
        kwargs = captured["create_session_kwargs"]
        assert _byok_provider(kwargs) == {
            "type": "openai",
            "wire_api": "completions",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-dialog",
        }
        assert kwargs["model"] == "conductor/custom-model"
        assert kwargs["inference"]["models"] == [{"provider": "conductor", "id": "custom-model"}]

    @pytest.mark.asyncio
    async def test_dialog_turn_no_provider_when_default(self) -> None:
        """Default routing (no structured settings) means no provider
        kwarg to ``create_session`` — preserves out-of-the-box SDK
        behavior."""
        captured: dict[str, Any] = {}
        provider = self._build_mocked_provider(captured, None)
        await provider.execute_dialog_turn(
            system_prompt="be helpful",
            user_message="hi",
            history=[],
        )
        kwargs = captured["create_session_kwargs"]
        assert "providers" not in kwargs.get("inference", {})
        assert "default_provider" not in kwargs.get("inference", {})

    @pytest.mark.asyncio
    async def test_execute_attaches_provider_config(self) -> None:
        """Parallel to ``test_dialog_turn_attaches_provider_config``:
        confirm that the main agent execution path also attaches the
        resolved ``ProviderConfig`` dict. A regression that removes
        the ``_apply_provider_config`` call from ``_execute_sdk_call``
        but keeps it in the dialog path would otherwise silently ship.
        """
        from conductor.config.schema import AgentDef

        s = ProviderSettings(
            name="copilot",
            type="openai",
            wire_api="completions",
            base_url="http://localhost:11434/v1",
            api_key="sk-execute",
        )
        captured: dict[str, Any] = {}
        provider = self._build_mocked_provider(captured, s)

        agent = AgentDef(name="solo", model="custom-model", prompt="hi")
        await provider.execute(agent, context={}, rendered_prompt="hi")

        kwargs = captured["create_session_kwargs"]
        assert _byok_provider(kwargs) == {
            "type": "openai",
            "wire_api": "completions",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-execute",
        }
        assert kwargs["model"] == "conductor/custom-model"
        assert kwargs["inference"]["models"] == [{"provider": "conductor", "id": "custom-model"}]

    @pytest.mark.asyncio
    async def test_resume_attaches_provider_config(self) -> None:
        """Resumed sessions must keep the same custom provider routing."""
        from conductor.config.schema import AgentDef

        s = ProviderSettings(
            name="copilot",
            type="openai",
            wire_api="completions",
            base_url="http://localhost:11434/v1",
            api_key="sk-resume",
        )
        provider = CopilotProvider(provider_settings=s, model="custom-model")
        provider._started = True

        session = AsyncMock()
        session.session_id = "sess-resumed"
        captured_callback: dict[str, Any] = {}

        def on_event(callback: Any) -> None:
            captured_callback["cb"] = callback

        session.on = on_event

        async def send(prompt: str) -> None:
            from types import SimpleNamespace

            def make_event(t: str, content: str = "") -> Any:
                ev = SimpleNamespace()
                ev.type = SimpleNamespace(value=t)
                ev.data = SimpleNamespace(message=content, content=content)
                return ev

            captured_callback["cb"](make_event("assistant.message", "ok"))
            captured_callback["cb"](make_event("session.idle"))

        session.send = send
        session.destroy = AsyncMock()

        client = AsyncMock()
        client.resume_session = AsyncMock(return_value=session)
        client.create_session = AsyncMock()
        provider._client = client
        provider.set_resume_session_ids({"solo": "sess-old"})
        provider.set_resume_session_cwds({"solo": os.getcwd()})

        agent = AgentDef(name="solo", model="custom-model", prompt="hi")
        await provider.execute(agent, context={}, rendered_prompt="hi")

        client.resume_session.assert_called_once()
        kwargs = client.resume_session.call_args.kwargs
        assert _byok_provider(kwargs) == {
            "type": "openai",
            "wire_api": "completions",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-resume",
        }
        # The resumed selection is only found again if its model is registered.
        assert kwargs["inference"]["models"] == [{"provider": "conductor", "id": "custom-model"}]
        client.create_session.assert_not_called()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("agent_model", [None, "meta-llama/Llama-3.1-8B-Instruct"])
    async def test_usage_is_attributed_to_the_endpoint_model_name(
        self, agent_model: str | None
    ) -> None:
        """A BYOK session selects ``conductor/<name>``, but the runtime reports
        ``assistant.usage.model`` as the endpoint name. Inherited and explicitly
        configured agents must both report that name, so ``cost.pricing`` keys match."""
        from types import SimpleNamespace

        from conductor.config.schema import AgentDef
        from conductor.engine.pricing import ModelPricing
        from conductor.engine.usage import UsageTracker

        name = "meta-llama/Llama-3.1-8B-Instruct"
        s = ProviderSettings(name="copilot", base_url="http://localhost:11434/v1", api_key="k")
        provider = CopilotProvider(provider_settings=s, model=name)
        provider._started = True
        handlers: list[Any] = []
        session = AsyncMock()
        session.on = handlers.append

        def event(kind: str, **data: Any) -> Any:
            return SimpleNamespace(type=SimpleNamespace(value=kind), data=SimpleNamespace(**data))

        async def send(prompt: str) -> None:
            for recorded in (
                event("session.start", selected_model=f"conductor/{name}"),
                event("assistant.usage", model=name, input_tokens=1000, output_tokens=500),
                event("assistant.message", content="ok"),
                event("session.idle"),
            ):
                handlers[0](recorded)

        session.send = send
        client = AsyncMock()
        client.create_session = AsyncMock(return_value=session)
        provider._client = client

        agent = AgentDef(name="solo", model=agent_model, prompt="hi")
        output = await provider.execute(agent, context={}, rendered_prompt="hi")

        assert output.model == name
        tracker = UsageTracker(
            pricing_overrides={name: ModelPricing(input_per_mtok=1.0, output_per_mtok=2.0)}
        )
        assert tracker.record("solo", output, elapsed=1.0).cost_usd == pytest.approx(0.002)


class TestDescribeProviderRedaction:
    """``_describe_provider`` must never leak ``SecretStr`` values."""

    def test_secret_values_never_appear_in_output(self) -> None:
        """Regression: a refactor that swaps ``_describe_provider`` for
        ``str(provider)`` or inlines ``provider.api_key.get_secret_value()``
        must fail this test rather than silently leak credentials to
        verbose logs / event sinks."""
        from conductor.cli.run import _describe_provider

        secret_api_key = "sk-DO-NOT-LEAK-12345"
        secret_bearer = "bearer-DO-NOT-LEAK-67890"
        secret_header = "Bearer secret-header-token-abcdef"

        s = ProviderSettings(
            name="copilot",
            type="openai",
            base_url="http://localhost:11434/v1",
            api_key=secret_api_key,
            bearer_token=secret_bearer,
            headers={"Authorization": secret_header, "X-Trace": "1"},
        )
        rendered = _describe_provider(s)

        # Identifying metadata appears, redacted markers appear.
        assert "copilot" in rendered
        assert "type=openai" in rendered
        assert "base_url=http://localhost:11434/v1" in rendered
        assert "api_key=***" in rendered
        assert "bearer_token=***" in rendered

        # The secret values themselves never appear.
        assert secret_api_key not in rendered
        assert secret_bearer not in rendered
        # Header values are never rendered (only keys are listed).
        assert secret_header not in rendered

    def test_model_limits_render_model_ids(self) -> None:
        from conductor.cli.run import _describe_provider

        rendered = _describe_provider(_limited_settings())
        assert "model_limits=['org/large-model', 'small']" in rendered
        assert "sk-limits" not in rendered

    def test_default_routing_renders_bare_name(self) -> None:
        from conductor.cli.run import _describe_provider

        assert _describe_provider(ProviderSettings(name="copilot")) == "copilot"

    def test_external_runtime_is_rendered_with_redacted_token(self) -> None:
        from conductor.cli.run import _describe_provider

        secret = "runtime-secret"
        settings = ProviderSettings(
            name="copilot",
            runtime_url="localhost:3000",
            runtime_token=secret,
        )
        rendered = _describe_provider(settings)

        assert rendered == "copilot runtime_url=localhost:3000 runtime_token=***"
        assert secret not in rendered


class TestProviderOverride:
    """Structured provider settings must be visibly discarded by CLI overrides."""

    def test_external_runtime_override_logs_discard_warning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import importlib
        from types import SimpleNamespace

        run_mod = importlib.import_module("conductor.cli.run")
        runtime = RuntimeConfig(
            provider=ProviderSettings(name="copilot", runtime_url="localhost:3000")
        )
        config = SimpleNamespace(workflow=SimpleNamespace(runtime=runtime))
        messages: list[str] = []
        monkeypatch.setattr(
            run_mod,
            "verbose_log",
            lambda message, style="dim": messages.append(message),
        )

        run_mod._apply_provider_override(config, "copilot")

        assert runtime.provider == ProviderSettings(name="copilot")
        assert any("discards structured runtime.provider settings" in msg for msg in messages)


class TestRegistryForwardsSettings:
    """``ProviderRegistry`` forwards ``ProviderSettings`` only to the matching provider."""

    @pytest.mark.asyncio
    async def test_registry_forwards_settings_to_copilot(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.config.schema import AgentDef, WorkflowConfig, WorkflowDef
        from conductor.providers.registry import ProviderRegistry

        captured: dict[str, Any] = {}

        async def fake_create_provider(**kwargs: Any) -> Any:
            captured.update(kwargs)
            mock = AsyncMock()
            mock.set_resume_session_ids = lambda *_a, **_k: None
            return mock

        monkeypatch.setattr("conductor.providers.registry.create_provider", fake_create_provider)

        runtime = RuntimeConfig.model_validate(
            {
                "provider": {
                    "name": "copilot",
                    "base_url": "http://localhost:11434/v1",
                    "type": "openai",
                }
            }
        )
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="a", runtime=runtime),
            agents=[AgentDef(name="a", prompt="p")],
            output={"r": "x"},
        )

        async with ProviderRegistry(config) as registry:
            await registry.get_provider(config.agents[0])

        assert captured["provider_type"] == "copilot"
        assert captured["provider_settings"] is runtime.provider
        assert captured["provider_settings"].base_url == "http://localhost:11434/v1"

    @pytest.mark.asyncio
    async def test_registry_isolates_copilot_settings_from_claude_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression for the inline guard in ``registry.py``: when the
        workflow default is structured Copilot routing but an agent
        overrides to ``claude``, the registry must pass
        ``provider_settings=None`` to the Claude factory call.
        Otherwise Copilot-shaped routing (``bearer_token`` / ``headers``
        / etc.) would silently bleed into the Claude provider.
        """
        from conductor.config.schema import AgentDef, WorkflowConfig, WorkflowDef
        from conductor.providers.registry import ProviderRegistry

        captured: list[dict[str, Any]] = []

        async def fake_create_provider(**kwargs: Any) -> Any:
            captured.append(dict(kwargs))
            mock = AsyncMock()
            mock.set_resume_session_ids = lambda *_a, **_k: None
            return mock

        monkeypatch.setattr("conductor.providers.registry.create_provider", fake_create_provider)

        runtime = RuntimeConfig.model_validate(
            {
                "provider": {
                    "name": "copilot",
                    "type": "openai",
                    "base_url": "http://localhost:11434/v1",
                    "api_key": "sk-copilot-only",
                }
            }
        )
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="copilot_agent", runtime=runtime),
            agents=[
                AgentDef(name="copilot_agent", prompt="p"),
                AgentDef(name="claude_agent", prompt="p", provider="claude"),
            ],
            output={"r": "x"},
        )

        async with ProviderRegistry(config) as registry:
            await registry.get_provider(config.agents[0])  # copilot
            await registry.get_provider(config.agents[1])  # claude override

        by_type = {call["provider_type"]: call for call in captured}
        assert by_type.keys() == {"copilot", "claude"}

        # Copilot call DOES receive the structured settings.
        assert by_type["copilot"]["provider_settings"] is runtime.provider

        # Claude call MUST NOT receive Copilot-shaped settings.
        assert by_type["claude"]["provider_settings"] is None


class TestResolveRuntimeConnection:
    """Unit-tests for ``CopilotProvider._resolve_runtime_connection`` and
    ``_build_client`` (connecting to an already-running Copilot runtime)."""

    def test_no_settings_no_env_returns_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        provider = _make_provider()
        assert provider._resolve_runtime_connection() is None

    def test_yaml_url_and_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        s = ProviderSettings.model_validate(
            {"name": "copilot", "runtime_url": "localhost:3000", "runtime_token": "sek"}
        )
        provider = _make_provider(provider_settings=s)
        assert provider._resolve_runtime_connection() == ("localhost:3000", "sek")

    def test_env_vars_alone_activate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The namespaced env vars activate the connection with no YAML — the
        zero-config path for external orchestrators."""
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "host:9000")
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_TOKEN", "envtok")
        provider = _make_provider()
        assert provider._resolve_runtime_connection() == ("host:9000", "envtok")

    def test_yaml_url_beats_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "env:1")
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_TOKEN", "envtok")
        s = ProviderSettings(name="copilot", runtime_url="yaml:2")
        provider = _make_provider(provider_settings=s)
        # YAML url wins; token falls back to env since YAML has none.
        assert provider._resolve_runtime_connection() == ("yaml:2", "envtok")

    def test_url_without_token(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "host:1")
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        provider = _make_provider()
        assert provider._resolve_runtime_connection() == ("host:1", None)

    def test_build_client_default_spawns(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No runtime connection → ``CopilotClient`` spawns a nested stdio runtime."""
        import conductor.providers.copilot as copilot_mod

        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        client = object()
        client_factory = MagicMock(return_value=client)
        monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
        provider = _make_provider()
        assert provider._build_client() is client
        client_factory.assert_called_once_with(**_spawned_client_kwargs())

    def test_build_client_connects_to_external_runtime(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """With a runtime connection resolved, the client is an attached TCP
        (external) connection and does not spawn a nested runtime."""
        from copilot.client import TcpRuntimeConnection

        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        s = ProviderSettings.model_validate(
            {"name": "copilot", "runtime_url": "localhost:3000", "runtime_token": "sek"}
        )
        provider = _make_provider(provider_settings=s)
        client = provider._build_client()
        assert client._is_external_server is True
        assert isinstance(client._connection, TcpRuntimeConnection)
        assert (client._connection.host, client._connection.port) == ("localhost", 3000)
        assert client._connection.connection_token == "sek"

    def test_empty_env_url_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty ``COPILOT_PROVIDER_RUNTIME_URL`` (e.g. ``${VAR:-}``) must fail
        loudly rather than silently falling through to a nested spawn."""
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "   ")
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        provider = _make_provider()
        with pytest.raises(ProviderError, match="runtime_url' is empty"):
            provider._resolve_runtime_connection()

    def test_env_token_only_raises(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A token with no URL must raise, mirroring the YAML rule."""
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_TOKEN", "envtok")
        provider = _make_provider()
        with pytest.raises(ProviderError, match="runtime_token' requires 'runtime_url'"):
            provider._resolve_runtime_connection()

    def test_empty_env_token_normalizes_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """An empty token is the legitimate no-auth case → normalize to None."""
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "host:1")
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_TOKEN", "  ")
        provider = _make_provider()
        assert provider._resolve_runtime_connection() == ("host:1", None)

    def test_build_client_allows_runtime_plus_custom_routing(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Runtime transport and per-session model routing are independent."""
        import conductor.providers.copilot as copilot_mod

        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "host:9000")
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        connection = object()
        runtime_connection = MagicMock()
        runtime_connection.for_tcp.return_value = connection
        client = object()
        client_factory = MagicMock(return_value=client)
        monkeypatch.setattr(copilot_mod, "RuntimeConnection", runtime_connection)
        monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
        s = ProviderSettings.model_validate(
            {
                "name": "copilot",
                "type": "openai",
                "base_url": "http://localhost:11434/v1",
                "api_key": "sk-yaml",
            }
        )
        provider = _make_provider(provider_settings=s, model="ollama/llama3")
        assert provider._build_client() is client
        runtime_connection.for_tcp.assert_called_once_with("host", 9000, connection_token=None)
        client_factory.assert_called_once_with(mode="coding-agent", runtime=connection)

        session_kwargs: dict[str, Any] = {}
        provider._apply_provider_config(session_kwargs, "ollama/llama3")
        assert session_kwargs["provider"] == {
            "type": "openai",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-yaml",
        }


class TestGithubTokenAuth:
    """Unit-tests for epic E9 (#284): forwarding a ``github_token`` to the
    Copilot SDK in memory, via ``create_session`` / ``resume_session``'s
    ``github.token`` option (the SDK's ``gitHubToken`` RPC payload), so
    the (nested, spawned) runtime authenticates against Copilot's own model
    routing (Copilot capacity) rather than a BYOK endpoint.

    Session-level plumbing (``execute`` / ``execute_dialog_turn`` /
    resume) is covered end-to-end in ``test_copilot.py::TestGithubTokenSessionAuth``;
    this class covers the ``_build_client`` / ``_apply_github_token`` seams
    directly.
    """

    def test_build_client_never_forwards_github_token_to_constructor(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``github_token`` must NOT be passed to the ``CopilotClient``
        constructor even when spawning a nested runtime: the SDK exports a
        client-level ``github.token`` as the ``COPILOT_SDK_AUTH_TOKEN``
        environment variable on the spawned process, which is not the
        in-memory delivery this provider requires. The constructor must keep
        receiving only the mode and spawned runtime (no ``github`` option)
        regardless."""
        import conductor.providers.copilot as copilot_mod

        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        client = object()
        client_factory = MagicMock(return_value=client)
        monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
        provider = _make_provider(github_token="gh-token-value")
        assert provider._build_client() is client
        client_factory.assert_called_once_with(**_spawned_client_kwargs())

    def test_apply_github_token_adds_to_session_kwargs_when_spawning(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """No runtime connection (nested spawn) + a ``github_token`` → the
        token is added to the session kwargs dict passed to
        ``create_session`` / ``resume_session``."""
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        provider = _make_provider(github_token="gh-token-value")
        session_kwargs: dict[str, Any] = {}
        provider._apply_github_token(session_kwargs)
        assert session_kwargs == {"github_token": "gh-token-value"}

    def test_apply_github_token_noop_when_unset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """No ``github_token`` supplied → the key is never added (BYOK /
        logged-in-CLI paths unchanged)."""
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        provider = _make_provider()
        session_kwargs: dict[str, Any] = {}
        provider._apply_github_token(session_kwargs)
        assert session_kwargs == {}

    def test_byok_custom_routing_still_uses_base_url_regardless_of_github_token(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """BYOK path unchanged (E9 acceptance criteria): a ``base_url``
        ``ProviderSettings`` still routes ``create_session`` via
        ``provider={"base_url": ...}`` even when no ``github_token`` is set."""
        import conductor.providers.copilot as copilot_mod

        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        client = object()
        client_factory = MagicMock(return_value=client)
        monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
        s = ProviderSettings.model_validate(
            {
                "name": "copilot",
                "base_url": "http://localhost:11434/v1",
                "api_key": "sk-yaml",
            }
        )
        provider = _make_provider(provider_settings=s, model="ollama/llama3")
        assert provider._build_client() is client
        client_factory.assert_called_once_with(**_spawned_client_kwargs())

        session_kwargs: dict[str, Any] = {}
        provider._apply_provider_config(session_kwargs, "ollama/llama3")
        assert session_kwargs["provider"] == {
            "type": "openai",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-yaml",
        }
        assert "github_token" not in session_kwargs

    def test_byok_and_github_token_together_use_both_channels(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workflow may combine BYOK custom routing with a forwarded
        ``github_token`` (e.g. an ACA sandbox that also opts into custom
        model routing): ``base_url`` routing keeps flowing through
        ``provider=`` while ``github_token`` is delivered separately through
        the session payload. Neither channel suppresses the other."""
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        s = ProviderSettings.model_validate(
            {
                "name": "copilot",
                "base_url": "http://localhost:11434/v1",
                "api_key": "sk-yaml",
            }
        )
        provider = _make_provider(
            provider_settings=s, model="ollama/llama3", github_token="gh-token-value"
        )

        session_kwargs: dict[str, Any] = {}
        provider._apply_provider_config(session_kwargs, "ollama/llama3")
        provider._apply_github_token(session_kwargs)

        assert session_kwargs["provider"] == {
            "type": "openai",
            "base_url": "http://localhost:11434/v1",
            "api_key": "sk-yaml",
        }
        assert session_kwargs["github_token"] == "gh-token-value"

    def test_apply_github_token_noop_on_external_runtime_connection(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Connecting to an existing runtime (``runtime_url``) authenticates
        via that runtime's own out-of-band connection; a ``github_token`` is
        not added to the session kwargs in that case."""
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "host:9000")
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        provider = _make_provider(github_token="gh-token-value")
        session_kwargs: dict[str, Any] = {}
        provider._apply_github_token(session_kwargs)
        assert session_kwargs == {}

    def test_github_token_has_no_effect_on_external_runtime_client(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Connecting to an existing runtime (``runtime_url``) authenticates
        via that runtime's own connection; a ``github_token`` is not forwarded
        to ``RuntimeConnection.for_tcp`` or the resulting ``CopilotClient``."""
        import conductor.providers.copilot as copilot_mod

        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "host:9000")
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_TOKEN", raising=False)
        connection = object()
        runtime_connection = MagicMock()
        runtime_connection.for_tcp.return_value = connection
        client = object()
        client_factory = MagicMock(return_value=client)
        monkeypatch.setattr(copilot_mod, "RuntimeConnection", runtime_connection)
        monkeypatch.setattr(copilot_mod, "CopilotClient", client_factory)
        provider = _make_provider(github_token="gh-token-value")
        assert provider._build_client() is client
        runtime_connection.for_tcp.assert_called_once_with("host", 9000, connection_token=None)
        client_factory.assert_called_once_with(mode="coding-agent", runtime=connection)

    def test_github_token_stored_without_additional_side_channel(self) -> None:
        """The token is stored on a private attribute only — the provider
        does not thread it through any logging/event/describe path. (Runner
        + host-side redaction of the raw value in transit and in the cache
        key is covered by ``test_aca_runner/test_server.py`` and
        ``conductor.runner.protocol``'s ``SecretStr`` wrapping
        (``RunnerAgentRequest``, epic E8.)"""
        provider = _make_provider(github_token="super-secret-gh-token")
        assert provider._github_token == "super-secret-gh-token"


_LARGE = {
    "max_context_window_tokens": 1_048_576,
    "max_prompt_tokens": 917_504,
    "max_output_tokens": 131_072,
}
_SMALL = {
    "max_context_window_tokens": 64_000,
    "max_prompt_tokens": 48_000,
    "max_output_tokens": 16_000,
}


def _limited_settings() -> ProviderSettings:
    return ProviderSettings.model_validate(
        {
            "name": "copilot",
            "base_url": "http://localhost:8000/v1",
            "api_key": "sk-limits",
            "model_limits": {"org/large-model": _LARGE, "small": _SMALL},
        }
    )


class _RecordingClient:
    """Fake SDK client that records every create/resume call's options."""

    def __init__(self, *, resume_error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self._resume_error = resume_error

    def _session(self) -> Any:
        from types import SimpleNamespace

        handlers: list[Any] = []
        session = AsyncMock()
        session.session_id = "sess-new"
        session.on = handlers.append

        async def send(prompt: str) -> None:
            for kind, content in (("assistant.message", "ok"), ("session.idle", "")):
                handlers[0](
                    SimpleNamespace(
                        type=SimpleNamespace(value=kind),
                        data=SimpleNamespace(message=content, content=content),
                    )
                )

        session.send = send
        session.destroy = AsyncMock()
        return session

    async def create_session(self, **kwargs: Any) -> Any:
        self.calls.append(("create", kwargs))
        return self._session()

    async def resume_session(self, session_id: str, **kwargs: Any) -> Any:
        self.calls.append(("resume", kwargs))
        if self._resume_error is not None:
            raise self._resume_error
        return self._session()


def _limited_provider(
    settings: ProviderSettings | None = None, **client_kwargs: Any
) -> tuple[CopilotProvider, _RecordingClient]:
    provider = CopilotProvider(
        provider_settings=settings or _limited_settings(), model="org/large-model"
    )
    provider._started = True
    client = _RecordingClient(**client_kwargs)
    provider._client = client
    return provider, client


def _model_entry(kwargs: dict[str, Any]) -> dict[str, Any]:
    (entry,) = kwargs["inference"]["models"]
    return entry


class TestModelLimits:
    """``runtime.provider.model_limits`` reaches every session's model entry (#603)."""

    def test_selected_profile_is_attached_as_a_fresh_mapping(self) -> None:
        settings = _limited_settings()
        provider = _make_provider(provider_settings=settings, model="org/large-model")
        first: dict[str, Any] = {}
        second: dict[str, Any] = {}
        provider._apply_provider_config(first, "org/large-model")
        provider._apply_provider_config(second, "org/large-model")
        assert first["byok_model"] == "org/large-model"
        assert first["byok_model_limits"] == _LARGE
        assert first["byok_model_limits"] is not second["byok_model_limits"]
        first["byok_model_limits"]["max_prompt_tokens"] = 1
        assert second["byok_model_limits"] == _LARGE
        assert settings.model_limits is not None
        assert settings.model_limits["org/large-model"].max_prompt_tokens == 917_504

    def test_each_model_gets_its_own_profile(self) -> None:
        provider = _make_provider(provider_settings=_limited_settings(), model="small")
        kwargs: dict[str, Any] = {}
        provider._apply_provider_config(kwargs, "small")
        assert kwargs["byok_model_limits"] == _SMALL

    @pytest.mark.asyncio
    async def test_preflight_and_metadata_do_not_materialize_sdk_fields(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        provider = _make_provider(provider_settings=_limited_settings(), model="small")
        monkeypatch.setattr(
            CopilotModelLimits,
            "to_sdk_fields",
            MagicMock(side_effect=AssertionError("only session attachment needs SDK fields")),
        )

        provider.validate_model(None)
        assert isinstance(provider._selected_model_limits("small"), CopilotModelLimits)
        assert await provider.get_max_prompt_tokens("small") == _SMALL["max_prompt_tokens"]
        assert await provider.get_max_output_tokens("small") == _SMALL["max_output_tokens"]

    @pytest.mark.asyncio
    async def test_source_mapping_mutation_does_not_change_selection_or_metadata(self) -> None:
        settings = _limited_settings()
        provider = _make_provider(provider_settings=settings, model="small")
        assert settings.model_limits is not None
        settings.model_limits.clear()

        provider.validate_model(None)
        kwargs: dict[str, Any] = {}
        provider._apply_provider_config(kwargs, "small")
        assert kwargs["byok_model_limits"] == _SMALL
        assert await provider.get_max_prompt_tokens("small") == _SMALL["max_prompt_tokens"]
        assert await provider.get_max_output_tokens("small") == _SMALL["max_output_tokens"]
        with pytest.raises(ProviderError, match="'unlisted'"):
            provider.validate_model("unlisted")

    @pytest.mark.asyncio
    async def test_shallow_copied_settings_do_not_share_provider_snapshots(self) -> None:
        settings = _limited_settings()
        shallow = settings.model_copy()
        first = _make_provider(provider_settings=settings, model="small")
        assert settings.model_limits is not None
        assert shallow.model_limits is settings.model_limits
        settings.model_limits["small"] = settings.model_limits["org/large-model"]
        second = _make_provider(provider_settings=shallow, model="small")
        settings.model_limits.clear()

        for provider, budgets in ((first, _SMALL), (second, _LARGE)):
            provider.validate_model(None)
            kwargs: dict[str, Any] = {}
            provider._apply_provider_config(kwargs, "small")
            assert kwargs["byok_model_limits"] == budgets
            assert await provider.get_max_prompt_tokens("small") == budgets["max_prompt_tokens"]
            assert await provider.get_max_output_tokens("small") == budgets["max_output_tokens"]

    @pytest.mark.parametrize("mutation", ["empty", "blank-id", "invalid-profile"])
    def test_mutated_model_limits_are_validated_at_construction(self, mutation: str) -> None:
        settings = _limited_settings()
        assert settings.model_limits is not None
        profile = settings.model_limits["small"]
        if mutation == "empty":
            settings.model_limits.clear()
        elif mutation == "blank-id":
            settings.model_limits[" "] = profile
        else:
            settings.model_limits["small"] = profile.model_copy(update={"max_prompt_tokens": True})

        with pytest.raises(ValidationError):
            _make_provider(provider_settings=settings, model="small")

    @pytest.mark.parametrize("model", ["org/large-model-latest", "large-model", "ORG/LARGE-MODEL"])
    def test_only_an_exact_id_selects_a_profile(self, model: str) -> None:
        provider = _make_provider(provider_settings=_limited_settings(), model="small")
        kwargs: dict[str, Any] = {}
        with pytest.raises(ProviderError) as info:
            provider._apply_provider_config(kwargs, model)
        assert not info.value.is_retryable
        assert model in str(info.value)
        assert "runtime.provider.model_limits" in str(info.value)
        assert info.value.suggestion and "org/large-model" in info.value.suggestion
        assert kwargs == {}

    def test_omitted_model_limits_attach_no_budgets(self) -> None:
        s = ProviderSettings(name="copilot", base_url="http://x/v1", api_key="k")
        provider = _make_provider(provider_settings=s, model="m")
        kwargs: dict[str, Any] = {}
        provider._apply_provider_config(kwargs, "m")
        assert "byok_model_limits" not in kwargs
        provider.validate_model("anything")

    def test_validate_model_resolves_none_through_the_default(self) -> None:
        provider = _make_provider(provider_settings=_limited_settings(), model="small")
        provider.validate_model(None)
        provider.validate_model("org/large-model")
        unlisted = _make_provider(provider_settings=_limited_settings(), model="unlisted")
        with pytest.raises(ProviderError, match="'unlisted'"):
            unlisted.validate_model(None)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(("model", "budgets"), [("org/large-model", _LARGE), ("small", _SMALL)])
    async def test_execute_registers_budgets_on_create(
        self, model: str, budgets: dict[str, int]
    ) -> None:
        from conductor.config.schema import AgentDef

        provider, client = _limited_provider()
        await provider.execute(AgentDef(name="solo", model=model, prompt="hi"), {}, "hi")
        ((method, kwargs),) = client.calls
        assert method == "create"
        assert kwargs["model"] == f"conductor/{model}"
        assert _model_entry(kwargs) == {"provider": "conductor", "id": model, **budgets}
        assert not _byok_provider(kwargs).keys() & budgets.keys()

    @pytest.mark.asyncio
    async def test_execute_with_inherited_default_model(self) -> None:
        from conductor.config.schema import AgentDef

        provider, client = _limited_provider()
        await provider.execute(AgentDef(name="solo", prompt="hi"), {}, "hi")
        assert _model_entry(client.calls[0][1]) == {
            "provider": "conductor",
            "id": "org/large-model",
            **_LARGE,
        }

    @pytest.mark.asyncio
    async def test_unlisted_model_is_refused_before_retry_or_runtime_start(self) -> None:
        from conductor.config.schema import AgentDef, RetryPolicy

        provider, client = _limited_provider()
        provider._started = False
        provider._ensure_client_started = AsyncMock()  # type: ignore[method-assign]
        agent = AgentDef(
            name="solo",
            model="unlisted",
            prompt="hi",
            retry=RetryPolicy(max_attempts=3, delay_seconds=0),
        )
        with pytest.raises(ProviderError) as info:
            await provider.execute(agent, {}, "hi")
        assert not info.value.is_retryable
        assert client.calls == []
        assert provider.get_retry_history() == []
        provider._ensure_client_started.assert_not_called()

    @pytest.mark.asyncio
    async def test_resume_reregisters_budgets_and_reselects_the_model(self) -> None:
        from conductor.config.schema import AgentDef

        provider, client = _limited_provider()
        provider.set_resume_session_ids({"solo": "sess-old"})
        provider.set_resume_session_cwds({"solo": os.getcwd()})
        await provider.execute(AgentDef(name="solo", model="small", prompt="hi"), {}, "hi")
        ((method, kwargs),) = client.calls
        assert method == "resume"
        # The resumed session is told the current model, qualified exactly as
        # create_session would be, alongside the re-registered budgets.
        assert kwargs["model"] == "conductor/small"
        assert _model_entry(kwargs) == {"provider": "conductor", "id": "small", **_SMALL}

    @pytest.mark.asyncio
    async def test_failed_resume_creates_with_the_same_profile(self) -> None:
        from conductor.config.schema import AgentDef

        provider, client = _limited_provider(resume_error=RuntimeError("gone"))
        provider.set_resume_session_ids({"solo": "sess-old"})
        provider.set_resume_session_cwds({"solo": os.getcwd()})
        await provider.execute(AgentDef(name="solo", model="small", prompt="hi"), {}, "hi")
        assert [method for method, _ in client.calls] == ["resume", "create"]
        for _, kwargs in client.calls:
            assert _model_entry(kwargs) == {"provider": "conductor", "id": "small", **_SMALL}

    @pytest.mark.asyncio
    async def test_dialog_registers_budgets(self) -> None:
        provider, client = _limited_provider()
        await provider.execute_dialog_turn("system", "hi", [], model="small")
        await provider.execute_dialog_turn("system", "hi", [])
        assert [_model_entry(kwargs) for _, kwargs in client.calls] == [
            {"provider": "conductor", "id": "small", **_SMALL},
            {"provider": "conductor", "id": "org/large-model", **_LARGE},
        ]

    @pytest.mark.asyncio
    async def test_unlisted_dialog_model_is_refused_before_runtime_start(self) -> None:
        provider, client = _limited_provider()
        provider._ensure_client_started = AsyncMock()  # type: ignore[method-assign]
        with pytest.raises(ProviderError) as info:
            await provider.execute_dialog_turn("system", "hi", [], model="unlisted")
        assert not info.value.is_retryable
        assert client.calls == []
        provider._ensure_client_started.assert_not_called()

    @pytest.mark.asyncio
    async def test_concurrent_sessions_do_not_share_profile_mappings(self) -> None:
        import asyncio

        from conductor.config.schema import AgentDef

        provider, client = _limited_provider()
        await asyncio.gather(
            provider.execute(AgentDef(name="a", model="small", prompt="p"), {}, "p"),
            provider.execute(AgentDef(name="b", model="small", prompt="p"), {}, "p"),
        )
        first, second = (_model_entry(kwargs) for _, kwargs in client.calls)
        assert first == second and first is not second


class TestModelLimitsProviderScope:
    """Model budgets never reach a provider other than Copilot."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_type", ["claude", "openai", "claude-agent-sdk"])
    async def test_factory_refuses_profiles_for_other_providers(self, provider_type: str) -> None:
        from conductor.providers.factory import create_provider

        with pytest.raises(ProviderError) as info:
            await create_provider(
                provider_type,  # type: ignore[arg-type]
                validate=False,
                provider_settings=_limited_settings(),
            )
        assert not info.value.is_retryable
        assert "model_limits" in str(info.value)

    @pytest.mark.asyncio
    async def test_registry_does_not_forward_profiles_to_a_claude_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.config.schema import AgentDef, WorkflowConfig, WorkflowDef
        from conductor.providers.registry import ProviderRegistry

        captured: list[dict[str, Any]] = []

        async def fake_create_provider(**kwargs: Any) -> Any:
            captured.append(dict(kwargs))
            mock = AsyncMock()
            mock.set_resume_session_ids = lambda *_a, **_k: None
            return mock

        monkeypatch.setattr("conductor.providers.registry.create_provider", fake_create_provider)
        runtime = RuntimeConfig(provider=_limited_settings())
        config = WorkflowConfig(
            workflow=WorkflowDef(name="test", entry_point="c", runtime=runtime),
            agents=[
                AgentDef(name="c", prompt="p", model="small"),
                AgentDef(name="d", prompt="p", provider="claude", model="claude-x"),
            ],
            output={"r": "x"},
        )
        async with ProviderRegistry(config) as registry:
            await registry.get_provider(config.agents[0])
            await registry.get_provider(config.agents[1])
        by_type = {call["provider_type"]: call for call in captured}
        assert by_type["copilot"]["provider_settings"] is runtime.provider
        assert by_type["claude"]["provider_settings"] is None
