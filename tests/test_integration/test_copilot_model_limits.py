"""Copilot BYOK model budgets from workflow YAML to the SDK session (#603).

The hermetic tests drive ``load_config`` -> ``ProviderRegistry`` ->
``WorkflowEngine`` -> ``CopilotProvider`` against a fake SDK client and assert
the exact ``inference.models`` entry each session registers, including
validator graders, dialog evaluation and sub-workflow agents that share the
root provider.

The ``real_api`` cases run the real Copilot CLI against a loopback
OpenAI-compatible server and observe the runtime's own ``session.usage_info``
and ``session.compaction_start`` events. They need no API key or paid
endpoint, but they spawn a real CLI, so they are opt-in::

    uv run pytest tests/test_integration/test_copilot_model_limits.py -n 0 -m real_api -v

The CLI is never downloaded. The tests use ``CONDUCTOR_TEST_COPILOT_CLI``,
then ``COPILOT_CLI_PATH``, then ``copilot`` on ``PATH``, and skip otherwise.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import textwrap
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conductor.config.loader import load_config
from conductor.config.schema import AgentDef, DialogConfig
from conductor.engine.workflow import WorkflowEngine
from conductor.exceptions import ProviderError
from conductor.providers.base import AgentOutput
from conductor.providers.copilot import CopilotProvider
from conductor.providers.registry import ProviderRegistry

_LARGE = {
    "max_context_window_tokens": 1_048_576,
    "max_prompt_tokens": 917_504,
    "max_output_tokens": 131_072,
}
_SMALL = {
    "max_context_window_tokens": 64_000,
    "max_prompt_tokens": 48_000,
    "max_output_tokens": 16_000,
}
_GRADER = {
    "max_context_window_tokens": 200_000,
    "max_prompt_tokens": 150_000,
    "max_output_tokens": 50_000,
}

_RUNTIME = """\
runtime:
  default_model: org/large-model
  provider:
    name: copilot
    base_url: http://127.0.0.1:9/v1
    api_key: sk-hermetic
    model_limits:
      org/large-model: {max_context_window_tokens: 1048576, max_prompt_tokens: 917504, max_output_tokens: 131072}
      small: {max_context_window_tokens: 64000, max_prompt_tokens: 48000, max_output_tokens: 16000}
      grader: {max_context_window_tokens: 200000, max_prompt_tokens: 150000, max_output_tokens: 50000}
"""  # noqa: E501


# --------------------------------------------------------------------------
# Hermetic YAML -> registry -> engine -> provider
# --------------------------------------------------------------------------


def _event(event_type: str, **data: Any) -> Any:
    return SimpleNamespace(type=SimpleNamespace(value=event_type), data=SimpleNamespace(**data))


class _Session:
    def __init__(self, session_id: str, content: str) -> None:
        self.session_id = session_id
        self._content = content
        self._handler: Any = None

    def on(self, handler: Any) -> None:
        self._handler = handler

    async def send(self, prompt: str) -> None:
        self._handler(_event("assistant.message", content=self._content, message=self._content))
        self._handler(_event("session.idle"))

    async def disconnect(self) -> None:
        return None

    async def destroy(self) -> None:
        return None


def _role(kwargs: dict[str, Any]) -> str:
    system = (kwargs.get("system_message") or {}).get("content", "")
    if system.startswith("You are an output validator"):
        return "grader"
    if system.startswith("You are a dialog trigger evaluator"):
        return "dialog"
    return "agent"


class _Client:
    """Fake SDK client recording each session's role and registered model entry."""

    def __init__(self) -> None:
        self.sessions: list[tuple[str, dict[str, Any]]] = []
        self.fail_roles: set[str] = set()

    async def create_session(self, **kwargs: Any) -> _Session:
        role = _role(kwargs)
        self.sessions.append((role, kwargs))
        if role in self.fail_roles:
            raise RuntimeError(f"scripted {role} session failure")
        content = {
            "grader": {"passed": True, "issues": []},
            "dialog": {"trigger": False, "reason": "fine", "question": ""},
            "agent": {"answer": "ok"},
        }[role]
        return _Session(f"s{len(self.sessions)}", json.dumps(content))

    async def list_models(self) -> list[Any]:
        return []

    def entries(self, role: str | None = None) -> list[dict[str, Any]]:
        return [
            entry
            for kind, kwargs in self.sessions
            if role is None or kind == role
            for entry in kwargs["inference"]["models"]
        ]


