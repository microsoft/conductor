"""Hermetic coverage of Agency configuration, execution and native routing."""

import asyncio
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from pydantic import ValidationError as PydanticValidationError

from conductor.config.schema import (
    AgencyAPISettings,
    AgencyCLISettings,
    AgentDef,
    OutputField,
    ProviderSettings,
    RouteDef,
    RuntimeConfig,
    ValidatorConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ProviderError, ValidationError
from conductor.execution.types import ManagedWorkspaceContext
from conductor.executor.agent import AgentExecutor
from conductor.providers.agency_api import AgencyAPIProvider
from conductor.providers.agency_cli import AgencyCLIProvider
from conductor.providers.capabilities import get_capabilities
from conductor.providers.factory import create_provider
from conductor.providers.registry import ProviderRegistry

JOB_ID = "test-org-12345678-1234-5678-9234-123456789abc"


def cli_events(*events: dict) -> bytes:
    return "\n".join(json.dumps(event) for event in events).encode("utf-8")


def successful_cli_output(text: str = '{"answer":"yes"}') -> bytes:
    return cli_events(
        {"type": "assistant.message", "data": {"content": text}},
        {"type": "result", "exitCode": 0},
    )


@pytest.fixture
def agent() -> AgentDef:
    return AgentDef(
        name="worker",
        prompt="Answer {{ question }}",
        output={"answer": OutputField(type="string")},
    )


@pytest.fixture
def api_settings() -> AgencyAPISettings:
    return AgencyAPISettings(
        endpoint="https://agency.example.test/api/agency",
        token_scope="api://example-test/.default",
        poll_interval_seconds=0.001,
        request={
            "context": {
                "repository": {
                    "organization": "test-org",
                    "$type": "ado",
                    "project": "test-project",
                    "repository": "test-repository",
                    "branch": "refs/heads/main",
                }
            },
            "compute": {"pipelineId": 42, "$type": "pipeline"},
        },
    )


@pytest.fixture
def credential() -> SimpleNamespace:
    return SimpleNamespace(
        get_token=AsyncMock(return_value=SimpleNamespace(token="test-only-token")),
        close=AsyncMock(),
    )


@pytest.fixture
def process(monkeypatch: pytest.MonkeyPatch) -> Mock:
    process = Mock(
        spec=asyncio.subprocess.Process,
        pid=123,
        returncode=0,
        communicate=AsyncMock(return_value=(successful_cli_output(), b"")),
        wait=AsyncMock(),
    )
    spawn = AsyncMock(return_value=process)

    async def wait() -> int | None:
        if spawn.await_count:
            stdout, stderr = await process.communicate()
            spawn.call_args.kwargs["stdout"].write(stdout)
            spawn.call_args.kwargs["stderr"].write(stderr)
        return process.returncode

    process.wait.side_effect = wait
    monkeypatch.setattr("conductor.providers.agency_cli.asyncio.create_subprocess_exec", spawn)
    return process


@pytest.fixture
def mcp_files(monkeypatch: pytest.MonkeyPatch) -> list[Path]:
    paths: list[Path] = []
    original = tempfile.NamedTemporaryFile

    def record(*args, **kwargs):
        handle = original(*args, **kwargs)
        paths.append(Path(handle.name))
        return handle

    monkeypatch.setattr("conductor.providers.agency_cli.tempfile.NamedTemporaryFile", record)
    return paths


def successful_logs(text: str = '{"answer":"yes"}') -> dict:
    return {
        "chatHistory": [
            {
                "role": {"label": "assistant"},
                "items": [
                    {"$type": "ReasoningContent", "text": "not the final answer"},
                    {"$type": "TextContent", "text": text},
                ],
            }
        ]
    }


def success_handler(request: httpx.Request) -> httpx.Response:
    if request.method == "POST":
        return httpx.Response(202, json={"jobId": JOB_ID})
    if request.url.path.endswith("/logs"):
        return httpx.Response(200, json=successful_logs())
    return httpx.Response(
        200, json={"state": "Completed", "result": "Success", "jobOutcomeType": "Succeeded"}
    )


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://agency.example.test",
        "https://",
        "https://user:secret@agency.example.test",
        "https://agency.example.test?token=x",
        "https://agency.example.test#fragment",
    ],
)
def test_api_rejects_unsafe_endpoints(api_settings: AgencyAPISettings, endpoint: str) -> None:
    with pytest.raises(PydanticValidationError, match="HTTPS"):
        AgencyAPISettings(**{**api_settings.model_dump(), "endpoint": endpoint})


@pytest.mark.parametrize(
    "repository",
    [
        {"$type": "github"},
        {"$type": "ado", "organization": "test-org"},
    ],
)
def test_api_requires_explicit_ado_target(
    api_settings: AgencyAPISettings, repository: dict
) -> None:
    with pytest.raises(PydanticValidationError, match="repository"):
        AgencyAPISettings(
            **{**api_settings.model_dump(), "request": {"context": {"repository": repository}}}
        )


def test_provider_settings_round_trip(api_settings: AgencyAPISettings) -> None:
    settings = ProviderSettings(name="agency-api", agency_api=api_settings)
    assert ProviderSettings.model_validate(settings.model_dump()) == settings
    assert settings.model_dump()["agency_api"]["request"] == api_settings.request
    with pytest.raises(PydanticValidationError, match="only supported"):
        ProviderSettings(name="copilot", agency_api=api_settings)
    with pytest.raises(PydanticValidationError, match="required"):
        ProviderSettings(name="agency-api")
    assert ProviderSettings(name="copilot").model_dump() == "copilot"


@pytest.mark.asyncio
async def test_cli_argv_tool_scope_and_working_directory(
    agent: AgentDef,
    process: SimpleNamespace,
    tmp_path: Path,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    provider = AgencyCLIProvider(
        AgencyCLISettings(command="test-agency", profile="test-profile", plugins=["test-plugin"]),
        default_model="test-model",
    )
    agent = agent.model_copy(update={"working_dir": str(tmp_path), "tools": ["view"]})
    events = Mock()
    result = await provider.execute(
        agent, {}, "Answer a question", tools=["view"], event_callback=events
    )
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert argv[:2] == ("test-agency", "copilot")
    prompt_index = argv.index("--") + 1
    assert argv[prompt_index].startswith("--prompt=")
    assert "--output-format=json" in argv
    assert "--silent" not in argv
    assert "output schema" in argv[prompt_index]
    assert not any(argument.startswith("--prompt=") for argument in argv[:prompt_index])
    assert argv[argv.index("--available-tools") + 1 : argv.index("--stream")] == ("view",)
    assert argv[-1] == "--model=test-model"
    assert cli_asyncio.create_subprocess_exec.call_args.kwargs["cwd"] == str(tmp_path)
    assert "--autopilot" in argv
    assert "--allow-all" in argv
    assert not any(flag in argv for flag in ("--allow-all-tools", "--trust-folder"))
    assert result.content == {"answer": "yes"}
    assert result.tokens_used is None
    assert result.continuation_state is None
    assert result.model == "test-model"
    assert events.call_args_list[-1].args == ("agent_message", {"content": '{"answer":"yes"}'})
    await provider.close()


@pytest.mark.asyncio
async def test_cli_reads_confirmed_completion_summary_without_assistant_text(
    agent: AgentDef, process: Mock
) -> None:
    process.communicate.return_value = (
        cli_events(
            {"type": "assistant.message", "data": {"content": "Completing the task."}},
            {
                "type": "tool.execution_complete",
                "data": {"success": True, "result": {"content": "not the final answer"}},
            },
            {
                "type": "session.task_complete",
                "data": {"summary": '{"answer":"yes"}', "success": True},
            },
            {"type": "result", "exitCode": 0},
        ),
        b"",
    )
    callback = Mock()
    result = await AgencyCLIProvider(AgencyCLISettings(autopilot=True)).execute(
        agent, {}, "Answer", tools=[], event_callback=callback
    )
    assert result.content == {"answer": "yes"}
    assert callback.call_args.args == ("agent_message", {"content": '{"answer":"yes"}'})


@pytest.mark.asyncio
async def test_cli_uses_last_assistant_message_not_reasoning_or_tool_output(
    agent: AgentDef, process: Mock
) -> None:
    process.communicate.return_value = (
        cli_events(
            {"type": "assistant.message", "data": {"content": '{"answer":"earlier"}'}},
            {"type": "assistant.reasoning", "data": {"content": '{"answer":"reasoning"}'}},
            {"type": "tool.execution_complete", "data": {"result": '{"answer":"tool"}'}},
            {"type": "assistant.message", "data": {"content": '{"answer":"yes"}'}},
            {"type": "result", "exitCode": 0},
        ),
        b"",
    )
    result = await AgencyCLIProvider().execute(agent, {}, "Answer", tools=[])
    assert result.content == {"answer": "yes"}


@pytest.mark.asyncio
async def test_cli_preserves_unicode_line_separators_in_jsonl_content(
    agent: AgentDef, process: Mock
) -> None:
    answer = "first\u2028second\u0085third"
    event = {
        "type": "assistant.message",
        "data": {"content": json.dumps({"answer": answer}, ensure_ascii=False)},
    }
    process.communicate.return_value = (
        b"\xef\xbb\xbf\r\n"
        + json.dumps(event, ensure_ascii=False).encode("utf-8")
        + b'\r\n{"type":"result","exitCode":0}\r\n\r\n',
        b"",
    )
    result = await AgencyCLIProvider().execute(agent, {}, "Answer", tools=[])
    assert result.content == {"answer": answer}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "events",
    [
        [{"type": "assistant.reasoning", "data": {"content": '{"answer":"yes"}'}}],
        [{"type": "tool.execution_complete", "data": {"result": '{"answer":"yes"}'}}],
        [
            {"type": "assistant.message", "data": {"content": '{"answer":"earlier"}'}},
            {
                "type": "assistant.message",
                "data": {
                    "content": "",
                    "toolRequests": [
                        {"name": "task_complete", "arguments": {"summary": '{"answer":"yes"}'}}
                    ],
                },
            },
        ],
    ],
)
async def test_cli_rejects_reasoning_tools_and_unconfirmed_completion(
    agent: AgentDef, process: Mock, events: list[dict]
) -> None:
    process.communicate.return_value = (
        cli_events(*events, {"type": "result", "exitCode": 0}),
        b"",
    )
    with pytest.raises(ProviderError, match="no final assistant text"):
        await AgencyCLIProvider().execute(agent, {}, "Answer", tools=[])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stdout,error",
    [
        (b"private-native-output", "invalid JSONL"),
        (b"[]", "invalid JSONL event"),
        (b'{"answer":"yes"}', "invalid JSONL event"),
        (cli_events({"type": "assistant.message", "data": []}), "invalid assistant event"),
        (
            cli_events({"type": "assistant.message", "data": {"content": 42}}),
            "invalid assistant text",
        ),
        (
            cli_events({"type": "session.task_complete", "data": {"success": False}}),
            "unsuccessful task completion",
        ),
        (
            cli_events({"type": "session.task_complete", "data": {"success": True, "summary": 42}}),
            "invalid task completion summary",
        ),
        (
            cli_events({"type": "session.task_complete", "data": {"success": True, "summary": ""}}),
            "invalid task completion summary",
        ),
        (cli_events({"type": "result", "exitCode": 1}), "unsuccessful final result"),
        (cli_events({"type": "result", "exitCode": False}), "unsuccessful final result"),
        (cli_events({"type": "result"}), "unsuccessful final result"),
        (
            cli_events({"type": "assistant.message", "data": {"content": '{"answer":"yes"}'}}),
            "missing final result",
        ),
        (
            successful_cli_output() + b'\n{"type":"result","exitCode":0}',
            "after the final result",
        ),
        (successful_cli_output() + b"\nprivate-native-output", "after the final result"),
    ],
)
async def test_cli_rejects_malformed_or_incomplete_protocol(
    agent: AgentDef, process: Mock, stdout: bytes, error: str
) -> None:
    process.communicate.return_value = (stdout, b"")
    callback = Mock()
    with pytest.raises(ProviderError, match=error) as caught:
        await AgencyCLIProvider().execute(agent, {}, "Answer", tools=[], event_callback=callback)
    assert not caught.value.is_retryable
    assert "private-native-output" not in str(caught.value)
    assert not any(call.args[0] == "agent_message" for call in callback.call_args_list)


