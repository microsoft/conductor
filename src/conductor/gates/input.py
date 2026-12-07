"""Cooperative, cancellable line reading for terminal gate prompts.

A prompt that races the dashboard or a timeout must be able to *stop* reading
stdin when another channel wins. Abandoning a thread blocked in ``input()``
is not enough: it keeps reading, so the next prompt (or the Esc/Ctrl+G
keyboard listener) would compete with it for keystrokes and the abandoned
reader would swallow the user's next line.

The readers here never block indefinitely. They wait for input in short
bounded polls, check a cancellation flag between polls, and read one byte
(or console character) at a time, so nothing beyond the current line is ever
taken from the stream. When cancelled, the partially typed line is discarded
— from this process and, on a POSIX terminal, from the kernel's line buffer —
before control returns, so stdin is free for whoever reads next.

On POSIX the terminal stays in canonical mode, so the kernel provides the
usual line editing (Backspace, Ctrl-U, Ctrl-W) and Enter submits. Windows
consoles are read character by character through ``msvcrt`` with Backspace
support; redirected Windows input is polled with ``PeekNamedPipe``.
"""

from __future__ import annotations

import asyncio
import codecs
import contextlib
import io
import os
import sys
import threading
import time
from collections.abc import Callable
from typing import Any, Protocol, TextIO

POLL_INTERVAL = 0.05
"""Seconds between cancellation checks while waiting for input."""

SHUTDOWN_TIMEOUT = 2.0
"""Upper bound on waiting for a cancelled reader thread to exit."""

_failed_reader: threading.Thread | None = None


def ensure_stdin_available() -> None:
    """Reject new consumers while a reader has failed to release stdin."""
    if _failed_reader is not None and _failed_reader.is_alive():
        raise RuntimeError("The previous terminal reader has not stopped; stdin is unavailable.")


class InputCancelled(Exception):  # noqa: N818 — a control signal, not an error
    """Raised inside a reader thread when its read was cancelled."""


class _CancelToken(Protocol):
    def is_set(self) -> bool: ...


def _stdin() -> Any:
    return sys.stdin


def _fileno(stream: Any) -> int | None:
    try:
        fd = stream.fileno()
    except (AttributeError, OSError, ValueError, io.UnsupportedOperation):
        return None
    return fd if isinstance(fd, int) and fd >= 0 else None


def _isatty(stream: Any) -> bool:
    try:
        return bool(stream.isatty())
    except (AttributeError, OSError, ValueError):
        return False


def _encoding(stream: Any) -> str:
    encoding = getattr(stream, "encoding", None)
    if isinstance(encoding, str) and encoding:
        with contextlib.suppress(LookupError):
            codecs.lookup(encoding)
            return encoding
    return "utf-8"


def supports_cancellable_input(stream: TextIO | None = None) -> bool:
    """Whether ``stream`` can be read cooperatively.

    False for in-memory replacements (pytest capture, ``StringIO``) that have
    no OS handle; callers then fall back to the plain blocking prompt.
    """
    stream = stream if stream is not None else _stdin()
    if stream is None:
        return False
    fd = _fileno(stream)
    if fd is None:
        return False
    if sys.platform == "win32":
        return _windows_backend() is not None
    return True


# ---------------------------------------------------------------------------
# POSIX
# ---------------------------------------------------------------------------


def _wait_readable_posix(fd: int, timeout: float) -> bool:
    import select

    try:
        ready, _, _ = select.select([fd], [], [], timeout)
    except InterruptedError:
        return False
    return bool(ready)


def _read_line_posix(
    stream: Any,
    cancel: _CancelToken,
    *,
    poll_interval: float,
    wait_readable: Callable[[int, float], bool] = _wait_readable_posix,
) -> str:
    import fcntl

    fd = _fileno(stream)
    if fd is None:
        raise OSError("stream has no file descriptor")
    flags = fcntl.fcntl(fd, fcntl.F_GETFL)
    try:
        fcntl.fcntl(fd, fcntl.F_SETFL, flags | os.O_NONBLOCK)
        return _read_line_posix_nonblocking(
            stream, cancel, poll_interval=poll_interval, wait_readable=wait_readable
        )
    finally:
        fcntl.fcntl(fd, fcntl.F_SETFL, flags)


