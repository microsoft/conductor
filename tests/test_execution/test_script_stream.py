"""Transport-independent tests of the batch script client."""

from __future__ import annotations

import json
from asyncio import CancelledError, Event, create_task, get_running_loop, timeout
from collections.abc import Callable
from hashlib import sha256
from typing import final, override

import pytest

import conductor.execution.script_stream as client
from conductor.execution import CommandSpec

type Header = dict[str, str | list[str] | int | dict[str, str]]


def frame(tag: bytes, body: bytes) -> bytes:
    return tag + len(body).to_bytes(4) + body


class Peer:
    """React to actual requests, including their fresh nonce."""

    def __init__(self) -> None:
        self.decode: Callable[[bytes], Header] = json.loads
        self.incoming: list[bytes] = [frame(b"H", b'{"version":1}')]
        self.nonce: str = ""
        self.events: list[str] = []
        self.terminal: bool = True
        self.confirmed: bool = True

    def control(self, tag: bytes, **fields: str | int) -> bytes:
        return frame(tag, json.dumps({"nonce": self.nonce, **fields}).encode())

    async def check(self) -> bool:
        self.events.append("check")
        return True

    def dispatch(self) -> None:
        self.events.append("dispatch")

    async def receive(self) -> bytes:
        return self.incoming.pop(0) if self.incoming else b""

    async def send(self, data: bytes) -> None:
        self.events.append(data[:1].decode())
        if data.startswith(b"Q"):
            nonce = self.decode(data[5:])["nonce"]
            assert isinstance(nonce, str)
            self.nonce = nonce
            self.incoming.append(self.control(b"R"))

    def proof(self, code: int = 3, err: bytes = b"") -> bytes:
        return self.control(
            b"Z",
            returncode=code,
            stdout_bytes=4,
            stdout_sha256=sha256(b"done").hexdigest(),
            stderr_bytes=len(err),
            stderr_sha256=sha256(err).hexdigest(),
        )

    async def send_eof(self) -> None:
        self.events.append("EOF")
        data = self.control(b"S") + frame(b"O", b"done")
        if self.terminal:
            data += self.proof()
        self.incoming.extend((data[:1], data[1:4], data[4:]))

    async def confirm(self) -> bool:
        self.events.append("confirm")
        return self.confirmed

    async def run(self, data: bytes | None = None) -> client.ScriptOutcome:
        return await client.run_script(
            self,
            client.ScriptRequest(CommandSpec("tool", stdin=data), "/workspace"),
            client.Admission(self.check, self.dispatch),
        )


@pytest.mark.parametrize("terminal,confirmed", [(True, True), (False, True), (True, False)])
async def test_exit_three_requires_both_proofs(terminal: bool, confirmed: bool) -> None:
    # Requirement: neither successful transport nor Z alone establishes a child result.
    peer = Peer()
    peer.terminal, peer.confirmed = terminal, confirmed
    result = await peer.run()
    if terminal and confirmed:
        assert result == client.ScriptResult(3, "done", "", None)
    else:
        assert isinstance(result, client.Unconfirmed) and result.dispatched
    assert peer.events[:6] == ["check", "Q", "check", "dispatch", "G", "EOF"]


@pytest.mark.parametrize(
    "fault",
    ["version", "bool", "duplicate", "utf8", "double-H", "bad-R", "wrong-nonce", "early-S"],
)
async def test_bad_handshake_never_dispatches(fault: str) -> None:
    # Requirement: no private data before H and no authorization before a single valid R.
    @final
    class BadReady(Peer):
        @override
        async def send(self, data: bytes) -> None:
            await super().send(data)
            replies = {
                "bad-R": self.control(b"R", extra=1),
                "wrong-nonce": frame(b"R", b'{"nonce":"other"}'),
                "early-S": self.control(b"R") + self.control(b"S"),
            }
            self.incoming = [replies[fault]]

    peer = BadReady()
    greetings = {
        "version": frame(b"H", b'{"version":2}'),
        "bool": frame(b"H", b'{"version":true}'),
        "duplicate": frame(b"H", b'{"version":1,"version":1}'),
        "utf8": frame(b"H", b"\xff"),
        "double-H": peer.incoming[0] * 2,
    }
    if fault in greetings:
        peer.incoming = [greetings[fault]]
    assert await peer.run() == client.Unconfirmed(False)
    assert peer.events == ([] if fault in greetings else ["check", "Q"])


