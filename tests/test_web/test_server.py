"""Tests for the WebDashboard server.

Tests cover:
- GET /api/state returns empty list initially, accumulates events
- WebSocket endpoint: connect, receive broadcast event, verify JSON structure
- Late-joiner: emit events, then connect client, verify /api/state returns all
- Auto-shutdown: workflow_completed + disconnect → wait_for_clients_disconnect resolves
- Broadcast error isolation: failed send doesn't crash broadcaster
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
import traceback
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from starlette.testclient import TestClient

from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.web.server import _STATIC_DIR, WebDashboard
from tests.test_web.conftest import make_client, park_gate, ws_connect


def _make_dashboard(
    *, bg: bool = False, workflow_root: Path | None = None
) -> tuple[WorkflowEventEmitter, WebDashboard]:
    """Create an emitter and dashboard pair for testing."""
    emitter = WorkflowEventEmitter()
    dashboard = WebDashboard(emitter, host="127.0.0.1", port=0, bg=bg, workflow_root=workflow_root)
    return emitter, dashboard


def _make_event(event_type: str, **data: object) -> WorkflowEvent:
    """Create a WorkflowEvent for testing."""
    return WorkflowEvent(type=event_type, timestamp=time.time(), data=dict(data))


class TestGetApiInfoIdentity:
    """``/api/info`` is what ``conductor stop`` uses to confirm identity (#344).

    The dashboard runs in the same process as the workflow, so its own PID is
    direct proof that a recorded PID really is the process listening on a port
    and has not been recycled onto something unrelated.
    """

    def test_pid_reported_before_any_workflow_started_event(self) -> None:
        """Identity must not depend on the workflow having started.

        A run killed during startup has an empty event history. If identity
        were only derivable from ``workflow_started``, it could never be
        confirmed, and ``conductor stop`` would refuse to force-terminate
        exactly when it is most needed. It also must not depend on ``run_id``,
        which legitimately differs from the launcher's id on resume.
        """
        import os

        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.get("/api/info")
            assert resp.status_code == 200
            assert resp.json()["pid"] == os.getpid()

    def test_pid_still_reported_alongside_workflow_fields(self) -> None:
        emitter, dashboard = _make_dashboard()
        import os

        with make_client(dashboard) as client:
            emitter.emit(_make_event("workflow_started", run_id="abcd1234", name="wf"))
            info = client.get("/api/info").json()

        assert info["pid"] == os.getpid()
        assert info["run_id"] == "abcd1234"
        assert info["workflow_name"] == "wf"


class TestGetApiState:
    """Tests for GET /api/state endpoint."""

    def test_empty_state_initially(self) -> None:
        """GET /api/state returns empty list before any events."""
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.get("/api/state")
            assert resp.status_code == 200
            assert resp.json() == []

    def test_accumulates_events(self) -> None:
        """GET /api/state returns all emitted events in order."""
        emitter, dashboard = _make_dashboard()

        # Emit several events via the emitter
        emitter.emit(_make_event("workflow_started", name="test-wf"))
        emitter.emit(_make_event("agent_started", agent_name="a1"))
        emitter.emit(_make_event("agent_completed", agent_name="a1", elapsed=1.5))

        with make_client(dashboard) as client:
            resp = client.get("/api/state")
            assert resp.status_code == 200
            events = resp.json()
            assert len(events) == 3
            assert events[0]["type"] == "workflow_started"
            assert events[0]["data"]["name"] == "test-wf"
            assert events[1]["type"] == "agent_started"
            assert events[2]["type"] == "agent_completed"
            assert events[2]["data"]["elapsed"] == 1.5

    def test_event_json_structure(self) -> None:
        """Each event has type, timestamp, and data fields."""
        emitter, dashboard = _make_dashboard()
        emitter.emit(_make_event("agent_started", agent_name="a1"))

        with make_client(dashboard) as client:
            resp = client.get("/api/state")
            event = resp.json()[0]
            assert "type" in event
            assert "timestamp" in event
            assert "data" in event
            assert isinstance(event["timestamp"], float)
            assert isinstance(event["data"], dict)


class TestGetIndex:
    """Tests for GET / endpoint."""

    def test_serves_html(self) -> None:
        """GET / returns HTML content."""
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.get("/")
            assert resp.status_code == 200
            assert "text/html" in resp.headers["content-type"]
            assert "Conductor" in resp.text

    def test_index_sent_with_no_cache(self) -> None:
        """GET / sets Cache-Control: no-cache so browsers always revalidate index.html.

        index.html points at version-hashed asset bundles; if a browser keeps
        serving a stale index.html after an upgrade, the dashboard is pinned to
        the previous build's bundle (the failure mode this guards against).
        """
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.get("/")
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") == "no-cache"

    def test_favicon_not_sent_with_no_cache(self) -> None:
        """GET /favicon.svg must not inherit index.html's no-cache header.

        Guards against the fix accidentally widening to a blanket
        Cache-Control policy that would also defeat asset caching.
        """
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            resp = client.get("/favicon.svg")
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") != "no-cache"

    def test_hashed_assets_not_sent_with_no_cache(self) -> None:
        """GET /assets/<hashed-file> must not inherit index.html's no-cache header.

        Hashed bundles are safe to cache long-term (a content change always
        produces a new filename); this pins that they stay unaffected by the
        no-cache header added to the index route.
        """
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            index_html = (_STATIC_DIR / "index.html").read_text()
            asset_path = re.findall(r'/assets/[^"\']+', index_html)[0]
            resp = client.get(asset_path)
            assert resp.status_code == 200
            assert resp.headers.get("cache-control") != "no-cache"


class TestWebSocket:
    """Tests for WS /ws endpoint."""

    def test_connect_and_receive_event(self) -> None:
        """WebSocket client receives broadcast events."""
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            # Emit event while connected — _on_event runs synchronously
            # and enqueues to the asyncio.Queue; the broadcaster task
            # (started via lifespan) reads and sends to WebSocket.
            emitter.emit(_make_event("agent_started", agent_name="a1"))

            data = ws.receive_json()
            assert data["type"] == "agent_started"
            assert data["data"]["agent_name"] == "a1"
            assert "timestamp" in data

    def test_multiple_events_in_order(self) -> None:
        """Multiple events arrive in emission order."""
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            emitter.emit(_make_event("agent_started", agent_name="a1"))
            emitter.emit(_make_event("agent_completed", agent_name="a1"))

            msg1 = ws.receive_json()
            msg2 = ws.receive_json()
            assert msg1["type"] == "agent_started"
            assert msg2["type"] == "agent_completed"


class TestLateJoiner:
    """Tests for late-joiner support via /api/state."""

    def test_late_joiner_gets_full_history(self) -> None:
        """A client connecting after events were emitted sees all prior events."""
        emitter, dashboard = _make_dashboard()

        # Emit events before any client connects
        emitter.emit(_make_event("workflow_started", name="test-wf"))
        emitter.emit(_make_event("agent_started", agent_name="a1"))
        emitter.emit(_make_event("agent_completed", agent_name="a1", elapsed=2.0))

        # Late joiner fetches state
        with make_client(dashboard) as client:
            resp = client.get("/api/state")
            events = resp.json()
            assert len(events) == 3
            assert events[0]["type"] == "workflow_started"
            assert events[1]["type"] == "agent_started"
            assert events[2]["type"] == "agent_completed"


class TestAutoShutdown:
    """Tests for --web-bg auto-shutdown logic."""

    def test_workflow_completed_sets_flag(self, caplog: pytest.LogCaptureFixture) -> None:
        """Emitting workflow_completed sets the internal flag.

        Also asserts the grace timer stays unarmed *without* an exception
        being swallowed by ``WorkflowEventEmitter.emit()``'s subscriber
        catch-all: this synchronous ``emit()`` runs with no running event
        loop, exercising the loop-safety guard in ``_maybe_start_grace_timer``
        (issue #318). A bare ``_grace_task is None`` assertion alone can't
        tell a guarded no-op apart from an unguarded ``RuntimeError`` from
        ``asyncio.create_task()`` getting silently caught and logged by
        ``emit()`` — so this also asserts nothing was logged there.
        """
        emitter, dashboard = _make_dashboard(bg=True)
        assert dashboard._workflow_completed is False
        with caplog.at_level(logging.ERROR, logger="conductor.events"):
            emitter.emit(_make_event("workflow_completed", elapsed=5.0))
        assert dashboard._workflow_completed is True
        assert dashboard._grace_task is None
        assert "Event subscriber raised an exception" not in caplog.text

    def test_workflow_failed_sets_flag(self, caplog: pytest.LogCaptureFixture) -> None:
        """Emitting workflow_failed sets the internal flag.

        Also asserts the grace timer stays unarmed with no swallowed exception
        (see ``test_workflow_completed_sets_flag`` for why this matters).
        """
        emitter, dashboard = _make_dashboard(bg=True)
        with caplog.at_level(logging.ERROR, logger="conductor.events"):
            emitter.emit(_make_event("workflow_failed", error_type="Error", message="boom"))
        assert dashboard._workflow_completed is True
        assert dashboard._grace_task is None
        assert "Event subscriber raised an exception" not in caplog.text

    @pytest.mark.asyncio
    async def test_wait_for_clients_disconnect_resolves(self) -> None:
        """wait_for_clients_disconnect resolves after grace period."""
        emitter, dashboard = _make_dashboard(bg=True)

        # Mark workflow completed
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))

        # Trigger grace timer (no connections, workflow done, bg mode)
        dashboard._maybe_start_grace_timer()
        assert dashboard._grace_task is not None

        # Override grace period to be very short for testing
        dashboard._grace_task.cancel()
        dashboard._grace_task = asyncio.create_task(_short_grace(dashboard._bg_event, 0.05))

        # Should resolve within the short grace period
        await asyncio.wait_for(dashboard.wait_for_clients_disconnect(), timeout=1.0)
        assert dashboard._bg_event.is_set()

    @pytest.mark.asyncio
    async def test_grace_timer_cancelled_on_new_connection(self) -> None:
        """New WebSocket connection cancels the grace timer."""
        emitter, dashboard = _make_dashboard(bg=True)
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))

        # Start grace timer
        dashboard._maybe_start_grace_timer()
        assert dashboard._grace_task is not None
        grace_task = dashboard._grace_task

        # Simulate new connection by cancelling grace (as the WS endpoint does)
        dashboard._grace_task.cancel()
        dashboard._grace_task = None

        # Verify it was cancelled
        with pytest.raises(asyncio.CancelledError):
            await grace_task

    def test_no_grace_timer_without_bg(self) -> None:
        """Grace timer does not start when bg=False."""
        emitter, dashboard = _make_dashboard(bg=False)
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))
        dashboard._maybe_start_grace_timer()
        assert dashboard._grace_task is None

    def test_no_grace_timer_before_workflow_complete(self) -> None:
        """Grace timer does not start before workflow completes."""
        emitter, dashboard = _make_dashboard(bg=True)
        dashboard._maybe_start_grace_timer()
        assert dashboard._grace_task is None

    @pytest.mark.asyncio
    async def test_no_duplicate_grace_timer(self) -> None:
        """Calling _maybe_start_grace_timer twice doesn't create two tasks."""
        emitter, dashboard = _make_dashboard(bg=True)
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))
        dashboard._maybe_start_grace_timer()
        first = dashboard._grace_task
        dashboard._maybe_start_grace_timer()
        assert dashboard._grace_task is first
        # Clean up
        if first is not None:
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

    @pytest.mark.asyncio
    async def test_unwatched_run_arms_grace_timer_on_completion(self) -> None:
        """Root completion arms the grace timer even if no client ever connected.

        Regression for issue #318: previously the grace timer was armed only from
        WebSocket-disconnect paths, so an unwatched ``--web-bg`` run (nobody opens
        the dashboard) blocked forever in ``wait_for_clients_disconnect()`` after
        the workflow had already finished.
        """
        emitter, dashboard = _make_dashboard(bg=True)
        assert dashboard._grace_task is None
        assert not dashboard._connections

        # No client ever connects; the root workflow simply finishes.
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))

        assert dashboard._workflow_completed is True
        assert dashboard._grace_task is not None  # armed without any disconnect

        # Swap in a short grace so the post-run wait actually resolves.
        dashboard._grace_task.cancel()
        dashboard._grace_task = asyncio.create_task(_short_grace(dashboard._bg_event, 0.05))
        await asyncio.wait_for(dashboard.wait_for_clients_disconnect(), timeout=1.0)
        assert dashboard._bg_event.is_set()

    @pytest.mark.asyncio
    async def test_subworkflow_completion_does_not_arm_or_set_flag(self) -> None:
        """Nested sub-workflow terminal events must not arm the timer or set the flag.

        Regression for issue #318: the completion check is gated on the *root*
        event (sub-workflow events carry a non-empty ``subworkflow_path``) so a
        sub-workflow finishing mid-run cannot trigger a premature auto-shutdown.
        """
        emitter, dashboard = _make_dashboard(bg=True)

        # A nested sub-workflow finishes while the root run is still executing.
        emitter.emit(
            _make_event("workflow_completed", subworkflow_path=["parent", "child"], elapsed=1.0)
        )
        assert dashboard._workflow_completed is False
        assert dashboard._grace_task is None

        # The root terminal event still arms the timer.
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))
        assert dashboard._workflow_completed is True
        assert dashboard._grace_task is not None

        # Clean up the armed grace task.
        task = dashboard._grace_task
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    @pytest.mark.asyncio
    async def test_unwatched_run_arms_grace_timer_on_failure(self) -> None:
        """Root workflow_failed also arms the grace timer when unwatched.

        Regression for issue #318: the arming call in ``_on_event`` covers both
        terminal event types via one shared ``if``, but nothing previously
        verified ``workflow_failed`` specifically — a future change that split
        the conditional and only wired arming for ``workflow_completed`` would
        otherwise go undetected.
        """
        emitter, dashboard = _make_dashboard(bg=True)
        assert dashboard._grace_task is None

        emitter.emit(_make_event("workflow_failed", error_type="Error", message="boom"))

        assert dashboard._workflow_completed is True
        assert dashboard._grace_task is not None

        dashboard._grace_task.cancel()
        dashboard._grace_task = asyncio.create_task(_short_grace(dashboard._bg_event, 0.05))
        await asyncio.wait_for(dashboard.wait_for_clients_disconnect(), timeout=1.0)
        assert dashboard._bg_event.is_set()

    @pytest.mark.asyncio
    async def test_connected_client_keeps_grace_timer_unarmed_on_completion(self) -> None:
        """Root completion while a client is connected must not arm the timer.

        Regression guard for issue #318: ``_on_event`` now calls
        ``_maybe_start_grace_timer()`` unconditionally on the root terminal
        event, relying entirely on the pre-existing ``if self._connections:
        return`` guard to avoid cutting a *watched* run's post-run dashboard
        window short. Nothing previously combined a connected client with a
        completion event to prove that guard is actually exercised from this
        new call site. This must run with a live event loop (``async def``)
        so the connections check — not the loop-safety no-op — is what's
        actually under test.
        """
        emitter, dashboard = _make_dashboard(bg=True)
        dashboard._connections.add(MagicMock())

        emitter.emit(_make_event("workflow_completed", elapsed=1.0))

        assert dashboard._workflow_completed is True
        assert dashboard._grace_task is None


