"""Tests for budget enforcement.

Tests cover the graduation path:
1. No budget set (default) — no tracking, no warnings, no errors.
2. Budget set in audit mode — event emitted on overshoot, workflow continues.
3. Budget set in enforce mode — event emitted, workflow stops with BudgetExceededError.
4. LimitEnforcer.check_budget() unit tests (BudgetCheckResult, re-emission, repeated calls).
5. Schema validation for budget fields.
"""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest
from pydantic import ValidationError as PydanticValidationError

from conductor import redaction
from conductor.config.schema import (
    AgentDef,
    LimitsConfig,
    OutputField,
    ParallelGroup,
    RouteDef,
    RuntimeConfig,
    WorkflowConfig,
    WorkflowDef,
    WorkflowStepDef,
)
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEventEmitter
from conductor.exceptions import BudgetExceededError
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider
from conductor.redaction import REDACTED_MARKER, RunRedactor

# ---------------------------------------------------------------------------
# Schema / Config Tests
# ---------------------------------------------------------------------------


class TestBudgetSchema:
    """Test LimitsConfig budget fields."""

    def test_default_no_budget(self) -> None:
        """No budget by default — graduation step 0."""
        limits = LimitsConfig()
        assert limits.budget_usd is None
        assert limits.budget_mode == "audit"

    def test_budget_usd_set(self) -> None:
        limits = LimitsConfig(budget_usd=5.0)
        assert limits.budget_usd == 5.0
        assert limits.budget_mode == "audit"

    def test_budget_enforce_mode(self) -> None:
        limits = LimitsConfig(budget_usd=5.0, budget_mode="enforce")
        assert limits.budget_usd == 5.0
        assert limits.budget_mode == "enforce"

    def test_budget_usd_zero_rejected(self) -> None:
        """Zero budget is rejected: a $0 limit would trip after the first token."""
        with pytest.raises(PydanticValidationError):
            LimitsConfig(budget_usd=0.0)

    def test_budget_usd_negative_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            LimitsConfig(budget_usd=-1.0)

    def test_budget_mode_invalid_rejected(self) -> None:
        with pytest.raises(PydanticValidationError):
            LimitsConfig(budget_mode="invalid")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# LimitEnforcer Unit Tests
# ---------------------------------------------------------------------------


