"""One Linux batch attempt. This file runs in isolation, without the host package."""

from __future__ import annotations

import json
import os
import selectors
import signal
import stat
import subprocess
import sys
from collections.abc import Callable, Mapping
from contextlib import suppress
from hashlib import sha256
from time import monotonic
from typing import Final
from uuid import UUID

_CHUNK: Final = 65536
type _JSON = str | int | float | None | list[_JSON] | dict[str, _JSON]


class _Invalid(ValueError):
    """Untrusted framing or metadata."""


def _unique(pairs: list[tuple[str, _JSON]]) -> Mapping[str, _JSON]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise _Invalid
    return result


def _read(tag: bytes, limit: int = 0xFFFFFFFF) -> bytes:
    head = sys.stdin.buffer.read(5)
    size = int.from_bytes(head[1:])
    if len(head) != 5 or head[:1] != tag or not 0 < size <= limit:
        raise _Invalid
    data = sys.stdin.buffer.read(size)
    if len(data) != size:
        raise _Invalid
    return data


_DECODER: Final = json.JSONDecoder(object_pairs_hook=_unique)


def _control(tag: bytes, decode: Callable[[str], _JSON] = _DECODER.decode) -> Mapping[str, _JSON]:
    value = decode(_read(tag).decode())
    if not isinstance(value, dict):
        raise _Invalid
    return value


def _frame(tag: bytes, data: bytes) -> bytes:
    return tag + len(data).to_bytes(4) + data


def _send(tag: bytes, **fields: str | int) -> None:
    # Control frames fit PIPE_BUF. Avoid an implicit buffered retry on shutdown.
    packet = _frame(tag, json.dumps(fields).encode())
    if os.write(1, packet) != len(packet):
        raise _Invalid


def _text(value: _JSON) -> str:
    if not isinstance(value, str) or "\0" in value:
        raise _Invalid
    _ = value.encode()
    return value


def _resolve(command: str, env: Mapping[str, str]) -> str:
    """Only an exhaustive negative search can establish not_found."""
    denied = False
    paths = [""] if "/" in command else os.get_exec_path(dict(env))
    for directory in paths:
        path = command if "/" in command else os.path.join(directory or ".", command)
        try:
            mode = os.stat(path).st_mode
        except (FileNotFoundError, NotADirectoryError):
            continue
        except PermissionError:
            denied = True
            continue
        if stat.S_ISREG(mode) and os.access(path, os.X_OK):
            return path
        denied = True
    if denied:
        raise PermissionError
    raise FileNotFoundError


def _wait(child: subprocess.Popen[bytes], flags: int) -> None:
    pid, status = os.waitpid(child.pid, flags)
    if pid != 0:
        if pid != child.pid:
            raise ChildProcessError
        child.returncode = os.waitstatus_to_exitcode(status)


def _pump(child: subprocess.Popen[bytes], data: bytearray, nonce: str) -> None:
    """Keep at most one frame per output; observe exit even with silent pipes."""
    assert child.stdin and child.stdout and child.stderr
    remaining = memoryview(data)
    counts = {b"O": 0, b"E": 0}
    hashes = {b"O": sha256(), b"E": sha256()}
    deadline = None
    pending = memoryview(b"")
    with selectors.DefaultSelector() as pipes, selectors.DefaultSelector() as sink:
        _ = sink.register(1, selectors.EVENT_WRITE)
        outputs = {child.stdout.fileno(): b"O", child.stderr.fileno(): b"E"}
        for fd in outputs:
            os.set_blocking(fd, False)
            _ = pipes.register(fd, selectors.EVENT_READ)
        os.set_blocking(child.stdin.fileno(), False)
        _ = pipes.register(child.stdin, selectors.EVENT_WRITE)
        _send(b"S", nonce=nonce)
        os.set_blocking(1, False)
        while pipes.get_map() or pending or child.returncode is None:
            if child.returncode is None:
                _wait(child, os.WNOHANG if pipes.get_map() or pending else 0)
                if child.returncode is not None:
                    deadline = monotonic() + 30
            if not child.stdin.closed and (not remaining or deadline is not None):
                _ = pipes.unregister(child.stdin)
                child.stdin.close()
            timeout = 0.1 if deadline is None else deadline - monotonic()
            if timeout <= 0:
                raise TimeoutError
            if pending:
                if sink.select(timeout):
                    if deadline is not None and monotonic() >= deadline:
                        raise TimeoutError
                    pending = pending[os.write(1, pending) :]
                    if deadline is not None:
                        deadline = monotonic() + 30
                continue
            if not pipes.get_map():
                continue
            frames: list[bytes] = []
            for key, events in pipes.select(timeout):
                if events & selectors.EVENT_WRITE:
                    try:
                        remaining = remaining[os.write(key.fd, remaining[:_CHUNK]) :]
                    except BrokenPipeError:
                        # The child may have returned without consuming its input.
                        remaining = remaining[:0]
                    continue
                chunk = os.read(key.fd, _CHUNK)
                if deadline is not None:
                    now = monotonic()
                    if now >= deadline:
                        raise TimeoutError
                    if chunk:
                        deadline = now + 30
                if not chunk:
                    _ = pipes.unregister(key.fd)
                    continue
                tag = outputs[key.fd]
                counts[tag] += len(chunk)
                hashes[tag].update(chunk)
                frames.append(_frame(tag, chunk))
            pending = memoryview(b"".join(frames))
        assert child.returncode is not None and deadline is not None
        if not sink.select(max(0, deadline - monotonic())) or monotonic() >= deadline:
            raise TimeoutError
        _send(
            b"Z",
            nonce=nonce,
            returncode=child.returncode,
            stdout_bytes=counts[b"O"],
            stdout_sha256=hashes[b"O"].hexdigest(),
            stderr_bytes=counts[b"E"],
            stderr_sha256=hashes[b"E"].hexdigest(),
        )


