"""Tests for ProviderCapabilities schema + lazy resolver (#241)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from conductor.config.schema import ProviderSettings
from conductor.providers.capabilities import (
    _NOT_YET_IMPLEMENTED_PROVIDERS,
    ProviderCapabilities,
    get_capabilities,
    known_provider_names,
    native_otel_spans_active,
    plugin_flavor_for,
    uses_native_skills,
)


def _stable_capabilities(**overrides: object) -> ProviderCapabilities:
    """Build a fully-stable capability descriptor; tests override specific fields."""
    base: dict[str, object] = {
        "tier": "stable",
        "mcp_tools": True,
        "workflow_tools_passthrough": True,
        "streaming_events": True,
        "agent_reasoning_events": True,
        "reasoning_effort": ("low", "medium", "high", "xhigh"),
        "structured_output": "native",
        "interrupt": True,
        "max_session_seconds": True,
        "checkpoint_resume": True,
        "usage_tracking": True,
        "concurrent_safe": True,
        "skills": True,
        "session_continuity": True,
        "idle_recovery": True,
        "upstream_pin": None,
        "maintainer": None,
    }
    base.update(overrides)
    return ProviderCapabilities(**base)  # type: ignore[arg-type]


class TestSchemaValidation:
    def test_managed_workspace_defaults_false_and_is_explicitly_opted_in(self) -> None:
        # Requirement: ordinary cwd support cannot implicitly enable managed lifecycle.
        assert _stable_capabilities(working_dir=True).managed_local_workspace is False
        assert _stable_capabilities(managed_local_workspace=True).managed_local_workspace is True

    @pytest.mark.parametrize("provider_name", known_provider_names())
    def test_concrete_providers_do_not_claim_unimplemented_managed_support(
        self, provider_name: str
    ) -> None:
        # Requirement: managed_local_workspace is True precisely for confirmed adapters
        # (copilot, claude, openai, claude-agent-sdk) and False for unsupported providers.
        expected = provider_name in {
            "copilot",
            "claude",
            "openai",
            "claude-agent-sdk",
        }
        assert get_capabilities(provider_name).managed_local_workspace is expected

    def test_managed_capability_requires_explicit_execute_context(self) -> None:
        # Requirement: declaring managed support without accepting context fails at import.
        from conductor.providers.base import AgentOutput, AgentProvider

        with pytest.raises(TypeError):

            class MissingContext(AgentProvider):
                CAPABILITIES = _stable_capabilities(managed_local_workspace=True)

                async def execute(self, *args, **kwargs) -> AgentOutput:
                    raise NotImplementedError

                async def validate_connection(self) -> bool:
                    return True

                async def close(self) -> None:
                    return None

    def test_managed_capability_requires_targeted_release(self) -> None:
        # Requirement: an inherited unsupported hook cannot advertise managed support.
        from conductor.execution.types import ManagedWorkspaceContext
        from conductor.providers.base import AgentOutput, AgentProvider

        with pytest.raises(TypeError):

            class MissingRelease(AgentProvider):
                CAPABILITIES = _stable_capabilities(managed_local_workspace=True)

                async def execute(
                    self, *args, managed_workspace: ManagedWorkspaceContext | None = None, **kwargs
                ) -> AgentOutput:
                    raise NotImplementedError

                async def validate_connection(self) -> bool:
                    return True

                async def close(self) -> None:
                    return None

    def test_construct_stable_descriptor(self) -> None:
        caps = _stable_capabilities(working_dir=True)
        assert caps.tier == "stable"
        assert caps.is_experimental is False
        assert caps.declared_limitations() == []

    def test_construct_experimental_descriptor(self) -> None:
        caps = _stable_capabilities(
            tier="experimental",
            mcp_tools=False,
            reasoning_effort=None,
            structured_output="prompt_injection",
            checkpoint_resume=False,
            upstream_pin="claude-agent-sdk>=0.1.0",
            maintainer="@external (best-effort)",
        )
        assert caps.is_experimental is True
        assert caps.upstream_pin == "claude-agent-sdk>=0.1.0"

    def test_descriptor_is_frozen(self) -> None:
        """ProviderCapabilities is immutable to prevent runtime tampering."""
        caps = _stable_capabilities()
        with pytest.raises((TypeError, AttributeError, ValueError)):
            caps.tier = "experimental"  # type: ignore[misc]

    def test_extra_fields_rejected(self) -> None:
        """extra='forbid' catches typos in capability declarations."""
        with pytest.raises(ValueError, match="extra"):
            ProviderCapabilities(
                tier="stable",
                mcp_tools=True,
                workflow_tools_passthrough=True,
                streaming_events=True,
                agent_reasoning_events=True,
                reasoning_effort=("low",),
                structured_output="native",
                interrupt=True,
                max_session_seconds=True,
                checkpoint_resume=True,
                usage_tracking=True,
                concurrent_safe=True,
                unknown_capability=True,  # type: ignore[call-arg]
            )

    def test_invalid_tier_rejected(self) -> None:
        with pytest.raises(ValueError):
            _stable_capabilities(tier="alpha")

    def test_invalid_reasoning_level_rejected(self) -> None:
        with pytest.raises(ValueError):
            _stable_capabilities(reasoning_effort=("ultra",))

    def test_max_reasoning_level_accepted(self) -> None:
        """#299: ``max`` is a valid reasoning-effort capability level."""
        caps = _stable_capabilities(reasoning_effort=("low", "medium", "high", "xhigh", "max"))
        assert caps.reasoning_effort == ("low", "medium", "high", "xhigh", "max")

    def test_reasoning_effort_level_is_single_source_of_truth(self) -> None:
        """#299: ``ReasoningEffortLevel`` must be the same Literal as
        ``ReasoningEffort`` (re-exported, not re-declared) so the two
        vocabularies can never drift out of sync — the failure mode this PR
        was reviewed for."""
        from typing import get_args

        from conductor.providers.capabilities import ReasoningEffortLevel
        from conductor.providers.reasoning import ReasoningEffort

        assert ReasoningEffortLevel is ReasoningEffort
        assert get_args(ReasoningEffortLevel) == get_args(ReasoningEffort)

    def test_empty_reasoning_effort_tuple_rejected(self) -> None:
        """Empty tuple is meaningless — None says 'no support', tuple says 'these levels'.

        Without this validator, an empty tuple silently passed every per-level
        membership check (``"high" not in ()`` always True), making the
        validator fire spurious errors for every workflow.
        """
        with pytest.raises(ValueError, match="meaningless"):
            _stable_capabilities(reasoning_effort=())

    def test_invalid_structured_output_mode_rejected(self) -> None:
        with pytest.raises(ValueError):
            _stable_capabilities(structured_output="json_mode")

    def test_working_dir_defaults_to_false(self) -> None:
        """Requirement: ``working_dir`` capability defaults to False so existing
        descriptors built without the field keep the conservative value."""
        caps = _stable_capabilities()
        assert caps.working_dir is False

    def test_working_dir_field_accepts_bool(self) -> None:
        """Requirement: ``working_dir`` is a declared capability field (frozen schema)."""
        assert _stable_capabilities(working_dir=True).working_dir is True
        assert _stable_capabilities(working_dir=False).working_dir is False


