"""The process-lifetime supervisor lock."""

from __future__ import annotations

import errno
import os
import subprocess
import sys
import textwrap
import types
from pathlib import Path

import pytest

from conductor.service import lock as lock_mod
from conductor.service.lock import ServiceLock, read_owner_pid


class TestContention:
    def test_second_holder_is_refused_until_release(self, tmp_path: Path) -> None:
        path = tmp_path / "svc" / "supervisor.lock"
        first, second = ServiceLock(path), ServiceLock(path)
        assert first.acquire()
        assert second.acquire() is False
        assert second.acquire(timeout=0.2, interval=0.05) is False
        first.release()
        assert second.acquire()
        second.release()

    def test_acquire_is_idempotent_and_release_is_safe(self, tmp_path: Path) -> None:
        held = ServiceLock(tmp_path / "l.lock")
        assert held.acquire() and held.acquire()
        held.release()
        held.release()
        assert not held.held

    def test_owner_pid_is_recorded(self, tmp_path: Path) -> None:
        path = tmp_path / "l.lock"
        with ServiceLock(path) as held:
            assert held.acquire()
            if sys.platform != "win32":
                assert read_owner_pid(path) == os.getpid()


class TestStability:
    @pytest.mark.skipif(sys.platform == "win32", reason="inode semantics")
    def test_lock_file_keeps_its_inode(self, tmp_path: Path) -> None:
        path = tmp_path / "l.lock"
        held = ServiceLock(path)
        assert held.acquire()
        inode = path.stat().st_ino
        held.release()
        assert held.acquire()
        assert path.stat().st_ino == inode
        held.release()
        assert path.exists()

    def test_descriptor_is_not_inheritable(self, tmp_path: Path) -> None:
        held = ServiceLock(tmp_path / "l.lock")
        assert held.acquire()
        assert held._fd is not None
        assert os.get_inheritable(held._fd) is False
        held.release()


@pytest.mark.skipif(sys.platform == "win32", reason="uses a POSIX child holding the lock")
class TestProcessDeath:
    def test_lock_is_released_when_the_holder_dies(self, tmp_path: Path) -> None:
        path = tmp_path / "l.lock"
        ready = tmp_path / "ready"
        script = textwrap.dedent(
            f"""
            import pathlib, time
            from conductor.service.lock import ServiceLock
            lock = ServiceLock(pathlib.Path({str(path)!r}))
            assert lock.acquire()
            pathlib.Path({str(ready)!r}).write_text("x")
            time.sleep(60)
            """
        )
        child = subprocess.Popen([sys.executable, "-c", script])  # noqa: S603
        try:
            deadline = 50
            while not ready.exists() and deadline:
                subprocess.run([sys.executable, "-c", "import time; time.sleep(0.1)"], check=True)  # noqa: S603
                deadline -= 1
            assert ready.exists()
            assert ServiceLock(path).acquire() is False
            child.kill()
            child.wait(timeout=10)
            assert ServiceLock(path).acquire(timeout=5)
        finally:
            if child.poll() is None:
                child.kill()
                child.wait(timeout=10)


class TestErrorClassification:
    def test_owner_write_failure_is_logged_without_losing_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        write = os.write

        def fail(fd: int, data: bytes) -> int:
            if data == b"\0":
                return write(fd, data)
            raise OSError(errno.EIO, "owner write failed")

        held = ServiceLock(tmp_path / "l.lock")
        monkeypatch.setattr(lock_mod.os, "write", fail)
        assert held.acquire()
        assert "Could not write supervisor lock owner" in caplog.text
        held.release()

    def test_owner_read_failure_is_logged(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        def fail(path: Path) -> bytes:
            raise PermissionError("owner read denied")

        monkeypatch.setattr(Path, "read_bytes", fail)
        path = tmp_path / "l.lock"
        assert read_owner_pid(path) is None
        assert str(path) in caplog.text and "owner read denied" in caplog.text

    def test_filesystem_error_is_not_contention(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        if sys.platform == "win32":
            pytest.skip("POSIX branch")
        import fcntl

        def _eio(fd: int, op: int) -> None:
            raise OSError(errno.EIO, "I/O error")

        monkeypatch.setattr(fcntl, "flock", _eio)
        with pytest.raises(OSError, match="I/O error"):
            ServiceLock(tmp_path / "l.lock").acquire()

    def _fake_msvcrt(self, error: int | None) -> types.ModuleType:
        module = types.ModuleType("msvcrt")
        module.LK_NBLCK = 2  # type: ignore[attr-defined]
        module.LK_UNLCK = 0  # type: ignore[attr-defined]
        calls: list[int] = []

        def locking(fd: int, mode: int, nbytes: int) -> None:
            calls.append(mode)
            if error is not None and mode == module.LK_NBLCK:  # type: ignore[attr-defined]
                raise OSError(error, "locked")

        module.locking = locking  # type: ignore[attr-defined]
        module.calls = calls  # type: ignore[attr-defined]
        return module

    def test_windows_branch_takes_and_releases_the_byte_lock(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        fake = self._fake_msvcrt(None)
        monkeypatch.setitem(sys.modules, "msvcrt", fake)
        monkeypatch.setattr(lock_mod.sys, "platform", "win32")
        held = ServiceLock(tmp_path / "l.lock")
        assert held.acquire()
        held.release()
        assert fake.calls == [2, 0]  # type: ignore[attr-defined]

    def test_windows_contention_returns_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "msvcrt", self._fake_msvcrt(errno.EACCES))
        monkeypatch.setattr(lock_mod.sys, "platform", "win32")
        assert ServiceLock(tmp_path / "l.lock").acquire() is False

    def test_windows_other_errors_raise(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setitem(sys.modules, "msvcrt", self._fake_msvcrt(errno.EIO))
        monkeypatch.setattr(lock_mod.sys, "platform", "win32")
        with pytest.raises(OSError):
            ServiceLock(tmp_path / "l.lock").acquire()
