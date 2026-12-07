"""Tests for cooperative, cancellable terminal input (``conductor.gates.input``)."""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import threading
import time
from collections.abc import Iterator

import pytest

from conductor.console import make_console
from conductor.gates import input as gate_input
from conductor.gates.human import MULTILINE_SENTINEL, read_multiline_lines


class _FdStream:
    """Minimal text-stream stand-in backed by a raw descriptor."""

    def __init__(self, fd: int, *, tty: bool = False, encoding: str = "utf-8") -> None:
        self._fd = fd
        self._tty = tty
        self.encoding = encoding

    def fileno(self) -> int:
        return self._fd

    def isatty(self) -> bool:
        return self._tty


@pytest.fixture
def pipe() -> Iterator[tuple[_FdStream, int]]:
    read_fd, write_fd = os.pipe()
    try:
        yield _FdStream(read_fd), write_fd
    finally:
        for fd in (read_fd, write_fd):
            with contextlib.suppress(OSError):
                os.close(fd)


def _never() -> threading.Event:
    return threading.Event()


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor polling")
class TestPosixReader:
    def test_readiness_lost_before_read_remains_cancellable(self, pipe) -> None:
        import fcntl

        stream, write_fd = pipe
        fd = stream.fileno()
        flags = fcntl.fcntl(fd, fcntl.F_GETFL)
        cancel = threading.Event()
        attempted_read = threading.Event()
        outcome: list[BaseException] = []
        os.write(write_fd, b"flushed\n")

        def _flush_after_readiness(read_fd: int, timeout: float) -> bool:
            if not attempted_read.is_set():
                assert gate_input._wait_readable_posix(read_fd, timeout)
                os.read(read_fd, 100)
                attempted_read.set()
                return True
            return gate_input._wait_readable_posix(read_fd, timeout)

        def _read() -> None:
            try:
                gate_input._read_line_posix(
                    stream, cancel, poll_interval=0.01, wait_readable=_flush_after_readiness
                )
            except BaseException as exc:  # noqa: BLE001
                outcome.append(exc)

        thread = threading.Thread(target=_read, daemon=True)
        thread.start()
        try:
            assert attempted_read.wait(1)
            cancel.set()
            thread.join(1)
            assert not thread.is_alive()
            assert isinstance(outcome[0], gate_input.InputCancelled)
            assert fcntl.fcntl(fd, fcntl.F_GETFL) == flags
        finally:
            cancel.set()
            if thread.is_alive():
                os.write(write_fd, b"release\n")
                thread.join(1)
        os.write(write_fd, b"next\n")
        assert gate_input.read_line(_never(), stream=stream) == "next"

    def test_reads_one_line_and_leaves_the_rest_unread(self, pipe) -> None:
        stream, write_fd = pipe
        os.write(write_fd, b"one\ntwo\n")

        assert gate_input._read_line_posix(stream, _never(), poll_interval=0.01) == "one"
        # Nothing past the first line was consumed, so the next reader gets it.
        assert os.read(stream.fileno(), 100) == b"two\n"

    def test_decodes_multibyte_unicode(self, pipe) -> None:
        stream, write_fd = pipe
        os.write(write_fd, "héllo — ✓\n".encode())

        assert gate_input._read_line_posix(stream, _never(), poll_interval=0.01) == "héllo — ✓"

    def test_strips_crlf(self, pipe) -> None:
        stream, write_fd = pipe
        os.write(write_fd, b"yes\r\n")

        assert gate_input._read_line_posix(stream, _never(), poll_interval=0.01) == "yes"

    def test_eof_without_text_raises(self, pipe) -> None:
        stream, write_fd = pipe
        os.close(write_fd)

        with pytest.raises(EOFError):
            gate_input._read_line_posix(stream, _never(), poll_interval=0.01)

    def test_final_line_without_newline_is_returned_then_eof(self, pipe) -> None:
        stream, write_fd = pipe
        os.write(write_fd, b"tail")
        os.close(write_fd)

        assert gate_input._read_line_posix(stream, _never(), poll_interval=0.01) == "tail"
        with pytest.raises(EOFError):
            gate_input._read_line_posix(stream, _never(), poll_interval=0.01)

    def test_cancellation_stops_a_waiting_read_promptly(self, pipe) -> None:
        stream, _ = pipe
        cancel = threading.Event()
        outcome: list[BaseException] = []

        def _read() -> None:
            try:
                gate_input._read_line_posix(stream, cancel, poll_interval=0.01)
            except BaseException as exc:  # noqa: BLE001
                outcome.append(exc)

        thread = threading.Thread(target=_read)
        thread.start()
        time.sleep(0.05)
        cancel.set()
        thread.join(1.0)

        assert not thread.is_alive()
        assert isinstance(outcome[0], gate_input.InputCancelled)

    def test_cancelled_reader_does_not_consume_later_input(self, pipe) -> None:
        stream, write_fd = pipe
        cancel = threading.Event()
        cancel.set()

        with pytest.raises(gate_input.InputCancelled):
            gate_input._read_line_posix(stream, cancel, poll_interval=0.01)
        os.write(write_fd, b"next prompt\n")

        assert gate_input._read_line_posix(stream, _never(), poll_interval=0.01) == "next prompt"


@pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor polling")
class TestRunCancellable:
    async def test_failed_shutdown_is_visible_and_blocks_new_consumers(self, monkeypatch) -> None:
        release = threading.Event()
        started = threading.Event()
        monkeypatch.setattr(gate_input, "_failed_reader", None)

        def _uncooperative(cancel: threading.Event) -> str:
            started.set()
            release.wait(5)
            return "late"

        task = asyncio.create_task(
            gate_input.run_cancellable(_uncooperative, shutdown_timeout=0.01)
        )
        while not started.is_set():
            await asyncio.sleep(0.001)
        try:
            task.cancel()
            with pytest.raises(RuntimeError, match="failed to stop"):
                await task
            with pytest.raises(RuntimeError, match="previous terminal reader"):
                await gate_input.run_cancellable(lambda cancel: "must not run")
            from conductor.interrupt.listener import KeyboardListener

            listener = KeyboardListener(interrupt_event=asyncio.Event())
            monkeypatch.setattr("sys.stdin.isatty", lambda: True)
            with pytest.raises(RuntimeError, match="previous terminal reader"):
                await listener.start()
        finally:
            release.set()
            failed = gate_input._failed_reader
            if failed is not None:
                failed.join(1)

    async def test_returns_the_line(self, pipe) -> None:
        stream, write_fd = pipe
        os.write(write_fd, b"answer\n")

        result = await gate_input.run_cancellable(
            lambda cancel: gate_input.read_line(cancel, stream=stream, poll_interval=0.01),  # type: ignore[arg-type]
            stream=stream,  # type: ignore[arg-type]
        )

        assert result == "answer"

    async def test_cancellation_joins_the_reader_before_propagating(self, pipe) -> None:
        stream, _ = pipe
        threads_before = {t.ident for t in threading.enumerate()}
        task = asyncio.create_task(
            gate_input.run_cancellable(
                lambda cancel: gate_input.read_line(cancel, stream=stream, poll_interval=0.01),  # type: ignore[arg-type]
                stream=stream,  # type: ignore[arg-type]
            )
        )
        await asyncio.sleep(0.05)

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        leftover = [
            t
            for t in threading.enumerate()
            if t.name == "conductor-gate-input" and t.ident not in threads_before
        ]
        assert leftover == []

    async def test_errors_are_relayed(self, pipe) -> None:
        stream, write_fd = pipe
        os.close(write_fd)

        with pytest.raises(EOFError):
            await gate_input.run_cancellable(
                lambda cancel: gate_input.read_line(cancel, stream=stream, poll_interval=0.01),  # type: ignore[arg-type]
                stream=stream,  # type: ignore[arg-type]
            )


class _FakeConsole:
    """``msvcrt`` stand-in: a scripted key queue and an echo buffer."""

    def __init__(self, keys: str, cancel: threading.Event | None = None) -> None:
        self.keys = list(keys)
        self.echo: list[str] = []
        self.cancel = cancel

    def kbhit(self) -> bool:
        if not self.keys and self.cancel is not None:
            self.cancel.set()
        return bool(self.keys)

    def getwch(self) -> str:
        return self.keys.pop(0)

    def putwch(self, char: str) -> None:
        self.echo.append(char)


