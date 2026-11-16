"""Agency v2 remote jobs, monitored without replacing Conductor orchestration."""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
from copy import deepcopy
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Protocol

import httpx
from pydantic import ValidationError

from conductor.config.schema import AgencyAPISettings, AgentDef
from conductor.exceptions import ProviderError
from conductor.execution.types import ManagedWorkspaceContext
from conductor.install_hint import install_command
from conductor.providers._agency import (
    AGENCY_CAPABILITIES,
    agency_output,
    agency_prompt,
    checked_timeout,
    reject_unsupported_agent,
    session_timeout,
)
from conductor.providers.base import AgentOutput, AgentProvider, EventCallback
from conductor.providers.capabilities import ProviderCapabilities

try:
    from azure.core.exceptions import AzureError
except ImportError:
    _AUTH_ERRORS: tuple[type[Exception], ...] = ()
else:
    _AUTH_ERRORS = (AzureError,)

_PREFIX = "agency-api:"
_UNKNOWN = "submission-unknown"
_RUNNING = {"Queued", "ComputeInvoked", "InProgress"}
_TERMINAL = {"Completed", "Failed", "Cancelled"}


class _Token(Protocol):
    @property
    def token(self) -> str: ...


class _Credential(Protocol):
    async def get_token(self, *scopes: str) -> _Token: ...
    async def close(self) -> None: ...


def _discriminators_first(value: Any) -> Any:
    if isinstance(value, dict):
        keys = (["$type"] if "$type" in value else []) + [k for k in value if k != "$type"]
        return {key: _discriminators_first(value[key]) for key in keys}
    if isinstance(value, list):
        return [_discriminators_first(item) for item in value]
    return value


