"""Failure provenance for SDK exceptions that reach a provider boundary.

A provider classifies a terminal failure (``ProviderError.failure_kind``) only
when it can identify the failure as an actual provider/API error or a request
timeout. This module recognizes those exceptions by SDK type, walking the
explicit ``__cause__`` chain the SDKs and pydantic-ai set when they translate
errors. Message text and retryability are never consulted, and anything
unrecognized stays unclassified (fatal).
"""

from __future__ import annotations

import contextlib
from typing import Any

from conductor.exceptions import FailureKind

_MAX_CAUSE_DEPTH = 6


def _sdk_classes() -> dict[str, tuple[type[BaseException], ...]]:
    """Collect the installed SDK exception types, grouped by meaning."""
    timeouts: list[type[BaseException]] = []
    statuses: list[type[BaseException]] = []
    transports: list[type[BaseException]] = []
    local: list[type[BaseException]] = []
    for module_name in ("httpx", "httpx2"):
        with contextlib.suppress(ImportError):
            transport = __import__(module_name)
            timeouts.append(transport.TimeoutException)
            statuses.append(transport.HTTPStatusError)
            transports.extend((transport.NetworkError, transport.RemoteProtocolError))
            # A malformed URL, scheme or proxy is local configuration, even when an
            # SDK reports it as a connection error.
            local.extend(
                (
                    transport.UnsupportedProtocol,
                    transport.ProxyError,
                    transport.LocalProtocolError,
                    transport.InvalidURL,
                )
            )
    for module_name in ("openai", "anthropic"):
        with contextlib.suppress(ImportError, AttributeError):
            module: Any = __import__(module_name)
            timeouts.append(module.APITimeoutError)
            statuses.append(module.APIStatusError)
            transports.append(module.APIConnectionError)
            # The bare base class covers errors embedded in a streamed body.
            statuses.append(module.APIError)
            # The SDK could not decode the response: not a model-provider verdict.
            local.append(module.APIResponseValidationError)
    with contextlib.suppress(ImportError):
        from pydantic_ai.exceptions import ModelAPIError

        statuses.append(ModelAPIError)
    return {
        "timeout": tuple(timeouts),
        "status": tuple(statuses),
        "transport": tuple(transports),
        "local": tuple(local),
    }


def _chain(error: BaseException) -> list[BaseException]:
    """Return ``error`` and its explicit ``__cause__`` chain (bounded, cycle-safe)."""
    chain: list[BaseException] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen and len(chain) < _MAX_CAUSE_DEPTH:
        seen.add(id(current))
        chain.append(current)
        current = current.__cause__
    return chain


def _status_code(error: BaseException) -> int | None:
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def is_request_timeout(error: BaseException) -> bool:
    """Return True when ``error`` or an explicit cause is an SDK request timeout.

    A bare ``TimeoutError`` is not evidence: it is also what an agent or
    workflow deadline raises.
    """
    classes = _sdk_classes()
    chain = _chain(error)
    if classes["local"] and any(isinstance(item, classes["local"]) for item in chain):
        return False
    for item in chain:
        if classes["timeout"] and isinstance(item, classes["timeout"]):
            return True
        if classes["status"] and isinstance(item, classes["status"]) and _status_code(item) == 408:
            return True
    return False


def api_failure_kind(error: BaseException) -> FailureKind | None:
    """Classify an SDK exception as a provider/API failure or request timeout.

    Args:
        error: The exception that reached the provider boundary.

    Returns:
        ``"timeout"`` for an SDK request timeout, ``"provider_error"`` for an
        API error response or transport failure reported by the SDK, else
        ``None`` (configuration, local and unrecognized failures stay fatal).
    """
    if is_request_timeout(error):
        return "timeout"
    classes = _sdk_classes()
    chain = _chain(error)
    if classes["local"] and any(isinstance(item, classes["local"]) for item in chain):
        return None
    recognized = classes["status"] + classes["transport"]
    if recognized and any(isinstance(item, recognized) for item in chain):
        return "provider_error"
    return None
