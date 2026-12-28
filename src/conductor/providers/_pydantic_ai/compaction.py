"""Conductor's compaction policy for Pydantic AI's persistent history hooks."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Never

from pydantic_ai.capabilities import AbstractCapability, CompactionRequest, CompactionResult
from pydantic_ai.messages import CompactionPart, ModelMessage, ModelRequest, ModelResponse
from pydantic_ai.models import ModelRequestContext
from pydantic_ai.tools import RunContext

from conductor.exceptions import ConductorError
from conductor.providers._pydantic_ai.events import (
    EventCallback,
    emit_compaction_complete,
    emit_compaction_complete_error,
    emit_compaction_skipped,
    emit_compaction_start,
)

if TYPE_CHECKING:
    from pydantic_ai_harness.compaction import (
        ClearToolResults,
        SlidingWindowCompaction,
        SummarizingCompaction,
    )

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class CompactionConfig:
    """Resolved compaction parameters for one agent execution.

    This is a plain data carrier so that the provider layer can
    resolve windows/limits asynchronously (called from provider ``execute()``
    before each agent run) and then hand them to
    :func:`build_tiered_compaction` inside the synchronous ``build_agent`` call.
    """

    window_tokens: int
    """Resolved context-window size in tokens."""

    window_source: str
    """Source label for the resolved window (e.g. ``"provider"``)."""

    output_limit_tokens: int
    """Resolved output-token cap in tokens."""

    output_limit_source: str
    """Source label for the resolved output limit (e.g. ``"default"``)."""

    trigger_tokens: int
    """Reserve-based trigger at which compaction fires."""

    target_tokens: int
    """Stop escalating once the estimated size fits this target."""

    event_callback: EventCallback | None
    """Per-execute Conductor event callback (filled in by the runner closure)."""

    agent_name: str
    """Conductor agent name, used in event payloads."""

    model_name: str
    """Resolved model name, used in event payloads."""


_DENSITY_SAMPLE_CHARS = 4_096
"""Bounded leading sample used for the whitespace-density check."""

_WHITESPACE_CHARS = " \t\n\r\f\v"


def _density_text_token_bound(text: str) -> int:
    """Estimate a token count that tracks token density instead of assuming prose.

    The ~4-characters-per-token heuristic is accurate for ordinary prose but
    undercounts token-dense content by 2-4x, which is what lets a dense
    history drift past a known context window while staying below the
    compaction trigger. This bound keeps the heuristic for ordinary text and
    escalates only for text that is measurably dense:

    - text with a substantial non-ASCII share (CJK, non-Latin scripts, emoji)
      tokenizes near one token per character, so the bound is the character
      count;
    - ASCII text with almost no whitespace (base64, hex, minified data)
      tokenizes near two characters per token, so the bound is half the
      character count.

    The result is in TOKENS and matches the primary heuristic on ordinary
    prose, so it can be compared against the context window without firing on
    histories that are merely large. Multi-token-per-character sequences
    (rare emoji runs) remain a known residual undercount; the bounded leading
    sample keeps the classification cost flat for very large parts.
    """
    chars = len(text)
    if chars == 0:
        return 0
    sample = text[:_DENSITY_SAMPLE_CHARS]
    non_ascii = len(sample) - len(sample.encode("ascii", "ignore"))
    if non_ascii * 10 >= len(sample):
        return chars
    whitespace = sum(sample.count(char) for char in _WHITESPACE_CHARS)
    if whitespace * 10 < len(sample):
        return chars // 2 + 1
    return chars // 4


def _primary_tokens(text: str) -> int:
    # Keep the reserve trigger and telemetry on the original prose scale. The
    # SDK's default now charges a density surcharge even below the hard window.
    return len(text) // 4


def _measured_end(messages: list[ModelMessage]) -> int:
    """Find the boundary between the last reported usage and new results."""
    for i in reversed(range(len(messages))):
        message = messages[i]
        if isinstance(message, ModelResponse) and message.usage.input_tokens:
            return i + 1
    return 0


@dataclass(frozen=True, slots=True)
class _Measurement:
    """One attempt's estimates, shared by the gate, tier selection and events."""

    primary: int
    density: int | None
    window_guard: bool

    def remaining(
        self, original: list[ModelMessage], candidate: list[ModelMessage], *, dense: bool
    ) -> int:
        """Credit only removed text, not the fixed overhead in the provider's count."""
        from pydantic_ai_harness.compaction import estimate_context_tokens, estimate_token_count

        before = self.primary
        suffix = 0
        if dense and self.density is not None:
            # Only the unmeasured suffix was priced at the dense rate. A zero
            # tokenizer isolates reported usage, excluding responses the SDK
            # marked stale when it committed an earlier compaction.
            end = _measured_end(original)
            kept = _measured_end(candidate)
            if (
                not end
                or not kept
                or candidate[kept - 1] is not original[end - 1]
                or not estimate_context_tokens(original, lambda _: 0)
            ):
                return estimate_token_count(candidate, _density_text_token_bound)
            before = self.density - estimate_token_count(original[end:], _density_text_token_bound)
            suffix = estimate_token_count(candidate[kept:], _density_text_token_bound)
            original, candidate = original[:end], candidate[:kept]

        removed = estimate_token_count(original, _primary_tokens) - estimate_token_count(
            candidate, _primary_tokens
        )
        return max(0, before - removed) + suffix