@pytest.mark.asyncio
async def test_cli_does_not_resume_parent_agency_session(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    inherited = {
        "AGENCY_SESSION_ID": "12345678-1234-4678-9234-123456789abc",
        "AGENCY_LOG_SESSION_DIR": str(tmp_path / "parent-logs"),
        "COPILOT_AGENT_SESSION_ID": "parent-correlation",
        "COPILOT_CUSTOM_INSTRUCTIONS_DIRS": str(tmp_path / "instructions"),
        "COPILOT_ALLOW_ALL": "false",
        "AZURE_TENANT_ID": "test-tenant",
    }
    for key, value in inherited.items():
        monkeypatch.setenv(key, value)
    provider = AgencyCLIProvider()
    await provider.execute(agent, {}, "Answer", tools=[])
    launch = cli_asyncio.create_subprocess_exec.call_args
    child_env = launch.kwargs.get("env", os.environ)
    assert "AGENCY_SESSION_ID" not in child_env
    for key, value in inherited.items():
        assert os.environ[key] == value
        if key != "AGENCY_SESSION_ID":
            assert child_env[key] == value
    assert not any(argument.startswith("--session-id") for argument in launch.args)
    await provider.close()


@pytest.mark.asyncio
async def test_cli_collects_output_without_waiting_for_inherited_pipe_eof(
    agent: AgentDef, process: Mock
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    async def exited() -> int:
        capture = cli_asyncio.create_subprocess_exec.call_args.kwargs
        assert capture["stdout"] != asyncio.subprocess.PIPE
        assert capture["stderr"] != asyncio.subprocess.PIPE
        capture["stdout"].write(successful_cli_output())
        return 0

    process.wait.side_effect = exited
    process.communicate.side_effect = AssertionError("Inherited pipes must not block collection")
    result = await AgencyCLIProvider().execute(agent, {}, "Answer", tools=[])
    assert result.content == {"answer": "yes"}
    process.communicate.assert_not_awaited()
    capture = cli_asyncio.create_subprocess_exec.call_args.kwargs
    assert capture["stdout"].closed
    assert capture["stderr"].closed


@pytest.mark.asyncio
async def test_cli_cleanup_failure_retains_process_for_close_retry(
    agent: AgentDef, process: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider = AgencyCLIProvider()
    stop = AsyncMock(side_effect=[ProviderError("cleanup denied", is_retryable=False), None])
    monkeypatch.setattr(provider, "_stop", stop)
    with pytest.raises(ProviderError, match="cleanup denied"):
        await provider.execute(agent, {}, "Answer", tools=[])
    assert process in provider._processes
    await provider.close()
    assert stop.await_count == 2


@pytest.mark.parametrize("value", ["", "   ", 123, ["logs"]])
def test_cli_rejects_invalid_log_dir_config(value: object) -> None:
    with pytest.raises(PydanticValidationError):
        AgencyCLISettings(log_dir=value)


async def test_cli_log_dir_load_serialization_and_engine_restore(
    process: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from conductor.config.loader import load_config_string

    directory = tmp_path / "event-logs"
    monkeypatch.setenv("CONDUCTOR_EVENT_LOG_DIR", str(directory))
    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: command)
    config = load_config_string("""
workflow:
  name: agency-captures
  entry_point: worker
  runtime:
    provider:
      name: agency-cli
      agency_cli:
        log_dir: "${CONDUCTOR_EVENT_LOG_DIR}"
agents:
  - name: worker
    prompt: Answer
    tools: []
    routes: [{to: $end}]
""")
    assert config.workflow.runtime.provider.agency_cli.log_dir == "${CONDUCTOR_EVENT_LOG_DIR}"
    restored = WorkflowConfig.model_validate_json(config.model_dump_json())
    async with ProviderRegistry(restored) as registry:
        await WorkflowEngine(restored, registry=registry).run({})
    assert len(list(directory.glob("*.log"))) == 2

    # Restored configuration resolves against the new execution environment.
    restored_settings = restored.workflow.runtime.provider.agency_cli
    provider = AgencyCLIProvider(restored_settings)
    next_directory = tmp_path / "resumed-logs"
    monkeypatch.setenv("CONDUCTOR_EVENT_LOG_DIR", str(next_directory))
    await provider.execute(AgentDef(name="worker", prompt="Answer"), {}, "Answer")
    assert len(list(next_directory.glob("*.log"))) == 2
    await provider.close()


@pytest.mark.parametrize("value", [None, "", "   "])
async def test_cli_log_dir_rejects_unset_or_empty_env_before_launch(
    agent: AgentDef, process: Mock, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    from conductor.config.loader import load_config_string
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.delenv("CONDUCTOR_EVENT_LOG_DIR", raising=False)
    if value is not None:
        monkeypatch.setenv("CONDUCTOR_EVENT_LOG_DIR", value)
    config = load_config_string(
        json.dumps(
            {
                "workflow": {
                    "name": "missing-capture-directory",
                    "entry_point": "worker",
                    "runtime": {
                        "provider": {
                            "name": "agency-cli",
                            "agency_cli": {"log_dir": "${CONDUCTOR_EVENT_LOG_DIR}/logs"},
                        }
                    },
                },
                "agents": [{"name": "worker", "prompt": "Answer", "routes": [{"to": "$end"}]}],
            }
        )
    )
    provider = AgencyCLIProvider(config.workflow.runtime.provider.agency_cli)
    with pytest.raises(ProviderError, match="missing or empty") as error:
        await provider.execute(agent, {}, "private prompt")
    assert not error.value.is_retryable
    cli_asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.parametrize("kind", ["file", "nul", "denied", "recursive"])
async def test_cli_log_dir_refuses_invalid_or_unwritable_path(
    agent: AgentDef, process: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    path = tmp_path / "captures"
    configured = str(path)
    if kind == "file":
        path.write_text("not a directory")
    elif kind == "nul":
        configured += "\x00"
    elif kind == "recursive":
        monkeypatch.setenv("CONDUCTOR_EVENT_LOG_DIR", "${CONDUCTOR_EVENT_LOG_DIR}")
        configured = "${CONDUCTOR_EVENT_LOG_DIR}"
    else:
        monkeypatch.setattr(
            "conductor.providers.agency_cli.os.open",
            Mock(side_effect=PermissionError("private filesystem diagnostic")),
        )
    with pytest.raises(ProviderError, match="log_dir") as error:
        await AgencyCLIProvider(AgencyCLISettings(log_dir=configured)).execute(agent, {}, "Answer")
    assert not error.value.is_retryable
    assert "private filesystem diagnostic" not in str(error.value)
    cli_asyncio.create_subprocess_exec.assert_not_awaited()


async def test_cli_log_dir_unique_live_readable_concurrent_and_retry_captures(
    agent: AgentDef,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    captures = []
    both_started = asyncio.Event()

    async def spawn(*args, **kwargs):
        captures.append(kwargs)
        kwargs["stdout"].write(successful_cli_output())
        kwargs["stderr"].write(b"private stderr\x00\xff")
        assert Path(kwargs["stdout"].name).read_bytes() == successful_cli_output()
        assert Path(kwargs["stderr"].name).read_bytes() == b"private stderr\x00\xff"
        assert kwargs["stdout"] != asyncio.subprocess.PIPE
        assert kwargs["stderr"] != asyncio.subprocess.PIPE
        if len(captures) >= 2:
            both_started.set()
        return Mock(returncode=0, wait=AsyncMock(side_effect=both_started.wait))

    monkeypatch.setattr("conductor.providers.agency_cli.asyncio.create_subprocess_exec", spawn)
    provider = AgencyCLIProvider(AgencyCLISettings(log_dir=str(tmp_path / "logs")))
    unsafe_agent = agent.model_copy(update={"name": "../CON:<worker>[item]/" + "x" * 100})
    results = await asyncio.gather(
        provider.execute(unsafe_agent, {}, "private prompt"),
        provider.execute(unsafe_agent, {}, "private prompt"),
    )
    await provider.execute(unsafe_agent, {}, "private prompt")
    assert all(result.content == {"answer": "yes"} for result in results)
    paths = [Path(capture[stream].name) for capture in captures for stream in ("stdout", "stderr")]
    assert len(set(paths)) == 6
    for capture in captures:
        stdout, stderr = (Path(capture[stream].name) for stream in ("stdout", "stderr"))
        assert stdout.name.removesuffix(".stdout.log") == stderr.name.removesuffix(".stderr.log")
        assert stdout.parent == (tmp_path / "logs").resolve()
        assert len(stdout.name.removesuffix(".stdout.log").rsplit("-", 1)[1]) == 32
        assert capture["stdout"].closed and capture["stderr"].closed
    await provider.close()
    assert all(path.exists() and str(path) in caplog.text for path in paths)
    assert "private prompt" not in caplog.text
    assert "private stderr" not in caplog.text


@pytest.mark.parametrize("outcome", ["failure", "parse", "timeout", "cancel", "launch"])
async def test_cli_log_dir_retained_and_handles_closed_on_failure(
    agent: AgentDef, process: Mock, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, outcome: str
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    provider = AgencyCLIProvider(AgencyCLISettings(log_dir=str(tmp_path)), max_session_seconds=0.01)
    started = asyncio.Event()
    stop = AsyncMock()
    monkeypatch.setattr(provider, "_stop", stop)
    if outcome == "failure":
        process.returncode = 1
    elif outcome == "parse":
        process.communicate.return_value = (b"invalid-jsonl", b"private stderr")
    elif outcome == "launch":
        cli_asyncio.create_subprocess_exec.side_effect = OSError("private launch error")
    else:

        async def wait():
            capture = cli_asyncio.create_subprocess_exec.call_args.kwargs
            capture["stdout"].write(b"partial stdout")
            capture["stderr"].write(b"partial stderr")
            started.set()
            await asyncio.Event().wait()

        process.wait.side_effect = wait
    if outcome == "cancel":
        task = asyncio.create_task(provider.execute(agent, {}, "Answer"))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ProviderError):
            await provider.execute(agent, {}, "Answer")
    capture = cli_asyncio.create_subprocess_exec.call_args.kwargs
    assert capture["stdout"].closed and capture["stderr"].closed
    assert len(list(tmp_path.glob("*.log"))) == 2
    if outcome in ("timeout", "cancel"):
        assert Path(capture["stdout"].name).read_bytes() == b"partial stdout"
        assert Path(capture["stderr"].name).read_bytes() == b"partial stderr"
    if outcome != "launch":
        stop.assert_awaited_once_with(process)
    assert not provider._processes
    await provider.close()


@pytest.mark.asyncio
async def test_cli_output_capture_error_is_redacted_and_prevents_launch(
    agent: AgentDef, process: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setattr(
        "conductor.providers.agency_cli.tempfile.TemporaryFile",
        Mock(side_effect=OSError("private-filesystem-detail")),
    )
    with pytest.raises(ProviderError, match="Cannot capture Agency CLI output") as error:
        await AgencyCLIProvider().execute(agent, {}, "Answer")
    assert "private-filesystem-detail" not in str(error.value)
    assert not error.value.is_retryable
    cli_asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_native_credit_budget_rejection_is_actionable_and_redacted(
    agent: AgentDef, process: Mock
) -> None:
    process.returncode = 1
    process.communicate.return_value = (
        b"",
        b'error: Invalid value for --max-ai-credits: "0.5". Use at least 30 AI credits.\n'
        b"private-native-diagnostic",
    )
    with pytest.raises(ProviderError, match="rejected max_ai_credits") as error:
        await AgencyCLIProvider(AgencyCLISettings(max_ai_credits=0.5)).execute(
            agent, {}, "Answer", tools=[]
        )
    assert not error.value.is_retryable
    assert "minimum AI-credit budget" in error.value.suggestion
    assert "private-native-diagnostic" not in str(error.value)


@pytest.mark.asyncio
async def test_cli_explicit_empty_tools_never_uses_native_defaults(
    agent: AgentDef,
    process: SimpleNamespace,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    provider = AgencyCLIProvider()
    await provider.execute(agent, {}, "Answer", tools=[])
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert argv[argv.index("--available-tools") + 1] == "--stream"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "options,expected",
    [
        ({}, ("--autopilot", "--allow-all")),
        ({"autopilot": False}, ("--mode=interactive", "--allow-all")),
        ({"autopilot": True}, ("--autopilot", "--allow-all")),
        ({"autopilot": None}, ("--allow-all",)),
        ({"allow_all": False}, ("--autopilot",)),
        ({"autopilot": False, "allow_all": False}, ("--mode=interactive",)),
        ({"autopilot": None, "allow_all": False}, ()),
        (
            {
                "autopilot": True,
                "max_autopilot_continues": 0,
                "max_ai_credits": 0.25,
                "copilot_args": ["--no-color", "--log-level=warning"],
            },
            (
                "--autopilot",
                "--allow-all",
                "--max-autopilot-continues=0",
                "--max-ai-credits=0.25",
                "--no-color",
                "--log-level=warning",
            ),
        ),
    ],
)
async def test_cli_startup_flags_only_come_from_declared_settings(
    agent: AgentDef, process: Mock, options: dict, expected: tuple[str, ...]
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    await AgencyCLIProvider(AgencyCLISettings.model_validate(options)).execute(
        agent, {}, "Answer", tools=[]
    )
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert argv[argv.index("--stream") + 2 :] == expected
    assert argv[argv.index("--available-tools") + 1] == "--stream"


@pytest.mark.parametrize(
    "options",
    [
        {"autopilot": "true"},
        {"autopilot": 1},
        {"allow_all": "true"},
        {"allow_all": 1},
        {"allow_all": None},
        {"autopilot": True, "max_autopilot_continues": -1},
        {"autopilot": True, "max_autopilot_continues": 1.5},
        {"autopilot": True, "max_autopilot_continues": True},
        {"autopilot": None, "max_autopilot_continues": 2},
        {"autopilot": False, "max_autopilot_continues": 2},
        {"max_ai_credits": 0},
        {"max_ai_credits": float("nan")},
        {"max_ai_credits": float("inf")},
        {"max_ai_credits": True},
        {"copilot_args": ["--log-level=info", "--log-level=debug"]},
        {"copilot_args": ["--log-level=unsupported"]},
        {"copilot_args": ["--log-level", "warning"]},
    ],
)
def test_cli_rejects_invalid_startup_settings(options: dict) -> None:
    with pytest.raises(PydanticValidationError):
        AgencyCLISettings.model_validate(options)


@pytest.mark.parametrize(
    "argument",
    [
        "--allow-all",
        "--allow-all-tools",
        "--yolo",
        "--allow-all-paths",
        "--allow-all-urls",
        "--trust-folder=.",
        "--prompt=override",
        "--model=override",
        "--additional-mcp-config=@override.json",
        "--available-tools=*",
        "--output-format=json",
        "--stream=on",
        "--resume=last",
        "--reasoning-effort=high",
        "--context=long_context",
        "--autopilot",
        "--max-ai-credits=20",
        "--",
        "--no-color\n--allow-all",
    ],
)
def test_cli_rejects_unmanaged_startup_arguments(argument: str) -> None:
    with pytest.raises(PydanticValidationError):
        AgencyCLISettings.model_validate({"copilot_args": [argument]})


def test_cli_revalidates_programmatic_startup_settings_before_launch(process: Mock) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    settings = AgencyCLISettings().model_copy(
        update={"copilot_args": ["--allow-all-tools", "--prompt=private-value"]}
    )
    with pytest.raises(ProviderError, match="Invalid Agency CLI startup settings") as error:
        AgencyCLIProvider(settings)
    assert not error.value.is_retryable
    assert "private-value" not in str(error.value)
    cli_asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_snapshots_caller_owned_startup_arguments(agent: AgentDef, process: Mock) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    settings = AgencyCLISettings(copilot_args=["--no-color"])
    provider = AgencyCLIProvider(settings)
    settings.copilot_args.append("--log-level=debug")
    await provider.execute(agent, {}, "Answer")
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert "--no-color" in argv
    assert "--log-level=debug" not in argv


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider_config,autopilot,allow_all",
    [
        ("agency-cli", True, True),
        ({"name": "agency-cli", "agency_cli": {}}, True, True),
        *[
            (
                {"name": "agency-cli", "agency_cli": {"autopilot": mode, "allow_all": grant}},
                mode,
                grant,
            )
            for mode in (True, False)
            for grant in (True, False)
        ],
    ],
)
async def test_cli_workflow_modes_reach_every_agent_after_restore(
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    provider_config: str | dict,
    autopilot: bool,
    allow_all: bool,
) -> None:
    from conductor.config.loader import load_config_string
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: command)
    config = load_config_string(
        json.dumps(
            {
                "workflow": {
                    "name": "agency-default-modes",
                    "entry_point": "first",
                    "runtime": {"provider": provider_config},
                },
                "agents": [
                    {
                        "name": "first",
                        "prompt": "Answer",
                        "tools": [],
                        "routes": [{"to": "second"}],
                    },
                    {
                        "name": "second",
                        "prompt": "Answer again",
                        "tools": [],
                        "routes": [{"to": "$end"}],
                    },
                ],
            }
        )
    )
    restored = WorkflowConfig.model_validate(config.model_dump())
    async with ProviderRegistry(restored) as registry:
        await WorkflowEngine(restored, registry=registry).run({})
    assert cli_asyncio.create_subprocess_exec.await_count == 2
    for call in cli_asyncio.create_subprocess_exec.call_args_list:
        assert ("--autopilot" in call.args) is autopilot
        assert ("--mode=interactive" in call.args) is (not autopilot)
        assert ("--allow-all" in call.args) is allow_all
        assert call.args[call.args.index("--available-tools") + 1] == "--stream"


@pytest.mark.asyncio
async def test_cli_workflow_startup_settings_reach_every_agent(
    process: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    from conductor.config.loader import load_config_string
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: command)
    config = load_config_string("""
workflow:
  name: agency-startup
  entry_point: first
  runtime:
    provider:
      name: agency-cli
      agency_cli:
        autopilot: true
        max_autopilot_continues: 3
        max_ai_credits: 1.5
        copilot_args: ["--disable-client-telemetry", "--log-level=error"]
agents:
  - name: first
    prompt: Answer
    tools: []
    output:
      answer: {type: string}
    routes:
      - to: second
  - name: second
    prompt: Answer again
    tools: []
    output:
      answer: {type: string}
    routes:
      - to: $end
output:
  answer: "{{ second.output.answer }}"
""")
    restored = WorkflowConfig.model_validate(config.model_dump())
    assert restored.workflow.runtime.provider == config.workflow.runtime.provider
    async with ProviderRegistry(restored) as registry:
        result = await WorkflowEngine(restored, registry=registry).run({})
    assert result == {"answer": "yes"}
    assert cli_asyncio.create_subprocess_exec.await_count == 2
    for call in cli_asyncio.create_subprocess_exec.call_args_list:
        argv = call.args
        assert argv[argv.index("--stream") + 2 :] == (
            "--autopilot",
            "--allow-all",
            "--max-autopilot-continues=3",
            "--max-ai-credits=1.5",
            "--disable-client-telemetry",
            "--log-level=error",
        )
        assert argv[argv.index("--available-tools") + 1] == "--stream"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "exit_code,stdout,error",
    [
        (1, b'{"answer":"yes"}', "exited with code 1"),
        (0, b"", "missing final result"),
        (0, b"\xff", "invalid UTF-8"),
        (0, successful_cli_output('{"answer":42}'), "wrong type"),
    ],
)
async def test_cli_rejects_failed_or_invalid_results(
    agent: AgentDef,
    process: SimpleNamespace,
    exit_code: int,
    stdout: bytes,
    error: str,
    mcp_files: list[Path],
) -> None:
    process.returncode = exit_code
    process.communicate.return_value = (stdout, b"private stderr is not exposed")
    with pytest.raises((ProviderError, ValidationError), match=error):
        await AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}}).execute(
            agent, {}, "Answer"
        )
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()


@pytest.mark.asyncio
async def test_cli_timeout_stops_owned_process(
    agent: AgentDef,
    process: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
) -> None:
    process.returncode = None

    async def communicate() -> tuple[bytes, bytes]:
        await asyncio.Event().wait()
        return b"", b""

    async def terminate(owned_process: Mock) -> None:
        assert owned_process is process
        process.returncode = -9

    process.communicate.side_effect = communicate
    stop = AsyncMock(side_effect=terminate)
    monkeypatch.setattr(AgencyCLIProvider, "_stop", stop)
    with pytest.raises(ProviderError, match="time limit"):
        await AgencyCLIProvider(
            max_session_seconds=0.01, mcp_servers={"docs": {"command": "docs"}}
        ).execute(agent, {}, "Answer")
    stop.assert_awaited_once_with(process)
    process.communicate.assert_awaited_once()
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    capture = cli_asyncio.create_subprocess_exec.call_args.kwargs
    assert capture["stdout"].closed
    assert capture["stderr"].closed
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()


@pytest.mark.asyncio
async def test_cli_stop_terminates_only_owned_process_tree(
    process: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    process.returncode = None
    child = Mock()
    parent = Mock()
    parent.children.return_value = [child]
    inspect = Mock(return_value=parent)
    monkeypatch.setattr("conductor.providers.agency_cli.psutil.Process", inspect)
    await AgencyCLIProvider._stop(process)
    inspect.assert_called_once_with(process.pid)
    child.kill.assert_called_once()
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_cli_cleanup_denial_still_kills_and_reaps_root(
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from psutil import AccessDenied

    process.returncode = None
    parent = Mock()
    parent.children.side_effect = AccessDenied(process.pid)
    monkeypatch.setattr("conductor.providers.agency_cli.psutil.Process", Mock(return_value=parent))
    with pytest.raises(ProviderError, match="cleanup denied"):
        await AgencyCLIProvider._stop(process)
    process.kill.assert_called_once()
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["agency-cli", "agency-api"])
@pytest.mark.parametrize(
    "kwargs",
    [
        {"temperature": 0.0},
        {"max_tokens": 10},
        {"max_agent_iterations": 2},
        {"default_reasoning_effort": "low"},
        {"default_context_tier": "long_context"},
    ],
)
async def test_factory_rejects_unhonored_controls(provider_name: str, kwargs: dict) -> None:
    with pytest.raises(ProviderError, match="does not support"):
        await create_provider(provider_name, validate=False, **kwargs)


@pytest.mark.asyncio
async def test_factory_still_refuses_api_workflow_mcp_servers() -> None:
    with pytest.raises(ProviderError, match="does not support: mcp_servers"):
        await create_provider(
            "agency-api", mcp_servers={"server": {"command": "never-run"}}, validate=False
        )


@pytest.mark.asyncio
async def test_api_v2_shape_auth_and_queued_polling(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    requests = []
    polled = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal polled
        requests.append(request)
        if request.method == "GET" and not polled:
            polled = True
            return httpx.Response(200, json={"state": "Queued"})
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        output = await provider.execute(agent, {}, "Answer", tools=[])
    assert output.content == {"answer": "yes"}
    assert output.raw_response["jobId"] == JOB_ID
    assert output.input_tokens is None
    assert provider.get_session_ids() == {}
    assert requests[0].url.path == "/api/agency/v2/jobs"
    body = json.loads(requests[0].content)
    assert next(iter(body["context"]["repository"])) == "$type"
    assert next(iter(body["compute"])) == "$type"
    assert "output schema" in body["prompt"]
    assert body["context"]["repository"]["repository"] == "test-repository"
    assert all(request.headers["Authorization"] == "Bearer test-only-token" for request in requests)
    assert [request.method for request in requests].count("POST") == 1
    assert credential.get_token.await_count == len(requests)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_id",
    [
        "12345678-1234-5678-9234-123456789abc",
        "msazure-12345678-1234-5678-9234-123456789abc",
        "test-org-12345678-1234-5678-9234-123456789ABC",
        "opaque_job-42",
    ],
)
async def test_api_preserves_opaque_job_ids_in_requests_and_checkpoints(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    job_id: str,
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.method == "POST":
            return httpx.Response(202, json={"jobId": job_id})
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        result = await provider.execute(agent, {}, "Answer")
        assert result.raw_response["jobId"] == job_id
        assert [request.url.path for request in requests] == [
            "/api/agency/v2/jobs",
            f"/api/agency/jobs/{job_id}",
            f"/api/agency/jobs/{job_id}/logs",
        ]
        provider.set_resume_session_ids({"agency-api:test": job_id})
        assert provider.get_session_ids() == {"agency-api:test": job_id}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "job_id",
    [
        None,
        42,
        "",
        " ",
        "../other",
        "job/other",
        "job\\other",
        "job?token=x",
        "job#x",
        "%2f",
        "job\n",
    ],
)
async def test_api_refuses_unsafe_job_ids_from_submission_and_checkpoint(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    job_id: object,
) -> None:
    handler = Mock(return_value=httpx.Response(202, json={"jobId": job_id}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="invalid jobId"):
            await provider.execute(agent, {}, "Answer")
        assert list(provider.get_session_ids().values()) == ["submission-unknown"]
        with pytest.raises(ProviderError, match="invalid jobId"):
            provider.set_resume_session_ids({"agency-api:restored": job_id})
    handler.assert_called_once()


def test_api_revalidates_settings_before_creating_resources(
    api_settings: AgencyAPISettings, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Mock()
    monkeypatch.setattr("conductor.providers.agency_api.httpx.AsyncClient", client)
    settings = api_settings.model_copy(update={"endpoint": "http://private-invalid-endpoint"})
    with pytest.raises(ProviderError, match="Invalid Agency API settings") as error:
        AgencyAPIProvider(settings)
    assert not error.value.is_retryable
    assert "private-invalid-endpoint" not in str(error.value)
    client.assert_not_called()


@pytest.mark.asyncio
async def test_api_snapshots_nested_request_before_caller_mutation(
    agent: AgentDef, api_settings: AgencyAPISettings, credential: SimpleNamespace
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        context = api_settings.request["context"]
        compute = api_settings.request["compute"]
        assert isinstance(context, dict) and isinstance(compute, dict)
        repository = context["repository"]
        assert isinstance(repository, dict)
        repository["repository"] = "changed-repository"
        compute["pipelineId"] = 99
        await provider.execute(agent, {}, "Answer")
    submitted = json.loads(requests[0].content)
    assert submitted["context"]["repository"]["repository"] == "test-repository"
    assert submitted["compute"]["pipelineId"] == 42


@pytest.mark.asyncio
async def test_api_callback_failure_reattaches_without_duplicate_submission(
    agent: AgentDef, api_settings: AgencyAPISettings, credential: SimpleNamespace
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return success_handler(request)

    def callback(event: str, data: dict) -> None:
        if event == "agent_message":
            raise RuntimeError("event consumer failed")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(RuntimeError, match="event consumer failed"):
            await provider.execute(agent, {}, "Answer", event_callback=callback)
        assert list(provider.get_session_ids().values()) == [JOB_ID]
        result = await provider.execute(agent, {}, "Answer")
        assert result.content == {"answer": "yes"}
        assert provider.get_session_ids() == {}
        await provider.execute(agent, {}, "Answer")
    assert [request.method for request in requests] == [
        "POST",
        "GET",
        "GET",
        "GET",
        "GET",
        "POST",
        "GET",
        "GET",
    ]


@pytest.mark.asyncio
async def test_api_connection_validation_bounds_and_cancels_token_acquisition(
    api_settings: AgencyAPISettings, credential: SimpleNamespace
) -> None:
    cancelled = asyncio.Event()

    async def get_token(*scopes: str) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    credential.get_token.side_effect = get_token
    handler = Mock(side_effect=AssertionError("validation must not submit a job"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(
            api_settings, client=client, credential=credential, timeout=0.01
        )
        with pytest.raises(ProviderError, match="authentication validation exceeded") as error:
            await provider.validate_connection()
        assert not error.value.is_retryable
        assert cancelled.is_set()
        assert provider.get_session_ids() == {}
    handler.assert_not_called()
    credential.get_token.assert_awaited_once_with(api_settings.token_scope)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status",
    [
        {"state": "Completed", "result": "Failure", "jobOutcomeType": "Succeeded"},
        {"state": "Completed", "result": "Success", "jobOutcomeType": "Unknown"},
        {"state": "Failed", "result": "Failure", "jobOutcomeType": "InfraError"},
        {"state": "Cancelled", "result": "Cancelled", "jobOutcomeType": "Cancelled"},
    ],
)
async def test_api_operational_completion_is_not_semantic_success(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    status: dict,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return success_handler(request)
        assert not request.url.path.endswith("/logs")
        return httpx.Response(200, json=status)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="did not succeed"):
            await provider.execute(agent, {}, "Answer")
        assert list(provider.get_session_ids().values()) == [JOB_ID]


@pytest.mark.asyncio
async def test_api_ambiguous_submit_is_never_repeated_or_leaked(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    requests = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ReadTimeout("private-token-must-not-escape", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="transport failed") as error:
            await provider.execute(agent, {}, "Answer")
        assert "private-token" not in str(error.value)
        saved = provider.get_session_ids()
        restored = AgencyAPIProvider(api_settings, client=client, credential=credential)
        restored.set_resume_session_ids(saved)
        with pytest.raises(ProviderError, match="refusing duplicate POST"):
            await restored.execute(agent, {}, "Answer")
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_api_checkpoint_reattaches_without_resubmission(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    seen = []
    monitor_failed = True

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        if request.method == "GET" and monitor_failed:
            raise httpx.ConnectError("offline", request=request)
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        original = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="transport failed"):
            await original.execute(agent, {}, "Answer")
        restored = AgencyAPIProvider(api_settings, client=client, credential=credential)
        restored.set_resume_session_ids(original.get_session_ids())
        monitor_failed = False
        result = await restored.execute(agent, {}, "Answer")
    assert result.content == {"answer": "yes"}
    assert seen.count("POST") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_task", [False, True])
async def test_api_timeout_or_task_cancellation_confirms_async_cancel(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    cancel_task: bool,
) -> None:
    requests = []
    cancelled = False
    running = asyncio.Event()

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal cancelled
        requests.append(request)
        if request.url.path.endswith("/cancel"):
            cancelled = True
            return httpx.Response(202)
        if request.method == "POST":
            return success_handler(request)
        running.set()
        return httpx.Response(200, json={"state": "Cancelled" if cancelled else "InProgress"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(
            api_settings,
            client=client,
            credential=credential,
            max_session_seconds=10 if cancel_task else 0.01,
        )
        task = asyncio.create_task(provider.execute(agent, {}, "Answer"))
        await running.wait()
        if cancel_task:
            task.cancel()
        with pytest.raises(asyncio.CancelledError if cancel_task else ProviderError):
            await task
    assert cancelled
    assert [r.url.path for r in requests if r.method == "POST"] == [
        "/api/agency/v2/jobs",
        f"/api/agency/jobs/{JOB_ID}/cancel",
    ]


@pytest.mark.parametrize(
    "logs",
    [
        {},
        {"chatHistory": [{"role": {"label": "tool"}, "items": [{"text": '{"answer":"no"}'}]}]},
        {
            "chatHistory": [
                *successful_logs()["chatHistory"],
                {"role": {"label": "assistant"}, "items": [{"$type": "FunctionCallContent"}]},
            ]
        },
    ],
)
def test_api_does_not_reuse_earlier_or_tool_output(logs: dict) -> None:
    with pytest.raises(ProviderError, match="no final assistant text"):
        AgencyAPIProvider._assistant_text(logs)


@pytest.mark.asyncio
async def test_cli_factory_registry_and_executor_integration(
    agent: AgentDef,
    process: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: command)
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="agency-test",
            entry_point=agent.name,
            runtime=RuntimeConfig(
                provider=ProviderSettings(
                    name="agency-cli",
                    agency_cli=AgencyCLISettings(command="test-agency"),
                ),
            ),
        ),
        agents=[agent],
    )
    registry = ProviderRegistry(config)
    provider = await registry.get_provider(agent)
    assert isinstance(provider, AgencyCLIProvider)
    output = await AgentExecutor(provider).execute(agent, {"question": "anything"})
    assert output.content == {"answer": "yes"}
    await registry.close()


@pytest.mark.asyncio
async def test_registry_forwards_and_refuses_context_tier(
    agent: AgentDef,
) -> None:
    config = WorkflowConfig(
        workflow=WorkflowDef(
            name="agency-test",
            entry_point=agent.name,
            runtime=RuntimeConfig(provider="agency-cli", default_context_tier="long_context"),
        ),
        agents=[agent],
    )
    with pytest.raises(ProviderError, match="default_context_tier"):
        await ProviderRegistry(config).get_provider(agent)


def test_capability_lookup_does_not_initialize_agents() -> None:
    assert get_capabilities("agency-cli").working_dir is True
    assert get_capabilities("agency-api").workflow_tools_passthrough is False
    assert get_capabilities("agency-api").usage_tracking is False


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["agency-cli", "agency-api"])
async def test_provider_refuses_managed_workspace_before_startup(
    provider_name: str,
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    handler = Mock(side_effect=AssertionError("must refuse before network"))
    spawn = AsyncMock(side_effect=AssertionError("must refuse before subprocess startup"))
    monkeypatch.setattr("conductor.providers.agency_cli.asyncio.create_subprocess_exec", spawn)
    workspace = ManagedWorkspaceContext(
        root=str(tmp_path), incarnation="test-incarnation", process_scopes=Mock()
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = (
            AgencyCLIProvider()
            if provider_name == "agency-cli"
            else AgencyAPIProvider(api_settings, client=client, credential=credential)
        )
        try:
            with pytest.raises(ProviderError, match="does not support managed local workspaces"):
                await provider.execute(agent, {}, "Answer", managed_workspace=workspace)
        finally:
            await provider.close()
    handler.assert_not_called()
    spawn.assert_not_awaited()
    credential.get_token.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "update",
    [
        {"tools": []},
        {"working_dir": "host-only"},
        {"settings_dir": "host-only"},
        {"context_tier": "long_context"},
        {"max_agent_iterations": 2},
        {"session_key": "shared"},
    ],
)
async def test_api_runtime_refuses_controls_even_without_static_validation(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    update: dict,
) -> None:
    handler = Mock(side_effect=AssertionError("must refuse before network"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        restricted = AgentDef.model_validate({**agent.model_dump(), **update})
        with pytest.raises(ProviderError, match="does not support"):
            await provider.execute(restricted, {}, "Answer")
    handler.assert_not_called()


@pytest.mark.asyncio
async def test_api_factory_registry_executor_and_completion_summary(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/logs"):
            logs = successful_logs("commentary, not JSON")
            logs["chatHistory"][-1]["items"].append(
                {
                    "$type": "FunctionCallContent",
                    "functionName": "task_complete",
                    "arguments": {"summary": '{"answer":"complete"}'},
                }
            )
            return httpx.Response(200, json=logs)
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:

        def build(settings: AgencyAPISettings, **kwargs) -> AgencyAPIProvider:
            return AgencyAPIProvider(settings, client=client, credential=credential, **kwargs)

        monkeypatch.setattr("conductor.providers.agency_api.AgencyAPIProvider", build)
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="api-integration",
                entry_point=agent.name,
                runtime=RuntimeConfig(
                    provider=ProviderSettings(name="agency-api", agency_api=api_settings),
                ),
            ),
            agents=[agent],
        )
        registry = ProviderRegistry(config)
        provider = await registry.get_provider(agent)
        result = await AgentExecutor(provider).execute(agent, {"question": "anything"})
        assert result.content == {"answer": "complete"}
        await registry.close()


@pytest.mark.asyncio
async def test_api_get_throttling_honors_retry_after(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    throttled = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal throttled
        if request.method == "GET" and not throttled:
            throttled = True
            return httpx.Response(429, headers={"Retry-After": "7"})
        return success_handler(request)

    sleep = AsyncMock()
    monkeypatch.setattr("conductor.providers.agency_api.asyncio.sleep", sleep)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        result = await provider.execute(agent, {}, "Answer")
    assert result.content == {"answer": "yes"}
    sleep.assert_awaited_once_with(7.0)


@pytest.mark.asyncio
async def test_api_capacity_rejection_does_not_submit_twice(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    handler = Mock(return_value=httpx.Response(429, headers={"Retry-After": "10"}))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="HTTP 429") as error:
            await provider.execute(agent, {}, "Answer")
        assert error.value.is_retryable is False
        assert provider.get_session_ids() == {}
    assert handler.call_count == 1


@pytest.mark.asyncio
async def test_api_delegated_ado_header_is_explicit_and_not_checkpointed(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_AGENCY_ADO_TOKEN", "test-ado-token")
    settings = AgencyAPISettings.model_validate(
        {
            **api_settings.model_dump(),
            "ado_access_token_env": "TEST_AGENCY_ADO_TOKEN",
        }
    )
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["AccessToken"])
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(settings, client=client, credential=credential)
        await provider.execute(agent, {}, "Answer")
        assert "test-ado-token" not in json.dumps(provider.get_session_ids())
        monkeypatch.delenv("TEST_AGENCY_ADO_TOKEN")
        with pytest.raises(ProviderError, match="missing or empty"):
            await provider.execute(agent, {}, "Answer")
        assert provider.get_session_ids() == {}
    assert seen and all(token == "test-ado-token" for token in seen)


@pytest.mark.asyncio
async def test_api_cancel_is_not_success_until_terminal(
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    seen = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(403, text="private error details")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match=f"job {JOB_ID} could not be confirmed") as error:
            await provider._cancel(JOB_ID)
        assert "private error" not in str(error.value)
    assert len(seen) == 1


@pytest.mark.asyncio
async def test_factory_closes_provider_on_connection_validation_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: None)
    close = AsyncMock()
    monkeypatch.setattr(AgencyCLIProvider, "close", close)
    with pytest.raises(ProviderError, match="Failed to connect"):
        await create_provider("agency-cli")
    close.assert_awaited_once()


def test_malformed_completion_does_not_fall_back_to_commentary() -> None:
    logs = successful_logs()
    logs["chatHistory"][-1]["items"].append(
        {
            "$type": "FunctionCallContent",
            "functionName": "task_complete",
            "arguments": {},
        }
    )
    with pytest.raises(ProviderError, match="no final assistant text"):
        AgencyAPIProvider._assistant_text(logs)


@pytest.mark.asyncio
@pytest.mark.parametrize("tool", ["*", "tool?", "--unexpected", ""])
async def test_cli_refuses_wildcards_or_option_shaped_tools(
    agent: AgentDef,
    process: Mock,
    tool: str,
) -> None:
    with pytest.raises(ProviderError, match="exact, nonempty tool names"):
        await AgencyCLIProvider().execute(agent, {}, "Answer", tools=[tool])
    process.communicate.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_binds_option_shaped_values(
    agent: AgentDef,
    process: Mock,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    provider = AgencyCLIProvider(
        AgencyCLISettings(
            agent="--agent-value", profile="--profile-value", plugins=["--plugin-value"]
        ),
        default_model="--model-value",
    )
    agent = agent.model_copy(update={"output": {}})
    await provider.execute(agent, {}, "--prompt-value", tools=[])
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    for argument in (
        "--prompt=--prompt-value",
        "--agent=--agent-value",
        "--profile=--profile-value",
        "--plugin=--plugin-value",
        "--model=--model-value",
    ):
        assert argument in argv


@pytest.mark.asyncio
async def test_cli_task_cancellation_stops_owned_process(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
) -> None:
    started = asyncio.Event()

    async def communicate() -> tuple[bytes, bytes]:
        started.set()
        await asyncio.Event().wait()
        return b"", b""

    async def terminate(owned_process: Mock) -> None:
        assert owned_process is process

    process.communicate.side_effect = communicate
    stop = AsyncMock(side_effect=terminate)
    monkeypatch.setattr(AgencyCLIProvider, "_stop", stop)
    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}})
    task = asyncio.create_task(provider.execute(agent, {}, "Answer"))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    stop.assert_awaited_once_with(process)
    process.communicate.assert_awaited_once()
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    capture = cli_asyncio.create_subprocess_exec.call_args.kwargs
    assert capture["stdout"].closed
    assert capture["stderr"].closed
    assert not provider._processes
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "prompt", ["x" * 33000, "\U0001f600" * 17000], ids=["large-ascii", "large-unicode"]
)
async def test_cli_sends_oversized_windows_prompt_as_utf8_stdin(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
    prompt: str,
) -> None:
    from conductor.providers._agency import agency_prompt
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setattr(
        "conductor.providers.agency_cli.os", SimpleNamespace(name="nt", environ=os.environ)
    )

    async def communicate(input: bytes) -> tuple[None, None]:
        assert input == agency_prompt(agent, prompt).encode("utf-8")
        cli_asyncio.create_subprocess_exec.call_args.kwargs["stdout"].write(successful_cli_output())
        return None, None

    process.communicate.side_effect = communicate
    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}})
    result = await provider.execute(agent, {}, prompt)
    assert result.content == {"answer": "yes"}
    args = cli_asyncio.create_subprocess_exec.call_args
    assert not any(arg.startswith("--prompt=") for arg in args.args)
    assert args.kwargs["stdin"] == asyncio.subprocess.PIPE
    process.communicate.assert_awaited_once()
    assert args.kwargs["stdout"].closed
    assert args.kwargs["stderr"].closed
    assert not provider._processes
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [TimeoutError, asyncio.CancelledError])
async def test_cli_cleans_up_interrupted_oversized_stdin(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
    error: type[BaseException],
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setattr(
        "conductor.providers.agency_cli.os", SimpleNamespace(name="nt", environ=os.environ)
    )
    process.communicate.side_effect = error
    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}})
    expected = ProviderError if error is TimeoutError else asyncio.CancelledError
    with pytest.raises(expected):
        await provider.execute(agent, {}, "x" * 33000)
    args = cli_asyncio.create_subprocess_exec.call_args
    assert args.kwargs["stdout"].closed
    assert args.kwargs["stderr"].closed
    assert not provider._processes
    assert not mcp_files[0].exists()


@pytest.mark.asyncio
async def test_cli_rejects_oversized_windows_startup_arguments_before_launch(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setattr("conductor.providers.agency_cli.os", SimpleNamespace(name="nt"))
    with pytest.raises(
        ProviderError, match="startup arguments exceed the Windows command-line limit"
    ):
        await AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}}).execute(
            agent, {}, "x" * 33000, tools=["y" * 33000]
        )
    cli_asyncio.create_subprocess_exec.assert_not_awaited()
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()


