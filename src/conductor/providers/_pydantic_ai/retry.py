"""Conductor-level retry wrapper for the Pydantic AI provider.

Mirrors the retry semantics of ``ClaudeProvider._execute_with_retry`` so that
Pydantic AI's tool retry budget is disabled (``retries={"tools": 0}`` in
``build_agent``) and all transient API/tool retries are handled by Conductor.
Structured-output recovery retries are left enabled in ``build_agent`` because
plain-text answers to a tool-output schema must be recovered in-session before
``execute_with_retry`` can see a result. If that internal budget is exhausted,
Conductor retries the whole call.

pydantic-ai translates the Anthropic SDK's own exceptions before Conductor
ever sees them — a private helper (``_map_api_errors`` in
``pydantic_ai.models.anthropic``) wraps the SDK call: an HTTP error response
(``APIStatusError``, including ``RateLimitError``) becomes ``ModelHTTPError``,
and a transport failure (``APIConnectionError``, including
``APITimeoutError``) becomes a bare ``ModelAPIError``. Those are the
exception types actually observed on the Anthropic path, not the SDK's own
classes, so ``_is_retryable_error`` and ``_get_retry_after`` classify those
translated types directly (issue #454). The translation also drops the
original response headers, so a server's ``retry-after`` value is only
recoverable through ``__cause__``, which the translator sets to the
untranslated SDK exception via ``from e``.

The OpenAI path is translated by the same-named ``_map_api_errors`` in
``pydantic_ai.models.openai``, which catches only ``APIStatusError``
(-> ``ModelHTTPError``) and ``APIConnectionError`` (-> ``ModelAPIError``).
It deliberately does not catch the bare ``openai.APIError`` that
``openai/_streaming.py`` raises for an ``error`` object embedded in an SSE
body, so that one SDK class does reach Conductor untranslated and is
classified directly in ``_is_retryable_error``. If pydantic-ai widens that
``except`` clause, the branch goes dead and mid-stream errors arrive as
``ModelAPIError`` — which is unconditionally retryable, reversing the fatal
classification for client-side payload types. A canary test
(``test_pydantic_ai_does_not_translate_bare_openai_api_error``) pins the
upstream behavior so that change fails loudly instead of silently
re-classifying errors.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import random
from collections.abc import Callable, Coroutine
from decimal import Decimal, InvalidOperation
from typing import Any, cast

import httpx

try:
    import anthropic
except ImportError:
    anthropic = None  # type: ignore[assignment]

try:
    import openai
except ImportError:
    openai = None  # type: ignore[assignment]

from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError

from conductor.config.schema import RetryPolicy
from conductor.exceptions import (
    FailureKind,
    ProviderError,
    ValidationError,
    failure_kind_of,
)
from conductor.providers._failure import api_failure_kind

logger = logging.getLogger(__name__)

EventCallback = Callable[[str, dict[str, Any]], None]


class _RetryWaitInterrupted(Exception):
    """A soft interrupt stopped the retry wait before another attempt."""


class RetryConfig:
    """Configuration for retry behavior.

    Mirrors ``ClaudeProvider.RetryConfig`` defaults so the new provider behaves
    identically without importing from the legacy module.
    """

    max_attempts: int
    base_delay: float
    max_delay: float
    jitter: float
    backoff: str
    retry_on: list[str] | None
    max_parse_recovery_attempts: int

    def __init__(
        self,
        max_attempts: int = 3,
        base_delay: float = 1.0,
        max_delay: float = 30.0,
        jitter: float = 0.25,
        backoff: str = "exponential",
        retry_on: list[str] | None = None,
        max_parse_recovery_attempts: int = 2,
    ) -> None:
        self.max_attempts = max_attempts
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.jitter = jitter
        self.backoff = backoff
        self.retry_on = retry_on
        self.max_parse_recovery_attempts = max_parse_recovery_attempts


def _resolve_retry_config(
    agent: Any,
    provider_default: RetryConfig | None = None,
) -> RetryConfig:
    """Build a ``RetryConfig`` from an agent's ``RetryPolicy`` or defaults.

    Mirrors ``ClaudeProvider._resolve_retry_config``.
    """
    default = provider_default or RetryConfig()
    retry = getattr(agent, "retry", None)
    if not isinstance(retry, RetryPolicy):
        return default

    return RetryConfig(
        max_attempts=retry.max_attempts,
        base_delay=retry.delay_seconds,
        # A user who writes delay_seconds: 60 must not have it silently clamped
        # to the 30s provider default. The cap becomes their stated value, so
        # exponential growth is clamped to it rather than below it. Issue #454.
        max_delay=max(default.max_delay, retry.delay_seconds),
        jitter=default.jitter,
        backoff=retry.backoff,
        retry_on=list(retry.retry_on),
        max_parse_recovery_attempts=(
            retry.max_parse_recovery_attempts
            if retry.max_parse_recovery_attempts is not None
            else default.max_parse_recovery_attempts
        ),
    )


def _classify_error(error: Exception) -> str:
    """Classify an exception into a retry category.

    Mirrors ``ClaudeProvider._classify_error``.
    """
    from conductor.exceptions import TimeoutError as ConductorTimeoutError

    if isinstance(error, (ConductorTimeoutError, asyncio.TimeoutError)):
        return "timeout"
    if isinstance(error, ProviderError):
        if error.status_code == 408:
            return "timeout"
        if "timeout" in str(error).lower():
            return "timeout"
    return "provider_error"


def _is_retryable_error(exception: Exception) -> bool:
    """Determine if an error should trigger a retry.

    Extended to classify the ``ModelHTTPError``/``ModelAPIError`` types
    pydantic-ai actually raises on this path (see the module docstring;
    issue #454), plus the bare ``openai.APIError`` the OpenAI SDK raises for
    an error object embedded in an SSE body, which pydantic-ai does **not**
    translate and which is therefore reachable in production. The
    SDK-class-name and ``anthropic.APIStatusError`` fallback below remains
    unreachable in production but is kept intentionally — see the comment
    at its definition.
    """
    if isinstance(exception, ProviderError):
        return exception.is_retryable

    # pydantic-ai translates the Anthropic SDK's exceptions before Conductor
    # sees them (see the module docstring), so on this path neither the SDK
    # class names nor the anthropic.APIStatusError isinstance check below ever
    # match in production; that tail is kept as a fallback for non-pydantic-ai
    # callers, for the tests that exercise it directly via the Mock* classes
    # below, and as cheap insurance if pydantic-ai ever narrows its
    # translation. Issue #454.
    if isinstance(exception, ModelHTTPError):
        code = exception.status_code
        return code == 429 or code == 408 or 500 <= code < 600
    # A bare ModelAPIError is what APIConnectionError/APITimeoutError become —
    # a transport failure, retryable for the same reason the SDK names below
    # are. Checked with `type(...) is ...` rather than isinstance: ModelHTTPError
    # is ModelAPIError's only subclass today (see the canary test asserting
    # that), and it is already handled above, so this stays scoped to the
    # bare base class rather than silently absorbing a future subclass that
    # may not be a transient condition.
    if type(exception) is ModelAPIError:
        return True

    # The OpenAI SDK raises a bare APIError for an error object embedded in
    # an SSE body after the response has started (openai/_streaming.py).
    # Unlike the HTTP APIStatusError subclasses, that exception carries no
    # status code — only the payload's free-form `type`/`code` passthroughs
    # (no SDK enum backs them), so the retryable vocabulary is spelled out
    # here with its sources:
    #   - "server_error" / "internal_server_error": OpenAI mid-stream 5xx
    #   - "requests" / "tokens" + code "rate_limit_exceeded": an OpenAI 429
    #     (see the code literals in openai/types/beta/threads/run.py)
    #   - "rate_limit_error" / "overloaded_error" / "api_error":
    #     Anthropic-shaped gateways (e.g. LiteLLM) proxying that vocabulary
    #     unchanged onto OpenAI-compatible endpoints
    # An exact-type check, not isinstance: APIStatusError subclasses (e.g.
    # BadRequestError) must keep their status-based classification below.
    if openai is not None and type(exception) is openai.APIError:
        payload_type = getattr(exception, "type", None)
        payload_code = getattr(exception, "code", None)
        if payload_type is None:
            # A mid-stream error whose payload carries no `type` — a
            # non-object `error` value ("upstream overloaded" from an
            # Ollama/vLLM gateway) or a shape like Azure's {"code": "429"} —
            # is indistinguishable from a broken stream, and by the time a
            # stream has started, auth and request validation have already
            # passed. Treat it like the transport failures above rather
            # than burning the run.
            return True
        retryable_markers = {
            "server_error",
            "internal_server_error",
            "requests",
            "tokens",
            "rate_limit_exceeded",
            "rate_limit_error",
            "overloaded_error",
            "api_error",
        }
        # `in` is type-agnostic: the SDK does not coerce, so a payload like
        # {"type": 500} arrives as an int, simply misses the set, and stays
        # fatal (unknown marker) rather than crashing the comparison.
        return payload_type in retryable_markers or payload_code in retryable_markers

    error_type_name = type(exception).__name__

    retryable_names = {
        "APIConnectionError",
        "RateLimitError",
        "APITimeoutError",
        "MockAPIConnectionError",
        "MockRateLimitError",
        "MockAPITimeoutError",
        "UnexpectedModelBehavior",
    }
    if error_type_name in retryable_names:
        return True

    is_api_status = False
    if anthropic is not None:
        try:
            is_api_status = isinstance(exception, anthropic.APIStatusError)
        except TypeError:
            is_api_status = error_type_name in ("APIStatusError", "MockAPIStatusError")

    if not is_api_status and openai is not None:
        with contextlib.suppress(TypeError, AttributeError):
            is_api_status = isinstance(exception, openai.APIStatusError)

    if not is_api_status:
        is_api_status = error_type_name in ("APIStatusError", "MockAPIStatusError")

    if is_api_status and hasattr(exception, "status_code"):
        status_code = getattr(exception, "status_code", None)
        if status_code is not None:
            code = int(status_code)
            if 500 <= code < 600 or code == 429:
                return True

    return False


# Message pydantic-ai gives the ``UnexpectedModelBehavior`` it raises once the
# output-retry budget is exhausted (``_agent_graph.consume_output_retry`` and
# ``_tool_execution``). Other ``UnexpectedModelBehavior`` instances, such as a
# function tool exceeding its retries, carry different text. Pinned by
# ``tests/test_providers/test_failure_classification.py``.
_OUTPUT_EXHAUSTED_PREFIX = "Exceeded maximum output retries ("


def _output_exhaustion_kind(exception: BaseException) -> FailureKind | None:
    """Classify pydantic-ai's exhausted structured-output budget, else ``None``.

    Neither the ``UnexpectedModelBehavior`` type alone nor a validation cause
    proves that the final output failed: only the output-retry exhaustion
    raised by pydantic-ai does. Its cause then separates malformed JSON (or a
    missing output-tool call) from a schema rejection.
    """
    if type(exception).__name__ != "UnexpectedModelBehavior":
        return None
    message = getattr(exception, "message", None)
    if not isinstance(message, str) or not message.startswith(_OUTPUT_EXHAUSTED_PREFIX):
        return None
    from pydantic import ValidationError as PydanticValidationError

    cause = exception.__cause__
    if isinstance(cause, PydanticValidationError):
        if any(error.get("type") == "json_invalid" for error in cause.errors()):
            return "parse_error"
        return "schema_error"
    return "parse_error"


def _terminal_failure_kind(exception: BaseException | None) -> FailureKind | None:
    """Failure classification carried onto a terminal ``ProviderError``/``ValidationError``.

    Conductor exceptions keep their own explicit classification (none when
    unclassified); SDK exceptions are classified only by type.
    """
    if exception is None:
        return None
    if isinstance(exception, (ProviderError, ValidationError)):
        return failure_kind_of(exception)
    return _output_exhaustion_kind(exception) or api_failure_kind(exception)


def _parse_retry_after(value: Any) -> Decimal | None:
    """Parse the server minimum, preserving positive overflow as unschedulable."""
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        return None
    try:
        parsed = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except InvalidOperation:
        # Decimal can reject an otherwise valid numeric string with an enormous
        # exponent. Distinguish positive overflow from malformed or tiny values.
        if isinstance(value, str):
            with contextlib.suppress(ValueError):
                if float(value) == math.inf:
                    return Decimal("Infinity")
        return None
    return parsed if parsed.is_finite() and parsed > 0 else None


def _retry_after_from_headers(exception: BaseException) -> Decimal | None:
    """Extract a retry-after value from a rate-limit exception's response headers.

    Split out of ``_get_retry_after`` so it can run against both the raised
    exception and each ``__cause__`` in the chain, since pydantic-ai's
    translated ``ModelHTTPError``/``ModelAPIError`` carry no response headers
    of their own (issue #454).
    """
    error_type_name = type(exception).__name__
    is_rate_limit = False
    if anthropic is not None:
        try:
            is_rate_limit = isinstance(exception, anthropic.RateLimitError)
        except TypeError:
            is_rate_limit = error_type_name in ("RateLimitError", "MockRateLimitError")
    if not is_rate_limit:
        is_rate_limit = error_type_name in ("RateLimitError", "MockRateLimitError")

    response = getattr(exception, "response", None) if is_rate_limit else None
    headers = getattr(response, "headers", {})
    return _parse_retry_after(headers.get("retry-after") or headers.get("Retry-After"))


def _retry_after_from_body(body: Any) -> Decimal | None:
    """Read published JSON fields, never durations mentioned in error prose."""
    if not isinstance(body, dict):
        return None
    body_dict = cast("dict[str, Any]", body)

    candidates: list[Any] = [body_dict.get("retry_after"), body_dict.get("retry-after")]
    error = body_dict.get("error")
    if isinstance(error, dict):
        error_dict = cast("dict[str, Any]", error)
        candidates.extend([error_dict.get("retry_after"), error_dict.get("retry-after")])

    for value in candidates:
        if (parsed := _parse_retry_after(value)) is not None:
            return parsed
    return None


def _get_retry_after(exception: Exception) -> Decimal | None:
    """Prefer SDK response headers over structured timing in a JSON body."""
    response: httpx.Response | None = None
    rate_limited = _extract_status_code(exception) == 429
    seen: set[int] = set()
    cause: BaseException | None = exception
    for _ in range(6):
        if cause is None or id(cause) in seen:
            break
        seen.add(id(cause))
        retry_after = _retry_after_from_headers(cause)
        if retry_after is not None:
            return retry_after
        if response is None and rate_limited:
            candidate = getattr(cause, "response", None)
            if isinstance(candidate, httpx.Response) and candidate.status_code == 429:
                response = candidate
        cause = cause.__cause__

    if response is not None:
        # OpenAI's SDK unwraps the JSON error object before passing it on, losing siblings.
        with contextlib.suppress(ValueError, httpx.ResponseNotRead):
            retry_after = _retry_after_from_body(response.json(parse_float=str, parse_int=str))
            if retry_after is not None:
                return retry_after

    if isinstance(exception, ModelHTTPError):
        return _retry_after_from_body(exception.body)

    return None


def _describe_stream_error(exception: BaseException | None) -> str:
    """Render an exception for an error message, adding payload details for a
    bare ``openai.APIError``.

    ``str()`` of a bare ``APIError`` carries only the message — not the
    payload ``type``/``code``, and not the body when a gateway sent a
    non-object ``error`` value — and the SDK substitutes the generic "An
    error occurred during streaming" when the payload has no usable message,
    so an unenriched failure is undiagnosable.
    """
    if exception is None or openai is None or type(exception) is not openai.APIError:
        return str(exception)
    details: list[str] = []
    if exception.type is not None:
        details.append(f"type={exception.type!r}")
    if exception.code is not None:
        details.append(f"code={exception.code!r}")
    if exception.body is not None and not isinstance(exception.body, dict):
        details.append(f"body={repr(exception.body)[:200]}")
    if not details:
        return str(exception)
    return f"{exception} ({', '.join(details)})"


def _extract_status_code(exception: Exception) -> int | None:
    """Extract HTTP status code from exception if available.

    Mirrors ``ClaudeProvider._extract_status_code``.
    """
    if anthropic is not None:
        try:
            if isinstance(exception, anthropic.APIStatusError):
                return getattr(exception, "status_code", None)
        except TypeError:
            pass

    if hasattr(exception, "status_code"):
        status_code = getattr(exception, "status_code", None)
        if status_code is not None:
            return int(status_code)
    return None


def _describe_root_cause(error: BaseException, *, max_depth: int = 5) -> str | None:
    """Describe the deepest exception in a ``__cause__`` chain, if any.

    Mirrors the bounded, cycle-guarded walk in ``_get_retry_after`` so a
    translated ``ModelAPIError`` (issue #454) — whose own message is the
    Anthropic SDK's hardcoded "Connection error." — can surface the real
    transport failure (DNS, TLS, proxy, ...) that pydantic-ai chained onto it
    via ``from e``.
    """
    seen: set[int] = {id(error)}
    cause = error.__cause__
    depth = 0
    deepest: BaseException | None = None
    while cause is not None and depth < max_depth and id(cause) not in seen:
        deepest = cause
        seen.add(id(cause))
        cause = cause.__cause__
        depth += 1
    if deepest is None:
        return None
    return f"{type(deepest).__name__}: {deepest}"


def _calculate_delay(attempt: int, config: RetryConfig) -> float:
    """Calculate delay with backoff and jitter.

    Mirrors ``ClaudeProvider._calculate_delay``.
    """
    if config.backoff == "fixed":
        delay = config.base_delay
    else:
        delay = config.base_delay * (2 ** (attempt - 1))

    delay = min(delay, config.max_delay)

    if config.jitter > 0:
        jitter_amount = delay * config.jitter * random.random()
        delay += jitter_amount

    return delay


async def execute_with_retry[T](
    coro_factory: Callable[[], Coroutine[Any, Any, T]],
    *,
    retry_config: RetryConfig,
    event_callback: EventCallback | None,
    agent_name: str,
    interrupt_signal: asyncio.Event | None = None,
) -> T:
    """Execute a coroutine with Conductor-level retry semantics.

    Wraps an arbitrary coroutine factory (e.g., ``lambda:
    run_with_interrupt(...)``) so each retry starts a fresh operation. Retries
    are governed by ``retry_config`` and emit the same ``agent_retry`` event
    payload as ``ClaudeProvider``.

    Args:
        coro_factory: Callable returning the coroutine to execute.
        retry_config: Resolved retry configuration.
        event_callback: Optional Conductor event callback.
        agent_name: Name of the agent for events and logging.
        interrupt_signal: Optional signal to stop between attempts.

    Returns:
        The result of the coroutine factory.

    Raises:
        ValidationError: Re-raised without retry. Also raised on retry-budget
            exhaustion when pydantic-ai preserved the underlying
            ``pydantic.ValidationError`` as ``__cause__`` on
            ``UnexpectedModelBehavior`` (schema-shape failures name the field
            and expected type, per the issue #343 parity contract).
        ProviderError: On fatal or exhausted retry errors.
        _RetryWaitInterrupted: If a soft interrupt stops the retry wait.
    """
    last_error: Exception | None = None

    for attempt in range(1, retry_config.max_attempts + 1):
        try:
            return await coro_factory()
        except ValidationError:
            raise
        except Exception as e:
            last_error = e

            if anthropic is not None:
                try:
                    if (
                        hasattr(anthropic, "BadRequestError")
                        and isinstance(e, anthropic.BadRequestError)
                        and "temperature" in str(e).lower()
                    ):
                        raise ValidationError(
                            f"Temperature validation failed: {e}",
                            suggestion=(
                                "Temperature must be between 0.0 and 1.0 (enforced by Claude SDK)"
                            ),
                        ) from e
                except TypeError:
                    pass

            is_retryable = _is_retryable_error(e)

            logger.debug(
                "Execution attempt %s failed: %s: %s (retryable=%s)",
                attempt,
                type(e).__name__,
                e,
                is_retryable,
            )

            if not is_retryable:
                # Asymmetric with a retry *taken*, which logs a warning and
                # emits agent_retry: a declined retry must also leave a
                # trace. Conductor installs no logging handlers, so the
                # debug line above never reaches an operator, and nothing
                # would otherwise record that a retry policy existed and
                # was declined.
                logger.warning(
                    "[No retry] %s classified non-retryable on attempt %s/%s: %s",
                    type(e).__name__,
                    attempt,
                    retry_config.max_attempts,
                    e,
                )
                status_code = _extract_status_code(e)
                if status_code is not None:
                    raise ProviderError(
                        f"Pydantic AI provider error: {_describe_stream_error(e)}",
                        suggestion="Check API key, model name, and request parameters",
                        status_code=status_code,
                        is_retryable=False,
                        failure_kind=_terminal_failure_kind(e),
                    ) from e
                raise ProviderError(
                    f"Pydantic AI call failed: {_describe_stream_error(e)}",
                    suggestion="Check API key, model name, and request parameters",
                    is_retryable=False,
                    failure_kind=_terminal_failure_kind(e),
                ) from e

            if retry_config.retry_on is not None:
                error_category = _classify_error(e)
                if error_category not in retry_config.retry_on:
                    # A retry policy was configured and declined this error.
                    # Keep the ProviderError contract: a bare `raise` here
                    # would let a raw SDK exception (e.g. a mid-stream
                    # openai.APIError) escape past callers that catch
                    # ProviderError.
                    raise ProviderError(
                        f"Pydantic AI call failed: {_describe_stream_error(e)}",
                        suggestion=(
                            f"Error category {error_category!r} is not in retry_on="
                            f"{retry_config.retry_on}; widen retry_on to retry it."
                        ),
                        status_code=_extract_status_code(e),
                        is_retryable=False,
                        failure_kind=_terminal_failure_kind(e),
                    ) from e

            if attempt >= retry_config.max_attempts:
                break

            status_code = _extract_status_code(e)
            retry_after = _get_retry_after(e)
            if retry_after is None:
                delay = _calculate_delay(attempt, retry_config)
            elif status_code == 429:
                delay = float(retry_after)
                if not math.isfinite(delay):
                    raise ProviderError(
                        f"HTTP 429: cannot schedule the server's {retry_after:.6g}s retry delay. "
                        f"Last error: {_describe_stream_error(e)}",
                        suggestion="Wait for the provider's rate limit to reset before rerunning.",
                        status_code=status_code,
                        is_retryable=False,
                        failure_kind=_terminal_failure_kind(e),
                    ) from e
                delay = max(delay, _calculate_delay(attempt, retry_config))
                logger.warning(
                    "HTTP 429 requires waiting at least %ss; retrying after %ss",
                    retry_after,
                    delay,
                )
            else:
                delay = float(min(retry_after, retry_config.max_delay))
                logger.warning(
                    "Retry-after value reported for %s (HTTP %s): %ss (clamped to %ss)",
                    type(e).__name__,
                    status_code,
                    retry_after,
                    delay,
                )

            logger.warning(
                "[Retry %s/%s] Retrying after %.2fs due to %s: %s",
                attempt,
                retry_config.max_attempts,
                delay,
                type(e).__name__,
                e,
            )

            if event_callback is not None:
                with contextlib.suppress(Exception):
                    event_callback(
                        "agent_retry",
                        {
                            "agent_name": agent_name,
                            "attempt": attempt,
                            "max_attempts": retry_config.max_attempts,
                            "error": str(e),
                            "error_type": type(e).__name__,
                            "delay": delay,
                        },
                    )

            if interrupt_signal is None:
                await asyncio.sleep(delay)
            else:
                # The outer agent/workflow deadline still cancels this wait.
                try:
                    async with asyncio.timeout(delay):
                        await interrupt_signal.wait()
                except TimeoutError:
                    pass
                else:
                    logger.info("Agent '%s' interrupted while waiting to retry", agent_name)
                    raise _RetryWaitInterrupted from None

    if last_error is not None and type(last_error).__name__ == "UnexpectedModelBehavior":
        # Issue #343 parity contract: once the retry budget is exhausted on a
        # structured-output failure, re-raise the original pydantic
        # ValidationError (it names the field and expected type). pydantic-ai
        # preserves it as ``__cause__`` on UnexpectedModelBehavior.
        from pydantic import ValidationError as PydanticValidationError

        cause = getattr(last_error, "__cause__", None)
        if isinstance(cause, PydanticValidationError):
            raise ValidationError(
                f"Structured output validation failed: {cause}",
                suggestion=(
                    "Fix the model's output to match the declared schema; "
                    "retrying will not resolve a shape mismatch."
                ),
                failure_kind=_output_exhaustion_kind(last_error),
            ) from cause
        suggestion = (
            "Model repeatedly failed to produce valid structured output (output tool not called); "
            "retry later or simplify the output schema"
        )
    elif last_error is not None and isinstance(last_error, ModelAPIError):
        # A bare ModelAPIError (issue #454) is what a transport failure
        # (APIConnectionError/APITimeoutError) becomes; its own message is
        # the Anthropic SDK's hardcoded "Connection error." with no detail.
        # Walk __cause__ (same bounded, cycle-guarded pattern as
        # _get_retry_after) to surface what actually failed (DNS, TLS,
        # proxy, ...) instead of leaving a misconfiguration undiagnosable.
        root_cause = _describe_root_cause(last_error)
        if root_cause is not None:
            suggestion = (
                "Check API connectivity, base_url, and proxy/TLS settings. "
                f"Underlying cause: {root_cause}"
            )
        else:
            suggestion = f"Check API connectivity and rate limits. Last error: {last_error}"
    else:
        suggestion = f"Check API connectivity and rate limits. Last error: {last_error}"

    raise ProviderError(
        f"Pydantic AI call failed after {retry_config.max_attempts} attempts: "
        f"{_describe_stream_error(last_error)}",
        suggestion=suggestion,
        status_code=_extract_status_code(last_error) if last_error is not None else None,
        is_retryable=False,
        failure_kind=_terminal_failure_kind(last_error),
    ) from last_error
