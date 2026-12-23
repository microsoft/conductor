"""A scripted Copilot SDK client for checkpoint session recovery tests.

Unlike ``CopilotProvider(mock_handler=...)``, which bypasses session handling,
this fake drives the provider's real ``create_session`` / ``resume_session``
selection and ``_send_and_wait`` event loop, and records every call.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conductor.config.loader import load_workflow
from conductor.engine.checkpoint import CheckpointData, CheckpointManager
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import WorkflowEngine
from conductor.providers.copilot import CopilotProvider, RetryConfig

_MARKER = re.compile(r"TASK:([\w.\[\]-]+)")


def _event(event_type: str, **data: Any) -> Any:
    return SimpleNamespace(type=SimpleNamespace(value=event_type), data=SimpleNamespace(**data))


class ScriptedSession:
    """A session that answers each prompt through its client."""

    def __init__(self, client: ScriptedCopilotClient, session_id: str, model: str | None) -> None:
        self.client = client
        self.session_id = session_id
        self.model = model
        self.prompts: list[str] = []
        self.disconnected = False
        self._handlers: list[Any] = []

    def on(self, handler: Any) -> None:
        self._handlers.append(handler)

    async def send(self, prompt: str) -> None:
        self.prompts.append(prompt)
        await self.client.respond(self, prompt)

    def emit(self, event: Any) -> None:
        self._handlers[-1](event)

    async def disconnect(self) -> None:
        self.disconnected = True

    async def abort(self) -> None:
        self.emit(_event("session.idle"))


class ScriptedCopilotClient:
    """Records SDK calls and answers prompts tagged ``TASK:<marker>``.

    A marker listed in :attr:`fail_once` fails its next send with a routable
    session error (HTTP 503); one in :attr:`hang_once` then blocks its next
    send until the call is cancelled and sets :attr:`hung`. Every other send
    answers immediately with usage reported for the session's model, so the
    provider's resolved model and any mismatch warning reflect what the
    session was actually created or resumed with.
    """

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.sessions: dict[str, ScriptedSession] = {}
        self.hang_once: set[str] = set()
        self.fail_once: set[str] = set()
        self.hung = asyncio.Event()
        self.answered: list[tuple[str, str]] = []
        self.resume_error: Exception | None = None

    @property
    def creates(self) -> list[tuple[str, dict[str, Any]]]:
        return [(sid, kwargs) for kind, sid, kwargs in self.calls if kind == "create"]

    @property
    def resumes(self) -> list[tuple[str, dict[str, Any]]]:
        return [(sid, kwargs) for kind, sid, kwargs in self.calls if kind == "resume"]

    def created_models(self) -> list[str | None]:
        return [kwargs.get("model") for _, kwargs in self.creates]

    async def create_session(self, **kwargs: Any) -> ScriptedSession:
        session_id = f"sid-{len(self.creates) + 1}"
        self.calls.append(("create", session_id, kwargs))
        session = ScriptedSession(self, session_id, kwargs.get("model"))
        self.sessions[session_id] = session
        return session

    async def resume_session(self, session_id: str, **kwargs: Any) -> ScriptedSession:
        self.calls.append(("resume", session_id, kwargs))
        if self.resume_error is not None:
            raise self.resume_error
        previous = self.sessions.get(session_id)
        model = kwargs.get("model") or (previous.model if previous is not None else None)
        session = ScriptedSession(self, session_id, model)
        self.sessions[session_id] = session
        return session

    async def list_models(self) -> list[Any]:
        return []

    async def respond(self, session: ScriptedSession, prompt: str) -> None:
        match = _MARKER.search(prompt)
        marker = match.group(1) if match else "?"
        if marker in self.fail_once:
            self.fail_once.discard(marker)
            session.emit(_event("session.error", message=f"{marker} failed", status_code=503))
            return
        if marker in self.hang_once:
            self.hang_once.discard(marker)
            self.hung.set()
            await asyncio.Event().wait()
        self.answered.append((marker, session.session_id))
        session.emit(
            _event(
                "assistant.usage",
                model=session.model,
                input_tokens=1,
                output_tokens=1,
                cache_read_tokens=None,
                cache_write_tokens=None,
                api_call_id=f"{session.session_id}-{len(self.answered)}",
            )
        )
        session.emit(_event("assistant.message", content=f"done {marker}"))
        session.emit(_event("session.idle"))


class MetadataClient(ScriptedCopilotClient):
    """Scripted client that also answers ``get_session_metadata``.

    Every session it created or resumed is known; ``forget`` drops one, as the
    runtime does when a session is deleted or pruned. ``metadata_error`` makes
    the lookup itself fail, like an auth or transport error would.
    """

    def __init__(self) -> None:
        super().__init__()
        self.known: set[str] = set()
        self.metadata_calls: list[str] = []
        self.metadata_error: Exception | None = None
        # Markers whose next send is accepted but never answered, so only an
        # interrupt (abort) ends the turn.
        self.silent_once: set[str] = set()

    def forget(self, session_id: str) -> None:
        self.known.discard(session_id)

    async def create_session(self, **kwargs: Any) -> ScriptedSession:
        session = await super().create_session(**kwargs)
        self.known.add(session.session_id)
        return session

    async def respond(self, session: ScriptedSession, prompt: str) -> None:
        marker = next((m for m in self.silent_once if f"TASK:{m}" in prompt), None)
        if marker is not None:
            self.silent_once.discard(marker)
            return
        await super().respond(session, prompt)

    async def get_session_metadata(self, session_id: str) -> Any | None:
        self.metadata_calls.append(session_id)
        if self.metadata_error is not None:
            raise self.metadata_error
        if session_id not in self.known:
            return None
        return {"sessionId": session_id}


def scripted_provider(
    client: ScriptedCopilotClient, monkeypatch: pytest.MonkeyPatch, **kwargs: Any
) -> CopilotProvider:
    """A Copilot provider wired to ``client`` without starting a runtime."""
    kwargs.setdefault("model", "gpt-5")
    provider = CopilotProvider(retry_config=RetryConfig(max_attempts=1), **kwargs)
    provider._client = client
    provider._started = True

    async def _noop() -> None:
        return None

    monkeypatch.setattr(provider, "_ensure_client_started", _noop)
    return provider


class StopWhen:
    """Dashboard stand-in whose Stop/Kill fires when ``event`` is set."""

    def __init__(self, event: asyncio.Event) -> None:
        self._event = event

    async def wait_for_stop(self) -> None:
        await self._event.wait()


def resumed_engine(
    workflow_path: Path, checkpoint: CheckpointData, **engine_kwargs: Any
) -> WorkflowEngine:
    """Build an engine restored from ``checkpoint`` as ``conductor resume`` does."""
    config = load_workflow(workflow_path)
    engine = WorkflowEngine(config, workflow_path=workflow_path, **engine_kwargs)
    engine.set_context(WorkflowContext.from_dict(checkpoint.context))
    engine.set_limits(
        LimitEnforcer.from_dict(
            checkpoint.limits,
            timeout_seconds=config.workflow.limits.timeout_seconds,
            budget_usd=config.workflow.limits.budget_usd,
            budget_mode=config.workflow.limits.budget_mode,
        )
    )
    return engine


def load_latest(engine: WorkflowEngine) -> CheckpointData:
    """Load the checkpoint ``engine`` wrote last."""
    path = engine._last_checkpoint_path
    assert path is not None
    return CheckpointManager.load_checkpoint(path)
