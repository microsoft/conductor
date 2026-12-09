"""Unit tests for Copilot session resume functionality.

Tests cover:
- Session ID tracking during agent execution
- Session resume with stored session IDs
- Graceful fallback when resume_session fails
"""

from __future__ import annotations

import asyncio
import logging
import os
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from conductor.config.schema import AgentDef
from conductor.providers.copilot import CopilotProvider
from conductor.session_resume import (
    InvocationIdentity,
    ResumeRecord,
    invocation_scope,
)
from tests.test_providers.copilot_session_harness import (
    ScriptedCopilotClient,
    scripted_provider,
)


def _make_agent(name: str = "test_agent") -> AgentDef:
    """Create a minimal AgentDef for testing."""
    return AgentDef(name=name, model="gpt-4o", prompt="Test prompt")


# ---------------------------------------------------------------------------
# E5-T5: Session ID tracking
# ---------------------------------------------------------------------------


class TestSessionIdTracking:
    """Verify that session IDs are captured after create_session()."""

    def test_initial_session_ids_empty(self) -> None:
        """New provider starts with no tracked session IDs."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"r": 1})
        assert provider.get_session_ids() == {}

    @pytest.mark.asyncio
    async def test_session_id_tracked_after_sdk_call(self) -> None:
        """After executing via the real SDK path, session ID is stored."""
        known_sid = "sess-abc-123"

        # Build a fake session object returned by create_session
        mock_session = AsyncMock()
        mock_session.session_id = known_sid
        mock_session.disconnect = AsyncMock()

        # The on() callback must trigger session.idle so _send_and_wait resolves
        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            # Simulate immediate idle
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        # Build a fake client
        mock_client = AsyncMock()
        mock_client.create_session = AsyncMock(return_value=mock_session)
        mock_client.start = AsyncMock()

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True

        agent = _make_agent("researcher")

        # Patch verbose helpers to no-op
        with (
            patch("conductor.providers.copilot.CopilotProvider._log_event_verbose"),
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Do research")

        ids = provider.get_session_ids()
        assert ids == {"researcher": known_sid}

    @pytest.mark.asyncio
    async def test_session_id_tracked_per_agent(self) -> None:
        """Multiple agents each get their own session ID tracked."""

        def mock_handler(agent: AgentDef, prompt: str, context: dict[str, Any]) -> dict[str, Any]:
            return {"result": "ok"}

        # Mock handler path doesn't go through create_session, so session IDs
        # won't be tracked.  Verify that get_session_ids reflects only SDK calls.
        provider = CopilotProvider(mock_handler=mock_handler)
        await provider.execute(_make_agent("a1"), {}, "p1")
        await provider.execute(_make_agent("a2"), {}, "p2")

        # Mock handler bypasses SDK, so no session IDs captured
        assert provider.get_session_ids() == {}

    def test_get_session_ids_returns_copy(self) -> None:
        """Returned dict is a copy; mutations don't affect provider state."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {})
        provider._session_ids["x"] = "y"
        ids = provider.get_session_ids()
        ids["z"] = "w"
        assert "z" not in provider._session_ids


# ---------------------------------------------------------------------------
# E5-T6: Session resume fallback
# ---------------------------------------------------------------------------


