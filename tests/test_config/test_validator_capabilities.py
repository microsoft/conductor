"""Cross-check matrix for provider capability validation (#241)."""

from __future__ import annotations

from typing import Any

import pytest

from conductor.config.schema import (
    AgentDef,
    ForEachDef,
    HumanGateStepDef,
    MCPServerDef,
    OutputField,
    ParallelGroup,
    ReasoningConfig,
    RuntimeConfig,
    ScriptStepDef,
    SetStepDef,
    StepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.config.validator import validate_workflow_config
from conductor.exceptions import ConfigurationError
from conductor.providers.capabilities import ProviderCapabilities


def _caps(**overrides: object) -> ProviderCapabilities:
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
        "max_temperature": 1.0,
    }
    base.update(overrides)
    return ProviderCapabilities(**base)  # type: ignore[arg-type]


def _build_workflow(
    *,
    agents: list[StepDef],
    parallel: list[ParallelGroup] | None = None,
    for_each: list[ForEachDef] | None = None,
    mcp_servers: dict[str, MCPServerDef] | None = None,
    tools: list[str] | None = None,
    skills: list[str] | None = None,
    temperature: float | None = None,
    provider: str = "copilot",
) -> WorkflowConfig:
    runtime_kwargs: dict[str, Any] = {"provider": provider}
    if mcp_servers is not None:
        runtime_kwargs["mcp_servers"] = mcp_servers
    if skills is not None:
        runtime_kwargs["skills"] = skills
    if temperature is not None:
        runtime_kwargs["temperature"] = temperature
    workflow_kwargs: dict[str, Any] = {}
    if tools is not None:
        workflow_kwargs["tools"] = tools
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="test",
            entry_point=agents[0].name,
            runtime=RuntimeConfig(**runtime_kwargs),
        ),
        agents=agents,
        parallel=parallel or [],
        for_each=for_each or [],
        **workflow_kwargs,
    )


def _for_each_workflow(
    *,
    inline: StepDef,
    tools: list[str] | None = None,
    mcp_servers: dict[str, MCPServerDef] | None = None,
    skills: list[str] | None = None,
) -> WorkflowConfig:
    """Build a workflow whose only for_each group carries ``inline``.

    The entry agent opts out of tools (``tools: []``) and no workflow-wide
    defaults are set, so — unless a test says otherwise — only the inline agent
    can trip a per-agent capability check, isolating the assertion to the
    for_each path (#270).
    """
    return _build_workflow(
        agents=[AgentDef(name="entry", prompt="hi", tools=[])],
        tools=tools,
        mcp_servers=mcp_servers,
        skills=skills,
        for_each=[
            ForEachDef(
                name="loop",
                type="for_each",
                source="entry.output.items",
                **{"as": "item"},
                agent=inline,
            )
        ],
    )


@pytest.fixture
def patch_caps(monkeypatch: pytest.MonkeyPatch):
    """Replace ``get_capabilities`` with a controllable mapping.

    Returns a setter that takes a ``{name: ProviderCapabilities}`` dict.
    Tests use this to declare what each provider name resolves to without
    touching the real provider modules.
    """

    def _setter(mapping: dict[str, ProviderCapabilities]) -> None:
        def fake(name: str) -> ProviderCapabilities:
            if name not in mapping:
                raise KeyError(name)
            return mapping[name]

        monkeypatch.setattr(
            "conductor.config.validator.get_capabilities",
            fake,
        )

    return _setter


class TestMcpToolsCrossCheck:
    def test_workflow_mcp_servers_against_unsupported_provider_errors(
        self, patch_caps: Any
    ) -> None:
        patch_caps({"copilot": _caps(mcp_tools=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="does not support MCP servers"):
            validate_workflow_config(config)

    def test_workflow_mcp_servers_with_supported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(mcp_tools=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        validate_workflow_config(config)  # no raise

    def test_per_agent_provider_override_against_mcp_errors(self, patch_caps: Any) -> None:
        patch_caps(
            {
                "copilot": _caps(mcp_tools=True),
                "claude": _caps(mcp_tools=False),
            }
        )
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", provider="claude")],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="claude.*MCP servers"):
            validate_workflow_config(config)


class TestOpenAIProviderCrossCheck:
    """Requirement: ``runtime.provider: openai`` and per-agent ``provider: openai``
    workflows pass ``conductor validate`` for features the provider supports.
    """

    def test_runtime_provider_openai_validates(self, patch_caps: Any) -> None:
        """Requirement: a workflow with ``runtime.provider: openai`` validates cleanly."""
        from conductor.providers.openai import OpenAIProvider

        patch_caps({"openai": OpenAIProvider.CAPABILITIES})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="openai"),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        validate_workflow_config(config)  # no raise

    def test_per_agent_provider_openai_validates(self, patch_caps: Any) -> None:
        """Requirement: a per-agent ``provider: openai`` override validates cleanly."""
        from conductor.providers.openai import OpenAIProvider

        patch_caps({"copilot": _caps(), "openai": OpenAIProvider.CAPABILITIES})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", provider="openai")],
        )
        validate_workflow_config(config)  # no raise

    def test_max_effort_rejected_against_real_openai_capabilities(self, patch_caps: Any) -> None:
        """Requirement: ``reasoning.effort: max`` on ``openai`` is rejected statically
        via the real capability descriptor (which excludes ``max``).
        """
        from conductor.providers.openai import OpenAIProvider

        patch_caps({"openai": OpenAIProvider.CAPABILITIES})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    provider="openai",
                    reasoning=ReasoningConfig(effort="max"),
                ),
            ],
        )
        with pytest.raises(ConfigurationError, match="supports only.*low.*medium.*high"):
            validate_workflow_config(config)

    def test_non_empty_tools_allowlist_passes(self, patch_caps: Any) -> None:
        """Requirement: openai honors per-agent tool allowlists, so
        ``tools: [...]`` validates."""
        from conductor.providers.openai import OpenAIProvider

        patch_caps({"openai": OpenAIProvider.CAPABILITIES})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", provider="openai", tools=["search"])],
            tools=["search"],
        )
        validate_workflow_config(config)  # no raise

    def test_mcp_servers_with_openai_passes(self, patch_caps: Any) -> None:
        """Requirement: ``runtime.mcp_servers`` with default provider ``openai``
        validates."""
        from conductor.providers.openai import OpenAIProvider

        patch_caps({"openai": OpenAIProvider.CAPABILITIES})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(
                    provider="openai",
                    mcp_servers={"docs": MCPServerDef(command="docs-server")},
                ),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        validate_workflow_config(config)  # no raise

    def test_skills_with_openai_passes(self, patch_caps: Any) -> None:
        """Requirement: declared skills with provider ``openai`` validate
        (openai supports skills)."""
        from conductor.providers.openai import OpenAIProvider

        patch_caps({"openai": OpenAIProvider.CAPABILITIES})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="openai"),
            ),
            agents=[AgentDef(name="a", prompt="hi", skills=["conductor"])],
        )
        validate_workflow_config(config)  # no raise


class TestTemperatureCrossCheck:
    def test_temperature_above_one_with_openai_default_passes(self, patch_caps: Any) -> None:
        patch_caps({"openai": _caps(max_temperature=2.0)})
        config = _build_workflow(
            temperature=1.5,
            agents=[AgentDef(name="a", prompt="hi", provider="openai")],
        )
        validate_workflow_config(config)  # no raise

    def test_temperature_above_one_with_copilot_default_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps()})
        config = _build_workflow(
            temperature=1.5,
            agents=[AgentDef(name="a", prompt="hi")],
        )
        with pytest.raises(ConfigurationError, match="temperature.*1.5.*copilot"):
            validate_workflow_config(config)

    def test_temperature_above_one_agent_override_to_openai_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(), "openai": _caps(max_temperature=2.0)})
        config = _build_workflow(
            temperature=1.5,
            agents=[
                AgentDef(name="a", prompt="hi", provider="openai"),
                AgentDef(name="b", prompt="hi", provider="openai"),
            ],
        )
        validate_workflow_config(config)  # no raise

    def test_temperature_above_one_mixed_providers_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(), "openai": _caps(max_temperature=2.0)})
        config = _build_workflow(
            temperature=1.5,
            agents=[
                AgentDef(name="a", prompt="hi", provider="openai"),
                AgentDef(name="b", prompt="hi", provider="copilot"),
            ],
        )
        with pytest.raises(ConfigurationError, match="temperature.*1.5.*copilot"):
            validate_workflow_config(config)

    def test_temperature_above_one_for_each_inline_copilot_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps()})
        config = _build_workflow(
            temperature=1.5,
            agents=[AgentDef(name="entry", prompt="hi", output={"items": {"type": "array"}})],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=AgentDef(name="inline", prompt="{{ item }}"),
                )
            ],
        )
        with pytest.raises(ConfigurationError, match="temperature.*1.5.*copilot"):
            validate_workflow_config(config)

    def test_temperature_above_one_with_claude_per_agent_override_errors(
        self, patch_caps: Any
    ) -> None:
        """Requirement: workflow default=openai + temperature=1.5 with a per-agent
        provider='claude' override fails validation, naming temperature and claude."""
        patch_caps({"openai": _caps(max_temperature=2.0), "claude": _caps()})
        config = _build_workflow(
            provider="openai",
            temperature=1.5,
            agents=[
                AgentDef(name="a", prompt="hi", provider="claude"),
                AgentDef(name="b", prompt="hi", provider="openai"),
            ],
        )
        with pytest.raises(ConfigurationError, match="temperature.*1.5.*claude"):
            validate_workflow_config(config)

    def test_temperature_above_one_with_for_each_inline_claude_override_errors(
        self, patch_caps: Any
    ) -> None:
        """Requirement: workflow default=openai + temperature=1.5 with a for_each
        inline provider='claude' override fails validation, naming temperature and claude."""
        patch_caps({"openai": _caps(max_temperature=2.0), "claude": _caps()})
        config = _build_workflow(
            provider="openai",
            temperature=1.5,
            agents=[AgentDef(name="entry", prompt="hi", output={"items": {"type": "array"}})],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=AgentDef(name="inline", prompt="{{ item }}", provider="claude"),
                )
            ],
        )
        with pytest.raises(ConfigurationError, match="temperature.*1.5.*claude"):
            validate_workflow_config(config)

    def test_temperature_at_one_allowed_for_all_providers(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps()})
        config = _build_workflow(
            temperature=1.0,
            agents=[AgentDef(name="a", prompt="hi")],
        )
        validate_workflow_config(config)  # no raise


