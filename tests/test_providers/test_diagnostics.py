"""Tests for the keyless diagnostics layer behind ``conductor doctor`` (#274).

These tests assert the gather layer never raises, honors the offline
contract (no provider instantiation unless ``check``/``list_models``), and
maps providers/credentials/registries into the report dataclasses correctly.
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from conductor.providers import diagnostics as d

# ---------------------------------------------------------------------------
# Environment section
# ---------------------------------------------------------------------------


class TestGatherEnv:
    """`gather_env` reports version/host and update availability."""

    def test_basic_fields(self) -> None:
        env = d.gather_env()
        assert env.conductor_version
        assert env.python_version
        assert env.platform

    def test_update_check_disabled(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
        env = d.gather_env()
        assert env.update_checked is False
        assert env.update_available is None
        assert env.latest_version is None

    def test_update_available_from_cache(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CONDUCTOR_NO_UPDATE_CHECK", raising=False)
        monkeypatch.setattr(
            "conductor.cli.update.read_cache",
            lambda: {"version": "999.0.0"},
        )
        env = d.gather_env()
        assert env.update_checked is True
        assert env.update_available is True
        assert env.latest_version == "999.0.0"

    def test_update_check_network_failure_is_silent(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("CONDUCTOR_NO_UPDATE_CHECK", raising=False)
        monkeypatch.setattr("conductor.cli.update.read_cache", lambda: None)
        monkeypatch.setattr("conductor.cli.update.fetch_latest_version", lambda: None)
        env = d.gather_env()
        assert env.update_checked is True
        assert env.update_available is None

    def test_cold_cache_fetch_and_up_to_date(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # No cache -> fetch, persist, and report "up to date" for an older remote.
        monkeypatch.delenv("CONDUCTOR_NO_UPDATE_CHECK", raising=False)
        monkeypatch.setattr("conductor.cli.update.read_cache", lambda: None)
        monkeypatch.setattr(
            "conductor.cli.update.fetch_latest_version",
            lambda: ("0.0.1", "v0.0.1", "url"),
        )
        wrote: list[tuple[str, str, str]] = []
        monkeypatch.setattr(
            "conductor.cli.update.write_cache",
            lambda v, t, u: wrote.append((v, t, u)),
        )
        env = d.gather_env()
        assert env.update_checked is True
        assert env.update_available is False  # remote 0.0.1 is older than current
        assert env.latest_version == "0.0.1"
        assert wrote == [("0.0.1", "v0.0.1", "url")]

    def test_cache_write_failure_does_not_discard_fetch(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # A non-writable HOME (common in CI) must NOT collapse a successful
        # fetch into a misleading "offline" result.
        monkeypatch.delenv("CONDUCTOR_NO_UPDATE_CHECK", raising=False)
        monkeypatch.setattr("conductor.cli.update.read_cache", lambda: None)
        monkeypatch.setattr(
            "conductor.cli.update.fetch_latest_version",
            lambda: ("999.0.0", "v999.0.0", "url"),
        )

        def _boom(*_args: Any) -> None:
            raise OSError("read-only HOME")

        monkeypatch.setattr("conductor.cli.update.write_cache", _boom)
        env = d.gather_env()
        assert env.update_checked is True
        assert env.update_available is True  # fetch preserved despite write failure
        assert env.latest_version == "999.0.0"


# ---------------------------------------------------------------------------
# Registries section
# ---------------------------------------------------------------------------


class TestGatherRegistries:
    """`gather_registries` reflects the registries config, never raises."""

    def test_reads_config(self, monkeypatch: pytest.MonkeyPatch) -> None:
        fake = SimpleNamespace(
            default="team",
            registries={
                "team": SimpleNamespace(type="github", source="org/repo"),
                "local": SimpleNamespace(type="path", source="/tmp/wf"),
            },
        )
        monkeypatch.setattr("conductor.registry.config.load_config", lambda: fake)
        result = d.gather_registries()
        assert result.default == "team"
        assert result.error is None
        assert {r.name for r in result.registries} == {"team", "local"}
        team = next(r for r in result.registries if r.name == "team")
        assert team.is_default is True
        assert team.type == "github"
        local = next(r for r in result.registries if r.name == "local")
        assert local.is_default is False

    def test_load_failure_is_surfaced_not_swallowed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        # A corrupt config must be reported via ``error`` — NOT collapsed into
        # an empty result that reads as "no registries configured".
        def _raise() -> Any:
            raise RuntimeError("malformed TOML at line 3")

        monkeypatch.setattr("conductor.registry.config.load_config", _raise)
        result = d.gather_registries()
        assert result.default is None
        assert result.registries == []
        assert result.error == "malformed TOML at line 3"
        assert result.to_dict()["error"] == "malformed TOML at line 3"


# ---------------------------------------------------------------------------
# Provider section — offline
# ---------------------------------------------------------------------------


class TestGatherProviderOffline:
    """Offline provider probes populate static fields and never connect."""

    async def test_installed_and_tier(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        diag = await d.gather_provider("copilot")
        assert diag.installed is True
        assert diag.implemented is True
        assert diag.tier == "stable"
        assert diag.checked is False
        assert diag.connection_ok is None

    async def test_not_installed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.hermes.HERMES_SDK_AVAILABLE", False)
        diag = await d.gather_provider("hermes")
        assert diag.installed is False

    async def test_removed_provider_rejected(self) -> None:
        diag = await d.gather_provider("openai-agents")
        assert diag.implemented is False
        assert diag.installed is False
        assert "removed" in (diag.note or "").lower()

    async def test_credential_presence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test")
        monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
        diag = await d.gather_provider("claude")
        by_name = {c.name: c.present for c in diag.credential_env_vars}
        assert by_name == {"ANTHROPIC_API_KEY": True, "ANTHROPIC_AUTH_TOKEN": False}

    async def test_copilot_runtime_token_presence(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_TOKEN", "runtime-secret")
        diag = await d.gather_provider("copilot")
        by_name = {c.name: c.present for c in diag.credential_env_vars}
        assert by_name["COPILOT_PROVIDER_RUNTIME_TOKEN"] is True

    async def test_copilot_credentials_optional_with_note(self) -> None:
        # copilot authenticates via the GitHub/Copilot CLI login on disk, so
        # its env vars are optional overrides — flagged for a neutral render
        # plus an explanatory note (issue #319).
        diag = await d.gather_provider("copilot")
        assert diag.credentials_optional is True
        assert diag.note is not None
        assert "optional" in diag.note.lower()

    async def test_claude_agent_sdk_credentials_optional_with_note(self) -> None:
        # claude-agent-sdk delegates to the `claude` CLI, which authenticates
        # via `claude login`, so ANTHROPIC_API_KEY is likewise optional.
        diag = await d.gather_provider("claude-agent-sdk")
        assert diag.credentials_optional is True
        assert diag.note is not None
        assert "optional" in diag.note.lower()

    async def test_claude_credentials_required_no_note(self) -> None:
        # The direct Anthropic API has no on-disk login — its key is required.
        diag = await d.gather_provider("claude")
        assert diag.credentials_optional is False
        assert diag.note is None

    async def test_credentials_optional_serialized_in_to_dict(self) -> None:
        diag = await d.gather_provider("copilot")
        assert diag.to_dict()["credentials_optional"] is True

    async def test_required_credentials_optional_false_in_to_dict(self) -> None:
        # Symmetric check: a required provider's dataclass default must also
        # come through the JSON boundary, not just the optional-True case.
        diag = await d.gather_provider("claude")
        assert diag.to_dict()["credentials_optional"] is False

    async def test_unregistered_provider_name_never_raises(self) -> None:
        # Defends the null-object fallback (`_CREDENTIAL_SPECS.get(name,
        # _CredentialSpec())`) for a name present in known_provider_names()
        # but not yet given a _CREDENTIAL_SPECS entry — a realistic
        # future-onboarding mistake this fallback specifically guards
        # against (diagnostics.py never raises).
        diag = await d.gather_provider("not-a-real-provider")
        assert diag.credential_env_vars == []
        assert diag.credentials_optional is False
        assert diag.note is None

    async def test_credential_values_never_stored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-super-secret")
        diag = await d.gather_provider("claude")
        # Only presence booleans are recorded — never the secret value.
        for cred in diag.credential_env_vars:
            assert isinstance(cred.present, bool)
            assert "sk-super-secret" not in repr(cred)

    async def test_offline_never_instantiates(self, monkeypatch: pytest.MonkeyPatch) -> None:
        create = AsyncMock()
        monkeypatch.setattr("conductor.providers.factory.create_provider", create)
        await d.gather_provider("copilot", check=False)
        create.assert_not_called()

    async def test_tier_failure_degrades(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def _raise(_name: str) -> Any:
            raise RuntimeError("capabilities boom")

        monkeypatch.setattr("conductor.providers.diagnostics.get_capabilities", _raise)
        diag = await d.gather_provider("copilot")
        assert diag.tier is None  # degrades, does not raise


# ---------------------------------------------------------------------------
# Provider section — with --check / --models
# ---------------------------------------------------------------------------


def _fake_provider(
    *,
    ok: bool = True,
    validate_error: Exception | None = None,
    models: list[str] | None = None,
    models_error: Exception | None = None,
    capabilities: dict[str, Any] | None = None,
    pricing: dict[str, Any] | Exception | None = None,
) -> Any:
    """Build an AsyncMock provider for check/model probes.

    ``capabilities`` maps model id -> a ``ModelCapabilityInfo``-like object
    (or ``None``) returned by ``get_model_capabilities`` for that id. Ids not
    present in the mapping (or when ``capabilities`` is omitted) resolve to
    ``None``, matching the base-hook default.

    ``pricing`` maps model id -> a ``ModelPricing``-like object (or ``None``)
    returned by ``get_model_pricing`` for that id (issue #386); omitted ids
    resolve to ``None``, matching the base-hook default. Pass an
    ``Exception`` instance to make every call raise it.
    """
    provider = AsyncMock()
    if validate_error is not None:
        provider.validate_connection.side_effect = validate_error
    else:
        provider.validate_connection.return_value = ok
    if models_error is not None:
        provider.list_models.side_effect = models_error
    else:
        provider.list_models.return_value = models
    provider.close.return_value = None
    caps_map = capabilities or {}
    provider.get_model_capabilities.side_effect = lambda model_id: caps_map.get(model_id)
    if isinstance(pricing, Exception):
        provider.get_model_pricing.side_effect = pricing
    else:
        pricing_map = pricing or {}
        provider.get_model_pricing.side_effect = lambda model_id: pricing_map.get(model_id)
    return provider


class TestGatherProviderCheck:
    """`check` / `list_models` probe connections; failures never raise."""

    async def test_connection_ok(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True)
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", check=True)
        assert diag.checked is True
        assert diag.connection_ok is True
        provider.close.assert_awaited_once()

    async def test_not_installed_skips_construction(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", False)
        create = AsyncMock()
        monkeypatch.setattr("conductor.providers.factory.create_provider", create)
        diag = await d.gather_provider("claude", check=True)
        assert diag.checked is True
        assert diag.connection_ok is False
        assert diag.connection_error == "SDK not installed"
        create.assert_not_called()

    async def test_construction_error_captured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(side_effect=RuntimeError("no api key")),
        )
        diag = await d.gather_provider("claude", check=True)
        assert diag.connection_ok is False
        assert diag.connection_error == (
            "Claude provider could not be initialized; check SDK installation and credentials"
        )

    async def test_validate_returns_false(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.claude.ANTHROPIC_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=False)
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("claude", check=True)
        assert diag.connection_ok is False

    async def test_validate_raises_is_caught(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(validate_error=RuntimeError("kaboom"))
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", check=True)
        assert diag.connection_ok is False
        assert "kaboom" in (diag.connection_error or "")
        provider.close.assert_awaited_once()

    async def test_models_implies_check(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-5", "gpt-4"])
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.checked is True
        assert diag.models is not None
        assert [m.id for m in diag.models] == ["gpt-5", "gpt-4"]

    async def test_models_none_is_na(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=None)
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is None

    async def test_models_error_captured(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models_error=RuntimeError("list boom"))
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is None
        assert "list boom" in (diag.models_error or "")

    async def test_model_listing_failure_hint_is_surfaced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.providers.claude_agent_sdk.CLAUDE_AGENT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=None)
        provider.model_listing_error_hint = (
            "Claude CLI model listing timed out during the handshake"
        )
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider", AsyncMock(return_value=provider)
        )
        diag = await d.gather_provider("claude-agent-sdk", list_models=True)
        assert diag.models is None
        assert diag.models_error == "Claude CLI model listing timed out during the handshake"
        assert diag.to_dict()["models_error"] == diag.models_error

    async def test_model_capabilities_populated_per_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Each listed model's capabilities are resolved via get_model_capabilities."""
        from conductor.providers.base import ModelCapabilityInfo

        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(
            ok=True,
            models=["gpt-5", "gpt-4"],
            capabilities={
                "gpt-5": ModelCapabilityInfo(
                    supported_reasoning_efforts=["low", "medium"],
                    default_reasoning_effort="low",
                    max_prompt_tokens=128_000,
                    max_output_tokens=64_000,
                    max_context_window_tokens=192_000,
                ),
                # "gpt-4" intentionally omitted -> None (unknown capabilities).
            },
        )
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        by_id = {m.id: m for m in diag.models}
        assert by_id["gpt-5"].supported_reasoning_efforts == ["low", "medium"]
        assert by_id["gpt-5"].default_reasoning_effort == "low"
        assert by_id["gpt-5"].max_prompt_tokens == 128_000
        assert by_id["gpt-5"].max_output_tokens == 64_000
        assert by_id["gpt-5"].max_context_window_tokens == 192_000
        # Unknown capabilities degrade to id-only, not a dropped entry.
        assert by_id["gpt-4"].supported_reasoning_efforts is None
        assert by_id["gpt-4"].max_prompt_tokens is None

    async def test_model_capabilities_failure_degrades_to_id_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A per-model get_model_capabilities exception must not drop the
        model or fail the whole --models probe."""
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-5", "gpt-4"])
        provider.get_model_capabilities.side_effect = RuntimeError("capabilities boom")
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        assert [m.id for m in diag.models] == ["gpt-5", "gpt-4"]
        assert all(m.supported_reasoning_efforts is None for m in diag.models)

    async def test_mixed_success_and_failure_isolates_the_failing_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure on one model (not first/only) must not discard results
        already built for other models in the same list — regression guard
        for a bug where an unguarded attribute read on a malformed
        capabilities object escaped the per-model try/except and wiped the
        whole batch."""
        from conductor.providers.base import ModelCapabilityInfo

        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-5", "gpt-4", "gpt-3"])

        good_caps = ModelCapabilityInfo(
            supported_reasoning_efforts=["low", "medium"],
            max_prompt_tokens=128_000,
        )

        def _capabilities_for(model_id: str) -> ModelCapabilityInfo | None:
            if model_id == "gpt-4":
                raise RuntimeError("capabilities boom for gpt-4 only")
            return good_caps

        provider.get_model_capabilities.side_effect = _capabilities_for
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        by_id = {m.id: m for m in diag.models}
        # Model before AND after the failing one must retain full data.
        assert by_id["gpt-5"].supported_reasoning_efforts == ["low", "medium"]
        assert by_id["gpt-5"].max_prompt_tokens == 128_000
        assert by_id["gpt-3"].supported_reasoning_efforts == ["low", "medium"]
        assert by_id["gpt-3"].max_prompt_tokens == 128_000
        # The failing model degrades to id-only, isolated from its neighbors.
        assert by_id["gpt-4"].supported_reasoning_efforts is None
        assert by_id["gpt-4"].max_prompt_tokens is None

    async def test_malformed_capabilities_object_degrades_to_id_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A get_model_capabilities call that *succeeds* but returns an
        object missing the expected attributes must degrade that model to
        id-only rather than raising out of the per-model try/except and
        discarding every other model already built in this list."""
        from types import SimpleNamespace

        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-5", "gpt-4"])
        malformed = SimpleNamespace()  # no capability attributes at all

        def _capabilities_for(model_id: str) -> Any:
            if model_id == "gpt-4":
                return malformed
            return None

        provider.get_model_capabilities.side_effect = _capabilities_for
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        assert [m.id for m in diag.models] == ["gpt-5", "gpt-4"]
        by_id = {m.id: m for m in diag.models}
        assert by_id["gpt-4"].supported_reasoning_efforts is None

    async def test_to_dict_with_unexpected_key_degrades_to_id_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``to_dict()`` returning a key ``ModelDiagnostic`` doesn't accept
        must degrade only that model — regression guard for a bug where
        ``ModelDiagnostic(...)`` construction moved outside the per-model
        try/except, so the resulting ``TypeError`` escaped the loop and
        discarded every already-built entry for the whole provider."""
        from types import SimpleNamespace

        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-5", "gpt-4", "gpt-3"])
        good_caps = SimpleNamespace(
            to_dict=lambda: {"supported_reasoning_efforts": ["low", "medium"]}
        )
        bad_caps = SimpleNamespace(
            to_dict=lambda: {
                "supported_reasoning_efforts": ["low"],
                "bogus_extra_key": 1,
            }
        )

        def _capabilities_for(model_id: str) -> Any:
            if model_id == "gpt-4":
                return bad_caps
            return good_caps

        provider.get_model_capabilities.side_effect = _capabilities_for
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models_error is None
        assert diag.models is not None
        by_id = {m.id: m for m in diag.models}
        assert set(by_id) == {"gpt-5", "gpt-4", "gpt-3"}
        assert by_id["gpt-5"].supported_reasoning_efforts == ["low", "medium"]
        assert by_id["gpt-3"].supported_reasoning_efforts == ["low", "medium"]
        # The offending model degrades to id-only rather than the loop
        # raising and discarding gpt-5/gpt-3.
        assert by_id["gpt-4"].supported_reasoning_efforts is None

    async def test_to_dict_colliding_with_pricing_key_degrades_to_id_only(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A ``to_dict()`` returning a key that collides with one of the
        explicitly-passed pricing kwargs (``input_per_mtok``) must degrade
        that model rather than raising
        ``TypeError: got multiple values for keyword argument``."""
        from types import SimpleNamespace

        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-4o"])
        colliding_caps = SimpleNamespace(to_dict=lambda: {"input_per_mtok": 1.0})
        provider.get_model_capabilities.side_effect = lambda model_id: colliding_caps
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models_error is None
        assert diag.models is not None
        model = diag.models[0]
        assert model.id == "gpt-4o"
        assert model.supported_reasoning_efforts is None
        # Pricing still resolves via the table for the degraded row.
        assert model.pricing_source == "table"
        assert model.input_per_mtok == 2.50


class TestGatherProviderAuthDiagnostic:
    """``diag.auth_diagnostic`` is read duck-typed off the provider, exactly
    like ``connection_error_hint`` (TICKET-20260816-0002, Finding 3) — a
    provider without the attribute, or one whose value is not a ``dict``
    (including an ``AsyncMock`` auto-vivified child, which is truthy but not
    a ``dict``), must never populate it."""

    async def test_plain_mock_without_explicit_attribute_does_not_populate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True)
        # A bare AsyncMock() auto-vivifies `provider.auth_status_diagnostic`
        # as a truthy child mock if merely accessed — this pins that the
        # isinstance(..., dict) guard rejects it rather than being fooled.
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", check=True)
        assert diag.auth_diagnostic is None

    async def test_dict_valued_attribute_is_surfaced(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.claude_agent_sdk.CLAUDE_AGENT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True)
        provider.auth_status_diagnostic = {
            "conductor_inferred": {
                "requested_mode": "subscription",
                "inferred_mode": "subscription",
            },
            "sdk_observed": {"authMethod": "claude.ai", "subscriptionType": "max"},
        }
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("claude-agent-sdk", check=True)
        assert diag.auth_diagnostic == {
            "conductor_inferred": {
                "requested_mode": "subscription",
                "inferred_mode": "subscription",
            },
            "sdk_observed": {"authMethod": "claude.ai", "subscriptionType": "max"},
            "scope": d.AUTH_DIAGNOSTIC_SCOPE,
        }

    async def test_scope_states_default_configuration_and_survives_json(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """``gather_provider`` never sees a workflow, so the diagnostic says so —
        in ``--json`` output too, not only in the rendered table."""
        monkeypatch.setattr("conductor.providers.claude_agent_sdk.CLAUDE_AGENT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True)
        provider.auth_status_diagnostic = {"conductor_inferred": {}, "sdk_observed": {}}
        create = AsyncMock(return_value=provider)
        monkeypatch.setattr("conductor.providers.factory.create_provider", create)
        diag = await d.gather_provider("claude-agent-sdk", check=True)
        assert create.call_args.kwargs.keys() == {"validate"}
        assert diag.to_dict()["auth_diagnostic"]["scope"] == (
            "default provider configuration; a workflow's runtime.provider.auth_mode "
            "is not inspected"
        )

    async def test_populated_even_when_connection_ok_is_true(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Unlike ``connection_error_hint``, ``auth_diagnostic`` is not
        gated on failure — a ready subscription session and a ready
        API-key session must both be distinguishable."""
        monkeypatch.setattr("conductor.providers.claude_agent_sdk.CLAUDE_AGENT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True)
        provider.auth_status_diagnostic = {
            "conductor_inferred": {"requested_mode": "api_key", "inferred_mode": "api_key"},
            "sdk_observed": {"authMethod": "claude.ai", "apiKeySource": "env"},
        }
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("claude-agent-sdk", check=True)
        assert diag.connection_ok is True
        assert diag.auth_diagnostic is not None
        assert diag.auth_diagnostic["sdk_observed"]["apiKeySource"] == "env"


class TestModelPricingDiagnostics:
    """Tests for per-model pricing resolution in ``--models`` (issue #386)."""

    async def test_provider_hook_wins_over_table(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The provider hook beats DEFAULT_PRICING, proven with a model id
        that is also in the static table at a different rate."""
        from conductor.engine.pricing import ModelPricing

        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        # "gpt-4o" is in DEFAULT_PRICING at 2.50 / 10.00 — the hook must win.
        provider = _fake_provider(
            ok=True,
            models=["gpt-4o"],
            pricing={"gpt-4o": ModelPricing(input_per_mtok=99.0, output_per_mtok=199.0)},
        )
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        model = diag.models[0]
        assert model.pricing_source == "provider"
        assert model.input_per_mtok == 99.0
        assert model.output_per_mtok == 199.0

    async def test_falls_back_to_table_when_hook_returns_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-4o"])  # hook returns None
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        model = diag.models[0]
        assert model.pricing_source == "table"
        assert model.input_per_mtok == 2.50
        assert model.output_per_mtok == 10.00

    async def test_unknown_model_reports_none_source(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["totally-unknown-model-xyz"])
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        model = diag.models[0]
        assert model.pricing_source == "none"
        assert model.input_per_mtok is None
        assert model.output_per_mtok is None

    async def test_hook_failure_degrades_only_that_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A raising get_model_pricing must not fail the whole --models
        probe — the never-raise contract. It also must not skip the
        DEFAULT_PRICING fallback: gpt-4o is in the static table, so a
        raising hook still resolves it via the table (matching what an
        actual workflow run would price it at); only a model with no
        table entry genuinely fails to resolve."""
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(
            ok=True,
            models=["unpublished-model-xyz", "gpt-4o"],
            pricing=RuntimeError("pricing boom"),
        )
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        by_id = {m.id: m for m in diag.models}
        # "unpublished-model-xyz" has no static price anywhere, so it genuinely
        # fails to resolve — pricing_source stays None (distinct from "none").
        assert by_id["unpublished-model-xyz"].pricing_source is None
        assert by_id["unpublished-model-xyz"].input_per_mtok is None
        # "gpt-4o" IS in DEFAULT_PRICING, so the raising hook must still
        # fall through to the table rather than reporting unresolvable.
        assert by_id["gpt-4o"].pricing_source == "table"
        assert by_id["gpt-4o"].input_per_mtok == 2.50
        assert by_id["gpt-4o"].output_per_mtok == 10.00

    async def test_hook_failure_isolated_to_one_model(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A failure resolving pricing for one model must not affect the
        pricing already resolved for its neighbors in the same list. A
        raising hook falls through to DEFAULT_PRICING when the model has an
        entry there (gpt-4o), matching engine/workflow.py's handling of the
        identical exception; only a model absent from the table (here
        "totally-unknown-model-xyz") reaches the genuine failure state."""
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(
            ok=True,
            models=["gpt-4.1", "gpt-4o", "gpt-4", "totally-unknown-model-xyz"],
        )

        def _pricing_for(model_id: str) -> Any:
            if model_id in ("gpt-4o", "totally-unknown-model-xyz"):
                raise RuntimeError(f"pricing boom for {model_id} only")
            return None  # falls through to the static table for the others

        provider.get_model_pricing.side_effect = _pricing_for
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        by_id = {m.id: m for m in diag.models}
        assert by_id["gpt-4.1"].pricing_source == "table"
        assert by_id["gpt-4"].pricing_source == "table"
        # Raising hook still falls through to the table for a known model.
        assert by_id["gpt-4o"].pricing_source == "table"
        assert by_id["gpt-4o"].input_per_mtok == 2.50
        assert by_id["gpt-4o"].output_per_mtok == 10.00
        # No table entry either -> genuine failure, distinct from "none".
        assert by_id["totally-unknown-model-xyz"].pricing_source is None
        assert by_id["totally-unknown-model-xyz"].input_per_mtok is None

    async def test_to_dict_carries_pricing_keys(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("conductor.providers.copilot.COPILOT_SDK_AVAILABLE", True)
        provider = _fake_provider(ok=True, models=["gpt-4o"])
        monkeypatch.setattr(
            "conductor.providers.factory.create_provider",
            AsyncMock(return_value=provider),
        )
        diag = await d.gather_provider("copilot", list_models=True)
        assert diag.models is not None
        model_dict = diag.models[0].to_dict()
        assert model_dict["input_per_mtok"] == 2.50
        assert model_dict["output_per_mtok"] == 10.00
        assert model_dict["pricing_source"] == "table"


# ---------------------------------------------------------------------------
# Top-level gather
# ---------------------------------------------------------------------------


class TestGather:
    """`gather` orchestrates section selection and provider scoping."""

    async def test_all_sections(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
        report = await d.gather()
        assert report.env is not None
        assert report.providers is not None
        assert report.registries is not None
        names = {p.name for p in report.providers}
        assert {"copilot", "claude", "openai"} <= names

    async def test_single_section(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
        report = await d.gather(sections=("registries",))
        assert report.env is None
        assert report.providers is None
        assert report.registries is not None

    async def test_provider_scoping(self) -> None:
        report = await d.gather(sections=("providers",), provider="claude")
        assert report.providers is not None
        assert [p.name for p in report.providers] == ["claude"]

    async def test_report_to_dict_omits_missing_sections(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
        report = await d.gather(sections=("env",))
        as_dict = report.to_dict()
        assert set(as_dict) == {"env"}


@pytest.mark.claude_auth_readiness_mocked
class TestClaudeAgentSdkDoctorNeedsCli:
    """Doctor builds the real provider; an installed SDK with no ``claude``
    binary is not "connected", even with ``ANTHROPIC_API_KEY`` set."""

    async def test_api_key_without_cli_is_not_connected(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        pytest.importorskip("claude_agent_sdk", reason="claude-agent-sdk extra not installed")
        spawn = AsyncMock()
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-fake")
        monkeypatch.setattr("conductor.providers.claude_agent_sdk._find_claude_cli", lambda: None)
        monkeypatch.setattr("asyncio.create_subprocess_exec", spawn)

        diag = await d.gather_provider("claude-agent-sdk", check=True)

        assert diag.installed is True
        assert diag.connection_ok is False
        assert "Claude CLI not found" in (diag.connection_error or "")
        spawn.assert_not_called()