class TestLimitEnforcerBudget:
    """Unit tests for LimitEnforcer.check_budget()."""

    def test_no_budget_set_returns_not_exceeded(self) -> None:
        """When budget_usd is None, check_budget always returns not-exceeded."""
        enforcer = LimitEnforcer()
        result = enforcer.check_budget(100.0)
        assert result.exceeded is False
        assert result.should_emit is False
        assert result.budget_usd is None
        assert result.spent_usd == 100.0

    def test_under_budget_returns_not_exceeded(self) -> None:
        enforcer = LimitEnforcer(budget_usd=10.0)
        result = enforcer.check_budget(5.0)
        assert result.exceeded is False
        assert result.should_emit is False
        assert result.budget_usd == 10.0
        assert result.spent_usd == 5.0

    def test_at_budget_returns_not_exceeded(self) -> None:
        """Exactly at budget is not exceeded (> not >=)."""
        enforcer = LimitEnforcer(budget_usd=10.0)
        result = enforcer.check_budget(10.0)
        assert result.exceeded is False
        assert result.should_emit is False

    def test_over_budget_returns_exceeded_first_time(self) -> None:
        enforcer = LimitEnforcer(budget_usd=10.0)
        result = enforcer.check_budget(10.01)
        assert result.exceeded is True
        assert result.should_emit is True
        assert result.budget_usd == 10.0
        assert result.spent_usd == 10.01

    def test_over_budget_small_growth_does_not_re_emit(self) -> None:
        """After first overshoot, a small extra spend does not re-emit."""
        enforcer = LimitEnforcer(budget_usd=10.0)
        first = enforcer.check_budget(10.01)
        assert first.should_emit is True
        # Still over budget, but not by another full $10 increment.
        second = enforcer.check_budget(15.0)
        assert second.exceeded is True
        assert second.should_emit is False

    def test_over_budget_re_emits_per_budget_increment(self) -> None:
        """Crossing another full budget increment re-arms emission."""
        enforcer = LimitEnforcer(budget_usd=10.0)
        first = enforcer.check_budget(10.01)
        assert first.should_emit is True
        # Spend has now climbed past another full $10 beyond the last emission.
        third = enforcer.check_budget(20.02)
        assert third.exceeded is True
        assert third.should_emit is True

    def test_budget_mode_stored(self) -> None:
        enforcer = LimitEnforcer(budget_usd=5.0, budget_mode="enforce")
        assert enforcer.budget_mode == "enforce"

    def test_default_budget_mode_is_audit(self) -> None:
        enforcer = LimitEnforcer(budget_usd=5.0)
        assert enforcer.budget_mode == "audit"

    def test_from_dict_applies_budget_from_config(self) -> None:
        """from_dict sources budget from the current config (fresh window)."""
        enforcer = LimitEnforcer(budget_usd=10.0, budget_mode="enforce")
        # Simulate having emitted during the original run.
        enforcer.check_budget(10.01)
        data = enforcer.to_dict()

        restored = LimitEnforcer.from_dict(
            data,
            timeout_seconds=None,
            budget_usd=3.0,
            budget_mode="audit",
        )
        # Budget comes from the supplied (current config) values, not the dict.
        assert restored.budget_usd == 3.0
        assert restored.budget_mode == "audit"
        # Emission tracking is reset: resume starts a fresh budget window.
        first = restored.check_budget(3.01)
        assert first.exceeded is True
        assert first.should_emit is True

    def test_from_dict_requires_budget_kwargs(self) -> None:
        """from_dict refuses to silently default the budget kwargs (I5)."""
        with pytest.raises(TypeError):
            LimitEnforcer.from_dict({"max_iterations": 10})  # type: ignore[call-arg]


# ---------------------------------------------------------------------------
# WorkflowEngine Integration Tests
# ---------------------------------------------------------------------------


def _make_config(
    budget_usd: float | None = None,
    budget_mode: str = "audit",
    max_iterations: int = 10,
) -> WorkflowConfig:
    """Build a minimal single-agent workflow config for budget tests."""
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="budget-test",
            entry_point="agent1",
            limits=LimitsConfig(
                max_iterations=max_iterations,
                budget_usd=budget_usd,
                budget_mode=budget_mode,
            ),
        ),
        agents=[
            AgentDef(
                name="agent1",
                prompt="Say hello",
                output={"result": OutputField(type="string")},
            ),
        ],
        output={"result": "{{ agent1.output.result }}"},
    )


def _make_expensive_output() -> AgentOutput:
    """Build an AgentOutput that costs roughly $18 (1M input + 1M output on claude-sonnet-4)."""
    return AgentOutput(
        content={"result": "expensive"},
        raw_response="{}",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        model="claude-sonnet-4",
    )


def _make_cheap_output() -> AgentOutput:
    """Build an AgentOutput that costs a fraction of a cent."""
    return AgentOutput(
        content={"result": "cheap"},
        raw_response="{}",
        input_tokens=100,
        output_tokens=50,
        model="claude-sonnet-4",
    )


class TestBudgetGraduationStep0:
    """Graduation Step 0: No budget set — default behavior unchanged."""

    @pytest.mark.asyncio
    async def test_no_budget_workflow_completes(self) -> None:
        """Without budget_usd, expensive agents run without any budget checks."""
        config = _make_config(budget_usd=None)
        expensive = _make_expensive_output()

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(lambda e: events.append(e))

        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        # Patch the output so usage_tracker records the expensive tokens
        async def patched_execute(*args, **kwargs):
            return expensive

        provider.execute = patched_execute  # type: ignore[assignment]

        result = await engine.run({})
        assert result is not None

        # No budget_exceeded event
        budget_events = [e for e in events if e.type == "budget_exceeded"]
        assert len(budget_events) == 0


