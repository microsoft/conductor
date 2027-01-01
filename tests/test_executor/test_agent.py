"""Unit tests for AgentExecutor.

Tests cover:
- Prompt rendering with context
- Provider execution
- Output validation
- Tool resolution
- Error handling
"""

import asyncio
from typing import Any

import pytest

from conductor.config.schema import (
    AgentDef,
    OutputField,
    ReasoningConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.config.validator import validate_workflow_config
from conductor.exceptions import (
    ConfigurationError,
    ExecutionError,
    TemplateError,
    ValidationError,
)
from conductor.executor.agent import AgentExecutor, resolve_agent_tools
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import get_capabilities, known_provider_names
from conductor.providers.claude import ClaudeProvider
from conductor.providers.copilot import CopilotProvider


def test_realm_spec_uses_effective_claude_sampling_settings() -> None:
    # Requirement: remote agent specs inherit the values used by the host provider.
    provider = ClaudeProvider(api_key="test-key", temperature=0.41, max_tokens=2048)
    spec = AgentExecutor(provider).build_realm_spec(
        AgentDef(
            name="remote",
            prompt="task",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        ),
        "task",
        {},
    )
    assert spec.temperature == 0.41
    assert spec.max_tokens == 2048


def test_realm_spec_uses_effective_copilot_temperature() -> None:
    # Requirement: a remote Copilot agent uses the host's configured temperature.
    provider = CopilotProvider(mock_handler=lambda *_: {}, temperature=0.35)
    spec = AgentExecutor(provider).build_realm_spec(
        AgentDef(
            name="remote",
            prompt="task",
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        ),
        "task",
        {},
    )
    assert spec.temperature == 0.35
    assert spec.max_tokens is None


@pytest.mark.parametrize(("declared_tools", "expected"), [(None, None), ([], ())])
def test_realm_spec_preserves_declared_tools_independently_of_resolution(
    declared_tools: list[str] | None, expected: tuple[str, ...] | None
) -> None:
    # Requirement: omitted and explicit empty declarations stay distinct from resolved [].
    spec = AgentExecutor(CopilotProvider(mock_handler=lambda *_: {})).build_realm_spec(
        AgentDef(
            name="remote",
            prompt="task",
            tools=declared_tools,
            timeout_seconds=None,
            max_session_seconds=None,
            max_agent_iterations=None,
        ),
        "task",
        {},
        tools=[],
    )

    assert spec.declared_tools == expected


@pytest.fixture
def simple_agent() -> AgentDef:
    """Create a simple agent definition."""
    return AgentDef(
        name="test_agent",
        model="gpt-4",
        prompt="Answer the question: {{ workflow.input.question }}",
        output={"answer": OutputField(type="string")},
    )


@pytest.fixture
def agent_with_system_prompt() -> AgentDef:
    """Create an agent with system prompt."""
    return AgentDef(
        name="test_agent",
        model="gpt-4",
        system_prompt="You are a helpful assistant for {{ workflow.input.topic }}.",
        prompt="Answer: {{ workflow.input.question }}",
        output={"answer": OutputField(type="string")},
    )


@pytest.fixture
def agent_without_output_schema() -> AgentDef:
    """Create an agent without output schema."""
    return AgentDef(
        name="test_agent",
        model="gpt-4",
        prompt="Do something",
        output=None,
    )


class TestAgentExecutorBasic:
    """Basic AgentExecutor tests."""

    @pytest.mark.asyncio
    async def test_execute_renders_prompt(self, simple_agent: AgentDef) -> None:
        """Test that execute renders the prompt template."""
        received_prompts = []

        def mock_handler(agent, prompt, context):
            received_prompts.append(prompt)
            return {"answer": "Python is great"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"question": "What is Python?"}}}
        await executor.execute(simple_agent, context)

        assert len(received_prompts) == 1
        assert "What is Python?" in received_prompts[0]

    @pytest.mark.asyncio
    async def test_execute_returns_output(self, simple_agent: AgentDef) -> None:
        """Test that execute returns the agent output."""

        def mock_handler(agent, prompt, context):
            return {"answer": "The answer is 42"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"question": "What is the answer?"}}}
        output = await executor.execute(simple_agent, context)

        assert isinstance(output, AgentOutput)
        assert output.content["answer"] == "The answer is 42"

    @pytest.mark.asyncio
    async def test_execute_validates_output(self, simple_agent: AgentDef) -> None:
        """Test that execute validates output against schema."""

        def mock_handler(agent, prompt, context):
            return {"answer": 42}  # Wrong type - should be string

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"question": "test"}}}

        with pytest.raises(ValidationError, match="wrong type"):
            await executor.execute(simple_agent, context)

    @pytest.mark.asyncio
    async def test_execute_without_schema_skips_validation(
        self, agent_without_output_schema: AgentDef
    ) -> None:
        """Test that execute skips validation when no schema defined."""

        def mock_handler(agent, prompt, context):
            return {"anything": "goes", "here": 123}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {}}}
        output = await executor.execute(agent_without_output_schema, context)

        assert output.content["anything"] == "goes"
        assert output.content["here"] == 123

    @pytest.mark.asyncio
    async def test_execute_renders_system_prompt_passed_to_provider(
        self, agent_with_system_prompt: AgentDef
    ) -> None:
        """Regression test: the executor must render `system_prompt` and update
        the agent before passing it to the provider.

        The Copilot provider forwards `agent.system_prompt` through the native
        system channel. If the executor leaves it as the raw template (with
        unrendered `{{ }}` placeholders), the model sees literal Jinja syntax
        and typically refuses with a "prompt template contains unfilled
        variables" message. This test asserts the agent the provider receives
        has its `system_prompt` fully rendered.
        """
        captured_agents: list[AgentDef] = []

        def mock_handler(agent: AgentDef, prompt: str, context: dict) -> dict:
            captured_agents.append(agent)
            return {"answer": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"topic": "Python", "question": "What is it?"}}}
        await executor.execute(agent_with_system_prompt, context)

        assert len(captured_agents) == 1
        seen_system_prompt = captured_agents[0].system_prompt
        assert seen_system_prompt is not None
        assert "{{" not in seen_system_prompt, (
            f"system_prompt was not rendered before being passed to provider. "
            f"Got: {seen_system_prompt!r}"
        )
        assert "{%" not in seen_system_prompt
        assert "Python" in seen_system_prompt


