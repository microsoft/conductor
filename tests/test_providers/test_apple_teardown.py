"""Lease changes, interrupts and deadlines through the real Apple provider and a fake child."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from conductor.config.schema import AgentDef
from conductor.exceptions import ProviderError
from conductor.mcp.manager import MCPManager
from conductor.providers._apple.client import AppleClient, _Channel
from conductor.providers.apple import AppleProvider

_HELPER = Path(__file__).parents[1] / "fixtures/apple/fake_helper.py"


def _provider() -> AppleProvider:
    provider = AppleProvider(mcp_servers={"local": {"command": "fake"}})
    provider._client = AppleClient(command=[sys.executable, str(_HELPER), "cwd"])
    return provider


@pytest.mark.parametrize("retarget", [True, False], ids=["symlink", "replaced-directory"])
async def test_stdio_and_helper_follow_the_same_physical_directory(
    retarget: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    if not retarget and sys.platform == "win32":
        pytest.skip("Windows locks the working directory of a running child against rename.")
    target = tmp_path / "first"
    target.mkdir()
    authored = target
    if retarget:
        authored = tmp_path / "current"
        try:
            authored.symlink_to(target, target_is_directory=True)
        except OSError as exc:
            if sys.platform != "win32" or exc.winerror != 1314:
                raise
            pytest.skip(f"Directory symlinks unavailable: {exc}")
    opened: list[tuple[MCPManager, str]] = []
    closed: list[MCPManager] = []

    async def connect(self: MCPManager, name: str, cwd: str, **kwargs: Any) -> list[dict[str, Any]]:
        assert len(closed) == len(opened)
        opened.append((self, cwd))
        self.sessions[name] = object()
        self.tools[name] = [
            {"server": name, "original_name": "read", "input_schema": {"type": "object"}}
        ]
        return self.tools[name]

    async def close(self: MCPManager, *, strict: bool) -> None:
        assert strict
        closed.append(self)

    monkeypatch.setattr(MCPManager, "connect_server", connect)
    monkeypatch.setattr(MCPManager, "close", close)
    monkeypatch.setattr(MCPManager, "call_agent_tool", AsyncMock(return_value=("ok", False, False)))
    provider = _provider()
    agent = AgentDef(name="worker", working_dir=str(authored))
    try:
        first = await provider.execute(agent, {}, "first")
        assert Path(json.loads(first.content["result"])[0]).samefile(target)
        assert Path(opened[0][1]) == target.resolve()
        if retarget:
            target = tmp_path / "second"
            target.mkdir()
            authored.unlink()
            authored.symlink_to(target, target_is_directory=True)
        else:
            target.rename(tmp_path / "old")
            target.mkdir()
        second = await provider.execute(agent, {}, "second")
        assert closed == [opened[0][0]]
        assert Path(json.loads(second.content["result"])[0]).samefile(target)
        assert Path(opened[1][1]) == target.resolve()
    finally:
        await provider.close()
    assert closed == [owner for owner, _ in opened]


@pytest.mark.parametrize("failed_close", [True, False])
async def test_interrupted_discovery_requires_confirmed_cleanup_before_pause(
    failed_close: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signal = asyncio.Event()
    closed: list[MCPManager] = []

    async def discover(self: MCPManager, **kwargs: Any) -> None:
        signal.set()
        await asyncio.Event().wait()

    async def close(self: MCPManager, *, strict: bool) -> None:
        assert strict
        closed.append(self)
        if failed_close and len(closed) == 1:
            raise RuntimeError("private detail")

    monkeypatch.setattr(MCPManager, "connect_server", discover)
    monkeypatch.setattr(MCPManager, "close", close)
    provider = _provider()
    agent = AgentDef(name="worker", working_dir=str(tmp_path))
    try:
        async with asyncio.timeout(10):
            work = provider.execute(agent, {}, "go", interrupt_signal=signal)
            if failed_close:
                with pytest.raises(ProviderError, match="cleanup is unconfirmed") as caught:
                    await work
                assert caught.value.failure_kind is None and not caught.value.is_retryable
                assert "private detail" not in str(caught.value)
            else:
                assert (await work).partial
        assert len(closed) == 1
        assert not provider._client._gate.locked()
    finally:
        await provider.close()
    assert closed == [closed[0]] * (2 if failed_close else 1)


@pytest.mark.parametrize("failed_shutdown", [True, False])
async def test_outer_deadline_does_not_mask_failed_helper_shutdown(
    failed_shutdown: bool, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _Channel._shutdown
    joined = asyncio.Event()

    async def shutdown(self: _Channel) -> None:
        await original(self)
        joined.set()
        if failed_shutdown:
            raise OSError("private detail")

    deadline = asyncio.timeout(10)

    async def discover(self: MCPManager, **kwargs: Any) -> None:
        deadline.reschedule(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    monkeypatch.setattr(MCPManager, "connect_server", discover)
    monkeypatch.setattr(_Channel, "_shutdown", shutdown)
    provider = _provider()
    agent = AgentDef(name="worker", working_dir=str(tmp_path))
    try:
        with pytest.raises(ProviderError if failed_shutdown else TimeoutError) as caught:
            async with deadline:
                await provider.execute(agent, {}, "go", interrupt_signal=asyncio.Event())
        assert deadline.expired() and joined.is_set()
        assert not provider._client._gate.locked()
        if isinstance(caught.value, ProviderError):
            assert "shutdown" in str(caught.value)
            assert caught.value.failure_kind is None and not caught.value.is_retryable
    finally:
        monkeypatch.setattr(_Channel, "_shutdown", original)
        await provider.close()