class TestDeclaredLimitations:
    """Auto-generated limitations line for the experimental banner."""

    def test_fully_stable_has_no_limitations(self) -> None:
        assert _stable_capabilities(working_dir=True).declared_limitations() == []

    def test_each_false_flag_produces_a_limitation(self) -> None:
        caps = _stable_capabilities(
            tier="experimental",
            mcp_tools=False,
            workflow_tools_passthrough=False,
            streaming_events=False,
            agent_reasoning_events=False,
            reasoning_effort=None,
            structured_output="none",
            interrupt=False,
            max_session_seconds=False,
            checkpoint_resume=False,
            usage_tracking=False,
            concurrent_safe=False,
            skills=False,
            session_continuity=False,
        )
        lims = caps.declared_limitations()
        # Every "off" capability shows up in the human-readable list.
        assert "no MCP servers" in lims
        assert "no per-agent tools allowlist" in lims
        assert "no streaming events" in lims
        assert "no reasoning events" in lims
        assert "reasoning_effort ignored" in lims
        assert "no structured output" in lims
        assert "no mid-stream interrupt" in lims
        assert "max_session_seconds ignored" in lims
        assert "no checkpoint resume" in lims
        assert "no usage tracking" in lims
        assert "not safe to run in parallel" in lims
        assert "no skills support" in lims
        assert "no session_key continuity" in lims

    def test_prompt_injection_structured_output_listed_as_limitation(self) -> None:
        caps = _stable_capabilities(
            tier="experimental",
            structured_output="prompt_injection",
        )
        assert "structured output via prompt injection" in caps.declared_limitations()