class TestAgentExecutorPromptRendering:
    """Tests for prompt rendering."""

    @pytest.mark.asyncio
    async def test_render_prompt_with_nested_context(self) -> None:
        """Test rendering prompt with nested context values."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Plan: {{ planner.output.plan }}\nQuestion: {{ workflow.input.question }}",
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {
            "workflow": {"input": {"question": "How?"}},
            "planner": {"output": {"plan": "Step 1, Step 2"}},
        }
        await executor.execute(agent, context)

        # Verify prompt was rendered (via call history)
        call_history = provider.get_call_history()
        assert "Step 1, Step 2" in call_history[0]["prompt"]
        assert "How?" in call_history[0]["prompt"]

    @pytest.mark.asyncio
    async def test_render_prompt_with_json_filter(self) -> None:
        """Test rendering prompt with json filter."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Data: {{ data | json }}",
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"data": {"key": "value", "items": [1, 2, 3]}}
        await executor.execute(agent, context)

        call_history = provider.get_call_history()
        # JSON should be in the prompt
        assert '"key"' in call_history[0]["prompt"]
        assert '"value"' in call_history[0]["prompt"]

    @pytest.mark.asyncio
    async def test_render_prompt_missing_variable_raises(self) -> None:
        """Test that missing template variable raises TemplateError."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Value: {{ missing.variable }}",
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {}

        with pytest.raises(TemplateError, match="Undefined variable"):
            await executor.execute(agent, context)

    def test_render_prompt_helper(self, simple_agent: AgentDef) -> None:
        """Test the render_prompt helper method."""
        provider = CopilotProvider()
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"question": "Test question?"}}}
        rendered = executor.render_prompt(simple_agent, context)

        assert "Test question?" in rendered


class TestAgentExecutorModelRendering:
    """Tests for model field template rendering."""

    @pytest.mark.asyncio
    async def test_model_template_is_rendered(self) -> None:
        """Test that model field with Jinja2 template is resolved."""
        agent = AgentDef(
            name="test",
            model="{{ workflow.input.selected_model }}",
            prompt="Do something",
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"selected_model": "claude-opus-4.6-1m"}}}
        await executor.execute(agent, context)

        call_history = provider.get_call_history()
        assert call_history[0]["model"] == "claude-opus-4.6-1m"

    @pytest.mark.asyncio
    async def test_static_model_is_unchanged(self) -> None:
        """Test that a static model string passes through unchanged."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Do something",
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        await executor.execute(agent, {})

        call_history = provider.get_call_history()
        assert call_history[0]["model"] == "gpt-4"

    @pytest.mark.asyncio
    async def test_model_template_does_not_mutate_original(self) -> None:
        """Test that rendering model creates a copy, not mutating the original."""
        agent = AgentDef(
            name="test",
            model="{{ workflow.input.model_name }}",
            prompt="Do something",
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"model_name": "gpt-5.4"}}}
        await executor.execute(agent, context)

        # Original agent should still have the template
        assert agent.model == "{{ workflow.input.model_name }}"


