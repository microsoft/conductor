"""Trusted diagnostics and failure provenance for Apple Foundation Models."""

from __future__ import annotations

from conductor.exceptions import ProviderError

_READINESS = {
    "deviceNotEligible": "Use an eligible Apple Silicon Mac running macOS 27 or later.",
    "appleIntelligenceNotEnabled": "Enable Apple Intelligence in System Settings.",
    "modelNotReady": "Wait for the Apple Intelligence model assets to finish downloading.",
}


def unavailable(reason: str | None) -> ProviderError:
    """Explain a failed readiness probe without forwarding helper-supplied text."""
    return ProviderError(
        "The Apple on-device model is unavailable.",
        suggestion=_READINESS.get(reason or "", "Check Apple Intelligence in System Settings."),
        provider_name="apple",
        is_retryable=False,
    )


class GenerationFailure(ProviderError):
    """A known model failure, distinct from helper, policy and MCP errors."""


def generation_failure(code: str, *, can_retry: bool) -> GenerationFailure:
    """Classify only terminal model statuses and the provider's own request deadline."""
    if code == "timeout":
        return GenerationFailure(
            "Apple model request timed out.",
            suggestion="Reduce the input or increase runtime.timeout.",
            provider_name="apple",
            is_retryable=can_retry,
            failure_kind="timeout",
        )
    if code == "rate_limited":
        return GenerationFailure(
            "Apple model rate limit reached.",
            suggestion="Wait before sending more requests to the on-device model.",
            provider_name="apple",
            is_retryable=can_retry,
            failure_kind="provider_error",
        )
    if code == "refusal":
        return GenerationFailure(
            "Apple model refused the request.",
            suggestion="Review the task and input against Apple Intelligence usage policies.",
            provider_name="apple",
            is_retryable=False,
            failure_kind="provider_error",
        )
    raise ValueError("Not a classified Apple model failure")