class TestResolver:
    """get_capabilities reads CAPABILITIES from each provider class without instantiating."""

    def test_known_provider_names_listed(self) -> None:
        names = known_provider_names()
        assert "copilot" in names
        assert "claude" in names
        assert "claude-agent-sdk" in names
        assert "apple" in names
        assert "cursor" in names
        assert "antigravity" in names

    @pytest.mark.parametrize(
        ("name", "module", "class_name"),
        [
            ("apple", "conductor.providers.apple", "AppleProvider"),
            ("cursor", "conductor.providers.cursor", "CursorProvider"),
            ("antigravity", "conductor.providers.antigravity", "AntigravityProvider"),
        ],
    )
    def test_public_provider_exports(self, name: str, module: str, class_name: str) -> None:
        import importlib

        import conductor.providers as providers

        assert name in known_provider_names()
        assert class_name in providers.__all__
        assert getattr(providers, class_name) is getattr(
            importlib.import_module(module), class_name
        )

    def test_unknown_provider_raises_keyerror(self) -> None:
        with pytest.raises(KeyError, match="Unknown provider"):
            get_capabilities("nonexistent-provider")

    @pytest.mark.parametrize(
        "provider_name",
        ["copilot", "claude", "claude-agent-sdk", "cursor", "antigravity"],
    )
    def test_every_production_provider_has_capabilities(self, provider_name: str) -> None:
        """Hard requirement: every provider in the registry declares CAPABILITIES.

        If this test fails, a provider is missing its class-level
        ``CAPABILITIES: ProviderCapabilities`` attribute — see #241.
        """
        # Skip when the optional extra is not installed (e.g. CI install-scripts job).
        if provider_name == "claude-agent-sdk":
            pytest.importorskip("claude_agent_sdk")

        caps = get_capabilities(provider_name)
        assert isinstance(caps, ProviderCapabilities)

    def test_claude_declares_incremental_streaming(self) -> None:
        # Requirement: Claude's capability matches its Pydantic AI event stream.
        assert get_capabilities("claude").streaming_events is True

    @pytest.mark.parametrize(
        ("provider_name", "expected"),
        [
            # Requirement: copilot, claude, and claude-agent-sdk honor
            # agent/runtime ``working_dir`` for the SDK session and (by
            # per-server stamping or by subprocess inheritance) its MCP
            # servers; hermes does not (declared False so validate errors out).
            ("copilot", True),
            ("claude", True),
            ("hermes", False),
            ("apple", True),
            ("cursor", True),
            ("antigravity", True),
            ("claude-agent-sdk", True),
        ],
    )
    def test_working_dir_capability_matrix(self, provider_name: str, expected: bool) -> None:
        """Each production provider declares an accurate ``working_dir`` flag."""
        if provider_name == "claude-agent-sdk":
            pytest.importorskip("claude_agent_sdk")
        caps = get_capabilities(provider_name)
        assert caps.working_dir is expected

    def test_working_dir_false_listed_as_limitation(self) -> None:
        """Requirement: the experimental banner surfaces working_dir=False."""
        lims = _stable_capabilities(working_dir=False).declared_limitations()
        assert "working_dir ignored" in lims
        assert (
            "working_dir ignored"
            not in _stable_capabilities(working_dir=True).declared_limitations()
        )

    def test_resolver_does_not_instantiate_provider(self) -> None:
        """The validator runs without API keys, so resolution MUST be class-only.

        Verified by ensuring ``get_capabilities`` does not invoke any
        provider's ``__init__`` — if it did, providers that raise on
        missing credentials (e.g. ClaudeProvider) would break ``validate``.
        """
        from unittest.mock import patch

        with patch(
            "conductor.providers.copilot.CopilotProvider.__init__",
            side_effect=AssertionError("__init__ called by resolver"),
        ):
            caps = get_capabilities("copilot")
            assert isinstance(caps, ProviderCapabilities)