@pytest.fixture
def fake_client(monkeypatch: pytest.MonkeyPatch) -> _Client:
    client = _Client()

    async def started(self: CopilotProvider) -> None:
        self._client = client
        self._started = True

    async def connected(self: CopilotProvider) -> bool:
        return True

    monkeypatch.setattr(CopilotProvider, "_ensure_client_started", started)
    monkeypatch.setattr(CopilotProvider, "validate_connection", connected)
    monkeypatch.setattr(CopilotProvider, "_calculate_delay", lambda self, attempt, config: 0.0)
    return client


def _workflow(path: Path, agents: str, *, runtime: str = _RUNTIME, inputs: str = "") -> Path:
    path.write_text(
        "workflow:\n"
        f"  name: {path.stem}\n"
        "  entry_point: answer\n"
        + textwrap.indent(runtime, "  ")
        + textwrap.indent(inputs, "  ")
        + "agents:\n"
        + textwrap.indent(textwrap.dedent(agents).strip("\n"), "  ")
        + "\noutput: {}\n",
        encoding="utf-8",
    )
    return path


async def _run(path: Path, inputs: dict[str, Any] | None = None) -> WorkflowEngine:
    config = load_config(path)
    async with ProviderRegistry(config) as registry:
        engine = WorkflowEngine(config, registry=registry, workflow_path=path)
        await engine.run(inputs or {})
    return engine


def _entry(model: str, budgets: dict[str, int]) -> dict[str, Any]:
    return {"provider": "conductor", "id": model, **budgets}


async def test_listed_primary_and_grader_models_register_their_budgets(
    fake_client: _Client, tmp_path: Path
) -> None:
    # Requirement: every session, including the grader, registers its own model's budgets.
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          tools: []
          prompt: Answer
          output: {answer: {type: string}}
          validator: {criteria: Must answer, model: grader}
          routes: [{to: second}]
        - name: second
          model: small
          tools: []
          prompt: Again
          output: {answer: {type: string}}
          routes: [{to: $end}]
        """,
    )

    await _run(path)

    assert fake_client.entries("agent") == [
        _entry("org/large-model", _LARGE),
        _entry("small", _SMALL),
    ]
    assert fake_client.entries("grader") == [_entry("grader", _GRADER)]
    for _, kwargs in fake_client.sessions:
        (connection,) = kwargs["inference"]["providers"]
        assert not connection.keys() & _LARGE.keys()


async def test_unlisted_primary_model_is_refused_before_any_session(
    fake_client: _Client, tmp_path: Path
) -> None:
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          model: unlisted
          prompt: Answer
          routes: [{to: $end}]
        """,
    )

    with pytest.raises(ProviderError, match="'unlisted' has no entry in runtime.provider"):
        await _run(path)
    assert fake_client.sessions == []


async def test_unlisted_grader_model_fails_instead_of_passing(
    fake_client: _Client, tmp_path: Path
) -> None:
    # Requirement: preflight precedes the validator's fail-open boundary.
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          tools: []
          prompt: Answer
          output: {answer: {type: string}}
          validator: {criteria: Must answer, model: unlisted-grader}
          routes: [{to: $end}]
        """,
    )

    with pytest.raises(ProviderError, match="'unlisted-grader'"):
        await _run(path)
    assert [role for role, _ in fake_client.sessions] == ["agent"]


async def test_grader_invocation_failure_stays_fail_open(
    fake_client: _Client, tmp_path: Path
) -> None:
    # Negative control: an ordinary grader failure is still treated as a pass.
    fake_client.fail_roles.add("grader")
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          tools: []
          prompt: Answer
          output: {answer: {type: string}}
          validator: {criteria: Must answer, model: grader}
          routes: [{to: $end}]
        """,
    )

    engine = await _run(path)

    graders = fake_client.entries("grader")
    assert graders and all(entry == _entry("grader", _GRADER) for entry in graders)
    assert engine.context.get_for_template()["answer"]["output"] == {"answer": "ok"}


