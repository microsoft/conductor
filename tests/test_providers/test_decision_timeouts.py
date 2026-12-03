from __future__ import annotations

import asyncio
from typing import Any

import pytest

from tests.test_providers.test_copilot_decisions import FakeTransport, _provider, _request


async def test_blocked_decision_send_obeys_local_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    provider, _ = _provider(transport)
    cancelled = asyncio.Event()

    async def blocked_send(_params: dict[str, Any]) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    transport.handlers["decisions.ask"] = blocked_send
    monkeypatch.setattr("conductor.providers.copilot._DECISION_RPC_GRACE_SECONDS", 0)

    async with asyncio.timeout(1):
        outcome = await provider.ask_decisions(_request(timeout_ms=10))

    assert outcome.error_kind == "timeout"
    assert cancelled.is_set()
    assert transport.calls[-1][2] == 0.01


async def test_blocked_discovery_send_expires_advisory_and_is_not_cached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    provider, _ = _provider(transport)
    cancelled = asyncio.Event()

    async def blocked_send(_params: dict[str, Any]) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    transport.handlers["models.list"] = blocked_send
    monkeypatch.setattr("conductor.providers.copilot._DECISION_DISCOVERY_TIMEOUT_SECONDS", 0.01)

    async with asyncio.timeout(1):
        outcome = await provider.ask_decisions(_request())
        second_outcome = await provider.ask_decisions(_request())

    assert outcome.error_kind is None
    assert second_outcome.error_kind is None
    assert cancelled.is_set()
    assert transport.methods() == ["models.list", "decisions.ask", "models.list", "decisions.ask"]
    assert transport.calls[0][2] == 0.01
    assert provider._decision_catalog is None
    assert not provider._decision_discovery_lock.locked()


async def test_discovery_lock_contention_expires_advisory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transport = FakeTransport()
    provider, _ = _provider(transport)
    monkeypatch.setattr("conductor.providers.copilot._DECISION_DISCOVERY_TIMEOUT_SECONDS", 0.01)

    async with asyncio.timeout(1):
        async with provider._decision_discovery_lock:
            outcome = await provider.ask_decisions(_request())
            assert provider._decision_discovery_lock.locked()

    assert outcome.error_kind is None
    assert transport.methods() == ["decisions.ask"]
    assert provider._decision_catalog is None


@pytest.mark.parametrize("method", ["models.list", "decisions.ask"])
async def test_external_cancellation_of_blocked_send_propagates(method: str) -> None:
    transport = FakeTransport()
    provider, _ = _provider(transport)
    entered = asyncio.Event()
    cancelled = asyncio.Event()

    async def blocked_send(_params: dict[str, Any]) -> None:
        entered.set()
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    transport.handlers[method] = blocked_send
    task = asyncio.create_task(provider.ask_decisions(_request()))
    try:
        async with asyncio.timeout(1):
            await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    assert cancelled.is_set()
    assert not provider._decision_discovery_lock.locked()
    assert transport.methods() == (
        ["models.list"] if method == "models.list" else ["models.list", "decisions.ask"]
    )


async def test_outer_timeout_during_discovery_lock_contention_propagates() -> None:
    transport = FakeTransport()
    provider, _ = _provider(transport)

    async with provider._decision_discovery_lock:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await provider.ask_decisions(_request())
        assert provider._decision_discovery_lock.locked()

    assert transport.methods() == []
