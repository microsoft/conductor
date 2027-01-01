"""Verify one batch script attempt over a connected, full-duplex byte stream."""

from __future__ import annotations

import json
from asyncio import Timeout, get_running_loop, timeout
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from hashlib import sha256
from typing import Final, Literal, Protocol, final
from uuid import uuid4

from conductor.execution.types import CommandSpec

_CHUNK: Final = 65536


class ScriptStream(Protocol):
    """The adapter owns connection, concurrent transport reads and teardown.

    Raise OSError on transport failure. Never retry a write. Only script bytes
    reach receive(); confirmation includes normal close and empty service stderr.
    """

    async def send(self, data: bytes) -> None:
        """Deliver all bytes, with backpressure."""
        ...

    async def send_eof(self) -> None:
        """Close only the request direction."""
        ...

    async def receive(self) -> bytes:
        """Return the next nonempty chunk, or empty bytes at EOF."""
        ...

    async def confirm(self) -> bool:
        """Require one positive external status and a complete, clean exchange."""
        ...


@dataclass(frozen=True, slots=True, repr=False)
class ScriptRequest:
    """A rendered step, its mapped remote directory and profile overrides."""

    spec: CommandSpec
    cwd: str
    profile_env: Mapping[str, str] = field(default_factory=dict[str, str])


@dataclass(frozen=True, slots=True)
class Admission:
    """Revalidate ownership before sending private bytes and again before dispatch."""

    check: Callable[[], Awaitable[bool]]
    on_dispatch: Callable[[], None] | None = None


@dataclass(frozen=True, slots=True)
class ScriptResult:
    """Confirmed child status and output, not the status of the transport."""

    returncode: int
    stdout: str = field(repr=False)
    stderr: str = field(repr=False)
    stdin_bytes: int | None


class Reason(StrEnum):
    NOT_FOUND = "not_found"
    INVALID_REQUEST = "invalid_request"
    INVALID_CWD = "invalid_cwd"
    PERMISSION = "permission"
    OS_ERROR = "os_error"


@dataclass(frozen=True, slots=True)
class Refused:
    stage: Literal["prepare", "spawn"]
    reason: Reason


@dataclass(frozen=True, slots=True)
class Unconfirmed:
    """After dispatch, even a failed write may have authorized execution."""

    dispatched: bool


type ScriptOutcome = ScriptResult | Refused | Unconfirmed


class _Invalid(ValueError):
    """A missing or inconsistent part of the proof."""


type _JSON = str | int | float | None | list[_JSON] | dict[str, _JSON]


def _unique(pairs: list[tuple[str, _JSON]]) -> Mapping[str, str | int]:
    result: dict[str, str | int] = {}
    for key, value in pairs:
        if key in result or (type(value) is not str and type(value) is not int):
            raise _Invalid
        result[key] = value
    return result


type _Reply = str | float | list[_JSON] | dict[str, str | int] | None
_DECODER: Final = json.JSONDecoder(object_pairs_hook=_unique)


def _control(
    body: bytes, decode: Callable[[str], _Reply] = _DECODER.decode
) -> Mapping[str, str | int]:
    value = decode(body.decode())
    if not isinstance(value, dict):
        raise _Invalid
    return value


def _frame(tag: bytes, body: bytes) -> bytes:
    return tag + len(body).to_bytes(4) + body


@final
class _Reader:
    """Preserve partial and coalesced records across transport reads."""

    def __init__(self, stream: ScriptStream) -> None:
        self.stream = stream
        self.buffer = bytearray()

    async def take(self, count: int) -> bytes:
        while len(self.buffer) < count:
            data = await self.stream.receive()
            if not data:
                raise _Invalid
            self.buffer.extend(data)
        value = bytes(self.buffer[:count])
        del self.buffer[:count]
        return value

    async def record(self, expected: bytes) -> tuple[bytes, bytes]:
        head = await self.take(5)
        tag, size = head[:1], int.from_bytes(head[1:])
        if tag not in expected or not size or (tag in b"OE" and size > _CHUNK):
            raise _Invalid
        return tag, await self.take(size)