class TestBudgetGraduationStep1:
    """Graduation Step 1: Budget in audit mode — warn but continue."""

    @pytest.mark.asyncio
    async def test_audit_mode_emits_event_and_continues(self) -> None:
        """In audit mode, budget overshoot emits event but workflow completes."""
        config = _make_config(budget_usd=0.001, budget_mode="audit")
        expensive = _make_expensive_output()

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(lambda e: events.append(e))

        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        async def patched_execute(*args, **kwargs):
            return expensive

        provider.execute = patched_execute  # type: ignore[assignment]

        result = await engine.run({})
        assert result is not None  # Workflow completed despite overshoot

        # budget_exceeded event was emitted
        budget_events = [e for e in events if e.type == "budget_exceeded"]
        assert len(budget_events) == 1
        assert budget_events[0].data["budget_mode"] == "audit"
        assert budget_events[0].data["budget_usd"] == 0.001
        assert budget_events[0].data["spent_usd"] > 0.001

    @pytest.mark.asyncio
    async def test_audit_mode_re_emits_as_spend_grows(self) -> None:
        """In audit mode, emission re-arms per budget increment as spend grows.

        The old behavior latched after a single event (stale "$11/$10"
        figure). Now each agent that pushes spend past another full budget
        increment re-emits with the updated ``spent_usd``.
        """
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="budget-loop-test",
                entry_point="agent1",
                limits=LimitsConfig(
                    max_iterations=5,
                    budget_usd=0.001,
                    budget_mode="audit",
                ),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    prompt="Say hello",
                    output={"result": OutputField(type="string")},
                    routes=[
                        RouteDef(
                            to="agent1",
                            when="{{ context.iteration < 3 }}",
                        ),
                        RouteDef(to="$end"),
                    ],
                ),
            ],
            output={"result": "{{ agent1.output.result }}"},
        )
        expensive = _make_expensive_output()

        call_count = 0

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(lambda e: events.append(e))

        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        async def patched_execute(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return expensive

        provider.execute = patched_execute  # type: ignore[assignment]

        result = await engine.run({})
        assert result is not None
        assert call_count >= 2

        # Each over-budget agent crosses another full budget increment, so the
        # event re-emits with a growing spent_usd (no longer latched at one).
        budget_events = [e for e in events if e.type == "budget_exceeded"]
        assert len(budget_events) >= 2
        spent_values = [e.data["spent_usd"] for e in budget_events]
        assert spent_values == sorted(spent_values)
        assert all(e.data["budget_mode"] == "audit" for e in budget_events)


class TestBudgetGraduationStep2:
    """Graduation Step 2: Budget in enforce mode — stop on overshoot."""

    @pytest.mark.asyncio
    async def test_enforce_mode_raises_budget_exceeded(self) -> None:
        """In enforce mode, budget overshoot raises BudgetExceededError."""
        config = _make_config(budget_usd=0.001, budget_mode="enforce")
        expensive = _make_expensive_output()

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(lambda e: events.append(e))

        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        async def patched_execute(*args, **kwargs):
            return expensive

        provider.execute = patched_execute  # type: ignore[assignment]

        with pytest.raises(BudgetExceededError) as exc_info:
            await engine.run({})

        assert exc_info.value.budget_usd == 0.001
        assert exc_info.value.spent_usd > 0.001

        # budget_exceeded event was emitted before the error
        budget_events = [e for e in events if e.type == "budget_exceeded"]
        assert len(budget_events) == 1
        assert budget_events[0].data["budget_mode"] == "enforce"

        # workflow_failed event was also emitted
        fail_events = [e for e in events if e.type == "workflow_failed"]
        assert len(fail_events) == 1
        assert fail_events[0].data["error_type"] == "BudgetExceededError"
        assert "budget_usd" in fail_events[0].data
        assert "spent_usd" in fail_events[0].data

    @pytest.mark.asyncio
    async def test_enforce_mode_under_budget_completes(self) -> None:
        """In enforce mode, a cheap workflow under budget completes normally."""
        config = _make_config(budget_usd=100.0, budget_mode="enforce")
        cheap = _make_cheap_output()

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(lambda e: events.append(e))

        engine = WorkflowEngine(config, provider, event_emitter=emitter)

        async def patched_execute(*args, **kwargs):
            return cheap

        provider.execute = patched_execute  # type: ignore[assignment]

        result = await engine.run({})
        assert result is not None

        # No budget_exceeded events
        budget_events = [e for e in events if e.type == "budget_exceeded"]
        assert len(budget_events) == 0


# ---------------------------------------------------------------------------
# BudgetExceededError Tests
# ---------------------------------------------------------------------------


class TestBudgetUnpricedWarning:
    """A budget that leaves out unpriced spend says so, once per run."""

    @staticmethod
    async def _run(
        caplog: pytest.LogCaptureFixture,
        models: list[str | None],
        budget_usd: float | None = 100.0,
        mode: str = "enforce",
    ) -> list[str]:
        """Run one $18-sized step per model; return the pricing warnings."""
        names = [f"agent{i}" for i in range(len(models))]
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="unpriced-budget",
                entry_point=names[0],
                limits=LimitsConfig(budget_usd=budget_usd, budget_mode=mode),
            ),
            agents=[
                AgentDef(
                    name=name,
                    prompt="hi",
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to=target)],
                )
                for name, target in zip(names, [*names[1:], "$end"], strict=True)
            ],
        )
        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        pending = iter(models)

        async def execute(*_a, **_kw) -> AgentOutput:
            output = _make_expensive_output()
            output.model = next(pending)
            return output

        provider.execute = execute  # type: ignore[assignment]
        with caplog.at_level("WARNING", logger="conductor.engine.workflow"):
            await WorkflowEngine(config, provider).run({})
        return [m for m in caplog.messages if "no pricing is available" in m]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("mode", ["audit", "enforce"])
    async def test_partly_priced_run_names_the_unpriced_models(
        self, caplog: pytest.LogCaptureFixture, mode: str
    ) -> None:
        models = ["claude-sonnet-4", "no-price-a", "claude-sonnet-4", "no-price-b"]
        (warning,) = await self._run(caplog, models, mode=mode)
        assert "($100.00)" in warning
        assert "executions (models: no-price-a); their spend does not count" in warning
        assert "cost.pricing" in warning

    @pytest.mark.asyncio
    async def test_model_without_a_name(self, caplog: pytest.LogCaptureFixture) -> None:
        (warning,) = await self._run(caplog, ["claude-sonnet-4", None])
        assert "(models: unknown);" in warning

    def test_warns_before_the_budget_stops_the_run(self, caplog: pytest.LogCaptureFixture) -> None:
        """Both can come with one check, as after a parallel group."""
        engine = WorkflowEngine(
            _make_config(budget_usd=5.0, budget_mode="enforce"),
            CopilotProvider(mock_handler=lambda *_a, **_kw: {}),
        )
        unpriced = _make_expensive_output()
        unpriced.model = "no-price"
        engine.usage_tracker.record("priced", _make_expensive_output(), 1.0)
        engine.usage_tracker.record("unpriced", unpriced, 1.0)
        with (
            caplog.at_level("WARNING", logger="conductor.engine.workflow"),
            pytest.raises(BudgetExceededError),
        ):
            engine._check_budget()
        assert any("(models: no-price);" in m for m in caplog.messages)

    @pytest.mark.asyncio
    async def test_a_parallel_group_warns_once_and_stops_on_the_priced_spend(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        models = {"paid": "claude-sonnet-4", "free_a": "no-price-a", "free_b": "no-price-b"}
        output = {"result": OutputField(type="string")}
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="parallel-budget",
                entry_point="group",
                limits=LimitsConfig(budget_usd=5.0, budget_mode="enforce"),
            ),
            agents=[AgentDef(name=n, prompt="hi", output=output) for n in [*models, "after"]],
            parallel=[
                ParallelGroup(name="group", agents=[*models], routes=[RouteDef(to="after")]),
            ],
        )
        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        started: list[str] = []

        async def execute(agent: AgentDef, *_a, **_kw) -> AgentOutput:
            started.append(agent.name)
            result = _make_expensive_output()
            result.model = models.get(agent.name, "claude-sonnet-4")
            return result

        provider.execute = execute  # type: ignore[assignment]
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(events.append)
        with (
            caplog.at_level("WARNING", logger="conductor.engine.workflow"),
            pytest.raises(BudgetExceededError) as stop,
        ):
            await WorkflowEngine(config, provider, event_emitter=emitter).run({})

        (warning,) = [m for m in caplog.messages if "no pricing is available" in m]
        assert "(models: no-price-a, no-price-b);" in warning
        (event,) = [e for e in events if e.type == "budget_exceeded"]
        assert event.data["spent_usd"] == pytest.approx(18.0)
        assert stop.value.spent_usd == pytest.approx(18.0)
        assert sorted(started) == sorted(models)

    @pytest.mark.asyncio
    async def test_a_model_name_that_is_not_text_does_not_hide_the_stop(self) -> None:
        config = _make_config(budget_usd=5.0, budget_mode="enforce")
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(events.append)
        engine = WorkflowEngine(
            config, CopilotProvider(mock_handler=lambda *_a, **_kw: {}), event_emitter=emitter
        )
        malformed = _make_expensive_output()
        malformed.model = 42  # type: ignore[assignment]
        assert engine.usage_tracker.record("malformed", malformed, 1.0).model is None
        engine.usage_tracker.record("priced", _make_expensive_output(), 1.0)
        with pytest.raises(BudgetExceededError):
            engine._check_budget()
        assert [e.type for e in events] == ["budget_exceeded"]

    def test_a_secret_in_a_model_name_is_redacted(self, caplog: pytest.LogCaptureFixture) -> None:
        engine = WorkflowEngine(
            _make_config(budget_usd=100.0), CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        )
        unpriced = _make_expensive_output()
        unpriced.model = "gateway/s3cret-token/model"
        engine.usage_tracker.record("priced", _make_expensive_output(), 1.0)
        engine.usage_tracker.record("unpriced", unpriced, 1.0)
        redactor = RunRedactor()
        redactor.register(["s3cret-token"])
        token = redaction.set_current(redactor)
        try:
            with caplog.at_level("WARNING", logger="conductor.engine.workflow"):
                engine._check_budget()
        finally:
            redaction.reset_current(token)
        assert "s3cret-token" not in caplog.text
        assert any(f"gateway/{REDACTED_MARKER}/model" in m for m in caplog.messages)

    @pytest.mark.asyncio
    async def test_fully_unpriced_run_keeps_its_own_warning(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        (warning,) = await self._run(caplog, ["no-price", "no-price", "claude-sonnet-4"])
        assert "the budget cannot be enforced. Add cost.pricing entries" in warning

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("models", "budget_usd"),
        [(["claude-sonnet-4", "claude-sonnet-4"], 100.0), (["claude-sonnet-4", "no-price"], None)],
    )
    async def test_no_warning_without_a_gap_or_a_budget(
        self, caplog: pytest.LogCaptureFixture, models: list[str], budget_usd: float | None
    ) -> None:
        assert await self._run(caplog, models, budget_usd=budget_usd) == []