@pytest.mark.parametrize("limit", [0.0, -1.0, float("nan"), float("inf")])
def test_providers_refuse_invalid_session_limits(
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    limit: float,
) -> None:
    with pytest.raises(ProviderError, match="positive and finite"):
        AgencyCLIProvider(max_session_seconds=limit)
    with pytest.raises(ProviderError, match="positive and finite"):
        AgencyAPIProvider(api_settings, credential=credential, max_session_seconds=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("retry_after", ["nan", "inf", "not-a-date"])
async def test_api_invalid_retry_after_is_an_actionable_error(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    retry_after: str,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(429, headers={"Retry-After": retry_after})
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="invalid Retry-After"):
            await provider.execute(agent, {}, "Answer")
        assert list(provider.get_session_ids().values()) == [JOB_ID]


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [[], {}, None, "Unsupported"])
async def test_api_malformed_state_retains_known_job(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    state: object,
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"state": state})
        return success_handler(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="state"):
            await provider.execute(agent, {}, "Answer")
        assert list(provider.get_session_ids().values()) == [JOB_ID]


@pytest.mark.asyncio
async def test_api_auth_error_is_redacted_before_submission(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    exceptions = pytest.importorskip("azure.core.exceptions")
    credential.get_token.side_effect = exceptions.ClientAuthenticationError(
        "private-credential-details"
    )
    handler = Mock(side_effect=AssertionError("must not submit without authentication"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="authentication failed") as error:
            await provider.execute(agent, {}, "Answer")
        assert "private-credential-details" not in str(error.value)
        assert provider.get_session_ids() == {}
    handler.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["private\ncredential", "private\u00e9credential"])
async def test_api_invalid_auth_headers_fail_without_echoing_token(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    token: str,
) -> None:
    credential.get_token.return_value = SimpleNamespace(token=token)
    handler = Mock(side_effect=AssertionError("must not submit invalid authentication headers"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        with pytest.raises(ProviderError, match="invalid characters") as error:
            await provider.execute(agent, {}, "Answer")
        assert token not in str(error.value)
        assert provider.get_session_ids() == {}
    handler.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider_name", ["agency-cli", "agency-api"])
async def test_workflow_engine_uses_native_agency_registration(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    provider_name: str,
) -> None:
    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: command)
    async with httpx.AsyncClient(transport=httpx.MockTransport(success_handler)) as client:
        original_init = AgencyAPIProvider.__init__

        def initialize(self, settings, **kwargs) -> None:
            original_init(self, settings, client=client, credential=credential, **kwargs)

        monkeypatch.setattr(AgencyAPIProvider, "__init__", initialize)
        provider = ProviderSettings.model_validate(
            {
                "name": provider_name,
                **({"agency_api": api_settings} if provider_name == "agency-api" else {}),
            }
        )
        config = WorkflowConfig(
            workflow=WorkflowDef(
                name="agency-engine-integration",
                entry_point=agent.name,
                runtime=RuntimeConfig(provider=provider),
            ),
            agents=[
                agent.model_copy(
                    update={
                        "prompt": "Answer {{ workflow.input.question }}",
                        "routes": [RouteDef(to="$end")],
                    }
                )
            ],
            output={"answer": "{{ worker.output.answer }}"},
        )
        async with ProviderRegistry(config) as registry:
            result = await WorkflowEngine(config, registry=registry).run({"question": "anything"})
        assert result == {"answer": "yes"}


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_cli_diagnostics_report_executable_presence(
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
) -> None:
    from conductor.providers.diagnostics import gather_provider

    monkeypatch.setattr(
        "conductor.providers.diagnostics.shutil.which",
        lambda command: "test-agency" if available else None,
    )
    diagnostic = await gather_provider("agency-cli")
    assert diagnostic.installed is available
    assert diagnostic.checked is False
    assert diagnostic.credentials_optional is True


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_api_diagnostics_distinguish_dependencies_from_workflow_configuration(
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
) -> None:
    from conductor.providers.diagnostics import gather_provider

    monkeypatch.setattr(
        "conductor.providers.diagnostics.find_spec",
        lambda module: object() if available else None,
    )
    diagnostic = await gather_provider("agency-api", check=True)
    assert diagnostic.installed is available
    assert diagnostic.connection_ok is False
    assert diagnostic.connection_error is not None
    assert ("structured runtime.provider.agency_api" if available else "SDK not installed") in (
        diagnostic.connection_error
    )


@pytest.mark.asyncio
async def test_api_close_refuses_requests_waiting_for_execution_slot(
    agent: AgentDef,
    api_settings: AgencyAPISettings,
    credential: SimpleNamespace,
) -> None:
    handler = Mock(side_effect=AssertionError("closed provider must not submit"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        provider = AgencyAPIProvider(api_settings, client=client, credential=credential)
        await provider._execute_lock.acquire()
        task = asyncio.create_task(provider.execute(agent, {}, "Answer"))
        try:
            await asyncio.sleep(0)
            await provider.close()
        finally:
            provider._execute_lock.release()
        with pytest.raises(ProviderError, match="provider is closed"):
            await task
    handler.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server",
    [
        {
            "type": "stdio",
            "command": "python",
            "args": ["server.py", "--read-only"],
            "env": {"TOKEN": "test-only-secret"},
            "tools": ["read_file"],
            "timeout": 12345,
        },
        {
            "type": "http",
            "url": "https://mcp.example.test",
            "headers": {"Authorization": "Bearer test-only-secret"},
            "tools": ["read_file"],
            "timeout": 12345,
        },
        {
            "type": "sse",
            "url": "https://mcp.example.test/sse",
            "headers": {"X-Test-Key": "test-only-secret"},
            "tools": [],
            "timeout": 12345,
        },
    ],
)
async def test_cli_loads_workflow_mcp_config_before_launch(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mcp_files: list[Path],
    server: dict,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    source = {"files__docs": deepcopy(server)}
    original = deepcopy(source)
    provider = AgencyCLIProvider(mcp_servers=source)
    source["files__docs"]["tools"].append("not-from-the-workflow")
    captured = {}

    async def spawn(*argv, **kwargs):
        path = Path(argv[argv.index("--additional-mcp-config") + 1][1:])
        assert path.is_absolute()
        assert "test-only-secret" not in " ".join(argv)
        assert kwargs["cwd"] == str(tmp_path)
        captured.update(json.loads(path.read_text(encoding="utf-8")))
        return process

    cli_asyncio.create_subprocess_exec.side_effect = spawn
    agent = agent.model_copy(update={"working_dir": str(tmp_path)})
    await provider.execute(agent, {}, "Read", tools=["view", "files__docs__read_file"])
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert argv[argv.index("--available-tools") + 1 : argv.index("--stream")] == (
        "view",
        "mcp:files__docs-read_file",
    )
    actual = captured["mcpServers"]["files__docs"]
    for key, value in original["files__docs"].items():
        assert actual[key] == value
    if server["type"] == "stdio":
        assert actual["cwd"] == str(tmp_path.resolve())
    else:
        assert "cwd" not in actual
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()
    await provider.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("autopilot", [None, True])
async def test_cli_suppresses_workflow_and_extra_servers_for_real_validator(
    agent: AgentDef,
    process: Mock,
    mcp_files: list[Path],
    autopilot: bool | None,
) -> None:
    from conductor.engine.validator import OutputValidator
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    process.communicate.return_value = (
        successful_cli_output('{"passed":false,"issues":["too curt"]}'),
        b"",
    )
    provider = AgencyCLIProvider(
        AgencyCLISettings(autopilot=autopilot),
        mcp_servers={"docs": {"command": "never-run"}},
    )
    agent = agent.model_copy(update={"validator": ValidatorConfig(criteria="Must be polite")})
    outcome = await OutputValidator().validate(
        agent=agent,
        primary_prompt="Answer",
        primary_output={"answer": "no"},
        provider=provider,
    )
    assert not outcome.errored
    assert not outcome.passed
    assert outcome.issues == ["too curt"]
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert "--additional-mcp-config" not in argv
    assert "--disable-mcp-server=docs" in argv
    assert "--no-default-mcps" in argv[: argv.index("--")]
    assert "--disable-builtin-mcps" in argv
    assert argv[argv.index("--available-tools") + 1] == "--stream"
    assert ("--autopilot" in argv) is (autopilot is True)
    assert "--allow-all" in argv
    assert not mcp_files

    process.communicate.return_value = (successful_cli_output(), b"")
    await provider.execute(
        agent,
        {},
        "Answer",
        tools=[],
        suppress_mcp_servers=True,
        extra_mcp_servers={"extra": {"command": "never-run"}},
    )
    assert "--disable-mcp-server=extra" in cli_asyncio.create_subprocess_exec.call_args.args
    assert not mcp_files


@pytest.mark.asyncio
async def test_cli_workflow_config_reaches_engine_via_canonical_resolution(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mcp_files: list[Path],
) -> None:
    from conductor.cli.run import _build_mcp_servers
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    monkeypatch.setenv("AGENCY_MCP_TEST_TOKEN", "resolved-test-only-secret")
    monkeypatch.setattr("conductor.providers.agency_cli.shutil.which", lambda command: command)
    config = WorkflowConfig.model_validate(
        {
            "workflow": {
                "name": "agency-mcp-engine",
                "entry_point": agent.name,
                "runtime": {
                    "provider": "agency-cli",
                    "mcp_servers": {
                        "docs": {
                            "command": "never-run",
                            "args": ["server.py"],
                            "env": {"TOKEN": "${AGENCY_MCP_TEST_TOKEN}"},
                            "tools": ["read_file"],
                            "timeout": 10000,
                        },
                    },
                },
            },
            "tools": ["docs__read_file", "view"],
            "agents": [
                agent.model_copy(
                    update={
                        "working_dir": str(tmp_path),
                        "tools": ["docs__read_file"],
                        "prompt": "Answer",
                        "routes": [RouteDef(to="$end")],
                    }
                ).model_dump()
            ],
            "output": {"answer": "{{ worker.output.answer }}"},
        }
    )
    captured = {}

    async def spawn(*argv, **kwargs):
        path = Path(argv[argv.index("--additional-mcp-config") + 1][1:])
        captured.update(json.loads(path.read_text(encoding="utf-8")))
        return process

    cli_asyncio.create_subprocess_exec.side_effect = spawn
    async with ProviderRegistry(config, mcp_servers=await _build_mcp_servers(config)) as registry:
        result = await WorkflowEngine(config, registry=registry).run({})
    assert result == {"answer": "yes"}
    assert captured["mcpServers"]["docs"]["env"] == {"TOKEN": "resolved-test-only-secret"}
    assert captured["mcpServers"]["docs"]["tools"] == ["read_file"]
    argv = cli_asyncio.create_subprocess_exec.call_args.args
    assert argv[argv.index("--available-tools") + 1 : argv.index("--stream")] == (
        "mcp:docs-read_file",
    )
    assert all(not path.exists() for path in mcp_files)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "server",
    [
        "not-a-config",
        {"type": "unknown", "command": "never-run"},
        {"type": "http"},
        {"command": "never-run", "env": {"TOKEN": {"private": "test-only-secret"}}},
        {"command": "never-run", "unexpected": "test-only-secret"},
        {"type": "http", "url": "https://example.test", "env": {"TOKEN": "test-only-secret"}},
        {"command": "never-run", "secrets": []},
    ],
)
async def test_cli_refuses_malformed_or_unhonored_mcp_config(
    agent: AgentDef,
    process: Mock,
    server: object,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    with pytest.raises(ProviderError, match="MCP.*configuration") as error:
        await AgencyCLIProvider(mcp_servers={"docs": server}).execute(agent, {}, "Answer")
    assert "test-only-secret" not in str(error.value)
    cli_asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_launch_failure_removes_private_mcp_config(
    agent: AgentDef,
    process: Mock,
    mcp_files: list[Path],
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    cli_asyncio.create_subprocess_exec.side_effect = OSError("private details")
    with pytest.raises(ProviderError, match="Cannot start Agency CLI"):
        await AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}}).execute(
            agent, {}, "Answer"
        )
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("fail_event", ["agent_turn_start", "agent_message"])
@pytest.mark.parametrize("error_type", [RuntimeError, OSError])
async def test_cli_callback_failure_removes_private_mcp_config(
    agent: AgentDef,
    process: Mock,
    mcp_files: list[Path],
    fail_event: str,
    error_type: type[Exception],
) -> None:
    def callback(event, payload):
        if event == fail_event:
            raise error_type("callback failed")

    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}})
    with pytest.raises(error_type, match="callback failed"):
        await provider.execute(agent, {}, "Answer", event_callback=callback)
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()
    assert not provider._processes