class TestToolsAllowlistCrossCheck:
    def test_empty_tools_list_against_no_passthrough_does_not_error(self, patch_caps: Any) -> None:
        """``tools: []`` is a 'no tools' request; a provider with nothing to
        forward regardless of the list (``mcp_tools=False``) can honor that."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=[])],
        )
        validate_workflow_config(config)  # no raise

    def test_empty_tools_list_against_no_passthrough_with_mcp_tools_errors(
        self, patch_caps: Any
    ) -> None:
        """``tools: []`` cannot be honored by a provider that forwards the full
        configured MCP server set unconditionally (``mcp_tools=True`` +
        ``workflow_tools_passthrough=False``, e.g. ``aca``) — every tool stays
        attached regardless of the empty allowlist."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=[])],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="there is no way to disable tools"):
            validate_workflow_config(config)

    def test_empty_tools_list_with_mcp_tools_but_no_servers_is_allowed(
        self, patch_caps: Any
    ) -> None:
        """With no ``mcp_servers`` declared there is nothing to forward, so
        ``tools: []`` genuinely disables every tool and must stay valid even
        against an ``mcp_tools=True`` provider."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=[])],
        )
        validate_workflow_config(config)  # no raise

    def test_non_empty_tools_list_against_no_passthrough_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=["search"])],
        )
        with pytest.raises(ConfigurationError, match="does not honor per-agent tool allowlists"):
            validate_workflow_config(config)

    def test_omitted_tools_against_no_passthrough_does_not_error(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False)})
        config = _build_workflow(agents=[AgentDef(name="a", prompt="hi")])
        validate_workflow_config(config)  # no raise

    def test_omitted_tools_inherits_workflow_tools_against_no_passthrough_errors(
        self, patch_caps: Any
    ) -> None:
        """Omitted ``tools:`` + non-empty workflow ``tools:`` + no passthrough.

        An omitted per-agent ``tools:`` inherits the workflow-level list at
        runtime; a non-passthrough provider would then refuse it at execute
        time with a confusing "declares tools=[...]" error even though the
        agent declared none. Catch it at validate time instead.
        """
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            tools=["search", "read_file"],
        )
        with pytest.raises(ConfigurationError, match="omits 'tools:' and would inherit"):
            validate_workflow_config(config)

    def test_explicit_empty_tools_with_workflow_tools_no_passthrough_passes(
        self, patch_caps: Any
    ) -> None:
        """Explicit ``tools: []`` opts out of inheritance, so it stays valid —
        for a provider with nothing to forward regardless of the list."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=[])],
            tools=["search"],
        )
        validate_workflow_config(config)  # no raise

    def test_omitted_tools_inherits_workflow_tools_with_passthrough_passes(
        self, patch_caps: Any
    ) -> None:
        """A passthrough provider honors the inherited list, so no error."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            tools=["search"],
        )
        validate_workflow_config(config)  # no raise


class TestForEachInlineToolsCrossCheck:
    """The tools cross-check must also cover a for_each group's INLINE agent.

    A ``for_each`` group carries an inline ``AgentDef`` that is NOT in
    ``config.agents`` but runs at runtime with ``workflow_tools=config.tools``,
    exactly like a top-level agent. Without an explicit pass it would slip past
    ``validate`` and fail mid-iteration with the same confusing error.
    """

    def _for_each_config(
        self,
        *,
        inline: StepDef,
        tools: list[str] | None = None,
    ) -> WorkflowConfig:
        # The entry agent opts out with ``tools: []`` so only the inline agent
        # can trip the check — isolating the assertion to the for_each path.
        return _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi", tools=[])],
            tools=tools,
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                )
            ],
        )

    def _for_each_mcp_config(
        self,
        *,
        inline: StepDef,
        mcp_servers: dict[str, MCPServerDef] | None = None,
    ) -> WorkflowConfig:
        # The entry agent OMITS ``tools:`` (and there is no workflow-level
        # ``tools:``), so it cannot trip the check itself — isolating the
        # assertion to the inline agent.
        return _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            mcp_servers=mcp_servers,
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                )
            ],
        )

    def test_inline_empty_tools_with_mcp_servers_errors(self, patch_caps: Any) -> None:
        """Mirror of the top-level case: ``tools: []`` cannot be honored when
        the provider attaches every declared MCP server regardless."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=True)})
        config = self._for_each_mcp_config(
            inline=AgentDef(name="inner", prompt="{{ item }}", tools=[]),
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="there is no way to disable tools"):
            validate_workflow_config(config)

    def test_inline_empty_tools_without_mcp_servers_passes(self, patch_caps: Any) -> None:
        """Mirror of the top-level case: nothing to forward -> ``tools: []``
        genuinely disables everything and stays valid."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=True)})
        config = self._for_each_mcp_config(
            inline=AgentDef(name="inner", prompt="{{ item }}", tools=[]),
        )
        validate_workflow_config(config)  # no raise

    def test_inline_omitted_tools_inherits_workflow_tools_errors(self, patch_caps: Any) -> None:
        """Inline agent omits ``tools:`` + non-empty workflow ``tools:`` -> error."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=False)})
        config = self._for_each_config(
            inline=AgentDef(name="inner", prompt="{{ item }}"),
            tools=["search"],
        )
        with pytest.raises(
            ConfigurationError, match="Agent 'inner' omits 'tools:' and would inherit"
        ):
            validate_workflow_config(config)

    def test_inline_explicit_empty_tools_passes(self, patch_caps: Any) -> None:
        """Inline ``tools: []`` opts out of inheritance, so it stays valid — for
        a provider with nothing to forward regardless of the list."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=False)})
        config = self._for_each_config(
            inline=AgentDef(name="inner", prompt="{{ item }}", tools=[]),
            tools=["search"],
        )
        validate_workflow_config(config)  # no raise

    def test_inline_explicit_nonempty_tools_errors(self, patch_caps: Any) -> None:
        """An explicit non-empty inline allowlist against a non-passthrough provider errors."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=False, mcp_tools=False)})
        config = self._for_each_config(
            inline=AgentDef(name="inner", prompt="{{ item }}", tools=["search"]),
        )
        with pytest.raises(ConfigurationError, match="Agent 'inner' declares tools="):
            validate_workflow_config(config)

    def test_inline_omitted_tools_with_passthrough_passes(self, patch_caps: Any) -> None:
        """A passthrough provider honors the inherited list, so no error."""
        patch_caps({"copilot": _caps(workflow_tools_passthrough=True)})
        config = self._for_each_config(
            inline=AgentDef(name="inner", prompt="{{ item }}"),
            tools=["search"],
        )
        validate_workflow_config(config)  # no raise


class TestReasoningEffortCrossCheck:
    def test_unsupported_level_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(reasoning_effort=("low", "medium"))})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    reasoning=ReasoningConfig(effort="high"),
                ),
            ],
        )
        with pytest.raises(ConfigurationError, match="supports only.*low.*medium"):
            validate_workflow_config(config)

    def test_provider_without_reasoning_support_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(reasoning_effort=None)})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    reasoning=ReasoningConfig(effort="medium"),
                ),
            ],
        )
        with pytest.raises(ConfigurationError, match="does not support reasoning effort"):
            validate_workflow_config(config)

    def test_supported_level_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(reasoning_effort=("low", "medium", "high"))})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    reasoning=ReasoningConfig(effort="medium"),
                ),
            ],
        )
        validate_workflow_config(config)

    def test_templated_effort_defers_capability_check(self, patch_caps: Any) -> None:
        """#262: a templated effort can't be checked vs caps until runtime.

        The provider only advertises ``low``/``medium``, but a templated
        effort must NOT raise at validate time — the resolved value is
        checked by the runtime resolver instead.
        """
        patch_caps({"copilot": _caps(reasoning_effort=("low", "medium"))})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    reasoning=ReasoningConfig(effort="{{ workflow.input.eff }}"),
                ),
            ],
        )
        validate_workflow_config(config)  # must not raise

    def test_statement_style_templated_effort_defers_capability_check(
        self, patch_caps: Any
    ) -> None:
        """#262 (pr-review R1-001): a ``{% %}`` statement-style effort must
        ALSO defer the membership check, not just ``{{ }}``.

        The schema, executor, and context_tier validator all defer on ``{{``
        OR ``{%``; the capability cross-check must mirror that predicate.
        Provider supports only ``low``/``medium`` (a restricted non-None
        tuple), but a ``{% if %}...{% endif %}`` effort must NOT raise at
        validate time — it's resolved + re-validated at runtime.
        """
        patch_caps({"copilot": _caps(reasoning_effort=("low", "medium"))})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    reasoning=ReasoningConfig(
                        effort="{% if workflow.input.heavy %}xhigh{% else %}low{% endif %}"
                    ),
                ),
            ],
        )
        validate_workflow_config(config)  # must not raise

    def test_templated_effort_on_no_reasoning_provider_still_errors(self, patch_caps: Any) -> None:
        """#262 (dual-RD): whether a provider supports reasoning AT ALL is a
        value-INDEPENDENT fact known at validate time. A templated effort on a
        provider with ``reasoning_effort=None`` must STILL error — no resolved
        value could ever be valid, and the provider ignores reasoning at
        runtime, so deferring would silently drop operator intent."""
        patch_caps({"copilot": _caps(reasoning_effort=None)})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    reasoning=ReasoningConfig(effort="{{ workflow.input.eff }}"),
                ),
            ],
        )
        with pytest.raises(ConfigurationError, match="does not support reasoning effort"):
            validate_workflow_config(config)

    def test_max_effort_rejected_against_real_hermes_capabilities(self, patch_caps: Any) -> None:
        """#299: exercise the cross-check against the REAL ``HermesProvider``
        capability descriptor (not a synthetic mock), so an accidental future
        widening of ``HermesProvider.CAPABILITIES.reasoning_effort`` to
        include ``"max"`` is caught here rather than passing silently.
        """
        from conductor.providers.hermes import HermesProvider

        patch_caps({"hermes": HermesProvider.CAPABILITIES})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    provider="hermes",
                    reasoning=ReasoningConfig(effort="max"),
                ),
            ],
        )
        with pytest.raises(ConfigurationError, match="supports only.*low.*medium.*high"):
            validate_workflow_config(config)

    def test_xhigh_effort_passes_against_real_hermes_capabilities(self, patch_caps: Any) -> None:
        """Companion to the above: confirm the real Hermes tuple still
        accepts every level it's supposed to (positive control)."""
        from conductor.providers.hermes import HermesProvider

        patch_caps({"hermes": HermesProvider.CAPABILITIES})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    provider="hermes",
                    reasoning=ReasoningConfig(effort="xhigh"),
                ),
            ],
        )
        validate_workflow_config(config)  # must not raise