def _previous_summary(messages: list[ModelMessage]) -> CompactionPart | None:
    """Never revive a summary across a later truncation or provider compaction."""
    for message in reversed(messages):
        for part in reversed(message.parts):
            if isinstance(part, CompactionPart):
                if isinstance(message, ModelRequest) and part.kind == "summary" and part.content:
                    return part
                return None
    return None


def _with_summary(tail: CompactionResult, part: CompactionPart) -> CompactionResult:
    """Replace the sliding notice, keeping the full first task and tool-safe tail."""
    head = tail.messages[0]
    assert isinstance(head, ModelRequest)
    parts = [part if p is tail.part else p for p in head.parts]
    return replace(tail, part=part, messages=[replace(head, parts=parts), *tail.messages[1:]])


class _SummaryBudgetExhausted(ConductorError):
    """The next summary chunk would spend a reserved conversation request."""


class _SummaryObserver(AbstractCapability[None]):
    """A refused and a failed summary both return None; only failure degrades the tier."""

    error: BaseException | None = None
    request_limit: int | None = None

    async def prepare_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        # A long transcript can require several calls even with output retries off.
        if self.request_limit is not None and ctx.usage.requests >= self.request_limit:
            raise _SummaryBudgetExhausted("Reserved the remaining requests for the conversation.")
        return request_context

    async def on_run_error(self, ctx: RunContext[None], *, error: BaseException) -> Never:
        self.error = error
        raise error