class TestWindowsConsoleReader:
    def _read(self, keys: str) -> tuple[str, _FakeConsole]:
        backend = _FakeConsole(keys)
        text = gate_input._read_line_windows_console(
            backend, _never(), poll_interval=0.0, sleep=lambda _s: None
        )
        return text, backend

    def test_enter_submits_with_backspace_editing(self) -> None:
        text, backend = self._read("ab\x08c\r")

        assert text == "ac"
        assert "".join(backend.echo).endswith("\r\n")

    def test_unicode_characters(self) -> None:
        assert self._read("é✓\r")[0] == "é✓"

    def test_function_key_prefixes_are_ignored(self) -> None:
        assert self._read("\x00Hx\xe0Ky\r")[0] == "xy"

    def test_ctrl_z_then_enter_is_eof(self) -> None:
        with pytest.raises(EOFError):
            self._read("\x1a\r")

    def test_ctrl_c_interrupts(self) -> None:
        with pytest.raises(KeyboardInterrupt):
            self._read("\x03")

    def test_cancellation(self) -> None:
        cancel = threading.Event()
        backend = _FakeConsole("partial", cancel=cancel)

        with pytest.raises(gate_input.InputCancelled):
            gate_input._read_line_windows_console(
                backend, cancel, poll_interval=0.0, sleep=lambda _s: None
            )

    def test_discard_drains_pending_keys(self) -> None:
        backend = _FakeConsole("abandoned")

        gate_input._discard_pending_windows(backend)

        assert backend.keys == []


@pytest.mark.skipif(os.name == "nt", reason="uses an os.pipe as the redirected handle")
class TestWindowsRedirectedReader:
    def test_waits_for_available_bytes_then_reads(self, pipe) -> None:
        stream, write_fd = pipe
        polls = iter([0, 0, 1, 1, 1, 1])
        os.write(write_fd, b"ok\n")

        text = gate_input._read_line_windows_redirected(
            stream,
            _never(),
            poll_interval=0.0,
            available=lambda _fd: next(polls),
            sleep=lambda _s: None,
        )

        assert text == "ok"

    def test_broken_pipe_is_eof(self, pipe) -> None:
        stream, _ = pipe

        with pytest.raises(EOFError):
            gate_input._read_line_windows_redirected(
                stream, _never(), poll_interval=0.0, available=lambda _fd: None
            )

    def test_cancellation(self, pipe) -> None:
        stream, _ = pipe
        cancel = threading.Event()
        cancel.set()

        with pytest.raises(gate_input.InputCancelled):
            gate_input._read_line_windows_redirected(
                stream, cancel, poll_interval=0.0, available=lambda _fd: 0
            )


class TestSupport:
    def test_in_memory_streams_fall_back(self) -> None:
        assert gate_input.supports_cancellable_input(io.StringIO("x")) is False  # type: ignore[arg-type]

    @pytest.mark.skipif(os.name == "nt", reason="POSIX descriptor")
    def test_descriptor_streams_are_supported(self, pipe) -> None:
        stream, _ = pipe
        assert gate_input.supports_cancellable_input(stream) is True  # type: ignore[arg-type]


class TestMultilineWithCooperativeReader:
    def test_sentinel_and_line_source(self) -> None:
        lines = iter(["first", "  indented", "", MULTILINE_SENTINEL])
        console = make_console(file=io.StringIO())

        text, hit_eof = read_multiline_lines(
            console, sentinel=MULTILINE_SENTINEL, read_line=lambda: next(lines)
        )

        assert (text, hit_eof) == ("first\n  indented", False)

    def test_cancellation_propagates_out_of_a_multiline_read(self) -> None:
        console = make_console(file=io.StringIO())

        def _cancelled() -> str:
            raise gate_input.InputCancelled

        with pytest.raises(gate_input.InputCancelled):
            read_multiline_lines(console, sentinel=MULTILINE_SENTINEL, read_line=_cancelled)

    def test_sentinel_stays_keyword_only_and_required(self) -> None:
        console = make_console(file=io.StringIO())
        with pytest.raises(TypeError):
            read_multiline_lines(console)  # type: ignore[call-arg]
        with pytest.raises(TypeError):
            read_multiline_lines(console, MULTILINE_SENTINEL)  # type: ignore[misc]