def _read_line_posix_nonblocking(
    stream: Any,
    cancel: _CancelToken,
    *,
    poll_interval: float,
    wait_readable: Callable[[int, float], bool] = _wait_readable_posix,
) -> str:
    fd = _fileno(stream)
    if fd is None:
        raise OSError("stream has no file descriptor")
    decoder = codecs.getincrementaldecoder(_encoding(stream))(errors="replace")
    parts: list[str] = []
    while True:
        if cancel.is_set():
            raise InputCancelled
        if not wait_readable(fd, poll_interval):
            continue
        if cancel.is_set():
            raise InputCancelled
        try:
            chunk = os.read(fd, 1)
        except InterruptedError:
            continue
        except BlockingIOError:
            continue
        if not chunk:
            parts.append(decoder.decode(b"", final=True))
            text = "".join(parts)
            if text:
                # A final line without a newline still counts as a line; the
                # next read reports EOF.
                return text
            raise EOFError
        parts.append(decoder.decode(chunk))
        if chunk == b"\n":
            return "".join(parts)[:-1].removesuffix("\r")


def _discard_pending_posix(stream: Any) -> None:
    """Drop the abandoned partial line from the terminal's input queue."""
    fd = _fileno(stream)
    if fd is None or not _isatty(stream):
        return
    try:
        import termios
    except ImportError:  # pragma: no cover — POSIX always has termios
        return
    with contextlib.suppress(termios.error, OSError, ValueError):
        termios.tcflush(fd, termios.TCIFLUSH)


# ---------------------------------------------------------------------------
# Windows
# ---------------------------------------------------------------------------


class _WindowsBackend(Protocol):
    def kbhit(self) -> bool: ...
    def getwch(self) -> str: ...
    def putwch(self, char: str) -> None: ...


def _windows_backend() -> _WindowsBackend | None:
    try:
        import msvcrt
    except ImportError:
        return None
    return msvcrt  # type: ignore[return-value]


def _windows_pipe_available(fd: int) -> int | None:
    """Bytes waiting on a redirected Windows handle; ``None`` at EOF/broken pipe.

    Disk files never block, so they always report one readable byte.
    """
    if sys.platform != "win32":  # pragma: no cover — guarded by callers
        return None
    import ctypes
    import msvcrt

    handle = msvcrt.get_osfhandle(fd)
    kernel32 = ctypes.windll.kernel32
    file_type_pipe = 0x0003
    if kernel32.GetFileType(handle) != file_type_pipe:
        return 1
    available = ctypes.c_ulong(0)
    ok = kernel32.PeekNamedPipe(handle, None, 0, None, ctypes.byref(available), None)
    if not ok:
        return None
    return int(available.value)