class _TieredCompaction(AbstractCapability[None]):
    """One capability per execution. Pydantic AI owns history and usage accounting."""

    def __init__(self, config: CompactionConfig) -> None:
        from pydantic_ai_harness.compaction import (
            ClearToolResults,
            SlidingWindowCompaction,
            SummarizingCompaction,
        )

        self._config = config
        self._disabled = False
        self._measurement: _Measurement | None = None
        self._degraded: list[str] = []
        self._observer = _SummaryObserver()
        self._clear = ClearToolResults[None](keep_pairs=3)
        self._slide = SlidingWindowCompaction[None](keep_messages=20)
        self._summarize = SummarizingCompaction[None](
            keep_messages=self._slide.keep_messages, summarization_capabilities=[self._observer]
        )

    async def prepare_model_request(
        self, ctx: RunContext[None], request_context: ModelRequestContext
    ) -> ModelRequestContext:
        """Request compaction only when the reserve or the hard window is exceeded."""
        from pydantic_ai_harness import compaction

        self._measurement = None
        if self._disabled:
            return request_context
        config = self._config
        messages = request_context.messages
        parameters = request_context.model_request_parameters
        try:
            primary = compaction.estimate_context_tokens(
                messages, _primary_tokens, model_request_parameters=parameters
            )
        except Exception:
            # Core measures a committed rewrite with the same text collector.
            # Do not request one when that collector may be unavailable.
            logger.warning(
                "Cannot estimate context for agent %r; skipping compaction for this request.",
                config.agent_name,
                exc_info=True,
            )
            emit_compaction_skipped(
                config.event_callback,
                agent_name=config.agent_name,
                model=config.model_name,
                strategy="tiered",
                reason="estimate_unavailable",
            )
            return request_context
        try:
            density = compaction.estimate_context_tokens(
                messages, _density_text_token_bound, model_request_parameters=parameters
            )
        except Exception:
            logger.warning(
                "Density estimate failed for agent %r; using the primary estimate only.",
                config.agent_name,
                exc_info=True,
            )
            density = None
        guard = density is not None and density >= config.window_tokens
        if guard or primary > config.trigger_tokens:
            self._measurement = _Measurement(primary, density, guard)
            ctx.request_compaction(reason="threshold")
        return request_context

    async def _tier(
        self,
        tier: ClearToolResults[None] | SlidingWindowCompaction[None] | SummarizingCompaction[None],
        ctx: RunContext[None],
        request: CompactionRequest,
    ) -> CompactionResult | None:
        try:
            result = await tier.compact_history(ctx, request)
        except _SummaryBudgetExhausted:
            return None
        except Exception as exc:
            error = exc
        else:
            # Harness converts nested model errors to None, just like budget refusals.
            if result is not None or self._observer.error is None:
                return result
            error = self._observer.error
        finally:
            # Don't retain the failed run's traceback and history between attempts.
            self._observer.error = None
        logger.warning(
            "Compaction tier %s failed for agent %r (model %r).",
            tier.strategy_id,
            self._config.agent_name,
            self._config.model_name,
            exc_info=error,
        )
        self._degraded.append(tier.strategy_id)
        return None

    async def _choose(
        self, ctx: RunContext[None], request: CompactionRequest, measurement: _Measurement
    ) -> CompactionResult | None:
        """Try cleanup first, then pay for a summary only if the protected tail can fit."""
        original = request.messages

        def fits(result: CompactionResult) -> bool:
            remaining = measurement.remaining(
                original, result.messages, dense=measurement.window_guard
            )
            return remaining <= self._config.target_tokens

        cleared = await self._tier(self._clear, ctx, request)
        if cleared is not None:
            if fits(cleared):
                return cleared
            request = replace(request, messages=cleared.messages)

        tail = await self._tier(self._slide, ctx, request)
        if tail is None:
            # Nothing to drop, or no safe cutoff. A summary alone would not
            # guarantee that the original task survives.
            return cleared
        limit = ctx.usage_limits.request_limit if ctx.usage_limits else None
        # Reserve the pending turn and a possible tool follow-up across all chunks.
        self._observer.request_limit = limit - 2 if limit is not None else None
        summarizer = self._summarize
        if limit is not None and limit - ctx.usage.requests == 3:
            # Report invalid output as such, rather than a refusal on the retry.
            summarizer = replace(summarizer, retries=0)
        summary = await self._tier(summarizer, ctx, request) if fits(tail) else None
        if summary is not None:
            # Core bills the returned result, even if the new summary doesn't fit.
            tail = replace(tail, usage=summary.usage)

        try:
            if summary is not None:
                candidate = _with_summary(tail, summary.part)
                if fits(candidate):
                    return replace(summary, messages=candidate.messages)

            if previous := _previous_summary(original):
                candidate = _with_summary(tail, previous)
                if fits(candidate):
                    return candidate
        except Exception:
            logger.warning("Cannot measure summary; keeping the sliding window.", exc_info=True)
        return tail

    async def compact_history(
        self, ctx: RunContext[None], request: CompactionRequest
    ) -> CompactionResult | None:
        """Handle our own threshold, not an additional provider overflow retry."""
        measurement = self._measurement
        if measurement is None or request.reason != "threshold" or self._disabled:
            return None
        self._measurement = None
        self._degraded = []
        config = self._config
        emit_compaction_start(
            config.event_callback,
            agent_name=config.agent_name,
            strategy="tiered",
            model=config.model_name,
            context_window=config.window_tokens,
            context_window_source=config.window_source,
            output_limit=config.output_limit_tokens,
            output_limit_source=config.output_limit_source,
            trigger_tokens=config.trigger_tokens,
            target_tokens=config.target_tokens,
            messages_before=len(request.messages),
            tokens_before=measurement.primary,
            trigger_reason="window_guard" if measurement.window_guard else "trigger",
            density_tokens=measurement.density,
        )
        start = time.monotonic()
        try:
            result = await self._choose(ctx, request, measurement)
        except Exception as exc:
            self._disabled = True
            logger.warning("Disabling compaction for agent %r.", config.agent_name, exc_info=True)
            emit_compaction_complete_error(
                config.event_callback,
                agent_name=config.agent_name,
                strategy="tiered",
                model=config.model_name,
                exc=exc,
                context_window=config.window_tokens,
                context_window_source=config.window_source,
            )
            return None

        after = result.messages if result else request.messages
        try:
            estimate = measurement.remaining(request.messages, after, dense=False)
            over_window = measurement.window_guard and (
                measurement.remaining(request.messages, after, dense=True) >= config.window_tokens
            )
            emit_compaction_complete(
                config.event_callback,
                agent_name=config.agent_name,
                strategy="tiered",
                model=config.model_name,
                context_window=config.window_tokens,
                context_window_source=config.window_source,
                messages_before=len(request.messages),
                messages_after=len(after),
                tokens_before=measurement.primary,
                tokens_after=estimate,
                elapsed=time.monotonic() - start,
                degraded_tiers=self._degraded,
                still_over_trigger=estimate > config.trigger_tokens,
                degraded_estimators=["density"] if measurement.density is None else [],
                still_over_window=over_window,
            )
        except Exception:
            logger.warning("Compaction telemetry failed; keeping compacted history.", exc_info=True)
        # The last tier's tail index is relative to the intermediate history.
        # Let core derive the unchanged suffix against the original request.
        return replace(result, kept_from=None) if result else None


def build_tiered_compaction(config: CompactionConfig) -> _TieredCompaction:
    """Build the per-execution history capability for Claude and OpenAI."""
    return _TieredCompaction(config)


__all__ = ["CompactionConfig", "build_tiered_compaction"]
