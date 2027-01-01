"""Web dashboard server for real-time workflow visualization.

This module provides the ``WebDashboard`` class that runs a FastAPI+uvicorn
server in-process as an asyncio task.  It subscribes to the
``WorkflowEventEmitter``, accumulates event history for late-joiners,
broadcasts events to connected WebSocket clients, and serves the
React frontend built from ``frontend/`` into ``static/``.

Example::

    emitter = WorkflowEventEmitter()
    dashboard = WebDashboard(emitter, host="127.0.0.1", port=0, bg=False)
    await dashboard.start()
    print(dashboard.url)  # http://127.0.0.1:<actual-port>
    ...
    await dashboard.stop()
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncGenerator, Callable, Iterator
from contextlib import asynccontextmanager
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any

from fastapi import FastAPI, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles

from conductor.engine.guidance import validate_guidance_text
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.executor.linkify import LINKABLE_EXTENSIONS
from conductor.gate_resolution import (
    GateRegistration,
    GateResolver,
    GateSubmission,
    GateSubmitOutcome,
    remaining_seconds,
)
from conductor.redaction import RunRedactor
from conductor.web.auth import (
    OriginHostGuard,
    constant_time_match,
    mint_token,
    remove_token_file,
    resolve_expected_token,
    write_token_file,
)
from conductor.web.replay import event_generation, iter_events

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"

# Grace period (seconds) before auto-shutdown in --web-bg mode
_BG_GRACE_SECONDS = 30

# File API: max file size (extension allowlist is LINKABLE_EXTENSIONS from linkify)
_FILE_MAX_SIZE = 1 * 1024 * 1024  # 1 MB

# Per-client broadcast backlog. A client that falls this many events behind is
# disconnected so its reconnect re-seeds from a fresh /api/state snapshot.
_CLIENT_QUEUE_MAX = 2000

# WebSocket close code for a client dropped for falling behind (RFC 6455
# "Try Again Later"); the frontend treats any close as "reconnect and reseed".
_SLOW_CLIENT_CLOSE_CODE = 1013

# Target size of each chunk streamed by GET /api/logs from the JSONL archive.
_LOG_STREAM_CHUNK_BYTES = 64 * 1024


class WebDashboard:
    """Real-time web dashboard for workflow visualization.

    Subscribes to a ``WorkflowEventEmitter``, accumulates event history,
    and broadcasts events over WebSocket to connected browsers.  Serves
    a React frontend at ``GET /`` with hashed JS/CSS assets.

    Args:
        emitter: The event emitter to subscribe to.
        host: Address to bind the server to.
        port: Port to bind (0 = OS auto-select).
        bg: If True, enable auto-shutdown after workflow completion and
            all WebSocket clients disconnect (with grace period).
    """

    def __init__(
        self,
        emitter: WorkflowEventEmitter,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        bg: bool = False,
        workflow_root: Path | None = None,
    ) -> None:
        self._emitter = emitter
        self._host = host
        self._port = port
        self._bg = bg
        self._workflow_root = workflow_root.resolve() if workflow_root else None

        # State. ``_event_history`` holds the root ``workflow_started``
        # (``_bootstrap_event``) plus the CURRENT continue-as-new generation
        # only: a ``run_continued`` marker drops the previous generation's
        # events, so a run that continues forever keeps bounded live history.
        # The full record stays in the JSONL archive (see ``_archive_path``).
        self._event_history: list[dict[str, Any]] = []
        self._bootstrap_event: dict[str, Any] | None = None
        self._generation = 1
        self._event_log_path: Path | None = None
        self._connections: set[WebSocket] = set()
        self._workflow_completed = False
        self._queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # Per-client bounded send queues, each drained by its own sender task,
        # so one slow browser cannot stall the others or grow memory without
        # bound (see ``_enqueue_for_client``).
        self._client_queue_max = _CLIENT_QUEUE_MAX
        self._client_queues: dict[WebSocket, asyncio.Queue[dict[str, Any]]] = {}
        self._client_tasks: dict[WebSocket, asyncio.Task[None]] = {}
        self._closing_tasks: set[asyncio.Task[None]] = set()

        # Prompts open for dashboard/HTTP responses, in presentation order.
        # Each engine registers before publishing ``gate_presented``. Every
        # response is selected by its prompt identity and claimed at ingress
        # against that registration's resolver.
        self._gate_registrations: list[GateRegistration] = []

        # Dialog response channel (web client → engine)
        self._dialog_response_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # Iteration-limit response channel (web client → engine). When the
        # engine reaches ``max_iterations`` and a dashboard is connected, the
        # user resolves the gate from the modal in the dashboard and the
        # response is delivered here. See issue #198.
        self._iteration_limit_response_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue()

        # Auto-shutdown support (--web-bg)
        self._bg_event = asyncio.Event()
        self._grace_task: asyncio.Task[None] | None = None

        # Stop signal — set by POST /api/stop (fallback) or POST /api/kill
        # to cancel the running workflow via _run_with_stop_signal.
        self._stop_event = asyncio.Event()

        # Kill signal — set by POST /api/kill while an agent is paused.
        # Cleared at the start of each pause cycle in _handle_web_pause
        # so it doesn't permanently poison subsequent pause cycles.
        self._kill_event = asyncio.Event()

        # Resume signal — set by POST /api/resume after an agent is paused
        self._resume_event = asyncio.Event()

        # Disconnect signal — set when all WebSocket clients disconnect.
        # Used by _handle_web_pause to avoid blocking forever.
        self._disconnect_event = asyncio.Event()

        # Interrupt event — shared with engine for POST /api/stop to abort agent
        self._interrupt_event: asyncio.Event | None = None

        # Pending-stop latch — set by POST /api/stop when it arrives during the
        # startup window before the engine has bound the interrupt event (via
        # set_interrupt_event). Draining it there honors the Stop gracefully
        # instead of falling back to a hard cancel that loses progress (#245).
        self._pending_stop = False

        # Guidance sink (dashboard → engine, issue #400). Bound via
        # set_guidance_sink once the engine exists; POST /api/guidance calls
        # it directly rather than being polled, mirroring set_interrupt_event.
        self._guidance_sink: Callable[[str], int] | None = None

        # Run-scoped secret redactor (secrets contract). Replay seeding
        # appends straight to ``_event_history``, bypassing the emitter's
        # scrub, so the replay methods pass each payload through this when
        # active. Live events need nothing here — the emitter scrubs them
        # upstream before ``_on_event`` ever sees them.
        self._redactor: RunRedactor | None = None

        # Pre-sink latch — guidance submitted during the startup window
        # before set_guidance_sink is called (mirrors _pending_stop). Drained
        # into the sink the moment it binds.
        self._pending_guidance: list[str] = []

        # Tracks whether an agent is currently paused (from agent_paused /
        # agent_resumed events), so POST /api/guidance can report whether a
        # submission resumed a paused agent or is merely queued.
        self._agent_paused = False

        # Per-run auth token (issue #397). Minted unconditionally so the
        # protected configuration is the default; CONDUCTOR_GATE_TOKEN
        # overrides it when set (see resolve_expected_token). Written to a
        # discoverable file once the port is known (see start()).
        self._token = mint_token()

        # Server internals
        self._server: Any = None
        self._serve_task: asyncio.Task[None] | None = None
        self._broadcast_task: asyncio.Task[None] | None = None
        self._actual_port: int | None = None
        self._original_exception_handler: Any = None

        # Build FastAPI app
        self._app = self._create_app()

        # Subscribe to emitter
        self._emitter.subscribe(self._on_event)

    @property
    def port(self) -> int:
        """Resolved TCP port the dashboard is listening on."""
        return self._actual_port if self._actual_port is not None else self._port

    def _create_app(self) -> FastAPI:
        """Create the FastAPI application with all routes.

        Uses a lifespan context manager to start/stop the broadcaster
        task, ensuring it runs both in production and under TestClient.
        """
        dashboard = self

        @asynccontextmanager
        async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
            task = asyncio.create_task(dashboard._broadcaster())
            try:
                yield
            finally:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task

        app = FastAPI(
            title="Conductor Dashboard",
            docs_url=None,
            redoc_url=None,
            lifespan=lifespan,
        )

        # Origin/Host validation + token auth (issue #397). A pure-ASGI
        # middleware so WebSocket scopes are covered too — Starlette's
        # BaseHTTPMiddleware (and @app.middleware("http")) never sees them.
        # get_bound / get_expected_token are lazy callables: the port is
        # unknown until start() binds the socket, and the token can be
        # overridden by CONDUCTOR_GATE_TOKEN at any time.
        app.add_middleware(
            OriginHostGuard,  # ty: ignore[invalid-argument-type]
            get_bound=lambda: (dashboard._host, dashboard.port),
            get_expected_token=lambda: resolve_expected_token(dashboard._token),
            protected_paths=frozenset(
                {
                    "/api/stop",
                    "/api/kill",
                    "/api/resume",
                    "/api/gate-respond",
                    "/api/guidance",
                }
            ),
            websocket_paths=frozenset({"/ws"}),
        )

        @app.get("/")
        async def index() -> HTMLResponse:
            # Serve index.html with `no-cache` so browsers always revalidate
            # it with the server before reusing a cached copy (this used to
            # be a plain FileResponse; it is now read and templated so the
            # per-run token can be injected -> every load is a fresh 200,
            # not a cheap 304). index.html references version-hashed
            # /assets/* bundles; without the no-cache header, a browser can
            # keep serving a stale index.html after a `conductor update`,
            # pinning the dashboard to the previous build's bundle. The
            # hashed asset files under /assets are unaffected by this header
            # and get no explicit Cache-Control here; that's safe because a
            # content change always produces a new filename, so a browser
            # holding onto a stale hash is harmless.
            html = (_STATIC_DIR / "index.html").read_text(encoding="utf-8")
            token = resolve_expected_token(dashboard._token)
            injection = f"<script>window.__CONDUCTOR_TOKEN__={json.dumps(token)};</script>"
            html = html.replace("</head>", f"{injection}</head>", 1)
            return HTMLResponse(
                content=html,
                headers={"Cache-Control": "no-cache"},
            )

        @app.get("/favicon.svg")
        async def favicon() -> FileResponse:
            return FileResponse(
                _STATIC_DIR / "favicon.svg",
                media_type="image/svg+xml",
            )

        @app.get("/api/state")
        async def get_state() -> JSONResponse:
            return JSONResponse(content=self._event_history)

        @app.get("/api/info")
        async def get_info() -> JSONResponse:
            """Return run identity for dashboard linking and for ``conductor stop``.

            ``pid`` is the identity ``conductor stop`` relies on: the dashboard
            runs in the same process as the workflow, so it proves that the PID
            recorded in a PID file really is the process listening on this port
            and has not been recycled onto something unrelated. It is reported
            unconditionally, unlike the ``workflow_started``-derived fields
            below, which are empty until the workflow actually starts.
            """
            info: dict[str, Any] = {"pid": os.getpid(), "generation": self._generation}
            # Remaining fields come from the root workflow_started event, which
            # survives every continue-as-new generation boundary.
            started = self._bootstrap_event or next(
                (e for e in self._event_history if e.get("type") == "workflow_started"), None
            )
            if started is not None:
                data = started.get("data", {})
                info.update(
                    {
                        "run_id": data.get("run_id", ""),
                        "workflow_name": data.get("name", ""),
                        "started_at": started.get("timestamp", 0),
                        "metadata": data.get("metadata", {}),
                        "conductor_version": data.get("system", {}).get("conductor_version", ""),
                    }
                )
            return JSONResponse(content=info)

        @app.get("/api/logs")
        async def download_logs() -> Response:
            """Download the full event log as a JSON array.

            Streamed from the run's JSONL archive when one is known, so every
            generation of a continued run is included without holding it in
            memory. Falls back to the in-memory live history otherwise.
            """
            headers = {"Content-Disposition": 'attachment; filename="conductor-logs.json"'}
            archive = self._archive_path()
            if archive is not None:
                try:
                    size = archive.stat().st_size
                except OSError as exc:
                    logger.warning("Cannot read event log archive %s: %s", archive, exc)
                else:
                    return StreamingResponse(
                        self._iter_archive_json(archive, size),
                        media_type="application/json",
                        headers=headers,
                    )
            return JSONResponse(content=self._event_history, headers=headers)

        @app.post("/api/stop")
        async def stop_workflow() -> JSONResponse:
            # Abort the current agent via interrupt (not kill workflow)
            if self._interrupt_event is not None:
                self._interrupt_event.set()
                return JSONResponse({"status": "stopping"})
            # Startup race: the engine hasn't bound the interrupt event yet.
            # Queue the Stop instead of hard-cancelling — set_interrupt_event
            # honors it the moment the engine binds the event, so the run takes
            # the graceful interrupt/pause path and a checkpoint is written
            # rather than the progress-losing hard stop (issue #245).
            logger.info("POST /api/stop: interrupt_event not bound yet; queuing stop")
            self._pending_stop = True
            return JSONResponse({"status": "stopping", "queued": True})

        @app.post("/api/kill")
        async def kill_workflow() -> JSONResponse:
            """Hard-stop the current run.

            The engine is cancelled and then attempts a checkpoint, so the run
            can usually be continued with ``conductor resume``.
            """
            self._stop_event.set()
            self._kill_event.set()
            self._bg_event.set()
            return JSONResponse({"status": "killing"})

        @app.post("/api/resume")
        async def resume_agent() -> JSONResponse:
            """Resume a paused agent after it was interrupted by ``POST /api/stop``."""
            self._resume_event.set()
            return JSONResponse({"status": "resuming"})

        @app.get("/api/gate-status")
        async def gate_status() -> JSONResponse:
            """Return whether a human gate is currently waiting for a response.

            Timed gates add their absolute ``deadline`` (Unix seconds), the
            freshly computed ``remaining_seconds`` and the declared fallback.
            """
            return JSONResponse(self.gate_status_payload())

        @app.post("/api/gate-respond")
        async def gate_respond_api(request: Request) -> JSONResponse:
            """Resolve a parked human gate via HTTP POST.

            Body: ``{"agent_name": str, "selected_value": str,
            "additional_input": str | object?, "prompt_id": str?}``. A timed
            gate requires ``prompt_id`` (from ``/api/gate-status``). Answers
            are accepted only while the gate is open and before its deadline;
            otherwise the response is 409 and nothing is applied.

            The request must carry the resolved token in the
            ``Authorization: Bearer <token>`` header.
            """
            try:
                body = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
            if not isinstance(body, dict):
                return JSONResponse(
                    {"error": "Request body must be a JSON object"}, status_code=422
                )

            # Validate token if CONDUCTOR_GATE_TOKEN is set. The token is read
            # from the Authorization header (not the JSON body) and compared in
            # constant time to avoid leaking it via timing or request logs.
            if not self._gate_token_ok(request.headers.get("authorization")):
                return JSONResponse({"error": "Invalid or missing token"}, status_code=403)

            # Validate required fields
            if not body.get("agent_name"):
                return JSONResponse(
                    {"error": "Missing required field: agent_name"}, status_code=422
                )
            if not body.get("selected_value"):
                return JSONResponse(
                    {"error": "Missing required field: selected_value"}, status_code=422
                )

            # Same validation and claim as the WebSocket path, so a 200 means
            # the answer actually won and a mismatched or late one is refused
            # instead of being acknowledged and then dropped.
            outcome = self.submit_gate_response(
                {
                    "type": "gate_response",
                    "agent_name": body["agent_name"],
                    "selected_value": body["selected_value"],
                    "additional_input": body.get("additional_input"),
                    "prompt_id": body.get("prompt_id"),
                }
            )
            if not outcome.accepted:
                return JSONResponse({"error": outcome.error}, status_code=outcome.status)
            return JSONResponse({"status": "accepted"})

        @app.post("/api/guidance")
        async def guidance_api(request: Request) -> JSONResponse:
            """Submit mid-run guidance text to the running workflow (issue #400).

            Body: ``{"text": str}``. Applied at the next step boundary
            (``_drain_pending_guidance``), or immediately if an agent is
            currently paused (the fourth wait-arm in ``_handle_web_pause``).

            When the ``CONDUCTOR_GATE_TOKEN`` environment variable is set,
            the request must carry a matching token in the
            ``Authorization: Bearer <token>`` header — the same check as
            ``POST /api/gate-respond``.
            """
            try:
                body = await request.json()
            except (json.JSONDecodeError, UnicodeDecodeError):
                return JSONResponse({"error": "Invalid JSON body"}, status_code=422)
            if not isinstance(body, dict):
                return JSONResponse(
                    {"error": "Request body must be a JSON object"}, status_code=422
                )

            if not self._gate_token_ok(request.headers.get("authorization")):
                return JSONResponse({"error": "Invalid or missing token"}, status_code=403)

            # A completed run has nobody left to read the guidance — accepting
            # it here would silently discard text the user believes was heard.
            if self._workflow_completed:
                return JSONResponse({"error": "Workflow has already completed"}, status_code=409)

            text = body.get("text")
            if not isinstance(text, str):
                return JSONResponse(
                    {"error": "Missing or non-string required field: text"}, status_code=422
                )
            try:
                text = validate_guidance_text(text)
            except ValueError as e:
                return JSONResponse({"error": str(e)}, status_code=422)

            if self._guidance_sink is not None:
                pending = self._guidance_sink(text)
            else:
                # Startup race: the engine hasn't bound the sink yet. Queue
                # it — set_guidance_sink drains this the moment it binds.
                self._pending_guidance.append(text)
                pending = len(self._pending_guidance)

            # This is the first place the dashboard *produces* an event
            # rather than merely reacting to one — it lands in
            # _event_history via _on_event's normal subscription, and in the
            # JSONL log.
            import time as _time

            self._emitter.emit(
                WorkflowEvent(
                    type="guidance_received",
                    timestamp=_time.time(),
                    data={"text": text, "pending": pending},
                )
            )
            return JSONResponse(
                {"status": "accepted", "pending": pending, "paused": self._agent_paused}
            )

        @app.get("/api/files/{file_path:path}")
        async def get_file(file_path: str) -> JSONResponse:
            """Serve a local file relative to the workflow root directory.

            Used by the web dashboard to render files linked in human gate
            Markdown prompts (e.g. ``[plan](./plans/design.md)``).

            Security: rejects absolute paths, path traversal, disallowed
            extensions, and files larger than 1 MB.
            """
            if self._workflow_root is None:
                return JSONResponse(
                    {"error": "No workflow root configured"},
                    status_code=404,
                )

            # Reject absolute, drive-qualified, UNC, and scheme-prefixed paths
            if (
                "://" in file_path
                or PurePosixPath(file_path).is_absolute()
                or PureWindowsPath(file_path).is_absolute()
            ):
                return JSONResponse(
                    {"error": "Absolute paths are not allowed"},
                    status_code=403,
                )

            try:
                target = (self._workflow_root / file_path).resolve(strict=True)
            except (OSError, ValueError):
                return JSONResponse({"error": "File not found"}, status_code=404)

            # Containment check — target must be inside workflow root
            try:
                target.relative_to(self._workflow_root)
            except ValueError:
                return JSONResponse(
                    {"error": "Access denied — path outside workflow directory"},
                    status_code=403,
                )

            # Extension allowlist
            if target.suffix.lower() not in LINKABLE_EXTENSIONS:
                return JSONResponse(
                    {"error": f"File type '{target.suffix}' is not supported"},
                    status_code=403,
                )

            # Size check
            file_size = target.stat().st_size
            if file_size > _FILE_MAX_SIZE:
                return JSONResponse(
                    {"error": f"File too large ({file_size:,} bytes, max {_FILE_MAX_SIZE:,})"},
                    status_code=413,
                )

            # Read as text
            try:
                content = target.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError) as e:
                return JSONResponse(
                    {"error": f"Cannot read file: {e}"},
                    status_code=422,
                )

            rel_path = str(target.relative_to(self._workflow_root)).replace("\\", "/")
            return JSONResponse(
                {
                    "path": rel_path,
                    "content": content,
                    "size": file_size,
                    "extension": target.suffix.lower(),
                }
            )

        @app.websocket("/ws")
        async def websocket_endpoint(ws: WebSocket) -> None:
            await ws.accept()
            self._connections.add(ws)
            self._register_client(ws)
            self._disconnect_event.clear()
            # Cancel any pending grace timer on new connection
            if self._grace_task is not None:
                self._grace_task.cancel()
                self._grace_task = None
            try:
                while True:
                    # Read messages from client (keep-alive pings or gate responses)
                    raw = await ws.receive_text()
                    try:
                        msg = json.loads(raw)
                        if isinstance(msg, dict) and msg.get("type") == "gate_response":
                            # The WebSocket handshake already authenticated
                            # this connection (OriginHostGuard checks the
                            # token before accept()), so only validation and
                            # the claim are needed here.
                            outcome = self.submit_gate_response(msg)
                            if not outcome.accepted:
                                logger.warning("Rejecting WS gate_response: %s", outcome.error)
                                # Tell this client why, scoped to its prompt,
                                # instead of leaving it believing it answered.
                                self._enqueue_for_client(
                                    ws,
                                    {
                                        "type": "gate_response_rejected",
                                        "timestamp": time.time(),
                                        "data": {
                                            "agent_name": msg.get("agent_name"),
                                            "prompt_id": msg.get("prompt_id"),
                                            "error": outcome.error,
                                            "status": outcome.status,
                                        },
                                    },
                                )
                        elif isinstance(msg, dict) and msg.get("type") in (
                            "dialog_message",
                            "dialog_decline",
                        ):
                            self._dialog_response_queue.put_nowait(msg)
                        elif (
                            isinstance(msg, dict) and msg.get("type") == "iteration_limit_response"
                        ):
                            self._iteration_limit_response_queue.put_nowait(msg)
                    except (json.JSONDecodeError, TypeError):
                        pass  # Ignore non-JSON messages (keep-alive pings)
            except WebSocketDisconnect:
                pass
            finally:
                self._drop_client(ws)

        # Mount static assets (Vite build output: hashed JS/CSS bundles)
        assets_dir = _STATIC_DIR / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        return app

    # ------------------------------------------------------------------
    # Event subscriber callback (sync — called from emitter)
    # ------------------------------------------------------------------

    def _on_event(self, event: WorkflowEvent) -> None:
        """Handle an event from the emitter.

        Serializes the event, appends to history, and enqueues for
        broadcast.  Safe to call from the same OS thread as the
        asyncio event loop (``put_nowait``).

        .. note::
            ``put_nowait()`` is not thread-safe across OS threads. In the
            current single-threaded asyncio architecture this is fine. If
            real OS threads are introduced, switch to
            ``loop.call_soon_threadsafe(queue.put_nowait, event_dict)``.
        """
        event_dict = event.to_dict()
        self._record_history(event_dict)
        self._queue.put_nowait(event_dict)

        # Track paused-ness so POST /api/guidance can report whether a
        # submission resumed a paused agent or is merely queued (issue #400).
        if event.type == "agent_paused":
            self._agent_paused = True
        elif event.type == "agent_resumed":
            self._agent_paused = False

        # Also arm the grace timer here (not only from the WebSocket-disconnect
        # paths) so an unwatched run — zero clients ever connected — still
        # shuts down instead of blocking forever in
        # ``wait_for_clients_disconnect()`` (issue #318). See ``_is_root_event``
        # and ``_maybe_start_grace_timer`` for the gating/no-op details.
        is_terminal_event = event.type in ("workflow_completed", "workflow_failed")
        if is_terminal_event and self._is_root_event(event_dict):
            self._workflow_completed = True
            self._maybe_start_grace_timer()
        elif event.type == "run_continued" and self._is_root_event(event_dict):
            # A continuation is never terminal: the same run keeps going, so it
            # must not leave the --web-bg shutdown countdown armed.
            self._workflow_completed = False
            self._agent_paused = False
            if self._grace_task is not None and not self._bg_event.is_set():
                self._grace_task.cancel()
                self._grace_task = None

    # ------------------------------------------------------------------
    # Generation-bounded live history
    # ------------------------------------------------------------------

    def _record_history(self, event_dict: dict[str, Any]) -> None:
        """Append one event to the live history, applying generation retention.

        The first root ``workflow_started`` becomes the run's immutable
        bootstrap (topology and identity). A root ``run_continued`` marker
        starts a new generation: everything older than it, except the
        bootstrap, is dropped, so late joiners and reconnecting clients get
        the bootstrap, the latest marker (lifetime accounting baseline) and
        the current generation's events.
        """
        new_generation = event_generation(event_dict)
        if new_generation > self._generation:
            self._generation = new_generation
        event_type = event_dict.get("type")
        if (
            event_type == "workflow_started"
            and self._bootstrap_event is None
            and self._is_root_event(event_dict)
        ):
            self._bootstrap_event = event_dict
        if event_type == "run_continued" and self._is_root_event(event_dict):
            kept: list[dict[str, Any]] = []
            if self._bootstrap_event is not None:
                kept.append(self._bootstrap_event)
            for existing in self._event_history:
                if existing is self._bootstrap_event or existing.get("type") == "run_continued":
                    continue
                if event_generation(existing) >= new_generation:
                    kept.append(existing)
            kept.append(event_dict)
            self._event_history = kept
            return
        self._event_history.append(event_dict)

    @property
    def generation(self) -> int:
        """Current continue-as-new generation of the run (1 until a continuation)."""
        return self._generation

    def set_event_log_path(self, path: Path | None) -> None:
        """Point ``GET /api/logs`` at the run's JSONL event archive.

        Optional: without it the archive path is taken from the root
        ``workflow_started`` event's ``log_file``. When neither names a regular
        file the download falls back to the in-memory (current-generation)
        history.

        Args:
            path: The ``EventLogSubscriber`` path, or None to clear it.
        """
        self._event_log_path = path

    def _archive_path(self) -> Path | None:
        """Return the JSONL archive to stream for downloads, if one exists."""
        candidate = self._event_log_path
        if candidate is None and self._bootstrap_event is not None:
            data = self._bootstrap_event.get("data")
            log_file = data.get("log_file") if isinstance(data, dict) else None
            if isinstance(log_file, str) and log_file:
                candidate = Path(log_file)
        if candidate is None:
            return None
        try:
            return candidate if candidate.is_file() else None
        except OSError:
            return None

    def _iter_archive_json(self, path: Path, size: int) -> Iterator[bytes]:
        """Stream the archive as one JSON array, in bounded chunks.

        Reads only up to *size* (the file size when the request arrived) so a
        line the engine is still appending is never emitted half-written.
        Each event's data passes through the run redactor, as replay seeding
        does, because pre-redaction logs are never rewritten on disk.
        """
        errors: list[str] = []
        buffer: list[bytes] = [b"["]
        buffered = 1
        first = True
        try:
            for event_dict in iter_events(path, max_bytes=size, errors=errors):
                encoded = json.dumps(self._scrub_replay_event(event_dict)).encode("utf-8")
                piece = encoded if first else b",\n" + encoded
                first = False
                buffer.append(piece)
                buffered += len(piece)
                if buffered >= _LOG_STREAM_CHUNK_BYTES:
                    yield b"".join(buffer)
                    buffer, buffered = [], 0
        except OSError as exc:
            logger.warning("Event log archive %s became unreadable mid-download: %s", path, exc)
        if errors:
            logger.warning("Skipped %d malformed line(s) streaming %s", len(errors), path)
        buffer.append(b"]")
        yield b"".join(buffer)

    # ------------------------------------------------------------------
    # Replay support (used by ``resume_workflow_async``)
    # ------------------------------------------------------------------

    # Root-level lifecycle events that must be dropped on replay:
    # - ``workflow_started`` is reconstructed from the *current* YAML by
    #   the CLI (via :meth:`WorkflowEngine.build_workflow_started_data`)
    #   and prepended to ``_event_history`` *before* replay; replaying
    #   the stale original here would double-increment frontend
    #   ``wfDepth`` and visualise stale topology.
    # - ``workflow_completed`` / ``workflow_failed`` from the original run
    #   would make the dashboard appear finished before the resumed agent
    #   starts.
    # - ``checkpoint_saved`` from the original run is stale — a fresh one
    #   will be written if the resumed run also fails.
    #
    # Subworkflow-level events of the same types (identified by a
    # non-empty ``data.subworkflow_path`` set by ``WorkflowEngine._emit``)
    # are preserved so frontend ``wfDepth`` and per-context state remain
    # balanced.
    _REPLAY_ROOT_SKIP_TYPES = frozenset(
        {
            "workflow_started",
            "workflow_completed",
            "workflow_failed",
            "checkpoint_saved",
            "checkpoint_save_failed",
        }
    )

    # Interaction events that must be dropped on replay *at every depth*.
    #
    # Each of these sets a global "the engine is blocked waiting for you to
    # click something" flag in the frontend store (``isPaused``,
    # ``iterationLimitGate``, ``activeDialog``), and each is cleared only by
    # its counterpart event — plus, for ``isPaused`` / ``iterationLimitGate``
    # only, a root ``workflow_completed`` / ``workflow_failed``. All of those
    # are either absent from a killed run's log or filtered by
    # ``_REPLAY_ROOT_SKIP_TYPES`` above. Replaying the opening half therefore
    # latches the flag on for the whole resumed run: the dashboard shows
    # Resume/Kill (or the iteration-limit modal, or a dead dialog-engagement
    # prompt) for a pause that never happened in this run. Those buttons drive
    # the *live* resumed engine, so the header swapping Stop out for Resume/
    # Kill hides the only graceful stop behind a Kill that hard-stops a
    # healthy workflow (issue #373).
    #
    # Unlike ``_REPLAY_ROOT_SKIP_TYPES`` these are filtered regardless of
    # ``subworkflow_path``: the control channel is the root dashboard's
    # ``resume_event`` / ``kill_event`` / gate id no matter which engine
    # emitted the event, so depth is irrelevant — and their store handlers
    # resolve nodes via ``ensureNode(state.nodes, ...)`` rather than
    # ``activeTarget``, so a subworkflow-stamped one would also fabricate an
    # orphan node in the root DAG. Any pause, gate, or dialog the resumed run
    # genuinely re-enters emits its own fresh event.
    _REPLAY_INTERACTIVE_SKIP_TYPES = frozenset(
        {
            "agent_paused",
            "agent_resumed",
            "iteration_limit_reached",
            "iteration_limit_resolved",
            "dialog_started",
            "dialog_completed",
            # ``guidance_received`` is the opening half of a pair whose closer
            # is ``guidance_applied`` (issue #400) — a submission still
            # pending when the original run died would otherwise replay as a
            # phantom "pending" entry forever. ``guidance_applied`` is
            # deliberately NOT filtered: ``WorkflowContext.from_dict``
            # restores ``user_guidance``, so that guidance really is still in
            # effect on the resumed run and must stay listed.
            "guidance_received",
        }
    )

    @staticmethod
    def _is_root_event(event_dict: dict[str, Any]) -> bool:
        """Return True when *event_dict* came from the root engine.

        Sub-engine events are stamped with a non-empty ``subworkflow_path``
        list by :meth:`WorkflowEngine._emit`; root events have no such
        stamp (preserving legacy event shape).
        """
        data = event_dict.get("data") or {}
        sub_path = data.get("subworkflow_path") if isinstance(data, dict) else None
        return not (isinstance(sub_path, list) and len(sub_path) > 0)

    def prepend_workflow_started(self, data: dict[str, Any]) -> None:
        """Insert a ``workflow_started`` event at the head of ``_event_history``.

        Used by ``resume_workflow_async`` so the dashboard has correct
        topology (agents, parallel groups, for-each groups, routes) before
        any replayed historical events — without it, the frontend creates
        orphan nodes from ``agent_started``/``parallel_agent_completed``
        replays that arrive before topology is set up. Must be called
        before :meth:`start` so the seeded event is observed by every
        client via ``GET /api/state``.

        Args:
            data: Event payload (matches ``WorkflowEngine.build_workflow_started_data()``).
        """
        if self._serve_task is not None:
            logger.warning(
                "prepend_workflow_started called after dashboard.start(); "
                "already-connected clients may see inconsistent history."
            )
        import time as _time

        event_dict = {"type": "workflow_started", "timestamp": _time.time(), "data": data}
        self._event_history.insert(0, event_dict)
        self._bootstrap_event = event_dict
        new_generation = event_generation(event_dict)
        if new_generation > self._generation:
            self._generation = new_generation

    def seed_accounting(self, lifetime_usage: dict[str, Any], *, generation: int) -> None:
        """Replace replay-derived totals without changing reconstructed node state.

        Call after historical replay and before starting live delivery.
        """
        import time

        self._record_history(
            self._scrub_replay_event(
                {
                    "type": "accounting_restored",
                    "timestamp": time.time(),
                    "data": {"generation": generation, "lifetime_usage": lifetime_usage},
                }
            )
        )

    def replay_events_from_jsonl(
        self,
        path: Path,
        *,
        generation: int | None = None,
        until_timestamp: float | None = None,
        checkpoint_path: Path | None = None,
    ) -> int:
        """Seed the dashboard's history from an existing JSONL event log.

        Used by ``resume_workflow_async`` so the dashboard can display
        the timeline of agents that completed before the checkpoint
        was written.

        Events are appended directly to ``_event_history`` — they are
        **not** enqueued on ``_queue``. Late-joining clients pick up the
        historical events via ``GET /api/state`` and the WebSocket
        replay loop, both of which iterate ``_event_history``. Callers
        should invoke this method **before** :meth:`start` so the very
        first ``/api/state`` request returns the populated history.

        The log is read line by line. Root-level lifecycle events listed in
        ``_REPLAY_ROOT_SKIP_TYPES`` are filtered out, as are the
        interaction events listed in ``_REPLAY_INTERACTIVE_SKIP_TYPES``
        (at every depth) — see the comments on those constants for the
        rationale. A root ``run_continued`` marker applies the same
        generation retention as live events, so an unfiltered multi-generation
        log still seeds only its last generation.

        Args:
            path: Path to the original JSONL log file.
            generation: Replay only events of this continue-as-new generation
                (an event without ``data.generation`` is generation 1).
            until_timestamp: Skip events stamped after this Unix time, e.g. the
                checkpoint's creation time, so work the checkpoint does not
                contain is not shown as done.
            checkpoint_path: Only the root ``run_continued`` marker naming this
                checkpoint may bypass ``until_timestamp``.

        Returns:
            Number of events appended to ``_event_history``.
        """
        if self._serve_task is not None:
            logger.warning(
                "replay_events_from_jsonl called after dashboard.start(); "
                "already-connected clients will not receive the replayed events."
            )
        if not path.exists():
            logger.warning("Replay log path does not exist: %s", path)
            return 0
        if not path.is_file():
            logger.warning("Replay log path is not a regular file: %s", path)
            return 0

        errors: list[str] = []
        count = 0
        try:
            for event_dict in iter_events(path, errors=errors):
                if generation is not None and event_generation(event_dict) != generation:
                    continue
                marker_path = (event_dict.get("data") or {}).get("checkpoint_path")
                # The selected boundary's marker is emitted just after its checkpoint.
                is_own_marker = (
                    generation is not None
                    and event_dict.get("type") == "run_continued"
                    and self._is_root_event(event_dict)
                    and checkpoint_path is not None
                    and isinstance(marker_path, str)
                    and bool(marker_path)
                    and Path(marker_path).resolve() == checkpoint_path.resolve()
                )
                if until_timestamp is not None and not is_own_marker:
                    timestamp = event_dict.get("timestamp")
                    if isinstance(timestamp, (int, float)) and timestamp > until_timestamp:
                        continue
                event_type = event_dict.get("type")
                if isinstance(event_type, str):
                    if event_type in self._REPLAY_INTERACTIVE_SKIP_TYPES:
                        continue
                    if event_type in self._REPLAY_ROOT_SKIP_TYPES and self._is_root_event(
                        event_dict
                    ):
                        continue
                if event_type == "run_continued" and self._is_root_event(event_dict):
                    # The marker restarts retention, so only events after it count.
                    count = 0
                self._record_history(self._scrub_replay_event(event_dict))
                count += 1
        except OSError as exc:
            logger.warning("Failed to load replay log %s: %s", path, exc)
            return count
        if errors:
            logger.warning("Skipped %d malformed line(s) in %s", len(errors), path)

        logger.info("Replayed %d events from %s", count, path)
        return count

    def replay_synthetic_from_context(
        self,
        context: Any,
        config: Any,
        checkpoint_timestamp: float | None = None,
    ) -> int:
        """Seed the dashboard's history from restored workflow context.

        Fallback used when no JSONL event log is available (older
        checkpoints, deleted log files). Emits minimal
        ``*_started`` / ``*_completed`` pairs per entry in
        ``context.execution_history`` so prior nodes at least appear in
        the DAG with their final outputs.

        Like :meth:`replay_events_from_jsonl`, this method appends
        directly to ``_event_history`` and should be invoked **before**
        :meth:`start`.

        Args:
            context: A ``WorkflowContext`` restored from the checkpoint.
            config: The workflow ``WorkflowConfig`` for node-type lookup.
            checkpoint_timestamp: Unix timestamp to use for synthetic
                event timestamps. Defaults to ``time.time()`` if None.

        Returns:
            Number of events appended to ``_event_history``.
        """
        if self._serve_task is not None:
            logger.warning(
                "replay_synthetic_from_context called after dashboard.start(); "
                "already-connected clients will not receive the replayed events."
            )
        import time as _time

        ts = checkpoint_timestamp if checkpoint_timestamp is not None else _time.time()

        agent_defs = {a.name: a for a in (config.agents or [])}
        parallel_groups = {g.name: g for g in (config.parallel or [])}
        for_each_groups = {g.name: g for g in (config.for_each or [])}

        execution_history = list(getattr(context, "execution_history", []) or [])
        agent_outputs = getattr(context, "agent_outputs", {}) or {}
        agent_errors = getattr(context, "agent_errors", {}) or {}
        # The context keeps only each step's latest outcome. A step whose
        # latest visit was a handled failure replays as one failed visit;
        # earlier visits of it are skipped rather than invented.
        failed_last_visit = {
            name: len(execution_history) - 1 - execution_history[::-1].index(name)
            for name in agent_errors
            if name in execution_history and name not in agent_outputs
        }

        count = 0
        for position, name in enumerate(execution_history):
            if name in failed_last_visit:
                if position != failed_last_visit[name]:
                    continue
                events = self._synth_handled_failure(name, agent_defs.get(name), agent_errors[name])
                for event_type, event_data in events:
                    self._event_history.append(
                        {
                            "type": event_type,
                            "timestamp": ts,
                            "data": self._scrub_replay_payload(event_data),
                        }
                    )
                count += len(events)
                continue
            output = agent_outputs.get(name, {})
            if name in parallel_groups:
                events = self._synth_parallel(name, parallel_groups[name], output, agent_defs)
            elif name in for_each_groups:
                events = self._synth_for_each(name, for_each_groups[name], output)
            else:
                started_type, started_data, completed_type, completed_data = (
                    self._synth_agent_or_script(name, agent_defs.get(name), output)
                )
                events = [(started_type, started_data), (completed_type, completed_data)]

            for event_type, event_data in events:
                self._event_history.append(
                    {
                        "type": event_type,
                        "timestamp": ts,
                        "data": self._scrub_replay_payload(event_data),
                    }
                )
            count += len(events)

        logger.info(
            "Synthesized %d replay events from %d history entries",
            count,
            len(execution_history),
        )
        return count

    @staticmethod
    def _synth_handled_failure(
        name: str, agent_def: Any, error: Any
    ) -> list[tuple[str, dict[str, Any]]]:
        """Build synthetic replay events for a step whose latest visit failed and was handled.

        Emits ``agent_failed`` (never a successful completion with an empty
        output) plus the failure route, so the workflow itself is not shown
        as failed.
        """
        error_dict = error if isinstance(error, dict) else {}
        on_failure = getattr(agent_def, "on_failure", None)
        failed: dict[str, Any] = {
            "agent_name": name,
            "elapsed": 0.0,
            "error_type": "AgentFailure",
            "message": str(error_dict.get("message", "")),
            "handled": True,
            "error_kind": error_dict.get("kind"),
            "synthetic": True,
        }
        started = {
            "agent_name": name,
            "iteration": 1,
            "agent_type": getattr(agent_def, "type", None) or "agent",
            "synthetic": True,
        }
        events: list[tuple[str, dict[str, Any]]] = [("agent_started", started)]
        if on_failure is not None:
            failed["on_failure"] = on_failure.to
        events.append(("agent_failed", failed))
        if on_failure is not None:
            route = {
                "from_agent": name,
                "to_agent": on_failure.to,
                "on_failure": True,
                "synthetic": True,
            }
            events.append(("route_taken", route))
        return events

    @staticmethod
    def _synth_parallel(
        name: str, pg: Any, output: Any, agent_defs: dict[str, Any]
    ) -> list[tuple[str, dict[str, Any]]]:
        """Build synthetic replay events for a parallel group.

        The frontend renders ``parallel_completed`` as failed unless
        ``failure_count === 0`` (workflow-store.ts), so always emit
        zeros — we can't know the original counts from the restored
        context, but assuming success is the closest match to "the engine
        kept going past this group".

        ``type: mcp`` members need the member step types (``agent_defs``):
        their saved outputs are full result envelopes, and live execution
        deliberately never publishes argument/result values — so a replay
        that dropped them into the aggregate ``parallel_completed.outputs``
        would expose exactly what the live path excludes. MCP members are
        instead stripped from the aggregate and replayed as metadata-only
        ``mcp_started``/``mcp_completed`` pairs (via the shared
        :meth:`_synth_agent_or_script` shape, tagged with ``group_name``)
        plus the LLM-less ``parallel_agent_completed`` the live engine
        emits for them.
        """
        agents = list(getattr(pg, "agents", []) or [])
        output_dict = output if isinstance(output, dict) else {}
        member_outputs = output_dict.get("outputs")
        if not isinstance(member_outputs, dict):
            member_outputs = {}
        events: list[tuple[str, dict[str, Any]]] = [
            (
                "parallel_started",
                {
                    "group_name": name,
                    "agents": agents,
                    "synthetic": True,
                },
            ),
        ]
        stripped_outputs: dict[str, Any] = {}
        for member_name, member_output in member_outputs.items():
            member_def = agent_defs.get(member_name)
            if getattr(member_def, "type", None) == "mcp":
                started_data, completed_data = WebDashboard._synth_mcp_pair(
                    member_name, member_def, member_output
                )
                started_data["group_name"] = name
                completed_data["group_name"] = name
                events.append(("mcp_started", started_data))
                events.append(("mcp_completed", completed_data))
                # Mirror the live engine's LLM-less member completion (no
                # `output` field — the no-values policy for step events).
                events.append(
                    (
                        "parallel_agent_completed",
                        {
                            "group_name": name,
                            "agent_name": member_name,
                            "elapsed": 0.0,
                            "model": "",
                            "tokens": 0,
                            "cost_usd": 0.0,
                            "context_window_used": 0,
                            "context_window_max": None,
                            "agent_type": "mcp",
                            "synthetic": True,
                        },
                    )
                )
            else:
                stripped_outputs[member_name] = member_output
        aggregate = {**output_dict, "outputs": stripped_outputs}
        events.append(
            (
                "parallel_completed",
                {
                    "group_name": name,
                    "outputs": aggregate,
                    "success_count": len(agents),
                    "failure_count": 0,
                    "elapsed": 0.0,
                    "synthetic": True,
                },
            )
        )
        return events

    @staticmethod
    def _synth_for_each(name: str, fg: Any, output: Any) -> list[tuple[str, dict[str, Any]]]:
        """Build synthetic replay events for a for-each group.

        The engine stores for-each output as
        ``{"outputs": <list-or-dict>, "errors": {...}, "count": N}`` (see
        ``WorkflowEngine._execute_for_each_group``). Use the authoritative
        ``count`` field when present; only fall back to ``len(outputs)``
        when that field is missing. Naïve ``output.get("outputs") or ...``
        would treat an empty list as missing and use the wrapper dict's
        key count (3) as the item count.

        A group whose inline agent is a ``type: mcp`` step stores one full
        result envelope per item; live execution never publishes those
        values, so the envelopes are stripped from the aggregate and each
        item is replayed as the metadata-only event sequence the live
        engine emits (``for_each_item_started`` -> ``mcp_started`` ->
        ``mcp_completed`` -> ``for_each_item_completed`` without
        ``output``).
        """
        output_dict = output if isinstance(output, dict) else {}
        item_count = 0
        if isinstance(output_dict.get("count"), int):
            item_count = output_dict["count"]
        elif isinstance(output_dict.get("outputs"), (list, dict)):
            item_count = len(output_dict["outputs"])
        events: list[tuple[str, dict[str, Any]]] = [
            ("for_each_started", {"group_name": name, "synthetic": True}),
        ]

        aggregate = output_dict
        agent_def = getattr(fg, "agent", None)
        if getattr(agent_def, "type", None) == "mcp":
            raw_outputs = output_dict.get("outputs")
            items: list[tuple[str, int, Any]] = []
            if isinstance(raw_outputs, dict):
                items = [
                    (str(key), index, env) for index, (key, env) in enumerate(raw_outputs.items())
                ]
            elif isinstance(raw_outputs, list):
                items = [(str(index), index, env) for index, env in enumerate(raw_outputs)]
            for item_key, index, envelope in items:
                events.append(
                    (
                        "for_each_item_started",
                        {
                            "group_name": name,
                            "item_key": item_key,
                            "index": index,
                            "synthetic": True,
                        },
                    )
                )
                started_data, completed_data = WebDashboard._synth_mcp_pair(
                    getattr(agent_def, "name", name), agent_def, envelope
                )
                started_data["group_name"] = name
                started_data["item_key"] = item_key
                completed_data["group_name"] = name
                completed_data["item_key"] = item_key
                events.append(("mcp_started", started_data))
                events.append(("mcp_completed", completed_data))
                # Deliberate divergence from the set-step branch, matching
                # live: no `output` field on the item completion.
                events.append(
                    (
                        "for_each_item_completed",
                        {
                            "group_name": name,
                            "item_key": item_key,
                            "elapsed": 0.0,
                            "tokens": 0,
                            "cost_usd": 0.0,
                            "synthetic": True,
                        },
                    )
                )
            # Strip the per-item envelopes from the aggregate: they are
            # result values the live event stream deliberately excludes.
            aggregate = {
                **output_dict,
                "outputs": {} if isinstance(raw_outputs, dict) else [],
            }

        events.append(
            (
                "for_each_completed",
                {
                    "group_name": name,
                    "outputs": aggregate,
                    "item_count": item_count,
                    "success_count": item_count,
                    "failure_count": 0,
                    "elapsed": 0.0,
                    "synthetic": True,
                },
            )
        )
        return events

    @staticmethod
    def _synth_mcp_pair(
        name: str, agent_def: Any, output: Any
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        """Build the metadata-only (mcp_started, mcp_completed) data payloads.

        Shared by the standalone branch of :meth:`_synth_agent_or_script`
        and the group syntheses (which add ``group_name`` / ``item_key``
        themselves). Mirrors the live runtime's mcp payload shape so
        synthetic replays render identically to live runs. The result size
        is measured by the same helper the engine emitter uses.

        Truncation markers are NEVER republished from a stored envelope.
        ``truncated`` / ``spill_path`` on a content block are trustworthy
        only on the live path, where
        :meth:`conductor.mcp.manager.MCPManager.call_tool_structured` strips
        server-supplied fields of those names at ingestion before its own
        truncation pass sets them. A checkpoint may have been written before
        that stripping existed, so a stored ``spill_path`` can be a
        server-supplied string — republishing it would present
        server-controlled data as Conductor-generated metadata. Synthetic
        events therefore report no truncation; the stored envelope itself
        stays intact in the workflow context for routing and templates.
        """
        from conductor.executor.mcp_step import mcp_result_bytes

        server = getattr(agent_def, "server", None)
        tool = getattr(agent_def, "tool", None)
        arguments = getattr(agent_def, "arguments", None)
        output_dict = output if isinstance(output, dict) else {}
        content = output_dict.get("content")
        started_data: dict[str, Any] = {
            "agent_name": name,
            "iteration": 1,
            "server": server,
            "tool": tool,
            "argument_keys": sorted(arguments.keys()) if isinstance(arguments, dict) else [],
            "synthetic": True,
        }
        completed_data: dict[str, Any] = {
            "agent_name": name,
            "elapsed": 0.0,
            "server": server,
            "tool": tool,
            "is_error": output_dict.get("is_error", False),
            "result_bytes": mcp_result_bytes(content, output_dict.get("structured")),
            "truncated": False,
            "spill_path": None,
            "synthetic": True,
        }
        return started_data, completed_data

    @staticmethod
    def _synth_agent_or_script(
        name: str, agent_def: Any, output: Any
    ) -> tuple[str, dict[str, Any], str, dict[str, Any]]:
        """Build synthetic (started, completed) event payloads for an agent/script/wait."""
        agent_type = getattr(agent_def, "type", None) or "agent"
        output_dict = output if isinstance(output, dict) else {}

        if agent_type == "script":
            started_data: dict[str, Any] = {
                "agent_name": name,
                "iteration": 1,
                "synthetic": True,
            }
            completed_data: dict[str, Any] = {
                "agent_name": name,
                "elapsed": 0.0,
                "stdout": output_dict.get("stdout", ""),
                "stderr": output_dict.get("stderr", ""),
                "exit_code": output_dict.get("exit_code", 0),
                "synthetic": True,
            }
            return "script_started", started_data, "script_completed", completed_data

        if agent_type == "wait":
            waited = output_dict.get("waited_seconds", 0.0)
            started_data = {
                "agent_name": name,
                "iteration": 1,
                "duration_seconds": waited,
                "reason": getattr(agent_def, "reason", None),
                "synthetic": True,
            }
            completed_data = {
                "agent_name": name,
                "elapsed": waited,
                "waited_seconds": waited,
                "requested_seconds": waited,
                "reason": getattr(agent_def, "reason", None),
                "interrupted": False,
                "synthetic": True,
            }
            return "wait_started", started_data, "wait_completed", completed_data

        if agent_type == "set":
            # Mirror the live runtime's set_completed payload shape so
            # synthetic replays render identically to live runs. Reuse
            # render_set_value_repr to keep the 512-char truncation marker
            # in sync with the engine emitter.
            from conductor.executor.set_step import render_set_value_repr

            declared_type = getattr(agent_def, "output_type", None) or "auto"
            started_data = {
                "agent_name": name,
                "iteration": 1,
                "synthetic": True,
            }
            completed_data = {
                "agent_name": name,
                "elapsed": 0.0,
                "output_type": declared_type,
                "output_keys": sorted(output_dict.keys()) if output_dict else [],
                "value_repr": render_set_value_repr(output),
                "synthetic": True,
            }
            return "set_started", started_data, "set_completed", completed_data

        if agent_type == "mcp":
            # Shared metadata-only shape with the group syntheses — the
            # result-size measurement and the trusted truncation markers
            # must not drift between live, standalone replay, and group
            # replay (see _synth_mcp_pair).
            started_data, completed_data = WebDashboard._synth_mcp_pair(name, agent_def, output)
            return "mcp_started", started_data, "mcp_completed", completed_data

        started_data = {
            "agent_name": name,
            "iteration": 1,
            "agent_type": agent_type,
            "synthetic": True,
        }
        completed_data = {
            "agent_name": name,
            "elapsed": 0.0,
            "model": "",
            "tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "cost_usd": 0.0,
            "output": output,
            "output_keys": list(output_dict.keys()),
            "synthetic": True,
        }
        if agent_type in ("human_gate", "questions") and output_dict.get("resolved_by") in (
            "human",
            "timeout",
        ):
            # Timeout provenance survives reconstruction without an event log.
            completed_data["resolved_by"] = output_dict["resolved_by"]
        return "agent_started", started_data, "agent_completed", completed_data

    # ------------------------------------------------------------------
    # Async broadcaster
    # ------------------------------------------------------------------

    async def _broadcaster(self) -> None:
        """Fan events out from the shared queue to every client's own send queue."""
        while True:
            event_dict = await self._queue.get()
            for ws in list(self._connections):
                self._enqueue_for_client(ws, event_dict)

    def _register_client(self, ws: WebSocket) -> asyncio.Queue[dict[str, Any]]:
        """Create *ws*'s bounded send queue and the task that drains it."""
        queue = self._client_queues.get(ws)
        if queue is not None:
            return queue
        queue = asyncio.Queue(maxsize=self._client_queue_max)
        self._client_queues[ws] = queue
        self._client_tasks[ws] = asyncio.create_task(self._client_sender(ws, queue))
        return queue

    def _enqueue_for_client(self, ws: WebSocket, event_dict: dict[str, Any]) -> None:
        """Queue one event for *ws*, disconnecting it if its backlog is full.

        Dropping events for a lagging client would silently lose lifecycle
        state (a missed ``run_continued`` or ``workflow_completed`` leaves the
        page wrong forever). Closing it instead makes the browser reconnect and
        re-seed from ``GET /api/state``, which is always current.
        """
        queue = self._client_queues.get(ws)
        if queue is None:
            queue = self._register_client(ws)
        try:
            queue.put_nowait(event_dict)
        except asyncio.QueueFull:
            logger.warning(
                "Dashboard client fell %d events behind; disconnecting it so it "
                "reconnects with a fresh snapshot",
                queue.maxsize,
            )
            self._drop_client(
                ws,
                close_code=_SLOW_CLIENT_CLOSE_CODE,
                reason="client fell behind; reconnect for a fresh snapshot",
            )

    async def _client_sender(self, ws: WebSocket, queue: asyncio.Queue[dict[str, Any]]) -> None:
        """Send *ws*'s queued events in order until it fails or is dropped."""
        while True:
            event_dict = await queue.get()
            try:
                await ws.send_json(event_dict)
            except Exception as exc:
                logger.debug("Dropping dashboard client after failed send: %s", exc)
                self._drop_client(ws)
                return

    def _drop_client(
        self, ws: WebSocket, *, close_code: int | None = None, reason: str = ""
    ) -> None:
        """Forget *ws*, stop its sender and optionally close the socket."""
        self._connections.discard(ws)
        self._client_queues.pop(ws, None)
        task = self._client_tasks.pop(ws, None)
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        if close_code is not None:
            closing = asyncio.create_task(self._close_quietly(ws, close_code, reason))
            self._closing_tasks.add(closing)
            closing.add_done_callback(self._closing_tasks.discard)
        if not self._connections:
            self._disconnect_event.set()
        self._maybe_start_grace_timer()

    @staticmethod
    async def _close_quietly(ws: WebSocket, code: int, reason: str) -> None:
        """Close *ws*, ignoring a peer that is already gone or not reading."""
        with contextlib.suppress(Exception):
            await asyncio.wait_for(ws.close(code=code, reason=reason), timeout=5)

    # ------------------------------------------------------------------
    # Gate response channel (web client → engine)
    # ------------------------------------------------------------------

    def has_connections(self) -> bool:
        """Check if any WebSocket clients are connected.

        Returns:
            True if at least one web client is connected.
        """
        return len(self._connections) > 0

    def _gate_token_ok(self, auth_header: str | None) -> bool:
        """Return True if the presented token matches the resolved gate token.

        The header must be ``Authorization: Bearer <token>`` matching the
        resolved token (``CONDUCTOR_GATE_TOKEN`` if set, else the per-run
        minted token -- see ``conductor.web.auth.resolve_expected_token``),
        compared in constant time so the token cannot be recovered via
        timing. Note the ``OriginHostGuard`` middleware already enforces
        this on ``/api/gate-respond`` and ``/api/guidance`` before the
        request reaches these handlers; this check is defense in depth.

        Args:
            auth_header: The raw ``Authorization`` header value, or None.

        Returns:
            True if the token check passes.
        """
        expected_token = resolve_expected_token(self._token)
        scheme, _, presented = (auth_header or "").partition(" ")
        return scheme.lower() == "bearer" and constant_time_match(presented, expected_token)

    def register_gate(self, registration: GateRegistration) -> None:
        """Open a prompt for dashboard and HTTP responses.

        Called by the engine before it publishes ``gate_presented``.
        """
        self._gate_registrations.append(registration)

    def unregister_gate(self, registration: GateRegistration) -> None:
        """Remove exactly ``registration`` by identity.

        A no-op when it is already gone, so duplicate cleanup cannot affect a
        different presentation.
        """
        for index, open_registration in enumerate(self._gate_registrations):
            if open_registration is registration:
                del self._gate_registrations[index]
                return

    def gate_status_payload(self) -> dict[str, Any]:
        """The ``/api/gate-status`` body for all open prompts."""
        reg = self._gate_registrations[-1] if self._gate_registrations else None
        payload: dict[str, Any] = {
            "waiting": reg is not None,
            "agent_name": reg.agent_name if reg is not None else None,
            "prompt_id": reg.prompt_id if reg is not None else None,
            "gates": [self._gate_status_entry(open_reg) for open_reg in self._gate_registrations],
        }
        if reg is not None:
            payload["step_type"] = reg.step_type
            payload["timed"] = reg.timed
            if reg.timed:
                payload["activation_id"] = reg.activation_id
                payload["deadline"] = reg.deadline
                payload["remaining_seconds"] = remaining_seconds(reg.deadline, time.time())
                payload["timeout"] = dict(reg.timeout or {})
        return payload

    @staticmethod
    def _gate_status_entry(registration: GateRegistration) -> dict[str, Any]:
        """Serialize one open gate for ``/api/gate-status``."""
        payload: dict[str, Any] = {
            "agent_name": registration.agent_name,
            "prompt_id": registration.prompt_id,
            "step_type": registration.step_type,
            "timed": registration.timed,
            "subworkflow_path": list(registration.subworkflow_path),
        }
        if registration.timed:
            payload["activation_id"] = registration.activation_id
            payload["deadline"] = registration.deadline
            payload["remaining_seconds"] = remaining_seconds(registration.deadline, time.time())
            payload["timeout"] = dict(registration.timeout or {})
        return payload

    def _select_gate_registration(
        self, agent_name: str, prompt_id: str | None = None
    ) -> tuple[GateRegistration | None, str | None]:
        """Select the one registration an incoming response may claim.

        Args:
            agent_name: The agent name the response is addressed to.
            prompt_id: The prompt the response is addressed to, when the
                client supplied one. An untimed prompt accepts a response
                without a token (legacy clients); a timed prompt requires it.

        Returns:
            The selected registration and no error, or ``(None, error)``.
        """
        registrations = self._gate_registrations
        if not registrations:
            return None, "No human gate is currently waiting for a response"

        if len(registrations) == 1:
            registration = registrations[0]
            if agent_name != registration.agent_name:
                return None, (
                    f"Gate response targets agent {agent_name!r} but the "
                    f"waiting gate is {registration.agent_name!r}"
                )
            if (
                prompt_id is not None
                and registration.prompt_id is not None
                and prompt_id != registration.prompt_id
            ):
                return None, (
                    f"Gate response targets prompt {prompt_id!r} but the "
                    f"waiting prompt is {registration.prompt_id!r}"
                )
            if registration.timed and prompt_id is None:
                return None, (
                    f"Gate {registration.agent_name!r} has a deadline, so a response must "
                    "name its prompt_id (read it from /api/gate-status)"
                )
            return registration, None

        if prompt_id is not None:
            matches = [
                registration
                for registration in registrations
                if registration.prompt_id == prompt_id
            ]
            if not matches:
                return None, (
                    f"Gate response targets prompt {prompt_id!r}, but no open gate has "
                    "that prompt_id"
                )
            if len(matches) > 1:
                return None, (
                    f"Multiple open gates use prompt_id {prompt_id!r}; the response is ambiguous"
                )
            registration = matches[0]
            if agent_name != registration.agent_name:
                return None, (
                    f"Gate response targets agent {agent_name!r} but the "
                    f"waiting gate is {registration.agent_name!r}"
                )
            return registration, None

        matches = [
            registration for registration in registrations if registration.agent_name == agent_name
        ]
        if len(matches) == 1 and not matches[0].timed:
            return matches[0], None
        if len(matches) > 1:
            return None, (
                f"Multiple human gates are waiting for agent {agent_name!r}; "
                "supply prompt_id to select one"
            )

        if len(matches) == 1:
            registration = matches[0]
            return None, (
                f"Gate {registration.agent_name!r} has a deadline, so a response must "
                "name its prompt_id (read it from /api/gate-status)"
            )
        names = ", ".join(repr(registration.agent_name) for registration in registrations)
        return None, (
            f"Gate response targets agent {agent_name!r}, but the waiting gates are {names}"
        )

    def _validate_gate_target(self, agent_name: str, prompt_id: str | None = None) -> str | None:
        """Validate a response target, retaining the single-gate error contract."""
        _, error = self._select_gate_registration(agent_name, prompt_id)
        return error

    def submit_gate_response(self, msg: dict[str, Any]) -> GateSubmitOutcome:
        """Validate and claim one response; shared by the WebSocket and HTTP paths.

        Returns:
            200 when this response won; 409 when the gate is closed, the
            response is stale, already answered or past the deadline; 422 when
            the response itself is invalid.
        """
        prompt_id = msg.get("prompt_id")
        if prompt_id is not None and not isinstance(prompt_id, str):
            return GateSubmitOutcome(False, 422, "prompt_id must be a string")
        registration, target_error = self._select_gate_registration(
            str(msg.get("agent_name", "")), prompt_id
        )
        if target_error is not None:
            return GateSubmitOutcome(False, 409, target_error)
        assert registration is not None  # noqa: S101 — validated above
        try:
            return registration.submit(msg)
        except Exception as exc:  # noqa: BLE001 — a bad response must not crash the server
            logger.warning("Gate response handler failed", exc_info=True)
            return GateSubmitOutcome(False, 422, f"Invalid gate response: {exc}")

    async def wait_for_gate_response(
        self, agent_name: str, prompt_id: str | None = None
    ) -> dict[str, Any]:
        """Wait for an untimed gate response from a web client (raw message).

        Registers an untimed prompt and returns the first response claimed
        against it. The engine uses :meth:`register_gate` directly; this
        helper remains for callers that only need the raw payload.

        Args:
            agent_name: The name of the human_gate agent to wait for.
            prompt_id: Staleness token for this specific presentation. A
                response carrying a *different* token is refused; one with no
                token is still accepted.

        Returns:
            The gate response payload dict with keys ``selected_value``
            and optionally ``additional_input``.
        """
        if prompt_id is None:
            prompt_id = f"{agent_name}:{uuid.uuid4().hex[:12]}"
        resolver = GateResolver(prompt_id=prompt_id)
        raw: dict[str, dict[str, Any]] = {}

        def _submit(msg: Any) -> GateSubmitOutcome:
            result = resolver.claim(
                GateSubmission(
                    channel="web",
                    value=str(msg.get("selected_value", "")),
                    prompt_id=msg.get("prompt_id"),
                )
            )
            if not result.accepted:
                return GateSubmitOutcome(False, 409, result.message)
            raw["msg"] = dict(msg)
            return GateSubmitOutcome(True, 200)

        registration = GateRegistration(agent_name=agent_name, prompt_id=prompt_id, submit=_submit)
        self.register_gate(registration)
        try:
            await resolver.wait()
            return raw["msg"]
        finally:
            resolver.close()
            self.unregister_gate(registration)

    async def wait_for_dialog_message(self, agent_name: str, dialog_id: str) -> dict[str, Any]:
        """Wait for a dialog message or decline from the web client.

        Blocks until a ``dialog_message`` or ``dialog_decline`` message is
        received via WebSocket that matches both the given agent name and
        dialog id. Messages from a stale or different dialog are dropped so
        a re-entered dialog can't be confused with the previous one.

        Args:
            agent_name: The name of the agent in dialog mode.
            dialog_id: The dialog session identifier.

        Returns:
            The dialog response payload dict with keys ``type``
            (``dialog_message`` or ``dialog_decline``) and optionally
            ``content``.
        """
        while True:
            msg = await self._dialog_response_queue.get()
            if msg.get("agent_name") == agent_name and msg.get("dialog_id") == dialog_id:
                return msg
            logger.warning(
                "Discarding stale dialog message for agent %r / dialog %r "
                "while waiting on agent %r / dialog %r",
                msg.get("agent_name"),
                msg.get("dialog_id"),
                agent_name,
                dialog_id,
            )

    async def wait_for_iteration_limit_response(self, gate_id: str) -> dict[str, Any]:
        """Wait for an iteration-limit response from a web client.

        Blocks until an ``iteration_limit_response`` message is received via
        WebSocket whose ``gate_id`` matches the one passed in. Non-matching
        messages are discarded with a warning — because each
        ``iteration_limit_reached`` event carries a fresh ``gate_id``, a
        stale or duplicated click from a previous gate cannot resolve a
        later gate even when both target the same agent or parallel group.

        Args:
            gate_id: The unique id emitted with the active
                ``iteration_limit_reached`` event.

        Returns:
            The response payload dict with at minimum ``additional_iterations``
            (an int; ``0`` means stop, ``N > 0`` means continue with N more).

        See:
            Issue #198 — ``conductor resume --web-bg`` previously exited
            silently when ``max_iterations`` was reached because the bg
            child has ``stdin=DEVNULL`` and the CLI prompt fell through
            to "stop". This channel lets the dashboard resolve the gate
            without a TTY.
        """
        while True:
            msg = await self._iteration_limit_response_queue.get()
            if msg.get("gate_id") == gate_id:
                return msg
            logger.warning(
                "Discarding stale iteration_limit_response (gate_id=%r) while waiting on %r",
                msg.get("gate_id"),
                gate_id,
            )

    # ------------------------------------------------------------------
    # Auto-shutdown (--web-bg)
    # ------------------------------------------------------------------

    def _maybe_start_grace_timer(self) -> None:
        """Start the grace timer if conditions are met for auto-shutdown.

        Safe to call from any context: if there is no running event loop
        (e.g. a synchronous ``emit()`` in a unit test with no server), this
        no-ops rather than creating an orphan coroutine. See issue #318.
        """
        if not self._bg:
            return
        if not self._workflow_completed:
            return
        if self._connections:
            return
        if self._grace_task is not None:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            # No running loop to shut down; create_task() would raise. Log so
            # an unexpected occurrence outside tests (which would silently
            # reproduce the #318 hang) leaves a trace.
            logger.debug(
                "_maybe_start_grace_timer: no running event loop; skipping grace-timer arm"
            )
            return
        self._grace_task = asyncio.create_task(self._grace_countdown())

    async def _grace_countdown(self) -> None:
        """Wait the grace period then signal auto-shutdown."""
        try:
            await asyncio.sleep(_BG_GRACE_SECONDS)
            self._bg_event.set()
        except asyncio.CancelledError:
            pass

    async def wait_for_clients_disconnect(self) -> None:
        """Block until the auto-shutdown signal fires.

        For ``--web-bg`` mode: after workflow completes and all clients
        disconnect, a 30-second grace period starts.  This method awaits
        that signal.  Also unblocks immediately if a kill was requested
        via the ``/api/kill`` endpoint.

        Raises:
            RuntimeError: If called when ``bg=False`` (the event would
                never be set, causing an infinite block).
        """
        if not self._bg:
            raise RuntimeError("wait_for_clients_disconnect() requires bg=True")
        await self._bg_event.wait()

    @property
    def stop_requested(self) -> bool:
        """Check whether a hard stop has been requested via ``/api/kill``."""
        return self._stop_event.is_set()

    async def wait_for_stop(self) -> None:
        """Block until a hard stop is requested via ``/api/kill``.

        Used by the run loop to race the workflow engine against a
        user-initiated kill from the web dashboard.
        """
        await self._stop_event.wait()

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------

    def _is_proactor_shutdown_race(self, context: dict[str, Any]) -> bool:
        """Check if an exception context matches the proactor accept-loop race.

        On Windows with Python 3.14+, the proactor event loop's accept
        callback can fire after ``Server.close()`` sets ``_sockets = None``,
        causing ``AssertionError`` in ``base_events.py:_attach``.  This is
        benign during shutdown — the server is already closing and does not
        need new connections.

        Returns True only when all of:
        - The exception is ``AssertionError``
        - The uvicorn server is in shutdown state (``should_exit`` is set)
        - The traceback is present and the deepest frame originates from
          asyncio internals
        """
        exc = context.get("exception")
        if not isinstance(exc, AssertionError):
            return False
        if self._server is None or not getattr(self._server, "should_exit", False):
            return False
        # Require an asyncio traceback frame so unrelated AssertionErrors
        # raised during shutdown (e.g., from a workflow callback finishing
        # late) propagate to the default handler instead of being silently
        # swallowed. Issue #145 (I3).
        import traceback as tb_mod

        tb = exc.__traceback__
        if tb is None:
            return False
        frames = tb_mod.extract_tb(tb)
        return bool(frames) and "asyncio" in frames[-1].filename

    def _loop_exception_handler(
        self, loop: asyncio.AbstractEventLoop, context: dict[str, Any]
    ) -> None:
        """Custom event-loop exception handler that suppresses the proactor race."""
        if self._is_proactor_shutdown_race(context):
            logger.debug(
                "Suppressed proactor accept-loop race during server shutdown: %s",
                context.get("message", ""),
            )
            return
        # Delegate to the original handler (or the default)
        if self._original_exception_handler is not None:
            self._original_exception_handler(loop, context)
        else:
            loop.default_exception_handler(context)

    async def _guarded_serve(self) -> None:
        """Run ``uvicorn.Server.serve()`` with a guard for the proactor race.

        If ``serve()`` itself raises ``AssertionError`` during shutdown
        (rather than the exception surfacing through a callback), this
        wrapper applies the same asyncio-frame gate used in
        ``_loop_exception_handler`` to avoid swallowing unrelated errors.
        """
        try:
            await self._server.serve()
        except AssertionError as exc:
            ctx: dict[str, Any] = {"exception": exc}
            if self._is_proactor_shutdown_race(ctx):
                logger.debug(
                    "Suppressed proactor accept-loop AssertionError during server shutdown"
                )
            else:
                raise

    async def start(self) -> None:
        """Start the uvicorn server as an asyncio task.

        The broadcaster is started automatically via the FastAPI lifespan.
        Waits until the server socket is bound and the actual port is
        known before returning.

        On Windows with Python 3.14+, installs a custom event-loop
        exception handler to suppress the proactor accept-loop race
        (``AssertionError: self._sockets is not None``) that can fire
        when a new connection is accepted after ``Server.close()`` sets
        ``_sockets = None`` during shutdown.
        """
        import uvicorn

        config = uvicorn.Config(
            app=self._app,
            host=self._host,
            port=self._port,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)

        # Install a guarded exception handler to suppress the proactor
        # accept-race AssertionError that occurs on Windows (Python 3.14+)
        # when the server is shutting down.
        loop = asyncio.get_running_loop()
        self._original_exception_handler = loop.get_exception_handler()
        loop.set_exception_handler(self._loop_exception_handler)

        # Launch server (broadcaster starts via app lifespan)
        self._serve_task = asyncio.create_task(self._guarded_serve())

        # Wait for server to bind — poll until .started is set
        while not self._server.started:
            if self._serve_task.done():
                if self._serve_task.cancelled():
                    raise RuntimeError("Server task was cancelled before starting")
                exc = self._serve_task.exception()
                raise RuntimeError(f"Server failed to start: {exc}") from exc
            await asyncio.sleep(0.05)

        # Extract actual port from bound sockets
        for server in self._server.servers:
            for socket in server.sockets:
                addr = socket.getsockname()
                self._actual_port = addr[1]
                break
            if self._actual_port is not None:
                break

        if self._actual_port is None:
            self._actual_port = self._port

        # Write the token file now that the actual port is known (issue
        # #397). Deliberately here rather than __init__: with port=0 the
        # bound port is only known after the socket binds, and this method
        # runs for both --web and --web-bg (cli/run.py calls start()/stop()
        # on both the run and resume paths, and the --web-bg child goes
        # through the same code). Written as *resolved* token
        # (CONDUCTOR_GATE_TOKEN if set, else the minted one) — the guard
        # validates against resolve_expected_token(self._token), not the
        # raw minted value, so writing the minted value here would make the
        # file useless (and CLI auto-discovery would always 403) whenever
        # the env var override is set.
        write_token_file(self._actual_port, resolve_expected_token(self._token))

    async def stop(self) -> None:
        """Shut down the server gracefully.

        The broadcaster is stopped automatically via the FastAPI lifespan
        when the server shuts down.
        """
        if self._grace_task is not None:
            self._grace_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._grace_task
            self._grace_task = None

        if self._server is not None:
            self._server.should_exit = True

        if self._serve_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._serve_task
            self._serve_task = None

        # Restore the original event-loop exception handler
        try:
            loop = asyncio.get_running_loop()
            loop.set_exception_handler(self._original_exception_handler)
        except RuntimeError:
            pass  # No running loop (e.g. during interpreter shutdown)

        # Remove the token file (issue #397) — best-effort, and identity-
        # checked against the token *this* run wrote: the socket was just
        # released above, so a concurrent run can already have bound the
        # same port and overwritten the file by the time we get here.
        # Deleting it unconditionally would delete that newer run's token
        # file out from under it, exactly the port-reuse hazard
        # cli/pid.py::remove_pid_file_at already guards against. Placed
        # before the WebSocket drain (rather than after) so it isn't
        # delayed by however long that unbounded per-connection loop takes.
        if self._actual_port is not None:
            try:
                remove_token_file(self._actual_port, resolve_expected_token(self._token))
            except OSError as exc:
                logger.warning("Failed to remove dashboard token file: %s", exc)

        # Close remaining WebSocket connections
        for task in list(self._client_tasks.values()):
            task.cancel()
        self._client_tasks.clear()
        self._client_queues.clear()
        for ws in list(self._connections):
            with contextlib.suppress(Exception):
                await ws.close()
        self._connections.clear()

        # Unsubscribe from emitter
        self._emitter.unsubscribe(self._on_event)

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def url(self) -> str:
        """Return the dashboard URL (e.g., ``http://127.0.0.1:8080``)."""
        port = self._actual_port if self._actual_port is not None else self._port
        return f"http://{self._host}:{port}"

    @property
    def token(self) -> str:
        """The token requests must present (env override else the minted per-run token)."""
        return resolve_expected_token(self._token)

    @property
    def app(self) -> FastAPI:
        """Return the FastAPI application (useful for testing)."""
        return self._app

    @property
    def resume_event(self) -> asyncio.Event:
        """The resume event, set when a user clicks Resume in the dashboard."""
        return self._resume_event

    @property
    def kill_event(self) -> asyncio.Event:
        """The kill event, set when a user clicks Kill in the dashboard.

        Cleared at the start of each pause cycle by ``_handle_web_pause``
        so it doesn't permanently poison subsequent pause cycles.
        """
        return self._kill_event

    @property
    def disconnect_event(self) -> asyncio.Event:
        """Event set when all WebSocket clients disconnect.

        Cleared automatically when a new client connects. Used by the
        engine to detect browser disconnection during a pause.
        """
        return self._disconnect_event

    def set_interrupt_event(self, event: asyncio.Event) -> None:
        """Set the interrupt event reference shared with the engine.

        Called during engine setup so POST /api/stop can abort the
        current agent via the same event the engine monitors.

        If a Stop request arrived during the startup window before this was
        called (``_pending_stop``), it is honored immediately by setting the
        event, so the queued Stop takes the graceful interrupt path (#245).

        Note: at root depth the interrupt only produces a visible pause from
        *inside* LLM agent execution. If the workflow's first step is a
        ``script`` / ``set`` / ``wait`` step, a queued startup Stop is consumed
        by the between-step check without pausing — best-effort, matching
        steady-state Stop semantics.
        """
        self._interrupt_event = event
        if self._pending_stop:
            self._pending_stop = False
            event.set()

    def set_guidance_sink(self, sink: Callable[[str], int]) -> None:
        """Bind the callable ``POST /api/guidance`` pushes submitted text into.

        Called during engine setup — the exact mirror of
        ``set_interrupt_event()`` above, but pushing into the engine rather
        than sharing an ``asyncio.Event``: the engine's ``_web_dashboard`` is
        duck-typed and stubbed across many tests, so a new attribute read in
        the engine's hot loop would be fragile. ``sink`` is
        ``WorkflowEngine.submit_guidance``.

        Any guidance submitted during the startup window before this was
        called (``_pending_guidance``) is drained into the sink immediately,
        mirroring the ``_pending_stop`` latch above.

        Args:
            sink: Callable taking guidance text and returning the number of
                entries now pending in the engine's channel.
        """
        self._guidance_sink = sink
        if self._pending_guidance:
            pending_texts, self._pending_guidance = self._pending_guidance, []
            for text in pending_texts:
                sink(text)

    def set_redactor(self, redactor: RunRedactor | None) -> None:
        """Attach the run-scoped secret redactor used for replay seeding.

        Called by ``resume_workflow_async`` before any replay so payloads
        read from the prior run's JSONL log (or synthesised from the restored
        context, whose ``agent_outputs`` can carry declared secret values)
        are scrubbed before they land in ``_event_history``. Identity
        passthrough when the redactor is inactive, so a secret-less resume
        stays byte-identical.

        Args:
            redactor: The run's redactor, or None to detach.
        """
        self._redactor = redactor

    def _scrub_replay_payload(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Scrub one payload dict through the attached redactor.

        Returns the payload unchanged — zero copies — when no redactor is
        attached or it is inactive; otherwise a sanitized copy. The caller's
        dict is never mutated, and the on-disk JSONL log is never rewritten
        (historical pre-upgrade logs stay as they are).
        """
        redactor = self._redactor
        if redactor is None or not redactor.active:
            return payload
        scrubbed = redactor.scrub(payload)
        return scrubbed if isinstance(scrubbed, dict) else payload

    def _scrub_replay_event(self, event_dict: dict[str, Any]) -> dict[str, Any]:
        """Scrub one replayed event envelope, preserving its protocol fields.

        Only the ``data`` payload is scrubbed — the envelope's ``type`` and
        ``timestamp`` are protocol fields and survive verbatim, exactly as
        live emission preserves them (a registered secret equal to part of an
        event type, e.g. ``completed``, must not rewrite ``agent_completed``
        into an undispatchable ``agent_***redacted***``). Identity
        passthrough when no redactor is attached or inactive.
        """
        redactor = self._redactor
        if redactor is None or not redactor.active:
            return event_dict
        data = event_dict.get("data")
        if not isinstance(data, dict):
            return event_dict
        return {**event_dict, "data": redactor.scrub_event_data(data)}