async def test_dialog_evaluation_registers_budgets(fake_client: _Client, tmp_path: Path) -> None:
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          model: small
          tools: []
          prompt: Answer
          output: {answer: {type: string}}
          dialog: {trigger_prompt: Ask when unsure}
          routes: [{to: $end}]
        """,
    )

    await _run(path)

    assert fake_client.entries("dialog") == [_entry("small", _SMALL)]


async def test_rendered_selections_reach_primary_and_grader(
    fake_client: _Client, tmp_path: Path
) -> None:
    # Requirement: a templated model is rendered before preflight and before the grader runs.
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          model: "{{ workflow.input.model }}"
          tools: []
          prompt: Answer
          output: {answer: {type: string}}
          validator: {criteria: Must answer, model: "{{ workflow.input.grader }}"}
          routes: [{to: $end}]
        """,
        inputs=(
            "input:\n"
            "  model: {type: string, default: small}\n"
            "  grader: {type: string, default: grader}\n"
        ),
    )

    await _run(path, {"model": "small", "grader": "grader"})

    assert fake_client.entries("agent") == [_entry("small", _SMALL)]
    assert fake_client.entries("grader") == [_entry("grader", _GRADER)]


async def test_rendered_unlisted_selection_is_refused(fake_client: _Client, tmp_path: Path) -> None:
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          model: "{{ workflow.input.model }}"
          prompt: Answer
          routes: [{to: $end}]
        """,
        inputs="input:\n  model: {type: string, default: small}\n",
    )

    with pytest.raises(ProviderError, match="'rendered-unlisted'"):
        await _run(path, {"model": "rendered-unlisted"})
    assert fake_client.sessions == []


async def test_provider_override_does_not_inherit_profiles(
    fake_client: _Client, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a per-agent switch to another provider runs without Copilot budgets.
    from conductor.providers import registry as registry_module

    real_create = registry_module.create_provider
    other_settings: list[Any] = []

    class _Other(CopilotProvider, abstract=True):
        async def execute(self, agent: AgentDef, *args: Any, **kwargs: Any) -> AgentOutput:
            return AgentOutput(content={"answer": "other"}, raw_response="{}", model=agent.model)

    async def create(**kwargs: Any) -> Any:
        if kwargs["provider_type"] == "copilot":
            return await real_create(**kwargs)
        other_settings.append(kwargs["provider_settings"])
        return _Other(mock_handler=lambda *a: {})

    monkeypatch.setattr(registry_module, "create_provider", create)
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          tools: []
          prompt: Answer
          output: {answer: {type: string}}
          routes: [{to: other}]
        - name: other
          provider: claude
          model: claude-unlisted
          prompt: Other
          output: {answer: {type: string}}
          routes: [{to: $end}]
        """,
    )

    await _run(path)

    assert other_settings == [None]
    assert fake_client.entries() == [_entry("org/large-model", _LARGE)]


async def test_sub_workflow_shares_root_profiles(fake_client: _Client, tmp_path: Path) -> None:
    # Requirement: child agents use the root provider's profiles and default model.
    _workflow(
        tmp_path / "child.yaml",
        """
        - name: answer
          tools: []
          prompt: Child
          output: {answer: {type: string}}
          validator: {criteria: Must answer, model: grader}
          routes: [{to: second}]
        - name: second
          model: small
          tools: []
          prompt: Child again
          output: {answer: {type: string}}
          routes: [{to: $end}]
        """,
        runtime="runtime:\n  default_model: child-default\n",
    )
    root = _workflow(
        tmp_path / "root.yaml",
        """
        - name: answer
          type: workflow
          workflow: ./child.yaml
          routes: [{to: $end}]
        """,
    )

    await _run(root)

    assert fake_client.entries("agent") == [
        _entry("org/large-model", _LARGE),
        _entry("small", _SMALL),
    ]
    assert fake_client.entries("grader") == [_entry("grader", _GRADER)]


async def test_sub_workflow_unlisted_model_is_refused(fake_client: _Client, tmp_path: Path) -> None:
    _workflow(
        tmp_path / "child.yaml",
        """
        - name: answer
          model: child-only
          prompt: Child
          routes: [{to: $end}]
        """,
    )
    root = _workflow(
        tmp_path / "root.yaml",
        """
        - name: answer
          type: workflow
          workflow: ./child.yaml
          routes: [{to: $end}]
        """,
    )

    with pytest.raises(ProviderError, match="'child-only'"):
        await _run(root)
    assert fake_client.sessions == []