class TestBudgetExceededError:
    """Test BudgetExceededError exception."""

    def test_error_attributes(self) -> None:
        error = BudgetExceededError(
            "over budget",
            budget_usd=5.0,
            spent_usd=7.50,
            current_agent="agent1",
        )
        assert error.budget_usd == 5.0
        assert error.spent_usd == 7.50
        assert error.current_agent == "agent1"
        assert "5.00" in error.suggestion
        assert "agent1" in error.suggestion

    def test_error_auto_suggestion(self) -> None:
        error = BudgetExceededError(
            "over budget",
            budget_usd=10.0,
            spent_usd=15.0,
        )
        assert "limits.budget_usd" in error.suggestion
        assert "audit" in error.suggestion

    def test_error_is_execution_error(self) -> None:
        from conductor.exceptions import ExecutionError

        error = BudgetExceededError(
            "over budget",
            budget_usd=1.0,
            spent_usd=2.0,
        )
        assert isinstance(error, ExecutionError)


# ---------------------------------------------------------------------------
# Sub-workflow Budget Roll-up Tests (C1)
# ---------------------------------------------------------------------------


def _make_subworkflow_parent_config(
    budget_usd: float | None = None,
    budget_mode: str = "audit",
) -> WorkflowConfig:
    """Parent workflow whose only step delegates to a sub-workflow.

    The parent has no direct LLM agent, so any spend in the parent's usage
    tracker can only have arrived via the child roll-up.
    """
    return WorkflowConfig(
        workflow=WorkflowDef(
            name="rollup-parent",
            entry_point="delegate",
            runtime=RuntimeConfig(provider="copilot"),
            limits=LimitsConfig(
                max_iterations=10,
                budget_usd=budget_usd,
                budget_mode=budget_mode,
            ),
        ),
        agents=[
            WorkflowStepDef(
                name="delegate",
                workflow="child.yaml",
                routes=[RouteDef(to="$end")],
            ),
        ],
        output={"result": "{{ delegate.output.result }}"},
    )