class TestStructuredOutputCrossCheck:
    def test_schema_against_no_support_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(structured_output="none")})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    output={"x": OutputField(type="string")},
                )
            ],
        )
        with pytest.raises(ConfigurationError, match="does not support structured output"):
            validate_workflow_config(config)

    def test_experimental_prompt_injection_warns(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(tier="experimental", structured_output="prompt_injection")})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    output={"x": OutputField(type="string")},
                )
            ],
        )
        warnings = validate_workflow_config(config)
        assert any("prompt injection" in w for w in warnings), warnings

    def test_stable_prompt_injection_silent(self, patch_caps: Any) -> None:
        """Stable providers using prompt_injection (e.g. Copilot) MUST NOT warn."""
        patch_caps({"copilot": _caps(tier="stable", structured_output="prompt_injection")})
        config = _build_workflow(
            agents=[
                AgentDef(
                    name="a",
                    prompt="hi",
                    output={"x": OutputField(type="string")},
                )
            ],
        )
        warnings = validate_workflow_config(config)
        assert not any("prompt injection" in w for w in warnings)


class TestMaxSessionSecondsCrossCheck:
    def test_explicit_setting_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(max_session_seconds=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", max_session_seconds=120.0)],
        )
        with pytest.raises(ConfigurationError, match="does not enforce session timeouts"):
            validate_workflow_config(config)

    def test_omitted_against_unsupported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(max_session_seconds=False)})
        config = _build_workflow(agents=[AgentDef(name="a", prompt="hi")])
        validate_workflow_config(config)


class TestConcurrencyCrossCheck:
    def test_parallel_group_with_unsafe_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(concurrent_safe=False)})
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi"),
                AgentDef(name="b", prompt="hi"),
                AgentDef(name="entry", prompt="hi"),
            ],
            parallel=[ParallelGroup(name="entry", agents=["a", "b"])],
        )
        # Re-anchor entry_point to the parallel group; the workflow builder
        # picks agents[0] otherwise.
        config.workflow.entry_point = "entry"
        with pytest.raises(ConfigurationError, match="not safe to run in parallel"):
            validate_workflow_config(config)

    def test_for_each_max_concurrent_one_is_allowed(self, patch_caps: Any) -> None:
        """A serial for_each (max_concurrent=1) does NOT trigger the concurrency check."""
        patch_caps({"copilot": _caps(concurrent_safe=False)})
        inline = AgentDef(name="inner", prompt="{{ item }}")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=1,
                )
            ],
        )
        validate_workflow_config(config)  # no raise

    def test_for_each_with_concurrency_and_unsafe_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(concurrent_safe=False)})
        inline = AgentDef(name="inner", prompt="{{ item }}")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=5,
                )
            ],
        )
        with pytest.raises(ConfigurationError, match="not safe to run in parallel|concurrent_safe"):
            validate_workflow_config(config)


class TestNonLLMAgentsSkipped:
    """Capability checks must NOT fire for human_gate / script / set / wait / terminate."""

    def test_script_agent_skipped_even_with_unsupported_provider(self, patch_caps: Any) -> None:
        """A workflow with ONLY script agents validates cleanly.

        After the rubber-duck fix to only check workflow-level mcp_servers
        against providers that LLM agents actually resolve to, this case
        passes silently: the script agent doesn't invoke a provider, so
        no agent uses the default copilot, so the workflow-level MCP
        mismatch never fires.
        """
        patch_caps({"copilot": _caps(mcp_tools=False, concurrent_safe=False)})
        config = _build_workflow(
            agents=[
                ScriptStepDef(
                    name="a",
                    command="echo hi",
                )
            ],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        validate_workflow_config(config)  # must not raise

    def test_human_gate_skipped(self, patch_caps: Any) -> None:
        """human_gate agents do not invoke a provider — capability checks must skip them."""
        from conductor.config.schema import GateOption

        patch_caps({"copilot": _caps(reasoning_effort=None)})
        config = _build_workflow(
            agents=[
                HumanGateStepDef(
                    name="gate",
                    prompt="Approve?",
                    options=[
                        GateOption(label="OK", value="ok", route="$end"),
                        GateOption(label="No", value="no", route="$end"),
                    ],
                ),
            ],
        )
        # reasoning.effort can't be declared on human_gate (schema disallows),
        # so the test simply verifies the workflow validates without raising
        # — i.e. that human_gate isn't accidentally checked against
        # provider capabilities.
        validate_workflow_config(config)


class TestUnknownProvider:
    def test_unknown_provider_in_yaml_errors(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """When the resolver raises KeyError, the validator reports a clear error."""

        def fake(name: str) -> ProviderCapabilities:
            raise KeyError(name)

        monkeypatch.setattr("conductor.config.validator.get_capabilities", fake)
        config = _build_workflow(agents=[AgentDef(name="a", prompt="hi")])
        with pytest.raises(ConfigurationError, match="no declared ProviderCapabilities"):
            validate_workflow_config(config)


class TestRubberDuckFollowups:
    """Regression tests for the issues flagged in the Phase B/C rubber-duck review."""

    def test_default_unsupported_but_all_agents_override_to_supported_passes(
        self, patch_caps: Any
    ) -> None:
        """Workflow-level mcp_servers + unsupported default + every agent overrides → passes.

        Previously the validator unconditionally errored on default_provider
        mismatch. Now we only error if at least one LLM agent actually
        resolves to the default provider.
        """
        patch_caps(
            {
                "copilot": _caps(mcp_tools=False),  # default — would fail if used
                "claude": _caps(mcp_tools=True),  # all agents override here
            }
        )
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", provider="claude"),
                AgentDef(name="b", prompt="hi", provider="claude"),
            ],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        validate_workflow_config(config)  # must not raise

    def test_default_unsupported_with_one_agent_on_default_errors(self, patch_caps: Any) -> None:
        """At least one LLM agent on the default provider → workflow-level MCP error fires."""
        patch_caps(
            {
                "copilot": _caps(mcp_tools=False),
                "claude": _caps(mcp_tools=True),
            }
        )
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", provider="claude"),
                AgentDef(name="b", prompt="hi"),  # uses copilot default
            ],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="does not support MCP servers"):
            validate_workflow_config(config)

    def test_runtime_default_reasoning_effort_validated_against_provider(
        self, patch_caps: Any
    ) -> None:
        """A workflow-wide default_reasoning_effort is checked against capabilities."""
        patch_caps({"copilot": _caps(reasoning_effort=None)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", default_reasoning_effort="high"),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        with pytest.raises(ConfigurationError, match="runtime.default_reasoning_effort"):
            validate_workflow_config(config)

    def test_per_agent_reasoning_overrides_workflow_default(self, patch_caps: Any) -> None:
        """When agent.reasoning.effort is set, the runtime default does NOT apply."""
        patch_caps({"copilot": _caps(reasoning_effort=None)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                # Workflow default is set, but the agent override is None → no check fires.
                runtime=RuntimeConfig(provider="copilot", default_reasoning_effort=None),
            ),
            agents=[AgentDef(name="a", prompt="hi")],  # no reasoning at all
        )
        validate_workflow_config(config)  # must not raise

    def test_openai_agents_rejected_by_schema_at_validate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The removed `openai-agents` provider name now fails at schema load time.

        Removing the placeholder ensures a workflow naming it fails early with
        a schema validation error instead of a confusing runtime message.
        """
        from pydantic import ValidationError as PydanticValidationError

        with pytest.raises(PydanticValidationError, match="openai-agents"):
            WorkflowConfig(
                workflow=WorkflowDef(
                    name="t",
                    entry_point="a",
                    runtime=RuntimeConfig(provider="openai-agents"),
                ),
                agents=[AgentDef(name="a", prompt="hi")],
            )


class TestConcurrencyOverrides:
    """Per-agent provider override interactions with parallel/for_each (#241 test gap)."""

    def test_parallel_group_member_override_to_safe_provider_passes(self, patch_caps: Any) -> None:
        """If a parallel group member overrides to a safe provider, no error fires."""
        patch_caps(
            {
                "copilot": _caps(concurrent_safe=False),  # default (would error)
                "claude": _caps(concurrent_safe=True),  # both members override
            }
        )
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", provider="claude"),
                AgentDef(name="b", prompt="hi", provider="claude"),
                AgentDef(name="start", prompt="hi"),
            ],
            parallel=[ParallelGroup(name="group", agents=["a", "b"])],
        )
        config.workflow.entry_point = "group"
        validate_workflow_config(config)  # must not raise

    def test_parallel_group_member_override_to_unsafe_provider_errors(
        self, patch_caps: Any
    ) -> None:
        """If a member overrides to an unsafe provider while default is safe, error fires."""
        patch_caps(
            {
                "copilot": _caps(concurrent_safe=True),  # default — safe
                "claude": _caps(concurrent_safe=False),  # one member overrides — unsafe
            }
        )
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi"),  # uses default (safe)
                AgentDef(name="b", prompt="hi", provider="claude"),  # overrides (unsafe)
                AgentDef(name="start", prompt="hi"),
            ],
            parallel=[ParallelGroup(name="group", agents=["a", "b"])],
        )
        config.workflow.entry_point = "group"
        with pytest.raises(ConfigurationError, match="not safe to run in parallel"):
            validate_workflow_config(config)

    def test_for_each_inline_agent_override_to_safe_provider_passes(self, patch_caps: Any) -> None:
        """A for_each inline agent overriding to a safe provider clears the concurrency check."""
        patch_caps(
            {
                "copilot": _caps(concurrent_safe=False),  # default
                "claude": _caps(concurrent_safe=True),  # inline override
            }
        )
        inline = AgentDef(name="inner", prompt="{{ item }}", provider="claude")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=5,
                )
            ],
        )
        validate_workflow_config(config)  # must not raise

    def test_for_each_inline_agent_override_to_unsafe_provider_errors(
        self, patch_caps: Any
    ) -> None:
        """A for_each inline agent overriding to an unsafe provider triggers the error."""
        patch_caps(
            {
                "copilot": _caps(concurrent_safe=True),  # default (safe)
                "claude": _caps(concurrent_safe=False),  # inline override (unsafe)
            }
        )
        inline = AgentDef(name="inner", prompt="{{ item }}", provider="claude")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=5,
                )
            ],
        )
        with pytest.raises(ConfigurationError, match="concurrent_safe=False"):
            validate_workflow_config(config)


