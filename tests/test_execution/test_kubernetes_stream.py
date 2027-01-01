"""Drive the real script codec over one multiplexed v5 peer."""

from __future__ import annotations

from asyncio import CancelledError, Event, Queue, create_task, get_running_loop, timeout
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

import pytest

import conductor.execution.script_stream as script
from conductor.execution import CommandSpec
from conductor.execution.kubernetes_client import Socket
from conductor.execution.kubernetes_stream import exec_script, exec_workspace
from tests.test_execution.test_script_stream import Peer, frame

SUCCESS = b'\3{"metadata":{},"status":"Success"}'


class Wire(Peer):
    def __init__(self, mode: str) -> None:
        super().__init__()
        self.mode = mode
        self.opens = self.readers = self.eofs = 0
        self.queue: Queue[bytes | None] = Queue()
        self.entered = Event()
        self.loop = get_running_loop()
        self.now = self.loop.time()

    async def stall(self, seconds: int) -> None:
        self.entered.set()
        fallback = Event()
        handle = self.loop.call_later(seconds + 1, fallback.set)
        self.now += seconds + 1
        try:
            await fallback.wait()
        finally:
            handle.cancel()
        pytest.fail("Preparation deadline missing")

    @asynccontextmanager
    async def connect(self) -> AsyncGenerator[Socket]:
        self.opens += 1
        if self.mode == "connect":
            await self.stall(30)
        if self.mode not in ("stage", "verify", "ack", "bad-ack"):
            self.queue.put_nowait(b"\1" + self.incoming.pop())
        yield Channel(self)
        if self.mode == "teardown":
            await self.stall(10)

    async def attempt(self) -> script.ScriptOutcome:
        request = script.ScriptRequest(CommandSpec("tool", stdin=b"a" * 140000), "/workspace")
        admission = script.Admission(self.check, self.dispatch)
        return await exec_script(self.connect(), request, admission)

    def finish(self) -> None:
        start = self.control(b"S")
        out = frame(b"O", b"done")
        err = frame(b"E", b"warn")
        proof = self.proof(0 if self.mode == "zero" else 3, b"warn")
        reply = start + out + err + proof
        reply = {
            "hash": reply.replace(b'"stdout_sha256": "', b'"stdout_sha256": "0'),
            "nonce": reply.replace(self.nonce.encode(), b"old"),
            "length": reply.replace(b'"stdout_bytes": 4', b'"stdout_bytes": 5'),
            "tail": reply + b"x",
            "lost-O": reply.replace(out, b""),
            "lost-E": reply.replace(err, b""),
            "only": b"",
            "spawn": self.control(b"F", stage="spawn", reason="os_error"),
            "S": b"S",
        }.get(self.mode, reply)
        statuses = {
            "missing": b"",
            "failure": b'\3{"status":"Failure","reason":"NonZeroExitCode"}',
            "false": b'\3{"status":"Success","reason":"NonZeroExitCode"}',
            "duplicate": SUCCESS * 2,
            "keys": b'\3{"status":"Failure","status":"Success"}',
            "service": b"\2private",
            "fake": b'\1{"status":"Success"}',
        }
        status = statuses.get(self.mode, SUCCESS)
        if status and self.mode != "zero":
            self.queue.put_nowait(status)
        if self.mode == "active":
            self.queue.put_nowait(b"\1" + start)
            reply = reply[len(start) :]
        self.queue.put_nowait(b"\1" + reply[:3])
        self.queue.put_nowait(b"\1" + reply[3:])
        if self.mode == "zero":
            self.queue.put_nowait(status)
        self.queue.put_nowait(None)