class TestNativeOtelSpansActive:
    @pytest.fixture(autouse=True)
    def _active_telemetry(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Latch an active telemetry run so the active-run gate passes.

        Every case in this class exercises the provider/protocol matrix; the
        inactive-run half of the contract lives in
        ``test_inactive_without_an_active_telemetry_run``.
        """
        monkeypatch.setattr("conductor.telemetry.guards.is_telemetry_active", lambda: True)
        monkeypatch.setattr(
            "conductor.telemetry.guards.current_otlp_endpoint",
            lambda: "http://collector:4318",
        )

    @pytest.mark.parametrize(
        ("provider_name", "telemetry_protocol", "expected"),
        [
            ("openai", None, True),
            ("claude", "grpc", True),
            ("copilot", "grpc", False),
            ("copilot", "http/protobuf", True),
            ("copilot", "http/json", True),
            ("copilot", "HTTP/PROTOBUF", False),
            ("copilot", None, False),
        ],
    )
    def test_active_when_provider_and_protocol_allow_it(
        self,
        monkeypatch: pytest.MonkeyPatch,
        provider_name: str,
        telemetry_protocol: str | None,
        expected: bool,
    ) -> None:
        # Given native capabilities, when the provider/protocol pair is evaluated,
        # then only Copilot HTTP protocols may report its spans as active.
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        native_capabilities = _stable_capabilities(native_otel_spans=True)
        monkeypatch.setattr(
            "conductor.providers.capabilities.get_capabilities",
            lambda _provider_name: native_capabilities,
        )

        assert (
            native_otel_spans_active(
                provider_name,
                None,
                telemetry_protocol=telemetry_protocol,
            )
            is expected
        )

    def test_inactive_when_provider_capability_is_unavailable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given an unknown provider, when native OTEL status is requested,
        # then it fails closed to avoid a duplicate-native marker.
        monkeypatch.setattr(
            "conductor.providers.capabilities.get_capabilities",
            lambda _provider_name: (_ for _ in ()).throw(KeyError("unknown")),
        )

        assert (
            native_otel_spans_active("unknown", None, telemetry_protocol="http/protobuf") is False
        )

    @pytest.mark.parametrize("provider_name", ["hermes", "aca", "apple"])
    def test_inactive_when_provider_has_no_native_otel_capability(self, provider_name: str) -> None:
        # Given a provider without native spans, when its status is requested,
        # then it remains inactive for every OTLP protocol.
        assert (
            native_otel_spans_active(provider_name, None, telemetry_protocol="http/protobuf")
            is False
        )

    def test_copilot_runtime_url_disables_native_spans(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given a configured external runtime, when Copilot's status is evaluated,
        # then it is not marked as natively instrumented.
        native_capabilities = _stable_capabilities(native_otel_spans=True)
        monkeypatch.setattr(
            "conductor.providers.capabilities.get_capabilities",
            lambda _provider_name: native_capabilities,
        )
        settings = ProviderSettings(name="copilot", runtime_url="localhost:9000")

        assert (
            native_otel_spans_active("copilot", settings, telemetry_protocol="http/protobuf")
            is False
        )

    def test_copilot_environment_runtime_url_disables_native_spans(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given the external-runtime environment fallback, when Copilot is evaluated,
        # then it is not marked as natively instrumented.
        native_capabilities = _stable_capabilities(native_otel_spans=True)
        monkeypatch.setattr(
            "conductor.providers.capabilities.get_capabilities",
            lambda _provider_name: native_capabilities,
        )
        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "localhost:9000")

        assert native_otel_spans_active("copilot", None, telemetry_protocol="http/json") is False

    def test_mismatched_settings_are_ignored_for_provider_override(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given structured settings for another provider, when Copilot is evaluated,
        # then those settings cannot affect the per-agent override.
        monkeypatch.delenv("COPILOT_PROVIDER_RUNTIME_URL", raising=False)
        native_capabilities = _stable_capabilities(native_otel_spans=True)
        monkeypatch.setattr(
            "conductor.providers.capabilities.get_capabilities",
            lambda _provider_name: native_capabilities,
        )
        mismatched_settings = ProviderSettings(name="claude").model_copy(
            update={"runtime_url": "localhost:9000"}
        )

        assert (
            native_otel_spans_active(
                "copilot", mismatched_settings, telemetry_protocol="http/protobuf"
            )
            is True
        )

        monkeypatch.setenv("COPILOT_PROVIDER_RUNTIME_URL", "localhost:9000")

        assert (
            native_otel_spans_active(
                "copilot", mismatched_settings, telemetry_protocol="http/protobuf"
            )
            is False
        )

    def test_inactive_without_an_active_telemetry_run(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Given no telemetry initialized for the run, when even a natively
        # capable provider is evaluated, then it reports inactive rather than
        # answering from static capability alone.
        monkeypatch.setattr("conductor.telemetry.guards.is_telemetry_active", lambda: False)
        native_capabilities = _stable_capabilities(native_otel_spans=True)
        monkeypatch.setattr(
            "conductor.providers.capabilities.get_capabilities",
            lambda _provider_name: native_capabilities,
        )

        assert native_otel_spans_active("openai", None, telemetry_protocol="http/protobuf") is False


class TestSubclassEnforcement:
    """`__init_subclass__` enforces CAPABILITIES at import time (#241 type hardening)."""

    def test_subclass_without_capabilities_raises_at_definition(self) -> None:
        """A non-abstract subclass that forgets CAPABILITIES fails at class creation."""
        from conductor.providers.base import AgentProvider

        with pytest.raises(TypeError, match="must declare a class-level CAPABILITIES"):

            class _Broken(AgentProvider):  # type: ignore[misc]
                async def execute(self, *a, **kw):
                    raise NotImplementedError

                async def validate_connection(self) -> bool:
                    return False

                async def close(self) -> None:
                    pass

    def test_subclass_with_wrong_type_raises(self) -> None:
        """CAPABILITIES set to something other than ProviderCapabilities is rejected."""
        from conductor.providers.base import AgentProvider

        with pytest.raises(TypeError, match="must declare a class-level CAPABILITIES"):

            class _WrongType(AgentProvider):  # type: ignore[misc]
                CAPABILITIES = "not a capability descriptor"  # type: ignore[assignment]

                async def execute(self, *a, **kw):
                    raise NotImplementedError

                async def validate_connection(self) -> bool:
                    return False

                async def close(self) -> None:
                    pass

    def test_abstract_subclass_opt_out(self) -> None:
        """Test fakes can opt out of the CAPABILITIES requirement with abstract=True."""
        from conductor.providers.base import AgentProvider

        class _Fake(AgentProvider, abstract=True):
            async def execute(self, *a, **kw):
                raise NotImplementedError

            async def validate_connection(self) -> bool:
                return False

            async def close(self) -> None:
                pass

        # No exception — abstract=True bypasses the check.
        assert _Fake.CAPABILITIES is None


class TestDeclaredSkillsSupport:
    """``skills`` is not an allowed experimental carve-out: a provider gets it
    natively, or via ``AgentExecutor``'s provider-agnostic eager injection.
    ``False`` is only accurate when neither path can work.
    """

    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            ("copilot", True),
            ("claude", True),
            ("claude-agent-sdk", True),
            # Issue #350: hermes previously omitted ``skills``, defaulting to
            # False, so the validator rejected ``skills:`` on it -- while its
            # own execute() docstring described eager injection working.
            ("hermes", True),
            ("apple", True),
            ("cursor", True),
            ("antigravity", True),
            # aca is the one honest False: skill directories are host paths
            # the in-sandbox runner cannot read.
            ("aca", False),
        ],
    )
    def test_declared_skills_support(self, provider: str, expected: bool) -> None:
        assert get_capabilities(provider).skills is expected

    @pytest.mark.parametrize(
        ("provider", "expected"),
        [
            ("copilot", True),
            ("claude-agent-sdk", True),
            ("claude", False),
            ("hermes", False),
            ("apple", False),
            ("cursor", False),
            ("antigravity", False),
        ],
    )
    def test_native_skill_mechanism_resolves_without_instantiating(
        self, provider: str, expected: bool
    ) -> None:
        """``conductor validate`` reads this to decide whether the eager
        injection budget applies, and must not construct a provider to do it."""
        assert uses_native_skills(provider) is expected

    def test_unknown_provider_is_undetermined_not_a_guess(self) -> None:
        """``None`` makes callers skip the mechanism-specific check rather than
        assume a branch."""
        assert uses_native_skills("no-such-provider") is None

    def test_every_implemented_provider_resolves_its_mechanism(self) -> None:
        """A ``None`` here means ``conductor validate`` silently stops applying
        the skill-injection budget to that provider while ``AgentExecutor``
        keeps enforcing it — a validate/run disagreement with no other signal.

        Pinned as a completeness check rather than a name list so a newly added
        provider, or a ``supports_native_skills`` property refactored to read
        ``self``, fails here instead of degrading quietly.
        """
        undetermined = [
            name
            for name in known_provider_names()
            if name not in _NOT_YET_IMPLEMENTED_PROVIDERS and uses_native_skills(name) is None
        ]
        assert not undetermined, (
            f"providers {undetermined} escape static skill-budget checks; "
            "uses_native_skills must resolve without instantiating them"
        )