class TestWorkflowLevelMaxSessionSeconds:
    """Workflow-level runtime.max_session_seconds validated against capabilities."""

    def test_runtime_timeout_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(max_session_seconds=False)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", max_session_seconds=120.0),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        with pytest.raises(ConfigurationError, match="does not enforce session timeouts"):
            validate_workflow_config(config)

    def test_per_agent_override_skips_workflow_level_check(self, patch_caps: Any) -> None:
        """Per-agent max_session_seconds uses its own check, not the workflow default."""
        patch_caps({"copilot": _caps(max_session_seconds=True)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                # Workflow default + per-agent override; both honored by capability.
                runtime=RuntimeConfig(provider="copilot", max_session_seconds=60.0),
            ),
            agents=[AgentDef(name="a", prompt="hi", max_session_seconds=30.0)],
        )
        validate_workflow_config(config)

    def test_runtime_timeout_with_supported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(max_session_seconds=True)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", max_session_seconds=120.0),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        validate_workflow_config(config)


class TestWorkflowLevelIdleRecovery:
    """Workflow-level idle_timeout_seconds / max_idle_recovery_attempts (#488)."""

    def test_idle_timeout_against_unsupported_provider_warns(self, patch_caps: Any) -> None:
        """Unlike max_session_seconds, this is a tuning knob — a warning,
        not an error."""
        patch_caps({"copilot": _caps(idle_recovery=False)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", idle_timeout_seconds=30.0),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        warnings = validate_workflow_config(config)
        assert any("idle_timeout_seconds" in w and "idle_recovery=False" in w for w in warnings)

    def test_max_idle_recovery_attempts_against_unsupported_provider_warns(
        self, patch_caps: Any
    ) -> None:
        patch_caps({"copilot": _caps(idle_recovery=False)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", max_idle_recovery_attempts=3),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        warnings = validate_workflow_config(config)
        assert any(
            "max_idle_recovery_attempts" in w and "idle_recovery=False" in w for w in warnings
        )

    def test_idle_timeout_with_supported_provider_no_warning(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(idle_recovery=True)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", idle_timeout_seconds=30.0),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        warnings = validate_workflow_config(config)
        assert not any("idle_recovery=False" in w for w in warnings)


class TestForEachProviderRecorded:
    """ForEach inline agent providers appear in workflow_started.providers block (#241 gap)."""

    @pytest.mark.asyncio
    async def test_for_each_inline_experimental_provider_appears_in_engine_metadata(
        self,
    ) -> None:
        """Engine's build_workflow_started_data must record for_each inline providers.

        Without this, the experimental banner won't fire and the dashboard
        won't badge nodes for for_each-only experimental providers.
        """
        pytest.importorskip("claude_agent_sdk")
        from conductor.engine.workflow import WorkflowEngine

        inline = AgentDef(name="worker", prompt="{{ item }}", provider="claude-agent-sdk")
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="setup",
                runtime=RuntimeConfig(provider="copilot"),  # default is stable
            ),
            agents=[AgentDef(name="setup", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="scan",
                    type="for_each",
                    source="setup.output.items",
                    **{"as": "item"},
                    agent=inline,
                )
            ],
        )
        engine = WorkflowEngine(config=config, provider=None)
        data = await engine.build_workflow_started_data()
        assert "claude-agent-sdk" in data["providers"]
        assert data["providers"]["claude-agent-sdk"]["tier"] == "experimental"


class TestMultiErrorAggregation:
    """The validator aggregates ALL capability errors, not just the first (#241 test gap)."""

    def test_multiple_independent_violations_both_reported(self, patch_caps: Any) -> None:
        """A workflow with two unrelated mismatches must report both in one ConfigurationError."""
        patch_caps(
            {
                "copilot": _caps(
                    workflow_tools_passthrough=False,
                    max_session_seconds=False,
                ),
            }
        )
        config = _build_workflow(
            agents=[
                AgentDef(name="agent_a", prompt="hi", tools=["search"]),
                AgentDef(name="agent_b", prompt="hi", max_session_seconds=60.0),
            ],
        )
        with pytest.raises(ConfigurationError) as exc_info:
            validate_workflow_config(config)
        msg = str(exc_info.value)
        # Both agent names appear, proving the validator did not short-circuit
        # on the first error.
        assert "agent_a" in msg
        assert "agent_b" in msg


class TestForEachInlineCapabilityCrossCheck:
    """Per-agent capability checks must ALSO cover a for_each group's INLINE agent (#270).

    #269 wired the *tools* check into the for_each inline pass; #270 extends the
    remaining per-agent checks (reasoning effort, structured output, per-agent
    MCP override, explicit max_session_seconds) so an inline agent gets identical
    treatment to a top-level agent. In each test the entry agent is inert, so the
    assertion isolates to the inline (``inner``) agent — without the fix these
    per-agent checks are skipped for the inline agent and NO error is raised.
    """

    def test_inline_reasoning_unsupported_level_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(reasoning_effort=("low", "medium"))})
        config = _for_each_workflow(
            inline=AgentDef(
                name="inner", prompt="{{ item }}", reasoning=ReasoningConfig(effort="high")
            ),
        )
        with pytest.raises(ConfigurationError, match="Agent 'inner'.*supports only.*low.*medium"):
            validate_workflow_config(config)

    def test_inline_reasoning_on_no_reasoning_provider_errors(self, patch_caps: Any) -> None:
        """The confirmed #270 example: inline ``reasoning.effort`` on a provider
        that declares ``reasoning_effort=None`` must error, exactly like the
        identical agent at top level. No in-tree provider declares that today
        (claude-agent-sdk, the original example, now forwards
        ``ClaudeAgentOptions.effort``), which is why the descriptor is patched
        rather than named."""
        patch_caps({"copilot": _caps(reasoning_effort=None)})
        config = _for_each_workflow(
            inline=AgentDef(
                name="inner", prompt="{{ item }}", reasoning=ReasoningConfig(effort="high")
            ),
        )
        with pytest.raises(
            ConfigurationError, match="Agent 'inner'.*does not support reasoning effort"
        ):
            validate_workflow_config(config)

    def test_inline_reasoning_supported_level_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(reasoning_effort=("low", "medium", "high"))})
        config = _for_each_workflow(
            inline=AgentDef(
                name="inner", prompt="{{ item }}", reasoning=ReasoningConfig(effort="medium")
            ),
        )
        validate_workflow_config(config)  # no raise

    def test_inline_structured_output_no_support_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(structured_output="none")})
        config = _for_each_workflow(
            inline=AgentDef(
                name="inner", prompt="{{ item }}", output={"x": OutputField(type="string")}
            ),
        )
        with pytest.raises(
            ConfigurationError, match="Agent 'inner'.*does not support structured output"
        ):
            validate_workflow_config(config)

    def test_inline_structured_output_experimental_prompt_injection_warns(
        self, patch_caps: Any
    ) -> None:
        patch_caps({"copilot": _caps(tier="experimental", structured_output="prompt_injection")})
        config = _for_each_workflow(
            inline=AgentDef(
                name="inner", prompt="{{ item }}", output={"x": OutputField(type="string")}
            ),
        )
        warnings = validate_workflow_config(config)
        assert any("inner" in w and "prompt injection" in w for w in warnings), warnings

    def test_inline_explicit_max_session_seconds_on_unsupported_errors(
        self, patch_caps: Any
    ) -> None:
        patch_caps({"copilot": _caps(max_session_seconds=False)})
        config = _for_each_workflow(
            inline=AgentDef(name="inner", prompt="{{ item }}", max_session_seconds=120.0),
        )
        with pytest.raises(
            ConfigurationError, match="Agent 'inner'.*does not enforce session timeouts"
        ):
            validate_workflow_config(config)

    def test_inline_provider_override_against_mcp_errors(self, patch_caps: Any) -> None:
        """An inline agent overriding to a non-MCP provider while the workflow
        declares mcp_servers must error (the entry agent stays on the MCP-capable
        default, so only the inline override trips the check)."""
        patch_caps(
            {
                "copilot": _caps(mcp_tools=True),  # default (entry uses this)
                "claude": _caps(mcp_tools=False),  # inline override
            }
        )
        config = _for_each_workflow(
            inline=AgentDef(name="inner", prompt="{{ item }}", provider="claude"),
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="Agent 'inner'.*MCP servers"):
            validate_workflow_config(config)

    def test_inline_on_fully_capable_default_passes(self, patch_caps: Any) -> None:
        """A fully-capable provider honors every declared capability → no error.

        Guards against false positives from running the full check over inline
        agents.
        """
        patch_caps({"copilot": _caps()})
        config = _for_each_workflow(
            inline=AgentDef(
                name="inner",
                prompt="{{ item }}",
                reasoning=ReasoningConfig(effort="high"),
                max_session_seconds=60.0,
                output={"x": OutputField(type="string")},
            ),
        )
        validate_workflow_config(config)  # no raise


