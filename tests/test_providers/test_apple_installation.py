"""Local build and resolution without macOS tools or a real model."""

from __future__ import annotations

import struct
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from conductor.exceptions import ProviderError
from conductor.providers._apple import build, installation

VERSION = "1.2.3b4"
MACHO = struct.pack("<IIII", 0xFEEDFACF, 0x0100000C, 0, 2)


@pytest.fixture
def mac(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(installation, "sys", SimpleNamespace(platform="darwin", prefix=tmp_path))
    monkeypatch.setattr(installation.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(installation.platform, "mac_ver", lambda: ("27.1", (), ""))
    monkeypatch.setattr(installation.importlib.metadata, "version", lambda name: VERSION)
    run = Mock(side_effect=AssertionError("unexpected command"))
    monkeypatch.setattr(build.subprocess, "run", run)
    monkeypatch.setattr(build, "check_build", AsyncMock())
    return run


@pytest.fixture
def installed(mac: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    if sys.platform == "win32":
        pytest.skip("requires POSIX ownership and executable bits")

    def compile_helper(work: Path, version: str, executable: Path) -> None:
        assert version == VERSION
        executable.write_bytes(MACHO)

    monkeypatch.setattr(build, "_compile", compile_helper)
    return build.install()


def test_only_packaged_sources_in_private_workdir(
    mac: Mock, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", str(tmp_path))
    monkeypatch.setenv("DEVELOPER_DIR", str(tmp_path))
    (tmp_path / "Extra.swift").touch()
    mac.side_effect = [SimpleNamespace(stdout="27.3\n"), None]
    work = tmp_path / "stage"
    work.mkdir()
    build._compile(work, VERSION, work / "output")
    command = mac.call_args.args[0]
    assert command[:4] == ["/usr/bin/xcrun", "--sdk", "macosx", "swiftc"]
    assert mac.call_args.kwargs["cwd"] == work
    assert "DEVELOPER_DIR" not in mac.call_args.kwargs["env"]
    assert str(tmp_path) not in mac.call_args.kwargs["env"]["PATH"]
    assert [p for p in command if str(p).endswith(".swift")] == [
        *installation.SOURCES,
        work / "Version.swift",
    ]
    assert VERSION in (work / "Version.swift").read_text()


@pytest.mark.parametrize("sdk", [FileNotFoundError(), SimpleNamespace(stdout="26.5")])
def test_missing_or_old_toolchain_never_activates(mac: Mock, sdk: object) -> None:
    mac.side_effect = [sdk]
    with pytest.raises(ProviderError, match="Command Line Tools"):
        build.install()
    assert not installation.helper_installed()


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
    for action in (installation.resolve_helper, build.install):
        with pytest.raises(ProviderError, match="macOS 27") as result:
            action()
        assert not result.value.is_retryable
    mac.assert_not_called()


def test_only_matching_prefix_is_used(
    installed: Path, tmp_path: Path, mac: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert (
        installed
        == tmp_path.resolve() / "libexec/conductor-apple" / VERSION / "local/conductor-apple"
    )
    assert installation.helper_installed()
    assert installation.resolve_helper() == installed
    monkeypatch.setattr(installation.importlib.metadata, "version", lambda name: "1.2.4")
    monkeypatch.setenv("PATH", str(installed.parent))
    monkeypatch.setenv("CONDUCTOR_HOME", str(installed.parent))
    monkeypatch.chdir(installed.parent)
    assert not installation.helper_installed()
    with pytest.raises(ProviderError, match="1.2.4 is missing") as exc:
        installation.resolve_helper()
    assert "conductor provider apple setup" in str(exc.value)
    mac.assert_not_called()


@pytest.mark.parametrize(
    "change", ["binary", "receipt", "source", "symlink", "permissions", "arch"]
)
def test_changed_build_is_refused(
    installed: Path, tmp_path: Path, change: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if change == "binary":
        installed.write_bytes(MACHO + b"changed")
    elif change == "receipt":
        installed.with_name(installation.RECEIPT).unlink()
    elif change == "source":
        source = tmp_path / "changed.swift"
        source.write_bytes(b"changed")
        monkeypatch.setattr(installation, "SOURCES", (source,))
    elif change == "symlink":
        other = installed.rename(tmp_path / "other")
        installed.symlink_to(other)
    elif change == "permissions":
        installed.chmod(0o777)
    else:
        installed.write_bytes(b"wrong architecture")
    with pytest.raises(ProviderError) as exc:
        installation.resolve_helper()
    assert not exc.value.is_retryable


@pytest.mark.parametrize("failure", ["compiler", "probe", "activation"])
def test_failed_rebuild_preserves_previous_build(
    installed: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    if failure == "compiler":
        monkeypatch.setattr(
            build, "_compile", Mock(side_effect=subprocess.CalledProcessError(1, "swiftc"))
        )
    elif failure == "probe":
        monkeypatch.setattr(
            build, "check_build", AsyncMock(side_effect=ProviderError("wrong build"))
        )
    else:
        monkeypatch.setattr(build, "_activate", Mock(side_effect=OSError("interrupted")))
    with pytest.raises((ProviderError, subprocess.CalledProcessError, OSError)):
        build.install()
    assert installation.resolve_helper() == installed
    assert list(installed.parent.parent.iterdir()) == [installed.parent]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin atomic directory exchange")
def test_rebuild_repairs_modified_helper(installed: Path) -> None:
    installed.write_bytes(b"broken")
    assert build.install() == installed
    assert installation.resolve_helper().read_bytes() == MACHO