class TestBroadcastErrorIsolation:
    """Tests that broadcast errors don't crash the broadcaster."""

    def test_event_queued_despite_bad_connection(self) -> None:
        """An event is enqueued for broadcast even when a bad WebSocket is in connections."""
        emitter, dashboard = _make_dashboard()

        # Add a mock WebSocket that will raise on send
        bad_ws = MagicMock()
        bad_ws.send_json = AsyncMock(side_effect=RuntimeError("connection reset"))
        dashboard._connections.add(bad_ws)

        # Emit an event — the sync callback enqueues it
        emitter.emit(_make_event("agent_started", agent_name="a1"))

        # Verify that after _on_event, the event is in the queue
        assert not dashboard._queue.empty()

    def test_good_client_unaffected_by_bad_client(self) -> None:
        """Good WebSocket still receives events when another client fails."""
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            # Add a bad mock connection alongside the real one
            bad_ws = MagicMock()
            bad_ws.send_json = AsyncMock(side_effect=RuntimeError("fail"))
            dashboard._connections.add(bad_ws)

            # Emit an event
            emitter.emit(_make_event("agent_started", agent_name="a1"))

            # Good client should still receive the event
            data = ws.receive_json()
            assert data["type"] == "agent_started"


class TestServerLifecycle:
    """Tests for start/stop lifecycle."""

    @pytest.mark.asyncio
    async def test_start_and_stop(self) -> None:
        """Server starts, binds to a port, and stops cleanly."""
        emitter, dashboard = _make_dashboard()
        await dashboard.start()
        try:
            assert dashboard._actual_port is not None
            assert dashboard._actual_port > 0
            assert "127.0.0.1" in dashboard.url
            assert str(dashboard._actual_port) in dashboard.url
        finally:
            await dashboard.stop()

    @pytest.mark.asyncio
    async def test_url_property(self) -> None:
        """url property returns correct format."""
        emitter, dashboard = _make_dashboard()
        await dashboard.start()
        try:
            url = dashboard.url
            assert url.startswith("http://127.0.0.1:")
            port_str = url.split(":")[-1]
            assert port_str.isdigit()
        finally:
            await dashboard.stop()

    @pytest.mark.asyncio
    async def test_stop_unsubscribes_from_emitter(self) -> None:
        """After stop, emitter no longer calls dashboard callback."""
        emitter, dashboard = _make_dashboard()
        await dashboard.start()
        await dashboard.stop()

        # Emit after stop — should not accumulate
        initial_count = len(dashboard._event_history)
        emitter.emit(_make_event("agent_started", agent_name="a1"))
        assert len(dashboard._event_history) == initial_count

    def test_url_before_start(self) -> None:
        """url property returns port 0 before start()."""
        emitter, dashboard = _make_dashboard()
        assert dashboard.url == "http://127.0.0.1:0"

    def test_app_property(self) -> None:
        """app property returns the FastAPI instance."""
        emitter, dashboard = _make_dashboard()
        assert dashboard.app is not None
        assert dashboard.app.title == "Conductor Dashboard"


class TestEventCallback:
    """Tests for the _on_event callback behavior."""

    def test_event_serialized_to_dict(self) -> None:
        """Events are stored as dicts, not WorkflowEvent objects."""
        emitter, dashboard = _make_dashboard()
        emitter.emit(_make_event("agent_started", agent_name="a1"))

        assert len(dashboard._event_history) == 1
        stored = dashboard._event_history[0]
        assert isinstance(stored, dict)
        assert stored["type"] == "agent_started"

    def test_event_enqueued_for_broadcast(self) -> None:
        """Each event is put into the broadcast queue."""
        emitter, dashboard = _make_dashboard()
        emitter.emit(_make_event("agent_started", agent_name="a1"))
        emitter.emit(_make_event("agent_completed", agent_name="a1"))

        assert dashboard._queue.qsize() == 2

    def test_workflow_completed_not_set_for_other_events(self) -> None:
        """Non-terminal events don't set _workflow_completed."""
        emitter, dashboard = _make_dashboard()
        emitter.emit(_make_event("agent_started", agent_name="a1"))
        emitter.emit(_make_event("agent_completed", agent_name="a1"))
        assert dashboard._workflow_completed is False


class TestWaitForClientsDisconnectGuard:
    """Tests for wait_for_clients_disconnect() guard clause."""

    @pytest.mark.asyncio
    async def test_raises_when_bg_false(self) -> None:
        """wait_for_clients_disconnect() raises RuntimeError when bg=False."""
        emitter, dashboard = _make_dashboard(bg=False)
        with pytest.raises(RuntimeError, match="requires bg=True"):
            await dashboard.wait_for_clients_disconnect()


class TestApiStop:
    """Tests for POST /api/stop endpoint."""

    def test_stop_queues_when_interrupt_event_not_bound(self) -> None:
        """POST /api/stop queues the stop (no hard cancel) before the engine
        binds the interrupt event."""
        emitter, dashboard = _make_dashboard(bg=True)
        assert not dashboard.stop_requested
        assert not dashboard._pending_stop

        with make_client(dashboard) as client:
            resp = client.post("/api/stop")
            assert resp.status_code == 200
            assert resp.json() == {"status": "stopping", "queued": True}

        # Queued, not hard-stopped: the progress-losing hard cancel path
        # (_stop_event / _bg_event) must NOT be triggered (issue #245).
        assert dashboard._pending_stop
        assert not dashboard.stop_requested
        assert not dashboard._bg_event.is_set()

    def test_stop_sets_interrupt_event_when_available(self) -> None:
        """POST /api/stop sets interrupt_event when one is configured."""
        emitter, dashboard = _make_dashboard()
        interrupt = asyncio.Event()
        dashboard.set_interrupt_event(interrupt)

        with make_client(dashboard) as client:
            resp = client.post("/api/stop")
            assert resp.status_code == 200
            assert resp.json() == {"status": "stopping"}

        assert interrupt.is_set()
        assert not dashboard.stop_requested  # should NOT set hard stop

    def test_queued_stop_honored_when_interrupt_event_bound(self) -> None:
        """A Stop queued during startup is honored the moment the engine binds
        the interrupt event, taking the graceful interrupt path."""
        emitter, dashboard = _make_dashboard(bg=True)

        with make_client(dashboard) as client:
            client.post("/api/stop")  # arrives before set_interrupt_event

        assert dashboard._pending_stop

        interrupt = asyncio.Event()
        dashboard.set_interrupt_event(interrupt)

        # Draining the queued stop sets the interrupt event (graceful path),
        # not the hard-stop event, and clears the latch.
        assert interrupt.is_set()
        assert not dashboard._pending_stop
        assert not dashboard.stop_requested
        assert not dashboard._bg_event.is_set()

    @pytest.mark.asyncio
    async def test_wait_for_stop_resolves(self) -> None:
        """wait_for_stop() resolves when stop event is set."""
        emitter, dashboard = _make_dashboard()

        async def set_stop() -> None:
            await asyncio.sleep(0.05)
            dashboard._stop_event.set()

        asyncio.create_task(set_stop())
        # Should resolve quickly, not hang
        await asyncio.wait_for(dashboard.wait_for_stop(), timeout=2.0)

    @pytest.mark.asyncio
    async def test_stop_unblocks_wait_for_clients_disconnect(self) -> None:
        """POST /api/stop unblocks wait_for_clients_disconnect()."""
        emitter, dashboard = _make_dashboard(bg=True)

        async def trigger_stop() -> None:
            await asyncio.sleep(0.05)
            dashboard._stop_event.set()
            dashboard._bg_event.set()

        asyncio.create_task(trigger_stop())
        # Should resolve because _bg_event is set
        await asyncio.wait_for(dashboard.wait_for_clients_disconnect(), timeout=2.0)


class TestApiResume:
    """Tests for POST /api/resume endpoint."""

    def test_resume_sets_resume_event(self) -> None:
        """POST /api/resume sets the internal resume event."""
        emitter, dashboard = _make_dashboard()
        assert not dashboard.resume_event.is_set()

        with make_client(dashboard) as client:
            resp = client.post("/api/resume")
            assert resp.status_code == 200
            assert resp.json() == {"status": "resuming"}

        assert dashboard.resume_event.is_set()


class TestApiKill:
    """Tests for POST /api/kill endpoint."""

    def test_kill_sets_stop_and_kill_events(self) -> None:
        """POST /api/kill sets the internal stop, kill, and bg events."""
        emitter, dashboard = _make_dashboard(bg=True)
        assert not dashboard.stop_requested
        assert not dashboard.kill_event.is_set()
        assert not dashboard._bg_event.is_set()

        with make_client(dashboard) as client:
            resp = client.post("/api/kill")
            assert resp.status_code == 200
            assert resp.json() == {"status": "killing"}

        assert dashboard.stop_requested
        assert dashboard.kill_event.is_set()
        assert dashboard._bg_event.is_set()


class TestServerStartupFailure:
    """Tests for server startup failure handling."""

    @pytest.mark.asyncio
    async def test_start_raises_on_server_failure(self) -> None:
        """start() raises RuntimeError if the server task fails before starting."""
        from unittest.mock import patch

        emitter, dashboard = _make_dashboard()

        async def _fail_serve(self: object) -> None:
            raise OSError("Address already in use")

        import uvicorn

        with (
            patch.object(uvicorn.Server, "serve", _fail_serve),
            pytest.raises(RuntimeError, match="Server failed to start"),
        ):
            await dashboard.start()

    @pytest.mark.asyncio
    async def test_start_raises_on_cancelled_task(self) -> None:
        """start() raises RuntimeError if the serve task is cancelled."""
        from unittest.mock import patch

        emitter, dashboard = _make_dashboard()

        async def _cancel_serve(self: object) -> None:
            raise asyncio.CancelledError()

        import uvicorn

        with (
            patch.object(uvicorn.Server, "serve", _cancel_serve),
            pytest.raises(RuntimeError, match="Server task was cancelled"),
        ):
            await dashboard.start()


def _make_exc_with_asyncio_traceback() -> AssertionError:
    """Construct an AssertionError that carries a real (non-empty) traceback.

    Combined with patching ``traceback.extract_tb`` in the relevant test, this
    simulates the proactor accept-loop race where the AssertionError surfaces
    from inside asyncio internals.
    """
    try:
        raise AssertionError("simulated proactor race")
    except AssertionError as e:
        return e