class TestForEachInlineWorkflowLevelInheritance:
    """Workflow-level inheritance checks must ALSO cover for_each inline agents (#270).

    When every top-level agent overrides to a capable provider but a for_each
    inline agent runs on the incapable *default* provider, it INHERITS the
    workflow-level ``mcp_servers`` / ``max_session_seconds`` / default reasoning
    effort. Without inline coverage the workflow-level checks (which only scanned
    ``config.agents``) find no offending agent and the inheritance silently
    degrades at runtime.
    """

    def _inheritance_config(
        self,
        *,
        inline: StepDef,
        runtime: RuntimeConfig,
    ) -> WorkflowConfig:
        # ``entry`` overrides to a capable provider so, WITHOUT the fix, the
        # workflow-level check finds nothing to flag — the error can only come
        # from the inline agent inheriting the workflow-level setting.
        return WorkflowConfig(
            workflow=WorkflowDef(name="t", entry_point="entry", runtime=runtime),
            agents=[AgentDef(name="entry", prompt="hi", tools=[], provider="claude")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                )
            ],
        )

    def test_inline_inherits_workflow_default_reasoning_effort_on_no_reasoning_provider_errors(
        self, patch_caps: Any
    ) -> None:
        patch_caps(
            {
                "copilot": _caps(reasoning_effort=None),  # default (inline inherits here)
                "claude": _caps(reasoning_effort=("low", "medium", "high")),  # entry override
            }
        )
        config = self._inheritance_config(
            inline=AgentDef(name="inner", prompt="{{ item }}"),
            runtime=RuntimeConfig(provider="copilot", default_reasoning_effort="high"),
        )
        with pytest.raises(
            ConfigurationError,
            match="Agent 'inner'.*runtime.default_reasoning_effort.*does not support reasoning",
        ):
            validate_workflow_config(config)

    def test_inline_inherits_workflow_mcp_servers_on_incapable_default_errors(
        self, patch_caps: Any
    ) -> None:
        patch_caps(
            {
                "copilot": _caps(mcp_tools=False),  # default (inline inherits here)
                "claude": _caps(mcp_tools=True),  # entry override
            }
        )
        config = self._inheritance_config(
            inline=AgentDef(name="inner", prompt="{{ item }}"),
            runtime=RuntimeConfig(
                provider="copilot",
                mcp_servers={"docs": MCPServerDef(command="docs-server")},
            ),
        )
        with pytest.raises(ConfigurationError, match="does not support MCP servers.*inner"):
            validate_workflow_config(config)

    def test_inline_inherits_workflow_max_session_seconds_on_incapable_default_errors(
        self, patch_caps: Any
    ) -> None:
        patch_caps(
            {
                "copilot": _caps(max_session_seconds=False),  # default (inline inherits here)
                "claude": _caps(max_session_seconds=True),  # entry override
            }
        )
        config = self._inheritance_config(
            inline=AgentDef(name="inner", prompt="{{ item }}"),
            runtime=RuntimeConfig(provider="copilot", max_session_seconds=120.0),
        )
        with pytest.raises(ConfigurationError, match="does not enforce session timeouts.*inner"):
            validate_workflow_config(config)

    def test_inline_inherits_capable_default_passes(self, patch_caps: Any) -> None:
        """A capable default provider honors the inherited workflow-level settings
        → no error, even though the inline agent overrides nothing."""
        patch_caps({"copilot": _caps(), "claude": _caps()})
        config = self._inheritance_config(
            inline=AgentDef(name="inner", prompt="{{ item }}"),
            runtime=RuntimeConfig(
                provider="copilot",
                default_reasoning_effort="high",
                max_session_seconds=120.0,
                mcp_servers={"docs": MCPServerDef(command="docs-server")},
            ),
        )
        validate_workflow_config(config)  # no raise

    def test_inline_non_llm_set_step_skipped(self, patch_caps: Any) -> None:
        """A non-LLM inline step must be SKIPPED by the ``_is_llm_agent``
        filter — even on an incapable default provider that declares
        ``mcp_servers``, ``max_session_seconds``, AND
        ``default_reasoning_effort`` that an LLM inline agent WOULD inherit and
        fail on. Guards the inline ``_is_llm_agent`` guard (feeding
        ``all_llm_agents`` and the for_each per-agent loop) against a future
        refactor that drops it and spuriously fail-validates the workflow.

        Uses a ``set`` step as the inline agent: under the step-model
        architecture a human gate is no longer permitted as a for_each inline
        agent at all (concurrent iterations would compete for one interactive
        gate channel), so the non-LLM skip is exercised through the remaining
        non-LLM inline-able variant.
        """
        patch_caps(
            {
                # Default provider is incapable on all three inherited axes;
                # only a non-skipped LLM agent on it would raise.
                "copilot": _caps(mcp_tools=False, max_session_seconds=False, reasoning_effort=None),
                "claude": _caps(),  # entry override → capable, so entry never trips
            }
        )
        config = self._inheritance_config(
            inline=SetStepDef(name="derive", value="{{ item }}"),
            runtime=RuntimeConfig(
                provider="copilot",
                default_reasoning_effort="high",
                max_session_seconds=120.0,
                mcp_servers={"docs": MCPServerDef(command="docs-server")},
            ),
        )
        validate_workflow_config(config)  # must not raise — set step is skipped


class TestWorkingDirCrossCheck:
    """Requirement: ``working_dir`` (per-agent or runtime-wide) against a provider
    declaring ``working_dir=False`` is a hard validate error — the setting would
    otherwise be silently dropped (agent-mcp-working-dir, todo 1)."""

    def test_agent_working_dir_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(working_dir=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", working_dir="/repo")],
        )
        with pytest.raises(ConfigurationError, match="working_dir"):
            validate_workflow_config(config)

    def test_agent_working_dir_against_supported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(working_dir=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", working_dir="/repo")],
        )
        validate_workflow_config(config)  # no raise

    def test_runtime_working_dir_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        """runtime.working_dir is inherited by every LLM agent on that provider."""
        patch_caps({"copilot": _caps(working_dir=False)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", working_dir="/repo"),
            ),
            agents=[AgentDef(name="a", prompt="hi")],
        )
        with pytest.raises(ConfigurationError, match="runtime.working_dir"):
            validate_workflow_config(config)

    def test_runtime_working_dir_all_agents_override_to_capable_provider_passes(
        self, patch_caps: Any
    ) -> None:
        """Default provider incapable but every LLM agent overrides to a capable
        one → runtime.working_dir never reaches the incapable provider."""
        patch_caps(
            {
                "copilot": _caps(working_dir=False),
                "claude": _caps(working_dir=True),
            }
        )
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", working_dir="/repo"),
            ),
            agents=[AgentDef(name="a", prompt="hi", provider="claude")],
        )
        validate_workflow_config(config)  # no raise

    def test_per_agent_provider_override_against_working_dir_errors(self, patch_caps: Any) -> None:
        """Agent overriding to a working_dir=False provider errors even when the
        default provider supports working_dir."""
        patch_caps(
            {
                "copilot": _caps(working_dir=True),
                "hermes": _caps(working_dir=False),
            }
        )
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", provider="hermes", working_dir="/repo")],
        )
        with pytest.raises(ConfigurationError, match="hermes"):
            validate_workflow_config(config)

    def test_for_each_inline_working_dir_against_unsupported_provider_errors(
        self, patch_caps: Any
    ) -> None:
        """for_each inline agents get the same working_dir cross-check (#270 parity)."""
        patch_caps({"copilot": _caps(working_dir=False)})
        config = _for_each_workflow(
            inline=AgentDef(name="inner", prompt="{{ item }}", working_dir="/repo"),
        )
        with pytest.raises(ConfigurationError, match="inner.*working_dir"):
            validate_workflow_config(config)

    def test_for_each_inline_inherits_runtime_working_dir_errors(self, patch_caps: Any) -> None:
        """An inline agent without its own working_dir still inherits the
        runtime-wide default → error on a working_dir=False provider."""
        patch_caps({"copilot": _caps(working_dir=False), "claude": _caps(working_dir=True)})
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point="entry",
                runtime=RuntimeConfig(provider="copilot", working_dir="/repo"),
            ),
            agents=[AgentDef(name="entry", prompt="hi", provider="claude")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=AgentDef(name="inner", prompt="{{ item }}"),
                )
            ],
        )
        with pytest.raises(ConfigurationError, match="runtime.working_dir.*'inner'"):
            validate_workflow_config(config)

    def test_no_working_dir_anywhere_against_unsupported_provider_passes(
        self, patch_caps: Any
    ) -> None:
        """working_dir=False capability alone never errors without the setting."""
        patch_caps({"copilot": _caps(working_dir=False)})
        config = _build_workflow(agents=[AgentDef(name="a", prompt="hi")])
        validate_workflow_config(config)  # no raise

    def test_script_agent_working_dir_skipped(self, patch_caps: Any) -> None:
        """Script steps run a local subprocess (not a provider session) — the
        capability gate must not fire for them even with working_dir set."""
        patch_caps({"copilot": _caps(working_dir=False)})
        config = _build_workflow(
            agents=[ScriptStepDef(name="s", command="ls", working_dir="/tmp")],
        )
        validate_workflow_config(config)  # no raise


