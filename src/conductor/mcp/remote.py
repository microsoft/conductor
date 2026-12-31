"""Invocation-local MCP v2 HTTP and SSE transports."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx2
from mcp.client.sse import sse_client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._per_request_error import PerRequestError

from conductor.mcp.diagnostics import SAFE_TRANSPORT_DIAGNOSTICS


def _public_http_record(record: logging.LogRecord) -> bool:
    # SDK tasks inherit this context, including the sender's context for each
    # POST. Unrelated clients keep their ordinary diagnostics even concurrently.
    return not SAFE_TRANSPORT_DIAGNOSTICS.get()


# httpx2 logs full URLs; httpcore2 logs response headers and exceptions. Logger
# filters aren't inherited by children, so include the wire loggers explicitly.
for _logger in ("httpx2", "httpcore2.connection", "httpcore2.http11", "httpcore2.http2"):
    logging.getLogger(_logger).addFilter(_public_http_record)


class _PostFailed(PerRequestError, ConnectionError):
    """Fail the waiting SSE request instead of just stopping the SDK's POST writer."""


class _SSEClient(httpx2.AsyncClient):
    async def send(self, request: httpx2.Request, **kwargs: Any) -> httpx2.Response:
        if request.method != "POST":
            return await super().send(request, **kwargs)
        # MCP 2.4's SSE writer logs ordinary HTTP errors and exits, leaving the
        # request unanswered. Its per-request channel wakes the correct caller.
        try:
            response = await super().send(request, **kwargs)
            try:
                response.raise_for_status()
                await response.aread()
            finally:
                await response.aclose()
            return response
        except httpx2.HTTPError:
            raise _PostFailed("MCP SSE message delivery failed") from None


@asynccontextmanager
async def remote_client(
    transport: str, url: str, headers: dict[str, str], timeout_ms: int | None
) -> AsyncIterator[tuple[Any, Any]]:
    """Yield only SDK streams, never sharing client state across endpoints."""
    endpoint = httpx2.URL(url)
    if endpoint.scheme not in ("https", "http") or not endpoint.host or endpoint.userinfo:
        raise ValueError("Expected an absolute HTTP(S) MCP endpoint without userinfo")
    if "host" in httpx2.Headers(headers):
        raise ValueError("MCP headers cannot override the endpoint host")

    async def require_origin(request: httpx2.Request) -> None:
        target = request.url
        if (
            target.scheme != endpoint.scheme
            or target.host != endpoint.host
            or target.port != endpoint.port
            or target.userinfo
        ):
            raise httpx2.RequestError("MCP request left the configured origin")

    def make_client(
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        if timeout_ms is not None and timeout_ms > 0:
            # Don't let an SDK socket timeout preempt the manager's deadline
            # or apply a short per-call limit to the idle SSE event stream.
            seconds = timeout_ms / 1000
            timeout = httpx2.Timeout(seconds, read=max(seconds, 300))
        # The SDK follows redirects itself, including POST and HTTP-to-HTTPS
        # upgrades. A zero redirect budget prevents both replay and forwarding.
        client = _SSEClient if transport == "sse" else httpx2.AsyncClient
        return client(
            headers=headers,
            auth=auth,
            timeout=timeout or httpx2.Timeout(30, read=300),
            max_redirects=0,
            trust_env=False,
            event_hooks={"request": [require_origin]},
        )

    if transport == "sse":
        async with sse_client(url, headers=headers, httpx_client_factory=make_client) as streams:
            yield streams
    elif transport == "http":
        async with (
            make_client(headers) as client,
            streamable_http_client(
                url, http_client=client, keep_open_on_network_error=True
            ) as streams,
        ):
            yield streams
    else:
        raise ValueError("Unsupported remote MCP transport")
