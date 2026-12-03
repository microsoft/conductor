"""Replay dashboard for visualizing recorded workflow event logs.

Loads events from a JSON or JSONL file and serves the same React frontend
with a replay-mode API that the frontend uses to render a timeline slider.

Example::

    dashboard = ReplayDashboard(Path("conductor-logs.json"))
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
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from conductor.web.auth import OriginHostGuard

logger = logging.getLogger(__name__)

_STATIC_DIR = Path(__file__).parent / "static"


def _first_significant_byte(log_path: Path) -> bytes:
    """Return the first non-whitespace byte of *log_path* (``b""`` when none)."""
    with log_path.open("rb") as fh:
        while chunk := fh.read(4096):
            stripped = chunk.lstrip()
            if stripped:
                return stripped[:1]
    return b""


def iter_events(
    log_path: Path,
    *,
    max_bytes: int | None = None,
    errors: list[str] | None = None,
) -> Iterator[dict[str, Any]]:
    """Yield events from a JSONL log one line at a time, or from a legacy JSON array.

    JSONL is read and decoded line by line so a long-running (continued) run's
    archive never has to fit in memory. A malformed line, including a partially
    written tail line, is skipped and recorded in *errors* instead of aborting the
    read. A file whose first non-whitespace byte is ``[`` is treated as a legacy
    JSON-array download and loaded whole; if it does not parse as an array it is
    read as JSONL.

    Args:
        log_path: Path to the event log file.
        max_bytes: Stop at this byte offset; a line that crosses it is still being
            written and is not yielded. ``None`` reads to end of file.
        errors: Optional list that collects a description of each skipped line.

    Yields:
        Event dicts in file order.

    Raises:
        OSError: If the file cannot be opened or read.
    """
    sink = errors if errors is not None else []
    if _first_significant_byte(log_path) == b"[":
        raw = log_path.read_bytes()
        if max_bytes is not None:
            raw = raw[:max_bytes]
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            data = None
        if isinstance(data, list):
            for index, item in enumerate(data):
                if isinstance(item, dict):
                    yield item
                else:
                    sink.append(f"item {index}: expected object, got {type(item).__name__}")
            return

    consumed = 0
    with log_path.open("rb") as fh:
        for lineno, raw_line in enumerate(fh, start=1):
            consumed += len(raw_line)
            if max_bytes is not None and consumed > max_bytes:
                break
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                sink.append(f"line {lineno}: {exc}")
                continue
            if isinstance(obj, dict):
                yield obj
            else:
                sink.append(f"line {lineno}: expected object, got {type(obj).__name__}")


def _load_events(log_path: Path) -> list[dict[str, Any]]:
    """Load every event from a JSON array or JSONL file.

    Args:
        log_path: Path to the event log file.

    Returns:
        List of event dicts.

    Raises:
        ValueError: If the file contains no parseable event.
    """
    errors: list[str] = []
    events = list(iter_events(log_path, errors=errors))

    if events:
        if errors:
            logger.warning("Skipped %d malformed line(s) in %s", len(errors), log_path)
        return events

    raise ValueError(
        f"Cannot parse {log_path} as JSON array or JSONL. "
        f"First error: {errors[0] if errors else 'file is empty'}"
    )


def event_generation(event: dict[str, Any]) -> int:
    """Return the continue-as-new generation an event belongs to (missing means 1)."""
    data = event.get("data")
    generation = data.get("generation") if isinstance(data, dict) else None
    if isinstance(generation, int) and not isinstance(generation, bool) and generation >= 1:
        return generation
    return 1


def generation_markers(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Locate each ``run_continued`` marker on a replay's single, unbroken timeline.

    Args:
        events: Every event in the recorded log, in order.

    Returns:
        One entry per root continuation marker with the new ``generation``, its
        ``index`` in *events* and its ``timestamp``.
    """
    markers: list[dict[str, Any]] = []
    for index, event in enumerate(events):
        if event.get("type") != "run_continued":
            continue
        data = event.get("data")
        if isinstance(data, dict) and data.get("subworkflow_path"):
            continue
        markers.append(
            {
                "generation": event_generation(event),
                "index": index,
                "timestamp": event.get("timestamp"),
            }
        )
    return markers


class ReplayDashboard:
    """Replay dashboard for visualizing recorded workflow event logs.

    Loads events from a JSON or JSONL file and serves the same React frontend
    with a replay-mode API that the frontend uses to render a timeline slider.

    Args:
        log_path: Path to the event log file (JSON array or JSONL).
        host: Address to bind the server to.
        port: Port to bind (0 = OS auto-select).
    """

    def __init__(
        self,
        log_path: Path,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
    ) -> None:
        self._log_path = log_path
        self._host = host
        self._port = port

        self._events = _load_events(log_path)
        logger.info("Loaded %d events from %s", len(self._events), log_path)

        # Server internals
        self._server: Any = None
        self._serve_task: asyncio.Task[None] | None = None
        self._actual_port: int | None = None

        self._app = self._create_app()

    @property
    def port(self) -> int:
        """Resolved TCP port the dashboard is listening on."""
        return self._actual_port if self._actual_port is not None else self._port

    def _create_app(self) -> FastAPI:
        """Create the FastAPI application with replay routes."""
        dashboard = self
        app = FastAPI(
            title="Conductor Replay Dashboard",
            docs_url=None,
            redoc_url=None,
        )

        # Origin/Host validation (issue #397) — no token, since the replay
        # app is GET-only and has no /ws or mutating routes.
        app.add_middleware(
            OriginHostGuard,  # ty: ignore[invalid-argument-type]
            get_bound=lambda: (dashboard._host, dashboard.port),
            get_expected_token=lambda: "",
        )

        events = self._events

        @app.get("/")
        async def index() -> FileResponse:
            return FileResponse(
                _STATIC_DIR / "index.html",
                media_type="text/html",
            )

        @app.get("/favicon.svg")
        async def favicon() -> FileResponse:
            return FileResponse(
                _STATIC_DIR / "favicon.svg",
                media_type="image/svg+xml",
            )

        @app.get("/api/state")
        async def get_state() -> JSONResponse:
            """Return all events for the frontend to render."""
            return JSONResponse(content=events)

        @app.get("/api/replay/info")
        async def replay_info() -> JSONResponse:
            """Return replay metadata for the frontend timeline."""
            start_time: float | None = None
            end_time: float | None = None
            workflow_name: str | None = None

            if events:
                start_time = events[0].get("timestamp")
                end_time = events[-1].get("timestamp")

            for ev in events:
                if ev.get("type") == "workflow_started":
                    data = ev.get("data", {})
                    workflow_name = data.get("workflow_name") or data.get("name")
                    break

            # Continuation markers are positions on the one timeline; the
            # index and start time never restart at a generation boundary.
            markers = generation_markers(events)
            return JSONResponse(
                content={
                    "mode": "replay",
                    "totalEvents": len(events),
                    "startTime": start_time,
                    "endTime": end_time,
                    "workflowName": workflow_name,
                    "generations": markers[-1]["generation"] if markers else 1,
                    "generationMarkers": markers,
                }
            )

        @app.get("/api/logs")
        async def download_logs() -> JSONResponse:
            """Download the full event log as a JSON file."""
            return JSONResponse(
                content=events,
                headers={
                    "Content-Disposition": 'attachment; filename="conductor-logs.json"',
                },
            )

        # Mount static assets (Vite build output: hashed JS/CSS bundles)
        assets_dir = _STATIC_DIR / "assets"
        if assets_dir.is_dir():
            app.mount("/assets", StaticFiles(directory=assets_dir), name="assets")

        return app

    # ------------------------------------------------------------------
    # Server lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the uvicorn server as an asyncio task.

        Waits until the server socket is bound and the actual port is
        known before returning.
        """
        import uvicorn

        config = uvicorn.Config(
            app=self._app,
            host=self._host,
            port=self._port,
            log_level="warning",
        )
        self._server = uvicorn.Server(config)

        self._serve_task = asyncio.create_task(self._server.serve())

        # Wait for server to bind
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

    async def stop(self) -> None:
        """Shut down the server gracefully."""
        if self._server is not None:
            self._server.should_exit = True

        if self._serve_task is not None:
            with contextlib.suppress(asyncio.CancelledError):
                await self._serve_task
            self._serve_task = None

    # ------------------------------------------------------------------
    # Properties
    # ------------------------------------------------------------------

    @property
    def url(self) -> str:
        """Return the dashboard URL (e.g., ``http://127.0.0.1:8080``)."""
        port = self._actual_port if self._actual_port is not None else self._port
        return f"http://{self._host}:{port}"

    @property
    def app(self) -> FastAPI:
        """Return the FastAPI application (useful for testing)."""
        return self._app