def _write_child_workflow(dir_path: Path) -> None:
    """Write a single-agent child workflow (cost is supplied via the mocked provider)."""
    (dir_path / "child.yaml").write_text(
        textwrap.dedent(
            """\
            workflow:
              name: rollup-child
              entry_point: inner
              runtime:
                provider: copilot
              limits:
                max_iterations: 5
            agents:
              - name: inner
                prompt: "Inner work"
                routes:
                  - to: "$end"
            output:
              result: "{{ inner.output.result }}"
            """
        ),
        encoding="utf-8",
    )


class TestBudgetSubworkflowRollup:
    """C1: sub-workflow (type: workflow) spend rolls into the parent budget.

    Guards the parent-level merge call site
    (``self.usage_tracker.merge(child_engine.usage_tracker.get_summary())``)
    that had to be re-applied on top of main's ``_run_child_engine`` refactor.
    The ``merge()`` unit test proves the primitive; these prove the engine
    actually wires it end-to-end so a parent budget accounts for delegated cost.
    """

    @pytest.mark.asyncio
    async def test_child_spend_rolls_into_parent_tracker(self, tmp_path: Path) -> None:
        """A sub-workflow's per-agent spend appears in the parent's usage summary."""
        _write_child_workflow(tmp_path)
        parent_path = tmp_path / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = _make_subworkflow_parent_config()
        expensive = _make_expensive_output()

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})

        async def patched_execute(*args, **kwargs):
            return expensive

        provider.execute = patched_execute  # type: ignore[assignment]

        engine = WorkflowEngine(config, provider, workflow_path=parent_path)
        await engine.run({})

        summary = engine.usage_tracker.get_summary()
        # The parent has no direct LLM agent, so "inner" appearing here — and
        # any non-zero cost at all — can only come from the child roll-up.
        agent_names = {a.agent_name for a in summary.agents}
        assert "inner" in agent_names
        assert summary.total_cost_usd is not None
        assert summary.total_cost_usd > 0.0

    @pytest.mark.asyncio
    async def test_enforce_budget_trips_on_child_spend(self, tmp_path: Path) -> None:
        """A parent enforce-mode budget trips on cost incurred only by the child."""
        _write_child_workflow(tmp_path)
        parent_path = tmp_path / "parent.yaml"
        parent_path.write_text("dummy", encoding="utf-8")

        config = _make_subworkflow_parent_config(budget_usd=0.001, budget_mode="enforce")
        expensive = _make_expensive_output()

        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})

        async def patched_execute(*args, **kwargs):
            return expensive

        provider.execute = patched_execute  # type: ignore[assignment]

        engine = WorkflowEngine(config, provider, workflow_path=parent_path)

        with pytest.raises(BudgetExceededError) as exc_info:
            await engine.run({})

        # The overshoot is entirely attributable to delegated child spend.
        assert exc_info.value.spent_usd > 0.001