class TestAgentExecutorReasoningEffortRendering:
    """Tests for templated ``reasoning.effort`` rendering (#262)."""

    @pytest.mark.asyncio
    async def test_templated_effort_is_rendered(self) -> None:
        """A templated reasoning.effort resolves before the provider runs."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(effort="{{ workflow.input.eff }}"),
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["effort"] = agent.reasoning.effort if agent.reasoning else None
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"eff": "xhigh"}}}
        await executor.execute(agent, context)

        # Provider sees the concrete resolved literal, not the template.
        assert captured["effort"] == "xhigh"

    @pytest.mark.asyncio
    async def test_static_effort_is_unchanged(self) -> None:
        """A literal reasoning.effort passes through untouched."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(effort="high"),
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["effort"] = agent.reasoning.effort if agent.reasoning else None
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        await executor.execute(agent, {})
        assert captured["effort"] == "high"

    @pytest.mark.asyncio
    async def test_templated_effort_does_not_mutate_original(self) -> None:
        """Rendering effort copies the agent, leaving the original template."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(effort="{{ workflow.input.eff }}"),
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        executor = AgentExecutor(provider)

        await executor.execute(agent, {"workflow": {"input": {"eff": "low"}}})

        assert agent.reasoning is not None
        assert agent.reasoning.effort == "{{ workflow.input.eff }}"

    @pytest.mark.asyncio
    async def test_effort_resolving_to_invalid_value_raises(self) -> None:
        """A template resolving to a non-enum value raises a clear error."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(effort="{{ workflow.input.eff }}"),
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        executor = AgentExecutor(provider)

        with pytest.raises(ValidationError) as exc_info:
            await executor.execute(agent, {"workflow": {"input": {"eff": "ultra"}}})
        assert "reasoning.effort" in str(exc_info.value)
        assert "ultra" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_effort_template_trailing_newline_is_stripped(self) -> None:
        """A template that renders trailing whitespace still validates."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(effort="{{ workflow.input.eff }}\n"),
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["effort"] = agent.reasoning.effort if agent.reasoning else None
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        await executor.execute(agent, {"workflow": {"input": {"eff": "medium"}}})
        assert captured["effort"] == "medium"

    @pytest.mark.asyncio
    async def test_statement_template_effort_is_rendered(self) -> None:
        """A ``{% %}`` *statement* template (not just a ``{{ }}`` expression)
        resolves through the executor.

        Exercises the ``{%`` detection branch end-to-end, which no prior test
        covered.
        """
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(
                effort="{% if workflow.input.deep %}xhigh{% else %}low{% endif %}"
            ),
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["effort"] = agent.reasoning.effort if agent.reasoning else None
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        await executor.execute(agent, {"workflow": {"input": {"deep": True}}})
        assert captured["effort"] == "xhigh"

    @pytest.mark.asyncio
    async def test_effort_resolving_to_empty_raises(self) -> None:
        """A conditional template with no matching branch resolves to empty.

        The executor fails closed (rather than silently falling back to the
        runtime default) with an actionable message — a deliberate behavior
        choice pinned here.
        """
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            reasoning=ReasoningConfig(effort="{% if workflow.input.deep %}xhigh{% endif %}"),
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        executor = AgentExecutor(provider)

        with pytest.raises(ValidationError) as exc_info:
            await executor.execute(agent, {"workflow": {"input": {"deep": False}}})
        message = str(exc_info.value)
        assert "reasoning.effort" in message
        assert "empty" in message


class TestAgentExecutorContextTierRendering:
    """Tests for templated ``context_tier`` rendering (#262)."""

    @pytest.mark.asyncio
    async def test_templated_context_tier_is_rendered(self) -> None:
        """A templated context_tier resolves before the provider runs."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            context_tier="{{ workflow.input.tier }}",
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["tier"] = agent.context_tier
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        context = {"workflow": {"input": {"tier": "long_context"}}}
        await executor.execute(agent, context)

        assert captured["tier"] == "long_context"

    @pytest.mark.asyncio
    async def test_static_context_tier_is_unchanged(self) -> None:
        """A literal context_tier passes through untouched."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            context_tier="default",
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["tier"] = agent.context_tier
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        await executor.execute(agent, {})
        assert captured["tier"] == "default"

    @pytest.mark.asyncio
    async def test_templated_context_tier_does_not_mutate_original(self) -> None:
        """Rendering context_tier copies the agent, leaving the template."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            context_tier="{{ workflow.input.tier }}",
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        executor = AgentExecutor(provider)

        await executor.execute(agent, {"workflow": {"input": {"tier": "default"}}})

        assert agent.context_tier == "{{ workflow.input.tier }}"

    @pytest.mark.asyncio
    async def test_context_tier_resolving_to_invalid_value_raises(self) -> None:
        """A template resolving to a non-enum value raises a clear error."""
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            context_tier="{{ workflow.input.tier }}",
        )

        provider = CopilotProvider(mock_handler=lambda a, p, c: {"result": "ok"})
        executor = AgentExecutor(provider)

        with pytest.raises(ValidationError) as exc_info:
            await executor.execute(agent, {"workflow": {"input": {"tier": "huge"}}})
        assert "context_tier" in str(exc_info.value)
        assert "huge" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_statement_template_context_tier_is_rendered(self) -> None:
        """A ``{% %}`` statement template resolves through the executor for
        ``context_tier`` too.

        The tier path is the riskier one — Copilot forwards the resolved value
        to the SDK unvalidated — so its ``{%`` branch is covered explicitly.
        """
        agent = AgentDef(
            name="test",
            prompt="Do something",
            output=None,
            context_tier="{% if workflow.input.big %}long_context{% else %}default{% endif %}",
        )

        captured: dict[str, object] = {}

        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured["tier"] = agent.context_tier
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        await executor.execute(agent, {"workflow": {"input": {"big": True}}})
        assert captured["tier"] == "long_context"


class TestAgentExecutorWithTools:
    """Tests for agent execution with tools."""

    @pytest.mark.asyncio
    async def test_execute_passes_resolved_tools_to_provider(self) -> None:
        """Test that resolved tools are passed to the provider."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Use tools",
            tools=["web_search", "calculator"],  # Subset of workflow tools
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        # Workflow has these tools defined
        executor = AgentExecutor(provider, workflow_tools=["web_search", "calculator", "file_read"])

        await executor.execute(agent, {})

        call_history = provider.get_call_history()
        # Agent should get only the tools it requested (subset of workflow tools)
        assert call_history[0]["tools"] == ["web_search", "calculator"]

    @pytest.mark.asyncio
    async def test_execute_with_no_agent_tools_gets_all_workflow_tools(self) -> None:
        """Test execution with no agent tools specified gets all workflow tools."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="All tools",
            tools=None,  # None = all workflow tools
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider, workflow_tools=["web_search", "file_read"])

        await executor.execute(agent, {})

        call_history = provider.get_call_history()
        # Agent should get all workflow tools
        assert call_history[0]["tools"] == ["web_search", "file_read"]

    @pytest.mark.asyncio
    async def test_execute_with_empty_tools_gets_no_tools(self) -> None:
        """Test execution with empty tools list gets no tools."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="No tools allowed",
            tools=[],  # Empty = no tools
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider, workflow_tools=["web_search", "file_read"])

        await executor.execute(agent, {})

        call_history = provider.get_call_history()
        # Agent should get no tools
        assert call_history[0]["tools"] == []

    @pytest.mark.asyncio
    async def test_execute_with_no_workflow_tools(self) -> None:
        """Test execution when workflow has no tools defined."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="No workflow tools",
            tools=None,  # None = all workflow tools (which is empty)
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)  # No workflow_tools specified

        await executor.execute(agent, {})

        call_history = provider.get_call_history()
        # Agent should get empty list when workflow has no tools
        assert call_history[0]["tools"] == []

    @pytest.mark.asyncio
    async def test_execute_with_unknown_tools_raises_error(self) -> None:
        """Test that agent specifying unknown tools raises ValidationError."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Unknown tools",
            tools=["unknown_tool", "web_search"],  # unknown_tool not in workflow
            output=None,
        )

        def mock_handler(agent, prompt, context):
            return {"result": "ok"}

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider, workflow_tools=["web_search", "file_read"])

        with pytest.raises(ValidationError, match="unknown tools"):
            await executor.execute(agent, {})


