"""Local-machine fencing for a retained workspace run.

An unconfirmed Kubernetes create outlives the process. A stable advisory
lock serializes local claim changes; the claim's token fences old owners.
"""

from __future__ import annotations

import ctypes
import errno
import json
import os
import sys
import tempfile
import time
import uuid
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Final

from conductor.filesystem import exists_strict
from conductor.run_id import is_valid_run_id

if TYPE_CHECKING:
    from pydantic import JsonValue

_LOCK_DEADLINE_SECONDS = 5.0
_PENDING: Final = "pending_kubernetes_create"


class WorkspaceClaimError(RuntimeError):
    """A workspace claim cannot be acquired or released safely."""


def _claim_directory() -> Path:
    home = Path(os.environ.get("CONDUCTOR_HOME", Path.home() / ".conductor"))
    return home / "workspaces" / "claims"


def workspace_claim_path(run_id: str) -> Path:
    """Resolve the validated claim path without creating workspace state."""
    if not is_valid_run_id(run_id):
        raise WorkspaceClaimError("Invalid workspace run_id")
    return _claim_directory() / f"{run_id}.json"


@contextmanager
def _locked(path: Path) -> Iterator[None]:
    with path.open("a+b") as lock_file:
        lock_file.seek(0)
        if sys.platform == "win32":
            import msvcrt

            deadline = time.monotonic() + _LOCK_DEADLINE_SECONDS
            while True:
                try:
                    lock_file.seek(0)
                    msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as exc:
                    if time.monotonic() >= deadline:
                        raise WorkspaceClaimError(f"Timed out locking {path}") from exc
                    time.sleep(0.01)
        else:
            import fcntl

            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if sys.platform == "win32":
                import msvcrt

                lock_file.seek(0)
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.GetExitCodeProcess.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)
        if not handle:
            return ctypes.get_last_error() != 87  # Access denied/unknown is possibly alive.
        try:
            code = wintypes.DWORD()
            return not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError as exc:
        return exc.errno != errno.ESRCH
    return True


def _read_claim(path: Path) -> dict[str, JsonValue]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise WorkspaceClaimError(f"Cannot read claim {path}") from exc
    if not isinstance(data, dict):
        raise WorkspaceClaimError(f"Cannot read claim {path}")
    return data


def _require_settled(data: dict[str, JsonValue]) -> None:
    if _PENDING in data:
        raise WorkspaceClaimError(
            "Kubernetes PVC creation is unconfirmed; verify requests and ownership manually."
        )


@dataclass(frozen=True, slots=True)
class WorkspaceClaim:
    """Claim owned by this process; release removes only its own token."""

    run_id: str
    path: Path
    token: str

    def _owned(self) -> dict[str, JsonValue]:
        data = _read_claim(self.path)
        if data.get("token") != self.token or data.get("run_id") != self.run_id:
            raise WorkspaceClaimError(f"Workspace claim token mismatch for {self.run_id}")
        return data

    def begin_kubernetes_create(self, target: str, name: str) -> None:
        """Fence the reservation before sending the first retained PVC POST."""
        self._update_create({"target": target, "name": name}, confirm=False)

    def confirm_kubernetes_create(self, target: str, name: str) -> None:
        """Clear only the exact intent after a definitive receipt."""
        self._update_create({"target": target, "name": name}, confirm=True)

    def _update_create(self, intent: dict[str, JsonValue], *, confirm: bool) -> None:
        try:
            with _locked(self.path.with_suffix(".lock")), ExitStack() as cleanup:
                data = self._owned()
                if data.get("pid") != os.getpid():
                    raise WorkspaceClaimError("Workspace claim owner mismatch")
                if confirm:
                    if data.get(_PENDING) != intent:
                        raise WorkspaceClaimError(
                            "Kubernetes create intent mismatch; verify ownership manually."
                        )
                    del data[_PENDING]
                else:
                    _require_settled(data)
                    data[_PENDING] = intent

                # Close before replacement on Windows; never unlink the live claim.
                with tempfile.NamedTemporaryFile(
                    mode="w", encoding="utf-8", dir=self.path.parent, delete=False
                ) as file:
                    temporary = Path(file.name)
                    cleanup.callback(temporary.unlink, missing_ok=True)
                    json.dump(data, file)
                    file.flush()
                    os.fsync(file.fileno())
                os.replace(temporary, self.path)
                cleanup.pop_all()
        except OSError as exc:
            raise WorkspaceClaimError(
                "Cannot update Kubernetes create intent; verify ownership manually."
            ) from exc

    def release(self) -> None:
        """Remove this claim if its token still matches, preserving replacements."""
        with _locked(self.path.with_suffix(".lock")):
            if not exists_strict(self.path):
                return
            _require_settled(self._owned())
            self.path.unlink()


def acquire_workspace_claim(run_id: str) -> WorkspaceClaim:
    """Acquire a local-machine claim, reclaiming only a confirmed dead owner."""
    path = workspace_claim_path(run_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    with _locked(path.with_suffix(".lock")):
        if exists_strict(path):
            data = _read_claim(path)
            _require_settled(data)
            pid = data.get("pid")
            if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
                raise WorkspaceClaimError(
                    f"Invalid owner PID in workspace claim {path}; inspect the owner before "
                    "removing the claim manually"
                )
            if _pid_alive(pid):
                raise WorkspaceClaimError(f"Workspace claim for {run_id} is held by PID {pid}")
            path.unlink()
        token = uuid.uuid4().hex
        payload = {
            "pid": os.getpid(),
            "run_id": run_id,
            "created_at": datetime.now(UTC).isoformat(),
            "token": token,
        }
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as file:
            json.dump(payload, file)
    return WorkspaceClaim(run_id, path, token)
