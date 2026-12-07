"""Real-pty tests: a timed or raced terminal prompt releases stdin when it loses.

Follows ``tests/test_interrupt/test_listener_pty.py``: fd 0 and ``sys.stdin``
point at a genuine pseudo-terminal so the cooperative reader, ``tcflush`` and
the keyboard listener run against a real tty. The property under test is the
one an abandoned ``input()`` thread breaks: after another channel (the
dashboard, the deadline) wins, no reader keeps consuming keystrokes, the
abandoned partial line never reaches the next prompt, and the terminal is
usable by the next prompt and by the Esc/Ctrl+G listener.
"""

from __future__ import annotations

import sys

import pytest

if sys.platform == "win32":
    pytest.skip("PTY tests are Unix-only", allow_module_level=True)

import asyncio  # noqa: E402
import contextlib  # noqa: E402
import io  # noqa: E402
import os  # noqa: E402
import pty  # noqa: E402
import termios  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
from collections.abc import Iterator  # noqa: E402

from conductor.config.schema import (  # noqa: E402
    GateOption,
    HumanGateStepDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.console import make_console  # noqa: E402
from conductor.engine.workflow import WorkflowEngine  # noqa: E402
from conductor.gates import input as gate_input  # noqa: E402
from conductor.gates.human import GateChoice, GatePrompt, HumanGateHandler  # noqa: E402
from conductor.interrupt.listener import KeyboardListener  # noqa: E402
from conductor.providers.copilot import CopilotProvider  # noqa: E402


class _PtyStdinShim:
    """``sys.stdin`` replacement on fd 0 (see ``test_listener_pty.py``)."""

    def __init__(self) -> None:
        self._owned_fd = os.dup(0)
        self.buffer = io.BufferedReader(io.FileIO(self._owned_fd, "rb"))
        self.encoding = "utf-8"

    def isatty(self) -> bool:
        return True

    def fileno(self) -> int:
        return 0

    def close(self) -> None:
        self.buffer.close()


@contextlib.contextmanager
def _replace_stdin_with_pty() -> Iterator[int]:
    try:
        master_fd, slave_fd = pty.openpty()
    except OSError as exc:
        pytest.skip(f"pty.openpty() unavailable in this environment: {exc}")

    saved_stdin = sys.stdin
    saved_fd = os.dup(0)
    shim: _PtyStdinShim | None = None
    try:
        os.dup2(slave_fd, 0)
        shim = _PtyStdinShim()
        sys.stdin = shim  # type: ignore[assignment]
        yield master_fd
    finally:
        sys.stdin = saved_stdin
        if shim is not None:
            shim.close()
        os.dup2(saved_fd, 0)
        os.close(saved_fd)
        os.close(master_fd)
        os.close(slave_fd)


def _tty_flags() -> int:
    return termios.tcgetattr(0)[3] & (termios.ICANON | termios.ECHO)


def _gate_readers() -> list[threading.Thread]:
    return [t for t in threading.enumerate() if t.name == "conductor-gate-input" and t.is_alive()]


async def _next_line() -> str:
    cancel = threading.Event()
    try:
        return await asyncio.wait_for(
            asyncio.to_thread(gate_input.read_line, cancel, poll_interval=0.01), timeout=3.0
        )
    finally:
        cancel.set()


async def test_flushed_ready_line_cancellation_releases_reader(monkeypatch) -> None:
    with _replace_stdin_with_pty() as master:
        original_read = os.read
        flushed = threading.Event()
        flags = os.get_blocking(0)

        def _read(fd: int, size: int) -> bytes:
            if fd == 0 and not flushed.is_set():
                termios.tcflush(fd, termios.TCIFLUSH)
                flushed.set()
            return original_read(fd, size)

        monkeypatch.setattr(os, "read", _read)
        task = asyncio.create_task(
            gate_input.run_cancellable(
                lambda cancel: gate_input.read_line(cancel, poll_interval=0.01)
            )
        )
        os.write(master, b"discard\n")
        for _ in range(100):
            if flushed.is_set():
                break
            await asyncio.sleep(0.01)
        assert flushed.is_set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert _gate_readers() == []
        assert os.get_blocking(0) == flags
        os.write(master, b"fresh\n")
        assert await _next_line() == "fresh"


async def test_cancelled_prompt_releases_stdin_and_discards_partial_line() -> None:
    with _replace_stdin_with_pty() as master:
        baseline = _tty_flags()
        handler = HumanGateHandler(console=make_console(file=io.StringIO()))
        prompt = GatePrompt(
            name="review",
            prompt="Pick one",
            choices=[GateChoice("Approve", "approve"), GateChoice("Reject", "reject")],
            cooperative_input=True,
        )
        task = asyncio.create_task(handler.prompt(prompt))
        await asyncio.sleep(0.2)
        os.write(master, b"2")  # typed but never submitted
        await asyncio.sleep(0.1)

        # Another channel won: the prompt is cancelled.
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        assert _gate_readers() == []
        assert _tty_flags() == baseline

        os.write(master, b"1\n")
        assert await _next_line() == "1"


async def test_keyboard_listener_gets_keys_after_a_cancelled_prompt() -> None:
    with _replace_stdin_with_pty() as master:
        handler = HumanGateHandler(console=make_console(file=io.StringIO()))
        prompt = GatePrompt(
            name="review",
            prompt="Pick one",
            choices=[GateChoice("Approve", "approve")],
            cooperative_input=True,
        )
        task = asyncio.create_task(handler.prompt(prompt))
        await asyncio.sleep(0.2)
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

        interrupt = asyncio.Event()
        listener = KeyboardListener(interrupt_event=interrupt)
        try:
            await listener.start()
            os.write(master, b"\x1b")
            await asyncio.wait_for(interrupt.wait(), timeout=3.0)
        finally:
            await listener.stop()


async def test_engine_timeout_leaves_no_reader_and_drops_abandoned_feedback() -> None:
    config = WorkflowConfig(
        workflow=WorkflowDef(name="timed", entry_point="review"),
        agents=[
            HumanGateStepDef(
                name="review",
                prompt="Approve?",
                options=[
                    GateOption(label="Approve", value="approve", route="$end"),
                    GateOption(
                        label="Changes",
                        value="changes",
                        route="$end",
                        prompt_for="feedback",
                    ),
                ],
                timeout={  # type: ignore[arg-type]
                    "after": "1s",
                    "choose": "changes",
                    "additional_input": {"feedback": "auto"},
                },
            )
        ],
        output={"selected": "{{ review.output.selected }}"},
    )
    with _replace_stdin_with_pty() as master:
        baseline = _tty_flags()
        engine = WorkflowEngine(config, CopilotProvider(mock_handler=lambda *a: {}))
        engine.gate_handler.console = make_console(file=io.StringIO())
        engine._gate_poll_interval = 0.05
        run = asyncio.create_task(engine.run({}))
        await asyncio.sleep(0.3)
        os.write(master, b"2\n")  # select "Changes"; feedback prompt opens
        await asyncio.sleep(0.2)
        os.write(master, b"half-written feedb")  # deadline passes mid-typing

        started = time.monotonic()
        result = await asyncio.wait_for(run, timeout=10.0)

        assert result["selected"] == "changes"
        assert engine.context.agent_outputs["review"]["resolved_by"] == "timeout"
        assert engine.context.agent_outputs["review"]["additional_input"] == {"feedback": "auto"}
        assert time.monotonic() - started < 5.0
        assert _gate_readers() == []
        assert _tty_flags() == baseline

        os.write(master, b"fresh\n")
        assert await _next_line() == "fresh"