class TestResolveAgentTools:
    """Tests for the resolve_agent_tools function."""

    def test_none_agent_tools_returns_all_workflow_tools(self) -> None:
        """Test that None agent tools returns all workflow tools."""
        workflow_tools = ["tool_a", "tool_b", "tool_c"]
        result = resolve_agent_tools(None, workflow_tools)
        assert result == ["tool_a", "tool_b", "tool_c"]

    def test_none_agent_tools_returns_copy(self) -> None:
        """Test that returned list is a copy, not the original."""
        workflow_tools = ["tool_a", "tool_b"]
        result = resolve_agent_tools(None, workflow_tools)
        result.append("tool_c")
        assert workflow_tools == ["tool_a", "tool_b"]

    def test_empty_agent_tools_returns_empty_list(self) -> None:
        """Test that empty agent tools returns empty list."""
        workflow_tools = ["tool_a", "tool_b", "tool_c"]
        result = resolve_agent_tools([], workflow_tools)
        assert result == []

    def test_subset_agent_tools_returns_subset(self) -> None:
        """Test that subset of tools is returned correctly."""
        workflow_tools = ["tool_a", "tool_b", "tool_c"]
        agent_tools = ["tool_a", "tool_c"]
        result = resolve_agent_tools(agent_tools, workflow_tools)
        assert result == ["tool_a", "tool_c"]

    def test_subset_agent_tools_returns_copy(self) -> None:
        """Test that returned subset is a copy, not the original."""
        workflow_tools = ["tool_a", "tool_b", "tool_c"]
        agent_tools = ["tool_a", "tool_b"]
        result = resolve_agent_tools(agent_tools, workflow_tools)
        result.append("tool_c")
        assert agent_tools == ["tool_a", "tool_b"]

    def test_unknown_tools_raises_validation_error(self) -> None:
        """Test that unknown tools raise ValidationError."""
        workflow_tools = ["tool_a", "tool_b"]
        agent_tools = ["tool_a", "unknown_tool"]

        with pytest.raises(ValidationError, match="unknown tools"):
            resolve_agent_tools(agent_tools, workflow_tools)

    def test_multiple_unknown_tools_lists_all(self) -> None:
        """Test that multiple unknown tools are all listed in error."""
        workflow_tools = ["tool_a"]
        agent_tools = ["tool_b", "tool_c"]

        with pytest.raises(ValidationError) as exc_info:
            resolve_agent_tools(agent_tools, workflow_tools)

        error_msg = str(exc_info.value)
        assert "tool_b" in error_msg
        assert "tool_c" in error_msg

    def test_unknown_tools_shows_available_tools_in_suggestion(self) -> None:
        """Test that error suggestion includes available tools."""
        workflow_tools = ["web_search", "file_read"]
        agent_tools = ["unknown"]

        with pytest.raises(ValidationError) as exc_info:
            resolve_agent_tools(agent_tools, workflow_tools)

        # Check suggestion includes available tools
        assert exc_info.value.suggestion is not None
        assert "file_read" in exc_info.value.suggestion
        assert "web_search" in exc_info.value.suggestion

    def test_empty_workflow_tools_with_none_agent_tools(self) -> None:
        """Test that empty workflow tools with None agent tools returns empty."""
        workflow_tools: list[str] = []
        result = resolve_agent_tools(None, workflow_tools)
        assert result == []

    def test_empty_workflow_tools_with_agent_tools_raises(self) -> None:
        """Test that agent tools with empty workflow tools raises error."""
        workflow_tools: list[str] = []
        agent_tools = ["tool_a"]

        with pytest.raises(ValidationError, match="unknown tools"):
            resolve_agent_tools(agent_tools, workflow_tools)

    def test_all_workflow_tools_as_agent_subset(self) -> None:
        """Test requesting all workflow tools as explicit subset works."""
        workflow_tools = ["tool_a", "tool_b"]
        agent_tools = ["tool_a", "tool_b"]
        result = resolve_agent_tools(agent_tools, workflow_tools)
        assert result == ["tool_a", "tool_b"]


class TestAgentExecutorOutputHandling:
    """Tests for output handling edge cases."""

    @pytest.mark.asyncio
    async def test_missing_output_field_raises(self) -> None:
        """Test that missing required output field raises ValidationError."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Test",
            output={
                "required_field": OutputField(type="string"),
                "another_field": OutputField(type="number"),
            },
        )

        def mock_handler(agent, prompt, context):
            return {"required_field": "value"}  # Missing another_field

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        with pytest.raises(ValidationError, match="Missing required output field"):
            await executor.execute(agent, {})

    @pytest.mark.asyncio
    async def test_output_with_multiple_types(self) -> None:
        """Test validation of output with multiple field types."""
        agent = AgentDef(
            name="test",
            model="gpt-4",
            prompt="Test",
            output={
                "text": OutputField(type="string"),
                "count": OutputField(type="number"),
                "active": OutputField(type="boolean"),
                "items": OutputField(type="array"),
                "meta": OutputField(type="object"),
            },
        )

        def mock_handler(agent, prompt, context):
            return {
                "text": "hello",
                "count": 42,
                "active": True,
                "items": [1, 2, 3],
                "meta": {"key": "value"},
            }

        provider = CopilotProvider(mock_handler=mock_handler)
        executor = AgentExecutor(provider)

        output = await executor.execute(agent, {})

        assert output.content["text"] == "hello"
        assert output.content["count"] == 42
        assert output.content["active"] is True
        assert output.content["items"] == [1, 2, 3]
        assert output.content["meta"] == {"key": "value"}


class _StubProvider(AgentProvider, abstract=True):
    """Minimal provider that declares no ``CAPABILITIES`` of its own."""

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: Any = None,
    ) -> AgentOutput:
        return AgentOutput(content={"answer": "ok"}, raw_response="")

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class TestSettingsDirCapabilityRejection:
    """``capabilities.settings_dir=False`` must hold at run time too.

    ``conductor run`` never calls the static validator, and the engine
    renders, absolutizes and existence-checks the directory for *every*
    provider -- so an author saw the field processed and then handed to a
    provider that never reads it. The agent answered from whatever
    conventions its cwd supplied and the run exited 0, which is the
    silent-wrong-answer case the capability exists to prevent. Mirrors
    :class:`TestSessionKeyCapabilityRejection`, and the four ``_reject_*``
    helpers that exist for the same reason.
    """

    @staticmethod
    def _agent(tmp_path) -> AgentDef:
        return AgentDef(name="review", prompt="hi", settings_dir=str(tmp_path))

    @staticmethod
    def _copilot(calls: list[str] | None = None) -> CopilotProvider:
        def mock_handler(agent, prompt, context):
            if calls is not None:
                calls.append(agent.name)
            return {"answer": "x"}

        return CopilotProvider(mock_handler=mock_handler)

    @pytest.mark.asyncio
    async def test_provider_that_cannot_apply_it_is_refused(self, tmp_path) -> None:
        assert CopilotProvider.CAPABILITIES.settings_dir is False

        with pytest.raises(ExecutionError) as exc_info:
            await AgentExecutor(self._copilot()).execute(self._agent(tmp_path), {})

        assert "does not apply it" in str(exc_info.value)
        assert exc_info.value.agent_name == "review"

    @pytest.mark.asyncio
    async def test_the_refusal_precedes_the_provider_call(self, tmp_path) -> None:
        """An answer from the wrong repository's conventions is worse than none."""
        calls: list[str] = []
        with pytest.raises(ExecutionError):
            await AgentExecutor(self._copilot(calls)).execute(self._agent(tmp_path), {})

        assert calls == []

    @pytest.mark.asyncio
    async def test_an_agent_without_settings_dir_is_untouched(self) -> None:
        output = await AgentExecutor(self._copilot()).execute(
            AgentDef(name="review", prompt="hi"), {}
        )

        assert output.content == {"answer": "x"}