class TestContinuationBudget:
    """Budgets are cumulative across generations and continuation-enabled resumes (#669)."""

    @staticmethod
    def _config(mode: str = "enforce", budget: float = 0.001) -> WorkflowConfig:
        return WorkflowConfig(
            workflow=WorkflowDef(
                name="cont-budget",
                entry_point="agent1",
                limits=LimitsConfig(budget_usd=budget, budget_mode=mode, max_generations=5),
            ),
            agents=[
                AgentDef(
                    name="agent1",
                    prompt="hi",
                    output={"result": OutputField(type="string")},
                    routes=[RouteDef(to="$continue")],
                ),
            ],
        )

    @pytest.mark.asyncio
    async def test_restored_accounting_trips_enforced_budget_on_resume(self) -> None:
        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        engine = WorkflowEngine(self._config(), provider)
        calls = 0

        async def cheap(*_a, **_kw):
            nonlocal calls
            calls += 1
            return _make_cheap_output()

        provider.execute = cheap  # type: ignore[assignment]
        engine.usage_tracker.record("agent1", _make_expensive_output(), 1.0)
        snapshot = engine._accounting_payload()
        assert snapshot is not None

        for _ in range(2):
            emitter = WorkflowEventEmitter()
            events: list = []
            emitter.subscribe(events.append)
            resumed = WorkflowEngine(self._config(), provider, event_emitter=emitter)
            resumed.restore_accounting(snapshot)
            before = resumed.usage_tracker.to_dict()
            with pytest.raises(BudgetExceededError):
                await resumed.resume("agent1")
            assert calls == 0
            assert resumed.usage_tracker.to_dict() == before
            assert resumed.context.generation == 1
            assert any(event.type == "workflow_failed" for event in events)

    @pytest.mark.asyncio
    async def test_audit_warning_state_does_not_rearm_at_continuation(self) -> None:
        provider = CopilotProvider(mock_handler=lambda *_a, **_kw: {})
        emitter = WorkflowEventEmitter()
        events: list = []
        emitter.subscribe(events.append)
        engine = WorkflowEngine(self._config("audit", 10.0), provider, event_emitter=emitter)
        calls = {"n": 0}

        async def execute(*_a, **_kw):
            calls["n"] += 1
            return _make_expensive_output() if calls["n"] == 1 else _make_cheap_output()

        provider.execute = execute  # type: ignore[assignment]
        from conductor.exceptions import MaxGenerationsError

        with pytest.raises(MaxGenerationsError):
            await engine.run({})
        # One overshoot ($18 against $10) re-arms only per full increment;
        # starting a new generation never resets the latch.
        exceeded = [e for e in events if e.type == "budget_exceeded"]
        assert len(exceeded) == 1

    def test_delegated_child_usage_counts_toward_lifetime(self) -> None:
        from conductor.engine.usage import UsageTracker

        parent = UsageTracker()
        child = UsageTracker()
        child.record("c", _make_expensive_output(), 1.0)
        parent.merge(child.get_summary())
        before = parent.get_summary().total_cost_usd
        parent.compact_generation()
        assert parent.get_summary().total_cost_usd == before
