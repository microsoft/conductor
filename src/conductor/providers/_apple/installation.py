"""Install and resolve the version-matched, notarized Apple helper bundle."""

from __future__ import annotations

import hashlib
import importlib.metadata
import os
import platform
import plistlib
import stat
import struct
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from xml.parsers.expat import ExpatError

from packaging.version import Version

from conductor.exceptions import ProviderError
from conductor.filesystem import is_file_strict

ASSET = "conductor-apple-darwin-arm64.zip"
APP = "ConductorApple.app"
EXECUTABLE = Path("Contents/MacOS/conductor-apple")
IDENTIFIER = "com.github.microsoft.conductor.apple"
# Microsoft Corporation's public Developer ID. Never learn this from a download,
# workflow setting, signing certificate presented by the helper, or environment.
TEAM_ID = "UBF8T346G9"
_REQUIREMENT = (
    f'identifier "{IDENTIFIER}" and anchor apple generic'
    " and certificate 1[field.1.2.840.113635.100.6.2.6] exists"
    " and certificate leaf[field.1.2.840.113635.100.6.1.13] exists"
    f' and certificate leaf[subject.OU] = "{TEAM_ID}"'
)
_FILES = (
    "Contents/Info.plist",
    "Contents/_CodeSignature/CodeResources",
    "Contents/CodeResources",  # The stapled ticket, not just the signature.
    EXECUTABLE.as_posix(),
)
_MAX_BYTES = 64 * 1024 * 1024


def _error(reason: str) -> ProviderError:
    return ProviderError(
        f"Apple helper {reason}.",
        suggestion="On macOS 27+ Apple Silicon, rerun install.sh --release v<CLI-version> "
        "or install the matching signed helper from the release.",
        provider_name="apple",
        is_retryable=False,
    )


def _location() -> tuple[Path, str]:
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
    app = prefix / "libexec" / "conductor-apple" / version / APP
    if (app / EXECUTABLE).resolve() != app / EXECUTABLE:
        raise _error("installation contains an unexpected symlink")
    return app, version


def helper_installed() -> bool:
    """Check presence only; no subprocess, network, or model access."""
    try:
        app, _ = _location()
        return is_file_strict(app / EXECUTABLE) and os.access(app / EXECUTABLE, os.X_OK)
    except (ProviderError, OSError, RuntimeError):
        return False


def _verify(app: Path, version: str) -> Path:
    executable = app / EXECUTABLE
    if not is_file_strict(executable) or not os.access(executable, os.X_OK):
        raise _error(f"for conductor-cli {version} is missing or not executable")
    for name in _FILES:
        path = app / name
        if path.resolve() != path or not is_file_strict(path):
            raise _error("bundle is incomplete or contains a symlink")
    with executable.open("rb") as stream:
        # Thin little-endian MH_MAGIC_64, CPU_TYPE_ARM64, ARM64_ALL, MH_EXECUTE.
        if stream.read(16) != struct.pack("<IIII", 0xFEEDFACF, 0x0100000C, 0, 2):
            raise _error("is not a native arm64 Mach-O executable")
    try:
        with (app / "Contents/Info.plist").open("rb") as stream:
            info = plistlib.load(stream)
    except (plistlib.InvalidFileException, ValueError, ExpatError) as exc:
        raise _error("has invalid bundle metadata") from exc
    if (
        not isinstance(info, dict)
        or info.get("CFBundleIdentifier") != IDENTIFIER
        or info.get("CFBundleExecutable") != EXECUTABLE.name
        or info.get("ConductorVersion") != version
        or info.get("ConductorProtocol") != "1"
    ):
        raise _error(f"bundle identity, protocol or version does not match conductor-cli {version}")
    for check, argv in (
        (
            "signature or signing identity",
            [
                "/usr/bin/codesign",
                "--verify",
                "--strict",
                "--all-architectures",
                f"-R={_REQUIREMENT}",
            ],
        ),
        ("Gatekeeper notarization", ["/usr/sbin/spctl", "--assess", "--type", "execute"]),
    ):
        try:
            subprocess.run(
                [*argv, str(app)],
                check=True,
                env={"PATH": "/usr/bin:/bin:/usr/sbin:/sbin"},
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _error(f"failed {check} verification") from exc
    return executable


def resolve_helper() -> Path:
    """Verify the installed bundle before every launch, without executing it."""
    try:
        app, version = _location()
        return _verify(app, version)
    except (OSError, RuntimeError) as exc:
        raise _error("installation cannot be read") from exc


def _activate(staged: Path, app: Path) -> None:
    if not app.exists():
        os.replace(staged, app)
        return
    # POSIX rename cannot replace a nonempty directory. Darwin's RENAME_SWAP
    # keeps the old bundle in place until the verified replacement is visible.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renamex_np(os.fsencode(staged), os.fsencode(app), 0x00000002):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def install_archive(archive: Path, tag: str) -> Path:
    """Verify a local release asset and its adjacent checksum, then activate it."""
    app, version = _location()
    if not tag.startswith("v") or str(Version(tag[1:])) != version:
        raise _error(f"release does not match conductor-cli {version}")
    checksum = archive.with_name(archive.name + ".sha256")
    if archive.stat().st_size > _MAX_BYTES or checksum.stat().st_size > 256:
        raise _error("download exceeds size limit")
    app.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=app.parent) as work, archive.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
        if checksum.read_bytes() != f"{digest}  {ASSET}\n".encode():
            raise _error("archive checksum mismatch")
        staged = Path(work) / APP
        with zipfile.ZipFile(stream) as bundle:
            # Never use archive-controlled paths, permissions or links.
            if sorted(bundle.namelist()) != sorted(f"{APP}/{name}" for name in _FILES):
                raise _error("archive has unexpected contents")
            if sum(item.file_size for item in bundle.infolist()) > _MAX_BYTES:
                raise _error("unpacked bundle exceeds size limit")
            for name in _FILES:
                path = staged / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(bundle.read(f"{APP}/{name}"))
        (staged / EXECUTABLE).chmod(stat.S_IRWXU)
        _verify(staged, version)
        _activate(staged, app)
    return app / EXECUTABLE


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(f"Usage: python -m conductor.providers._apple.installation {ASSET} vX.Y.Z")
    try:
        install_archive(Path(sys.argv[1]), sys.argv[2])
    except (ProviderError, OSError, ValueError, zipfile.BadZipFile) as exc:
        sys.exit(str(exc))