class TestAcaRealCapabilitiesCrossCheck:
    """Cross-checks against the REAL ``AcaRuntimeProvider`` capability
    descriptor (not a synthetic mock), mirroring
    ``test_max_effort_rejected_against_real_hermes_capabilities`` — so an
    accidental future widening of ``AcaRuntimeProvider.CAPABILITIES`` is
    caught here rather than passing silently (#284 review: E7 fix-round).

    ``aca`` is workflow-level only — unlike ``claude``/``hermes``,
    ``AgentDef.provider`` has no ``"aca"`` literal (the per-agent override is
    a bare name and can't carry the required ``pool_endpoint``), so these
    tests set it via ``runtime.provider`` and rely on every agent inheriting
    it as the workflow default.
    """

    def _aca_workflow(
        self,
        *,
        agents: list[StepDef],
        mcp_servers: dict[str, MCPServerDef] | None = None,
    ) -> WorkflowConfig:
        from conductor.config.schema import ProviderSettings

        return WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point=agents[0].name,
                runtime=RuntimeConfig(
                    provider=ProviderSettings(name="aca", pool_endpoint="https://pool.example.com"),
                    mcp_servers=mcp_servers or {},
                ),
            ),
            agents=agents,
        )

    def test_tools_allowlist_rejected_against_real_aca_capabilities(self, patch_caps: Any) -> None:
        """The in-container ``CopilotProvider`` never applies the ``tools:``
        allowlist to the SDK session, so ``aca`` declares
        ``workflow_tools_passthrough=False``. An agent that declares an
        explicit allowlist against it must fail fast at validate time
        rather than silently granting a different tool set at runtime."""
        from conductor.providers.aca import AcaRuntimeProvider

        patch_caps({"aca": AcaRuntimeProvider.CAPABILITIES})
        config = self._aca_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=["git"])],
        )
        with pytest.raises(ConfigurationError, match="workflow_tools_passthrough=False"):
            validate_workflow_config(config)

    def test_empty_tools_rejected_against_real_aca_capabilities(self, patch_caps: Any) -> None:
        """``aca`` declares ``mcp_tools=True`` (the runner forwards every
        configured MCP server to the in-container ``CopilotProvider``
        unconditionally) alongside ``workflow_tools_passthrough=False``, so
        an explicit ``tools: []`` cannot be honored either — every configured
        MCP server stays attached regardless. Review follow-up (#284 E7):
        the runner does not implement end-to-end tool filtering, so this
        combination must fail fast at validate time rather than silently
        leaving every tool available."""
        from conductor.providers.aca import AcaRuntimeProvider

        patch_caps({"aca": AcaRuntimeProvider.CAPABILITIES})
        config = self._aca_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=[])],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="there is no way to disable tools"):
            validate_workflow_config(config)

    def test_empty_tools_without_mcp_servers_passes_against_aca(self, patch_caps: Any) -> None:
        """With no ``mcp_servers`` declared the runner has nothing to attach,
        so ``tools: []`` genuinely disables every tool and must validate."""
        from conductor.providers.aca import AcaRuntimeProvider

        patch_caps({"aca": AcaRuntimeProvider.CAPABILITIES})
        config = self._aca_workflow(agents=[AgentDef(name="a", prompt="hi", tools=[])])
        validate_workflow_config(config)  # no raise

    def test_no_tools_against_real_aca_capabilities_passes(self, patch_caps: Any) -> None:
        """Positive control: omitting ``tools:`` (agent gets the provider's
        default preset) never trips the passthrough gate."""
        from conductor.providers.aca import AcaRuntimeProvider

        patch_caps({"aca": AcaRuntimeProvider.CAPABILITIES})
        config = self._aca_workflow(agents=[AgentDef(name="a", prompt="hi")])
        validate_workflow_config(config)  # no raise

    def test_generic_working_dir_rejected_against_real_aca_capabilities(
        self, patch_caps: Any
    ) -> None:
        """``aca`` never reads the generic, host-resolved ``working_dir`` —
        only the separate, container-relative ``sandbox.working_dir`` field
        — so it declares ``working_dir=False``. Setting the generic field
        on an aca-backed agent must fail validation rather than silently
        running the agent in the wrong (or no) directory."""
        from conductor.providers.aca import AcaRuntimeProvider

        patch_caps({"aca": AcaRuntimeProvider.CAPABILITIES})
        config = self._aca_workflow(
            agents=[AgentDef(name="a", prompt="hi", working_dir="/host/repo")],
        )
        with pytest.raises(ConfigurationError, match="capabilities.working_dir=False"):
            validate_workflow_config(config)

    def test_sandbox_working_dir_against_real_aca_capabilities_passes(
        self, patch_caps: Any
    ) -> None:
        """Positive control: the aca-specific ``sandbox.working_dir`` block
        is a structurally separate field from the generic ``working_dir``
        cross-check and must not trip it."""
        from conductor.config.schema import SandboxConfig
        from conductor.providers.aca import AcaRuntimeProvider

        patch_caps({"aca": AcaRuntimeProvider.CAPABILITIES})
        config = self._aca_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", sandbox=SandboxConfig(working_dir="/workspace")),
            ],
        )
        validate_workflow_config(config)  # no raise


class TestClaudeAgentSdkRealCapabilitiesCrossCheck:
    """#335 flipped ``mcp_tools`` and #348 flipped ``working_dir`` to True for
    ``claude-agent-sdk``. Pin what those mean for the validator against the
    REAL descriptor, not a synthetic one — mirrors
    ``TestAcaRealCapabilitiesCrossCheck``.
    """

    def _sdk_workflow(
        self,
        *,
        agents: list[StepDef],
        mcp_servers: dict[str, MCPServerDef] | None = None,
        working_dir: str | None = None,
    ) -> WorkflowConfig:
        from conductor.config.schema import ProviderSettings

        return WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point=agents[0].name,
                runtime=RuntimeConfig(
                    provider=ProviderSettings(name="claude-agent-sdk"),
                    mcp_servers=mcp_servers or {},
                    working_dir=working_dir,
                ),
            ),
            agents=agents,
        )

    def _patch(self, patch_caps: Any) -> None:
        from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider

        patch_caps({"claude-agent-sdk": ClaudeAgentSdkProvider.CAPABILITIES})

    def test_mcp_servers_are_accepted(self, patch_caps: Any) -> None:
        """The whole point of #335: declaring MCP servers no longer fails."""
        self._patch(patch_caps)
        config = self._sdk_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        validate_workflow_config(config)  # no raise

    def test_empty_tools_with_mcp_servers_is_rejected(self, patch_caps: Any) -> None:
        """``tools: []`` disables only the built-in preset; declared MCP
        servers still attach, so the combination cannot be honored."""
        self._patch(patch_caps)
        config = self._sdk_workflow(
            agents=[AgentDef(name="a", prompt="hi", tools=[])],
            mcp_servers={"docs": MCPServerDef(command="docs-server")},
        )
        with pytest.raises(ConfigurationError, match="there is no way to disable tools"):
            validate_workflow_config(config)

    def test_empty_tools_without_mcp_servers_is_allowed(self, patch_caps: Any) -> None:
        """Nothing to attach -> ``tools: []`` genuinely disables everything.
        Guards examples/experimental-claude-agent-sdk.yaml."""
        self._patch(patch_caps)
        config = self._sdk_workflow(agents=[AgentDef(name="a", prompt="hi", tools=[])])
        validate_workflow_config(config)  # no raise

    def test_non_empty_tools_is_still_rejected(self, patch_caps: Any) -> None:
        """``workflow_tools_passthrough`` stays False — #335 did not change it."""
        self._patch(patch_caps)
        config = self._sdk_workflow(agents=[AgentDef(name="a", prompt="hi", tools=["search"])])
        with pytest.raises(ConfigurationError, match="does not honor per-agent tool allowlists"):
            validate_workflow_config(config)

    def test_agent_working_dir_is_accepted(self, patch_caps: Any) -> None:
        """The whole point of #348: an agent-level working_dir no longer fails
        validate (it raised ConfigurationError before the capability flip)."""
        self._patch(patch_caps)
        config = self._sdk_workflow(agents=[AgentDef(name="a", prompt="hi", working_dir="/repo")])
        validate_workflow_config(config)  # no raise

    def test_runtime_working_dir_is_accepted(self, patch_caps: Any) -> None:
        """The workflow-level branch is separate code from the per-agent one,
        so the flip has to be pinned on both paths."""
        self._patch(patch_caps)
        config = self._sdk_workflow(agents=[AgentDef(name="a", prompt="hi")], working_dir="/repo")
        validate_workflow_config(config)  # no raise


