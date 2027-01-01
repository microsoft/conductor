"""Unit tests for AntigravityProvider (Antigravity CLI `agy`)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from conductor.config.schema import (
    AgentDef,
    OutputField,
    ProviderSettings,
    ReasoningConfig,
    RetryPolicy,
)
from conductor.exceptions import ProviderError, ValidationError, failure_kind_of
from conductor.execution.types import ManagedWorkspaceContext
from conductor.executor.agent import AgentExecutor
from conductor.providers._cli_subprocess import SubprocessStreamResult
from conductor.providers.antigravity import AntigravityMode, AntigravityProvider
from conductor.providers.capabilities import get_capabilities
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
def agy_provider() -> AntigravityProvider:
    with patch(
        "conductor.providers.antigravity.resolve_cli_binary", return_value="/usr/local/bin/agy"
    ):
        return AntigravityProvider()


class TestAntigravityCapabilitiesAndInit:
    def test_capabilities_contract(self) -> None:
        caps = get_capabilities("antigravity")
        assert caps.tier == "experimental"
        assert caps.mcp_tools is False
        assert caps.workflow_tools_passthrough is False
        assert caps.streaming_events is True
        assert caps.agent_reasoning_events is False
        assert caps.reasoning_effort == ("low", "medium", "high", "xhigh", "max")
        assert caps.structured_output == "native"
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
            patch("conductor.providers.antigravity.resolve_cli_binary", return_value=None),
            pytest.raises(ProviderError, match="Antigravity CLI"),
        ):
            AntigravityProvider()

    @pytest.mark.asyncio
    async def test_factory_rejects_temperature_and_max_tokens(self) -> None:
        with patch(
            "conductor.providers.antigravity.resolve_cli_binary", return_value="/usr/local/bin/agy"
        ):
            with pytest.raises(ProviderError, match="temperature"):
                await create_provider("antigravity", validate=False, temperature=0.3)
            with pytest.raises(ProviderError, match="max_tokens"):
                await create_provider("antigravity", validate=False, max_tokens=256)

    def test_provider_settings_field_compatibility(self) -> None:
        ps = ProviderSettings(
            name="antigravity",
            cli_path="/custom/agy",
            agy_mode="accept-edits",
            agy_sandbox=True,
            agy_skip_permissions=False,
            agy_disable_slash_commands=True,
        )
        assert ps.name == "antigravity"
        assert ps.agy_mode == "accept-edits"

        with pytest.raises(ValueError, match="only supported when name='antigravity'"):
            ProviderSettings(name="cursor", agy_sandbox=True)


class TestAntigravityExecution:
    async def test_omitted_tools_from_executor_use_cli_default_mode(
        self, agy_provider: AntigravityProvider, tmp_path: Path
    ) -> None:
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [{"event": "result", "result": {"status": "SUCCESS", "response": "ok"}}]
        )
        agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
        with patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            assert (await AgentExecutor(agy_provider).execute(agent, {})).content == {"text": "ok"}
        cmd = captured[0]["cmd"]
        assert "--mode" not in cmd
        assert cmd[cmd.index("--settings") + 1] == '{"agentMode":""}'
        assert "--dangerously-skip-permissions" not in cmd
        assert "--no-server" in cmd
        authored = agent.model_copy(update={"tools": []})
        with (
            patch(
                "conductor.providers.antigravity.run_streaming_subprocess", new=_fake_stream(lines)
            ),
            pytest.raises(ProviderError, match="agy_mode: plan.*read-only"),
        ):
            await AgentExecutor(agy_provider).execute(authored, {})
        with patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            await agy_provider.execute(authored, {}, "hi", tools=[], suppress_mcp_servers=True)
        cmd = captured[1]["cmd"]
        assert cmd[cmd.index("--mode") + 1] == "plan"

    @pytest.mark.asyncio
    async def test_streaming_events_effort_and_usage(
        self, agy_provider: AntigravityProvider, tmp_path: Path
    ) -> None:
        events_seen: list[tuple[str, dict[str, Any]]] = []
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [
                {"event": "init", "conversation_id": "conv-1", "init": {"cwd": str(tmp_path)}},
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-1",
                        "step_index": 0,
                        "state": "DONE",
                        "step_type": "user_input",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-1",
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "read_file",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-1",
                        "step_index": 1,
                        "state": "DONE",
                        "step_type": "read_file",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-1",
                        "step_index": 2,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "PONG",
                    },
                },
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-1",
                        "step_index": 2,
                        "state": "DONE",
                        "step_type": "agent_response",
                        "text_delta": "\n",
                        "usage": {
                            "input_tokens": 1200,
                            "output_tokens": 20,
                            "thinking_tokens": 10,
                            "cache_read_tokens": 300,
                            "total_tokens": 1220,
                        },
                    },
                },
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-1",
                        "status": "SUCCESS",
                        "response": "PONG\n",
                        "num_turns": 1,
                        "usage": {
                            "input_tokens": 1200,
                            "output_tokens": 20,
                            "thinking_tokens": 10,
                            "cache_read_tokens": 300,
                            "total_tokens": 1220,
                        },
                    },
                },
            ]
        )

        agent = AgentDef(
            name="pinger",
            model="gemini-4-neon-high",
            prompt="Say PONG",
            system_prompt="Keep it short.",
            working_dir=str(tmp_path),
            reasoning=ReasoningConfig(effort="high"),
        )
        with patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            output = await agy_provider.execute(
                agent,
                {},
                "Say PONG",
                event_callback=lambda et, data: events_seen.append((et, data)),
            )

        assert output.content == {"text": "PONG\n"}
        assert output.model == "gemini-4-neon-high"
        assert output.input_tokens == 1200
        assert output.output_tokens == 20
        assert output.cache_read_tokens == 300
        assert output.tokens_used == 1220
        assert output.last_call_input_tokens == 1200
        assert output.continuation_state == "conv-1"

        cmd = captured[0]["cmd"]
        assert "--input-format" in cmd
        assert "--output-format" in cmd
        assert "--effort" in cmd and cmd[cmd.index("--effort") + 1] == "high"
        assert "--model" in cmd and cmd[cmd.index("--model") + 1] == "gemini-4-neon-high"
        assert "--disable-slash-commands" in cmd
        assert cmd[-2:] == ["-p", ""]

        stdin_obj = json.loads(captured[0]["stdin"])
        assert stdin_obj["event"] == "user"
        assert "<system>" in stdin_obj["message"]["content"]
        assert "Say PONG" in stdin_obj["message"]["content"]

        event_types = [t for t, _ in events_seen]
        assert "agent_turn_start" in event_types
        assert "agent_tool_start" in event_types
        assert "agent_tool_complete" in event_types
        assert "agent_message" in event_types

    @pytest.mark.asyncio
    async def test_native_json_schema_structured_output(
        self, agy_provider: AntigravityProvider, tmp_path: Path
    ) -> None:
        captured: list[dict[str, Any]] = []
        lines = _make_ndjson(
            [
                {"event": "init", "conversation_id": "conv-json"},
                {
                    "event": "result",
                    "result": {
                        "conversation_id": "conv-json",
                        "status": "SUCCESS",
                        "response": '{"word":"PONG"}',
                        "structured_output": {"word": "PONG"},
                        "usage": {"input_tokens": 500, "output_tokens": 15, "total_tokens": 515},
                    },
                },
            ]
        )
        agent = AgentDef(
            name="structured",
            prompt="Return word",
            working_dir=str(tmp_path),
            output={"word": OutputField(type="string")},
        )
        with patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream(lines, captured=captured),
        ):
            output = await agy_provider.execute(agent, {}, "Return word")

        assert output.content == {"word": "PONG"}
        cmd = captured[0]["cmd"]
        assert "--json-schema" in cmd
        schema = json.loads(cmd[cmd.index("--json-schema") + 1])
        assert schema["type"] == "object"
        assert "word" in schema["properties"]
        assert schema["required"] == ["word"]

    @pytest.mark.asyncio
    async def test_structured_output_recovery_on_schema_violation(
        self, agy_provider: AntigravityProvider, tmp_path: Path
    ) -> None:
        calls: list[dict[str, Any]] = []
        responses = [
            _make_ndjson(
                [
                    {"event": "init", "conversation_id": "conv-rec"},
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "conv-rec",
                            "status": "SUCCESS",
                            "response": '{"word": 123}',
                            "structured_output": {"word": 123},
                            "usage": {
                                "input_tokens": 100,
                                "output_tokens": 10,
                                "total_tokens": 110,
                            },
                        },
                    },
                ]
            ),
            _make_ndjson(
                [
                    {
                        "event": "result",
                        "result": {
                            "conversation_id": "conv-rec",
                            "status": "SUCCESS",
                            "response": '{"word": "fixed"}',
                            "structured_output": {"word": "fixed"},
                            "usage": {
                                "input_tokens": 120,
                                "output_tokens": 12,
                                "total_tokens": 132,
                            },
                        },
                    },
                ]
            ),
        ]
        idx = 0

        async def _multi_runner(cmd: list[str], **kwargs: Any) -> SubprocessStreamResult:
            nonlocal idx
            calls.append({"cmd": list(cmd)})
            for line in responses[idx]:
                kwargs["on_line"](line)
            idx += 1
            return SubprocessStreamResult(returncode=0, stderr="")

        agent = AgentDef(
            name="structured",
            prompt="Return word",
            working_dir=str(tmp_path),
            output={"word": OutputField(type="string")},
        )
        with patch("conductor.providers.antigravity.run_streaming_subprocess", new=_multi_runner):
            output = await agy_provider.execute(agent, {}, "Return word")

        assert output.content == {"word": "fixed"}
        assert output.input_tokens == 220
        assert output.output_tokens == 22
        assert "--conversation" in calls[1]["cmd"]
        assert "conv-rec" in calls[1]["cmd"]

        # Exhausted schema error raises ValidationError classified as schema_error
        agent_strict = AgentDef(
            name="strict",
            prompt="Return word",
            working_dir=str(tmp_path),
            output={"word": OutputField(type="string")},
            retry=RetryPolicy(max_parse_recovery_attempts=0),
        )
        with (
            patch(
                "conductor.providers.antigravity.run_streaming_subprocess",
                new=_fake_stream(responses[0]),
            ),
            pytest.raises(ValidationError) as exc_info,
        ):
            await agy_provider.execute(agent_strict, {}, "Return word")
        assert failure_kind_of(exc_info.value) == "schema_error"

    @pytest.mark.asyncio
    async def test_refuses_managed_workspace_and_non_empty_tools(
        self, agy_provider: AntigravityProvider, tmp_path: Path
    ) -> None:
        ctx = ManagedWorkspaceContext(str(tmp_path), "agy-inc", MagicMock())
        agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))

        with pytest.raises(ProviderError, match="managed local workspaces") as exc_info:
            await agy_provider.execute(agent, {}, "hi", managed_workspace=ctx)
        assert exc_info.value.is_retryable is False

        with pytest.raises(ProviderError, match="tool allowlists") as exc_info2:
            await agy_provider.execute(agent, {}, "hi", tools=["read_file"])
        assert exc_info2.value.is_retryable is False

    @pytest.mark.asyncio
    async def test_interrupt_and_recovery_and_session_key_reset(
        self, agy_provider: AntigravityProvider, tmp_path: Path
    ) -> None:
        lines = _make_ndjson(
            [
                {"event": "init", "conversation_id": "conv-int"},
                {
                    "event": "step_update",
                    "step_update": {
                        "conversation_id": "conv-int",
                        "step_index": 1,
                        "state": "ACTIVE",
                        "step_type": "agent_response",
                        "text_delta": "partial text",
                    },
                },
            ]
        )
        agent = AgentDef(
            name="worker",
            prompt="Work",
            working_dir=str(tmp_path),
            session_key="k1",
        )
        identity = InvocationIdentity(workflow="wf", generation=1, step="worker", iteration=0)

        with (
            invocation_scope(identity),
            patch(
                "conductor.providers.antigravity.run_streaming_subprocess",
                new=_fake_stream(lines, interrupted=True),
            ),
        ):
            output = await agy_provider.execute(agent, {}, "Work")

        assert output.partial is True
        assert output.content == {"text": "partial text"}
        records = agy_provider.get_resume_records()
        assert len(records) == 1
        assert records[0].session == "conv-int"

        exported = agy_provider.get_session_ids()
        assert any(k.startswith("antigravity:") and v == "conv-int" for k, v in exported.items())

        await agy_provider.reset_for_generation()
        assert agy_provider.get_session_ids() == {}
        assert agy_provider.get_resume_records() == []


async def test_antigravity_terminal_status_and_shared_agent_prompt(
    agy_provider: AntigravityProvider, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = AgentDef(
        name="a",
        prompt="hi",
        working_dir=str(tmp_path),
        session_key="shared",
        system_prompt="system a",
    )
    b = agent.model_copy(update={"name": "b", "system_prompt": "system b"})
    captured: list[dict[str, Any]] = []
    lines = _make_ndjson(
        [
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "ok",
                    "conversation_id": "c",
                },
            }
        ]
    )
    with patch(
        "conductor.providers.antigravity.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        await agy_provider.execute(agent, {}, "hi")
        await agy_provider.execute(b, {}, "hi")
        await agy_provider.execute(b, {}, "hi")
    assert "system a" in captured[0]["stdin"]
    assert "system b" in captured[1]["stdin"]
    assert "system b" not in captured[2]["stdin"]
    ids = agy_provider.get_session_ids()
    await agy_provider.reset_for_generation()
    agy_provider.set_resume_session_ids(ids)
    with patch(
        "conductor.providers.antigravity.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        await agy_provider.execute(b, {}, "hi")
        await agy_provider.execute(agent, {}, "hi")
    assert "system b" not in captured[3]["stdin"]
    assert "system a" in captured[4]["stdin"]
    for events, match in (
        ([], "terminal result event"),
        ([{"event": "result", "result": {"status": 123}}], "non-string terminal status"),
        ([{"event": "result", "result": None}], "non-object terminal result"),
    ):
        with (
            patch(
                "conductor.providers.antigravity.run_streaming_subprocess",
                new=_fake_stream(_make_ndjson(events)),
            ),
            pytest.raises(ProviderError, match=match),
        ):
            await agy_provider.execute(agent, {}, "hi")
    monkeypatch.setenv("GITHUB_TOKEN", "ambient-secret")
    with (
        patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream([], returncode=2, stderr="prefix " * 1000 + "ambient-secret"),
        ),
        pytest.raises(ProviderError) as caught,
    ):
        await agy_provider.execute(agent, {}, "hi")
    assert "ambient-secret" not in str(caught.value)
    assert "prefix " * 900 not in str(caught.value)


def test_antigravity_permission_flag_is_explicit() -> None:
    with patch("conductor.providers.antigravity.resolve_cli_binary", return_value="/fake"):
        provider = AntigravityProvider(agy_skip_permissions=True)
    cmd = provider._build_command(
        model=None,
        effort=None,
        resume_conversation_id=None,
        json_schema=None,
        disable_tools=False,
        timeout_seconds=None,
    )
    assert "--dangerously-skip-permissions" in cmd
    with patch("conductor.providers.antigravity.resolve_cli_binary", return_value="/fake"):
        provider = AntigravityProvider(agy_mode="plan", agy_skip_permissions=True)
    cmd = provider._build_command(
        model=None,
        effort=None,
        resume_conversation_id=None,
        json_schema=None,
        disable_tools=False,
        timeout_seconds=None,
    )
    assert cmd[cmd.index("--mode") + 1] == "plan"
    assert "--dangerously-skip-permissions" not in cmd


@pytest.mark.parametrize("mode", [None, "auto", "accept-edits", "plan"])
@pytest.mark.parametrize("skip", [None, False, True])
def test_antigravity_explicit_mode_and_skip_matrix(
    mode: AntigravityMode | None, skip: bool | None
) -> None:
    with patch("conductor.providers.antigravity.resolve_cli_binary", return_value="/fake"):
        provider = AntigravityProvider(agy_mode=mode, agy_skip_permissions=skip)
    cmd = provider._build_command(
        model=None,
        effort=None,
        resume_conversation_id=None,
        json_schema=None,
        disable_tools=False,
        timeout_seconds=None,
    )
    if mode is None and not skip:
        assert "--mode" not in cmd
        assert cmd[cmd.index("--settings") + 1] == '{"agentMode":""}'
    else:
        assert "--settings" not in cmd
        assert cmd[cmd.index("--mode") + 1] == (mode or "auto")
    assert ("--dangerously-skip-permissions" in cmd) is (skip is True and mode != "plan")

    if mode == "plan" or mode is None and not skip:
        cmd = provider._build_command(
            model=None,
            effort=None,
            resume_conversation_id=None,
            json_schema=None,
            disable_tools=True,
            timeout_seconds=None,
        )
        assert cmd[cmd.index("--mode") + 1] == "plan"
        assert "--settings" not in cmd
        assert "--dangerously-skip-permissions" not in cmd


async def test_antigravity_factory_preserves_explicit_auto() -> None:
    with patch("conductor.providers.antigravity.resolve_cli_binary", return_value="/fake"):
        default = await create_provider("antigravity", validate=False)
        explicit = await create_provider(
            "antigravity",
            validate=False,
            provider_settings=ProviderSettings(name="antigravity", agy_mode="auto"),
        )
    assert isinstance(default, AntigravityProvider)
    assert isinstance(explicit, AntigravityProvider)
    assert default._agy_mode is None
    assert explicit._agy_mode == "auto"


@pytest.mark.parametrize("path", ["stream", "stderr", "stdout", "terminal"])
async def test_antigravity_exit_zero_denial_is_fatal_without_output(
    path: str, agy_provider: AntigravityProvider, tmp_path: Path
) -> None:
    agent = AgentDef(name="a", prompt="write", working_dir=str(tmp_path))
    denial = (
        'agy: no output produced — a tool required the "write_file" permission '
        "that headless mode cannot prompt for, so it was auto-denied."
    )
    lines = []
    stderr = ""
    if path == "stream":
        lines = _make_ndjson(
            [
                {
                    "event": "result",
                    "result": {"status": "SUCCESS", "denied_actions": [{"action": "write_file"}]},
                }
            ]
        )
    elif path == "stderr":
        lines = _make_ndjson([{"event": "result", "result": {"status": "SUCCESS", "response": ""}}])
        stderr = denial
    elif path == "stdout":
        lines = [denial]
    else:
        lines = _make_ndjson(
            [
                {
                    "event": "step_update",
                    "step_update": {
                        "state": "ERROR",
                        "step_type": "tool",
                        "tool_name": "write_file",
                        "tool_info": {"error": {"message": "user denied permission to write"}},
                    },
                },
                {"event": "result", "result": {"status": "SUCCESS", "response": ""}},
            ]
        )
    with (
        patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream(lines, stderr=stderr),
        ),
        pytest.raises(ProviderError, match="write_file.*no output") as caught,
    ):
        await agy_provider.execute(agent, {}, "write")
    assert caught.value.is_retryable is False
    assert "agy_skip_permissions: true" in str(caught.value)
    assert "agy_mode: auto / accept-edits" in str(caught.value)


async def test_antigravity_recovered_denial_keeps_answer(
    agy_provider: AntigravityProvider, tmp_path: Path
) -> None:
    agent = AgentDef(name="a", prompt="write", working_dir=str(tmp_path))
    lines = _make_ndjson(
        [
            {
                "event": "result",
                "result": {
                    "status": "SUCCESS",
                    "response": "I could not write, but here is an answer.",
                    "denied_actions": [{"action": "write_file"}],
                },
            }
        ]
    )
    with patch("conductor.providers.antigravity.run_streaming_subprocess", new=_fake_stream(lines)):
        output = await agy_provider.execute(agent, {}, "write")
    assert output.content == {"text": "I could not write, but here is an answer."}


async def test_antigravity_recovered_denial_keeps_plain_text_answer(
    agy_provider: AntigravityProvider, tmp_path: Path
) -> None:
    agent = AgentDef(name="a", prompt="write", working_dir=str(tmp_path))
    with patch(
        "conductor.providers.antigravity.run_streaming_subprocess",
        new=_fake_stream(
            ["I could not write, but here is an answer."],
            stderr='agy: a tool required the "write_file" permission; it was auto-denied.',
        ),
    ):
        output = await agy_provider.execute(agent, {}, "write")
    assert output.content == {"text": "I could not write, but here is an answer."}


@pytest.mark.parametrize(
    "diagnostic",
    ["unknown flag: --settings", 'unknown field "agentMode"', "invalid setting: agentMode"],
)
async def test_antigravity_rejects_unsupported_default_setting_without_fallback(
    diagnostic: str, agy_provider: AntigravityProvider, tmp_path: Path
) -> None:
    agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
    with (
        patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream([], stderr=diagnostic),
        ),
        pytest.raises(ProviderError, match="will not fall back to Auto") as caught,
    ):
        await agy_provider.execute(agent, {}, "hi")
    assert caught.value.is_retryable is False


async def test_antigravity_deadline_only_when_configured(tmp_path: Path) -> None:
    agent = AgentDef(name="a", prompt="hi", working_dir=str(tmp_path))
    lines = _make_ndjson([{"event": "result", "result": {"status": "SUCCESS"}}])
    with patch("conductor.providers.antigravity.resolve_cli_binary", return_value="/fake"):
        provider = AntigravityProvider()
    captured: list[dict[str, Any]] = []
    with patch(
        "conductor.providers.antigravity.run_streaming_subprocess",
        new=_fake_stream(lines, captured=captured),
    ):
        await provider.execute(agent, {}, "hi")
        await provider.execute(agent.model_copy(update={"max_session_seconds": 123}), {}, "hi")
    assert [item["timeout_seconds"] for item in captured] == [None, 123]
    assert captured[1]["cmd"][captured[1]["cmd"].index("--print-timeout") + 1] == "123s"
    with (
        patch(
            "conductor.providers.antigravity.run_streaming_subprocess",
            new=_fake_stream([], timed_out=True),
        ),
        pytest.raises(ProviderError, match="after 123 seconds under the configured") as caught,
    ):
        await provider.execute(agent.model_copy(update={"max_session_seconds": 123}), {}, "hi")
    assert "approval" not in str(caught.value)