class TestProactorShutdownRace:
    """Tests for the proactor accept-loop race guard (Python 3.14+ Windows).

    The proactor event loop can raise AssertionError when a new connection
    is accepted after Server.close() sets _sockets = None during shutdown.
    The dashboard guards against this with both a custom exception handler
    and a guarded serve wrapper.
    """

    def test_is_proactor_shutdown_race_true_during_shutdown(self) -> None:
        """Returns True for AssertionError raised from asyncio internals during shutdown."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = True

        exc = _make_exc_with_asyncio_traceback()
        context = {"exception": exc}
        # Simulate the deepest traceback frame originating in asyncio internals.
        fake_frame = traceback.FrameSummary(
            filename="/usr/lib/python3.14/asyncio/base_events.py",
            lineno=1,
            name="_attach",
        )
        with patch("traceback.extract_tb", return_value=[fake_frame]):
            assert dashboard._is_proactor_shutdown_race(context) is True

    def test_is_proactor_shutdown_race_false_for_non_asyncio_traceback(self) -> None:
        """Returns False when the traceback is NOT from asyncio (issue #145 I3)."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = True

        # An AssertionError raised by user/workflow code during shutdown
        # has no asyncio frame and must NOT be silently swallowed.
        try:
            raise AssertionError("user-code assertion")
        except AssertionError as e:
            exc = e
        context = {"exception": exc}
        assert dashboard._is_proactor_shutdown_race(context) is False

    def test_is_proactor_shutdown_race_false_without_traceback(self) -> None:
        """Returns False when traceback is absent (issue #145 I3)."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = True

        # An AssertionError without a traceback cannot be classified as the
        # known race; the gate must fail closed.
        context = {"exception": AssertionError()}
        assert dashboard._is_proactor_shutdown_race(context) is False

    def test_is_proactor_shutdown_race_false_when_not_shutting_down(self) -> None:
        """_is_proactor_shutdown_race returns False when server is running."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = False

        context = {"exception": AssertionError()}
        assert dashboard._is_proactor_shutdown_race(context) is False

    def test_is_proactor_shutdown_race_false_for_non_assertion(self) -> None:
        """_is_proactor_shutdown_race returns False for non-AssertionError."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = True

        context = {"exception": RuntimeError("something else")}
        assert dashboard._is_proactor_shutdown_race(context) is False

    def test_is_proactor_shutdown_race_false_without_server(self) -> None:
        """_is_proactor_shutdown_race returns False when no server exists."""
        _, dashboard = _make_dashboard()
        dashboard._server = None

        context = {"exception": AssertionError()}
        assert dashboard._is_proactor_shutdown_race(context) is False

    def test_loop_exception_handler_suppresses_race(self) -> None:
        """Custom exception handler suppresses the proactor race silently."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = True

        loop = MagicMock()
        exc = _make_exc_with_asyncio_traceback()
        context = {"exception": exc, "message": "test"}

        fake_frame = traceback.FrameSummary(
            filename="/usr/lib/python3.14/asyncio/base_events.py",
            lineno=1,
            name="_attach",
        )
        with patch("traceback.extract_tb", return_value=[fake_frame]):
            dashboard._loop_exception_handler(loop, context)
        loop.default_exception_handler.assert_not_called()

    def test_loop_exception_handler_delegates_other_errors(self) -> None:
        """Custom exception handler delegates non-race errors to the default."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = False
        dashboard._original_exception_handler = None

        loop = MagicMock()
        context = {"exception": RuntimeError("real error"), "message": "boom"}

        dashboard._loop_exception_handler(loop, context)
        loop.default_exception_handler.assert_called_once_with(context)

    def test_loop_exception_handler_delegates_to_original(self) -> None:
        """Custom exception handler delegates to original handler if set."""
        _, dashboard = _make_dashboard()
        dashboard._server = MagicMock()
        dashboard._server.should_exit = False
        original = MagicMock()
        dashboard._original_exception_handler = original

        loop = MagicMock()
        context = {"exception": ValueError("other"), "message": "test"}

        dashboard._loop_exception_handler(loop, context)
        original.assert_called_once_with(loop, context)
        loop.default_exception_handler.assert_not_called()

    @pytest.mark.asyncio
    async def test_guarded_serve_suppresses_assertion_during_shutdown(self) -> None:
        """_guarded_serve swallows AssertionError when the asyncio-frame gate passes."""
        import traceback as tb_mod
        from unittest.mock import patch

        _, dashboard = _make_dashboard()

        async def _assert_serve(self: object) -> None:
            raise AssertionError("self._sockets is not None")

        import uvicorn

        fake_frame = tb_mod.FrameSummary(
            filename="/usr/lib/python3.14/asyncio/base_events.py",
            lineno=1,
            name="_attach",
        )
        with (
            patch.object(uvicorn.Server, "serve", _assert_serve),
            patch("traceback.extract_tb", return_value=[fake_frame]),
        ):
            dashboard._server = uvicorn.Server(
                uvicorn.Config(app=dashboard._app, host="127.0.0.1", port=0)
            )
            dashboard._server.should_exit = True
            # Should not raise — asyncio frame gate passes
            await dashboard._guarded_serve()

    @pytest.mark.asyncio
    async def test_guarded_serve_reraises_assertion_when_running(self) -> None:
        """_guarded_serve re-raises AssertionError when server is NOT shutting down."""
        from unittest.mock import patch

        _, dashboard = _make_dashboard()

        async def _assert_serve(self: object) -> None:
            raise AssertionError("unexpected assertion")

        import uvicorn

        with patch.object(uvicorn.Server, "serve", _assert_serve):
            dashboard._server = uvicorn.Server(
                uvicorn.Config(app=dashboard._app, host="127.0.0.1", port=0)
            )
            dashboard._server.should_exit = False
            with pytest.raises(AssertionError, match="unexpected assertion"):
                await dashboard._guarded_serve()

    @pytest.mark.asyncio
    async def test_guarded_serve_reraises_non_asyncio_assertion_during_shutdown(self) -> None:
        """_guarded_serve re-raises AssertionError from non-asyncio code even during shutdown."""
        import traceback as tb_mod
        from unittest.mock import patch

        _, dashboard = _make_dashboard()

        async def _assert_serve(self: object) -> None:
            raise AssertionError("workflow callback assertion")

        import uvicorn

        # Traceback from user code, not asyncio internals
        fake_frame = tb_mod.FrameSummary(
            filename="/app/src/conductor/engine/workflow.py",
            lineno=42,
            name="execute",
        )
        with (
            patch.object(uvicorn.Server, "serve", _assert_serve),
            patch("traceback.extract_tb", return_value=[fake_frame]),
        ):
            dashboard._server = uvicorn.Server(
                uvicorn.Config(app=dashboard._app, host="127.0.0.1", port=0)
            )
            dashboard._server.should_exit = True
            with pytest.raises(AssertionError, match="workflow callback assertion"):
                await dashboard._guarded_serve()


class TestWaitForGateResponse:
    """Tests for WebDashboard.wait_for_gate_response and response arbitration."""

    async def test_missing_waiter_id_is_generated_for_both_resolver_and_registration(self) -> None:
        _, dashboard = _make_dashboard()
        task = asyncio.create_task(dashboard.wait_for_gate_response("review"))
        await asyncio.sleep(0)
        try:
            gate = dashboard.gate_status_payload()["gates"][0]
            assert isinstance(gate["prompt_id"], str) and gate["prompt_id"]
            assert (
                dashboard.submit_gate_response(
                    {"agent_name": "review", "selected_value": "stale", "prompt_id": "old"}
                ).status
                == 409
            )
            assert dashboard.submit_gate_response(
                {
                    "agent_name": "review",
                    "selected_value": "approve",
                    "prompt_id": gate["prompt_id"],
                }
            ).accepted
            assert (await asyncio.wait_for(task, timeout=2))["selected_value"] == "approve"
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    @pytest.mark.asyncio
    async def test_returns_matching_response(self) -> None:
        """Returns the message whose agent_name matches the awaited agent."""
        _, dashboard = _make_dashboard()
        task = asyncio.create_task(dashboard.wait_for_gate_response("plan_approval"))
        await asyncio.sleep(0)

        outcome = dashboard.submit_gate_response(
            {"agent_name": "plan_approval", "selected_value": "approved"}
        )
        msg = await asyncio.wait_for(task, timeout=2.0)

        assert outcome.accepted
        assert msg["selected_value"] == "approved"

    @pytest.mark.asyncio
    async def test_refuses_responses_for_another_gate(self) -> None:
        """A response addressed to a different gate is refused, never queued.

        Refused at ingress (409) rather than acknowledged and later dropped, so
        a stale click can neither linger nor resolve a later gate.
        """
        _, dashboard = _make_dashboard()
        task = asyncio.create_task(dashboard.wait_for_gate_response("current_gate"))
        await asyncio.sleep(0)

        stale = dashboard.submit_gate_response({"agent_name": "old_gate", "selected_value": "x"})
        fresh = dashboard.submit_gate_response(
            {"agent_name": "current_gate", "selected_value": "rejected"}
        )
        msg = await asyncio.wait_for(task, timeout=2.0)

        assert (stale.accepted, stale.status) == (False, 409)
        assert fresh.accepted
        assert msg["agent_name"] == "current_gate"
        assert msg["selected_value"] == "rejected"

    @pytest.mark.asyncio
    async def test_duplicate_response_is_refused(self) -> None:
        """Only the first of two concurrent submissions wins; the second gets 409."""
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review")

        first = dashboard.submit_gate_response({"agent_name": "review", "selected_value": "a"})
        second = dashboard.submit_gate_response({"agent_name": "review", "selected_value": "b"})

        assert first.accepted
        assert (second.accepted, second.status) == (False, 409)
        assert [m["selected_value"] for m in gate.messages] == ["a"]

    @pytest.mark.parametrize("answer_first", ["oldest", "newest"])
    def test_two_open_gates_can_be_answered_in_either_order(self, answer_first: str) -> None:
        _, dashboard = _make_dashboard()
        old = park_gate(dashboard, "review-old", "review:old")
        new = park_gate(dashboard, "review-new", "review:new")
        gates = {"oldest": old, "newest": new}
        other = new if answer_first == "oldest" else old

        first = gates[answer_first]
        outcome = dashboard.submit_gate_response(
            {
                "agent_name": first.registration.agent_name,
                "selected_value": answer_first,
                "prompt_id": first.registration.prompt_id,
            }
        )
        assert outcome.accepted
        dashboard.unregister_gate(first.registration)
        assert dashboard.gate_status_payload()["prompt_id"] == other.registration.prompt_id

        second = dashboard.submit_gate_response(
            {
                "agent_name": other.registration.agent_name,
                "selected_value": "other",
                "prompt_id": other.registration.prompt_id,
            }
        )
        assert second.accepted
        dashboard.unregister_gate(other.registration)
        assert dashboard.gate_status_payload()["waiting"] is False
        assert old.messages[0]["selected_value"] == (
            "oldest" if answer_first == "oldest" else "other"
        )
        assert new.messages[0]["selected_value"] == (
            "newest" if answer_first == "newest" else "other"
        )

    def test_same_agent_requires_prompt_id_when_both_are_untimed(self) -> None:
        _, dashboard = _make_dashboard()
        old = park_gate(dashboard, "review", "review:old")
        new = park_gate(dashboard, "review", "review:new")

        outcome = dashboard.submit_gate_response(
            {"agent_name": "review", "selected_value": "approve"}
        )

        assert (outcome.accepted, outcome.status) == (False, 409)
        assert "supply prompt_id" in (outcome.error or "")
        assert old.messages == []
        assert new.messages == []
        assert len(dashboard.gate_status_payload()["gates"]) == 2

    def test_stale_prompt_id_refuses_without_claiming_any_gate(self) -> None:
        _, dashboard = _make_dashboard()
        old = park_gate(dashboard, "review", "review:old")
        new = park_gate(dashboard, "review", "review:new")

        outcome = dashboard.submit_gate_response(
            {
                "agent_name": "review",
                "selected_value": "approve",
                "prompt_id": "review:stale",
            }
        )

        assert (outcome.accepted, outcome.status) == (False, 409)
        assert old.messages == []
        assert new.messages == []

    def test_valid_token_for_wrong_open_agent_claims_neither(self) -> None:
        _, dashboard = _make_dashboard()
        first = park_gate(dashboard, "A", "A:1")
        second = park_gate(dashboard, "B", "B:1")

        outcome = dashboard.submit_gate_response(
            {"agent_name": "B", "selected_value": "approve", "prompt_id": "A:1"}
        )

        assert (outcome.accepted, outcome.status) == (False, 409)
        assert first.messages == second.messages == []
        assert len(dashboard.gate_status_payload()["gates"]) == 2

    def test_timed_gate_beside_differently_named_untimed_gate(self) -> None:
        _, dashboard = _make_dashboard()
        timed = park_gate(dashboard, "timed", "timed:1", deadline=time.time() + 60)
        untimed = park_gate(dashboard, "untimed", "untimed:1")

        missing = dashboard.submit_gate_response(
            {"agent_name": "timed", "selected_value": "approve"}
        )
        assert (missing.accepted, missing.status) == (False, 409)
        assert "prompt_id" in (missing.error or "")
        assert timed.messages == untimed.messages == []
        assert dashboard.submit_gate_response(
            {"agent_name": "untimed", "selected_value": "approve"}
        ).accepted
        assert untimed.messages[0]["selected_value"] == "approve"
        assert timed.messages == []

    def test_old_waiter_cleanup_keeps_newer_registration(self) -> None:
        """Unregistering one prompt leaves every other open prompt intact."""
        _, dashboard = _make_dashboard()
        old = park_gate(dashboard, "ask", "ask:a:1")
        new = park_gate(dashboard, "ask", "ask:a:2")

        dashboard.unregister_gate(old.registration)

        assert dashboard.gate_status_payload()["prompt_id"] == "ask:a:2"
        assert [gate["prompt_id"] for gate in dashboard.gate_status_payload()["gates"]] == [
            "ask:a:2"
        ]
        dashboard.unregister_gate(new.registration)
        assert dashboard.gate_status_payload()["waiting"] is False

    def test_unidentified_response_refuses_timed_and_untimed_same_agent(self) -> None:
        import time

        _, dashboard = _make_dashboard()
        timed = park_gate(dashboard, "review", "review:timed", deadline=time.time() + 60)
        untimed = park_gate(dashboard, "review", "review:untimed")

        outcome = dashboard.submit_gate_response(
            {"agent_name": "review", "selected_value": "approve"}
        )

        assert (outcome.accepted, outcome.status) == (False, 409)
        assert "supply prompt_id" in (outcome.error or "")
        assert timed.messages == []
        assert untimed.messages == []
        assert len(dashboard.gate_status_payload()["gates"]) == 2

    def test_unidentified_response_accepts_unique_untimed_name(self) -> None:
        _, dashboard = _make_dashboard()
        selected = park_gate(dashboard, "review", "review:1")
        other = park_gate(dashboard, "other", "other:1")

        outcome = dashboard.submit_gate_response(
            {"agent_name": "review", "selected_value": "approve"}
        )

        assert outcome.accepted
        assert [message["selected_value"] for message in selected.messages] == ["approve"]
        assert other.messages == []

    def test_one_tokenless_registration_accepts_supplied_prompt_id(self) -> None:
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review")

        outcome = dashboard.submit_gate_response(
            {
                "agent_name": "review",
                "selected_value": "approve",
                "prompt_id": "legacy-client-token",
            }
        )

        assert outcome.accepted
        assert [message["selected_value"] for message in gate.messages] == ["approve"]


class TestGatePromptIdStaleness:
    """prompt_id staleness filtering for questions nodes (issue #376).

    A questions node presents every question under the SAME agent name, so
    the name alone cannot tell one prompt from the next.
    """

    @pytest.mark.asyncio
    async def test_refuses_a_response_for_an_earlier_prompt(self) -> None:
        """A click on Q3 landing after Q4 opened must not resolve Q4."""
        _, dashboard = _make_dashboard()
        task = asyncio.create_task(dashboard.wait_for_gate_response("ask", "ask:run:3"))
        await asyncio.sleep(0)

        stale = dashboard.submit_gate_response(
            {"agent_name": "ask", "selected_value": "stale", "prompt_id": "ask:run:2"}
        )
        dashboard.submit_gate_response(
            {"agent_name": "ask", "selected_value": "fresh", "prompt_id": "ask:run:3"}
        )
        msg = await asyncio.wait_for(task, timeout=2.0)

        assert (stale.accepted, stale.status) == (False, 409)
        assert msg["selected_value"] == "fresh"

    @pytest.mark.asyncio
    async def test_accepts_a_response_carrying_no_token(self) -> None:
        """An untimed prompt still accepts a token-less (legacy) response."""
        _, dashboard = _make_dashboard()
        task = asyncio.create_task(dashboard.wait_for_gate_response("ask", "ask:run:3"))
        await asyncio.sleep(0)

        dashboard.submit_gate_response({"agent_name": "ask", "selected_value": "from_cli"})
        msg = await asyncio.wait_for(task, timeout=2.0)

        assert msg["selected_value"] == "from_cli"

    @pytest.mark.asyncio
    async def test_waiting_prompt_is_cleared_after_resolution(self) -> None:
        """A resolved prompt must not leave its token latched."""
        _, dashboard = _make_dashboard()
        task = asyncio.create_task(dashboard.wait_for_gate_response("ask", "ask:run:1"))
        await asyncio.sleep(0)
        dashboard.submit_gate_response(
            {"agent_name": "ask", "selected_value": "x", "prompt_id": "ask:run:1"}
        )
        await asyncio.wait_for(task, timeout=2.0)

        status = dashboard.gate_status_payload()
        assert status["prompt_id"] is None
        assert status["agent_name"] is None

    def test_validate_rejects_a_mismatched_prompt_id(self) -> None:
        """The HTTP path refuses a response aimed at a superseded prompt."""
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "ask", "ask:run:3")

        error = dashboard._validate_gate_target("ask", "ask:run:2")

        assert error is not None
        assert "ask:run:2" in error

    def test_validate_accepts_a_matching_prompt_id(self) -> None:
        """The matching token passes."""
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "ask", "ask:run:3")

        assert dashboard._validate_gate_target("ask", "ask:run:3") is None

    def test_validate_accepts_a_missing_prompt_id(self) -> None:
        """A token-less response stays valid for an untimed prompt."""
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "ask", "ask:run:3")

        assert dashboard._validate_gate_target("ask", None) is None

    def test_validate_requires_the_token_for_a_timed_prompt(self) -> None:
        """A timed prompt cannot be answered without naming its presentation."""
        _, dashboard = _make_dashboard()
        park_gate(dashboard, "ask", "ask:run:3", deadline=time.time() + 60)

        error = dashboard._validate_gate_target("ask", None)

        assert error is not None
        assert "prompt_id" in error


class TestWebSocketGateArbitration:
    """WebSocket responses use the same validation and claim as HTTP."""

    def _wait_for(self, predicate, timeout: float = 2.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and not predicate():
            time.sleep(0.01)

    def test_ws_response_is_claimed(self) -> None:
        _, dashboard = _make_dashboard()
        gate = park_gate(dashboard, "review", "review:1")
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            ws.send_json(
                {
                    "type": "gate_response",
                    "agent_name": "review",
                    "selected_value": "approve",
                    "prompt_id": "review:1",
                }
            )
            self._wait_for(lambda: bool(gate.messages))
        assert [m["selected_value"] for m in gate.messages] == ["approve"]

    def test_ws_prompt_id_selects_the_older_of_two_gates(self) -> None:
        _, dashboard = _make_dashboard()
        old = park_gate(dashboard, "review", "review:old")
        park_gate(dashboard, "review", "review:new")
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            ws.send_json(
                {
                    "type": "gate_response",
                    "agent_name": "review",
                    "selected_value": "approve-old",
                    "prompt_id": "review:old",
                }
            )
            self._wait_for(lambda: bool(old.messages))
        assert [m["selected_value"] for m in old.messages] == ["approve-old"]

    def test_ws_rejection_is_reported_to_the_client(self) -> None:
        """A late or duplicate WS answer gets a prompt-scoped rejection message."""
        _, dashboard = _make_dashboard()
        now = [1000.0]
        gate = park_gate(dashboard, "review", "review:1", deadline=1010.0, clock=lambda: now[0])
        now[0] = 1011.0  # past the deadline
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            ws.send_json(
                {
                    "type": "gate_response",
                    "agent_name": "review",
                    "selected_value": "approve",
                    "prompt_id": "review:1",
                }
            )
            rejection = None
            for _ in range(50):
                msg = ws.receive_json()
                if msg.get("type") == "gate_response_rejected":
                    rejection = msg
                    break
        assert rejection is not None
        assert rejection["data"]["prompt_id"] == "review:1"
        assert rejection["data"]["status"] == 409
        assert "timed out" in rejection["data"]["error"]
        assert gate.messages == []
        winner = gate.resolver.winner
        assert winner is not None and winner.channel == "timeout"


class TestWaitForIterationLimitResponse:
    """Tests for WebDashboard.wait_for_iteration_limit_response (issue #198)."""

    @pytest.mark.asyncio
    async def test_returns_matching_response(self) -> None:
        """Returns the response whose gate_id matches the awaited gate."""
        _, dashboard = _make_dashboard()
        await dashboard._iteration_limit_response_queue.put(
            {
                "gate_id": "gate-abc",
                "agent_name": "researcher",
                "additional_iterations": 5,
            }
        )

        msg = await asyncio.wait_for(
            dashboard.wait_for_iteration_limit_response("gate-abc"), timeout=1.0
        )

        assert msg["gate_id"] == "gate-abc"
        assert msg["additional_iterations"] == 5

    @pytest.mark.asyncio
    async def test_discards_stale_responses_by_gate_id(self) -> None:
        """Responses with a non-matching gate_id are dropped, not re-queued.

        The same target (agent or parallel group) can trigger ``iteration_limit_reached``
        more than once in a run. Without gate_id matching, a stale double-click
        from the previous gate could resolve the next one with the user's
        earlier choice. The gate_id guards against this.
        """
        _, dashboard = _make_dashboard()
        await dashboard._iteration_limit_response_queue.put(
            {
                "gate_id": "old-gate",
                "agent_name": "researcher",
                "additional_iterations": 0,
            }
        )
        await dashboard._iteration_limit_response_queue.put(
            {
                "gate_id": "current-gate",
                "agent_name": "researcher",
                "additional_iterations": 10,
            }
        )

        msg = await asyncio.wait_for(
            dashboard.wait_for_iteration_limit_response("current-gate"), timeout=1.0
        )

        assert msg["gate_id"] == "current-gate"
        assert msg["additional_iterations"] == 10
        # Stale message was consumed and dropped, not re-queued — otherwise
        # a busy loop would re-examine it on every subsequent gate.
        assert dashboard._iteration_limit_response_queue.empty()

    def test_websocket_routes_iteration_limit_response_to_queue(self) -> None:
        """``iteration_limit_response`` WS messages land in the dedicated queue.

        End-to-end check: a real WebSocket client sending the message
        type used by the dashboard reaches the queue ``_wait_for_web_iteration_limit``
        consumes, not the gate-response or dialog queues.
        """
        _, dashboard = _make_dashboard()
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            ws.send_json(
                {
                    "type": "iteration_limit_response",
                    "gate_id": "gate-xyz",
                    "agent_name": "loopy_agent",
                    "additional_iterations": 3,
                }
            )

            # Allow the server's WS receive loop to process the message
            # before we inspect the queue. A short poll keeps the test
            # fast while not racing the event loop.
            deadline = time.monotonic() + 2.0
            while time.monotonic() < deadline:
                if not dashboard._iteration_limit_response_queue.empty():
                    break
                time.sleep(0.01)

            assert not dashboard._iteration_limit_response_queue.empty()
            assert dashboard._dialog_response_queue.empty()
            msg = dashboard._iteration_limit_response_queue.get_nowait()
            assert msg["gate_id"] == "gate-xyz"
            assert msg["additional_iterations"] == 3


async def _short_grace(event: asyncio.Event, delay: float) -> None:
    """Helper for testing: short grace period."""
    await asyncio.sleep(delay)
    event.set()


class TestFileApi:
    """Tests for GET /api/files/{file_path} endpoint.

    Covers security checks (path traversal, extension filtering, size limits,
    absolute path rejection) and the happy-path for reading files.
    """

    @pytest.fixture
    def workflow_dir(self, tmp_path: Path) -> Path:
        """Create a temporary workflow directory with sample files."""
        (tmp_path / "plan.md").write_text("# My Plan\nSome content", encoding="utf-8")
        (tmp_path / "data.json").write_text('{"key": "value"}', encoding="utf-8")
        (tmp_path / "sub").mkdir()
        (tmp_path / "sub" / "nested.yaml").write_text("key: value", encoding="utf-8")
        (tmp_path / "secret.exe").write_bytes(b"\x00binary")
        (tmp_path / "image.png").write_bytes(b"\x89PNG")
        return tmp_path

    def _client(self, workflow_dir: Path) -> TestClient:
        _, dashboard = _make_dashboard(workflow_root=workflow_dir)
        return make_client(dashboard)

    def test_read_markdown_file(self, workflow_dir: Path) -> None:
        """Happy path: read a .md file."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/plan.md")
            assert resp.status_code == 200
            body = resp.json()
            assert body["path"] == "plan.md"
            assert "# My Plan" in body["content"]
            assert body["extension"] == ".md"
            assert body["size"] > 0

    def test_read_nested_file(self, workflow_dir: Path) -> None:
        """Read a file in a subdirectory."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/sub/nested.yaml")
            assert resp.status_code == 200
            assert resp.json()["path"] == "sub/nested.yaml"

    def test_read_json_file(self, workflow_dir: Path) -> None:
        """Read a JSON file."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/data.json")
            assert resp.status_code == 200
            assert '"key"' in resp.json()["content"]

    def test_file_not_found(self, workflow_dir: Path) -> None:
        """Non-existent file returns 404."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/nonexistent.md")
            assert resp.status_code == 404

    def test_path_traversal_dotdot(self, workflow_dir: Path) -> None:
        """Path traversal with .. is blocked (403 containment check)."""
        # Create a file outside workflow_dir to prove it can't be reached
        outside = workflow_dir.parent / "secret.txt"
        outside.write_text("top secret", encoding="utf-8")
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/../secret.txt")
            assert resp.status_code in (403, 404)

    def test_absolute_path_rejected(self, workflow_dir: Path) -> None:
        """Absolute path is rejected with 403."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files//etc/passwd")
            assert resp.status_code == 403

    def test_drive_path_rejected(self, workflow_dir: Path) -> None:
        """Windows drive-qualified path is rejected."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/C:/Windows/system32/cmd.exe")
            assert resp.status_code == 403

    def test_scheme_rejected(self, workflow_dir: Path) -> None:
        """URL scheme in path is rejected."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/file:///etc/passwd")
            assert resp.status_code == 403

    def test_disallowed_extension(self, workflow_dir: Path) -> None:
        """Binary/disallowed extension returns 403."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/secret.exe")
            assert resp.status_code == 403
            assert "not supported" in resp.json()["error"]

    def test_disallowed_image_extension(self, workflow_dir: Path) -> None:
        """Image extension is not in the allowlist."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/image.png")
            assert resp.status_code == 403

    def test_large_file_rejected(self, workflow_dir: Path) -> None:
        """File larger than 1MB is rejected with 413."""
        big = workflow_dir / "huge.txt"
        big.write_text("x" * (1024 * 1024 + 1), encoding="utf-8")
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/huge.txt")
            assert resp.status_code == 413
            assert "too large" in resp.json()["error"].lower()

    def test_no_workflow_root_returns_404(self) -> None:
        """When workflow_root is None, endpoint returns 404."""
        _, dashboard = _make_dashboard(workflow_root=None)
        with make_client(dashboard) as client:
            resp = client.get("/api/files/plan.md")
            assert resp.status_code == 404
            assert "No workflow root" in resp.json()["error"]

    def test_unc_path_rejected(self, workflow_dir: Path) -> None:
        """UNC path (\\\\server\\share) is rejected."""
        with self._client(workflow_dir) as client:
            resp = client.get("/api/files/\\\\server\\share\\file.txt")
            assert resp.status_code in (403, 404)


class TestReplayEventsFromJsonl:
    """Tests for WebDashboard.replay_events_from_jsonl (issue #167)."""

    def _write_jsonl(self, path: Path, events: list[dict]) -> None:
        import json

        with path.open("w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")

    def test_populates_event_history(self, tmp_path: Path) -> None:
        """Replayed events appear in /api/state."""
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [
                {"type": "agent_started", "timestamp": 1.0, "data": {"agent_name": "a"}},
                {"type": "agent_completed", "timestamp": 2.0, "data": {"agent_name": "a"}},
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 2
        with make_client(dashboard) as client:
            resp = client.get("/api/state")
            assert resp.status_code == 200
            body = resp.json()
            assert [ev["type"] for ev in body] == ["agent_started", "agent_completed"]

    def test_skips_root_lifecycle_events(self, tmp_path: Path) -> None:
        """Root workflow_started / workflow_completed / workflow_failed / checkpoint_saved
        are filtered to avoid double-incrementing frontend wfDepth or making the
        dashboard appear complete before resume executes.
        """
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [
                {"type": "workflow_started", "timestamp": 1.0, "data": {"name": "wf"}},
                {"type": "agent_started", "timestamp": 1.5, "data": {"agent_name": "a"}},
                {"type": "agent_completed", "timestamp": 2.5, "data": {"agent_name": "a"}},
                {"type": "checkpoint_saved", "timestamp": 2.7, "data": {"path": "/tmp/x"}},
                {"type": "workflow_failed", "timestamp": 2.8, "data": {"error": "boom"}},
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 2
        assert [ev["type"] for ev in dashboard._event_history] == [
            "agent_started",
            "agent_completed",
        ]

    def test_skips_paused_events_so_resume_does_not_look_stopped(self, tmp_path: Path) -> None:
        """A pause left unresolved in the original log must not replay.

        ``agent_paused`` latches the frontend's global ``isPaused`` flag,
        which swaps the header's Stop button for Resume/Kill. Its only
        counterparts (``agent_resumed``, root ``workflow_completed`` /
        ``workflow_failed``) are absent from a killed run's log or filtered
        here, so replaying it makes a healthy resumed run look stopped and
        leaves it with no way to be stopped.
        """
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [
                {"type": "agent_started", "timestamp": 1.0, "data": {"agent_name": "a"}},
                {
                    "type": "agent_paused",
                    "timestamp": 1.5,
                    "data": {"agent_name": "a", "partial_content": "{}"},
                },
                {"type": "workflow_failed", "timestamp": 2.0, "data": {"error": "stopped"}},
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 1
        assert [ev["type"] for ev in dashboard._event_history] == ["agent_started"]

    @pytest.mark.parametrize(
        "event_type",
        [
            "agent_paused",
            "agent_resumed",
            "iteration_limit_reached",
            "iteration_limit_resolved",
            "dialog_started",
            "dialog_completed",
            "guidance_received",
        ],
    )
    @pytest.mark.parametrize("sub_path", [None, ["sub"], ["sub", "deeper"]])
    def test_skips_interactive_events_at_every_depth(
        self, tmp_path: Path, event_type: str, sub_path: list[str] | None
    ) -> None:
        """Interaction events are dropped regardless of ``subworkflow_path``.

        The pause/gate/dialog control channel belongs to the root dashboard
        no matter which engine emitted the event, so — unlike the root
        lifecycle events — depth must never exempt them. Folding any of these
        into the depth-gated set reinstates the latch for subworkflow-emitted
        pauses, gates, and dialogs.
        """
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        data: dict[str, object] = {"agent_name": "a"}
        if sub_path is not None:
            data["subworkflow_path"] = sub_path
        self._write_jsonl(
            log,
            [
                {"type": event_type, "timestamp": 1.0, "data": data},
                {"type": "agent_completed", "timestamp": 2.0, "data": {"agent_name": "a"}},
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 1
        assert [ev["type"] for ev in dashboard._event_history] == ["agent_completed"]

    def test_skip_sets_are_disjoint(self) -> None:
        """The two skip sets have different depth semantics.

        Membership in both is ambiguous, and moving an interaction event into
        the depth-gated set silently exempts it at subworkflow depth.
        """
        assert WebDashboard._REPLAY_INTERACTIVE_SKIP_TYPES.isdisjoint(
            WebDashboard._REPLAY_ROOT_SKIP_TYPES
        )

    def test_compaction_events_are_not_skipped(self) -> None:
        """Compaction lifecycle events must replay unchanged.

        These events carry node-local diagnostic state and do not latch any
        global interaction flag, so they must not be in either skip set.
        """
        compaction_types = {
            "agent_compaction_config",
            "agent_compaction_start",
            "agent_compaction_complete",
        }
        for event_type in compaction_types:
            assert event_type not in WebDashboard._REPLAY_ROOT_SKIP_TYPES
            assert event_type not in WebDashboard._REPLAY_INTERACTIVE_SKIP_TYPES

    @pytest.mark.parametrize("event_type", ["gate_presented", "gate_resolved", "dialog_message"])
    def test_preserves_events_with_only_node_local_state(
        self, tmp_path: Path, event_type: str
    ) -> None:
        """Events that set only *node-local* state are deliberately replayed.

        ``gate_presented`` sets ``status: 'waiting'`` on its own node rather
        than a global store latch, so it cannot latch the resumed run — and
        dropping it would erase a genuine pending gate, its prompt, and its
        options from the resumed timeline. Widening the interactive skip set
        to cover these is a regression, not a tightening.
        """
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log, [{"type": event_type, "timestamp": 1.0, "data": {"agent_name": "a"}}]
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 1
        assert [ev["type"] for ev in dashboard._event_history] == [event_type]

    def test_preserves_dialog_message_when_dialog_started_is_skipped(self, tmp_path: Path) -> None:
        """Only the dialog's lifecycle bookends are skipped, not every dialog event.

        ``dialog_message`` carries no global latch, so the skip set stays as
        narrow as the bug requires. The replayed messages are inert rather
        than useful: with ``dialog_started`` filtered, nothing renders
        ``node.dialog_messages`` (both renderers gate on ``dialog_active`` /
        ``activeDialog``, which only ``dialog_started`` sets). This pins the
        filter's boundary, not a visible transcript.
        """
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [
                {
                    "type": "dialog_started",
                    "timestamp": 1.0,
                    "data": {"agent_name": "a", "dialog_id": "d1"},
                },
                {
                    "type": "dialog_message",
                    "timestamp": 1.1,
                    "data": {"agent_name": "a", "role": "agent", "content": "hi"},
                },
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 1
        assert [ev["type"] for ev in dashboard._event_history] == ["dialog_message"]

    def test_preserves_guidance_applied_when_guidance_received_is_skipped(
        self, tmp_path: Path
    ) -> None:
        """``guidance_received`` is skipped, but ``guidance_applied`` is kept.

        ``guidance_received`` is only the opening half of a pair whose closer
        is ``guidance_applied`` — a submission still pending when the
        original run died would otherwise replay as a phantom "pending" entry
        forever. ``guidance_applied`` is deliberately preserved:
        ``WorkflowContext.from_dict`` restores ``user_guidance``, so that
        guidance really is still in effect on the resumed run and must stay
        listed (issue #400).
        """
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [
                {
                    "type": "guidance_received",
                    "timestamp": 1.0,
                    "data": {"text": "Be concise", "pending": 1},
                },
                {
                    "type": "guidance_applied",
                    "timestamp": 1.1,
                    "data": {"text": "Be concise", "source": "dashboard", "agent_name": "a"},
                },
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 1
        assert [ev["type"] for ev in dashboard._event_history] == ["guidance_applied"]

    def test_preserves_subworkflow_lifecycle_events(self, tmp_path: Path) -> None:
        """Subworkflow-level workflow_started/completed (identified by a non-empty
        ``data.subworkflow_path``) must be preserved so frontend wfDepth stays
        balanced."""
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [
                {
                    "type": "workflow_started",
                    "timestamp": 1.0,
                    "data": {"name": "child", "subworkflow_path": ["sub"]},
                },
                {
                    "type": "workflow_completed",
                    "timestamp": 2.0,
                    "data": {"subworkflow_path": ["sub"]},
                },
            ],
        )

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 2
        assert [ev["type"] for ev in dashboard._event_history] == [
            "workflow_started",
            "workflow_completed",
        ]

    def test_does_not_enqueue_replayed_events(self, tmp_path: Path) -> None:
        """Replay must not enqueue on _queue — late-joiners get history via
        /api/state and the WebSocket replay loop instead."""
        emitter, dashboard = _make_dashboard()
        log = tmp_path / "test.events.jsonl"
        self._write_jsonl(
            log,
            [{"type": "agent_started", "timestamp": 1.0, "data": {"agent_name": "a"}}],
        )

        dashboard.replay_events_from_jsonl(log)

        assert dashboard._queue.empty()

    def test_missing_file_returns_zero(self, tmp_path: Path) -> None:
        """Missing log path returns 0 and does not raise."""
        emitter, dashboard = _make_dashboard()
        count = dashboard.replay_events_from_jsonl(tmp_path / "nope.jsonl")
        assert count == 0
        assert dashboard._event_history == []

    def test_corrupt_file_returns_zero(self, tmp_path: Path) -> None:
        """A file that is not valid JSON/JSONL returns 0 and does not raise."""
        emitter, dashboard = _make_dashboard()
        bad = tmp_path / "bad.jsonl"
        bad.write_text("not json at all {{{\n")
        count = dashboard.replay_events_from_jsonl(bad)
        assert count == 0
        assert dashboard._event_history == []

    def test_tolerates_partial_trailing_line(self, tmp_path: Path) -> None:
        """A truncated trailing line is skipped, prior valid lines are kept."""
        emitter, dashboard = _make_dashboard()
        bad = tmp_path / "partial.jsonl"
        bad.write_text(
            '{"type":"agent_started","timestamp":1.0,"data":{"agent_name":"a"}}\n'
            '{"type":"agent_compl'  # truncated
        )
        count = dashboard.replay_events_from_jsonl(bad)
        assert count == 1
        assert dashboard._event_history[0]["type"] == "agent_started"


class TestReplaySyntheticHandledFailure:
    """Synthetic replay of a handled ``on_failure`` source (issue #698)."""

    def _config(self):
        from conductor.config.schema import (
            AgentDef,
            OnFailureDef,
            RouteDef,
            RuntimeConfig,
            WorkflowConfig,
            WorkflowDef,
        )

        return WorkflowConfig(
            workflow=WorkflowDef(
                name="t", entry_point="a", runtime=RuntimeConfig(provider="copilot")
            ),
            agents=[
                AgentDef(
                    name="a",
                    prompt="x",
                    on_failure=OnFailureDef(to="fb"),
                    routes=[RouteDef(to="fb")],
                ),
                AgentDef(name="fb", prompt="y", routes=[RouteDef(to="a")]),
            ],
        )

    def test_error_only_source_replays_as_handled_failure(self) -> None:
        from conductor.engine.context import WorkflowContext

        _emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext(error_sources=frozenset({"a"}))
        ctx.store_failure("a", "provider_error", "HTTP 503")

        count = dashboard.replay_synthetic_from_context(ctx, self._config())

        types = [ev["type"] for ev in dashboard._event_history]
        assert types == ["agent_started", "agent_failed", "route_taken"]
        assert count == 3
        failed = dashboard._event_history[1]["data"]
        assert failed["agent_name"] == "a"
        assert failed["handled"] is True
        assert failed["error_kind"] == "provider_error"
        assert failed["message"] == "HTTP 503"
        assert failed["on_failure"] == "fb"
        assert dashboard._event_history[2]["data"]["on_failure"] is True
        # Never an empty successful completion, and never a workflow failure.
        assert "agent_completed" not in types
        assert "workflow_failed" not in types

    def test_repeated_visits_are_not_invented(self) -> None:
        from conductor.engine.context import WorkflowContext

        _emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext(error_sources=frozenset({"a"}))
        ctx.store("a", {"answer": "first"})
        ctx.store("fb", {"r": 1})
        ctx.store_failure("a", "timeout", "slow")

        dashboard.replay_synthetic_from_context(ctx, self._config())

        events = [(ev["type"], ev["data"].get("agent_name")) for ev in dashboard._event_history]
        # Only the latest outcome of "a" is known: one failed visit, no
        # fabricated success for its earlier visit.
        assert events == [
            ("agent_started", "fb"),
            ("agent_completed", "fb"),
            ("agent_started", "a"),
            ("agent_failed", "a"),
            ("route_taken", None),
        ]


class TestReplaySyntheticFromContext:
    """Tests for WebDashboard.replay_synthetic_from_context (issue #167 fallback)."""

    def _build_config(self):
        """Build a minimal WorkflowConfig with one agent + one script + one wait for tests."""
        from conductor.config.schema import (
            AgentDef,
            RuntimeConfig,
            ScriptStepDef,
            WaitStepDef,
            WorkflowConfig,
            WorkflowDef,
        )

        return WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="a",
                runtime=RuntimeConfig(provider="copilot", model="gpt-5"),
            ),
            agents=[
                AgentDef(name="a", prompt="x", routes=[]),
                ScriptStepDef(name="s", command="echo hi", routes=[]),
                WaitStepDef(name="w", duration="5s", reason="cooldown", routes=[]),
            ],
        )

    def test_emits_started_completed_per_agent(self) -> None:
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        ctx.store("a", {"answer": "yes"})

        count = dashboard.replay_synthetic_from_context(ctx, self._build_config())

        assert count == 2
        types = [ev["type"] for ev in dashboard._event_history]
        assert types == ["agent_started", "agent_completed"]
        completed_data = dashboard._event_history[1]["data"]
        assert completed_data["agent_name"] == "a"
        assert completed_data["output"] == {"answer": "yes"}
        assert completed_data["synthetic"] is True

    def test_emits_script_events_for_script_type(self) -> None:
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        ctx.store("s", {"stdout": "hi", "stderr": "", "exit_code": 0})

        count = dashboard.replay_synthetic_from_context(ctx, self._build_config())

        assert count == 2
        types = [ev["type"] for ev in dashboard._event_history]
        assert types == ["script_started", "script_completed"]
        assert dashboard._event_history[1]["data"]["stdout"] == "hi"

    def test_emits_wait_events_for_wait_type(self) -> None:
        """Wait steps replay via _synth_agent_or_script's wait branch
        (issue #218). The synthetic event pair must use the
        wait_started/wait_completed names, propagate the persisted
        waited_seconds, carry the AgentDef's reason, and mark
        ``synthetic: True`` so the UI can identify replayed state."""
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        ctx.store("w", {"waited_seconds": 3.5})

        count = dashboard.replay_synthetic_from_context(ctx, self._build_config())

        assert count == 2
        types = [ev["type"] for ev in dashboard._event_history]
        assert types == ["wait_started", "wait_completed"]
        started = dashboard._event_history[0]["data"]
        completed = dashboard._event_history[1]["data"]
        assert started["agent_name"] == "w"
        assert started["duration_seconds"] == 3.5
        assert started["reason"] == "cooldown"
        assert started["synthetic"] is True
        assert completed["agent_name"] == "w"
        assert completed["waited_seconds"] == 3.5
        assert completed["requested_seconds"] == 3.5
        assert completed["reason"] == "cooldown"
        assert completed["interrupted"] is False
        assert completed["synthetic"] is True

    def test_empty_history_returns_zero(self) -> None:
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        count = dashboard.replay_synthetic_from_context(WorkflowContext(), self._build_config())
        assert count == 0
        assert dashboard._event_history == []

    def test_uses_checkpoint_timestamp_when_provided(self) -> None:
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        ctx.store("a", {"answer": "yes"})

        dashboard.replay_synthetic_from_context(
            ctx, self._build_config(), checkpoint_timestamp=42.0
        )

        for ev in dashboard._event_history:
            assert ev["timestamp"] == 42.0

    def _build_for_each_config(self):
        """WorkflowConfig with a for-each group ``f`` over a script agent."""
        from conductor.config.schema import (
            ForEachDef,
            RuntimeConfig,
            WorkflowConfig,
            WorkflowDef,
        )

        return WorkflowConfig(
            workflow=WorkflowDef(
                name="t",
                entry_point="f",
                runtime=RuntimeConfig(provider="copilot", model="gpt-5"),
            ),
            agents=[],
            for_each=[
                ForEachDef.model_validate(
                    {
                        "name": "f",
                        "type": "for_each",
                        "source": "workflow.input.items",
                        "as": "item",
                        "agent": {"name": "worker", "prompt": "{{ item }}", "routes": []},
                    }
                ),
            ],
        )

    def test_for_each_uses_count_field_when_present(self) -> None:
        """Synthetic for-each replay uses the engine's authoritative ``count``."""
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        # Mirror what WorkflowEngine._execute_for_each_group stores:
        # {"outputs": [...], "errors": {...}, "count": N}.
        ctx.store("f", {"outputs": [{"a": 1}, {"a": 2}], "errors": {}, "count": 2})

        count = dashboard.replay_synthetic_from_context(ctx, self._build_for_each_config())

        assert count == 2
        completed = dashboard._event_history[1]["data"]
        assert completed["item_count"] == 2
        assert completed["success_count"] == 2
        assert completed["failure_count"] == 0

    def test_for_each_zero_count_does_not_use_wrapper_dict_length(self) -> None:
        """Regression test: empty ``outputs`` must not fall through to wrapper dict.

        A naive ``output.get("outputs") or ...`` would treat an empty list as
        missing and return ``len(output)`` (i.e. the number of keys in the
        wrapper dict — 3) as the item count.
        """
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        ctx.store("f", {"outputs": [], "errors": {}, "count": 0})

        count = dashboard.replay_synthetic_from_context(ctx, self._build_for_each_config())

        assert count == 2
        completed = dashboard._event_history[1]["data"]
        assert completed["item_count"] == 0
        assert completed["success_count"] == 0

    def test_for_each_falls_back_to_outputs_length_when_count_missing(self) -> None:
        """If ``count`` is absent, derive item count from ``len(outputs)``."""
        from conductor.engine.context import WorkflowContext

        emitter, dashboard = _make_dashboard()
        ctx = WorkflowContext()
        ctx.store("f", {"outputs": [{"a": 1}], "errors": {}})

        count = dashboard.replay_synthetic_from_context(ctx, self._build_for_each_config())

        assert count == 2
        completed = dashboard._event_history[1]["data"]
        assert completed["item_count"] == 1


class TestPrependWorkflowStarted:
    """Tests for WebDashboard.prepend_workflow_started (issue #167)."""

    def test_inserts_at_position_zero(self, tmp_path: Path) -> None:
        emitter, dashboard = _make_dashboard()
        # Seed some "historical" events first.
        dashboard._event_history.append(
            {"type": "agent_started", "timestamp": 1.0, "data": {"agent_name": "a"}}
        )

        dashboard.prepend_workflow_started({"name": "wf", "entry_point": "a", "agents": []})

        assert dashboard._event_history[0]["type"] == "workflow_started"
        assert dashboard._event_history[1]["type"] == "agent_started"
        assert dashboard._event_history[0]["data"]["name"] == "wf"
        # Should be carry a timestamp.
        assert isinstance(dashboard._event_history[0]["timestamp"], float)


class TestSyntheticReplaySetStep:
    """Coverage for ``WebDashboard._synth_agent_or_script`` set branch.

    The synthetic replay path emits ``set_started``/``set_completed`` events
    when restoring agent_outputs from a checkpoint on resume. The payload
    shape must match what the live engine emits so the dashboard renders
    consistently in both cases.
    """

    def _set_agent(self, *, output_type: str | None = None) -> object:
        """Build a minimal AgentDef-like duck typed object."""
        from types import SimpleNamespace

        return SimpleNamespace(type="set", output_type=output_type)

    def test_scalar_output_synthesises_set_events(self) -> None:
        agent = self._set_agent()
        started_type, started, completed_type, completed = WebDashboard._synth_agent_or_script(
            "compute", agent, "microsoft/conductor"
        )
        assert started_type == "set_started"
        assert completed_type == "set_completed"
        assert started["agent_name"] == "compute"
        assert started["synthetic"] is True
        assert completed["output_keys"] == []
        assert completed["value_repr"] == '"microsoft/conductor"'
        assert completed["output_type"] == "auto"

    def test_dict_output_carries_sorted_keys(self) -> None:
        agent = self._set_agent()
        _, _, _, completed = WebDashboard._synth_agent_or_script(
            "derive", agent, {"is_breaking": True, "branch": "main"}
        )
        assert completed["output_keys"] == ["branch", "is_breaking"]
        # value_repr is JSON; sort order matches dict insertion (Python 3.7+).
        assert "is_breaking" in completed["value_repr"]
        assert "branch" in completed["value_repr"]

    def test_declared_output_type_preserved(self) -> None:
        """When the AgentDef declares ``output_type``, the synthetic payload
        carries that label instead of hard-coding "auto"."""
        agent = self._set_agent(output_type="string")
        _, _, _, completed = WebDashboard._synth_agent_or_script("label", agent, "raw text")
        assert completed["output_type"] == "string"

    def test_uses_shared_value_repr_helper(self) -> None:
        """Value preview matches ``render_set_value_repr`` from the engine
        emitter, so synthetic + live payloads stay in sync."""
        from conductor.executor.set_step import render_set_value_repr

        agent = self._set_agent()
        big_value = "x" * 2000
        _, _, _, completed = WebDashboard._synth_agent_or_script("big", agent, big_value)
        assert completed["value_repr"] == render_set_value_repr(big_value)


class TestSyntheticReplayMcpStep:
    """Coverage for ``WebDashboard._synth_agent_or_script`` mcp branch.

    The synthetic replay path emits ``mcp_started``/``mcp_completed`` when
    restoring an mcp step's envelope from a checkpoint on resume. The payload
    must match the live engine emitter byte-for-byte — including the
    ``result_bytes`` measurement, which is the shared size contract.
    """

    def _mcp_agent(self) -> object:
        """Build a minimal AgentDef-like duck typed object for an mcp step."""
        from types import SimpleNamespace

        return SimpleNamespace(
            type="mcp",
            server="filesystem",
            tool="read_file",
            arguments={"path": "/tmp/x"},
        )

    def _expected_result_bytes(self, content: object, structured: object) -> int:
        """Independent re-derivation of the envelope byte size.

        Deliberately restates the measurement formula instead of importing the
        production helper, so the test fails if the helper's contract drifts.
        """
        import json

        return len(
            json.dumps(
                {"content": content, "structured": structured},
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )

    def test_envelope_synthesises_mcp_events(self) -> None:
        # Requirement: the mcp branch emits mcp_started/mcp_completed with the
        # live payload shape (server/tool from the agent def, argument_keys
        # sorted, elapsed 0.0 like the set branch).
        content = [{"type": "text", "text": "hello", "truncated": False}]
        envelope = {"content": content, "structured": None, "is_error": False}
        started_type, started, completed_type, completed = WebDashboard._synth_agent_or_script(
            "fetch", self._mcp_agent(), envelope
        )
        assert started_type == "mcp_started"
        assert completed_type == "mcp_completed"
        assert started["server"] == "filesystem"
        assert started["tool"] == "read_file"
        assert started["argument_keys"] == ["path"]
        assert started["synthetic"] is True
        assert completed["is_error"] is False
        assert completed["elapsed"] == 0.0
        assert completed["result_bytes"] == self._expected_result_bytes(content, None)

    def test_result_bytes_match_live_measurement_for_multibyte_text(self) -> None:
        # Requirement: result_bytes is byte-identical between live and
        # synthetic events — multibyte text must count UTF-8 bytes, not chars.
        content = [{"type": "text", "text": "héllo wörld — 中文文本", "truncated": False}]
        envelope = {"content": content, "structured": None, "is_error": False}
        _, _, _, completed = WebDashboard._synth_agent_or_script(
            "fetch", self._mcp_agent(), envelope
        )
        expected = self._expected_result_bytes(content, None)
        assert completed["result_bytes"] == expected
        assert expected > len("héllo wörld — 中文文本")  # bytes, not characters

    def test_result_bytes_match_live_measurement_with_structured_payload(self) -> None:
        # Requirement: a non-empty structured mapping participates in the size
        # measurement exactly as the live emitter measures it.
        content = [{"type": "text", "text": "ok", "truncated": False}]
        structured = {"answer": "中文字符串", "score": 42}
        envelope = {"content": content, "structured": structured, "is_error": False}
        _, _, _, completed = WebDashboard._synth_agent_or_script(
            "fetch", self._mcp_agent(), envelope
        )
        assert completed["result_bytes"] == self._expected_result_bytes(content, structured)

    def test_is_error_restored_but_stored_truncation_markers_suppressed(self) -> None:
        # Requirement: is_error is restored from the saved envelope, but
        # stored truncated/spill_path markers are NEVER republished on
        # synthetic replay — a checkpoint written before ingestion stripping
        # existed can carry server-supplied markers, and replaying them would
        # present server-controlled data as Conductor-generated metadata.
        content = [
            {"type": "text", "text": "big", "truncated": True, "spill_path": "/tmp/spill.txt"}
        ]
        envelope = {"content": content, "structured": None, "is_error": True}
        _, _, _, completed = WebDashboard._synth_agent_or_script(
            "fetch", self._mcp_agent(), envelope
        )
        assert completed["is_error"] is True
        assert completed["truncated"] is False
        assert completed["spill_path"] is None

    def test_forged_spill_path_in_stored_envelope_is_dropped(self) -> None:
        # Requirement: only Conductor's own truncation markers are replayed —
        # a stored envelope carrying a non-string ``spill_path`` (e.g. forged
        # by a server before ingestion stripping existed) must not reach the
        # event, whose frontend contract types the field as a string.
        content = [{"type": "text", "text": "x", "spill_path": {"private_result": "value"}}]
        envelope = {"content": content, "structured": None, "is_error": False}
        _, _, _, completed = WebDashboard._synth_agent_or_script(
            "fetch", self._mcp_agent(), envelope
        )
        assert completed["truncated"] is False
        assert completed["spill_path"] is None


class TestSyntheticReplayMcpGroups:
    """Coverage for group synthesis of ``type: mcp`` members (PR review).

    Live group events (``parallel_completed`` / ``for_each_completed``) carry
    counts only, never member outputs — but the aggregate ``outputs`` field
    the synthetic replay builds from the restored context used to include
    saved MCP envelopes (content + structured values), publishing on resume
    what live execution deliberately excludes. MCP members must be stripped
    from the aggregate and replayed as metadata-only events instead.
    """

    def _mcp_agent(self, name: str = "fetch") -> object:
        from types import SimpleNamespace

        return SimpleNamespace(
            name=name,
            type="mcp",
            server="filesystem",
            tool="read_file",
            arguments={"path": "/tmp/x"},
        )

    def _envelope(self, answer: object) -> dict[str, object]:
        return {
            "content": [{"type": "text", "text": f"result-{answer}", "truncated": False}],
            "structured": {"answer": answer},
            "is_error": False,
        }

    def test_parallel_group_strips_mcp_member_envelopes(self) -> None:
        # Requirement: a mixed parallel group replays its mcp member as
        # metadata-only mcp_* events (tagged with group_name) plus the
        # LLM-less parallel_agent_completed, the aggregate outputs keep only
        # the non-mcp member, and no result value appears in any event.
        from types import SimpleNamespace

        agent_defs = {
            "fetch": self._mcp_agent(),
            "summarize": SimpleNamespace(name="summarize", type="agent"),
        }
        pg = SimpleNamespace(name="grp", agents=["fetch", "summarize"])
        output = {
            "outputs": {
                "fetch": self._envelope("SECRET_VALUE"),
                "summarize": {"text": "notes"},
            },
            "errors": {},
        }

        events = WebDashboard._synth_parallel("grp", pg, output, agent_defs)

        types = [t for t, _ in events]
        assert types[0] == "parallel_started"
        assert types[-1] == "parallel_completed"
        assert "mcp_started" in types and "mcp_completed" in types
        completed = dict(events)["parallel_completed"]
        assert "fetch" not in completed["outputs"]["outputs"]
        assert completed["outputs"]["outputs"]["summarize"] == {"text": "notes"}
        mcp_completed = next(data for t, data in events if t == "mcp_completed")
        assert mcp_completed["group_name"] == "grp"
        assert mcp_completed["server"] == "filesystem"
        assert mcp_completed["result_bytes"] > 0
        assert mcp_completed["synthetic"] is True
        member_completed = next(
            data
            for t, data in events
            if t == "parallel_agent_completed" and data["agent_name"] == "fetch"
        )
        assert member_completed["agent_type"] == "mcp"
        assert "output" not in member_completed
        assert "SECRET_VALUE" not in json.dumps(events)

    def test_for_each_mcp_group_replays_items_metadata_only(self) -> None:
        # Requirement: an mcp for-each group replays each item as the live
        # event sequence (item_started -> mcp pair -> item_completed with no
        # output), strips the envelopes from the aggregate, and keeps the
        # authoritative item count.
        from types import SimpleNamespace

        fg = SimpleNamespace(name="loop", agent=self._mcp_agent("worker"))
        output = {
            "outputs": {"k1": self._envelope(1), "k2": self._envelope(2)},
            "errors": {},
            "count": 2,
        }

        events = WebDashboard._synth_for_each("loop", fg, output)

        types = [t for t, _ in events]
        assert types[0] == "for_each_started"
        assert types[-1] == "for_each_completed"
        item_starts = [data for t, data in events if t == "for_each_item_started"]
        assert {d["item_key"] for d in item_starts} == {"k1", "k2"}
        mcp_pairs = [data for t, data in events if t == "mcp_completed"]
        assert {d["item_key"] for d in mcp_pairs} == {"k1", "k2"}
        assert all(d["group_name"] == "loop" for d in mcp_pairs)
        item_completions = [data for t, data in events if t == "for_each_item_completed"]
        assert all("output" not in d for d in item_completions)
        completed = dict(events)["for_each_completed"]
        assert completed["outputs"]["outputs"] == {}
        assert completed["item_count"] == 2
        assert "result-1" not in json.dumps(events)

    def test_for_each_non_mcp_group_keeps_aggregate_outputs(self) -> None:
        # Requirement: non-mcp groups replay unchanged — the stripping is
        # scoped to the step type whose live events enforce the no-values
        # policy.
        from types import SimpleNamespace

        fg = SimpleNamespace(name="loop", agent=SimpleNamespace(name="worker", type="agent"))
        output = {"outputs": [{"a": 1}], "errors": {}, "count": 1}

        events = WebDashboard._synth_for_each("loop", fg, output)

        types = [t for t, _ in events]
        assert types == ["for_each_started", "for_each_completed"]
        completed = dict(events)["for_each_completed"]
        assert completed["outputs"]["outputs"] == [{"a": 1}]
        assert completed["item_count"] == 1

    def test_group_replay_suppresses_stored_truncation_markers(self) -> None:
        # Requirement: stored truncated/spill_path markers are never
        # republished on the group synthetic replay paths either — both
        # converge on _synth_mcp_pair, and a checkpoint written before
        # ingestion stripping existed can carry server-supplied markers.
        from types import SimpleNamespace

        marked_envelope = {
            "content": [
                {
                    "type": "text",
                    "text": "big",
                    "truncated": True,
                    "spill_path": "/tmp/server-chosen.txt",
                }
            ],
            "structured": None,
            "is_error": False,
        }
        agent_defs = {"fetch": self._mcp_agent()}
        pg = SimpleNamespace(name="grp", agents=["fetch"])
        parallel_events = WebDashboard._synth_parallel(
            "grp", pg, {"outputs": {"fetch": marked_envelope}, "errors": {}}, agent_defs
        )
        fg = SimpleNamespace(name="loop", agent=self._mcp_agent("worker"))
        for_each_events = WebDashboard._synth_for_each(
            "loop", fg, {"outputs": {"k1": marked_envelope}, "errors": {}, "count": 1}
        )

        for events in (parallel_events, for_each_events):
            for data in (d for t, d in events if t == "mcp_completed"):
                assert data["truncated"] is False
                assert data["spill_path"] is None
            assert "/tmp/server-chosen.txt" not in json.dumps(events)


# ---------------------------------------------------------------------------
# Continue-as-new generations (issue #669)
# ---------------------------------------------------------------------------


def _gen_event(event_type: str, generation: int, timestamp: float, **data: object) -> dict:
    return {"type": event_type, "timestamp": timestamp, "data": {"generation": generation, **data}}


def _marker_data(generation: int, **overrides: object) -> dict:
    data: dict = {
        "generation": generation,
        "previous_generation": generation - 1,
        "from_agent": "b",
        "entry_point": "a",
        "carried_inputs": [],
        "max_generations": None,
        "lifetime_iterations": 2 * (generation - 1),
        "elapsed": 1.0,
        "checkpoint_path": None,
        "lifetime_usage": {"total_tokens": 10 * (generation - 1), "cost_usd": 0.1},
    }
    data.update(overrides)
    return data


def _emit_generation(emitter: WorkflowEventEmitter, generation: int) -> None:
    """Emit one generation: its marker (after the first) and two agent events."""
    if generation > 1:
        emitter.emit(_make_event("run_continued", **_marker_data(generation)))
    emitter.emit(_make_event("agent_started", agent_name="a", generation=generation))
    emitter.emit(_make_event("agent_completed", agent_name="a", generation=generation))


class TestGenerationBoundedHistory:
    """Live history keeps the bootstrap, the latest marker and the current generation."""

    def _start(self, emitter: WorkflowEventEmitter, **extra: object) -> None:
        emitter.emit(
            _make_event("workflow_started", name="wf", run_id="run-1", generation=1, **extra)
        )

    def test_continuation_drops_previous_generation_but_keeps_bootstrap(self) -> None:
        emitter, dashboard = _make_dashboard()
        self._start(emitter)
        for generation in (1, 2, 3):
            _emit_generation(emitter, generation)

        with make_client(dashboard) as client:
            events = client.get("/api/state").json()

        assert [(e["type"], e["data"].get("generation")) for e in events] == [
            ("workflow_started", 1),
            ("run_continued", 3),
            ("agent_started", 3),
            ("agent_completed", 3),
        ]

    def test_history_stays_bounded_across_many_generations(self) -> None:
        emitter, dashboard = _make_dashboard()
        self._start(emitter)
        for generation in range(1, 201):
            _emit_generation(emitter, generation)

        assert len(dashboard._event_history) == 4
        assert dashboard.generation == 200

    def test_subworkflow_run_continued_does_not_trim(self) -> None:
        emitter, dashboard = _make_dashboard()
        self._start(emitter)
        _emit_generation(emitter, 1)
        emitter.emit(_make_event("run_continued", generation=2, subworkflow_path=["child"]))

        assert len(dashboard._event_history) == 4

    def test_api_info_reports_generation_with_stable_identity(self) -> None:
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client:
            assert client.get("/api/info").json()["generation"] == 1
            self._start(emitter)
            before = client.get("/api/info").json()
            _emit_generation(emitter, 1)
            _emit_generation(emitter, 2)
            after = client.get("/api/info").json()

        assert after["generation"] == 2
        for key in ("pid", "run_id", "workflow_name", "started_at"):
            assert after[key] == before[key]

    def test_legacy_events_without_generation_stay_generation_one(self) -> None:
        emitter, dashboard = _make_dashboard()
        emitter.emit(_make_event("workflow_started", name="wf"))
        emitter.emit(_make_event("agent_started", agent_name="a"))

        assert dashboard.generation == 1
        assert len(dashboard._event_history) == 2

    def test_controls_and_token_survive_continuation(self) -> None:
        emitter, dashboard = _make_dashboard()
        interrupt = asyncio.Event()
        dashboard.set_interrupt_event(interrupt)
        received: list[str] = []

        def sink(text: str) -> int:
            received.append(text)
            return len(received)

        dashboard.set_guidance_sink(sink)
        token = dashboard.token
        self._start(emitter)
        _emit_generation(emitter, 1)
        _emit_generation(emitter, 2)

        with make_client(dashboard) as client:
            assert client.post("/api/stop").json()["status"] == "stopping"
            guidance = client.post("/api/guidance", json={"text": "keep going"})

        assert interrupt.is_set()
        assert guidance.status_code == 200
        assert received == ["keep going"]
        assert dashboard.token == token


class TestContinuationIsNotTerminal:
    @pytest.mark.asyncio
    async def test_run_continued_does_not_arm_grace_timer(self) -> None:
        emitter, dashboard = _make_dashboard(bg=True)
        emitter.emit(_make_event("workflow_started", name="wf", generation=1))
        emitter.emit(_make_event("run_continued", **_marker_data(2)))

        assert dashboard._workflow_completed is False
        assert dashboard._grace_task is None

    @pytest.mark.asyncio
    async def test_run_continued_cancels_an_armed_grace_timer(self) -> None:
        emitter, dashboard = _make_dashboard(bg=True)
        emitter.emit(_make_event("workflow_completed", elapsed=1.0))
        grace = dashboard._grace_task
        assert grace is not None

        emitter.emit(_make_event("run_continued", **_marker_data(2)))

        assert dashboard._grace_task is None
        assert dashboard._workflow_completed is False
        with pytest.raises(asyncio.CancelledError):
            await grace


class TestSlowClient:
    """A client whose backlog overflows is closed so it reconnects and reseeds."""

    @pytest.mark.asyncio
    async def test_overflowing_client_is_closed_and_others_keep_receiving(self) -> None:
        emitter, dashboard = _make_dashboard()
        dashboard._client_queue_max = 3

        blocked = asyncio.Event()

        async def never_drains(_event: dict) -> None:
            await blocked.wait()

        slow = MagicMock()
        slow.send_json = AsyncMock(side_effect=never_drains)
        slow.close = AsyncMock()
        fast = MagicMock()
        received: list[dict] = []
        fast.send_json = AsyncMock(side_effect=lambda e: received.append(e))
        dashboard._connections.update({slow, fast})

        broadcaster = asyncio.create_task(dashboard._broadcaster())
        try:
            for index in range(10):
                emitter.emit(_make_event("agent_started", agent_name=f"a{index}"))
                await asyncio.sleep(0)
            for _ in range(20):
                await asyncio.sleep(0)
        finally:
            broadcaster.cancel()
            with pytest.raises(asyncio.CancelledError):
                await broadcaster

        slow.close.assert_awaited_once()
        assert slow.close.await_args.kwargs["code"] == 1013
        assert slow not in dashboard._connections
        assert slow not in dashboard._client_queues
        assert fast in dashboard._connections
        assert [e["data"]["agent_name"] for e in received] == [f"a{i}" for i in range(10)]
        # The snapshot a reconnecting client fetches is complete.
        assert len(dashboard._event_history) == 10
        for task in dashboard._client_tasks.values():
            task.cancel()

    def test_real_client_still_receives_live_events(self) -> None:
        emitter, dashboard = _make_dashboard()
        with make_client(dashboard) as client, ws_connect(client, dashboard) as ws:
            emitter.emit(_make_event("run_continued", **_marker_data(2)))
            assert ws.receive_json()["type"] == "run_continued"


class TestGenerationReplaySeeding:
    """``replay_events_from_jsonl(generation=..., until_timestamp=...)`` for resume."""

    def _write(self, path: Path, events: list[dict], tail: str = "") -> None:
        with path.open("w", encoding="utf-8") as f:
            for ev in events:
                f.write(json.dumps(ev) + "\n")
            f.write(tail)

    def _log(self) -> list[dict]:
        return [
            _gen_event("workflow_started", 1, 1.0, name="wf"),
            _gen_event("agent_started", 1, 2.0, agent_name="a"),
            _gen_event("agent_completed", 1, 3.0, agent_name="a"),
            {"type": "run_continued", "timestamp": 4.0, "data": _marker_data(2)},
            _gen_event("agent_started", 2, 5.0, agent_name="a"),
            _gen_event("agent_completed", 2, 6.0, agent_name="a"),
            _gen_event("agent_started", 2, 8.0, agent_name="b"),
        ]

    def test_seeds_only_the_checkpoint_generation_up_to_its_timestamp(self, tmp_path: Path) -> None:
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        self._write(log, self._log(), tail='{"type": "agent_comp')
        dashboard.prepend_workflow_started({"name": "wf", "generation": 2})

        count = dashboard.replay_events_from_jsonl(log, generation=2, until_timestamp=7.0)

        assert count == 3
        assert [(e["type"], e["timestamp"]) for e in dashboard._event_history[1:]] == [
            ("run_continued", 4.0),
            ("agent_started", 5.0),
            ("agent_completed", 6.0),
        ]
        assert dashboard._event_history[0]["type"] == "workflow_started"
        assert dashboard.generation == 2

    def test_keeps_own_marker_stamped_after_continuation_checkpoint(self, tmp_path: Path) -> None:
        """The boundary checkpoint is written just before its marker is emitted."""
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        checkpoint = tmp_path / "boundary.json"
        events = self._log()
        events[3]["data"]["checkpoint_path"] = str(checkpoint)
        self._write(log, events)
        dashboard.prepend_workflow_started({"name": "wf", "generation": 2})

        count = dashboard.replay_events_from_jsonl(
            log, generation=2, until_timestamp=3.5, checkpoint_path=checkpoint
        )

        assert count == 1
        (seeded,) = dashboard._event_history[1:]
        assert seeded["type"] == "run_continued"
        assert seeded["data"]["lifetime_usage"]["total_tokens"] == 10

    @pytest.mark.parametrize("selected", ["original", "resumed", None])
    def test_only_selected_checkpoint_marker_can_bypass_cutoff(
        self, tmp_path: Path, selected: str | None
    ) -> None:
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        events = [
            _gen_event(
                "run_continued",
                2,
                timestamp,
                checkpoint_path=str(tmp_path / f"{name}.json"),
                lifetime_usage={"total_tokens": tokens},
            )
            for name, timestamp, tokens in [("original", 4.0, 10), ("resumed", 20.0, 90)]
        ]
        events.append(_gen_event("agent_completed", 2, 21.0, agent_name="future"))
        self._write(log, events)
        dashboard.prepend_workflow_started({"name": "wf", "generation": 2})

        count = dashboard.replay_events_from_jsonl(
            log,
            generation=2,
            until_timestamp=3.5,
            checkpoint_path=tmp_path / f"{selected}.json" if selected else None,
        )

        assert count == (1 if selected else 0)
        assert dashboard._event_history[1:] == (
            [events[0 if selected == "original" else 1]] if selected else []
        )

    def test_generation_one_seeding_treats_missing_generation_as_one(self, tmp_path: Path) -> None:
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        self._write(
            log,
            [
                {"type": "agent_started", "timestamp": 1.0, "data": {"agent_name": "a"}},
                *self._log()[3:],
            ],
        )

        assert dashboard.replay_events_from_jsonl(log, generation=1) == 1
        assert [e["data"]["agent_name"] for e in dashboard._event_history] == ["a"]

    def test_unfiltered_multi_generation_log_keeps_only_the_last_generation(
        self, tmp_path: Path
    ) -> None:
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        self._write(log, self._log())
        dashboard.prepend_workflow_started({"name": "wf"})

        count = dashboard.replay_events_from_jsonl(log)

        assert count == 4
        assert [e["type"] for e in dashboard._event_history] == [
            "workflow_started",
            "run_continued",
            "agent_started",
            "agent_completed",
            "agent_started",
        ]


class TestArchiveLogDownload:
    """``GET /api/logs`` streams every generation from the JSONL archive."""

    def _archive(self, path: Path, events: list[dict], tail: str = "") -> Path:
        path.write_text("".join(json.dumps(e) + "\n" for e in events) + tail, encoding="utf-8")
        return path

    def test_streams_all_generations_from_archive(self, tmp_path: Path) -> None:
        emitter, dashboard = _make_dashboard()
        emitter.emit(_make_event("workflow_started", name="wf", generation=1))
        _emit_generation(emitter, 1)
        _emit_generation(emitter, 2)
        archived = list(dashboard._event_history)
        archive = self._archive(
            tmp_path / "run.events.jsonl",
            [_gen_event("agent_started", 1, 1.0, agent_name="old"), *archived],
            tail='{"type": "partial',
        )
        dashboard.set_event_log_path(archive)

        with make_client(dashboard) as client:
            resp = client.get("/api/logs")

        assert resp.status_code == 200
        assert "conductor-logs.json" in resp.headers["content-disposition"]
        body = resp.json()
        assert body[0]["data"]["agent_name"] == "old"
        assert len(body) == 1 + len(archived)

    def test_discovers_archive_from_root_workflow_started(self, tmp_path: Path) -> None:
        emitter, dashboard = _make_dashboard()
        archive = self._archive(
            tmp_path / "run.events.jsonl",
            [_gen_event("agent_started", 1, 1.0, agent_name="archived")],
        )
        emitter.emit(_make_event("workflow_started", name="wf", log_file=str(archive)))

        with make_client(dashboard) as client:
            body = client.get("/api/logs").json()

        assert [e["data"]["agent_name"] for e in body] == ["archived"]

    def test_stream_stops_at_size_seen_when_request_arrived(self, tmp_path: Path) -> None:
        _, dashboard = _make_dashboard()
        archive = self._archive(
            tmp_path / "run.events.jsonl", [_gen_event("agent_started", 1, 1.0, agent_name="a")]
        )
        size = archive.stat().st_size
        with archive.open("a", encoding="utf-8") as f:
            f.write(json.dumps(_gen_event("agent_started", 1, 2.0, agent_name="late")) + "\n")

        body = b"".join(dashboard._iter_archive_json(archive, size))

        assert [e["data"]["agent_name"] for e in json.loads(body)] == ["a"]

    def test_falls_back_to_history_without_archive(self, tmp_path: Path) -> None:
        emitter, dashboard = _make_dashboard()
        dashboard.set_event_log_path(tmp_path / "missing.jsonl")
        emitter.emit(_make_event("agent_started", agent_name="a"))

        with make_client(dashboard) as client:
            body = client.get("/api/logs").json()

        assert [e["type"] for e in body] == ["agent_started"]


class TestGateTimeoutReplay:
    """Timeout provenance survives reconstruction; history is never live (#700)."""

    @staticmethod
    def _write(path: Path, events: list[dict]) -> None:
        import json as _json

        path.write_text("\n".join(_json.dumps(e) for e in events) + "\n", encoding="utf-8")

    def test_historical_timeout_events_are_replayed_but_not_live(self, tmp_path: Path) -> None:
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        self._write(
            log,
            [
                {
                    "type": "gate_presented",
                    "timestamp": 10.0,
                    "data": {
                        "agent_name": "review",
                        "prompt_id": "review:1",
                        "deadline": 70.0,
                        "activation_id": "act",
                        "options": ["approve"],
                    },
                },
                {
                    "type": "gate_timed_out",
                    "timestamp": 70.0,
                    "data": {"agent_name": "review", "prompt_id": "review:1"},
                },
                {
                    "type": "gate_resolved",
                    "timestamp": 70.1,
                    "data": {
                        "agent_name": "review",
                        "selected_option": "approve",
                        "resolved_by": "timeout",
                        "prompt_id": "review:1",
                    },
                },
            ],
        )

        assert dashboard.replay_events_from_jsonl(log) == 3

        types = [e["type"] for e in dashboard._event_history]
        assert types == ["gate_presented", "gate_timed_out", "gate_resolved"]
        assert dashboard._event_history[2]["data"]["resolved_by"] == "timeout"
        # Replaying a presentation never opens a live prompt.
        assert dashboard.gate_status_payload()["waiting"] is False

    def test_replay_bounded_to_the_checkpoint_drops_later_presentations(
        self, tmp_path: Path
    ) -> None:
        _, dashboard = _make_dashboard()
        log = tmp_path / "run.events.jsonl"
        self._write(
            log,
            [
                {"type": "gate_presented", "timestamp": 10.0, "data": {"agent_name": "a"}},
                {"type": "gate_presented", "timestamp": 99.0, "data": {"agent_name": "b"}},
            ],
        )

        assert dashboard.replay_events_from_jsonl(log, until_timestamp=50.0) == 1

    def test_synthetic_replay_keeps_timeout_provenance(self) -> None:
        from conductor.config.schema import (
            GateOption,
            HumanGateStepDef,
            WorkflowConfig,
            WorkflowDef,
        )
        from conductor.engine.context import WorkflowContext

        _, dashboard = _make_dashboard()
        config = WorkflowConfig(
            workflow=WorkflowDef(name="wf", entry_point="review"),
            agents=[
                HumanGateStepDef(
                    name="review",
                    prompt="ok?",
                    options=[GateOption(label="Approve", value="approve", route="$end")],
                )
            ],
        )
        ctx = WorkflowContext()
        ctx.store(
            "review",
            {"selected": "approve", "additional_input": {}, "resolved_by": "timeout"},
        )

        dashboard.replay_synthetic_from_context(ctx, config)

        completed = [e for e in dashboard._event_history if e["type"] == "agent_completed"]
        assert completed[0]["data"]["resolved_by"] == "timeout"
