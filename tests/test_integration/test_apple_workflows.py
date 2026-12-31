"""Apple workflows through real orchestration, with only the helper and SDK I/O faked."""

from __future__ import annotations

import os
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest
from mcp.types import CallToolResult, ListToolsResult, TextContent, Tool

from conductor import __version__
from conductor.cli.bg_runner import _build_bg_env
from conductor.cli.run import _build_mcp_servers, resume_workflow_async, run_workflow_async
from conductor.config.loader import load_workflow
from conductor.config.validator import validate_workflow_config
from conductor.engine.checkpoint import CheckpointManager
from conductor.engine.pricing import ModelPricing
from conductor.engine.usage import WorkflowUsage
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEventEmitter
from conductor.exceptions import ProviderError
from conductor.mcp import manager, remote
from conductor.providers._apple import installation, protocol
from conductor.providers._apple.client import AppleClient
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider
from conductor.providers.registry import ProviderRegistry

_SECRET = "fixture-credential-781"
_WINDOW = 4096
_ROOT = Path(__file__).resolve().parents[2]


class _Peer:
    cwd: str
    description = {
        "available": True,
        "reason": None,
        "version": __version__,
        "os": "macOS 27",
        "variant": "fixture",
        "context_size": _WINDOW,
    }

    def __init__(self) -> None:
        self.turns: list[dict[str, Any]] = []
        self.measurements: list[dict[str, Any]] = []
        self.replies: list[str | Exception] = []
        self.tokens = 100
        self.results: list[str] = []

    async def request(
        self,
        kind: str,
        params: dict[str, Any],
        on_tool: Callable[[dict[str, Any]], Awaitable[str]] | None = None,
    ) -> dict[str, Any]:
        request_id = f"turn-{len(self.turns)}"
        protocol.encode(kind, request_id, params)
        if kind == "count_tokens":
            self.measurements.append(params)
            return {"tokens": self.tokens}
        assert kind == "generate"
        self.turns.append(params)
        if params["tools"]:
            assert on_tool is not None
            (tool,) = params["tools"]
            result = await on_tool(
                {
                    "v": 1,
                    "kind": "tool_call",
                    "id": request_id,
                    "call_id": "one",
                    "round": 1,
                    "batch_size": 1,
                    "name": tool["name"],
                    "arguments": {"item": 2},
                }
            )
            self.results.append(result)
            if len(result) > _WINDOW:
                raise protocol.AppleError("context_overflow")
        reply = self.replies.pop(0) if self.replies else params["prompt"]
        if isinstance(reply, Exception):
            raise reply
        return {
            "text": reply,
            "usage": {
                "input_tokens": 350,
                "cache_read_tokens": 50,
                "output_tokens": 12,
                "last_call_input_tokens": None if params["tools"] else 120,
            },
        }


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.delenv("CONDUCTOR_WEB_BG", raising=False)
    monkeypatch.setenv("CONDUCTOR_NO_UPDATE_CHECK", "1")
    monkeypatch.setenv("OPENAI_API_KEY", _SECRET)
    monkeypatch.setattr(
        "conductor.providers.factory.CopilotProvider", MagicMock(side_effect=AssertionError)
    )


@pytest.fixture
def peer(monkeypatch: pytest.MonkeyPatch) -> _Peer:
    helper = _Peer()

    @asynccontextmanager
    async def lease(self: AppleClient, cwd: str) -> AsyncIterator[_Peer]:
        assert "CONDUCTOR_WEB_BG" not in os.environ
        helper.cwd = os.path.realpath(cwd, strict=True)
        yield helper

    monkeypatch.setattr(AppleClient, "lease", lease)
    return helper


async def _run(
    path: Path, events: list[dict[str, Any]], **inputs: Any
) -> tuple[dict[str, Any], WorkflowUsage]:
    config = load_workflow(str(path))
    validate_workflow_config(config, path)
    emitter = WorkflowEventEmitter()
    emitter.subscribe(lambda event: events.append(event.to_dict()))
    async with ProviderRegistry(config, mcp_servers=await _build_mcp_servers(config)) as registry:
        engine = WorkflowEngine(
            config, registry=registry, event_emitter=emitter, workflow_path=path
        )
        result = await engine.run(inputs)
        return result, engine.usage_tracker.get_summary()


def _data(events: list[dict[str, Any]], kind: str) -> list[dict[str, Any]]:
    return [event["data"] for event in events if event["type"] == kind]