class AgencyAPIProvider(AgentProvider):
    """Submit and reattach to explicitly configured Agency remote jobs."""

    CAPABILITIES: ClassVar[ProviderCapabilities] = AGENCY_CAPABILITIES

    def __init__(
        self,
        settings: AgencyAPISettings,
        *,
        default_model: str | None = None,
        timeout: float | None = None,
        max_session_seconds: float | None = None,
        client: httpx.AsyncClient | None = None,
        credential: _Credential | None = None,
    ) -> None:
        try:
            self._settings = AgencyAPISettings.model_validate(settings.model_dump())
        except ValidationError:
            raise ProviderError("Invalid Agency API settings", is_retryable=False) from None
        self._model = default_model
        self._request_timeout = checked_timeout(timeout, 30.0)
        self._max_session_seconds = checked_timeout(max_session_seconds, 3600.0)
        self._owns_credential = credential is None
        if credential is None:
            try:
                from azure.identity.aio import DefaultAzureCredential
            except ImportError:
                raise ProviderError(
                    "agency-api requires the azure-identity async dependencies",
                    suggestion=f"Install with: {install_command('agency')}",
                    is_retryable=False,
                ) from None
            credential = DefaultAzureCredential()
        self._credential: _Credential = credential
        self._owns_client = client is None
        self._client = client or httpx.AsyncClient(follow_redirects=False)
        self._jobs: dict[str, str] = {}
        self._execute_lock = asyncio.Lock()
        self._closed = False

    async def _headers(self) -> dict[str, str]:
        try:
            token = await self._credential.get_token(self._settings.token_scope)
        except _AUTH_ERRORS:
            raise ProviderError(
                "Agency API authentication failed",
                suggestion="Check Entra credentials, tenant, token_scope and Agency onboarding.",
                is_retryable=False,
            ) from None
        if not isinstance(token.token, str) or not token.token.strip():
            raise ProviderError("Agency credential returned an empty token", is_retryable=False)
        headers = {"Authorization": f"Bearer {token.token}"}
        if self._settings.ado_access_token_env is not None:
            access_token = os.environ.get(self._settings.ado_access_token_env)
            if not access_token or not access_token.strip():
                raise ProviderError(
                    "Configured ADO access-token environment variable is missing or empty",
                    is_retryable=False,
                )
            headers["AccessToken"] = access_token
        if any(
            not value.isascii()
            or any(ord(character) < 32 or ord(character) == 127 for character in value)
            for value in headers.values()
        ):
            raise ProviderError(
                "Agency authentication headers contain invalid characters", is_retryable=False
            )
        return headers

    async def validate_connection(self) -> bool:
        """Validate credential acquisition without submitting a remote job."""
        try:
            async with asyncio.timeout(self._request_timeout):
                await self._headers()
        except TimeoutError:
            raise ProviderError(
                "Agency API authentication validation exceeded its time limit",
                suggestion="Check Entra credential availability and runtime.timeout.",
                is_retryable=False,
            ) from None
        return True

    async def _request(
        self,
        method: str,
        path: str,
        *,
        data: dict[str, Any] | None = None,
        extra_status: tuple[int, ...] = (),
        headers: dict[str, str] | None = None,
    ) -> httpx.Response:
        while True:
            request_headers = headers if headers is not None else await self._headers()
            try:
                response = await self._client.request(
                    method,
                    f"{self._settings.endpoint}/{path}",
                    headers=request_headers,
                    json=data,
                    timeout=self._request_timeout,
                    follow_redirects=False,
                )
            except httpx.HTTPError:
                raise ProviderError(
                    f"Agency API {method} transport failed; inspect saved remote job state",
                    is_retryable=False,
                ) from None
            if response.status_code == 429 and method == "GET":
                delay = self._settings.poll_interval_seconds
                if retry_after := response.headers.get("Retry-After"):
                    try:
                        seconds = float(retry_after)
                        if not math.isfinite(seconds):
                            raise ValueError("Retry-After must be finite")
                        delay = max(delay, seconds)
                    except ValueError:
                        try:
                            when = parsedate_to_datetime(retry_after)
                            if when.tzinfo is None:
                                raise ValueError("Retry-After date must include a timezone")
                        except (TypeError, ValueError, OverflowError):
                            raise ProviderError(
                                "Agency API returned an invalid Retry-After header",
                                is_retryable=False,
                            ) from None
                        delay = max(delay, (when - datetime.now(UTC)).total_seconds())
                if not math.isfinite(delay):
                    raise ProviderError(
                        "Agency API returned an invalid Retry-After header", is_retryable=False
                    )
                await asyncio.sleep(delay)
                continue
            if not 200 <= response.status_code < 300 and response.status_code not in extra_status:
                raise ProviderError(
                    f"Agency API {method} returned HTTP {response.status_code}",
                    status_code=response.status_code,
                    is_retryable=False,
                )
            return response

    @staticmethod
    def _json(response: httpx.Response) -> dict[str, Any]:
        try:
            value = response.json()
        except ValueError:
            raise ProviderError("Agency API returned invalid JSON", is_retryable=False) from None
        if not isinstance(value, dict):
            raise ProviderError("Agency API returned a non-object response", is_retryable=False)
        return value

    @staticmethod
    def _job_id(value: Any) -> str:
        if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", value):
            raise ProviderError("Agency API returned an invalid jobId", is_retryable=False)
        return value

    def get_session_ids(self) -> dict[str, str]:
        """Checkpoint only request hashes and job IDs, never prompts or tokens."""
        return dict(self._jobs)

    def set_resume_session_ids(self, ids: dict[str, str]) -> None:
        for key, value in ids.items():
            if key.startswith(_PREFIX):
                self._jobs[key] = value if value == _UNKNOWN else self._job_id(value)

    async def execute(
        self,
        agent: AgentDef,
        context: dict[str, Any],
        rendered_prompt: str,
        *,
        tools: list[str] | None = None,
        interrupt_signal: asyncio.Event | None = None,
        event_callback: EventCallback | None = None,
        skill_directories: list[str] | None = None,
        custom_agents: list[dict[str, Any]] | None = None,
        extra_mcp_servers: dict[str, Any] | None = None,
        continuation_state: object | None = None,
        suppress_mcp_servers: bool = False,
        managed_workspace: ManagedWorkspaceContext | None = None,
    ) -> AgentOutput:
        """Submit or reattach to one remote request.

        ``continuation_state`` and ``suppress_mcp_servers`` are ignored:
        this adapter has neither session continuation nor MCP attachment.
        Non-None ``managed_workspace`` contexts are refused before submission.
        """
        if managed_workspace is not None:
            raise ProviderError(
                "agency-api does not support managed local workspaces",
                provider_name="agency-api",
                is_retryable=False,
            )
        del continuation_state, suppress_mcp_servers
        reject_unsupported_agent(
            agent,
            remote=True,
            tools=tools,
            custom_agents=custom_agents,
            extra_mcp_servers=extra_mcp_servers,
        )
        if self._closed:
            raise ProviderError("Agency API provider is closed", is_retryable=False)
        request = _discriminators_first(deepcopy(self._settings.request))
        request["prompt"] = agency_prompt(agent, rendered_prompt)
        model = agent.model or self._model
        if model is not None:
            request.setdefault("modelConfiguration", {})["model"] = model
        try:
            identity = json.dumps(
                [self._settings.endpoint, self._settings.token_scope, agent.name, request],
                sort_keys=True,
                allow_nan=False,
            )
        except (TypeError, ValueError):
            raise ProviderError(
                "Agency request must contain only JSON-compatible values", is_retryable=False
            ) from None
        key = _PREFIX + hashlib.sha256(identity.encode("utf-8")).hexdigest()
        async with self._execute_lock:
            if self._closed:
                raise ProviderError("Agency API provider is closed", is_retryable=False)
            if self._jobs.get(key) == _UNKNOWN:
                raise ProviderError(
                    "Previous Agency submission has an unknown outcome; refusing duplicate POST",
                    suggestion="Reconcile the request in Agency before starting a fresh run.",
                    is_retryable=False,
                )
            job_id = self._jobs.get(key)
            if event_callback:
                event_callback("agent_turn_start", {"turn": "awaiting_model"})
            try:
                async with asyncio.timeout(session_timeout(agent, self._max_session_seconds)):
                    if job_id is None:
                        headers = await self._headers()
                        # Persist uncertainty BEFORE POST: even a dropped response may own a job.
                        self._jobs[key] = _UNKNOWN
                        try:
                            response = await self._request(
                                "POST", "v2/jobs", data=request, headers=headers
                            )
                        except ProviderError as exc:
                            if exc.status_code in {400, 401, 403, 404, 422, 429}:
                                self._jobs.pop(key)
                            raise
                        job_id = self._job_id(self._json(response).get("jobId"))
                        self._jobs[key] = job_id
                    status = await self._poll(job_id)
                    if (
                        status.get("state") != "Completed"
                        or status.get("result") != "Success"
                        or status.get("jobOutcomeType") != "Succeeded"
                    ):
                        raise ProviderError(
                            f"Agency job {job_id} did not succeed "
                            f"(state={status.get('state')}, result={status.get('result')}, "
                            f"outcome={status.get('jobOutcomeType')})",
                            is_retryable=False,
                        )
                    logs = self._json(await self._request("GET", f"jobs/{job_id}/logs"))
                    text = self._assistant_text(logs)
                    output = agency_output(
                        agent, text, raw_response={"jobId": job_id, "text": text}
                    )
                    output.model = model
                    if event_callback:
                        event_callback("agent_message", {"content": text})
                    self._jobs.pop(key)
                    return output
            except (TimeoutError, asyncio.CancelledError) as exc:
                if job_id is not None:
                    await asyncio.shield(self._cancel(job_id))
                if isinstance(exc, asyncio.CancelledError):
                    raise
                raise ProviderError(
                    f"Agency API execution exceeded its time limit (jobId={job_id or _UNKNOWN})",
                    is_retryable=False,
                ) from None

    async def _poll(self, job_id: str) -> dict[str, Any]:
        while True:
            status = self._json(await self._request("GET", f"jobs/{job_id}"))
            state = status.get("state")
            if not isinstance(state, str):
                raise ProviderError(
                    f"Agency job {job_id} returned a non-string state", is_retryable=False
                )
            if state in _TERMINAL:
                return status
            if state not in _RUNNING:
                raise ProviderError(
                    f"Agency job {job_id} returned an unsupported state", is_retryable=False
                )
            await asyncio.sleep(self._settings.poll_interval_seconds)

    async def _cancel(self, job_id: str) -> None:
        try:
            async with asyncio.timeout(self._settings.cancellation_timeout_seconds):
                await self._request("POST", f"jobs/{job_id}/cancel", extra_status=(400,))
                await self._poll(job_id)
        except (TimeoutError, ProviderError):
            raise ProviderError(
                f"Cancellation of Agency job {job_id} could not be confirmed",
                suggestion="Inspect the remote job before retrying; it may still be running.",
                is_retryable=False,
            ) from None

    @staticmethod
    def _assistant_text(logs: dict[str, Any]) -> str:
        history = logs.get("chatHistory")
        if isinstance(history, list):
            for message in reversed(history):
                if not isinstance(message, dict):
                    continue
                role = message.get("role")
                if not isinstance(role, dict) or role.get("label") != "assistant":
                    continue
                items = message.get("items")
                if isinstance(items, list):
                    completions = [
                        item
                        for item in items
                        if isinstance(item, dict)
                        and item.get("$type") == "FunctionCallContent"
                        and item.get("functionName") == "task_complete"
                    ]
                    if completions:
                        if len(completions) == 1:
                            arguments = completions[0].get("arguments")
                            summary = (
                                arguments.get("summary") if isinstance(arguments, dict) else None
                            )
                            if isinstance(summary, str) and summary.strip():
                                return summary
                        break
                    text = "".join(
                        item["text"]
                        for item in items
                        if isinstance(item, dict)
                        and item.get("$type") == "TextContent"
                        and isinstance(item.get("text"), str)
                    )
                    if text.strip():
                        return text
                break
        raise ProviderError("Agency logs contain no final assistant text", is_retryable=False)

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            if self._owns_client:
                await self._client.aclose()
        finally:
            if self._owns_credential:
                await self._credential.close()
