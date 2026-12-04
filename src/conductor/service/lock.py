"""Process-lifetime lock: one supervisor per Conductor home.

``fcntl.flock`` on POSIX and ``msvcrt.locking`` on Windows, on a dedicated
lock file that is never truncated, replaced or deleted (a stable inode, so
two processes never lock different files under the same name). The
descriptor is not inheritable, so a launched workflow can never keep the lock
alive, and the operating system releases it when the holder dies, so a crash
never leaves a stale lock. Contention is reported as ``False``; any other
filesystem failure raises, so "someone else holds it" is never confused with
"the lock could not be taken at all".
"""

from __future__ import annotations

import contextlib
import errno
import logging
import os
import sys
import time
from pathlib import Path

LOCK_FILE_NAME = "supervisor.lock"
logger = logging.getLogger(__name__)

_CONTENTION_ERRNOS = frozenset({errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK})


class ServiceLock:
    """An exclusive, non-inheritable advisory lock on ``path``."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self._fd: int | None = None

    @property
    def held(self) -> bool:
        """Whether this object currently holds the lock."""
        return self._fd is not None

    def acquire(self, *, timeout: float = 0.0, interval: float = 0.1) -> bool:
        """Try to take the lock, waiting up to ``timeout`` seconds.

        Returns:
            ``True`` when taken, ``False`` when another process holds it.

        Raises:
            OSError: When the lock file cannot be created or locked for any
                reason other than contention.
        """
        if self._fd is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_NOINHERIT", 0)
        fd = os.open(self.path, flags, 0o600)
        try:
            os.set_inheritable(fd, False)
            deadline = time.monotonic() + max(0.0, timeout)
            while True:
                if _try_lock(fd):
                    break
                if time.monotonic() >= deadline:
                    os.close(fd)
                    return False
                time.sleep(interval)
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        self._fd = fd
        _record_owner(fd)
        return True

    def release(self) -> None:
        """Release the lock if held; never raises."""
        fd, self._fd = self._fd, None
        if fd is None:
            return
        with contextlib.suppress(OSError):
            _unlock(fd)
        with contextlib.suppress(OSError):
            os.close(fd)

    def __enter__(self) -> ServiceLock:
        return self

    def __exit__(self, *exc: object) -> None:
        self.release()


def _is_contention(exc: OSError) -> bool:
    return exc.errno in _CONTENTION_ERRNOS


def _try_lock(fd: int) -> bool:
    if sys.platform == "win32":
        import msvcrt

        # msvcrt locks a byte range, so the file needs at least one byte.
        if os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if _is_contention(exc):
                return False
            raise
        return True

    import fcntl

    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        if _is_contention(exc):
            return False
        raise
    return True


def _unlock(fd: int) -> None:
    if sys.platform == "win32":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(fd, fcntl.LOCK_UN)


def _record_owner(fd: int) -> None:
    """Write the holder's pid after the locked byte, for diagnostics only."""
    try:
        payload = f"{os.getpid()}\n".encode("ascii")
        os.lseek(fd, 1, os.SEEK_SET)
        os.write(fd, payload)
        os.ftruncate(fd, 1 + len(payload))
    except OSError:
        logger.warning("Could not write supervisor lock owner (fd %s)", fd, exc_info=True)


def read_owner_pid(path: Path) -> int | None:
    """Return the pid last recorded in the lock file, if any (diagnostic only)."""
    try:
        raw = path.read_bytes()
    except FileNotFoundError:
        return None
    except OSError:
        logger.warning("Could not read supervisor lock owner from %s", path, exc_info=True)
        return None
    text = raw[1:].decode("ascii", errors="ignore").strip()
    return int(text) if text.isdigit() else None