_PROVIDERS_WITHOUT_CONTINUITY = tuple(
    name for name in known_provider_names() if not get_capabilities(name).session_continuity
)


class TestSessionKeyCapabilityRejection:
    """``capabilities.session_continuity=False`` must hold at run time too.

    ``conductor run`` never calls the static validator, so without this the
    declaration was enforced in one command and quietly contradicted in the
    other: a ``session_key`` on openai / claude / hermes / aca simply started a
    fresh session every execution, discarding exactly the context the key was
    written to keep, with nothing in the output to show for it.

    The refusal is checked for every provider that declares
    ``session_continuity=False``, so a provider that gains or loses the
    capability is covered without editing this list.
    """

    _KEYED = AgentDef(name="analyze", prompt="hi", session_key="investigation")

    @staticmethod
    def _without_continuity(provider_name: str, calls: list[str] | None = None) -> AgentProvider:
        """A stub carrying ``provider_name``'s real declared capabilities."""

        class _Declared(_StubProvider, abstract=True):
            CAPABILITIES = get_capabilities(provider_name)

            async def execute(self, agent, context, rendered_prompt, *args, **kwargs):  # type: ignore[no-untyped-def]
                if calls is not None:
                    calls.append(agent.name)
                return AgentOutput(content={"answer": "x"}, raw_response="")

        return _Declared()

    def test_only_copilot_and_claude_agent_sdk_continue_sessions(self) -> None:
        continuing = {
            name for name in known_provider_names() if get_capabilities(name).session_continuity
        }
        assert continuing == {"copilot", "claude-agent-sdk"}
        assert set(_PROVIDERS_WITHOUT_CONTINUITY) == {"openai", "claude", "hermes", "aca"}

    @staticmethod
    def _copilot(calls: list[str] | None = None) -> CopilotProvider:
        def mock_handler(agent, prompt, context):
            if calls is not None:
                calls.append(agent.name)
            return {"answer": "x"}

        return CopilotProvider(mock_handler=mock_handler)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_name", _PROVIDERS_WITHOUT_CONTINUITY)
    async def test_provider_without_continuity_is_refused(self, provider_name: str) -> None:
        assert get_capabilities(provider_name).session_continuity is False

        with pytest.raises(ExecutionError) as exc_info:
            await AgentExecutor(self._without_continuity(provider_name)).execute(self._KEYED, {})

        assert "does not support session continuity" in str(exc_info.value)
        assert exc_info.value.agent_name == "analyze"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_name", _PROVIDERS_WITHOUT_CONTINUITY)
    async def test_the_refusal_precedes_the_provider_call(self, provider_name: str) -> None:
        """Nothing is learned from spending a model call on a request the
        provider was always going to answer without the session."""
        calls: list[str] = []
        with pytest.raises(ExecutionError):
            await AgentExecutor(self._without_continuity(provider_name, calls)).execute(
                self._KEYED, {}
            )

        assert calls == []

    @pytest.mark.asyncio
    async def test_the_suggestion_names_the_providers_that_continue_sessions(self) -> None:
        with pytest.raises(ExecutionError) as exc_info:
            await AgentExecutor(self._without_continuity("claude")).execute(self._KEYED, {})

        suggestion = exc_info.value.suggestion or ""
        assert "copilot" in suggestion
        assert "claude-agent-sdk" in suggestion

    @pytest.mark.asyncio
    async def test_an_agent_without_a_key_is_untouched(self) -> None:
        output = await AgentExecutor(self._copilot()).execute(
            AgentDef(name="analyze", prompt="hi"), {}
        )
        assert output.content == {"answer": "x"}

    @pytest.mark.asyncio
    async def test_a_provider_declaring_continuity_is_allowed(self) -> None:
        class _Continuity(_StubProvider, abstract=True):
            CAPABILITIES = CopilotProvider.CAPABILITIES.model_copy(
                update={"session_continuity": True}
            )

        output = await AgentExecutor(_Continuity()).execute(self._KEYED, {})
        assert output.content == {"answer": "ok"}

    @pytest.mark.asyncio
    async def test_a_provider_without_capabilities_is_left_alone(self) -> None:
        """Test fakes declare ``abstract=True`` and have no CAPABILITIES. A
        real provider cannot reach this branch: ``__init_subclass__`` raises at
        import time unless a concrete subclass declares one.
        """
        output = await AgentExecutor(_StubProvider()).execute(self._KEYED, {})
        assert output.content == {"answer": "ok"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("provider_name", _PROVIDERS_WITHOUT_CONTINUITY)
    async def test_the_static_and_runtime_checks_agree(self, provider_name: str) -> None:
        """Both paths must reject the same workflow, or a user hits one and not
        the other — the disagreement this check exists to close.
        """
        keyed = self._KEYED.model_copy(update={"provider": provider_name})
        config = WorkflowConfig(
            workflow=WorkflowDef(name="w", entry_point="analyze"),
            agents=[keyed],
        )
        with pytest.raises(ConfigurationError, match="does not support session continuity"):
            validate_workflow_config(config)
        with pytest.raises(ExecutionError, match="does not support session continuity"):
            await AgentExecutor(self._without_continuity(provider_name)).execute(keyed, {})


class _NonDictContentProvider:
    """Minimal provider stub returning a non-dict ``AgentOutput.content``.

    Exercises the ``AgentExecutor`` reconstruction path (issue #412): when
    ``output.content`` isn't a dict, the executor must rebuild the
    ``AgentOutput`` via ``dataclasses.replace`` so usage fields (including
    ``last_call_input_tokens``) survive rather than being dropped.
    """

    def __init__(self, output: AgentOutput) -> None:
        self._output = output

    async def execute(self, agent, context, rendered_prompt, tools=None, **kwargs):  # type: ignore[no-untyped-def]
        return self._output

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class TestAgentExecutorNonDictContentPreservesUsage:
    """Issue #412: a provider returning non-dict content still yields an
    AgentOutput retaining all usage fields via dataclasses.replace."""

    @pytest.mark.asyncio
    async def test_scalar_content_without_raw_response_preserves_usage(self) -> None:
        agent = AgentDef(name="test", model="gpt-4", prompt="Test", output=None)
        raw_output = AgentOutput(
            content=42,
            raw_response=None,
            tokens_used=150,
            input_tokens=100,
            output_tokens=50,
            last_call_input_tokens=80,
            model="gpt-4",
        )
        provider = _NonDictContentProvider(raw_output)
        executor = AgentExecutor(provider)

        output = await executor.execute(agent, {})

        assert output.content == {"result": 42}
        assert output.input_tokens == 100
        assert output.output_tokens == 50
        assert output.last_call_input_tokens == 80
        assert output.tokens_used == 150
        assert output.model == "gpt-4"

    @pytest.mark.asyncio
    async def test_string_raw_response_parsed_as_json_preserves_usage(self) -> None:
        agent = AgentDef(name="test", model="gpt-4", prompt="Test", output=None)
        raw_output = AgentOutput(
            content="not a dict",
            raw_response='{"parsed": true}',
            tokens_used=90,
            input_tokens=60,
            output_tokens=30,
            last_call_input_tokens=45,
            model="gpt-4",
        )
        provider = _NonDictContentProvider(raw_output)
        executor = AgentExecutor(provider)

        output = await executor.execute(agent, {})

        assert output.content == {"parsed": True}
        assert output.input_tokens == 60
        assert output.output_tokens == 30
        assert output.last_call_input_tokens == 45
        assert output.tokens_used == 90


class TestContinuationState:
    """Continuation state may only discard the rendered prompt when the
    provider declares it can resume that state (``supports_continuation``)."""

    @pytest.mark.asyncio
    async def test_continuation_rejected_when_provider_cannot_resume(self) -> None:
        # Requirement: a provider handed continuation state it cannot resume
        # must fail loudly — continuing would send the model only the
        # follow-up turn, with no task prompt and no history.
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"answer": "x"})
        executor = AgentExecutor(provider)
        agent = AgentDef(name="test", model="gpt-4", prompt="Do work", output=None)

        with pytest.raises(ExecutionError, match="cannot resume"):
            await executor.execute(
                agent, {}, guidance_section="## Validation feedback", continuation_state=["turn"]
            )

    @pytest.mark.asyncio
    async def test_continuation_sends_only_the_follow_up_turn(self) -> None:
        # Requirement: on the continuation path the prompt template, the
        # workspace-instructions preamble and the guidance append are all
        # skipped — the provider-held conversation already contains them, so
        # the follow-up turn is the entire prompt.
        captured: dict[str, Any] = {}

        class _CapableProvider(CopilotProvider, abstract=True):
            @property
            def supports_continuation(self) -> bool:
                return True

        provider = _CapableProvider(mock_handler=lambda a, p, c: {})

        async def exec_fn(
            *, agent: AgentDef, rendered_prompt: str, continuation_state: Any = None, **kw: Any
        ) -> AgentOutput:
            captured["prompt"] = rendered_prompt
            captured["state"] = continuation_state
            return AgentOutput(content={"result": "ok"}, raw_response="")

        provider.execute = exec_fn  # type: ignore[method-assign]
        executor = AgentExecutor(provider, instructions_preamble="WORKSPACE INSTRUCTIONS\n")
        agent = AgentDef(
            name="test", model="gpt-4", prompt="Do {{ workflow.input.x }}", output=None
        )
        sentinel = object()
        emitted: list[dict[str, Any]] = []

        await executor.execute(
            agent,
            {"workflow": {"input": {"x": "things"}}},
            guidance_section="FEEDBACK",
            continuation_state=sentinel,
            event_callback=lambda t, d: emitted.append(d) if t == "agent_prompt_rendered" else None,
        )

        assert captured["prompt"] == "FEEDBACK"
        assert captured["state"] is sentinel
        # The rendered-prompt event is tagged so the dashboard appends the
        # follow-up turn to the original prompt instead of replacing it.
        assert emitted == [
            {"rendered_prompt": "FEEDBACK", "context_keys": ["workflow"], "continuation": True}
        ]

    def test_continuation_support_is_declared_only_by_conversation_providers(self) -> None:
        # Requirement: only providers able to resume a completed conversation
        # override the base declaration; everyone else inherits False.
        from conductor.providers.aca import AcaRuntimeProvider
        from conductor.providers.claude import ClaudeProvider
        from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider
        from conductor.providers.hermes import HermesProvider
        from conductor.providers.openai import OpenAIProvider

        assert ClaudeProvider.supports_continuation is not AgentProvider.supports_continuation
        assert OpenAIProvider.supports_continuation is not AgentProvider.supports_continuation
        assert HermesProvider.supports_continuation is not AgentProvider.supports_continuation
        for cls in (CopilotProvider, AcaRuntimeProvider, ClaudeAgentSdkProvider):
            assert cls.supports_continuation is AgentProvider.supports_continuation
        assert CopilotProvider(mock_handler=lambda a, p, c: {}).supports_continuation is False


