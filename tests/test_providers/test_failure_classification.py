"""Cross-provider failure classification for ``on_failure`` routing (issue #698).

Each provider marks a terminal failure as routable only with explicit evidence:
an SDK API error type, a request timeout type, or exhausted final-output
parsing/validation. Watchdogs, deadlines, configuration refusals, opaque SDK
errors and unconfirmed teardown stay unclassified. Provider retry behavior and
attempt counts are unchanged.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock, patch

import anthropic
import httpx
import httpx2
import openai
import pytest
from pydantic import BaseModel
from pydantic_ai import Agent, AgentRetries
from pydantic_ai.exceptions import ModelAPIError, ModelConnectionError, ModelHTTPError, ModelRetry
from pydantic_ai.messages import ModelResponse, TextPart, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel
from pydantic_ai.output import ToolOutput

from conductor.config.schema import AgentDef, OutputField, RetryPolicy
from conductor.exceptions import ProviderError, ValidationError, failure_kind_of
from conductor.providers._failure import api_failure_kind, is_request_timeout
from conductor.providers._pydantic_ai.retry import RetryConfig as PaiRetryConfig
from conductor.providers._pydantic_ai.retry import execute_with_retry
from conductor.providers._pydantic_ai.structured_output import (
    extract_content,
    parse_text_fallback,
)
from conductor.providers.copilot import CopilotProvider, SDKResponse
from conductor.providers.copilot import RetryConfig as CopilotRetryConfig


def _request() -> httpx2.Request:
    return httpx2.Request("POST", "https://api.example.com/v1/chat")


def _status(status: int) -> openai.APIStatusError:
    response = httpx2.Response(status, text="boom", request=_request())
    return openai.APIStatusError("boom", response=response, body=None)


# ---------------------------------------------------------------------------
# SDK exception provenance
# ---------------------------------------------------------------------------


class TestSdkProvenance:
    @pytest.mark.parametrize(
        "make,expected",
        [
            (lambda: openai.APITimeoutError(request=_request()), "timeout"),
            (lambda: _status(408), "timeout"),
            (lambda: _status(503), "provider_error"),
            (lambda: _status(400), "provider_error"),
            (lambda: openai.APIConnectionError(request=_request()), "provider_error"),
            (lambda: ModelHTTPError(status_code=500, model_name="m"), "provider_error"),
            (lambda: ModelHTTPError(status_code=408, model_name="m"), "timeout"),
            (lambda: TimeoutError("deadline"), None),
            (lambda: TimeoutError(), None),
            (lambda: RuntimeError("request timeout"), None),
            (lambda: ValueError("bad model"), None),
        ],
    )
    def test_direct_types(self, make: Any, expected: str | None) -> None:
        assert api_failure_kind(make()) == expected

    def test_timeout_identified_through_translated_cause(self) -> None:
        translated = ModelAPIError(model_name="m", message="Request timed out.")
        translated.__cause__ = openai.APITimeoutError(request=_request())
        assert is_request_timeout(translated)
        assert api_failure_kind(translated) == "timeout"

    def test_timeout_message_alone_is_not_evidence(self) -> None:
        assert not is_request_timeout(RuntimeError("the request timeout expired"))
        assert api_failure_kind(ProviderError("timeout")) is None

    @pytest.mark.parametrize("transport", [httpx, httpx2])
    @pytest.mark.parametrize("status,expected", [(408, "timeout"), (503, "provider_error")])
    def test_transport_status(self, transport: Any, status: int, expected: str) -> None:
        # Transport status errors carry the same provenance in either client.
        request = transport.Request("POST", "https://api.example.com/v1/chat")
        response = transport.Response(status, request=request)
        with pytest.raises(transport.HTTPStatusError) as exc_info:
            response.raise_for_status()
        assert api_failure_kind(exc_info.value) == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("transport", [httpx, httpx2])
    @pytest.mark.parametrize(
        "connection_error",
        [openai.APIConnectionError, anthropic.APIConnectionError],
        ids=["openai", "anthropic"],
    )
    @pytest.mark.parametrize(
        "cause_name,expected",
        [
            ("UnsupportedProtocol", None),
            ("ProxyError", None),
            ("LocalProtocolError", None),
            ("InvalidURL", None),
            ("ReadTimeout", "timeout"),
            ("ConnectError", "provider_error"),
            ("RemoteProtocolError", "provider_error"),
        ],
    )
    async def test_transport_cause_survives_sdk_translation(
        self,
        transport: Any,
        connection_error: type[openai.APIConnectionError] | type[anthropic.APIConnectionError],
        cause_name: str,
        expected: str | None,
    ) -> None:
        # SDK connection wrappers must not turn local faults into routable failures.
        cause = getattr(transport, cause_name)("transport failure")
        error = connection_error(request=_request())
        error.__cause__ = cause

        async def run() -> None:
            raise ModelConnectionError(model_name="m", message="Connection error.") from error

        with pytest.raises(ProviderError) as exc_info:
            await execute_with_retry(
                run,
                retry_config=PaiRetryConfig(max_attempts=1),
                event_callback=None,
                agent_name="a",
            )
        assert exc_info.value.failure_kind == expected
        assert api_failure_kind(cause) == expected

    def test_response_decoding_is_excluded(self) -> None:
        response = httpx2.Response(200, text="{}", request=_request())
        error = openai.APIResponseValidationError(response=response, body={})
        assert api_failure_kind(error) is None


# ---------------------------------------------------------------------------
# Pydantic AI (claude / openai): real in-process output exhaustion
# ---------------------------------------------------------------------------


class _Out(BaseModel):
    answer: int


def _model(kind: str, calls: list[str]) -> FunctionModel:
    def respond(messages: Any, info: AgentInfo) -> ModelResponse:
        calls.append(kind)
        tool = info.output_tools[0].name
        if kind == "malformed":
            return ModelResponse(parts=[ToolCallPart(tool, '{"answer": ')])
        if kind == "schema":
            return ModelResponse(parts=[ToolCallPart(tool, '{"answer": "nope"}')])
        if kind == "text":
            return ModelResponse(parts=[TextPart("I will not call the tool")])
        return ModelResponse(parts=[ToolCallPart("helper", "{}")])

    return FunctionModel(respond)


class TestPydanticAiOutputExhaustion:
    """Pins pydantic-ai's output-retry exhaustion against real agent runs."""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kind,error_type,expected",
        [
            ("malformed", ValidationError, "parse_error"),
            ("schema", ValidationError, "schema_error"),
            ("text", ProviderError, "parse_error"),
            ("tool", ProviderError, None),
        ],
    )
    async def test_exhaustion_classification_and_attempts(
        self, kind: str, error_type: type[Exception], expected: str | None
    ) -> None:
        calls: list[str] = []
        attempts = 0
        agent = Agent(
            _model(kind, calls),
            output_type=ToolOutput(_Out),
            retries=AgentRetries(tools=0, output=1),
        )

        @agent.tool_plain
        def helper() -> str:
            raise ModelRetry("unrelated tool failure")

        async def run() -> Any:
            nonlocal attempts
            attempts += 1
            return await agent.run("x")

        config = PaiRetryConfig(max_attempts=2, base_delay=0.0, jitter=0.0)
        with pytest.raises(error_type) as exc_info:
            await execute_with_retry(run, retry_config=config, event_callback=None, agent_name="a")

        assert failure_kind_of(exc_info.value) == expected
        # Conductor's whole-call retry budget is unchanged.
        assert attempts == 2