class TestPluginFlavor:
    """Issue #497: the two-line heart of the flavor fix — which provider
    expects which build — is otherwise unguarded. Swapping the two
    provider constants (``copilot.py``'s and ``claude_agent_sdk.py``'s)
    reintroduces #497 for both providers with the rest of the suite green.
    """

    @pytest.mark.parametrize(
        ("provider_type", "expected"),
        [
            ("copilot", "copilot"),
            ("claude-agent-sdk", "claude"),
        ],
    )
    def test_plugin_capable_providers_declare_their_flavor(
        self, provider_type: str, expected: str
    ) -> None:
        assert plugin_flavor_for(provider_type) == expected

    def test_a_provider_with_no_plugin_support_has_no_flavor(self) -> None:
        assert plugin_flavor_for("hermes") is None

    def test_an_unknown_provider_has_no_flavor(self) -> None:
        assert plugin_flavor_for("no-such-provider") is None

    def test_plugins_true_without_a_flavor_is_rejected(self) -> None:
        with pytest.raises(ValidationError, match="plugin_flavor is required"):
            _stable_capabilities(plugins=True, plugin_flavor=None)

    def test_plugins_false_needs_no_flavor(self) -> None:
        # Must not raise: no plugin surface means no build to prefer.
        _stable_capabilities(plugins=False, plugin_flavor=None)

    def test_every_plugin_capable_provider_declares_a_flavor(self) -> None:
        """Keeps a FUTURE plugin-capable provider honest — the model
        validator alone only catches a missing declaration at construction
        time; this pins that every provider actually reachable through
        ``conductor validate`` agrees with it."""
        unflavored = [
            name
            for name in known_provider_names()
            if name not in _NOT_YET_IMPLEMENTED_PROVIDERS
            and get_capabilities(name).plugins
            and plugin_flavor_for(name) is None
        ]
        assert not unflavored, f"providers {unflavored} declare plugins=True with no plugin_flavor"