class TestSessionResumeFallback:
    """Verify resume_session is attempted and falls back on failure."""

    def test_set_resume_session_ids(self) -> None:
        """set_resume_session_ids stores the mapping."""
        provider = CopilotProvider(mock_handler=lambda a, p, c: {"r": 1})
        provider.set_resume_session_ids({"agent_a": "sid-1"})
        assert provider._resume_session_ids == {"agent_a": "sid-1"}

    @pytest.mark.asyncio
    async def test_resume_session_attempted_when_id_available(self) -> None:
        """When a stored session ID exists, resume_session is called first."""
        resumed_sid = "sess-old-123"

        mock_session = AsyncMock()
        mock_session.session_id = "sess-resumed"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(return_value=mock_session)
        mock_client.create_session = AsyncMock()  # Should NOT be called

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids({"researcher": resumed_sid})

        agent = _make_agent("researcher")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue research")

        mock_client.resume_session.assert_called_once_with(
            resumed_sid,
            model="gpt-4o",
            permissions={"on_request": CopilotProvider._default_permission_handler},
            working_directory=os.getcwd(),
            events={"streaming": True},
            tools={"large_output": {"enabled": True, "max_size_bytes": 50000}},
        )

        mock_client.create_session.assert_not_called()

    @pytest.mark.asyncio
    async def test_legacy_checkpoint_resume_logs_info(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Legacy checkpoint (no recorded cwd) resumes by ID and logs an INFO.

        Requirement: a checkpoint saved before working_dir tracking was
        introduced has no recorded cwd. Resuming it must preserve the legacy
        resume-by-id behavior (resume_session called with the resolved cwd,
        no create_session fallback) and emit an INFO log explaining that the
        checkpoint predates working_dir tracking.
        """
        resumed_sid = "sess-old"

        mock_session = AsyncMock()
        mock_session.session_id = "sess-resumed"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(return_value=mock_session)
        mock_client.create_session = AsyncMock()  # Should NOT be called

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        # Resume ID set, but NO recorded cwd — simulates a pre-cwd checkpoint.
        provider.set_resume_session_ids({"researcher": resumed_sid})

        agent = _make_agent("researcher")

        with (
            caplog.at_level(logging.INFO, logger="conductor.providers.copilot"),
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue research")

        mock_client.resume_session.assert_called_once_with(
            resumed_sid,
            model="gpt-4o",
            permissions={"on_request": CopilotProvider._default_permission_handler},
            working_directory=os.getcwd(),
            events={"streaming": True},
            tools={"large_output": {"enabled": True, "max_size_bytes": 50000}},
        )
        mock_client.create_session.assert_not_called()
        assert any(
            "without a recorded working directory" in r.message
            and "predates working_dir tracking" in r.message
            for r in caplog.records
        )

    @pytest.mark.asyncio
    async def test_fallback_to_create_on_resume_runtime_error(self) -> None:
        """When resume_session raises RuntimeError, falls back to create_session."""
        mock_new_session = AsyncMock()
        mock_new_session.session_id = "sess-new"
        mock_new_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_new_session._callback = callback

        mock_new_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_new_session._callback(evt)

        mock_new_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(side_effect=RuntimeError("Session not found"))
        mock_client.create_session = AsyncMock(return_value=mock_new_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids({"researcher": "stale-sid"})

        agent = _make_agent("researcher")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue research")

        mock_client.resume_session.assert_called_once_with(
            "stale-sid",
            model="gpt-4o",
            permissions={"on_request": CopilotProvider._default_permission_handler},
            working_directory=os.getcwd(),
            events={"streaming": True},
            tools={"large_output": {"enabled": True, "max_size_bytes": 50000}},
        )
        mock_client.create_session.assert_called_once()
        # Session ID should now reflect the new session
        assert provider.get_session_ids()["researcher"] == "sess-new"

    @pytest.mark.asyncio
    async def test_fallback_to_create_on_generic_exception(self) -> None:
        """When resume_session raises a generic Exception, falls back gracefully."""
        mock_new_session = AsyncMock()
        mock_new_session.session_id = "sess-fallback"
        mock_new_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_new_session._callback = callback

        mock_new_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_new_session._callback(evt)

        mock_new_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(side_effect=Exception("Network error"))
        mock_client.create_session = AsyncMock(return_value=mock_new_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids({"researcher": "dead-sid"})

        agent = _make_agent("researcher")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Continue")

        mock_client.resume_session.assert_called_once()
        mock_client.create_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_fallback_logs_warning(self, caplog: pytest.LogCaptureFixture) -> None:
        """Fallback on resume failure logs a warning."""
        mock_new_session = AsyncMock()
        mock_new_session.session_id = "sess-new"
        mock_new_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_new_session._callback = callback

        mock_new_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_new_session._callback(evt)

        mock_new_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock(side_effect=RuntimeError("Session expired"))
        mock_client.create_session = AsyncMock(return_value=mock_new_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        provider.set_resume_session_ids({"agent1": "expired-sid"})

        agent = _make_agent("agent1")

        with (
            caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"),
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Do task")

        assert any("Could not resume session" in r.message for r in caplog.records)
        assert any("Falling back to new session" in r.message for r in caplog.records)

    @pytest.mark.asyncio
    async def test_no_resume_when_no_stored_id(self) -> None:
        """When no stored session ID exists for an agent, create_session is used."""
        mock_session = AsyncMock()
        mock_session.session_id = "sess-brand-new"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock()
        mock_client.create_session = AsyncMock(return_value=mock_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True
        # Set resume IDs for a *different* agent
        provider.set_resume_session_ids({"other_agent": "some-sid"})

        agent = _make_agent("researcher")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Start fresh")

        mock_client.resume_session.assert_not_called()
        mock_client.create_session.assert_called_once()

    @pytest.mark.asyncio
    async def test_no_resume_when_empty_resume_ids(self) -> None:
        """When resume_session_ids is empty, create_session is used directly."""
        mock_session = AsyncMock()
        mock_session.session_id = "sess-fresh"
        mock_session.disconnect = AsyncMock()

        def _fake_on(callback: Any) -> None:
            mock_session._callback = callback

        mock_session.on = _fake_on

        async def _fake_send(msg: Any) -> None:
            evt = MagicMock()
            evt.type = MagicMock()
            evt.type.value = "session.idle"
            mock_session._callback(evt)

        mock_session.send = _fake_send

        mock_client = AsyncMock()
        mock_client.resume_session = AsyncMock()
        mock_client.create_session = AsyncMock(return_value=mock_session)

        provider = CopilotProvider()
        provider._client = mock_client
        provider._started = True

        agent = _make_agent("agent1")

        with (
            patch("conductor.cli.app.is_verbose", return_value=False),
            patch("conductor.cli.app.is_full", return_value=False),
        ):
            await provider.execute(agent, {}, "Go")

        mock_client.resume_session.assert_not_called()
        mock_client.create_session.assert_called_once()


# ---------------------------------------------------------------------------
# Invocation-scoped checkpoint recovery (#722)
# ---------------------------------------------------------------------------


def _scope(step: str = "researcher", iteration: int = 0, **extra: Any) -> Any:
    return InvocationIdentity(workflow="wf", generation=1, step=step, iteration=iteration, **extra)


def _candidate(scope: Any, session: str = "sid-old", **settings: Any) -> Any:
    recorded: dict[str, Any] = {
        "cwd": os.getcwd(),
        "model": "gpt-4o",
        "reasoning_effort": None,
        "context_tier": None,
    }
    recorded.update(settings)
    return ResumeRecord(provider="copilot", identity=scope, session=session, settings=recorded)


async def _scoped_execute(provider: CopilotProvider, agent: AgentDef, scope: Any) -> Any:
    with invocation_scope(scope):
        return await provider.execute(agent, {}, "TASK:x")


class TestScopedRecovery:
    async def test_cancelled_attachment_remains_exportable_but_not_claimable(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        scope = _scope()
        candidate = _candidate(scope)
        provider.restore_resume_records([candidate])
        attaching = asyncio.Event()

        async def attach(*args: Any, **kwargs: Any) -> None:
            attaching.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(client, "resume_session", attach)
        task = asyncio.create_task(_scoped_execute(provider, _make_agent("researcher"), scope))
        await asyncio.wait_for(attaching.wait(), timeout=5)
        assert provider.get_resume_records() == [candidate]
        assert provider._recovery.take(scope) is None

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert provider.get_resume_records() == [candidate]

        restored_client = ScriptedCopilotClient()
        restored = scripted_provider(restored_client, monkeypatch, model="gpt-4o")
        restored.restore_resume_records(provider.get_resume_records())
        await _scoped_execute(restored, _make_agent("researcher"), scope)
        assert [sid for sid, _ in restored_client.resumes] == [candidate.session]
        assert restored.get_resume_records() == []

    async def test_failed_attachment_is_discarded_before_fresh_creation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        client.resume_error = RuntimeError("gone")
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        scope = _scope()
        provider.restore_resume_records([_candidate(scope)])
        creating = asyncio.Event()
        create = client.create_session

        async def blocked_create(**kwargs: Any) -> Any:
            creating.set()
            await asyncio.Event().wait()

        monkeypatch.setattr(client, "create_session", blocked_create)
        task = asyncio.create_task(_scoped_execute(provider, _make_agent("researcher"), scope))
        await asyncio.wait_for(creating.wait(), timeout=5)
        assert provider.get_resume_records() == []
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        monkeypatch.setattr(client, "create_session", create)
        client.hang_once.add("x")
        task = asyncio.create_task(_scoped_execute(provider, _make_agent("researcher"), scope))
        await asyncio.wait_for(client.hung.wait(), timeout=5)
        (replacement,) = provider.get_resume_records()
        assert replacement.session == "sid-1"
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert provider.get_resume_records() == [replacement]

    async def test_one_resume_then_fresh_sessions_for_the_same_agent(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        scope = _scope()
        provider.restore_resume_records([_candidate(scope)])

        for _ in range(3):
            await _scoped_execute(provider, _make_agent("researcher"), scope)

        assert [sid for sid, _ in client.resumes] == ["sid-old"]
        assert len(client.creates) == 2
        # A complete result finishes the invocation: nothing left to export.
        assert provider.get_resume_records() == []

    async def test_candidate_for_another_invocation_is_not_used(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        provider.restore_resume_records([_candidate(_scope(iteration=0))])

        await _scoped_execute(provider, _make_agent("researcher"), _scope(iteration=2))

        assert client.resumes == []
        # Still exported: the invocation it belongs to has not run yet.
        assert [r.identity for r in provider.get_resume_records()] == [_scope(iteration=0)]

    async def test_scoped_call_never_falls_back_to_the_agent_name_map(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        provider.set_resume_session_ids({"researcher": "sid-legacy"})

        await _scoped_execute(provider, _make_agent("researcher"), _scope())

        assert client.resumes == []

    async def test_failed_resume_consumes_the_candidate(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        client.resume_error = RuntimeError("gone")
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        scope = _scope()
        provider.restore_resume_records([_candidate(scope)])

        await _scoped_execute(provider, _make_agent("researcher"), scope)
        await _scoped_execute(provider, _make_agent("researcher"), scope)

        assert [sid for sid, _ in client.resumes] == ["sid-old"]
        assert len(client.creates) == 2

    @pytest.mark.parametrize(
        ("recorded", "agent_kwargs", "reason"),
        [
            ({"model": "gpt-5"}, {}, "model changed from 'gpt-5' to 'gpt-4o'"),
            ({"reasoning_effort": "high"}, {}, "reasoning_effort changed from 'high' to None"),
            (
                {},
                {"reasoning": {"effort": "low"}},
                "reasoning_effort changed from None to 'low'",
            ),
            ({"context_tier": "long_context"}, {}, "context_tier changed"),
            ({"cwd": "/elsewhere"}, {}, "working directory changed from /elsewhere"),
        ],
    )
    async def test_changed_settings_start_fresh_with_a_warning(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        recorded: dict[str, Any],
        agent_kwargs: dict[str, Any],
        reason: str,
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        monkeypatch.setattr(provider, "_validate_reasoning_effort_for_model", AsyncMock())
        scope = _scope()
        provider.restore_resume_records([_candidate(scope, **recorded)])
        agent = AgentDef(name="researcher", model="gpt-4o", prompt="p", **agent_kwargs)

        with caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"):
            await _scoped_execute(provider, agent, scope)

        assert client.resumes == []
        assert len(client.creates) == 1
        assert reason in caplog.text
        # Consumed: a retry of the invocation does not reconsider it.
        assert provider.get_resume_records() == []

    async def test_unrecorded_settings_are_never_assumed_compatible(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        scope = _scope()
        provider.restore_resume_records(
            [ResumeRecord("copilot", scope, "sid-old", {"cwd": os.getcwd(), "model": "gpt-4o"})]
        )

        with caplog.at_level(logging.WARNING, logger="conductor.providers.copilot"):
            await _scoped_execute(provider, _make_agent("researcher"), scope)

        assert client.resumes == []
        assert "reasoning_effort was not recorded" in caplog.text

    async def test_resume_resends_every_resolved_create_option(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        monkeypatch.setattr(provider, "_validate_reasoning_effort_for_model", AsyncMock())
        agent = AgentDef(
            name="researcher",
            model="gpt-4o",
            prompt="p",
            system_prompt="be brief",
            reasoning={"effort": "high"},
            context_tier="long_context",
        )
        scope = _scope()

        # The first invocation records its settings; a second provider instance
        # resumes it with the same declaration.
        client.hang_once.add("x")
        with invocation_scope(scope):
            task = asyncio.ensure_future(provider.execute(agent, {}, "TASK:x"))
            await client.hung.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        (record,) = provider.get_resume_records()

        resumed = scripted_provider(client, monkeypatch, model="gpt-4o")
        monkeypatch.setattr(resumed, "_validate_reasoning_effort_for_model", AsyncMock())
        resumed.restore_resume_records([record])
        await _scoped_execute(resumed, agent, scope)

        ((sid, options),) = client.resumes
        (_, created) = client.creates[0]
        assert sid == record.session
        # Identical to the create options: nothing the runtime does not keep
        # across resume is dropped.
        assert options == created
        assert options["model"] == "gpt-4o"
        assert options["inference"] == {"reasoning_effort": "high", "context_tier": "long_context"}
        assert options["events"] == {"streaming": True}
        assert options["system_message"] == {"mode": "replace", "content": "be brief"}

    async def test_interrupted_call_stays_recoverable_after_cancellation(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        client = ScriptedCopilotClient()
        client.hang_once.add("x")
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        scope = _scope()
        with invocation_scope(scope):
            task = asyncio.ensure_future(provider.execute(_make_agent("researcher"), {}, "TASK:x"))
        await client.hung.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        (record,) = provider.get_resume_records()
        assert record.identity == scope
        assert record.session == "sid-1"
        assert record.settings == {
            "cwd": os.getcwd(),
            "model": "gpt-4o",
            "reasoning_effort": None,
            "context_tier": None,
        }

    async def test_legacy_hook_is_one_shot(self, monkeypatch: pytest.MonkeyPatch) -> None:
        client = ScriptedCopilotClient()
        provider = scripted_provider(client, monkeypatch, model="gpt-4o")
        provider.set_resume_session_ids({"researcher": "sid-legacy"})

        await provider.execute(_make_agent("researcher"), {}, "TASK:x")
        await provider.execute(_make_agent("researcher"), {}, "TASK:x")

        assert [sid for sid, _ in client.resumes] == ["sid-legacy"]
        assert len(client.creates) == 1