class Channel:
    def __init__(self, peer: Wire) -> None:
        self.p = peer

    async def send(self, message: bytes) -> None:
        p = self.p
        if message == b"\xff\0":
            p.eofs += 1
            if p.mode in ("stage", "verify", "ack", "bad-ack"):
                p.queue.put_nowait(b"\1ok")
                p.queue.put_nowait(SUCCESS)
                p.queue.put_nowait(None)
                return
            p.finish()
            if p.mode == "sender":
                raise BrokenPipeError
            if p.mode == "EOF":
                await p.stall(300)
            return
        assert message[0] == 0
        if p.mode in ("stage", "verify", "ack", "bad-ack"):
            p.now += 200
            return
        await p.send(message[1:])
        if p.mode == "active":
            p.now += 200
        if message.startswith(b"\0I") and p.mode == "write":
            await p.stall(300)
        if message.startswith(b"\0Q"):
            if p.mode == "before":
                p.queue.put_nowait(None)
            else:
                p.queue.put_nowait(b"\1R" if p.mode == "R" else b"\1" + p.incoming.pop())
        if message.startswith(b"\0G"):
            if p.mode == "after":
                raise OSError
            if p.mode == "cancel":
                p.entered.set()
                await Event().wait()

    async def receive(self) -> bytes | None:
        p = self.p
        p.readers += 1
        assert p.readers == 1
        try:
            if p.mode == "H":
                await p.stall(30)
            if p.mode == "R" and p.nonce and p.queue.empty():
                await p.stall(300)
            packet = await p.queue.get()
            if p.mode == "active" and packet == b"\1O\0\0":
                # Let the codec consume S before advancing the loop clock.
                turn = Event()
                p.loop.call_soon(turn.set)
                await turn.wait()
                p.now += 1000
            if packet is None:
                if p.mode in ("S", "stage", "verify"):
                    await p.stall(300)
                if p.mode in ("Z", "teardown"):
                    turn = Event()
                    p.loop.call_soon(turn.set)
                    await turn.wait()
                    if p.mode == "Z":
                        await p.stall(30)
                    p.now += 20
                if p.mode == "loss":
                    raise OSError
            return packet
        finally:
            p.readers -= 1


@pytest.mark.parametrize("mode", ["zero", "three", "spawn"])
async def test_proof(mode: str) -> None:
    # Requirement: independent outputs, status order, signed child code and refusal survive v5.
    peer = Wire(mode)
    result = await peer.attempt()
    if mode == "spawn":
        assert result == script.Refused("spawn", script.Reason.OS_ERROR)
    else:
        assert result == script.ScriptResult(0 if mode == "zero" else 3, "done", "warn", 140000)
    assert peer.eofs == peer.opens == peer.events.count("dispatch") == 1


@pytest.mark.parametrize(
    "mode",
    ["hash", "nonce", "length", "tail", "lost-O", "lost-E", "only", "missing"]
    + ["failure", "false", "duplicate", "keys", "service", "fake"]
    + ["before", "after", "loss", "sender"],
)
async def test_no_partial_success(mode: str) -> None:
    # Requirement: neither layer alone, nor a failed sender after valid replies, proves success.
    peer = Wire(mode)
    assert await peer.attempt() == script.Unconfirmed(mode != "before")
    assert peer.opens == 1 and peer.readers == 0
    assert peer.events.count("dispatch") == peer.events.count("G") == int(mode != "before")


@pytest.mark.parametrize(
    "mode",
    ["connect", "H", "write", "R", "EOF", "S", "Z", "active", "teardown"]
    + ["stage", "verify", "ack", "bad-ack"],
)
async def test_clocks(mode: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: only finite upload progress renews preparation; S removes the idle limit.
    peer = Wire(mode)
    monkeypatch.setattr(peer.loop, "time", lambda: peer.now)
    if mode in ("stage", "verify", "ack", "bad-ack"):
        expected = b"wrong" if mode == "bad-ack" else b"ok"
        ok = await exec_workspace(peer.connect(), [b"x", b"y"], lambda data: data == expected)
        assert ok == (mode == "ack")
    elif mode == "active":
        assert await peer.attempt() == script.ScriptResult(3, "done", "warn", 140000)
    else:
        assert await peer.attempt() == script.Unconfirmed(mode in ("EOF", "S", "Z", "teardown"))
    assert peer.opens == 1 and peer.readers == 0
    assert peer.events.count("dispatch") == int(mode in ("EOF", "S", "Z", "active", "teardown"))


async def test_cancel() -> None:
    # Requirement: repeated cancellation at G joins the sole reader without authorizing again.
    peer = Wire("cancel")
    async with timeout(5):
        task = create_task(peer.attempt())
        await peer.entered.wait()
        task.cancel()
        task.cancel()
        with pytest.raises(CancelledError):
            await task
    assert peer.readers == 0 and peer.opens == peer.events.count("dispatch") == 1
