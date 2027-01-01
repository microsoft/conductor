"""Unit tests for CursorProvider (Cursor Agent CLI)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from conductor.config.schema import AgentDef, OutputField, ProviderSettings
from conductor.exceptions import ProviderError, ValidationError, failure_kind_of
from conductor.execution.types import ManagedWorkspaceContext
from conductor.providers._cli_subprocess import SubprocessStreamResult
from conductor.providers.capabilities import get_capabilities
from conductor.providers.cursor import CursorProvider
from conductor.providers.factory import create_provider
from conductor.session_resume import InvocationIdentity, invocation_scope


def _make_ndjson(events: list[dict[str, Any]]) -> list[str]:
    return [json.dumps(e) for e in events]


def _fake_stream(
    lines: list[str],
    *,
    returncode: int = 0,
    stderr: str = "",
    interrupted: bool = False,
    timed_out: bool = False,
    captured: list[dict[str, Any]] | None = None,
) -> Any:
    async def _runner(
        cmd: list[str],
        *,
        stdin_payload: bytes,
        cwd: str,
        env: dict[str, str] | None,
        on_line: Any,
        interrupt_signal: asyncio.Event | None = None,
        timeout_seconds: float | None = None,
        provider_name: str,
    ) -> SubprocessStreamResult:
        if captured is not None:
            captured.append(
                {
                    "cmd": list(cmd),
                    "stdin": stdin_payload.decode("utf-8"),
                    "cwd": cwd,
                    "env": env,
                    "timeout_seconds": timeout_seconds,
                }
            )
        for line in lines:
            on_line(line)
        return SubprocessStreamResult(
            returncode=returncode,
            stderr=stderr,
            interrupted=interrupted,
            timed_out=timed_out,
        )

    return _runner


@pytest.fixture
def cursor_provider() -> CursorProvider:
    with patch(
        "conductor.providers.cursor.resolve_cli_binary", return_value="/usr/local/bin/agent"
    ):
        return CursorProvider()


class TestCursorCapabilitiesAndInit:
    def test_capabilities_contract(self) -> None:
        caps = get_capabilities("cursor")
        assert caps.tier == "experimental"
        assert caps.mcp_tools is False
        assert caps.workflow_tools_passthrough is False
        assert caps.streaming_events is True
        assert caps.agent_reasoning_events is True
        assert caps.reasoning_effort is None
        assert caps.structured_output == "prompt_injection"
        assert caps.interrupt is True
        assert caps.max_session_seconds is True
        assert caps.checkpoint_resume is True
        assert caps.session_continuity is True
        assert caps.generation_reset is True
        assert caps.usage_tracking is True
        assert caps.concurrent_safe is True
        assert caps.working_dir is True
        assert caps.skills is True
        assert caps.plugins is False

    def test_missing_binary_raises(self) -> None:
        with (
            patch("conductor.providers.cursor.resolve_cli_binary", return_value=None),
            pytest.raises(ProviderError, match="Cursor Agent CLI"),
        ):
            CursorProvider()

    @pytest.mark.asyncio
    async def test_factory_rejects_temperature_and_max_tokens(self) -> None:
        with patch(
            "conductor.providers.cursor.resolve_cli_binary", return_value="/usr/local/bin/agent"
        ):
            with pytest.raises(ProviderError, match="temperature"):
                await create_provider("cursor", validate=False, temperature=0.5)
            with pytest.raises(ProviderError, match="max_tokens"):
                await create_provider("cursor", validate=False, max_tokens=512)

    def test_provider_settings_field_compatibility(self) -> None:
        ps = ProviderSettings(
            name="cursor",
            api_key="test-key",
            base_url="https://api2.cursor.sh",
            cli_path="/custom/agent",
            cursor_mode="plan",
            cursor_force=False,
            cursor_sandbox="enabled",
            cursor_trust=True,
            cursor_approve_mcps=True,
        )
        assert ps.name == "cursor"
        assert ps.cursor_mode == "plan"

        with pytest.raises(ValueError, match="only supported when name='cursor'"):
            ProviderSettings(name="antigravity", cursor_force=True)

        with pytest.raises(
            ValueError, match="only supported when name='cursor' or name='antigravity'"
        ):
            ProviderSettings(name="copilot", cli_path="/bin/agent")


class TestCursorExecution:
    @pytest.mark.asyncio
    async def test_basic_execution_streams_events_and_folds_cache_tokens(
        self, cursor_provider: CursorProvider, tmp_path: Path
    ) -> None:
        events_seen: list[tuple[str, dict[str, Any]]] = []
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [
                {
                    "type": "system",
                    "subtype": "init",
                    "session_id": "sess-1",
                    "model": "claude-sonnet-4",
                },
                {"type": "thinking", "subtype": "delta", "text": "Let me inspect."},
                {
                    "type": "tool_call",
                    "subtype": "started",
                    "call_id": "c1",
                    "tool_call": {"readToolCall": {"path": "README.md"}},
                },
                {
                    "type": "tool_call",
                    "subtype": "completed",
                    "call_id": "c1",
                    "tool_call": {"readToolCall": {"path": "README.md"}},
                },
                {
                    "type": "usage",
                    "subtype": "model_call",
                    "model_call_id": "mc-1",
                    "usage": {
                        "inputTokens": 100,
                        "outputTokens": 40,
                        "cacheReadTokens": 900,
                        "cacheWriteTokens": 50,
                    },
                },
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "Hello!"}],
                    },
                },
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "Hello!",
                    "session_id": "sess-1",
                    "usage": {
                        "inputTokens": 200,
                        "outputTokens": 80,
                        "cacheReadTokens": 1800,
                        "cacheWriteTokens": 100,
                    },
                },
            ]
        )

        agent = AgentDef(
            name="coder",
            prompt="Say hello",
            system_prompt="Be concise.",
            working_dir=str(tmp_path),
        )
        with patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            output = await cursor_provider.execute(
                agent,
                {},
                "Say hello",
                event_callback=lambda et, data: events_seen.append((et, data)),
            )

        assert output.content == {"text": "Hello!"}
        assert output.model == "claude-sonnet-4"
        # Cache tokens folded back into input_tokens (200 + 1800 + 100 = 2100)
        assert output.input_tokens == 2100
        assert output.output_tokens == 80
        assert output.cache_read_tokens == 1800
        assert output.cache_write_tokens == 100
        assert output.tokens_used == 2180
        # Per-call last_call_input_tokens (100 + 900 + 50 = 1050)
        assert output.last_call_input_tokens == 1050
        assert output.partial is False
        assert output.continuation_state == "sess-1"

        event_types = [t for t, _ in events_seen]
        assert "agent_turn_start" in event_types
        assert "agent_reasoning" in event_types
        assert "agent_tool_start" in event_types
        assert "agent_tool_complete" in event_types
        assert "agent_message" in event_types

        assert captured[0]["cwd"] == str(tmp_path)
        assert "--workspace" in captured[0]["cmd"]
        assert "<system>" in captured[0]["stdin"]

    @pytest.mark.asyncio
    async def test_api_key_passed_in_env_never_in_argv(self, tmp_path: Path) -> None:
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "ok",
                    "session_id": "s1",
                }
            ]
        )
        with patch(
            "conductor.providers.cursor.resolve_cli_binary", return_value="/usr/local/bin/agent"
        ):
            provider = CursorProvider(
                api_key="super-secret-key", base_url="https://custom.cursor.sh"
            )

        agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
        with patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            await provider.execute(agent, {}, "hi")

        cmd = captured[0]["cmd"]
        assert "--api-key" not in cmd
        assert "super-secret-key" not in " ".join(cmd)
        assert captured[0]["env"]["CURSOR_API_KEY"] == "super-secret-key"
        assert captured[0]["env"]["CURSOR_API_ENDPOINT"] == "https://custom.cursor.sh"

    @pytest.mark.asyncio
    async def test_refuses_managed_workspace_and_non_empty_tools(
        self, cursor_provider: CursorProvider, tmp_path: Path
    ) -> None:
        ctx = ManagedWorkspaceContext(str(tmp_path), "cursor-inc", MagicMock())
        agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))

        with pytest.raises(ProviderError, match="managed local workspaces") as exc_info:
            await cursor_provider.execute(agent, {}, "hi", managed_workspace=ctx)
        assert exc_info.value.is_retryable is False

        with pytest.raises(ProviderError, match="tool allowlists") as exc_info2:
            await cursor_provider.execute(agent, {}, "hi", tools=["read_file"])
        assert exc_info2.value.is_retryable is False

    @pytest.mark.asyncio
    async def test_tools_empty_uses_ask_mode_without_force(
        self, cursor_provider: CursorProvider, tmp_path: Path
    ) -> None:
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [{"type": "result", "subtype": "success", "is_error": False, "result": "ok"}]
        )
        agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
        with patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            await cursor_provider.execute(agent, {}, "hi", tools=[])
        cmd = captured[0]["cmd"]
        assert "--mode" in cmd
        assert cmd[cmd.index("--mode") + 1] == "ask"
        assert "--force" not in cmd

    @pytest.mark.asyncio
    async def test_structured_output_parse_recovery_and_exhaustion(
        self, cursor_provider: CursorProvider, tmp_path: Path
    ) -> None:
        calls: list[dict[str, Any]] = []
        responses = [
            _make_ndjson(
                [
                    {"type": "system", "subtype": "init", "session_id": "sess-rec"},
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": "not valid json",
                        "session_id": "sess-rec",
                        "usage": {"inputTokens": 10, "outputTokens": 5},
                    },
                ]
            ),
            _make_ndjson(
                [
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "result": '{"answer": "fixed"}',
                        "session_id": "sess-rec",
                        "usage": {"inputTokens": 20, "outputTokens": 6},
                    },
                ]
            ),
        ]
        call_idx = 0

        async def _multi_runner(cmd: list[str], **kwargs: Any) -> SubprocessStreamResult:
            nonlocal call_idx
            calls.append({"cmd": list(cmd), "stdin": kwargs["stdin_payload"].decode("utf-8")})
            for line in responses[call_idx]:
                kwargs["on_line"](line)
            call_idx += 1
            return SubprocessStreamResult(returncode=0, stderr="")

        agent = AgentDef(
            name="structured",
            prompt="Return answer",
            working_dir=str(tmp_path),
            output={"answer": OutputField(type="string")},
        )
        with patch("conductor.providers.cursor.run_streaming_subprocess", new=_multi_runner):
            output = await cursor_provider.execute(agent, {}, "Return answer")

        assert output.content == {"answer": "fixed"}
        assert output.input_tokens == 30
        assert output.output_tokens == 11
        assert "--resume" in calls[1]["cmd"]
        assert "sess-rec" in calls[1]["cmd"]

        # Exhausted schema error raises ValidationError with failure_kind="schema_error"
        bad_schema_lines = _make_ndjson(
            [
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": '{"answer": 12345}',
                    "session_id": "sess-bad",
                }
            ]
        )
        agent_strict = AgentDef(
            name="strict",
            prompt="Return answer",
            working_dir=str(tmp_path),
            output={"answer": OutputField(type="string")},
            retry={"max_parse_recovery_attempts": 0},
        )
        with (
            patch(
                "conductor.providers.cursor.run_streaming_subprocess",
                new=_fake_stream(bad_schema_lines),
            ),
            pytest.raises(ValidationError) as exc_info,
        ):
            await cursor_provider.execute(agent_strict, {}, "Return answer")
        assert failure_kind_of(exc_info.value) == "schema_error"

    @pytest.mark.asyncio
    async def test_interrupt_returns_partial_output_and_preserves_recovery_record(
        self, cursor_provider: CursorProvider, tmp_path: Path
    ) -> None:
        lines = _make_ndjson(
            [
                {"type": "system", "subtype": "init", "session_id": "sess-int"},
                {
                    "type": "assistant",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "partial "}],
                    },
                },
            ]
        )
        agent = AgentDef(name="worker", prompt="Work", working_dir=str(tmp_path))
        identity = InvocationIdentity(workflow="wf", generation=1, step="worker", iteration=0)

        with (
            invocation_scope(identity),
            patch(
                "conductor.providers.cursor.run_streaming_subprocess",
                new=_fake_stream(lines, interrupted=True),
            ),
        ):
            output = await cursor_provider.execute(agent, {}, "Work")

        assert output.partial is True
        assert output.content == {"text": "partial "}
        assert output.continuation_state is None
        records = cursor_provider.get_resume_records()
        assert len(records) == 1
        assert records[0].session == "sess-int"

    @pytest.mark.asyncio
    async def test_session_key_continuity_and_generation_reset(
        self, cursor_provider: CursorProvider, tmp_path: Path
    ) -> None:
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [
                {"type": "system", "subtype": "init", "session_id": "sess-keyed"},
                {
                    "type": "result",
                    "subtype": "success",
                    "is_error": False,
                    "result": "done",
                    "session_id": "sess-keyed",
                },
            ]
        )
        agent = AgentDef(
            name="investigator",
            prompt="Step 1",
            working_dir=str(tmp_path),
            session_key="investigate",
        )
        with patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            await cursor_provider.execute(agent, {}, "Step 1")
            await cursor_provider.execute(agent, {}, "Step 2")

        assert "--resume" not in captured[0]["cmd"]
        assert "--resume" in captured[1]["cmd"]
        assert "sess-keyed" in captured[1]["cmd"]

        exported = cursor_provider.get_session_ids()
        assert any(k.startswith("cursor:") and v == "sess-keyed" for k, v in exported.items())

        await cursor_provider.reset_for_generation()
        assert cursor_provider.get_session_ids() == {}
        assert cursor_provider.get_resume_records() == []
