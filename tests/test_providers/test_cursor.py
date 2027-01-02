"""Unit tests for CursorProvider (Cursor Agent CLI)."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from pydantic import SecretStr

from conductor.config.schema import AgentDef, OutputField, ProviderSettings, RetryPolicy
from conductor.exceptions import ProviderError, ValidationError, failure_kind_of
from conductor.execution.types import ManagedWorkspaceContext
from conductor.executor.agent import AgentExecutor
from conductor.providers._cli_subprocess import SubprocessStreamResult, approval_prompt
from conductor.providers.capabilities import get_capabilities
from conductor.providers.cursor import CursorProvider
from conductor.providers.factory import create_provider
from conductor.session_resume import InvocationIdentity, invocation_scope

_WORKSPACE_TRUST_STDERR = """⚠ Workspace Trust Required

  Cursor Agent can execute code and access files in this directory.
  Do you trust the contents of this directory?

    /some/path

  To proceed, you can either:
    • Run 'agent' interactively to decide
    • Pass --trust, --yolo, or -f if you trust this directory
"""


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
            api_key=SecretStr("test-key"),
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
    async def test_omitted_tools_from_executor_are_not_read_only(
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
            output = await AgentExecutor(cursor_provider).execute(agent, {})
        assert output.content == {"text": "ok"}
        cmd = captured[0]["cmd"]
        assert "--mode" not in cmd
        assert "--force" not in cmd
        assert "--trust" not in cmd
        assert captured[0]["env"]["CURSOR_EMIT_MODEL_CALL_USAGE"] == "1"

        agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path), tools=[])
        with (
            patch("conductor.providers.cursor.run_streaming_subprocess", new=_fake_stream(lines)),
            pytest.raises(ProviderError, match="still retains built-in tools"),
        ):
            await AgentExecutor(cursor_provider).execute(agent, {})
        with patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            await cursor_provider.execute(agent, {}, "hi", tools=[], suppress_mcp_servers=True)
        cmd = captured[1]["cmd"]
        assert cmd[cmd.index("--mode") + 1] == "ask"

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
            retry=RetryPolicy(max_parse_recovery_attempts=0),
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


async def test_cursor_display_model_deltas_and_shared_agent_prompt(
    cursor_provider: CursorProvider, tmp_path: Path
) -> None:
    lines = _make_ndjson(
        [
            {"type": "system", "subtype": "init", "model": "Claude Sonnet 4 (Thinking)"},
            *[
                {
                    "type": "assistant",
                    "subtype": "delta",
                    "timestamp_ms": 1,
                    "message": {"content": [{"type": "text", "text": text}]},
                }
                for text in ("Hello", " ", "world")
            ],
            {
                "type": "assistant",
                "timestamp_ms": 2,
                "message": {"content": [{"type": "text", "text": "Hello world"}]},
            },
            {"type": "result", "result": "Hello world", "session_id": "s"},
        ]
    )
    captured: list[dict[str, Any]] = []
    events: list[dict[str, Any]] = []
    a = AgentDef(
        name="a",
        prompt="hi",
        working_dir=str(tmp_path),
        session_key="shared",
        system_prompt="system a",
        model="claude-sonnet-4",
    )
    b = a.model_copy(update={"name": "b", "system_prompt": "system b"})
    with patch(
        "conductor.providers.cursor.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        first = await cursor_provider.execute(
            a,
            {},
            "hi",
            event_callback=lambda event, data: events.append(data)
            if event == "agent_message"
            else None,
        )
        await cursor_provider.execute(b, {}, "hi")
        await cursor_provider.execute(b, {}, "hi")
    assert first.model == "claude-sonnet-4"
    assert [item["content"] for item in events] == ["Hello", " ", "world"]
    assert "system a" in captured[0]["stdin"]
    assert "system b" in captured[1]["stdin"]
    assert "system b" not in captured[2]["stdin"]

    ids = cursor_provider.get_session_ids()
    await cursor_provider.reset_for_generation()
    cursor_provider.set_resume_session_ids(ids)
    with patch(
        "conductor.providers.cursor.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        await cursor_provider.execute(b, {}, "hi")
        await cursor_provider.execute(a, {}, "hi")
    assert "system b" not in captured[3]["stdin"]
    assert "system a" in captured[4]["stdin"]
    auto = a.model_copy(update={"model": "auto", "session_key": None})
    with patch("conductor.providers.cursor.run_streaming_subprocess", new=_fake_stream(lines)):
        assert (await cursor_provider.execute(auto, {}, "hi")).model == "Claude Sonnet 4 (Thinking)"


async def test_cursor_terminal_empty_and_stderr_redaction(
    cursor_provider: CursorProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
    with (
        patch("conductor.providers.cursor.run_streaming_subprocess", new=_fake_stream([])),
        pytest.raises(ProviderError, match="terminal result event"),
    ):
        await cursor_provider.execute(agent, {}, "hi")
    monkeypatch.setenv("CURSOR_AUTH_TOKEN", "ambient-secret")
    with patch("conductor.providers.cursor.resolve_cli_binary", return_value="/fake"):
        provider = CursorProvider(api_key="explicit-secret")
        with pytest.raises(ProviderError, match="explicit api_key"):
            CursorProvider(base_url="https://example.test")
    stderr = "prefix " * 1000 + "ambient-secret explicit-secret"
    with (
        patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream([], returncode=2, stderr=stderr),
        ),
        pytest.raises(ProviderError) as caught,
    ):
        await provider.execute(agent, {}, "hi")
    assert "ambient-secret" not in str(caught.value)
    assert "explicit-secret" not in str(caught.value)
    assert "prefix " * 900 not in str(caught.value)


def test_cursor_workspace_trust_warning_is_an_approval_prompt() -> None:
    assert approval_prompt(_WORKSPACE_TRUST_STDERR)
    assert approval_prompt("Workspace Trust Required")
    assert approval_prompt("⚠ Workspace Trust Required")
    assert approval_prompt("⚠️ Workspace Trust Required")
    assert approval_prompt("  Do you trust the contents of this directory?")


@pytest.mark.parametrize("detect_at_exit", [False, True])
async def test_cursor_workspace_trust_stderr_refuses_approval_not_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, detect_at_exit: bool
) -> None:
    cli = tmp_path / "fake_cursor.py"
    cli.write_text(
        f"import sys\nsys.stderr.buffer.write({_WORKSPACE_TRUST_STDERR!r}.encode())\nsys.exit(1)\n",
        encoding="utf-8",
    )
    build_command = CursorProvider._build_command
    commands: list[list[str]] = []

    if detect_at_exit:

        def miss_stream_chunk(text: str) -> bool:
            return not text.endswith("\n") and approval_prompt(text)

        monkeypatch.setattr(
            "conductor.providers._cli_subprocess.approval_prompt", miss_stream_chunk
        )

    def fake_command(self: CursorProvider, **kwargs: Any) -> list[str]:
        cmd = build_command(self, **kwargs)
        commands.append(cmd)
        return [sys.executable, str(cli), *cmd[1:]]

    monkeypatch.setattr(CursorProvider, "_build_command", fake_command)
    provider = CursorProvider(cli_path=sys.executable)
    agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
    with pytest.raises(ProviderError) as caught:
        await provider.execute(agent, {}, "hi")
    error = caught.value
    assert "interactive approval" in str(error)
    assert "cursor_trust: true" in str(error)
    assert "login" not in str(error).lower()
    assert "agent status" not in str(error).lower()
    assert error.provider_name == "cursor"
    assert error.is_retryable is False
    assert len(commands) == 1
    assert not {"--trust", "--yolo", "-f", "--force"}.intersection(commands[0])


async def test_cursor_custom_endpoint_removes_ambient_auth(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CURSOR_API_KEY", "ambient-api")
    monkeypatch.setenv("CURSOR_AUTH_TOKEN", "ambient-token")
    with patch("conductor.providers.cursor.resolve_cli_binary", return_value="/fake"):
        provider = CursorProvider(api_key="explicit", base_url="https://example.test")
    env = provider._build_env()
    assert env["CURSOR_API_KEY"] == "explicit"
    assert "CURSOR_AUTH_TOKEN" not in env
    assert env["CURSOR_EMIT_MODEL_CALL_USAGE"] == "1"


def test_cursor_permission_flags_are_explicit() -> None:
    with patch("conductor.providers.cursor.resolve_cli_binary", return_value="/fake"):
        provider = CursorProvider(cursor_force=True, cursor_trust=True, cursor_approve_mcps=True)
    cmd = provider._build_command(
        cwd="/tmp", model=None, resume_session_id=None, disable_tools=False
    )
    assert "--force" in cmd and "--trust" in cmd and "--approve-mcps" in cmd
    for mode in ("ask", "plan"):
        with patch("conductor.providers.cursor.resolve_cli_binary", return_value="/fake"):
            provider = CursorProvider(
                cursor_mode=mode, cursor_force=True, cursor_trust=True, cursor_approve_mcps=True
            )
        cmd = provider._build_command(
            cwd="/tmp", model=None, resume_session_id=None, disable_tools=False
        )
        assert cmd[cmd.index("--mode") + 1] == mode
        assert not {"--force", "--trust", "--approve-mcps"}.intersection(cmd)


async def test_cursor_deadline_only_when_configured(tmp_path: Path) -> None:
    agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
    lines = _make_ndjson([{"type": "result", "result": "ok"}])
    with patch("conductor.providers.cursor.resolve_cli_binary", return_value="/fake"):
        provider = CursorProvider()
    captured: list[dict[str, Any]] = []
    with patch(
        "conductor.providers.cursor.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        await provider.execute(agent, {}, "hi")
        await provider.execute(agent.model_copy(update={"max_session_seconds": 123}), {}, "hi")
    assert [item["timeout_seconds"] for item in captured] == [None, 123]
    with (
        patch(
            "conductor.providers.cursor.run_streaming_subprocess",
            new=_fake_stream([], timed_out=True),
        ),
        pytest.raises(ProviderError, match="after 123 seconds under the configured") as caught,
    ):
        await provider.execute(agent.model_copy(update={"max_session_seconds": 123}), {}, "hi")
    assert "approval" not in str(caught.value)


async def test_cursor_alias_is_sent_unchanged_to_cli(tmp_path: Path) -> None:
    model = "claude-4.6-opus-high"
    agent = AgentDef(name="a", prompt="hi", model=model, working_dir=str(tmp_path))
    captured: list[dict[str, Any]] = []
    lines = _make_ndjson([{"type": "result", "result": "ok"}])
    with patch("conductor.providers.cursor.resolve_cli_binary", return_value="/fake"):
        provider = CursorProvider()
    with patch(
        "conductor.providers.cursor.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        output = await provider.execute(agent, {}, "hi")
    cmd = captured[0]["cmd"]
    assert cmd[cmd.index("--model") + 1] == model
    assert output.model == model