def _run(root: str) -> int:
    _ = signal.signal(signal.SIGCHLD, signal.SIG_DFL)
    _send(b"H", version=1)
    request = _control(b"Q")
    nonce = _text(request["nonce"])
    size = request["stdin_bytes"]
    if str(UUID(nonce)) != nonce or type(size) is not int or size < 0:
        raise _Invalid
    data = bytearray()
    while len(data) < size:
        data.extend(_read(b"I", min(size - len(data), _CHUNK)))

    def refuse(reason: str, stage: str = "prepare") -> int:
        _send(b"F", nonce=nonce, stage=stage, reason=reason)
        return 0

    try:
        args, overlay = request["argv"], request["env"]
        argv = [_text(arg) for arg in args] if isinstance(args, list) else []
        cwd = _text(request["cwd"])
        if (
            len(request) != 7
            or not argv
            or not argv[0]
            or not isinstance(overlay, dict)
            or any(not name or "=" in _text(name) for name in overlay)
            or type(request["has_stdin"]) is not bool
            or (not request["has_stdin"] and size)
            or request["stdin_sha256"] != sha256(data).hexdigest()
        ):
            raise _Invalid
        env = os.environ.copy()
        env.update({k: _text(v) for k, v in overlay.items()})
    except (ValueError, KeyError):
        return refuse("invalid_request")
    try:
        if not os.path.isabs(cwd):
            return refuse("invalid_cwd")
        os.chdir(cwd)
        if os.path.commonpath((root, os.getcwd())) != root:
            return refuse("invalid_cwd")
    except OSError:
        return refuse("invalid_cwd")
    try:
        executable = _resolve(argv[0], env)
    except FileNotFoundError:
        return refuse("not_found")
    except PermissionError:
        return refuse("permission")
    except OSError:
        return refuse("os_error")
    _send(b"R", nonce=nonce)
    if _control(b"G") != {"nonce": nonce} or sys.stdin.buffer.read(1):
        raise _Invalid
    try:
        child = subprocess.Popen(
            argv,
            executable=executable,
            env=env,
            shell=False,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except PermissionError:
        return refuse("permission", "spawn")
    except OSError:
        return refuse("os_error", "spawn")
    assert child.stdin and child.stdout and child.stderr
    with child.stdin, child.stdout, child.stderr:
        try:
            _pump(child, data, nonce)
        except ChildProcessError:
            raise
        except (OSError, ValueError, OverflowError):
            # Never signal a PID after losing wait ownership (including ECHILD).
            if child.returncode is None:
                _wait(child, os.WNOHANG)
                if child.returncode is None:
                    os.kill(child.pid, signal.SIGKILL)
                    _wait(child, 0)
            raise
    return 0


def _hold() -> int:
    """Reap orphaned descendants in PID 1, independently of any run process."""
    events = {signal.SIGTERM, signal.SIGCHLD}
    _ = signal.pthread_sigmask(signal.SIG_BLOCK, events)
    for event in events:
        _ = signal.signal(event, lambda signum, frame: None)
    while True:
        # ECHILD is normal for an idle init; unlike run, it owns no result.
        with suppress(ChildProcessError):
            while os.waitpid(-1, os.WNOHANG)[0]:
                continue
        if signal.sigwait(events) == signal.SIGTERM:
            return 0


def _main(root: str) -> int:
    """Run only the installed modes, never echoing a private request."""
    try:
        if sys.argv[1:] == ["run"]:
            return _run(root)
        if sys.argv[1:] == ["hold"]:
            return _hold()
    except (OSError, ValueError, KeyError, RecursionError, OverflowError):
        return 1
    return 1


if __name__ == "__main__":
    sys.exit(_main("/workspace"))