def _read_line_windows_console(
    backend: _WindowsBackend,
    cancel: _CancelToken,
    *,
    poll_interval: float,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    chars: list[str] = []
    while True:
        if cancel.is_set():
            raise InputCancelled
        if not backend.kbhit():
            sleep(poll_interval)
            continue
        char = backend.getwch()
        if char in ("\x00", "\xe0"):
            # Prefix of a function/arrow key; its second code is not text.
            backend.getwch()
            continue
        if char == "\x03":
            raise KeyboardInterrupt
        if char in ("\r", "\n"):
            backend.putwch("\r")
            backend.putwch("\n")
            text = "".join(chars)
            if text == "\x1a":
                raise EOFError
            return text
        if char == "\x08":
            if chars:
                chars.pop()
                for erase in ("\x08", " ", "\x08"):
                    backend.putwch(erase)
            continue
        chars.append(char)
        backend.putwch("^Z" if char == "\x1a" else char)


def _read_line_windows_redirected(
    stream: Any,
    cancel: _CancelToken,
    *,
    poll_interval: float,
    available: Callable[[int], int | None] = _windows_pipe_available,
    sleep: Callable[[float], None] = time.sleep,
) -> str:
    fd = _fileno(stream)
    if fd is None:
        raise OSError("stream has no file descriptor")
    decoder = codecs.getincrementaldecoder(_encoding(stream))(errors="replace")
    parts: list[str] = []
    while True:
        if cancel.is_set():
            raise InputCancelled
        pending = available(fd)
        if pending == 0:
            sleep(poll_interval)
            continue
        chunk = os.read(fd, 1) if pending is not None else b""
        if not chunk:
            parts.append(decoder.decode(b"", final=True))
            text = "".join(parts)
            if text:
                return text
            raise EOFError
        parts.append(decoder.decode(chunk))
        if chunk == b"\n":
            return "".join(parts)[:-1].removesuffix("\r")


def _discard_pending_windows(backend: _WindowsBackend | None) -> None:
    if backend is None:
        return
    with contextlib.suppress(OSError):
        while backend.kbhit():
            backend.getwch()


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def read_line(
    cancel: _CancelToken,
    *,
    stream: TextIO | None = None,
    poll_interval: float = POLL_INTERVAL,
) -> str:
    """Read one line cooperatively (blocking; call on a reader thread).

    Args:
        cancel: Checked between polls; once set, the read stops.
        stream: Input stream (default ``sys.stdin``).
        poll_interval: Longest wait between cancellation checks.

    Returns:
        The line without its terminator.

    Raises:
        InputCancelled: If ``cancel`` was set before a full line arrived.
        EOFError: At end of input.
    """
    ensure_stdin_available()
    stream = stream if stream is not None else _stdin()
    if sys.platform == "win32":
        backend = _windows_backend()
        if backend is not None and _isatty(stream):
            return _read_line_windows_console(backend, cancel, poll_interval=poll_interval)
        return _read_line_windows_redirected(stream, cancel, poll_interval=poll_interval)
    return _read_line_posix(stream, cancel, poll_interval=poll_interval)


def discard_pending_input(stream: TextIO | None = None) -> None:
    """Drop unread, abandoned terminal input so it never reaches the next reader."""
    stream = stream if stream is not None else _stdin()
    if sys.platform == "win32":
        if _isatty(stream):
            _discard_pending_windows(_windows_backend())
        return
    _discard_pending_posix(stream)


class CooperativeReader:
    """A ``readline()`` callable bound to one cancellation flag.

    Passed as the line source to blocking helpers such as
    ``read_multiline_lines`` so the whole multi-line read stops on cancel.
    """

    def __init__(
        self,
        cancel: threading.Event,
        *,
        stream: TextIO | None = None,
        poll_interval: float = POLL_INTERVAL,
    ) -> None:
        self._cancel = cancel
        self._stream = stream
        self._poll_interval = poll_interval

    def __call__(self) -> str:
        return read_line(self._cancel, stream=self._stream, poll_interval=self._poll_interval)


async def run_cancellable[T](
    fn: Callable[[threading.Event], T],
    *,
    stream: TextIO | None = None,
    shutdown_timeout: float = SHUTDOWN_TIMEOUT,
    cancel_event: threading.Event | None = None,
) -> T:
    """Run a cooperative blocking read on a dedicated thread and await it.

    Cancellation stops the reader and discards abandoned input before propagating.
    If shutdown exceeds ``shutdown_timeout``, raise ``RuntimeError`` and reject
    new stdin consumers until the reader exits.

    Args:
        fn: Blocking read; receives the cancellation flag it must honor.
        stream: Stream whose abandoned input to discard (default stdin).
        shutdown_timeout: Longest wait for the reader to exit.
        cancel_event: Flag to use instead of a fresh one, when ``fn`` already
            closes over it.

    Returns:
        Whatever ``fn`` returns.
    """
    ensure_stdin_available()
    loop = asyncio.get_running_loop()
    future: asyncio.Future[T] = loop.create_future()
    cancel = cancel_event if cancel_event is not None else threading.Event()

    def _settle(setter: Callable[[Any], None], value: Any) -> None:
        if not future.done():
            setter(value)

    def _runner() -> None:
        try:
            result = fn(cancel)
        except BaseException as exc:  # noqa: BLE001 — relayed to the awaiter
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_settle, future.set_exception, exc)
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(_settle, future.set_result, result)

    thread = threading.Thread(target=_runner, daemon=True, name="conductor-gate-input")
    thread.start()
    try:
        return await future
    except asyncio.CancelledError:
        global _failed_reader

        cancel.set()
        try:
            await _join_bounded(thread, shutdown_timeout)
        except RuntimeError:
            _failed_reader = thread
            raise
        discard_pending_input(stream)
        raise
    finally:
        if not future.done():
            future.cancel()


async def _join_bounded(thread: threading.Thread, timeout: float) -> None:
    """Wait for ``thread`` to exit without blocking the loop, at most ``timeout``."""
    deadline = time.monotonic() + timeout
    while thread.is_alive() and time.monotonic() < deadline:
        try:
            await asyncio.sleep(POLL_INTERVAL / 2)
        except asyncio.CancelledError:
            # A repeated cancellation must not abandon the reader either; the
            # caller re-raises the original cancellation once it has stopped.
            thread.join(max(0.0, deadline - time.monotonic()))
            break
    if thread.is_alive():
        raise RuntimeError("Terminal reader failed to stop before the shutdown timeout.")


__all__ = [
    "POLL_INTERVAL",
    "SHUTDOWN_TIMEOUT",
    "CooperativeReader",
    "InputCancelled",
    "discard_pending_input",
    "read_line",
    "run_cancellable",
    "supports_cancellable_input",
]
