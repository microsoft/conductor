"""Exercise the Apple release format without invoking a helper or macOS tools."""

from __future__ import annotations

import hashlib
import plistlib
import struct
import subprocess
import sys
import zipfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from conductor.exceptions import ProviderError
from conductor.providers._apple import installation

TAG = "v1.2.3-beta.4"
VERSION = "1.2.3b4"
MACHO = struct.pack("<IIII", 0xFEEDFACF, 0x0100000C, 0, 2)


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(installation, "sys", SimpleNamespace(platform="darwin", prefix=tmp_path))
    monkeypatch.setattr(installation.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(installation.platform, "mac_ver", lambda: ("27.1", (), ""))
    monkeypatch.setattr(installation.importlib.metadata, "version", lambda name: VERSION)
    check = Mock()
    monkeypatch.setattr(installation.subprocess, "run", check)
    return check


def _asset(
    root: Path, *, version: str = VERSION, binary: bytes = MACHO, extra: bool = False
) -> Path:
    archive = root / installation.ASSET
    info = {
        "CFBundleIdentifier": installation.IDENTIFIER,
        "CFBundleExecutable": "conductor-apple",
        "ConductorVersion": version,
        "ConductorProtocol": "1",
    }
    with zipfile.ZipFile(archive, "w") as bundle:
        prefix = f"{installation.APP}/Contents/"
        bundle.writestr(prefix + "Info.plist", plistlib.dumps(info))
        bundle.writestr(prefix + "_CodeSignature/CodeResources", b"signature")
        bundle.writestr(prefix + "CodeResources", b"ticket")
        bundle.writestr(prefix + "MacOS/conductor-apple", binary)
        if extra:
            bundle.writestr("../../outside", b"not allowed")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    archive.with_suffix(".zip.sha256").write_bytes(f"{digest}  {archive.name}\n".encode())
    return archive


def test_install_and_recheck_only_the_versioned_prefix(
    tmp_path: Path, mac: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    foreign = tmp_path / "workflow"
    foreign.mkdir()
    (foreign / "conductor-apple").write_bytes(MACHO)
    monkeypatch.chdir(foreign)
    monkeypatch.setenv("PATH", str(foreign))
    monkeypatch.setenv("CONDUCTOR_HOME", str(foreign))
    monkeypatch.setenv("APPLE_TEAM_ID", "NOTTRUSTED")
    assert not installation.helper_installed()
    with pytest.raises(ProviderError, match="missing") as missing:
        installation.resolve_helper()
    assert not missing.value.is_retryable
    mac.assert_not_called()

    binary = installation.install_archive(_asset(tmp_path), TAG)
    assert binary == (
        tmp_path / "libexec/conductor-apple" / VERSION / installation.APP / installation.EXECUTABLE
    )
    assert installation.helper_installed()
    assert mac.call_count == 2
    assert installation.resolve_helper() == binary
    assert mac.call_count == 4
    verify, assess = mac.call_args_list[-2:]
    assert verify.args[0][0] == "/usr/bin/codesign"
    assert 'subject.OU] = "UBF8T346G9"' in " ".join(verify.args[0])
    assert assess.args[0][0] == "/usr/sbin/spctl"
    assert all(call.kwargs["check"] and call.kwargs["timeout"] for call in mac.call_args_list)
    mac.side_effect = FileNotFoundError
    with pytest.raises(ProviderError, match="signature"):
        installation.resolve_helper()
    monkeypatch.setattr(installation.importlib.metadata, "version", lambda name: "1.2.4")
    assert not installation.helper_installed()
    with pytest.raises(ProviderError, match="1.2.4 is missing"):
        installation.resolve_helper()


@pytest.mark.parametrize(
    "platform,machine,os_version",
    [
        ("win32", "arm64", "27"),
        ("linux", "arm64", "27"),
        ("darwin", "x86_64", "27"),
        ("darwin", "arm64", "26.9"),
        ("darwin", "arm64", ""),
    ],
)
def test_unsupported_platform_never_probes(
    mac: Mock, monkeypatch: pytest.MonkeyPatch, platform: str, machine: str, os_version: str
) -> None:
    monkeypatch.setattr(installation.sys, "platform", platform)
    monkeypatch.setattr(installation.platform, "machine", lambda: machine)
    monkeypatch.setattr(installation.platform, "mac_ver", lambda: (os_version, (), ""))
    assert not installation.helper_installed()
    with pytest.raises(ProviderError, match="macOS 27") as result:
        installation.resolve_helper()
    assert not result.value.is_retryable
    mac.assert_not_called()


@pytest.mark.parametrize(
    "reason", ["checksum", "identity", "arm64", "unexpected", "signature", "Gatekeeper", "release"]
)
def test_bad_candidate_is_never_activated(tmp_path: Path, mac: Mock, reason: str) -> None:
    archive = _asset(
        tmp_path,
        version="1.2.2" if reason == "identity" else VERSION,
        binary=b"wrong architecture" if reason == "arm64" else MACHO,
        extra=reason == "unexpected",
    )
    if reason == "checksum":
        archive.write_bytes(b"not a zip")
    if reason in {"signature", "Gatekeeper"}:
        mac.side_effect = [None] * int(reason == "Gatekeeper") + [
            subprocess.CalledProcessError(1, "verification")
        ]
    with pytest.raises(ProviderError, match=reason) as result:
        installation.install_archive(archive, "v1.2.2" if reason == "release" else TAG)
    assert not result.value.is_retryable
    assert not installation.helper_installed()
    assert not (tmp_path / "outside").exists()
    assert not list(tmp_path.rglob(installation.APP))
    if reason not in {"signature", "Gatekeeper"}:
        mac.assert_not_called()


def test_interrupted_repair_preserves_previous_bundle(
    tmp_path: Path, mac: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = installation.install_archive(_asset(tmp_path), TAG)
    monkeypatch.setattr(installation, "_activate", Mock(side_effect=OSError("interrupted")))
    with pytest.raises(OSError, match="interrupted"):
        installation.install_archive(_asset(tmp_path, binary=MACHO + b"new"), TAG)
    assert installation.resolve_helper() == first
    assert first.read_bytes() == MACHO
    assert list(tmp_path.rglob(installation.APP)) == [first.parents[2]]


@pytest.mark.skipif(sys.platform != "darwin", reason="uses Darwin's atomic directory exchange")
def test_same_version_repair_replaces_the_bundle(tmp_path: Path, mac: Mock) -> None:
    binary = installation.install_archive(_asset(tmp_path), TAG)
    replacement = MACHO + b"replacement"
    assert installation.install_archive(_asset(tmp_path, binary=replacement), TAG) == binary
    assert binary.read_bytes() == replacement
    assert list(tmp_path.rglob(installation.APP)) == [binary.parents[2]]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink")
def test_bundle_cannot_redirect_the_executable(tmp_path: Path, mac: Mock) -> None:
    binary = installation.install_archive(_asset(tmp_path), TAG)
    foreign = tmp_path / "untrusted"
    binary.rename(foreign)
    binary.symlink_to(foreign)
    mac.reset_mock()
    assert not installation.helper_installed()
    with pytest.raises(ProviderError, match="symlink"):
        installation.resolve_helper()
    mac.assert_not_called()
