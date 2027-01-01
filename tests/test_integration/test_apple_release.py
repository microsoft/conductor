"""Run the candidate builder with an inert executable and fake Apple utilities."""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import os
import plistlib
import sys
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from conductor.providers._apple import installation

SCRIPT = Path(__file__).resolve().parents[2] / ".github/scripts/apple-release.py"


@pytest.fixture
def builder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    spec = importlib.util.spec_from_file_location("apple_release", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(module, "run", Mock(side_effect=AssertionError("unexpected command")))
    monkeypatch.setattr(installation, "install_archive", Mock(return_value=tmp_path / "a/b/c"))
    monkeypatch.setattr(installation, "resolve_helper", Mock(return_value=tmp_path / "verified"))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "outputs"))
    monkeypatch.setenv("APPLE_TEAM_ID", installation.TEAM_ID)
    monkeypatch.setenv("APPLE_SIGNING_IDENTITY", "a" * 40)
    return module


_PEER = """
import json, sys

mode = sys.argv[1]
request = json.loads(sys.stdin.buffer.readline())
assert request == {"v": 1, "kind": "describe", "id": "release"}
if mode == "stall":
    sys.stdin.buffer.read()
    sys.exit(1)
result = dict(v=1, kind="result", id=request["id"], version="1.2.3", available=True,
              reason=None, os="macOS 27", variant="local", context_size=4096)
if mode == "unavailable":
    result.update(available=False, reason="modelNotReady", variant=None, context_size=None)
elif mode == "boolean":
    result["v"] = True
elif mode == "incomplete":
    del result["context_size"]
elif mode == "wrong-build":
    result["version"] = "1.2.4"
elif mode == "wrong-protocol":
    result["v"] = 2
elif mode == "error":
    result = dict(v=1, id=request["id"], kind="error", code="unavailable", message="private")
line = b"private frame" if mode == "malformed" else json.dumps(result).encode()
sys.stderr.write("private diagnostic\\n")
sys.stdout.buffer.write(line + b"\\n")
sys.stdout.buffer.flush()
assert not sys.stdin.buffer.read()
if mode == "duplicate":
    sys.stdout.buffer.write(line + b"\\n")
sys.exit(1 if mode == "bad-exit" else 0)
"""


@pytest.fixture
async def peer(monkeypatch: pytest.MonkeyPatch) -> asyncio.Future[asyncio.subprocess.Process]:
    started = asyncio.get_running_loop().create_future()
    spawn = asyncio.create_subprocess_exec

    async def launch(mode: Path, **options: Any) -> asyncio.subprocess.Process:
        if os.name == "nt":
            options["env"]["SystemRoot"] = os.environ["SYSTEMROOT"]
        child = await spawn(sys.executable, "-I", "-S", "-c", _PEER, mode, **options)
        started.set_result(child)
        return child

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    return started


@pytest.mark.parametrize(
    ("mode", "failure"),
    [
        ("ready", None),
        ("unavailable", None),
        ("boolean", "protocol"),
        ("incomplete", "protocol"),
        ("malformed", "protocol"),
        ("error", "protocol"),
        ("wrong-protocol", "protocol"),
        ("wrong-build", "expected build"),
        ("duplicate", "protocol"),
        ("bad-exit", "exit cleanly"),
    ],
)
async def test_check_build(
    builder: ModuleType,
    peer: asyncio.Future[asyncio.subprocess.Process],
    capfd: pytest.CaptureFixture[str],
    mode: str,
    failure: str | None,
) -> None:
    if failure:
        with pytest.raises(SystemExit, match=failure) as exc:
            await builder.check_build(Path(mode), "1.2.3")
        assert "private" not in str(exc.value)
    else:
        await builder.check_build(Path(mode), "1.2.3")
    assert peer.result().returncode is not None
    assert "private" not in capfd.readouterr().err


async def test_cancelled_probe_reaps_peer(
    builder: ModuleType, peer: asyncio.Future[asyncio.subprocess.Process]
) -> None:
    async with asyncio.timeout(10):
        probe = asyncio.create_task(builder.check_build(Path("stall"), "1.2.3"))
        child = await peer
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        assert child.returncode is not None


@pytest.mark.parametrize("key", ["APPLE_TEAM_ID", "APPLE_SIGNING_IDENTITY"])
def test_unconfigured_signing_never_runs_a_tool(
    builder: ModuleType, monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    monkeypatch.delenv(key)
    with pytest.raises(SystemExit, match="approved Apple team"):
        builder.sign(Path("unsigned"), "v1.0.0", Path("out"))
    builder.run.assert_not_called()


@pytest.mark.parametrize("failure", ["rejected", "invalid-ticket", "untrusted", ""])
def test_only_verified_stapled_bytes_can_be_exported(
    builder: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    monkeypatch.setattr(builder, "check_build", AsyncMock())
    app = tmp_path / installation.APP
    executable = app / installation.EXECUTABLE
    executable.parent.mkdir(parents=True)
    executable.write_bytes(b"harmless fixture")
    (app / "Contents/Info.plist").write_bytes(plistlib.dumps({}))
    destination = tmp_path / "out"
    ticket = app / "Contents/CodeResources"

    def fake(*args: str | Path) -> str:
        if "notarytool" in args:
            with zipfile.ZipFile(tmp_path / "submit.zip") as submission:
                assert f"{app.name}/Contents/CodeResources" not in submission.namelist()
            return '{"status":"Invalid"}' if failure == "rejected" else '{"status":"Accepted"}'
        if "staple" in args:
            ticket.write_bytes(b"ticket")
        if "validate" in args and failure == "invalid-ticket":
            raise ValueError("invalid-ticket")
        return ""

    monkeypatch.setattr(builder, "run", fake)
    if failure == "untrusted":
        monkeypatch.setattr(installation, "install_archive", Mock(side_effect=ValueError(failure)))
    if failure:
        with pytest.raises((SystemExit, ValueError), match="Accepted|invalid-ticket|untrusted"):
            builder.sign(app, "v1.2.3-beta.2", destination)
        assert not destination.exists()
        assert not Path(os.environ["GITHUB_OUTPUT"]).exists()
        builder.check_build.assert_not_called()
        return

    builder.sign(app, "v1.2.3-beta.2", destination)
    archive = destination / installation.ASSET
    with zipfile.ZipFile(archive) as bundle:
        assert bundle.read(f"{app.name}/Contents/CodeResources") == b"ticket"
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    assert archive.with_suffix(".zip.sha256").read_bytes() == f"{digest}  {archive.name}\n".encode()
    assert Path(os.environ["GITHUB_OUTPUT"]).read_text() == f"sha256={digest}\n"
    builder.check_build.assert_awaited_once_with(tmp_path / "verified", "1.2.3b2")