class TestSkillsCrossCheck:
    """Requirement: ``skills`` (per-agent or runtime-wide) against a provider
    declaring ``skills=False`` is a hard validate error.

    ``capabilities.skills`` promises this cross-check in its docstring, but the
    check was missing — a workflow on a skill-blind provider validated cleanly
    and then silently dropped the skill content at run time (follow-up to #180).
    """

    def test_agent_skills_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(skills=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", skills=["conductor"])],
        )
        with pytest.raises(ConfigurationError, match="does not support skills"):
            validate_workflow_config(config)

    def test_agent_skills_against_supported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(skills=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", skills=["conductor"])],
        )
        validate_workflow_config(config)  # no raise

    def test_empty_skills_list_is_opt_out_not_an_error(self, patch_caps: Any) -> None:
        """``skills: []`` asks for nothing, so a skill-blind provider is fine."""
        patch_caps({"copilot": _caps(skills=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", skills=[])],
        )
        validate_workflow_config(config)  # no raise

    def test_runtime_skills_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        """runtime.skills is inherited by every LLM agent that does not override."""
        patch_caps({"copilot": _caps(skills=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            skills=["conductor"],
        )
        with pytest.raises(ConfigurationError, match="runtime.skills"):
            validate_workflow_config(config)

    def test_runtime_skills_per_agent_opt_out_passes(self, patch_caps: Any) -> None:
        """A per-agent ``skills: []`` overrides the runtime default, so the
        skill-blind provider never receives it."""
        patch_caps({"copilot": _caps(skills=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", skills=[])],
            skills=["conductor"],
        )
        validate_workflow_config(config)  # no raise

    def test_runtime_skills_all_agents_override_to_capable_provider_passes(
        self, patch_caps: Any
    ) -> None:
        patch_caps(
            {
                "copilot": _caps(skills=False),
                "claude": _caps(skills=True),
            }
        )
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", provider="claude")],
            skills=["conductor"],
        )
        validate_workflow_config(config)  # no raise

    def test_per_agent_provider_override_to_skill_blind_provider_errors(
        self, patch_caps: Any
    ) -> None:
        patch_caps(
            {
                "copilot": _caps(skills=True),
                "claude": _caps(skills=False),
            }
        )
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", provider="claude", skills=["conductor"])],
        )
        with pytest.raises(ConfigurationError, match="does not support skills"):
            validate_workflow_config(config)

    def test_for_each_inline_agent_skills_errors(self, patch_caps: Any) -> None:
        """A for_each inline agent is not in ``config.agents``; it must still be
        cross-checked (#270 pattern)."""
        patch_caps({"copilot": _caps(skills=False)})
        config = _for_each_workflow(
            inline=AgentDef(name="inline", prompt="hi", tools=[], skills=["conductor"]),
        )
        with pytest.raises(ConfigurationError, match="does not support skills"):
            validate_workflow_config(config)

    def test_for_each_inline_agent_inherits_runtime_skills_errors(self, patch_caps: Any) -> None:
        """The inline agent inherits runtime.skills just like a top-level agent."""
        patch_caps({"copilot": _caps(skills=False)})
        config = _for_each_workflow(
            inline=AgentDef(name="inline", prompt="hi", tools=[]),
            skills=["conductor"],
        )
        with pytest.raises(ConfigurationError, match="runtime.skills"):
            validate_workflow_config(config)


class TestAcaSkillsRealCapabilities:
    """Cross-check against the REAL ``AcaRuntimeProvider`` descriptor, which
    declares ``skills=False`` — skill directories are host paths the in-sandbox
    runner cannot read. ``aca`` is workflow-level only (no ``AgentDef.provider``
    literal), so it is set via ``runtime.provider``.
    """

    def _aca_workflow(self, *, agents: list[StepDef], skills: list[str] | None = None):
        from conductor.config.schema import ProviderSettings

        runtime_kwargs: dict[str, Any] = {
            "provider": ProviderSettings(name="aca", pool_endpoint="https://pool.example.com"),
        }
        if skills is not None:
            runtime_kwargs["skills"] = skills
        return WorkflowConfig(
            workflow=WorkflowDef(
                name="test",
                entry_point=agents[0].name,
                runtime=RuntimeConfig(**runtime_kwargs),
            ),
            agents=agents,
        )

    def test_real_aca_rejects_agent_skills(self) -> None:
        config = self._aca_workflow(
            agents=[AgentDef(name="a", prompt="hi", skills=["conductor"])],
        )
        with pytest.raises(ConfigurationError, match="does not support skills"):
            validate_workflow_config(config)

    def test_real_aca_rejects_runtime_skills(self) -> None:
        config = self._aca_workflow(
            agents=[AgentDef(name="a", prompt="hi")],
            skills=["conductor"],
        )
        with pytest.raises(ConfigurationError, match="runtime.skills"):
            validate_workflow_config(config)


class TestSessionContinuityCrossCheck:
    """Requirement: ``session_key`` against a provider declaring
    ``session_continuity=False`` is a hard validate error — the provider would
    otherwise start a fresh session every execution, silently discarding the
    context the author asked to carry across loop-backs."""

    def test_session_key_against_unsupported_provider_errors(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(session_continuity=False)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", session_key="investigation")],
        )
        with pytest.raises(ConfigurationError, match="does not support session continuity"):
            validate_workflow_config(config)

    def test_session_key_against_supported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(session_continuity=True)})
        config = _build_workflow(
            agents=[AgentDef(name="a", prompt="hi", session_key="investigation")],
        )
        validate_workflow_config(config)

    def test_omitted_against_unsupported_provider_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(session_continuity=False)})
        config = _build_workflow(agents=[AgentDef(name="a", prompt="hi")])
        validate_workflow_config(config)

    def test_for_each_inline_agent_is_checked_too(self, patch_caps: Any) -> None:
        """Inline agents inherit the workflow provider and must not escape the gate."""
        patch_caps({"copilot": _caps(session_continuity=False)})
        inline = AgentDef(name="inner", prompt="{{ item }}", session_key="investigation")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=1,
                )
            ],
        )
        config.workflow.entry_point = "loop"
        with pytest.raises(ConfigurationError, match="does not support session continuity"):
            validate_workflow_config(config)


class TestSharedSessionKeyConcurrency:
    """Concurrent executions must not resume the same session.

    Two ``claude`` processes resuming one session orphan the first and
    append to a single transcript concurrently, so this is caught statically
    rather than left to the author.
    """

    def test_parallel_members_sharing_a_key_error(self) -> None:
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", session_key="shared"),
                AgentDef(name="b", prompt="hi", session_key="shared"),
                AgentDef(name="entry", prompt="hi"),
            ],
            parallel=[ParallelGroup(name="entry", agents=["a", "b"])],
        )
        config.workflow.entry_point = "entry"
        with pytest.raises(ConfigurationError, match="Concurrent executions cannot share"):
            validate_workflow_config(config)

    def test_parallel_members_on_different_providers_pass(self, patch_caps: Any) -> None:
        """Each provider keeps its own sessions, so one key names two of them."""
        patch_caps(
            {
                "copilot": _caps(session_continuity=True),
                "claude-agent-sdk": _caps(session_continuity=True),
            }
        )
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", session_key="shared"),
                AgentDef(name="b", prompt="hi", session_key="shared", provider="claude-agent-sdk"),
            ],
            parallel=[ParallelGroup(name="grp", agents=["a", "b"])],
        )
        config.workflow.entry_point = "grp"
        validate_workflow_config(config)

    def test_parallel_members_with_distinct_keys_pass(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(session_continuity=True)})
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", session_key="alpha"),
                AgentDef(name="b", prompt="hi", session_key="beta"),
            ],
            parallel=[ParallelGroup(name="grp", agents=["a", "b"])],
        )
        config.workflow.entry_point = "grp"
        validate_workflow_config(config)

    def test_parallel_members_sharing_a_key_under_different_cwds_pass(
        self, patch_caps: Any
    ) -> None:
        """Sessions are scoped to (key, working directory).

        These two provably cannot share a session, so rejecting them would
        block the multi-worktree fan-out that the cwd scoping exists for.
        """
        patch_caps({"copilot": _caps(session_continuity=True, working_dir=True)})
        config = _build_workflow(
            agents=[
                AgentDef(name="a", prompt="hi", session_key="shared", working_dir="/tmp"),
                AgentDef(name="b", prompt="hi", session_key="shared", working_dir="/usr"),
            ],
            parallel=[ParallelGroup(name="grp", agents=["a", "b"])],
        )
        config.workflow.entry_point = "grp"
        validate_workflow_config(config)

    def test_concurrent_for_each_with_a_per_item_working_dir_passes(self, patch_caps: Any) -> None:
        """A per-item directory gives each iteration its own session."""
        patch_caps({"copilot": _caps(session_continuity=True, working_dir=True)})
        inline = AgentDef(
            name="inner",
            prompt="{{ item }}",
            session_key="shared",
            working_dir="/repos/{{ item }}",
        )
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=4,
                )
            ],
        )
        config.workflow.entry_point = "loop"
        validate_workflow_config(config)

    def test_concurrent_for_each_with_a_key_errors(self) -> None:
        inline = AgentDef(name="inner", prompt="{{ item }}", session_key="shared")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=4,
                )
            ],
        )
        config.workflow.entry_point = "loop"
        with pytest.raises(ConfigurationError, match="without a per-item working_dir"):
            validate_workflow_config(config)

    def test_serial_for_each_with_a_key_passes(self, patch_caps: Any) -> None:
        patch_caps({"copilot": _caps(session_continuity=True)})
        inline = AgentDef(name="inner", prompt="{{ item }}", session_key="shared")
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=1,
                )
            ],
        )
        config.workflow.entry_point = "loop"
        validate_workflow_config(config)

    @pytest.mark.parametrize(
        ("working_dir", "per_item"),
        [
            ("/var/lib/search_index", False),
            ("/srv/api_key", False),
            ("/srv/{{ workflow.input.api_key }}", False),
            ("/tmp/{{- item }}", True),
        ],
        ids=[
            "index-in-a-path-segment",
            "key-in-a-path-segment",
            "unrelated-expression",
            "trim-marker",
        ],
    )
    def test_per_item_working_dir_is_detected_by_parsing_not_substring(
        self, patch_caps: Any, working_dir: str, per_item: bool
    ) -> None:
        """The exemption must turn on the template actually reading the loop
        variable.

        A substring scan was wrong in both directions: ``_index`` and ``_key``
        occur inside ordinary path segments, and an unrelated expression that
        merely mentions ``api_key`` matched, so three shared directories were
        waved through; while ``{{- item }}`` — a spacing the scan did not
        enumerate — was rejected despite being genuinely per-item.
        """
        patch_caps({"copilot": _caps(session_continuity=True, working_dir=True)})
        inline = AgentDef(
            name="inner",
            prompt="{{ item }}",
            session_key="shared",
            working_dir=working_dir,
        )
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=4,
                )
            ],
        )
        config.workflow.entry_point = "loop"

        if per_item:
            validate_workflow_config(config)
        else:
            with pytest.raises(ConfigurationError, match="without a per-item working_dir"):
                validate_workflow_config(config)

    def test_an_unparseable_working_dir_is_treated_as_shared(self, patch_caps: Any) -> None:
        """A template that will not parse cannot be shown to vary per item, so
        the safety check keeps its refusal rather than guessing."""
        patch_caps({"copilot": _caps(session_continuity=True, working_dir=True)})
        inline = AgentDef(
            name="inner",
            prompt="{{ item }}",
            session_key="shared",
            working_dir="/tmp/{{ item",
        )
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=4,
                )
            ],
        )
        config.workflow.entry_point = "loop"
        with pytest.raises(ConfigurationError, match="without a per-item working_dir"):
            validate_workflow_config(config)

    def test_a_loop_index_reference_exempts_the_group(self, patch_caps: Any) -> None:
        """``_index`` and ``_key`` count as per-item, but only when read as
        variables rather than spelled inside a directory name."""
        patch_caps({"copilot": _caps(session_continuity=True, working_dir=True)})
        inline = AgentDef(
            name="inner",
            prompt="{{ item }}",
            session_key="shared",
            working_dir="/tmp/run-{{ _index }}",
        )
        config = _build_workflow(
            agents=[AgentDef(name="entry", prompt="hi")],
            for_each=[
                ForEachDef(
                    name="loop",
                    type="for_each",
                    source="entry.output.items",
                    **{"as": "item"},
                    agent=inline,
                    max_concurrent=4,
                )
            ],
        )
        config.workflow.entry_point = "loop"
        validate_workflow_config(config)