def _check_time(timer: Timeout) -> float:
    """Buffered I/O need not yield to the loop's cancellation callback."""
    now = get_running_loop().time()
    limit = timer.when()
    if limit is not None and now >= limit:
        raise TimeoutError
    return now


def _progress(timer: Timeout, seconds: int | None = 300) -> None:
    now = _check_time(timer)
    timer.reschedule(None if seconds is None else now + seconds)


async def _finish(reader: _Reader, timer: Timeout) -> None:
    _progress(timer, 30)
    if reader.buffer or await reader.stream.receive() or await reader.stream.confirm() is not True:
        raise _Invalid
    _ = _check_time(timer)


async def run_script(
    stream: ScriptStream, request: ScriptRequest, admission: Admission
) -> ScriptOutcome:
    """Execute once; propagate cancellation and leave resource cleanup to the owner."""
    dispatched = False
    reader = _Reader(stream)
    nonce = str(uuid4())
    spec = request.spec
    data = spec.stdin or b""
    try:
        async with timeout(30) as timer:
            _, greeting = await reader.record(b"H")
            if reader.buffer or _control(greeting) != {"version": 1}:
                raise _Invalid
            _progress(timer)
            header = json.dumps(
                {
                    "nonce": nonce,
                    "argv": [spec.command, *spec.args],
                    "cwd": request.cwd,
                    "env": {**request.profile_env, **spec.env},
                    "has_stdin": spec.stdin is not None,
                    "stdin_bytes": len(data),
                    "stdin_sha256": sha256(data).hexdigest(),
                }
            ).encode()
            packet = _frame(b"Q", header)
            if await admission.check() is not True:
                raise _Invalid
            _ = _check_time(timer)
            for offset in range(0, len(packet), _CHUNK):
                await stream.send(packet[offset : offset + _CHUNK])
                _progress(timer)
            for offset in range(0, len(data), _CHUNK):
                await stream.send(_frame(b"I", data[offset : offset + _CHUNK]))
                _progress(timer)
            tag, body = await reader.record(b"RF")
            identity = {"nonce": nonce}
            if tag == b"R":
                if reader.buffer or _control(body) != identity:
                    raise _Invalid
                _progress(timer)
                go = _frame(b"G", json.dumps(identity).encode())
                if await admission.check() is not True:
                    raise _Invalid
                _ = _check_time(timer)
                if admission.on_dispatch is not None:
                    admission.on_dispatch()
                dispatched = True
                await stream.send(go)
                _progress(timer)
                await stream.send_eof()
                _ = _check_time(timer)
                tag, body = await reader.record(b"SF")
            reply = _control(body)
            if tag == b"F":
                stage = "spawn" if dispatched else "prepare"
                reason = Reason(reply.get("reason"))
                if reply != {**identity, "stage": stage, "reason": reason}:
                    raise _Invalid
                if dispatched and reason == Reason.NOT_FOUND:
                    raise _Invalid
                await _finish(reader, timer)
                return Refused(stage, reason)
            if reply != identity:
                raise _Invalid
            _progress(timer, None)
            outputs = {b"O": bytearray(), b"E": bytearray()}
            while True:
                tag, body = await reader.record(b"OEZ")
                if tag == b"Z":
                    break
                outputs[tag].extend(body)
            await _finish(reader, timer)
            result = _control(body)
            code = result.get("returncode")
            out, err = outputs.values()
            if type(code) is not int or result != {
                **identity,
                "returncode": code,
                "stdout_bytes": len(out),
                "stdout_sha256": sha256(out).hexdigest(),
                "stderr_bytes": len(err),
                "stderr_sha256": sha256(err).hexdigest(),
            }:
                raise _Invalid
            return ScriptResult(
                code,
                out.decode(errors="replace"),
                err.decode(errors="replace"),
                len(data) if spec.stdin is not None else None,
            )
    except (OSError, EOFError, ValueError, RecursionError, OverflowError):
        return Unconfirmed(dispatched)
