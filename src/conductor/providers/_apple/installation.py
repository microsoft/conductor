"""Resolve only the local Swift build for this Conductor installation."""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import platform
import stat
import struct
import sys
from pathlib import Path

from packaging.version import Version

from conductor.exceptions import ProviderError
from conductor.filesystem import is_file_strict
from conductor.providers._apple import protocol

EXECUTABLE = "conductor-apple"
RECEIPT = "build.sha256"
SOURCES = tuple(
    Path(__file__).resolve().parent / "swift" / name
    for name in ("AppleModel.swift", "Host.swift", "Protocol.swift")
)


def _error(reason: str) -> ProviderError:
    return ProviderError(
        f"Apple helper {reason}.",
        suggestion="On Apple Silicon with macOS 27+ and the macOS 27+ SDK, "
        "run conductor-apple-build in the same environment as conductor.",
        provider_name="apple",
        is_retryable=False,
    )


def location() -> tuple[Path, str]:
    """Return the fixed build directory and normalized CLI version."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise _error("requires native Apple Silicon and macOS 27 or later")
    major = platform.mac_ver()[0].partition(".")[0]
    if not major.isdecimal() or int(major) < 27:
        raise _error("requires native Apple Silicon and macOS 27 or later")
    try:
        version = importlib.metadata.version("conductor-cli")
        if str(Version(version)) != version:
            raise ValueError
    except (importlib.metadata.PackageNotFoundError, ValueError) as exc:
        raise _error("cannot determine the installed conductor-cli version") from exc
    prefix = Path(sys.prefix).resolve(strict=True)
    directory = prefix / "libexec" / "conductor-apple" / version / "local"
    for path in (directory, directory / EXECUTABLE, directory / RECEIPT):
        if path.resolve() != path:
            raise _error("installation contains an unexpected symlink")
    return directory, version


def helper_installed() -> bool:
    """Check presence only; no subprocess, network, or model access."""
    try:
        directory, _ = location()
        executable = directory / EXECUTABLE
        return (
            is_file_strict(executable)
            and os.access(executable, os.X_OK)
            and is_file_strict(directory / RECEIPT)
        )
    except (ProviderError, OSError, RuntimeError):
        return False


def receipt(executable: Path, version: str) -> bytes:
    """Bind a local build to its inputs and bytes, not a publisher identity."""
    hashes = [version, str(protocol.VERSION)]
    for path in (*SOURCES, executable):
        with path.open("rb") as stream:
            hashes.append(hashlib.file_digest(stream, "sha256").hexdigest())
    return ("\n".join(hashes) + "\n").encode("ascii")


def verify(directory: Path, version: str) -> Path:
    """Check the staged or installed local build without executing it."""
    executable = directory / EXECUTABLE
    record = directory / RECEIPT
    if not is_file_strict(executable) or not os.access(executable, os.X_OK):
        raise _error(f"for conductor-cli {version} is missing or not executable")
    if not is_file_strict(record) or record.stat().st_size > 1024:
        raise _error("build receipt is missing or invalid")
    for path in (directory, executable, record):
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise _error("local build must be owned by you and not writable by others")
    with executable.open("rb") as stream:
        # Thin little-endian MH_MAGIC_64, CPU_TYPE_ARM64, ARM64_ALL, MH_EXECUTE.
        if stream.read(16) != struct.pack("<IIII", 0xFEEDFACF, 0x0100000C, 0, 2):
            raise _error("is not a native arm64 Mach-O executable")
    if record.read_bytes() != receipt(executable, version):
        raise _error("does not match the local build receipt")
    return executable


def resolve_helper() -> Path:
    """Verify the local build before every launch."""
    try:
        return verify(*location())
    except (OSError, RuntimeError) as exc:
        raise _error("installation cannot be read") from exc
