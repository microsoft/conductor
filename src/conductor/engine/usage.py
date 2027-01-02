"""Token usage tracking for workflow execution.

This module provides classes for tracking token usage and costs
across workflow agent executions.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from typing import TYPE_CHECKING, Any

from conductor.billing import (
    AggregateBilling,
    BillingClass,
    BillingMode,
    coerce_billing_mode,
    count_mode,
)
from conductor.engine.pricing import ModelPricing, calculate_cost, get_pricing

if TYPE_CHECKING:
    from conductor.providers.base import AgentOutput


@dataclass(frozen=True)
class PricingSource:
    """How one execution is priced: the provider that served it, resolved.

    The engine resolves this per execution (see
    ``WorkflowEngine._ensure_pricing_resolved``) and passes it to
    :meth:`UsageTracker.record`, so two providers serving the same model id in
    one run are each priced at their own rate rather than whichever resolved
    first.

    Attributes:
        host: The llm-prices name of the host that served the request (see
            :meth:`AgentProvider.pricing_host`), or ``None`` when the endpoint
            is unknown, in which case llm-prices is skipped.
        pricing: The serving provider's own rate from
            :meth:`AgentProvider.get_model_pricing`, or ``None``.
    """

    host: str | None = None
    pricing: ModelPricing | None = None


@dataclass
class AgentUsage:
    """Token usage and cost for a single agent execution.

    Attributes:
        agent_name: Name of the agent that was executed.
        model: Model used for execution (may be None if unknown).
        input_tokens: Total prompt tokens, inclusive of the cache counts below.
        output_tokens: Number of output tokens generated.
        cache_read_tokens: Tokens read from cache; a subset of ``input_tokens``.
        cache_write_tokens: Tokens written to cache; a subset of ``input_tokens``.
        cache_write_1h_tokens: One-hour writes; a subset of ``cache_write_tokens``.
        cost_usd: Estimated cost in USD (None if pricing unavailable).
        elapsed_seconds: Execution time in seconds.
        billing_mode: Billing provenance for this execution, or None when not stated.
    """

    agent_name: str
    model: str | None
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    cost_usd: float | None
    elapsed_seconds: float
    billing_mode: BillingMode | None = None
    cache_write_1h_tokens: int | None = None


MAX_UNPRICED_MODEL_SAMPLES = 20
"""Cap on distinct unpriced model names retained from completed generations."""


def _consumed_tokens(row: AgentUsage) -> bool:
    return (row.input_tokens + row.output_tokens) > 0


def _non_negative_int(data: dict[str, Any], key: str) -> int:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"usage totals {key} must be a non-negative integer")
    return value


def _non_negative_float(data: dict[str, Any], key: str) -> float:
    value = data.get(key)
    if isinstance(value, bool) or not isinstance(value, int | float) or value < 0:
        raise ValueError(f"usage totals {key} must be a finite non-negative number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"usage totals {key} must be a finite non-negative number") from exc
    if not isfinite(number):
        raise ValueError(f"usage totals {key} must be a finite non-negative number")
    return number


@dataclass
class UsageTotals:
    """Count-aware totals of usage rows compacted from completed generations.

    A continue-as-new run discards each completed generation's detail rows but
    keeps their exact sums and counts here, so lifetime cost, token totals,
    unpriced execution counts, and billing provenance stay exact while memory
    stays bounded. Never represented as a synthetic usage row.

    Attributes:
        input_tokens: Sum of input tokens.
        output_tokens: Sum of output tokens.
        cache_read_tokens: Sum of cache-read tokens.
        cache_write_tokens: Sum of cache-write tokens.
        priced_cost_usd: Sum of known costs.
        priced_count: Rows whose cost was known.
        unpriced_count: Rows that consumed tokens without cost data.
        row_count: Rows compacted.
        elapsed_seconds: Sum of row execution times.
        billing_counts: Billing provenance counts of token-consuming rows.
        unpriced_model_samples: Bounded, sorted sample of unpriced model names.
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    priced_cost_usd: float = 0.0
    priced_count: int = 0
    unpriced_count: int = 0
    row_count: int = 0
    elapsed_seconds: float = 0.0
    billing_counts: dict[BillingClass, int] = field(default_factory=dict)
    unpriced_model_samples: list[str] = field(default_factory=list)
    cache_write_1h_tokens: int = 0

    def add_row(self, row: AgentUsage) -> None:
        """Fold one usage row into the totals."""
        self.input_tokens += row.input_tokens
        self.output_tokens += row.output_tokens
        self.cache_read_tokens += row.cache_read_tokens
        self.cache_write_tokens += row.cache_write_tokens
        self.cache_write_1h_tokens += row.cache_write_1h_tokens or 0
        self.elapsed_seconds += row.elapsed_seconds
        self.row_count += 1
        if row.cost_usd is not None:
            self.priced_cost_usd += row.cost_usd
            self.priced_count += 1
        if _consumed_tokens(row):
            count_mode(self.billing_counts, row.billing_mode)
            if row.cost_usd is None:
                self.unpriced_count += 1
                if row.model:
                    self._sample_model(row.model)

    def add(self, other: UsageTotals) -> None:
        """Fold another totals object into this one."""
        self.input_tokens += other.input_tokens
        self.output_tokens += other.output_tokens
        self.cache_read_tokens += other.cache_read_tokens
        self.cache_write_tokens += other.cache_write_tokens
        self.cache_write_1h_tokens += other.cache_write_1h_tokens
        self.priced_cost_usd += other.priced_cost_usd
        self.priced_count += other.priced_count
        self.unpriced_count += other.unpriced_count
        self.row_count += other.row_count
        self.elapsed_seconds += other.elapsed_seconds
        for klass, count in other.billing_counts.items():
            self.billing_counts[klass] = self.billing_counts.get(klass, 0) + count
        for model in other.unpriced_model_samples:
            self._sample_model(model)

    def _sample_model(self, model: str) -> None:
        if model in self.unpriced_model_samples:
            return
        if len(self.unpriced_model_samples) >= MAX_UNPRICED_MODEL_SAMPLES:
            return
        self.unpriced_model_samples.append(model)
        self.unpriced_model_samples.sort()

    def copy(self) -> UsageTotals:
        """Return an independent copy."""
        return UsageTotals.from_dict(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        """Serialize to a JSON-safe mapping for checkpoints."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "priced_cost_usd": self.priced_cost_usd,
            "priced_count": self.priced_count,
            "unpriced_count": self.unpriced_count,
            "row_count": self.row_count,
            "elapsed_seconds": self.elapsed_seconds,
            "billing_counts": dict(self.billing_counts),
            "unpriced_model_samples": list(self.unpriced_model_samples),
            **(
                {"cache_write_1h_tokens": self.cache_write_1h_tokens}
                if self.cache_write_1h_tokens
                else {}
            ),
        }

    @classmethod
    def from_dict(cls, data: Any) -> UsageTotals:
        """Parse :meth:`to_dict` output, rejecting malformed state.

        Raises:
            ValueError: If any field is missing a valid value.
        """
        if not isinstance(data, dict):
            raise ValueError("usage totals must be an object")
        billing = data.get("billing_counts")
        if not isinstance(billing, dict):
            raise ValueError("usage totals billing_counts must be an object")
        try:
            validated = AggregateBilling(billing)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"usage totals billing_counts invalid: {exc}") from exc
        samples = data.get("unpriced_model_samples")
        if not isinstance(samples, list) or any(not isinstance(m, str) for m in samples):
            raise ValueError("usage totals unpriced_model_samples must be a list of strings")
        totals = cls(
            input_tokens=_non_negative_int(data, "input_tokens"),
            output_tokens=_non_negative_int(data, "output_tokens"),
            cache_read_tokens=_non_negative_int(data, "cache_read_tokens"),
            cache_write_tokens=_non_negative_int(data, "cache_write_tokens"),
            priced_cost_usd=_non_negative_float(data, "priced_cost_usd"),
            priced_count=_non_negative_int(data, "priced_count"),
            unpriced_count=_non_negative_int(data, "unpriced_count"),
            row_count=_non_negative_int(data, "row_count"),
            elapsed_seconds=_non_negative_float(data, "elapsed_seconds"),
            billing_counts=dict(validated.breakdown),
            cache_write_1h_tokens=(
                _non_negative_int(data, "cache_write_1h_tokens")
                if "cache_write_1h_tokens" in data
                else 0
            ),
        )
        for model in samples:
            totals._sample_model(model)
        return totals


def _row_to_dict(row: AgentUsage) -> dict[str, Any]:
    return {
        "agent_name": row.agent_name,
        "model": row.model,
        "input_tokens": row.input_tokens,
        "output_tokens": row.output_tokens,
        "cache_read_tokens": row.cache_read_tokens,
        "cache_write_tokens": row.cache_write_tokens,
        "cost_usd": row.cost_usd,
        "elapsed_seconds": row.elapsed_seconds,
        "billing_mode": row.billing_mode,
        **(
            {"cache_write_1h_tokens": row.cache_write_1h_tokens}
            if row.cache_write_1h_tokens is not None
            else {}
        ),
    }


def _row_from_dict(data: Any) -> AgentUsage:
    if not isinstance(data, dict):
        raise ValueError("usage row must be an object")
    required = {
        "agent_name",
        "model",
        "input_tokens",
        "output_tokens",
        "cache_read_tokens",
        "cache_write_tokens",
        "cost_usd",
        "elapsed_seconds",
        "billing_mode",
    }
    if missing := required - data.keys():
        raise ValueError(f"usage row missing fields: {', '.join(sorted(missing))}")
    name = data.get("agent_name")
    model = data.get("model")
    cost = data.get("cost_usd")
    if not isinstance(name, str):
        raise ValueError("usage row agent_name must be a string")
    if model is not None and not isinstance(model, str):
        raise ValueError("usage row model must be a string or null")
    return AgentUsage(
        agent_name=name,
        model=model,
        input_tokens=_non_negative_int(data, "input_tokens"),
        output_tokens=_non_negative_int(data, "output_tokens"),
        cache_read_tokens=_non_negative_int(data, "cache_read_tokens"),
        cache_write_tokens=_non_negative_int(data, "cache_write_tokens"),
        cost_usd=_non_negative_float(data, "cost_usd") if cost is not None else None,
        elapsed_seconds=_non_negative_float(data, "elapsed_seconds"),
        billing_mode=coerce_billing_mode(data.get("billing_mode")),
        cache_write_1h_tokens=(
            _non_negative_int(data, "cache_write_1h_tokens")
            if "cache_write_1h_tokens" in data
            else None
        ),
    )


@dataclass
class WorkflowUsage:
    """Aggregated token usage for an entire workflow execution.

    Totals cover the whole run: the current generation's detail rows in
    :attr:`agents` plus the compacted totals of completed generations in
    :attr:`lifetime`. For a run that never continues, :attr:`lifetime` is empty.

    Attributes:
        agents: Per-execution usage records of the current generation.
        lifetime: Compacted totals of completed generations.
    """

    agents: list[AgentUsage] = field(default_factory=list)
    lifetime: UsageTotals = field(default_factory=UsageTotals)

    @property
    def total_input_tokens(self) -> int:
        """Total input tokens across all agents."""
        return self.lifetime.input_tokens + sum(a.input_tokens for a in self.agents)

    @property
    def total_output_tokens(self) -> int:
        """Total output tokens across all agents."""
        return self.lifetime.output_tokens + sum(a.output_tokens for a in self.agents)

    @property
    def total_tokens(self) -> int:
        """Total tokens (input + output) across all agents."""
        return self.total_input_tokens + self.total_output_tokens

    @property
    def total_cache_read_tokens(self) -> int:
        """Total cache read tokens across all agents."""
        return self.lifetime.cache_read_tokens + sum(a.cache_read_tokens for a in self.agents)

    @property
    def total_cache_write_tokens(self) -> int:
        """Total cache write tokens across all agents."""
        return self.lifetime.cache_write_tokens + sum(a.cache_write_tokens for a in self.agents)

    @property
    def total_cache_write_1h_tokens(self) -> int:
        """Known one-hour cache writes across all agents."""
        return self.lifetime.cache_write_1h_tokens + sum(
            a.cache_write_1h_tokens or 0 for a in self.agents
        )

    @property
    def total_cost_usd(self) -> float | None:
        """Total cost in USD across priced agents.

        Sums only agents whose ``cost_usd`` is known. Returns ``None`` when
        no agent has cost data at all.

        **This may be a partial (or ``None``) when :attr:`has_unpriced` is true** —
        agents whose model had no available pricing are excluded from this sum
        (and when *every* agent is unpriced it is ``None``, not a number). Callers
        that present this as "the total" must also surface :attr:`unpriced_agents`
        / :attr:`unpriced_models` so a silently-undercounted number is not shown
        as complete (see #265).
        """
        costs = [a.cost_usd for a in self.agents if a.cost_usd is not None]
        if self.lifetime.priced_count:
            return self.lifetime.priced_cost_usd + sum(costs)
        return sum(costs) if costs else None

    @property
    def unpriced_agents(self) -> list[AgentUsage]:
        """Current-generation agents that consumed tokens but have no cost data.

        These executions spent real tokens (``input + output > 0``) yet no
        pricing was available for the model (``cost_usd is None``), so they are
        silently excluded from :attr:`total_cost_usd`. Surfacing them lets the
        CLI / dashboard flag the reported total as a partial (see #265). Use
        :attr:`unpriced_count` for the run-wide count.
        """
        return [a for a in self.agents if a.cost_usd is None and _consumed_tokens(a)]

    @property
    def unpriced_count(self) -> int:
        """Run-wide count of token-consuming executions without cost data."""
        return self.lifetime.unpriced_count + len(self.unpriced_agents)

    @property
    def unpriced_models(self) -> list[str]:
        """Sorted distinct model names among unpriced executions.

        Includes a bounded sample from completed generations. Excludes ``None``
        models (unknown model): those still count as unpriced agents but
        contribute no name to display.
        """
        current = {a.model for a in self.unpriced_agents if a.model}
        return sorted(current | set(self.lifetime.unpriced_model_samples))

    @property
    def has_unpriced(self) -> bool:
        """``True`` when at least one agent consumed tokens without cost data."""
        return self.unpriced_count > 0

    @property
    def execution_count(self) -> int:
        """Run-wide count of executions that consumed tokens."""
        return self.billing.total

    @property
    def total_elapsed_seconds(self) -> float:
        """Total execution time across all agents.

        Note: For parallel agents, this sums individual times,
        not wall-clock time.
        """
        return self.lifetime.elapsed_seconds + sum(a.elapsed_seconds for a in self.agents)

    @property
    def billing(self) -> AggregateBilling:
        """Provenance of the executions behind :attr:`total_cost_usd`.

        Counts an execution when it consumed tokens (``input + output > 0``), the same predicate
        :attr:`unpriced_agents` uses: a zero-usage member (a ``set`` step, an ``mcp`` step, a
        skipped or gated agent) contributes neither a dollar amount nor a billing-mode count,
        so it cannot pull an otherwise-priced total toward ``mixed`` or ``unknown``.
        """
        counts: dict[BillingClass, int] = dict(self.lifetime.billing_counts)
        for a in self.agents:
            if _consumed_tokens(a):
                count_mode(counts, a.billing_mode)
        return AggregateBilling(counts)


class UsageTracker:
    """Tracks token usage across workflow execution.

    Records usage for each agent execution and provides
    aggregated summaries. Supports custom pricing overrides.

    Example:
        >>> tracker = UsageTracker()
        >>> usage = tracker.record("answerer", agent_output, 1.5)
        >>> print(f"Agent cost: ${usage.cost_usd:.4f}")
        >>> summary = tracker.get_summary()
        >>> print(f"Total cost: ${summary.total_cost_usd:.4f}")
    """

    def __init__(
        self,
        pricing_overrides: dict[str, ModelPricing] | None = None,
    ) -> None:
        """Initialize the usage tracker.

        Args:
            pricing_overrides: Optional custom pricing for specific models.
        """
        self._agents: list[AgentUsage] = []
        self._lifetime = UsageTotals()
        self._pricing_overrides = pricing_overrides or {}
        # Provider-supplied pricing, resolved via AgentProvider.get_model_pricing
        # and pre-populated by the engine before record() (see #265). Keyed by
        # the exact model string that record() will look up. Sits between the
        # workflow override and the static table in get_pricing's precedence.
        self._provider_pricing: dict[str, ModelPricing] = {}

    def set_provider_pricing(self, model: str, pricing: ModelPricing | None) -> None:
        """Cache provider-supplied pricing for ``model`` (no-op when ``None``).

        Called by the engine after resolving :meth:`AgentProvider.get_model_pricing`
        for a model, so the subsequent (synchronous) :meth:`record` can price it
        without provider access. ``None`` (provider supplies no pricing) is a
        no-op — ``record`` then falls through to the static table.

        Args:
            model: The exact model string that ``record`` will look up.
            pricing: The provider's pricing for ``model``, or ``None``.
        """
        if pricing is not None:
            self._provider_pricing[model] = pricing

    def record(
        self,
        agent_name: str,
        output: AgentOutput,
        elapsed: float,
        source: PricingSource | None = None,
    ) -> AgentUsage:
        """Record usage from an agent execution.

        Args:
            agent_name: Name of the agent that executed.
            output: The agent's output containing token counts.
            elapsed: Execution time in seconds.
            source: How the provider that served this execution prices it.
                When given, its host and hook rate apply to this record only,
                and the per-model cache from :meth:`set_provider_pricing` is
                not consulted, so another provider's rate for the same model
                id never leaks in. ``None`` uses that cache and no host.

        Returns:
            AgentUsage record with token counts and cost.
        """
        # Safely extract integer token counts, defaulting to 0
        # Use isinstance check to handle Mock objects in tests
        input_tokens = (
            output.input_tokens
            if isinstance(output.input_tokens, int) and output.input_tokens is not None
            else 0
        )
        output_tokens = (
            output.output_tokens
            if isinstance(output.output_tokens, int) and output.output_tokens is not None
            else 0
        )
        cache_read = (
            output.cache_read_tokens
            if isinstance(output.cache_read_tokens, int) and output.cache_read_tokens is not None
            else 0
        )
        cache_write = (
            output.cache_write_tokens
            if isinstance(output.cache_write_tokens, int)
            and not isinstance(output.cache_write_tokens, bool)
            and output.cache_write_tokens >= 0
            else 0
        )
        cache_write_1h = output.cache_write_1h_tokens
        if (
            not isinstance(cache_write_1h, int)
            or isinstance(cache_write_1h, bool)
            or cache_write_1h < 0
        ):
            cache_write_1h = None
        else:
            cache_write_1h = min(cache_write_1h, cache_write)

        # A malformed name would break the sorted, joined list of unpriced models
        model = output.model if isinstance(output.model, str) else None

        cost = None
        if model:
            if source is None:
                provider_pricing = self._provider_pricing
                host = None
            else:
                provider_pricing = {model: source.pricing} if source.pricing is not None else None
                host = source.host
            cost = calculate_cost(
                model=model,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cache_read_tokens=cache_read,
                cache_write_tokens=cache_write,
                cache_write_1h_tokens=cache_write_1h,
                pricing=get_pricing(
                    model,
                    self._pricing_overrides,
                    provider_pricing=provider_pricing,
                    host=host,
                ),
            )

        usage = AgentUsage(
            agent_name=agent_name,
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
            cost_usd=cost,
            elapsed_seconds=elapsed,
            billing_mode=coerce_billing_mode(getattr(output, "billing_mode", None)),
            cache_write_1h_tokens=cache_write_1h,
        )
        self._agents.append(usage)
        return usage

    def record_sandbox(self, agent_name: str, session_seconds: float) -> AgentUsage:
        """Record sandbox wall-clock time as a distinct, non-billing usage row.

        Mirrors the ``"<agent> (validator)"`` row pattern (issue #220): a
        remote-runtime provider (e.g. ``aca``) reports sandbox time separate
        from token cost (issue #284, FR7), so it is recorded here as its own
        row rather than folded into the primary agent's token-derived
        ``record()`` call. Always token-free and unpriced — ``cost_usd`` is
        ``None`` (not ``0.0``) so it is never mistaken for a priced-but-free
        execution.

        Args:
            agent_name: Usage-row label, typically ``"<agent> (sandbox)"``.
            session_seconds: Sandbox wall-clock duration reported by the
                provider.

        Returns:
            The recorded ``AgentUsage`` row.
        """
        usage = AgentUsage(
            agent_name=agent_name,
            model=None,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            cost_usd=None,
            elapsed_seconds=session_seconds,
        )
        self._agents.append(usage)
        return usage

    def get_summary(self) -> WorkflowUsage:
        """Get aggregated workflow usage.

        Returns:
            WorkflowUsage with all recorded agent executions.
        """
        return WorkflowUsage(agents=self._agents.copy(), lifetime=self._lifetime.copy())

    def reset(self) -> None:
        """Clear all recorded usage data."""
        self._agents.clear()
        self._lifetime = UsageTotals()

    def compact_generation(self) -> None:
        """Fold the current generation's detail rows into the lifetime totals.

        Called at a continue-as-new boundary: totals and counts stay exact while
        the per-execution rows of completed generations are released.
        """
        for row in self._agents:
            self._lifetime.add_row(row)
        self._agents.clear()

    def clear_provider_pricing(self) -> None:
        """Drop cached provider pricing so the next generation re-resolves it."""
        self._provider_pricing.clear()

    def to_dict(self) -> dict[str, Any]:
        """Serialize recorded usage for a checkpoint ``accounting`` block."""
        return {
            "lifetime": self._lifetime.to_dict(),
            "agents": [_row_to_dict(row) for row in self._agents],
        }

    def restore(self, data: Any) -> None:
        """Replace recorded usage with state produced by :meth:`to_dict`.

        Args:
            data: Serialized usage state.

        Raises:
            ValueError: If the state is malformed.
        """
        if not isinstance(data, dict):
            raise ValueError("usage state must be an object")
        rows = data.get("agents")
        if not isinstance(rows, list):
            raise ValueError("usage state agents must be a list")
        lifetime = UsageTotals.from_dict(data.get("lifetime"))
        parsed = [_row_from_dict(row) for row in rows]
        self._lifetime = lifetime
        self._agents = parsed

    def merge(self, other: WorkflowUsage) -> None:
        """Merge another workflow's usage records into this tracker.

        Appends every per-agent record from ``other`` so that this
        tracker's aggregate token and cost totals include the other
        workflow's spend. Used to roll a sub-workflow's usage up into its
        parent so a parent-level cost budget accounts for delegated spend.

        Args:
            other: Aggregated usage from another (typically child) workflow.
        """
        self._agents.extend(other.agents)
        self._lifetime.add(other.lifetime)

    def check_budget(self, budget_usd: float) -> tuple[bool, float]:
        """Check if budget is exceeded.

        Note: This method is provided for future budget enforcement.
        Currently not used in the initial implementation.

        Args:
            budget_usd: Budget limit in USD.

        Returns:
            Tuple of (exceeded, current_total) where exceeded is True
            if the current total cost exceeds the budget.
        """
        total = self.get_summary().total_cost_usd or 0.0
        return (total > budget_usd, total)
