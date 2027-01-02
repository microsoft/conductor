"""Exercise the local build handshake with an inert executable."""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from conductor.cli.app import app
from conductor.exceptions import ProviderError
from conductor.providers._apple import build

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


@pytest.mark.parametrize("args", [[], ["claude"], ["unknown"]])
def test_setup_requires_a_supported_provider(args: list[str]) -> None:
    with patch.object(build, "install") as install:
        result = CliRunner().invoke(app, ["provider", "setup", *args])
    assert result.exit_code == 2
    assert "apple" in result.output
    install.assert_not_called()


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
    peer: asyncio.Future[asyncio.subprocess.Process],
    capfd: pytest.CaptureFixture[str],
    mode: str,
    failure: str | None,
) -> None:
    if failure:
        with pytest.raises(ProviderError, match=failure) as exc:
            await build.check_build(Path(mode), "1.2.3")
        assert "private" not in str(exc.value)
    else:
        await build.check_build(Path(mode), "1.2.3")
    assert peer.result().returncode is not None
    assert "private" not in capfd.readouterr().err


async def test_cancelled_probe_reaps_peer(peer: asyncio.Future[asyncio.subprocess.Process]) -> None:
    async with asyncio.timeout(10):
        probe = asyncio.create_task(build.check_build(Path("stall"), "1.2.3"))
        child = await peer
        probe.cancel()
        with pytest.raises(asyncio.CancelledError):
            await probe
        assert child.returncode is not None