class TestPydanticAiStructuredOutput:
    _SCHEMA = {"answer": OutputField(type="number")}

    def test_schema_rejection_is_schema_error(self) -> None:
        class Bad(BaseModel):
            answer: str

        with pytest.raises(ValidationError) as exc_info:
            extract_content(Bad(answer="x"), self._SCHEMA, "a")
        assert failure_kind_of(exc_info.value) == "schema_error"

    def test_text_fallback_parse_error(self) -> None:
        with pytest.raises(ProviderError) as exc_info:
            parse_text_fallback("not json", self._SCHEMA, "a")
        assert failure_kind_of(exc_info.value) == "parse_error"
        assert isinstance(exc_info.value.__cause__, ValidationError)

    def test_text_fallback_schema_error(self) -> None:
        with pytest.raises(ValidationError) as exc_info:
            parse_text_fallback('{"answer": "x"}', self._SCHEMA, "a")
        assert failure_kind_of(exc_info.value) == "schema_error"

    def test_non_structured_output_is_parse_error(self) -> None:
        with pytest.raises(ProviderError) as exc_info:
            extract_content(42, self._SCHEMA, "a")
        assert failure_kind_of(exc_info.value) == "parse_error"

    def test_valid_output_is_unchanged(self) -> None:
        assert extract_content('{"answer": 4}', self._SCHEMA, "a") == {"answer": 4}