@pytest.mark.asyncio
async def test_cli_concurrent_calls_use_independent_mcp_configs_and_cwds(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mcp_files: list[Path],
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    ready = asyncio.Event()
    seen = []
    processes = [
        process,
        Mock(
            spec=asyncio.subprocess.Process,
            returncode=0,
            communicate=AsyncMock(return_value=(successful_cli_output(), b"")),
        ),
    ]

    async def spawn(*argv, **kwargs):
        index = len(seen)
        path = Path(argv[argv.index("--additional-mcp-config") + 1][1:])
        seen.append((path, json.loads(path.read_text(encoding="utf-8"))))
        if len(seen) == 2:
            assert all(entry[0].exists() for entry in seen)
            ready.set()
        await ready.wait()
        kwargs["stdout"].write(successful_cli_output())
        processes[index].wait = AsyncMock(return_value=0)
        return processes[index]

    cli_asyncio.create_subprocess_exec.side_effect = spawn
    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs", "args": ["server.py"]}})
    await asyncio.gather(
        *[
            provider.execute(
                agent.model_copy(update={"working_dir": str(tmp_path / name)}), {}, "Answer"
            )
            for name in ("one", "two")
        ]
    )
    assert len(seen) == 2
    assert seen[0][0] != seen[1][0]
    assert [entry[1]["mcpServers"]["docs"]["cwd"] for entry in seen] == [
        str((tmp_path / name).resolve()) for name in ("one", "two")
    ]
    assert len(mcp_files) == 2
    assert all(not path.exists() for path in mcp_files)
    assert not provider._processes


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["create", "write"])
async def test_cli_mcp_file_errors_are_redacted_and_cleaned_before_launch(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
    failure: str,
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    target = "tempfile.NamedTemporaryFile" if failure == "create" else "json.dump"
    monkeypatch.setattr(
        f"conductor.providers.agency_cli.{target}",
        Mock(side_effect=OSError("test-only-secret")),
    )
    provider = AgencyCLIProvider(
        mcp_servers={"docs": {"command": "docs", "env": {"TOKEN": "test-only-secret"}}}
    )
    with pytest.raises(ProviderError, match="Cannot write Agency CLI MCP configuration") as error:
        await provider.execute(agent, {}, "Answer")
    assert "test-only-secret" not in str(error.value)
    assert all(not path.exists() for path in mcp_files)
    if failure == "write":
        assert len(mcp_files) == 1
    cli_asyncio.create_subprocess_exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_cli_mcp_cleanup_failure_warns_without_masking_result(
    agent: AgentDef,
    process: Mock,
    monkeypatch: pytest.MonkeyPatch,
    mcp_files: list[Path],
    caplog: pytest.LogCaptureFixture,
) -> None:
    original_unlink = Path.unlink

    def unlink(path, *args, **kwargs):
        if path in mcp_files:
            raise PermissionError("test-only-secret")
        return original_unlink(path, *args, **kwargs)

    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}})
    with monkeypatch.context() as patch:
        patch.setattr(Path, "unlink", unlink)
        try:
            result = await provider.execute(agent, {}, "Answer")
            assert result.content == {"answer": "yes"}
            assert "Cannot remove private Agency CLI MCP configuration" in caplog.text
            assert "test-only-secret" not in caplog.text
        finally:
            for path in mcp_files:
                original_unlink(path, missing_ok=True)


@pytest.mark.asyncio
async def test_cli_invalid_agent_timeout_does_not_launch_with_private_mcp_config(
    agent: AgentDef,
    process: Mock,
    mcp_files: list[Path],
) -> None:
    from conductor.providers.agency_cli import asyncio as cli_asyncio

    agent = agent.model_copy(update={"max_session_seconds": 0.0})
    provider = AgencyCLIProvider(mcp_servers={"docs": {"command": "docs"}})
    with pytest.raises(ProviderError, match="positive and finite"):
        await provider.execute(agent, {}, "Answer")
    cli_asyncio.create_subprocess_exec.assert_not_awaited()
    assert len(mcp_files) == 1
    assert not mcp_files[0].exists()