class TestRoutingPreferences:
    """Copilot ``fusion_tier`` / ``auto_tier`` on the execution path."""

    @staticmethod
    def _copilot(captured: list[AgentDef], **kwargs: Any) -> CopilotProvider:
        def mock_handler(agent, prompt, context):  # noqa: ANN001, ANN202
            captured.append(agent)
            return {"result": "ok"}

        return CopilotProvider(mock_handler=mock_handler, **kwargs)

    @pytest.mark.asyncio
    async def test_templated_tiers_render_on_a_copy(self) -> None:
        # Requirement: templates render with context and never mutate the definition.
        captured: list[AgentDef] = []
        executor = AgentExecutor(self._copilot(captured))
        fusion = AgentDef(
            name="fusion", prompt="p", model="fusion", fusion_tier="{{ workflow.input.tier }}"
        )
        auto = AgentDef(
            name="auto", prompt="p", model="auto", auto_tier="{{ workflow.input.route }}"
        )
        context = {"workflow": {"input": {"tier": "max", "route": " premium-v2 "}}}

        await executor.execute(fusion, context)
        await executor.execute(auto, context)

        assert [agent.fusion_tier for agent in captured] == ["max", None]
        assert captured[1].auto_tier == "premium-v2"
        assert fusion.fusion_tier == "{{ workflow.input.tier }}"
        assert auto.auto_tier == "{{ workflow.input.route }}"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("field", "value", "message"),
        [
            ("fusion_tier", "ultra", "not a valid value"),
            ("fusion_tier", "", "empty value"),
            ("auto_tier", "  ", "empty value"),
        ],
    )
    async def test_bad_rendered_tier_is_refused(self, field: str, value: str, message: str) -> None:
        captured: list[AgentDef] = []
        model = "fusion" if field == "fusion_tier" else "auto"
        agent = AgentDef(name="a", prompt="p", model=model, **{field: "{{ workflow.input.v }}"})

        with pytest.raises(ValidationError, match=message):
            await AgentExecutor(self._copilot(captured)).execute(
                agent, {"workflow": {"input": {"v": value}}}
            )
        assert captured == []

    @pytest.mark.asyncio
    async def test_incompatible_model_is_refused_before_the_provider(self) -> None:
        # Requirement: conductor run enforces what conductor validate reports.
        captured: list[AgentDef] = []
        agent = AgentDef(name="a", prompt="p", model="gpt-5", fusion_tier="high")

        with pytest.raises(ValidationError, match="fusion_tier requires model"):
            await AgentExecutor(self._copilot(captured)).execute(agent, {})
        assert captured == []

    @pytest.mark.asyncio
    async def test_templated_model_is_checked_after_rendering(self) -> None:
        captured: list[AgentDef] = []
        agent = AgentDef(
            name="a", prompt="p", model="{{ workflow.input.model }}", auto_tier="efficiency"
        )
        executor = AgentExecutor(self._copilot(captured))

        await executor.execute(agent, {"workflow": {"input": {"model": "auto"}}})
        with pytest.raises(ValidationError, match="auto_tier requires model"):
            await executor.execute(agent, {"workflow": {"input": {"model": "gpt-5"}}})
        assert len(captured) == 1

    @pytest.mark.asyncio
    async def test_provider_default_model_satisfies_the_preference(self) -> None:
        captured: list[AgentDef] = []
        agent = AgentDef(name="a", prompt="p", fusion_tier="standard")

        await AgentExecutor(self._copilot(captured, model="fusion")).execute(agent, {})

        assert captured[0].fusion_tier == "standard"

    @pytest.mark.asyncio
    async def test_provider_without_capability_is_refused(self) -> None:
        provider = ClaudeProvider(api_key="test-key")
        assert provider.CAPABILITIES.native_routing_preferences is False
        agent = AgentDef(name="a", prompt="p", model="auto", auto_tier="efficiency")

        with pytest.raises(ExecutionError, match="native_routing_preferences=False"):
            await AgentExecutor(provider).execute(agent, {})

    def test_realm_spec_carries_effective_local_preference(self) -> None:
        # Requirement: Docker/ACA realms receive the same resolved preference as
        # the host provider would send.
        executor = AgentExecutor(
            CopilotProvider(mock_handler=lambda *_: {}, default_fusion_tier="high")
        )

        inherited = executor.build_realm_spec(AgentDef(name="a", model="fusion"), "p", {})
        replaced = executor.build_realm_spec(
            AgentDef(name="b", model="auto", auto_tier="efficiency"), "p", {}
        )
        unmatched = executor.build_realm_spec(AgentDef(name="c", model="gpt-5"), "p", {})

        assert (inherited.fusion_tier, inherited.auto_tier) == ("high", None)
        assert (replaced.fusion_tier, replaced.auto_tier) == (None, "efficiency")
        assert (unmatched.fusion_tier, unmatched.auto_tier) == (None, None)

    @pytest.mark.parametrize(("provider_type", "expected"), [("copilot", "max"), ("openai", None)])
    def test_realm_spec_uses_remote_runtime_defaults(
        self, provider_type: str, expected: str | None
    ) -> None:
        from conductor.config.schema import RuntimeConfig

        executor = AgentExecutor(
            None,
            remote_provider_type=provider_type,  # type: ignore[arg-type]
            remote_runtime=RuntimeConfig(default_model="fusion", default_fusion_tier="max"),
        )

        spec = executor.build_realm_spec(AgentDef(name="a", prompt="p"), "p", {})

        assert spec.model == "fusion"
        assert spec.fusion_tier == expected


