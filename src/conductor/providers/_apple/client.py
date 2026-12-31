"""Exclusive Apple invocation leases and a cancellable, full-duplex helper channel."""

from __future__ import annotations

import asyncio
import contextvars
import os
import uuid
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from typing import Any

import conductor
from conductor import redaction
from conductor.exceptions import suppress_failure_routing
from conductor.providers._apple import installation, protocol
from conductor.providers._apple.protocol import AppleError

_STARTUP_SECONDS = 45
_GRACE_SECONDS = 0.5
_JOIN_SECONDS = 5
type _Frame = dict[str, Any]
type _Callback = Callable[[_Frame], Awaitable[str]]


async def _finish(task: asyncio.Task[None]) -> None:
    """Never lose custody of a spawn or cleanup to a racing second cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    task.result()
    if cancelled:
        raise asyncio.CancelledError


class _Request:
    def __init__(self, kind: str, params: _Frame, on_tool: _Callback | None) -> None:
        self.id = uuid.uuid4().hex
        self.data = protocol.encode(kind, self.id, params)
        self.kind = kind
        self.on_tool = on_tool
        self.context = contextvars.copy_context()
        self.names = {tool["name"] for tool in params.get("tools", [])}
        self.limit = params.get("max_iterations", 0)
        self.round = 0
        self.batch_size = 0
        self.remaining = 0
        self.seen: set[str] = set()
        self.id_bytes = 0
        self.pending: deque[tuple[_Frame, int]] = deque()
        self.buffered = 0
        self.done: asyncio.Future[_Frame | BaseException] = (
            asyncio.get_running_loop().create_future()
        )

    def enqueue(self, frame: _Frame, size: int) -> None:
        number = frame["round"]
        batch_size = frame["batch_size"]
        call = frame["call_id"]
        self.id_bytes += len(call.encode())
        if (
            self.on_tool is None
            or frame["name"] not in self.names
            or call in self.seen
            or number > self.limit
            or self.buffered + size > protocol.MAX_FRAME_BYTES
            or self.id_bytes > protocol.MAX_FRAME_BYTES
        ):
            raise AppleError("protocol")
        if number == self.round + 1:
            if self.remaining or self.pending:
                raise AppleError("protocol")
            self.round = number
            self.batch_size = self.remaining = batch_size
        if number != self.round or batch_size != self.batch_size or not self.remaining:
            raise AppleError("protocol")
        self.remaining -= 1
        self.seen.add(call)
        self.buffered += size
        self.pending.append((frame, size))


class _Channel:
    """Reusable transport. Only a checked invocation lease may submit workflow data."""

    def __init__(
        self, process: asyncio.subprocess.Process, cwd: str, identity: os.stat_result
    ) -> None:
        assert process.stdin and process.stdout
        self.cwd = cwd
        self.identity = identity
        self._process = process
        self._input = process.stdin
        self._output = process.stdout
        self._active: _Request | None = None
        self._worker: asyncio.Task[None] | None = None
        self._failure: AppleError | None = None
        self._closing = False
        # The reader outlives this invocation; callbacks need the *request's* redactor,
        # telemetry and session context, not those of the first lease.
        self._reader = asyncio.create_task(self._pump(), context=contextvars.Context())

    def _accept(self, line: bytes) -> None:
        request = self._active
        if request is None or request.done.done():
            raise AppleError("protocol")
        frame = protocol.decode(line, request.id, request.kind)
        if frame["kind"] == "tool_call":
            request.enqueue(frame, len(line) - 1)
            if self._worker is None or self._worker.done():
                self._worker = asyncio.create_task(self._dispatch(request), context=request.context)
        elif frame["kind"] == "result" and (request.pending or request.remaining):
            raise AppleError("protocol")
        else:
            request.done.set_result(frame)

    async def _pump(self) -> None:
        """Keep reading during suspended tools; never queue unbounded callback data."""
        try:
            while line := await self._output.readline():
                self._accept(line)
                del line
            if not self._closing:
                raise AppleError("transport")
        except AppleError as exc:
            self._failure = exc
        except ValueError:
            self._failure = AppleError("too_large")
        except OSError:
            self._failure = AppleError("transport")
        if self._failure:
            self._input.close()
            request = self._active
            if request and not request.done.done():
                request.done.set_result(self._failure)
            # Keep the pipe moving even after an oversized frame paused its transport.
            with suppress(OSError):
                while await self._output.read(65536):
                    pass

    async def _dispatch(self, request: _Request) -> None:
        assert request.on_tool is not None
        while request.pending and not request.done.done():
            frame, size = request.pending[0]
            call = frame["call_id"]
            try:
                text = await request.on_tool(frame)
                if request.done.done():
                    return
                reply = protocol.encode("tool_result", request.id, {"call_id": call, "text": text})
            except BaseException as exc:
                if not request.done.done():
                    request.done.set_result(exc)
                    self._signal(
                        "tool_error",
                        request.id,
                        {"call_id": call, "code": "tool_failed", "message": "Tool unavailable"},
                    )
                return
            try:
                self._input.write(reply)
                request.pending.popleft()
                request.buffered -= size
                await self._input.drain()
            except OSError:
                if not request.done.done():
                    request.done.set_result(AppleError("transport"))
                return

    def _signal(self, kind: str, request_id: str, fields: _Frame) -> None:
        # Closing stdin flushes the abort without waiting forever on a stalled reader.
        with suppress(OSError):
            self._input.write(protocol.encode(kind, request_id, fields))
        self._input.close()

    async def request(self, kind: str, params: _Frame, on_tool: _Callback | None = None) -> _Frame:
        """Perform one exchange, retiring this channel on any interrupted exchange."""
        if self._failure:
            raise self._failure
        if self._closing or self._active or kind not in ("describe", "count_tokens", "generate"):
            raise AppleError("protocol")
        request = _Request(kind, params, on_tool)
        self._active = request
        try:
            try:
                self._input.write(request.data)
                await self._input.drain()
            except OSError:
                raise AppleError("transport") from None
            result = await request.done
            # Preserve host callback exceptions, but never trust a helper status
            # (including a retryable error) after a broken exchange.
            if isinstance(result, BaseException):
                raise result
            if result["kind"] == "result" and self._worker:
                await self._worker
                self._worker = None
            if self._failure:
                raise self._failure
            if result["kind"] == "error":
                raise AppleError(result["code"])
            return result
        except BaseException:
            self._closing = True
            if not request.done.done() or request.done.cancelled():
                request.done.cancel()
                self._signal("cancel", request.id, {})
            if self._worker and not self._worker.done():
                self._worker.cancel()
                await asyncio.wait([self._worker], timeout=_JOIN_SECONDS)
            raise
        finally:
            self._active = None

    async def _shutdown(self) -> None:
        self._closing = True
        if self._active and not self._active.done.done():
            self._active.done.set_result(AppleError("closed"))
            self._signal("cancel", self._active.id, {})
        self._input.close()
        if self._worker and not self._worker.done():
            self._worker.cancel()
        process = self._process
        waiter = asyncio.create_task(process.wait())
        for signal in (process.terminate, process.kill):
            if (await asyncio.wait([waiter], timeout=_GRACE_SECONDS))[0]:
                break
            with suppress(ProcessLookupError):
                signal()
        tasks = [self._reader, waiter]
        if self._worker:
            tasks.append(self._worker)
        done, pending = await asyncio.wait(tasks, timeout=_JOIN_SECONDS)
        if pending or any(t.exception() for t in done if not t.cancelled()):
            raise AppleError("shutdown")


class ApplePeer:
    """Invocation-local session authority, revoked when its lease ends."""

    def __init__(self, channel: _Channel, description: _Frame) -> None:
        self._channel = channel
        self.cwd = channel.cwd
        self.description = description
        if scrubber := redaction.current():
            for key in ("variant", "os"):
                self.description[key] = scrubber.scrub(description[key])
        self._live = True
        self._session: str | None = None

    async def request(self, kind: str, params: _Frame, on_tool: _Callback | None = None) -> _Frame:
        """Allow a repair only for a generation completed under this same lease."""
        if not self._live or kind not in ("count_tokens", "generate"):
            raise AppleError("protocol")
        if not self.description["available"]:
            raise AppleError("unavailable")
        if params.get("repair") and (
            self._session is None or self._session != params.get("session_id")
        ):
            raise AppleError("invalid_request")
        result = await self._channel.request(kind, params, on_tool)
        if kind == "generate":
            self._session = params["session_id"]
        return result


class AppleClient:
    """Serialize complete Apple invocations, including startup, callbacks and repairs."""

    def __init__(self, *, command: Sequence[str] | None = None) -> None:
        self._command = tuple(command) if command is not None else None
        self._gate = asyncio.Lock()
        self._closed = False
        self._uncertain = False
        self._owner: asyncio.Task[Any] | None = None
        self._channel: _Channel | None = None

    async def _spawn(self, command: tuple[str, ...], cwd: str, identity: os.stat_result) -> None:
        if not command or not Path(command[0]).is_absolute():
            raise AppleError("startup")
        env = {"SystemRoot": os.environ["SYSTEMROOT"]} if os.name == "nt" else {}
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                cwd=cwd,
                env=env,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                limit=protocol.MAX_FRAME_BYTES,
            )
        except (OSError, ValueError):
            raise AppleError("startup") from None
        self._channel = _Channel(process, cwd, identity)

    async def _start(self, cwd: str) -> ApplePeer:
        try:
            cwd = os.path.realpath(cwd, strict=True)
            identity = os.stat(cwd)
        except (OSError, ValueError):
            raise AppleError("startup") from None
        if self._channel and (
            self._channel.cwd != cwd
            or not os.path.samestat(self._channel.identity, identity)
            or self._channel._failure
        ):
            await self._retire(self._channel)
        try:
            async with asyncio.timeout(_STARTUP_SECONDS):
                if self._channel is None:
                    command = self._command
                    if command is None:
                        command = (str(await asyncio.to_thread(installation.resolve_helper)),)
                    await _finish(asyncio.create_task(self._spawn(command, cwd, identity)))
                assert self._channel is not None
                description = await self._channel.request("describe", {})
                if description["version"] != conductor.__version__:
                    raise AppleError("version_mismatch")
                if not os.path.samestat(identity, os.stat(cwd)):
                    raise AppleError("startup")
                return ApplePeer(self._channel, description)
        except OSError:
            raise AppleError("startup") from None

    async def _retire(self, channel: _Channel) -> None:
        async def shutdown() -> None:
            await channel._shutdown()
            self._channel = None

        try:
            await _finish(asyncio.create_task(shutdown()))
        except Exception:
            self._closed = True
            self._uncertain = True
            raise AppleError("shutdown") from None

    @asynccontextmanager
    async def lease(self, cwd: str) -> AsyncIterator[ApplePeer]:
        """Hold the FIFO gate until the previous child and its callbacks have joined."""
        async with self._gate:
            if self._closed:
                raise AppleError("closed")
            self._owner = asyncio.current_task()
            try:
                peer = await self._start(cwd)
                try:
                    yield peer
                finally:
                    peer._live = False
                channel = peer._channel
                if channel._failure:
                    raise channel._failure
                if channel._closing or channel._active:
                    await self._retire(channel)
            except BaseException as primary:
                if self._channel and not self._uncertain:
                    try:
                        await self._retire(self._channel)
                    except AppleError as cleanup:
                        if isinstance(primary, asyncio.CancelledError):
                            raise
                        suppress_failure_routing(primary)
                        primary.add_note(str(cleanup))
                raise
            finally:
                self._owner = None

    async def reset(self) -> None:
        """Generation reset requires quiescence and never revives an uncertain client."""
        if self._closed or self._gate.locked():
            raise AppleError("shutdown")
        async with self._gate:
            if self._channel:
                await self._retire(self._channel)

    async def close(self) -> None:
        """Stop new admissions, cancel the active lease and wait for its cleanup."""
        self._closed = True
        if self._owner is asyncio.current_task():
            raise AppleError("shutdown")
        if self._owner:
            self._owner.cancel()
        try:
            async with asyncio.timeout(3 * _JOIN_SECONDS), self._gate:
                if self._channel:
                    await self._retire(self._channel)
        except TimeoutError:
            raise AppleError("shutdown") from None
