"""Prove one v5 exchange, independently of the Kubernetes SDK."""

from __future__ import annotations

import json
from asyncio import Queue, TaskGroup, get_running_loop, timeout
from collections.abc import Callable, Iterable
from typing import Final, final

from conductor.execution import script_stream as script
from conductor.execution.kubernetes_client import Connection, Socket

V5: Final = "v5.channel.k8s.io"


def _unique(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise OSError("Duplicate status field")
    return result


def _success(raw: bytearray) -> bool:
    try:
        status = json.loads(raw.decode(), object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        return False
    # Kubernetes emits {"metadata":{},"status":"Success"}. Reject contradictory
    # reason, details, message, exit code and non-Status objects.
    return (
        isinstance(status, dict)
        and status.pop("kind", "Status") == "Status"
        and status.pop("apiVersion", "v1") == "v1"
        and status.pop("metadata", {}) == {}
        and status == {"status": "Success"}
    )


@final
class _Stream:
    """One pump drains all channels even while the sender is backpressured."""

    def __init__(self, socket: Socket) -> None:
        self.socket = socket
        self.output: Queue[bytes] = Queue()
        self.clean = False
        self.closed = False
        self.last_output = get_running_loop().time()

    async def drain(self) -> None:
        status = bytearray()
        ended: set[int] = set()
        try:
            while (packet := await self.socket.receive()) is not None:
                if not packet:
                    return
                channel, data = packet[0], packet[1:]
                if channel in ended:
                    return
                match channel:
                    case 1:
                        if data:
                            self.output.put_nowait(data)
                    case 2:
                        if data:
                            return
                    case 3:
                        status.extend(data)
                    case 255 if data in (b"\1", b"\2", b"\3") and data[0] not in ended:
                        ended.add(data[0])
                    case _:
                        return
            self.clean = _success(status)
        except OSError:
            self.clean = False
        finally:
            self.closed = True
            self.output.put_nowait(b"")

    async def send(self, data: bytes) -> None:
        if self.closed:
            raise BrokenPipeError
        await self.socket.send(b"\0" + data)

    async def send_eof(self) -> None:
        if self.closed:
            raise BrokenPipeError
        await self.socket.send(b"\xff\0")

    async def receive(self) -> bytes:
        data = await self.output.get()
        if data:
            self.last_output = get_running_loop().time()
        return data

    async def confirm(self) -> bool:
        return self.clean


async def exec_script(
    connection: Connection, request: script.ScriptRequest, admission: script.Admission
) -> script.ScriptOutcome:
    """Keep the dispatch fact even if teardown fails after G."""
    dispatched = False

    def dispatch() -> None:
        nonlocal dispatched
        if admission.on_dispatch:
            admission.on_dispatch()
        dispatched = True

    try:
        deadline = get_running_loop().time() + 30
        async with timeout(30) as timer, connection as socket, TaskGroup() as group:
            if get_running_loop().time() >= deadline:
                return script.Unconfirmed(False)
            timer.reschedule(None)
            stream = _Stream(socket)
            reader = group.create_task(stream.drain())

            async def check() -> bool:
                return await admission.check() is True and not stream.closed

            # The script codec owns the H, progress and terminal deadlines.
            result = await script.run_script(stream, request, script.Admission(check, dispatch))
            _ = reader.cancel()
            # Teardown shares the terminal record's budget, not a second 30s.
            deadline = stream.last_output + 30
            timer.reschedule(deadline)
        if get_running_loop().time() >= deadline:
            return script.Unconfirmed(dispatched)
        return result
    except OSError:
        return script.Unconfirmed(dispatched)


async def exec_workspace(
    connection: Connection, chunks: Iterable[bytes], confirmed: Callable[[bytes], bool]
) -> bool:
    """Stage or verify once; the workspace codec must validate the entire reply."""
    loop = get_running_loop()
    try:
        deadline = loop.time() + 30
        async with timeout(30) as timer, connection as socket:
            if loop.time() >= deadline:
                return False
            limit = loop.time() + 300
            timer.reschedule(limit)
            stream = _Stream(socket)
            reply = bytearray()
            async with TaskGroup() as group:
                reader = group.create_task(stream.drain())
                try:
                    for chunk in chunks:
                        for offset in range(0, len(chunk), 65536):
                            if loop.time() >= limit:
                                return False
                            await stream.send(chunk[offset : offset + 65536])
                            if loop.time() >= limit:
                                return False
                            limit = loop.time() + 300
                            timer.reschedule(limit)
                    await stream.send_eof()
                    while data := await stream.receive():
                        reply.extend(data)
                except OSError:
                    return False
                finally:
                    _ = reader.cancel()
        return loop.time() < limit and stream.clean and confirmed(bytes(reply)) is True
    except OSError:
        return False