class TestPydanticAiManagedTeardown:
    @pytest.mark.asyncio
    async def test_unconfirmed_release_suppresses_routing(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.providers._pydantic_ai import interrupt

        (tmp_path / "work").mkdir()
        primary = ProviderError("HTTP 503", failure_kind="provider_error")

        async def wait(self: Any, task: Any) -> Any:
            raise primary

        async def finish(self: Any) -> None:
            raise ProviderError("release unconfirmed", is_retryable=False)

        monkeypatch.setattr(interrupt._ManagedRun, "spawn", lambda self, op, primary=False: None)
        monkeypatch.setattr(interrupt._ManagedRun, "wait", wait)
        monkeypatch.setattr(interrupt._ManagedRun, "finish", finish)
        workspace = interrupt._ManagedWorkspace(SimpleNamespace(root=str(tmp_path)))  # type: ignore[arg-type]

        async def operation(_run: Any) -> Any:
            return None

        with pytest.raises(ProviderError) as exc_info:
            await workspace.call(str(tmp_path / "work"), operation)
        assert exc_info.value is primary
        assert failure_kind_of(primary) is None

    @pytest.mark.asyncio
    async def test_confirmed_release_keeps_classification(
        self, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from conductor.providers._pydantic_ai import interrupt

        (tmp_path / "work").mkdir()
        primary = ProviderError("HTTP 503", failure_kind="provider_error")

        async def wait(self: Any, task: Any) -> Any:
            raise primary

        async def finish(self: Any) -> None:
            return None

        monkeypatch.setattr(interrupt._ManagedRun, "spawn", lambda self, op, primary=False: None)
        monkeypatch.setattr(interrupt._ManagedRun, "wait", wait)
        monkeypatch.setattr(interrupt._ManagedRun, "finish", finish)
        workspace = interrupt._ManagedWorkspace(SimpleNamespace(root=str(tmp_path)))  # type: ignore[arg-type]

        async def operation(_run: Any) -> Any:
            return None

        with pytest.raises(ProviderError):
            await workspace.call(str(tmp_path / "work"), operation)
        assert failure_kind_of(primary) == "provider_error"


# ---------------------------------------------------------------------------
# Copilot
# ---------------------------------------------------------------------------


class _FakeSession:
    session_id = "sess-698"

    def __init__(self, disconnect_error: Exception | None = None) -> None:
        self._disconnect_error = disconnect_error

    async def disconnect(self) -> None:
        if self._disconnect_error is not None:
            raise self._disconnect_error


class _FakeClient:
    def __init__(self, session: _FakeSession) -> None:
        self._session = session

    async def create_session(self, **kwargs: Any) -> _FakeSession:
        return self._session


def _copilot(responses: list[str], session: _FakeSession | None = None) -> CopilotProvider:
    provider = CopilotProvider(retry_config=CopilotRetryConfig(max_attempts=1))
    provider._client = _FakeClient(session or _FakeSession())
    provider._mock_handler = None
    provider._started = True
    remaining = list(responses)

    async def _noop() -> None:
        return None

    async def _send_and_wait(*args: Any, **kwargs: Any) -> SDKResponse:
        content = remaining.pop(0) if len(remaining) > 1 else remaining[0]
        return SDKResponse(content=content, input_tokens=1, output_tokens=1)

    provider._ensure_client_started = _noop  # type: ignore[method-assign]
    provider._send_and_wait = _send_and_wait  # type: ignore[method-assign]
    return provider


def _schema_agent(recovery: int = 0) -> AgentDef:
    return AgentDef(
        name="reviewer",
        model="gpt-4o",
        prompt="review",
        output={"decision": OutputField(type="string")},
        retry=RetryPolicy(max_parse_recovery_attempts=recovery),
    )


class TestAppleClassification:
    @pytest.mark.parametrize(
        "code,expected",
        [
            ("refusal", "provider_error"),
            ("timeout", "timeout"),
            ("rate_limited", "provider_error"),
            ("generation_failed", None),
            ("context_overflow", None),
            ("iteration_limit", None),
            ("tool_failed", None),
            ("transport", None),
            ("protocol", None),
        ],
    )
    async def test_only_explicit_model_status_is_routable(
        self, code: str, expected: str | None, tmp_path: Path
    ) -> None:
        from conductor.providers._apple.protocol import AppleError
        from conductor.providers.apple import AppleProvider

        provider = AppleProvider()
        peer = SimpleNamespace(
            cwd=str(tmp_path),
            description={"available": True, "context_size": 4096},
            request=AsyncMock(side_effect=[{"tokens": 10}, AppleError(code)]),
        )
        with patch.object(provider._client, "lease") as lease:
            lease.return_value.__aenter__.return_value = peer
            with pytest.raises(ProviderError) as caught:
                await provider.execute(AgentDef(name="reviewer"), {}, "review")
        assert failure_kind_of(caught.value) == expected
        assert caught.value.is_retryable == (code in ("timeout", "rate_limited"))

    @pytest.mark.parametrize(
        "text,kind",
        [("not JSON", "parse_error"), ('{"decision":true}', "schema_error"), ("1", "schema_error")],
    )
    async def test_output_exhaustion(self, text: str, kind: str, tmp_path: Path) -> None:
        from conductor.providers.apple import AppleProvider

        provider = AppleProvider()
        agent = _schema_agent(recovery=1).model_copy(update={"model": "system"})
        usage = {
            "input_tokens": 12,
            "output_tokens": 4,
            "cache_read_tokens": 0,
            "last_call_input_tokens": 12,
        }
        peer = SimpleNamespace(
            cwd=str(tmp_path),
            description={"available": True, "context_size": 4096},
            request=AsyncMock(side_effect=[{"tokens": 10}, {"text": text, "usage": usage}] * 2),
        )
        with patch.object(provider._client, "lease") as lease:
            lease.return_value.__aenter__.return_value = peer
            with pytest.raises(ValidationError if kind == "schema_error" else ProviderError) as e:
                await provider.execute(agent, {}, "review")
        assert failure_kind_of(e.value) == kind
        assert peer.request.await_count == 4
        if "decision" in text:
            assert "decision" in str(e.value)


class TestCopilotClassification:
    @pytest.mark.parametrize("status,expected", [(503, "provider_error"), (408, "timeout")])
    def test_session_error_is_api_failure(self, status: int, expected: str) -> None:
        data = SimpleNamespace(message="upstream", status_code=status)
        error = CopilotProvider._session_error(data, label="Copilot SDK error", retryable=True)
        assert error.failure_kind == expected

    @pytest.mark.parametrize(
        "data",
        [
            {"errorType": "notification", "message": "request failed"},
            {"errorType": "unknown", "message": "API Error: HTTP 503"},
            {"errorType": "timeout", "message": "request timed out"},
        ],
    )
    def test_statusless_sdk_session_errors_stay_unclassified(self, data: dict[str, Any]) -> None:
        from copilot.session_events import SessionErrorData

        error = CopilotProvider._session_error(
            SessionErrorData.from_dict(data), label="Copilot SDK error", retryable=True
        )
        assert failure_kind_of(error) is None

    def test_message_only_session_error_stays_unclassified(self) -> None:
        error = CopilotProvider._session_error(
            SimpleNamespace(message="HTTP 503"), label="Copilot SDK error", retryable=True
        )
        assert failure_kind_of(error) is None

    @pytest.mark.asyncio
    async def test_exhausted_parse_is_parse_error(self) -> None:
        provider = _copilot(["not json at all"])
        with pytest.raises(ProviderError) as exc_info:
            await provider.execute(_schema_agent(), {}, "review")
        assert failure_kind_of(exc_info.value) == "parse_error"

    @pytest.mark.asyncio
    async def test_exhausted_schema_is_schema_error(self) -> None:
        provider = _copilot(['{"decision": {"a": 1, "b": 2}}'])
        with pytest.raises(ValidationError) as exc_info:
            await provider.execute(_schema_agent(), {}, "review")
        assert failure_kind_of(exc_info.value) == "schema_error"
        assert "decision" in str(exc_info.value)

    @pytest.mark.asyncio
    async def test_parse_recovery_disabled_still_classified(self) -> None:
        provider = _copilot(["nope", '{"decision": "ok"}'])
        with pytest.raises(ProviderError) as exc_info:
            await provider.execute(_schema_agent(recovery=0), {}, "review")
        assert failure_kind_of(exc_info.value) == "parse_error"

    @pytest.mark.asyncio
    async def test_unconfirmed_disconnect_suppresses_routing(self) -> None:
        provider = _copilot(["not json"], _FakeSession(RuntimeError("disconnect failed")))
        with pytest.raises(ProviderError) as exc_info:
            await provider.execute(_schema_agent(), {}, "review")
        assert "Failed to parse structured output" in str(exc_info.value)
        assert failure_kind_of(exc_info.value) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "primary",
        [
            ProviderError("HTTP 503", status_code=503, failure_kind="provider_error"),
            RuntimeError("opaque SDK failure"),
            BrokenPipeError("runtime pipe closed"),
        ],
    )
    async def test_first_unconfirmed_disconnect_aborts_retry(self, primary: Exception) -> None:
        session = _FakeSession()
        disconnect = AsyncMock(side_effect=[RuntimeError("disconnect failed"), None])
        provider = _copilot([], session)
        provider._retry_config = CopilotRetryConfig(max_attempts=2, base_delay=0, jitter=0)
        send = AsyncMock(side_effect=[primary, SDKResponse(content='{"decision": "ok"}')])
        agent = _schema_agent()
        agent.retry = RetryPolicy(max_attempts=2, delay_seconds=0)

        with (
            patch.object(session, "disconnect", disconnect),
            patch.object(provider, "_send_and_wait", send),
            pytest.raises(type(primary)) as exc_info,
        ):
            await provider.execute(agent, {}, "review")

        assert exc_info.value is primary
        assert failure_kind_of(exc_info.value) is None
        assert send.await_count == 1
        assert disconnect.await_count == 1

    @pytest.mark.asyncio
    async def test_exhausted_retries_preserve_classification(self) -> None:
        calls = 0

        def handler(agent: Any, prompt: str, context: Any) -> dict[str, Any]:
            nonlocal calls
            calls += 1
            raise ProviderError("HTTP 503", status_code=503, failure_kind="provider_error")

        provider = CopilotProvider(
            mock_handler=handler,
            retry_config=CopilotRetryConfig(max_attempts=3, base_delay=0, jitter=0),
        )
        with pytest.raises(ProviderError, match="after 3 attempts") as exc_info:
            await provider.execute(AgentDef(name="a", prompt="x"), {}, "x")
        assert calls == 3
        assert failure_kind_of(exc_info.value) == "provider_error"

    @pytest.mark.asyncio
    async def test_unknown_exception_stays_unclassified_after_retries(self) -> None:
        def handler(agent: Any, prompt: str, context: Any) -> dict[str, Any]:
            raise RuntimeError("opaque SDK failure")

        provider = CopilotProvider(
            mock_handler=handler,
            retry_config=CopilotRetryConfig(max_attempts=2, base_delay=0, jitter=0),
        )
        with pytest.raises(ProviderError) as exc_info:
            await provider.execute(AgentDef(name="a", prompt="x"), {}, "x")
        assert failure_kind_of(exc_info.value) is None

    @pytest.mark.asyncio
    async def test_sealed_managed_root_suppresses_routing(self) -> None:
        workspace = SimpleNamespace(root="/managed/root")

        def handler(agent: Any, prompt: str, context: Any) -> dict[str, Any]:
            raise ProviderError("HTTP 503", is_retryable=False, failure_kind="provider_error")

        provider = CopilotProvider(mock_handler=handler)

        async def managed_call(ws: Any, cwd: Any, operation: Any) -> Any:
            provider._managed_sealed_roots.add(ws.root)
            return await operation()

        provider._managed_call = managed_call  # type: ignore[method-assign]
        with pytest.raises(ProviderError) as exc_info:
            await provider._execute_with_retry(
                AgentDef(name="a", prompt="x"),
                {},
                "x",
                managed_workspace=workspace,  # type: ignore[arg-type]
            )
        assert failure_kind_of(exc_info.value) is None


# ---------------------------------------------------------------------------
# Hermes
# ---------------------------------------------------------------------------


def _hermes_result(final_response: str) -> dict[str, Any]:
    return {
        "final_response": final_response,
        "completed": True,
        "failed": False,
        "partial": False,
        "error": None,
        "messages": [],
        "model": "m",
    }


@pytest.fixture
def hermes() -> Any:
    from conductor.providers.hermes import HermesProvider

    with (
        patch("conductor.providers.hermes.HERMES_SDK_AVAILABLE", True),
        patch("conductor.providers.hermes.AIAgent"),
    ):
        return HermesProvider(model="m", max_agent_iterations=10)


class TestHermesClassification:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raised,expected",
        [
            (lambda: openai.APITimeoutError(request=_request()), "timeout"),
            (lambda: _status(500), "provider_error"),
            (lambda: RuntimeError("opaque"), None),
        ],
    )
    async def test_api_failures_are_classified_without_a_retry_loop(
        self, hermes: Any, raised: Any, expected: str | None
    ) -> None:
        with patch("conductor.providers.hermes.AIAgent") as cls:
            instance = Mock()
            instance.run_conversation.side_effect = raised()
            cls.return_value = instance
            with pytest.raises(ProviderError) as exc_info:
                await hermes.execute(AgentDef(name="a", retry=RetryPolicy(max_attempts=3)), {}, "x")
        assert failure_kind_of(exc_info.value) == expected
        # Hermes has no Conductor transient-retry loop; max_attempts is not applied.
        assert instance.run_conversation.call_count == 1

    @pytest.mark.asyncio
    async def test_library_failure_flag_is_unclassified(self, hermes: Any) -> None:
        with patch("conductor.providers.hermes.AIAgent") as cls:
            instance = Mock()
            instance.run_conversation.return_value = {**_hermes_result(""), "failed": True}
            cls.return_value = instance
            with pytest.raises(ProviderError) as exc_info:
                await hermes.execute(AgentDef(name="a"), {}, "x")
        assert failure_kind_of(exc_info.value) is None

    @pytest.mark.asyncio
    async def test_session_timeout_is_unclassified(self, hermes: Any) -> None:
        def slow(*args: Any, **kwargs: Any) -> dict[str, Any]:
            time.sleep(1.5)
            return _hermes_result("late")

        with patch("conductor.providers.hermes.AIAgent") as cls:
            instance = Mock()
            instance.run_conversation.side_effect = slow
            cls.return_value = instance
            with pytest.raises(ProviderError, match="maximum session duration") as exc_info:
                await hermes.execute(AgentDef(name="a", max_session_seconds=1), {}, "x")
        assert failure_kind_of(exc_info.value) is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "response,error_type,expected",
        [
            ("not json", ProviderError, "parse_error"),
            ('{"decision": {"a": 1, "b": 2}}', ValidationError, "schema_error"),
        ],
    )
    async def test_exhausted_parse_recovery(
        self, hermes: Any, response: str, error_type: type[Exception], expected: str
    ) -> None:
        agent = AgentDef(
            name="a",
            output={"decision": OutputField(type="string")},
            retry=RetryPolicy(max_parse_recovery_attempts=0),
        )
        with patch("conductor.providers.hermes.AIAgent") as cls:
            instance = Mock()
            instance.run_conversation.return_value = _hermes_result(response)
            cls.return_value = instance
            with pytest.raises(error_type) as exc_info:
                await hermes.execute(agent, {}, "x")
        assert failure_kind_of(exc_info.value) == expected