class _DialogProvider(CopilotProvider, abstract=True):
    """Real Copilot preflight, scripted dialog turns."""

    def __init__(self, dialog: Callable[[], str], model: str) -> None:
        from conductor.config.schema import ProviderSettings

        settings = ProviderSettings.model_validate(
            {
                "name": "copilot",
                "base_url": "http://127.0.0.1:9/v1",
                "model_limits": {"small": _SMALL},
            }
        )
        super().__init__(mock_handler=lambda *a: {}, model=model, provider_settings=settings)
        self._dialog = dialog
        self.dialog_turns = 0

    async def execute_dialog_turn(self, *args: Any, **kwargs: Any) -> str:
        self.dialog_turns += 1
        return self._dialog()


def _dialog_engine(tmp_path: Path, provider: CopilotProvider) -> tuple[WorkflowEngine, AgentDef]:
    path = _workflow(
        tmp_path / "wf.yaml",
        """
        - name: answer
          prompt: Answer
          routes: [{to: $end}]
        """,
    )
    config = load_config(path)
    engine = WorkflowEngine(config, provider=provider, workflow_path=path)
    agent = AgentDef(name="answer", prompt="p", dialog=DialogConfig(trigger_prompt="t"))
    return engine, agent


async def test_dialog_preflight_precedes_fail_open(tmp_path: Path) -> None:
    # Requirement: an unlisted dialog model is a configuration error, not a skipped dialog.
    from conductor.executor.agent import AgentExecutor

    provider = _DialogProvider(lambda: '{"trigger": false}', model="unlisted")
    engine, agent = _dialog_engine(tmp_path, provider)
    output = AgentOutput(content={"answer": "ok"}, raw_response="{}")

    with pytest.raises(ProviderError, match="'unlisted'"):
        await engine._handle_dialog(agent, output, {}, AgentExecutor(provider))
    assert provider.dialog_turns == 0


async def test_dialog_invocation_failure_stays_fail_open(tmp_path: Path) -> None:
    # Negative control: an ordinary dialog evaluation failure still skips dialog.
    from conductor.executor.agent import AgentExecutor

    def broken() -> str:
        raise RuntimeError("scripted dialog failure")

    provider = _DialogProvider(broken, model="small")
    engine, agent = _dialog_engine(tmp_path, provider)
    output = AgentOutput(content={"answer": "ok"}, raw_response="{}")

    assert await engine._handle_dialog(agent, output, {}, AgentExecutor(provider)) is output
    assert provider.dialog_turns == 1


# --------------------------------------------------------------------------
# Native CLI (opt in with -m real_api; no API key, loopback endpoint only)
# --------------------------------------------------------------------------

_FILLER_WORDS = 55_000
_REPLY = "OK"


class _ChatServer(ThreadingHTTPServer):
    """Loopback Chat Completions and Responses endpoints (JSON and SSE)."""

    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _ChatHandler)
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()