class _RawProvider(AgentProvider, abstract=True):
    """Returns a fixed non-dict response so the executor must parse it."""

    def __init__(self, raw: str, *, partial: bool = False) -> None:
        super().__init__()
        self._raw = raw
        self._partial = partial

    async def execute(self, agent: AgentDef, *args: Any, **kwargs: Any) -> AgentOutput:
        return AgentOutput(content=None, raw_response=self._raw, partial=self._partial)  # type: ignore[arg-type]

    async def validate_connection(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class TestFinalResponseFailureClassification:
    """Final parse/schema failures are classified for ``on_failure`` (issue #698)."""

    @pytest.mark.asyncio
    async def test_schema_backstop_is_schema_error(self, simple_agent: AgentDef) -> None:
        from conductor.exceptions import failure_kind_of

        provider = CopilotProvider(mock_handler=lambda *_: {"answer": 42})
        with pytest.raises(ValidationError) as exc_info:
            await AgentExecutor(provider).execute(
                simple_agent, {"workflow": {"input": {"question": "q"}}}
            )
        assert failure_kind_of(exc_info.value) == "schema_error"
        assert "wrong type" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_unparseable_final_response_is_parse_error(self, simple_agent: AgentDef) -> None:
        from conductor.exceptions import failure_kind_of

        with pytest.raises(ValidationError) as exc_info:
            await AgentExecutor(_RawProvider("not json at all")).execute(
                simple_agent, {"workflow": {"input": {"question": "q"}}}
            )
        assert failure_kind_of(exc_info.value) == "parse_error"

    @pytest.mark.asyncio
    async def test_partial_parse_failure_is_unclassified(self, simple_agent: AgentDef) -> None:
        from conductor.exceptions import failure_kind_of

        with pytest.raises(ValidationError) as exc_info:
            await AgentExecutor(_RawProvider("not json", partial=True)).execute(
                simple_agent, {"workflow": {"input": {"question": "q"}}}
            )
        assert failure_kind_of(exc_info.value) is None

    @pytest.mark.asyncio
    async def test_configuration_error_is_unclassified(self) -> None:
        from conductor.exceptions import failure_kind_of

        agent = AgentDef(name="t", model="gpt-4", prompt="x", tools=["unknown_tool"])
        provider = CopilotProvider(mock_handler=lambda *_: {"result": "ok"})
        with pytest.raises(ValidationError) as exc_info:
            await AgentExecutor(provider, workflow_tools=[]).execute(agent, {})
        assert failure_kind_of(exc_info.value) is None


class _ScopeRecordingProvider(_StubProvider, abstract=True):
    """Records the recovery identity visible during each provider call."""

    def __init__(self, gate: asyncio.Event | None = None) -> None:
        self.seen: list[tuple[str, Any]] = []
        self._gate = gate

    async def execute(
        self, agent: AgentDef, context: dict[str, Any], rendered_prompt: str, **_: Any
    ):  # type: ignore[override]
        from conductor.session_resume import current_invocation

        if self._gate is not None:
            await self._gate.wait()
        self.seen.append((rendered_prompt, current_invocation()))
        return AgentOutput(content={"answer": "ok"}, raw_response="")


class TestRecoveryInvocationScope:
    """The engine's invocation identity reaches only the provider call (#722)."""

    @staticmethod
    def _identity(step: str) -> Any:
        from conductor.session_resume import InvocationIdentity

        return InvocationIdentity(workflow="wf", generation=1, step=step, iteration=2)

    async def test_identity_reaches_the_provider_after_rendering(self) -> None:
        from conductor.session_resume import current_invocation

        provider = _ScopeRecordingProvider()
        executor = AgentExecutor(provider)
        agent = AgentDef(name="writer", prompt="Write about {{ workflow.input.topic }}")
        identity = self._identity("writer")

        await executor.execute(
            agent, {"workflow": {"input": {"topic": "tides"}}}, recovery_invocation=identity
        )

        ((prompt, seen),) = provider.seen
        assert seen == identity
        # Engine-internal metadata is never rendered into the prompt.
        assert prompt == "Write about tides"
        assert "generation" not in prompt and "iteration" not in prompt
        assert current_invocation() is None

    async def test_identity_does_not_leak_to_later_or_concurrent_calls(self) -> None:
        gate = asyncio.Event()
        provider = _ScopeRecordingProvider(gate)
        executor = AgentExecutor(provider)
        scoped = AgentDef(name="scoped", prompt="scoped")
        unscoped = AgentDef(name="unscoped", prompt="unscoped")
        identity = self._identity("scoped")

        first = asyncio.create_task(executor.execute(scoped, {}, recovery_invocation=identity))
        second = asyncio.create_task(executor.execute(unscoped, {}))
        await asyncio.sleep(0)
        gate.set()
        await asyncio.gather(first, second)
        await executor.execute(unscoped, {})

        assert sorted(provider.seen, key=lambda item: item[0]) == [
            ("scoped", identity),
            ("unscoped", None),
            ("unscoped", None),
        ]

    async def test_identity_is_reset_when_the_provider_raises(self) -> None:
        from conductor.session_resume import current_invocation

        class _Failing(_StubProvider, abstract=True):
            async def execute(self, *args: Any, **kwargs: Any) -> AgentOutput:  # type: ignore[override]
                raise RuntimeError("boom")

        executor = AgentExecutor(_Failing())
        with pytest.raises(RuntimeError, match="boom"):
            await executor.execute(
                AgentDef(name="a", prompt="p"), {}, recovery_invocation=self._identity("a")
            )
        assert current_invocation() is None