@pytest.mark.parametrize(
    "fault",
    ["hash", "length", "short", "tail", "extra", "repeat", "no-S", "lost-O", "lost-E"]
    + ["late-F", "nonce", "oversize", "code", "wrong-stage", "reason", "late-missing"],
)
async def test_broken_proof_is_never_an_outcome(fault: str) -> None:
    # Requirement: every output byte, start and terminal must belong to this dispatch.
    @final
    class Corrupt(Peer):
        @override
        async def send_eof(self) -> None:
            await super().send_eof()
            valid = b"".join(self.incoming)
            start = self.control(b"S")
            failure = self.control(b"F", stage="spawn", reason="os_error")
            outputs = start + frame(b"O", b"done")
            replies = {
                "hash": valid.replace(sha256(b"done").hexdigest().encode(), b"0" * 64),
                "length": valid.replace(b'"stderr_bytes": 0', b'"stderr_bytes": 1'),
                "short": valid[:-1],
                "tail": valid + b"\x00",
                "extra": valid + failure,
                "repeat": valid + self.proof(),
                "no-S": valid[len(start) :],
                "lost-O": valid.replace(frame(b"O", b"done"), b""),
                "lost-E": outputs + self.proof(err=b"x"),
                "late-F": start + failure,
                "nonce": valid.replace(self.nonce.encode(), b"x" * len(self.nonce)),
                "oversize": start + frame(b"E", b"x" * 65537),
                "code": outputs + self.proof(code=True),
                "wrong-stage": self.control(b"F", stage="prepare", reason="os_error"),
                "reason": self.control(b"F", stage="spawn", reason="unknown"),
                "late-missing": self.control(b"F", stage="spawn", reason="not_found"),
            }
            self.incoming = [replies[fault]]

    peer = Corrupt()
    assert await peer.run() == client.Unconfirmed(True)
    assert peer.events.count("dispatch") == peer.events.count("G") == 1


@pytest.mark.parametrize("cut", ["Q", "G", "send", "EOF"])
async def test_dispatch_boundary_is_irrevocable(cut: str) -> None:
    # Requirement: losing admission blocks writes; a failed G or EOF is never safe to retry.
    class Cut(Peer):
        @override
        async def check(self) -> bool:
            return cut != ("G" if self.nonce else "Q")

        @override
        async def send(self, data: bytes) -> None:
            await super().send(data)
            if cut == "send" and data.startswith(b"G"):
                raise BrokenPipeError

        @override
        async def send_eof(self) -> None:
            raise BrokenPipeError

    peer = Cut()
    dispatched = cut in ("send", "EOF")
    assert await peer.run() == client.Unconfirmed(dispatched)
    assert peer.events.count("dispatch") == peer.events.count("G") == int(dispatched)
    assert peer.events.count("Q") == int(cut != "Q")


@pytest.mark.parametrize("after", [False, True])
async def test_repeated_cancellation_propagates_without_replay(after: bool) -> None:
    # Requirement: a cancelled attempt cannot be resumed by the client.
    reached = Event()

    class Paused(Peer):
        @override
        async def send(self, data: bytes) -> None:
            await super().send(data)
            if data.startswith(b"G" if after else b"Q"):
                reached.set()
                _ = await Event().wait()

    peer = Paused()
    async with timeout(5):
        task = create_task(peer.run())
        try:
            _ = await reached.wait()
        finally:
            _ = task.cancel()
            _ = task.cancel()
            with pytest.raises(CancelledError):
                await task
    assert peer.events.count("G") == peer.events.count("dispatch") == int(after)


@pytest.mark.parametrize("stall", ["H", "Q", "I", "R", "G", "EOF", "S", "Z", "F", "active"])
async def test_progress_deadlines(stall: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: partial frames never renew a deadline, but uploads and live silence may last.
    loop = get_running_loop()
    now = loop.time()
    monkeypatch.setattr(loop, "time", lambda: now)

    async def block(seconds: int) -> None:
        nonlocal now
        # If the deadline is missing, wake the test with a failure instead of hanging.
        fallback = Event()
        handle = loop.call_later(seconds + 1, fallback.set)
        now += seconds + 1
        try:
            _ = await fallback.wait()
        finally:
            handle.cancel()
        pytest.fail("No cancellation at the protocol deadline")

    @final
    class Clocked(Peer):
        @override
        async def send(self, data: bytes) -> None:
            nonlocal now
            await super().send(data)
            if stall == data[:1].decode():
                await block(300)
            now += 200
            if stall == "R":
                self.incoming = [b"R"]
            if stall == "F":
                self.incoming = [self.control(b"F", stage="prepare", reason="permission")]

        @override
        async def send_eof(self) -> None:
            if stall == "EOF":
                await block(300)
            await super().send_eof()
            if stall == "S":
                self.incoming = [b"S"]
            if stall == "active":
                start = self.control(b"S")
                self.incoming = [start, b"".join(self.incoming)[len(start) :]]

        @override
        async def receive(self) -> bytes:
            nonlocal now
            if stall == "H" and self.incoming:
                await block(30)
            if self.incoming in ([b"R"], [b"S"]):
                now += 200
            if not self.incoming and stall in ("R", "S"):
                await block(100)
            if stall == "active" and "EOF" in self.events and len(self.incoming) == 1:
                now += 1000
            if not self.incoming:
                now += 20
            return await super().receive()

        @override
        async def confirm(self) -> bool:
            if stall in ("Z", "F"):
                await block(10)
            return True

    peer = Clocked()
    result = await peer.run(b"a" * 140000)
    if stall == "active":
        assert result == client.ScriptResult(3, "done", "", 140000)
    else:
        assert result == client.Unconfirmed(stall in ("G", "EOF", "S", "Z"))