class _ChatHandler(BaseHTTPRequestHandler):
    server: _ChatServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return None

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        data = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self) -> None:  # noqa: N802
        if self.path.rstrip("/").endswith("/models"):
            self._json(200, {"object": "list", "data": []})
        else:
            self._json(404, {"error": {"message": "not found"}})

    def do_POST(self) -> None:  # noqa: N802
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        with self.server.lock:
            self.server.requests.append({"path": self.path, "body": body})
        if self.path.rstrip("/").endswith("/responses"):
            self._responses(body)
            return
        if not self.path.rstrip("/").endswith("/chat/completions"):
            self._json(404, {"error": {"message": f"unsupported path {self.path}"}})
            return
        model = body.get("model", "unknown")
        prompt_chars = sum(len(json.dumps(m)) for m in body.get("messages", []))
        usage = {
            "prompt_tokens": max(1, prompt_chars // 4),
            "completion_tokens": 1,
            "total_tokens": max(1, prompt_chars // 4) + 1,
        }
        if not body.get("stream"):
            self._json(
                200,
                {
                    "id": "chatcmpl-local",
                    "object": "chat.completion",
                    "created": 0,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": _REPLY},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": usage,
                },
            )
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        chunks = [
            {"delta": {"role": "assistant", "content": _REPLY}, "finish_reason": None},
            {"delta": {}, "finish_reason": "stop"},
        ]
        for index, choice in enumerate(chunks):
            payload: dict[str, Any] = {
                "id": "chatcmpl-local",
                "object": "chat.completion.chunk",
                "created": 0,
                "model": model,
                "choices": [{"index": 0, **choice}],
            }
            if index == len(chunks) - 1:
                payload["usage"] = usage
            self.wfile.write(f"data: {json.dumps(payload)}\n\n".encode())
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()

    def _responses(self, body: dict[str, Any]) -> None:
        part = {"type": "output_text", "text": _REPLY, "annotations": []}
        item = {
            "id": "msg-local",
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [part],
        }
        input_tokens = max(1, len(json.dumps(body.get("input", []))) // 4)
        response = {
            "id": "resp-local",
            "object": "response",
            "created_at": 0,
            "status": "completed",
            "model": body.get("model", "unknown"),
            "output": [item],
            "usage": {
                "input_tokens": input_tokens,
                "output_tokens": 1,
                "total_tokens": input_tokens + 1,
            },
        }
        if not body.get("stream"):
            self._json(200, response)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        location = {"output_index": 0, "item_id": item["id"], "content_index": 0}
        events = [
            (
                "response.created",
                {"response": {**response, "status": "in_progress", "output": [], "usage": None}},
            ),
            (
                "response.output_item.added",
                {"output_index": 0, "item": {**item, "status": "in_progress", "content": []}},
            ),
            ("response.content_part.added", {**location, "part": {**part, "text": ""}}),
            ("response.output_text.delta", {**location, "delta": _REPLY}),
            ("response.output_text.done", {**location, "text": _REPLY}),
            ("response.content_part.done", {**location, "part": part}),
            ("response.output_item.done", {"output_index": 0, "item": item}),
            ("response.completed", {"response": response}),
        ]
        for sequence_number, (kind, data) in enumerate(events):
            payload = {"type": kind, "sequence_number": sequence_number, **data}
            self.wfile.write(f"event: {kind}\ndata: {json.dumps(payload)}\n\n".encode())
        self.wfile.flush()


def _native_cli() -> str:
    for candidate in (
        os.environ.get("CONDUCTOR_TEST_COPILOT_CLI"),
        os.environ.get("COPILOT_CLI_PATH"),
        shutil.which("copilot"),
    ):
        if candidate and Path(candidate).exists():
            return candidate
    pytest.skip("No Copilot CLI available; set CONDUCTOR_TEST_COPILOT_CLI (never downloaded)")


@pytest.fixture
def native_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[dict[str, Any]]:
    """Disposable home, session and workspace dirs plus a loopback endpoint."""
    cli = _native_cli()
    home = tmp_path / "home"
    workspace = tmp_path / "workspace"
    for directory in (home, workspace):
        directory.mkdir()
    for name in tuple(os.environ):
        if name.startswith(("GH_", "GITHUB_", "OPENAI_", "COPILOT_", "ANTHROPIC_")):
            monkeypatch.delenv(name)
    for name in ("HOME", "USERPROFILE", "XDG_CONFIG_HOME", "XDG_CACHE_HOME", "XDG_STATE_HOME"):
        monkeypatch.setenv(name, str(home))
    monkeypatch.setenv("COPILOT_HOME", str(home / ".copilot"))
    monkeypatch.setenv("COPILOT_CLI_PATH", cli)
    monkeypatch.setenv("COPILOT_SKIP_CLI_DOWNLOAD", "1")
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    monkeypatch.setenv("no_proxy", "127.0.0.1,localhost")
    version = subprocess.run(
        [cli, "--version"], capture_output=True, text=True, timeout=30, check=False
    ).stdout.strip()
    server = _ChatServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield {
            "cli": cli,
            "cli_version": version,
            "base_url": f"http://127.0.0.1:{server.server_port}/v1",
            "server": server,
            "workspace": workspace,
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=10)


def _native_provider(
    env: dict[str, Any], limits: dict[str, Any] | None, *, wire_api: str = "completions"
) -> CopilotProvider:
    from conductor.config.schema import ProviderSettings

    settings: dict[str, Any] = {
        "name": "copilot",
        "base_url": env["base_url"],
        "api_key": "sk-loopback",
        "wire_api": wire_api,
    }
    if limits is not None:
        settings["model_limits"] = limits
    return CopilotProvider(
        provider_settings=ProviderSettings.model_validate(settings),
        model="custom/large-model",
    )


async def _native_turns(
    env: dict[str, Any], provider: CopilotProvider, model: str
) -> list[tuple[str, Any]]:
    """One ~110k-token turn, then a short turn resumed by session ID."""
    events: list[tuple[str, Any]] = []
    original = provider._send_and_wait

    async def observing_send(session: Any, *args: Any, **kwargs: Any) -> Any:
        def on_event(event: Any) -> None:
            kind = event.type.value if hasattr(event.type, "value") else str(event.type)
            if kind in ("session.usage_info", "session.compaction_start"):
                events.append((kind, event.data))

        session.on(on_event)
        return await original(session, *args, **kwargs)

    provider._send_and_wait = observing_send  # type: ignore[method-assign]
    agent = AgentDef(
        name="native",
        model=model,
        prompt="p",
        tools=[],
        working_dir=str(env["workspace"]),
        max_session_seconds=240,
    )
    filler = " ".join(f"w{index % 997}" for index in range(_FILLER_WORDS))
    try:
        async with asyncio.timeout(300):
            await provider.execute(agent, {}, f"Reply {_REPLY}. Context: {filler}")
            first = provider.get_session_ids()["native"]
            provider.set_resume_session_ids(provider.get_session_ids())
            provider.set_resume_session_cwds(provider.get_session_cwds())
            await provider.execute(agent, {}, f"Reply {_REPLY} again.")
    finally:
        await provider.close()
    # A failed resume falls back to a new session; the second turn must have
    # continued the first one, carrying its large history.
    assert provider.get_session_ids()["native"] == first
    (resumed,) = [
        item
        for item in env["server"].requests
        if item["body"].get("model") == model and "again." in json.dumps(item["body"])
    ][-1:]
    assert "w996" in json.dumps(resumed["body"].get("messages", resumed["body"].get("input")))
    return events


def _limits_seen(events: list[tuple[str, Any]]) -> set[int]:
    return {
        int(getattr(data, "token_limit", 0) or 0)
        for kind, data in events
        if kind == "session.usage_info"
    } - {0}


def _compacted(events: list[tuple[str, Any]]) -> bool:
    return any(kind == "session.compaction_start" for kind, _ in events)


def _record_versions(env: dict[str, Any], request: pytest.FixtureRequest) -> None:
    from importlib.metadata import version

    request.node.user_properties.append(("copilot_cli", env["cli_version"]))
    request.node.user_properties.append(("copilot_sdk", version("microsoft-copilot-sdk")))
    bodies = [
        {key: value for key, value in item["body"].items() if key not in ("messages", "input")}
        for item in env["server"].requests
    ]
    request.node.user_properties.append(("request_bodies", json.dumps(bodies)))


@pytest.mark.real_api
async def test_native_default_limit_compacts(
    native_env: dict[str, Any], request: pytest.FixtureRequest
) -> None:
    # Baseline: with no profile the runtime falls back to its 128k default and compacts.
    events = await _native_turns(
        native_env, _native_provider(native_env, None), "custom/large-model"
    )
    _record_versions(native_env, request)
    assert 128_000 in _limits_seen(events), events
    assert _compacted(events), events


@pytest.mark.real_api
@pytest.mark.parametrize(
    ("wire_api", "endpoint", "output_field"),
    [
        ("completions", "/chat/completions", "max_tokens"),
        ("responses", "/responses", "max_output_tokens"),
    ],
)
async def test_native_profiles_survive_resume_per_model(
    native_env: dict[str, Any],
    request: pytest.FixtureRequest,
    wire_api: str,
    endpoint: str,
    output_field: str,
) -> None:
    # Requirement: create and resume both register the profile, so no compaction occurs,
    # and a second model gets its own limit.
    limits = {
        "custom/large-model": {
            "max_context_window_tokens": 1_048_576,
            "max_prompt_tokens": 917_504,
            "max_output_tokens": 131_072,
        },
        "custom/second-model": {
            "max_context_window_tokens": 800_000,
            "max_prompt_tokens": 700_000,
            "max_output_tokens": 100_000,
        },
    }
    large = await _native_turns(
        native_env, _native_provider(native_env, limits, wire_api=wire_api), "custom/large-model"
    )
    second = await _native_turns(
        native_env, _native_provider(native_env, limits, wire_api=wire_api), "custom/second-model"
    )
    _record_versions(native_env, request)
    for model, profile in limits.items():
        initial, resumed = [
            item
            for item in native_env["server"].requests
            if item["body"].get("model") == model and item["path"].endswith(endpoint)
        ]
        assert "again." not in json.dumps(initial["body"])
        assert "again." in json.dumps(resumed["body"])
        assert initial["body"][output_field] == profile["max_output_tokens"]
        assert resumed["body"][output_field] == profile["max_output_tokens"]
    assert _limits_seen(large) == {917_504}, large
    assert not _compacted(large), large
    assert _limits_seen(second) == {700_000}, second
    assert not _compacted(second), second