def _tool_workflow(tmp_path: Path, transport: str) -> Path:
    settings = (
        "command: fixture\n        env: {TOKEN: '${OPENAI_API_KEY}'}"
        if transport == "stdio"
        else f"url: https://fixture.invalid/{transport}"
    )
    path = tmp_path / "tool.yaml"
    path.write_text(
        f"""\
workflow:
  name: apple-tools
  entry_point: lookup
  runtime:
    provider: apple
    mcp_servers:
      books:
        type: {transport}
        {settings}
        tools: [reserve]
tools: [books__reserve]
agents:
  - name: lookup
    prompt: Reserve book 2
    working_dir: .
    retry: {{max_attempts: 2, delay_seconds: 0}}
    output:
      answer: {{type: string}}
    validator:
      criteria: Check the title
      max_retries: 0
    routes:
      - to: plain
  - name: plain
    tools: []
    prompt: "Summarize {{{{ lookup.output.answer }}}}"
    routes:
      - to: $end
output:
  summary: "{{{{ plain.output.result }}}}"
"""
    )
    return path


@pytest.fixture
def mcp(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncMock:
    """Use the real manager, discovery, transport selection, and result handling."""
    session = AsyncMock()
    session.list_tools.return_value = ListToolsResult(
        tools=[
            Tool(
                name=name,
                description=name,
                input_schema={
                    "type": "object",
                    "properties": {"item": {"type": "integer"}},
                    "required": ["item"],
                    "additionalProperties": False,
                },
            )
            for name in ("reserve", "delete")
        ]
    )
    session.call_tool.return_value = CallToolResult(content=[TextContent(text="blue book")])
    ctx = MagicMock()
    ctx.__aenter__.return_value = session
    monkeypatch.setattr(manager, "ClientSession", MagicMock(return_value=ctx))
    session.connections = []

    @asynccontextmanager
    async def stdio(params: Any, **kwargs: Any) -> AsyncIterator[Any]:
        assert params.env["TOKEN"] == _SECRET
        assert Path(params.cwd).resolve() == tmp_path.resolve()
        session.connections.append("stdio")
        # A second inference attempt checks the existing stdio reader for EOF.
        writer, reader = anyio.create_memory_object_stream[Any]()
        async with writer, reader:
            yield reader, writer

    @asynccontextmanager
    async def http(url: str, *, http_client: Any, **kwargs: Any) -> AsyncIterator[Any]:
        assert url == "https://fixture.invalid/http"
        assert http_client.headers["Authorization"] == f"Bearer {_SECRET}"
        session.connections.append("http")
        yield MagicMock(), MagicMock()

    @asynccontextmanager
    async def sse(url: str, *, headers: dict[str, str], **kwargs: Any) -> AsyncIterator[Any]:
        assert url == "https://fixture.invalid/sse"
        assert headers["Authorization"] == f"Bearer {_SECRET}"
        session.connections.append("sse")
        yield MagicMock(), MagicMock()

    monkeypatch.setattr(manager, "stdio_client", stdio)
    monkeypatch.setattr(remote, "streamable_http_client", http)
    monkeypatch.setattr(remote, "sse_client", sse)
    monkeypatch.setattr(
        "conductor.mcp_auth.get_mcp_oauth_headers",
        AsyncMock(return_value={"Authorization": f"Bearer {_SECRET}"}),
    )
    return session


@pytest.mark.parametrize("transport", ["stdio", "http", "sse"])
async def test_tool_repair_grader_and_opt_out(
    tmp_path: Path, peer: _Peer, mcp: AsyncMock, transport: str
) -> None:
    peer.replies = [
        '{"answer": 2}',
        '{"answer": "blue book"}',
        '{"passed": false, "issues": ["supply the author"]}',
        "Done",
    ]
    events = []
    result, usage = await _run(_tool_workflow(tmp_path, transport), events)
    assert result == {"summary": "Done"}
    assert mcp.connections == [transport]
    mcp.call_tool.assert_awaited_once_with("reserve", arguments={"item": 2})
    assert peer.results == ["blue book"]
    first, repair, grader, plain = peer.turns
    assert first["tools"][0]["description"] == "reserve"
    assert repair["repair"] and repair["session_id"] == first["session_id"]
    assert all(turn["tools"] == [] for turn in (repair, grader, plain))
    assert len({turn["session_id"] for turn in (first, grader, plain)}) == 3
    assert "blue book" in plain["prompt"]
    assert _SECRET not in repr((events, peer.turns, peer.measurements))
    (started,) = _data(events, "workflow_started")
    assert started["providers"]["apple"]["tier"] == "experimental"
    for event in _data(events, "agent_started"):
        assert event["provider"] == "apple" and not event["native_otel_spans_active"]
    for kind in ("agent_tool_start", "agent_tool_complete"):
        (tool,) = _data(events, kind)
        assert tool["tool_name"] == "books__reserve"
    (validation,) = _data(events, "agent_validator_complete")
    assert not validation["passed"] and not validation["errored"]
    assert _data(events, "agent_validation_failed")[0]["will_retry"] is False
    primary, _ = _data(events, "agent_completed")
    assert primary["model"] == "system"
    assert primary["context_window_used"] == 120 and primary["context_window_max"] == _WINDOW
    assert primary["input_tokens"] == 700 and primary["cost_usd"] == 0
    assert usage.total_input_tokens == 1400 and usage.total_cache_read_tokens == 200
    assert not usage.has_unpriced and usage.total_cost_usd == 0


@pytest.mark.parametrize(
    ("mode", "error", "retries"),
    [
        ("lost_reply", "disconnected", 0),
        ("rate_after_tool", "rate limit", 0),
        ("rate_before_tool", "rate limit", 1),
    ],
)
async def test_retry_stops_at_reservation_dispatch(
    tmp_path: Path,
    mcp: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    error: str,
    retries: int,
) -> None:
    helper = _ROOT / "tests/fixtures/apple/fake_helper.py"
    monkeypatch.setattr(
        "conductor.providers._apple.client.AppleClient",
        lambda: AppleClient(command=[sys.executable, str(helper), mode]),
    )
    # The subprocess fixture sends an empty argument object.
    mcp.list_tools.return_value.tools[0].input_schema["required"] = []
    events = []
    with pytest.raises(ProviderError, match=error):
        await _run(_tool_workflow(tmp_path, "stdio"), events)
    if mode == "rate_before_tool":
        mcp.call_tool.assert_not_awaited()
    else:
        mcp.call_tool.assert_awaited_once_with("reserve", arguments={})
    assert len(_data(events, "agent_failed")) == 1
    assert len(_data(events, "agent_retry")) == retries
    assert not _data(events, "agent_validator_start")


async def test_overflow_after_dispatch_requires_explicit_resume(
    tmp_path: Path,
    peer: _Peer,
    mcp: AsyncMock,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _tool_workflow(tmp_path, "stdio")
    env = _build_bg_env(
        "apple-service-run", 8011, tmp_path / "err", tmp_path / "out", env_overrides={"PATH": ""}
    )
    for key, value in env.items():
        if key.startswith("CONDUCTOR_") or key == "PATH":
            monkeypatch.setenv(key, value)
    mcp.call_tool.return_value = CallToolResult(content=[TextContent(text="x" * 5000)])
    with pytest.raises(ProviderError, match="context"):
        await run_workflow_async(
            path, {}, no_interactive=True, metadata={"conductor_service": "true"}
        )
    assert "Experimental provider in use: apple" in capsys.readouterr().err
    assert len(peer.turns) == mcp.call_tool.await_count == 1
    checkpoint = CheckpointManager.find_latest_checkpoint(path, run_id="apple-service-run")
    assert checkpoint is not None
    assert peer.turns[0]["session_id"] not in checkpoint.read_text()
    mcp.call_tool.return_value = CallToolResult(content=[TextContent(text="blue book")])
    peer.replies = ['{"answer":"blue book"}', '{"passed":true,"issues":[]}', "Done"]
    result = await resume_workflow_async(checkpoint_path=checkpoint, no_interactive=True)
    assert result == {"summary": "Done"}
    assert mcp.call_tool.await_count == 2
    assert peer.turns[1]["session_id"] != peer.turns[0]["session_id"]


async def test_missing_helper_never_falls_back_to_cloud(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "missing.yaml"
    path.write_text("""
workflow: {name: local, entry_point: work, runtime: {provider: apple}}
agents:
  - {name: work, prompt: hello, routes: [{to: $end}]}
""")
    monkeypatch.setattr(
        installation, "resolve_helper", MagicMock(side_effect=ProviderError("missing helper"))
    )
    with pytest.raises(ProviderError, match="missing helper"):
        await _run(path, [])


@pytest.mark.parametrize(("feature", "queue"), [("true", "review"), ("false", "bugs")])
async def test_local_classifier_example(peer: _Peer, feature: str, queue: str) -> None:
    peer.replies = [f'{{"bug": true, "feature": {feature}}}']
    result, _ = await _run(_ROOT / "examples/apple-classifier.yaml", [], message="fixture")
    assert result == {"queue": queue}
    (turn,) = peer.turns
    assert turn["tools"] == [] and "fixture" in turn["prompt"]


async def test_group_generations(tmp_path: Path, peer: _Peer) -> None:
    path = tmp_path / "groups.yaml"
    path.write_text("""
workflow:
  name: groups
  runtime: {provider: apple}
  entry_point: pair
  limits: {max_generations: 2}
agents:
  - {name: left, prompt: "left-{{ workflow.generation }}"}
  - {name: right, prompt: "right-{{ workflow.generation }}"}
  - name: seed
    type: set
    values:
      items: "{{ [pair.outputs.left.result, pair.outputs.right.result] | json }}"
    routes: [{to: batch}]
parallel:
  - name: pair
    agents: [left, right]
    routes: [{to: seed}]
for_each:
  - name: batch
    type: for_each
    source: seed.output.items
    as: item
    agent: {name: echo, prompt: "echo {{ item }}"}
    routes:
      - {to: $continue, when: "{{ workflow.generation == 1 }}"}
      - {to: $end}
output:
  final: "{{ batch.outputs | map(attribute='result') | join(',') }}"
""")
    events = []
    result, usage = await _run(path, events)
    assert result == {"final": "echo left-2,echo right-2"}
    assert len(peer.turns) == len({t["session_id"] for t in peer.turns}) == 8
    assert len(_data(events, "run_continued")) == 1
    assert usage.total_input_tokens == 8 * 350


@pytest.mark.parametrize("priced", [True, False])
async def test_mixed_routing_and_costs(
    tmp_path: Path, peer: _Peer, monkeypatch: pytest.MonkeyPatch, priced: bool
) -> None:
    path = tmp_path / "mixed.yaml"
    path.write_text("""
workflow:
  name: mixed
  runtime: {provider: copilot, default_model: cloud-fixture}
  entry_point: classify
agents:
  - name: classify
    provider: apple
    model: system
    prompt: local-only
    output: {escalate: {type: boolean}}
    routes:
      - {to: cloud, when: "{{ output.escalate }}"}
      - {to: $end}
  - name: cloud
    prompt: approved
    routes: [{to: $end}]
output:
  result: "{% if cloud is defined %}{{ cloud.output.result }}{% else %}local{% endif %}"
""")
    peer.replies = ['{"escalate":true}']
    cloud = CopilotProvider(mock_handler=lambda *_: {})
    execute = AsyncMock(
        return_value=AgentOutput(
            content={"result": "cloud answer"},
            raw_response="cloud answer",
            model="cloud-fixture",
            input_tokens=1_000_000,
            output_tokens=0,
        )
    )
    monkeypatch.setattr(cloud, "execute", execute)
    price = ModelPricing(input_per_mtok=2, output_per_mtok=3) if priced else None
    monkeypatch.setattr(cloud, "get_model_pricing", AsyncMock(return_value=price))
    monkeypatch.setattr("conductor.providers.factory.CopilotProvider", lambda **_: cloud)
    events = []
    result, usage = await _run(path, events)
    assert result == {"result": "cloud answer"}
    assert [e["provider"] for e in _data(events, "agent_started")] == ["apple", "copilot"]
    assert len(peer.turns) == execute.await_count == 1
    assert usage.total_cost_usd == (2 if priced else 0)
    assert usage.unpriced_models == ([] if priced else ["cloud-fixture"])


async def test_failure_route_and_preflight_boundaries(tmp_path: Path, peer: _Peer) -> None:
    path = tmp_path / "failure.yaml"
    path.write_text("""
workflow: {name: failure, entry_point: primary, runtime: {provider: apple}}
agents:
  - name: primary
    prompt: local-only
    on_failure: {to: handler}
    routes: [{to: $end}]
  - name: handler
    type: set
    value: "{{ primary.error.kind }}"
    routes: [{to: $end}]
output:
  kind: "{% if handler is defined %}{{ handler.output }}{% else %}ok{% endif %}"
""")
    events = []
    peer.replies = [protocol.AppleError("refusal")]
    result, _ = await _run(path, events)
    assert result == {"kind": "provider_error"}
    (failure,) = _data(events, "agent_failed")
    assert failure["handled"] and failure["on_failure"] == "handler"
    peer.tokens = _WINDOW
    with pytest.raises(ProviderError, match="context"):
        await _run(path, [])
    assert len(peer.turns) == 1
