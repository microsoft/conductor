"""Safety limit enforcement for workflow execution.

This module provides the LimitEnforcer class for tracking and enforcing
iteration and timeout limits during workflow execution.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from math import isfinite
from typing import Any, NamedTuple

from conductor.config.schema import BudgetMode
from conductor.exceptions import (
    MaxIterationsError,
)
from conductor.exceptions import (
    TimeoutError as ConductorTimeoutError,
)


class BudgetCheckResult(NamedTuple):
    """Result of a :meth:`LimitEnforcer.check_budget` call.

    Attributes:
        exceeded: True when ``spent_usd`` is over ``budget_usd``.
        should_emit: True when the caller should surface a ``budget_exceeded``
            event/warning now. True on the first overshoot and again each time
            spend crosses another full ``budget_usd`` increment (so audit-mode
            users get periodic updates instead of a single stale figure).
        budget_usd: The configured budget (None when no budget is set).
        spent_usd: The cumulative spend that was checked.
    """

    exceeded: bool
    should_emit: bool
    budget_usd: float | None
    spent_usd: float


@dataclass
class LimitEnforcer:
    """Enforces iteration and timeout limits on workflow execution.

    The LimitEnforcer tracks workflow execution progress and enforces
    safety limits to prevent runaway workflows:
    - max_iterations: Maximum number of agent executions
    - timeout_seconds: Maximum wall-clock time for entire workflow (None = unlimited)

    Attributes:
        max_iterations: Maximum number of agent executions allowed.
        timeout_seconds: Maximum wall-clock time for entire workflow. None means unlimited.
        current_iteration: Current iteration count.
        start_time: Workflow start timestamp (monotonic).
        execution_history: Ordered list of executed agent names.
        current_agent: Name of the currently executing agent.

    Example:
        >>> enforcer = LimitEnforcer(max_iterations=5, timeout_seconds=60)
        >>> enforcer.start()
        >>> enforcer.check_iteration("agent1")  # OK
        >>> enforcer.record_execution("agent1")
        >>> enforcer.check_timeout()  # OK if within timeout
    """

    max_iterations: int = 10
    """Maximum number of agent executions."""

    timeout_seconds: int | None = None
    """Maximum wall-clock time for entire workflow. None means unlimited."""

    budget_usd: float | None = None
    """Maximum cost budget in USD. None means no budget tracking."""

    budget_mode: BudgetMode = "audit"
    """Budget enforcement mode: 'audit' (warn only) or 'enforce' (stop)."""

    current_iteration: int = 0
    """Current iteration count."""

    start_time: float | None = None
    """Workflow start timestamp."""

    execution_history: list[str] = field(default_factory=list)
    """Ordered list of executed agent names."""

    current_agent: str | None = None
    """Currently executing agent name."""

    lifetime_iterations: int = 0
    """Iterations executed by completed generations of a continue-as-new run.

    A scalar total: completed generations' histories are discarded at each
    generation boundary so a long-lived run does not grow without bound.
    """

    _budget_last_emitted_usd: float | None = field(default=None, repr=False)
    """Spend at the last ``budget_exceeded`` emission, or None if never emitted.

    Used to re-arm audit-mode emission once spend climbs by another full
    ``budget_usd`` increment, instead of latching after a single event.
    """

    def to_dict(self) -> dict[str, Any]:
        """Serialize limit state to a JSON-compatible dict.

        Only persists iteration-related state. Transient fields
        (``start_time``, ``current_agent``) are excluded because they
        are reset on resume.

        Returns:
            Dict containing iteration state for checkpoint/restore.
        """
        data: dict[str, Any] = {
            "current_iteration": self.current_iteration,
            "max_iterations": self.max_iterations,
            "execution_history": list(self.execution_history),
        }
        if self.lifetime_iterations:
            data["lifetime_iterations"] = self.lifetime_iterations
        return data

    @classmethod
    def from_dict(
        cls,
        data: dict[str, Any],
        *,
        timeout_seconds: int | None,
        budget_usd: float | None,
        budget_mode: BudgetMode,
    ) -> LimitEnforcer:
        """Reconstruct a LimitEnforcer from a serialized dict.

        Uses ``max_iterations`` from the checkpoint (it may have been
        increased by the user) and ``timeout_seconds`` from the current
        workflow config so that the resumed run gets a fresh timeout
        window. ``budget_usd`` and ``budget_mode`` come from the current
        config so that the resumed run gets a fresh budget window.

        The transient fields are keyword-only and required: callers must
        source them from the current workflow config. Defaulting them here
        previously let non-CLI callers silently disable the budget on
        resume.

        Args:
            data: Dict previously produced by ``to_dict()``.
            timeout_seconds: Timeout from the workflow config (fresh window).
            budget_usd: Budget from the workflow config (fresh window).
            budget_mode: Budget mode from the workflow config.

        Returns:
            A new LimitEnforcer with restored iteration state and a fresh
            ``start_time``.
        """
        enforcer = cls(
            max_iterations=data.get("max_iterations", 10),
            timeout_seconds=timeout_seconds,
            budget_usd=budget_usd,
            budget_mode=budget_mode,
        )
        enforcer.current_iteration = data.get("current_iteration", 0)
        enforcer.execution_history = list(data.get("execution_history", []))
        lifetime = data.get("lifetime_iterations", 0)
        if isinstance(lifetime, bool) or not isinstance(lifetime, int) or lifetime < 0:
            raise ValueError(f"invalid lifetime_iterations: {lifetime!r}")
        enforcer.lifetime_iterations = lifetime
        enforcer.start_time = time.monotonic()
        return enforcer

    @property
    def total_iterations(self) -> int:
        """Iterations across every generation of the run, including the current one."""
        return self.lifetime_iterations + self.current_iteration

    def reset_for_generation(self, max_iterations: int) -> None:
        """Start a new generation's iteration budget.

        Folds the completed generation's count into :attr:`lifetime_iterations`,
        clears the iteration history, and restores the configured per-generation
        maximum (discarding any human extension granted in the previous
        generation). Unlike :meth:`start`, the timeout clock and the cumulative
        budget-warning state are preserved.

        Args:
            max_iterations: The configured ``limits.max_iterations``.
        """
        self.lifetime_iterations += self.current_iteration
        self.current_iteration = 0
        self.execution_history = []
        self.max_iterations = max_iterations
        self.current_agent = None

    def accounting_state(self) -> dict[str, Any]:
        """Serialize cumulative safeguards that must survive continuation and resume.

        Returns:
            JSON-safe accounting state for the checkpoint ``accounting`` block.
        """
        return {"budget_last_emitted_usd": self._budget_last_emitted_usd}

    def restore_accounting_state(self, data: Any) -> None:
        """Restore state produced by :meth:`accounting_state`.

        Args:
            data: The ``limits`` entry of a checkpoint ``accounting`` block.

        Raises:
            ValueError: If the state is malformed.
        """
        if not isinstance(data, dict):
            raise ValueError("limits accounting state must be an object")
        if "budget_last_emitted_usd" not in data:
            raise ValueError("missing budget_last_emitted_usd")
        value = data["budget_last_emitted_usd"]
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int | float) or value < 0
        ):
            raise ValueError(f"invalid budget_last_emitted_usd: {value!r}")
        try:
            number = float(value) if value is not None else None
        except OverflowError as exc:
            raise ValueError(f"invalid budget_last_emitted_usd: {value!r}") from exc
        if number is not None and not isfinite(number):
            raise ValueError(f"invalid budget_last_emitted_usd: {value!r}")
        self._budget_last_emitted_usd = number

    def start(self) -> None:
        """Mark workflow start for timeout tracking.

        Resets the iteration counter, execution history, and starts
        the timeout clock.
        """
        self.start_time = time.monotonic()
        self.current_iteration = 0
        self.execution_history = []
        self.current_agent = None

    def check_iteration(self, agent_name: str) -> None:
        """Check iteration limit before agent execution.

        This should be called before each agent execution. If the
        iteration limit has been reached, raises MaxIterationsError.

        Args:
            agent_name: Name of agent about to execute.

        Raises:
            MaxIterationsError: If max iterations exceeded.
        """
        self.current_agent = agent_name

        if self.current_iteration >= self.max_iterations:
            raise MaxIterationsError(
                f"Workflow exceeded maximum iterations ({self.max_iterations})",
                suggestion=(
                    f"Increase max_iterations in workflow.limits or fix the loop "
                    f"causing this issue. Last {min(5, len(self.execution_history))} "
                    f"agents: {self.execution_history[-5:]}"
                ),
                iterations=self.current_iteration,
                max_iterations=self.max_iterations,
                agent_history=self.execution_history.copy(),
            )

    def check_parallel_group_iteration(self, group_name: str, agent_count: int) -> None:
        """Check iteration limit before parallel group execution.

        This checks if all agents in the parallel group can execute without
        exceeding the iteration limit.

        Args:
            group_name: Name of parallel group about to execute.
            agent_count: Number of agents in the parallel group.

        Raises:
            MaxIterationsError: If executing all parallel agents would exceed max iterations.
        """
        self.current_agent = group_name

        # Check if executing all parallel agents would exceed the limit
        if self.current_iteration + agent_count > self.max_iterations:
            remaining = self.max_iterations - self.current_iteration
            raise MaxIterationsError(
                f"Parallel group '{group_name}' with {agent_count} agents would exceed "
                f"maximum iterations ({self.max_iterations}). Only {remaining} "
                f"iteration(s) remaining.",
                suggestion=(
                    f"Increase max_iterations in workflow.limits or reduce the number "
                    f"of agents in the parallel group. Current iteration: "
                    f"{self.current_iteration}/{self.max_iterations}"
                ),
                iterations=self.current_iteration,
                max_iterations=self.max_iterations,
                agent_history=self.execution_history.copy(),
            )

    def record_execution(self, agent_name: str, count: int = 1) -> None:
        """Record successful agent execution.

        Updates the execution history and increments the iteration counter.
        This should be called after each successful agent execution.

        Args:
            agent_name: Name of agent that just completed.
            count: Number of iterations to record (default 1, >1 for parallel groups).
        """
        self.execution_history.append(agent_name)
        self.current_iteration += count

    def increase_limit(self, additional: int) -> None:
        """Increase the max_iterations limit by the given amount.

        This allows dynamically extending the iteration limit during workflow
        execution, typically in response to a user prompt when the limit is reached.

        Args:
            additional: Number of additional iterations to allow. Must be positive.

        Example:
            >>> enforcer = LimitEnforcer(max_iterations=10)
            >>> enforcer.increase_limit(5)
            >>> assert enforcer.max_iterations == 15
        """
        if additional > 0:
            self.max_iterations += additional

    def check_timeout(self) -> None:
        """Check if workflow has exceeded timeout.

        This should be called periodically during workflow execution.
        If the timeout has been exceeded, raises ConductorTimeoutError.
        If timeout_seconds is None, no timeout is enforced.

        Raises:
            ConductorTimeoutError: If timeout exceeded.
        """
        if self.start_time is None:
            return

        # No timeout if not set
        if self.timeout_seconds is None:
            return

        elapsed = time.monotonic() - self.start_time
        if elapsed >= self.timeout_seconds:
            raise ConductorTimeoutError(
                f"Workflow exceeded timeout ({self.timeout_seconds}s)",
                suggestion=(
                    "Increase timeout_seconds in workflow.limits or optimize agent execution time"
                ),
                elapsed_seconds=elapsed,
                timeout_seconds=float(self.timeout_seconds),
                current_agent=self.current_agent,
            )

    def check_budget(self, spent_usd: float) -> BudgetCheckResult:
        """Check if the workflow cost budget has been exceeded.

        In ``enforce`` mode the caller should raise ``BudgetExceededError``
        after emitting the event. In ``audit`` mode the caller should
        log a warning and continue.

        Emission re-arms per budget increment: ``should_emit`` is True on
        the first overshoot and again once cumulative spend climbs by
        another full ``budget_usd`` beyond the last emission. This keeps
        audit-mode output current as spend grows, rather than latching on
        a single stale figure.

        Args:
            spent_usd: Current cumulative cost from UsageTracker.

        Returns:
            A ``BudgetCheckResult`` carrying the overshoot flag, the
            should-emit flag, and the budget/spend figures so the caller
            does not need to re-derive them.
        """
        if self.budget_usd is None:
            return BudgetCheckResult(False, False, None, spent_usd)

        if spent_usd <= self.budget_usd:
            return BudgetCheckResult(False, False, self.budget_usd, spent_usd)

        should_emit = (
            self._budget_last_emitted_usd is None
            or spent_usd >= self._budget_last_emitted_usd + self.budget_usd
        )
        if should_emit:
            self._budget_last_emitted_usd = spent_usd
        return BudgetCheckResult(True, should_emit, self.budget_usd, spent_usd)

    def get_elapsed_time(self) -> float:
        """Get the elapsed time since workflow start.

        Returns:
            Elapsed time in seconds, or 0 if not started.
        """
        if self.start_time is None:
            return 0.0
        return time.monotonic() - self.start_time

    def get_agent_execution_count(self, agent_name: str) -> int:
        """Get the number of times a specific agent has been executed.

        Counts occurrences of agent_name in execution_history to determine
        how many times this agent has run. This is used for per-agent
        iteration tracking in the web dashboard.

        Args:
            agent_name: Name of the agent to count.

        Returns:
            Number of times the agent has been executed (0 if never executed).

        Example:
            >>> enforcer = LimitEnforcer()
            >>> enforcer.execution_history = ["agent1", "agent2", "agent1", "agent1"]
            >>> enforcer.get_agent_execution_count("agent1")
            3
            >>> enforcer.get_agent_execution_count("agent2")
            1
            >>> enforcer.get_agent_execution_count("agent3")
            0
        """
        return self.execution_history.count(agent_name)

    def get_remaining_timeout(self) -> float | None:
        """Get the remaining time before timeout.

        Returns:
            Remaining time in seconds, full timeout if not started,
            or None if no timeout is set.
        """
        if self.timeout_seconds is None:
            return None
        if self.start_time is None:
            return float(self.timeout_seconds)
        elapsed = time.monotonic() - self.start_time
        return max(0.0, self.timeout_seconds - elapsed)

    @asynccontextmanager
    async def timeout_context(self) -> AsyncIterator[None]:
        """Async context manager for timeout enforcement.

        Uses asyncio.timeout() to enforce the timeout limit. If the
        timeout is exceeded, converts the asyncio.TimeoutError to a
        ConductorTimeoutError with context information.

        If timeout_seconds is None, no timeout is enforced.

        Usage:
            async with enforcer.timeout_context():
                await run_workflow()

        Yields:
            None

        Raises:
            ConductorTimeoutError: If timeout exceeded.
        """
        if self.start_time is None:
            self.start()

        # No timeout if not set
        if self.timeout_seconds is None:
            yield
            return

        try:
            async with asyncio.timeout(self.timeout_seconds):
                yield
        except TimeoutError:
            elapsed = time.monotonic() - self.start_time if self.start_time else 0
            raise ConductorTimeoutError(
                f"Workflow exceeded timeout ({self.timeout_seconds}s)",
                suggestion=(
                    "Increase timeout_seconds in workflow.limits or optimize agent execution time"
                ),
                elapsed_seconds=elapsed,
                timeout_seconds=float(self.timeout_seconds),
                current_agent=self.current_agent,
            ) from None

    async def wait_for_with_timeout(self, coro: Any, operation_name: str = "operation") -> Any:
        """Execute a coroutine with timeout enforcement.

        Uses asyncio.wait_for with the remaining timeout. This is useful
        for parallel execution to ensure each parallel group respects
        the overall workflow timeout.

        Args:
            coro: Coroutine to execute.
            operation_name: Name of operation for error messages (default "operation").

        Returns:
            Result of the coroutine.

        Raises:
            ConductorTimeoutError: If timeout exceeded.
        """
        remaining = self.get_remaining_timeout()

        # No timeout if not set
        if remaining is None:
            return await coro

        try:
            return await asyncio.wait_for(coro, timeout=remaining)
        except TimeoutError:
            elapsed = time.monotonic() - self.start_time if self.start_time else 0
            raise ConductorTimeoutError(
                f"Timeout during {operation_name} ({self.timeout_seconds}s limit)",
                suggestion=(
                    "Increase timeout_seconds in workflow.limits or optimize "
                    f"{operation_name} execution time"
                ),
                elapsed_seconds=elapsed,
                timeout_seconds=float(self.timeout_seconds) if self.timeout_seconds else 0.0,
                current_agent=self.current_agent,
            ) from None