# ---------------------------------------------------------------------------
# Claude Agent SDK
# ---------------------------------------------------------------------------


class TestClaudeAgentSdkClassification:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("join_confirmed", [False, True])
    async def test_managed_schema_failure_preserves_identity_after_disconnect(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, join_confirmed: bool
    ) -> None:
        pytest.importorskip("claude_agent_sdk")
        from conductor.execution.types import ManagedWorkspaceContext
        from conductor.providers import claude_agent_sdk as adapter
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            assistant_frame,
            result_frame,
        )

        primary = ValidationError("Invalid final output", failure_kind="schema_error")
        transport = FakeTransport()
        transport.reply_with(assistant_frame('{"answer": "wrong"}'), result_frame())
        scopes = Mock()
        provider = adapter.ClaudeAgentSdkProvider()
        workspace = ManagedWorkspaceContext(str(tmp_path), "schema-test", scopes)
        releases: list[str] = []

        async def observe(_invocation: str, owner: asyncio.Future[Any]) -> bool:
            await asyncio.wait({owner})
            return True

        async def wait_terminal(_invocation: str) -> Any:
            await asyncio.Event().wait()

        async def wrap_stdio(_invocation: str, launch: Any) -> Any:
            return launch

        async def await_release(invocation: str) -> Any:
            releases.append(invocation)
            call, session, _auth = provider._managed_workspaces[workspace.root].resources
            if invocation in (call.invocation, session.invocation):
                assert transport.close_calls == 1
            status = (
                "released" if join_confirmed or invocation != call.invocation else "unconfirmed"
            )
            return SimpleNamespace(status=status)

        scopes.owners.observe = AsyncMock(side_effect=observe)
        scopes.owners.wait_terminal = AsyncMock(side_effect=wait_terminal)
        scopes.wrap_stdio = AsyncMock(side_effect=wrap_stdio)
        scopes.await_release = AsyncMock(side_effect=await_release)
        monkeypatch.setattr(adapter, "_find_claude_cli", lambda: tmp_path / "claude")
        managed_client_type = adapter._managed_client_type
        assert managed_client_type is not None
        monkeypatch.setattr(
            adapter,
            "_managed_client_type",
            lambda options: managed_client_type(options, transport=transport),
        )
        build_output = Mock(side_effect=primary)
        monkeypatch.setattr(provider, "_build_output", build_output)

        with pytest.raises(ValidationError) as exc_info:
            await provider.execute(
                AgentDef(
                    name="schema",
                    prompt="answer",
                    working_dir=str(tmp_path),
                    retry=RetryPolicy(max_attempts=3),
                ),
                {},
                "answer",
                managed_workspace=workspace,
            )

        assert exc_info.value is primary
        assert failure_kind_of(primary) == ("schema_error" if join_confirmed else None)
        assert len(transport.user_messages) == 1
        assert transport.close_calls == 1
        assert len(releases) == 3
        build_output.assert_called_once()

    @pytest.mark.parametrize(
        "status,stop_reason,expected",
        [
            (503, None, "provider_error"),
            (400, None, "provider_error"),
            (408, None, "timeout"),
            (None, "overloaded", "provider_error"),
            (None, "rate_limit", "provider_error"),
            (None, "max_turns", None),
            (None, None, None),
        ],
    )
    def test_result_message_classification(
        self, status: int | None, stop_reason: str | None, expected: str | None
    ) -> None:
        pytest.importorskip("claude_agent_sdk")
        from conductor.providers.claude_agent_sdk import _result_failure_kind

        message = Mock(api_error_status=status, stop_reason=stop_reason)
        assert _result_failure_kind(message) == expected

    @pytest.mark.parametrize(
        "parts,structured,expected",
        [
            (["not json"], None, "parse_error"),
            ([], "not json", "parse_error"),
            ([], 42, None),  # SDK wire drift, not a malformed model answer
        ],
    )
    def test_final_output_parsing(
        self, parts: list[str], structured: Any, expected: str | None
    ) -> None:
        pytest.importorskip("claude_agent_sdk")
        from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider

        agent = AgentDef(name="a", output={"x": OutputField(type="string")})
        with pytest.raises(ValidationError) as exc_info:
            ClaudeAgentSdkProvider._build_output(
                parts, structured, agent, None, 0, 0, billing_mode="api"
            )
        assert failure_kind_of(exc_info.value) == expected

    def test_partial_output_is_not_a_failure(self) -> None:
        pytest.importorskip("claude_agent_sdk")
        from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider

        agent = AgentDef(name="a", output={"x": OutputField(type="string")})
        output = ClaudeAgentSdkProvider._build_output(
            ["half"], None, agent, None, 0, 0, partial=True, billing_mode="api"
        )
        assert output.content == {"response": "half"}

    @pytest.mark.asyncio
    async def test_api_error_result_is_classified_without_retries(self) -> None:
        pytest.importorskip("claude_agent_sdk")
        from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            assistant_frame,
            patch_sdk_entry,
        )

        transport = FakeTransport()
        transport.reply_with(assistant_frame("x"), _error_result_frame(503))
        with patch_sdk_entry(transport):
            provider = ClaudeAgentSdkProvider()
            with pytest.raises(ProviderError) as exc_info:
                await provider.execute(
                    agent=AgentDef(name="t", prompt="hi", retry=RetryPolicy(max_attempts=3)),
                    context={},
                    rendered_prompt="hi",
                )
        assert failure_kind_of(exc_info.value) == "provider_error"
        # No Conductor transient-retry loop: one prompt was sent.
        assert len(transport.user_messages) == 1

    @pytest.mark.asyncio
    async def test_unconfirmed_shutdown_suppresses_routing(self) -> None:
        pytest.importorskip("claude_agent_sdk")
        from conductor.providers.claude_agent_sdk import ClaudeAgentSdkProvider
        from tests.test_providers.claude_sdk_harness import (
            FakeTransport,
            assistant_frame,
            patch_sdk_entry,
        )

        transport = FakeTransport(close_failures=[RuntimeError("boom"), RuntimeError("boom")])
        transport.reply_with(assistant_frame("x"), _error_result_frame(503))
        with patch_sdk_entry(transport):
            provider = ClaudeAgentSdkProvider()
            with pytest.raises(ProviderError) as exc_info:
                await provider.execute(
                    agent=AgentDef(name="t", prompt="hi"), context={}, rendered_prompt="hi"
                )
        # The original operational failure stays primary but is not routable.
        assert "HTTP" in str(exc_info.value) or "failed" in str(exc_info.value)
        assert failure_kind_of(exc_info.value) is None


def _error_result_frame(status: int) -> dict[str, Any]:
    return {
        "type": "result",
        "subtype": "error_during_execution",
        "duration_ms": 1,
        "duration_api_ms": 1,
        "is_error": True,
        "num_turns": 1,
        "session_id": "s-1",
        "result": f"API Error: {status}",
        "api_error_status": status,
        "usage": {"input_tokens": 1, "output_tokens": 1},
    }