_MODEL_LIMITS_RUNTIME = """
  runtime:
    provider:
      name: copilot
      base_url: http://localhost:8000/v1
      model_limits:
        org/large-model:
          max_context_window_tokens: 1048576
          max_prompt_tokens: 917504
          max_output_tokens: 131072
        small:
          max_context_window_tokens: 64000
          max_prompt_tokens: 48000
          max_output_tokens: 16000
"""


def _write_workflow(path: Any, runtime: str, agents: str, extra: str = "") -> Any:
    import textwrap

    path.write_text(
        "workflow:\n"
        f"  name: {path.stem}\n"
        "  entry_point: first\n"
        + runtime
        + "agents:\n"
        + textwrap.indent(textwrap.dedent(agents).strip("\n"), "  ")
        + "\n"
        + extra
        + "output: {}\n",
        encoding="utf-8",
    )
    return path


def _validate_file(path: Any) -> list[str]:
    from conductor.config.loader import load_config

    return validate_workflow_config(load_config(path), workflow_path=path)


class TestModelLimitCoverage:
    """``model_limits`` is exhaustive for literal Copilot selections (#603)."""

    def test_listed_default_overrides_graders_and_dialogs_pass(self, tmp_path: Any) -> None:
        runtime = _MODEL_LIMITS_RUNTIME + "    default_model: small\n"
        path = _write_workflow(
            tmp_path / "ok.yaml",
            runtime,
            """
            - name: first
              prompt: p
              validator: {criteria: c, model: org/large-model}
              dialog: {trigger_prompt: t}
              routes: [{to: $end}]
            - name: second
              model: org/large-model
              prompt: p
              routes: [{to: $end}]
            """,
        )
        _validate_file(path)

    @pytest.mark.parametrize(
        ("agents", "fragment"),
        [
            (
                """
                - name: first
                  model: unlisted
                  prompt: p
                  routes: [{to: $end}]
                """,
                "'unlisted' (used by Agent 'first')",
            ),
            (
                """
                - name: first
                  prompt: p
                  validator: {criteria: c, model: grader}
                  routes: [{to: $end}]
                """,
                "'grader' (used by Agent 'first' validator)",
            ),
            (
                """
                - name: first
                  model: talker
                  prompt: p
                  dialog: {trigger_prompt: t}
                  routes: [{to: $end}]
                """,
                "Agent 'first'; Agent 'first' dialog",
            ),
        ],
    )
    def test_unlisted_literal_selection_is_an_error(
        self, tmp_path: Any, agents: str, fragment: str
    ) -> None:
        runtime = _MODEL_LIMITS_RUNTIME + "    default_model: small\n"
        path = _write_workflow(tmp_path / "bad.yaml", runtime, agents)
        with pytest.raises(ConfigurationError) as info:
            _validate_file(path)
        assert fragment in str(info.value)
        assert "runtime.provider.model_limits" in str(info.value)

    def test_unlisted_default_model_is_an_error(self, tmp_path: Any) -> None:
        runtime = _MODEL_LIMITS_RUNTIME + "    default_model: gpt-4o\n"
        path = _write_workflow(
            tmp_path / "bad.yaml",
            runtime,
            """
            - name: first
              prompt: p
              routes: [{to: $end}]
            """,
        )
        with pytest.raises(ConfigurationError, match="'gpt-4o' \\(used by Agent 'first'\\)"):
            _validate_file(path)

    def test_unlisted_built_in_fallback_model_is_an_error(self, tmp_path: Any) -> None:
        path = _write_workflow(
            tmp_path / "bad.yaml",
            _MODEL_LIMITS_RUNTIME,
            """
            - name: first
              prompt: p
              routes: [{to: $end}]
            """,
        )
        with pytest.raises(ConfigurationError, match="'gpt-4o' \\(used by Agent 'first'\\)"):
            _validate_file(path)

    def test_listed_built_in_fallback_model_passes(self, tmp_path: Any) -> None:
        # Mirrors the provider: no agent or runtime model selects its fallback.
        runtime = _MODEL_LIMITS_RUNTIME + (
            "        gpt-4o:\n"
            "          max_context_window_tokens: 128000\n"
            "          max_prompt_tokens: 100000\n"
            "          max_output_tokens: 28000\n"
        )
        path = _write_workflow(
            tmp_path / "ok.yaml",
            runtime,
            """
            - name: first
              prompt: p
              routes: [{to: $end}]
            """,
        )
        _validate_file(path)

    def test_inline_for_each_agent_is_checked(self, tmp_path: Any) -> None:
        runtime = _MODEL_LIMITS_RUNTIME + "    default_model: small\n"
        path = _write_workflow(
            tmp_path / "bad.yaml",
            runtime,
            """
            - name: first
              prompt: p
              output: {items: {type: array}}
              routes: [{to: fan}]
            """,
            extra=(
                "for_each:\n"
                "  - name: fan\n"
                "    type: for_each\n"
                "    source: first.output.items\n"
                "    as: item\n"
                "    agent:\n"
                "      name: worker\n"
                "      model: unlisted\n"
                "      prompt: p\n"
                "    routes: [{to: $end}]\n"
            ),
        )
        with pytest.raises(ConfigurationError, match="'unlisted' \\(used by Agent 'worker'\\)"):
            _validate_file(path)

    def test_templated_selections_are_deferred(self, tmp_path: Any) -> None:
        runtime = (
            _MODEL_LIMITS_RUNTIME
            + "    default_model: small\n"
            + "  input:\n    model: {type: string, default: small}\n"
        )
        path = _write_workflow(
            tmp_path / "ok.yaml",
            runtime,
            """
            - name: first
              model: "{{ workflow.input.model }}"
              prompt: p
              validator: {criteria: c}
              routes: [{to: $end}]
            """,
        )
        _validate_file(path)

    def test_other_provider_agents_are_exempt(self, tmp_path: Any) -> None:
        runtime = _MODEL_LIMITS_RUNTIME + "    default_model: small\n"
        path = _write_workflow(
            tmp_path / "ok.yaml",
            runtime,
            """
            - name: first
              provider: claude
              model: claude-sonnet-4-5
              prompt: p
              validator: {criteria: c}
              routes: [{to: $end}]
            """,
        )
        _validate_file(path)

    def test_omitted_model_limits_impose_no_coverage(self, tmp_path: Any) -> None:
        path = _write_workflow(
            tmp_path / "ok.yaml",
            "  runtime:\n    provider: {name: copilot, base_url: http://x/v1}\n",
            """
            - name: first
              model: anything
              prompt: p
              routes: [{to: $end}]
            """,
        )
        _validate_file(path)

    def test_sub_workflow_is_checked_against_root_profiles_and_default(self, tmp_path: Any) -> None:
        child_agents = """
            - name: first
              prompt: p
              validator: {criteria: c, model: child-grader}
              routes: [{to: $end}]
            """
        # The child's own default model and provider settings are ignored at
        # run time: it shares the root's provider instance.
        _write_workflow(
            tmp_path / "child.yaml",
            "  runtime:\n    default_model: child-default\n",
            child_agents,
        )
        root = _write_workflow(
            tmp_path / "root.yaml",
            _MODEL_LIMITS_RUNTIME + "    default_model: small\n",
            """
            - name: first
              type: workflow
              workflow: ./child.yaml
              routes: [{to: $end}]
            """,
        )
        with pytest.raises(ConfigurationError) as info:
            _validate_file(root)
        message = str(info.value)
        assert "sub-workflow 'child.yaml' failed validation" in message
        assert "'child-grader' (used by Agent 'first' validator)" in message
        assert "child-default" not in message

        # Validated on its own, the child is its own root: no profiles, no errors.
        _validate_file(tmp_path / "child.yaml")

    def test_sub_workflow_profiles_do_not_replace_the_roots(self, tmp_path: Any) -> None:
        _write_workflow(
            tmp_path / "child.yaml",
            _MODEL_LIMITS_RUNTIME,
            """
            - name: first
              model: small
              prompt: p
              routes: [{to: $end}]
            """,
        )
        root = _write_workflow(
            tmp_path / "root.yaml",
            "  runtime:\n    provider: copilot\n    default_model: gpt-4o\n",
            """
            - name: first
              type: workflow
              workflow: ./child.yaml
              routes: [{to: $end}]
            """,
        )
        warnings = _validate_file(root)
        assert any("model_limits in a sub-workflow is ignored" in w for w in warnings)
