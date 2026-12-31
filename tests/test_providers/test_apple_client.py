"""Real, synthetic child processes exercise both sides of the Apple lease."""

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from conductor import redaction
from conductor.exceptions import ProviderError
from conductor.providers._apple import installation
from conductor.providers._apple.client import AppleClient, ApplePeer, _Channel
from conductor.providers._apple.protocol import AppleError

FIXTURES = Path(__file__).parents[1] / "fixtures/apple"
FRAMES = json.loads((FIXTURES / "frames.json").read_text())


def _client(mode: str = "normal") -> AppleClient:
    return AppleClient(command=[sys.executable, str(FIXTURES / "fake_helper.py"), mode])


def _params(example: str = "text") -> dict[str, Any]:
    return {k: v for k, v in FRAMES[example][0].items() if k not in ("id", "kind", "v")}


async def _started(path: Path) -> None:
    async with asyncio.timeout(10):
        while not (path / "started").is_file():
            await asyncio.sleep(0.01)


async def test_fragmented_unicode_pressure_and_repairs(tmp_path: Path) -> None:
    client = _client("fragment")
    params = _params() | {"prompt": "one\ntwo 🌊"}
    async with client.lease(str(tmp_path)) as peer:
        count = await peer.request("count_tokens", params)
        assert count["tokens"] == len(params["prompt"]) + 10
        result = await peer.request("generate", params)
        assert result["text"] == params["prompt"]
        with pytest.raises(AppleError, match="parameters"):
            await peer.request("generate", _params("repair"))
        repair = _params("repair") | {"session_id": params["session_id"]}
        await peer.request("count_tokens", repair)
        second = await peer.request("generate", repair)
        assert json.loads(second["text"]) == {"answer": "ok"}
        assert second["usage"] == result["usage"]
    assert peer._channel._process.returncode is None
    await client.reset()
    assert peer._channel._process.returncode == 0
    assert peer._channel._reader.done()
    async with client.lease(str(tmp_path)) as fresh:
        assert fresh._channel is not peer._channel
    await client.close()
    await client.close()


async def test_same_cwd_reuses_child_but_never_session_authority(tmp_path: Path) -> None:
    client = _client()
    async with client.lease(str(tmp_path)) as probe:
        pid = probe._channel._process.pid
    async with client.lease(str(tmp_path)) as first:
        assert first._channel._process.pid == pid
        await first.request("generate", _params())
    async with client.lease(str(tmp_path)) as second:
        assert second._channel._process.pid == pid
        with pytest.raises(AppleError, match="unexpected"):
            await first.request("generate", _params())
        with pytest.raises(AppleError, match="parameters"):
            await second.request("generate", _params() | {"repair": True})
        result = await second.request("generate", _params() | {"session_id": "fresh"})
        assert result["text"] == "Say hello"
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    async with client.lease(str(elsewhere)) as third:
        assert first._channel._process.returncode == 0
        assert third._channel._process.pid != pid
    await client.close()


@pytest.mark.skipif(os.name == "nt", reason="Windows locks a running child's working directory")
async def test_replaced_working_directory_retires_previous_child(tmp_path: Path) -> None:
    client = _client("cwd")
    cwd = tmp_path / "workspace"
    cwd.mkdir()
    try:
        async with client.lease(str(cwd)) as first:
            assert first.cwd == str(cwd.resolve())
        cwd.rename(tmp_path / "previous")
        cwd.mkdir()
        async with client.lease(str(cwd)) as second:
            assert first._channel._process.returncode == 0
            response = await second.request("generate", _params())
            assert Path(json.loads(response["text"])[0]).samefile(cwd)
    finally:
        await client.close()


async def test_reused_reader_does_not_reuse_first_lease_context(tmp_path: Path) -> None:
    client = _client()
    async with client.lease(str(tmp_path)):
        pass
    redactor = redaction.RunRedactor()
    redactor.register(["synthetic"])
    token = redaction.set_current(redactor)

    async def dispatch(frame: dict[str, Any]) -> str:
        assert redaction.current() is redactor
        return "ok"

    try:
        async with client.lease(str(tmp_path)) as peer:
            assert "synthetic" not in peer.description["variant"]
            await peer.request("generate", _params("guided"), dispatch)
    finally:
        redaction.reset_current(token)
        await client.close()


@pytest.mark.parametrize("mode", ["wrong_protocol", "wrong_build", "startup_exit"])
async def test_description_before_workflow_data(tmp_path: Path, mode: str) -> None:
    async with asyncio.timeout(10):
        with pytest.raises(AppleError) as caught:
            async with _client(mode).lease(str(tmp_path)) as peer:
                await peer.request("generate", _params())
    assert caught.value.code == ("transport" if mode == "startup_exit" else "version_mismatch")
    assert not (tmp_path / "unexpected_request").exists()


async def test_unavailable_is_described_but_cannot_generate(tmp_path: Path) -> None:
    client = _client("unavailable")
    async with client.lease(str(tmp_path)) as peer:
        assert peer.description["reason"] == "modelNotReady"
        with pytest.raises(AppleError, match="unavailable"):
            await peer.request("generate", _params())
    await client.close()


async def test_lazy_resolver_requires_absolute_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = []

    def resolve() -> Path:
        calls.append(1)
        return Path("not-from-PATH")

    monkeypatch.setattr(installation, "resolve_helper", resolve)
    client = AppleClient()
    assert not calls
    with pytest.raises(AppleError, match="could not start"):
        async with client.lease(str(tmp_path)):
            pytest.fail("accepted a relative executable")
    assert calls == [1]


@pytest.mark.parametrize(
    ("mode", "code"),
    [
        ("exit", "transport"),
        ("malformed", "protocol"),
        ("oversize", "too_large"),
        ("duplicate_result", "protocol"),
        ("refusal", "refusal"),
    ],
)
async def test_broken_child_is_retired(tmp_path: Path, mode: str, code: str) -> None:
    client = _client(mode)
    async with asyncio.timeout(10):
        with pytest.raises(AppleError) as caught:
            async with client.lease(str(tmp_path)) as peer:
                await peer.request("generate", _params() | {"prompt": "private diagnostic"})
    assert caught.value.code == code
    assert "private diagnostic" not in str(caught.value)
    assert peer._channel._process.returncode is not None
    async with client.lease(str(tmp_path)) as next_peer:
        assert next_peer is not peer
        assert (await next_peer.request("count_tokens", _params()))["tokens"] > 0
    await client.close()


async def test_callback_batch_and_no_automatic_replay(tmp_path: Path) -> None:
    calls = []

    async def callback(frame: dict[str, Any]) -> str:
        calls.append(frame["call_id"])
        await asyncio.sleep(0)
        return "blue\n🌊"

    client = _client("parallel")
    async with client.lease(str(tmp_path)) as peer:
        reply = await peer.request("generate", _params("guided"), callback)
        assert json.loads(reply["text"]) == {"answer": "ok"}
    await client.close()
    assert calls == ["first", "second"]
    calls.clear()
    with pytest.raises(AppleError, match="disconnected"):
        async with _client("lost_reply").lease(str(tmp_path)) as peer:
            await peer.request("generate", _params("guided"), callback)
    assert calls == ["first"]


async def test_success_requires_all_declared_calls_even_after_queue_drains(tmp_path: Path) -> None:
    calls = []

    async def dispatch(frame: dict[str, Any]) -> str:
        calls.append(frame["call_id"])
        return "done"

    with pytest.raises(AppleError, match="unexpected") as caught:
        async with _client("incomplete_batch").lease(str(tmp_path)) as peer:
            await peer.request("generate", _params("guided"), dispatch)
    assert caught.value.code == "protocol"
    assert calls == ["first"]


@pytest.mark.parametrize("mode", ["duplicate_call", "callback_exit", "early_result"])
async def test_pump_rejects_bad_peer_while_callback_blocked(tmp_path: Path, mode: str) -> None:
    calls = []

    async def callback(frame: dict[str, Any]) -> str:
        calls.append(frame["call_id"])
        (tmp_path / "callback_started").touch()
        await asyncio.Event().wait()
        return "never"

    async with asyncio.timeout(10):
        with pytest.raises(AppleError):
            async with _client(mode).lease(str(tmp_path)) as peer:
                await peer.request("generate", _params("guided"), callback)
    assert len(calls) <= 1
    if mode == "callback_exit":
        assert calls == ["first"]
    assert peer._channel._worker is None or peer._channel._worker.done()
    assert peer._channel._process.returncode is not None


async def test_callback_error_is_primary_and_not_on_wire(tmp_path: Path) -> None:
    error = ProviderError("synthetic private detail", is_retryable=False)

    async def callback(frame: dict[str, Any]) -> str:
        raise error

    with pytest.raises(ProviderError) as caught:
        async with _client("record_abort").lease(str(tmp_path)) as peer:
            await peer.request("generate", _params("guided"), callback)
    assert caught.value is error
    data = (tmp_path / "tool_error").read_text()
    assert "synthetic private detail" not in data
    assert json.loads(data)["code"] == "tool_failed"


@pytest.mark.parametrize("close", [False, True])
async def test_cancel_mid_callback_stops_admission_and_joins(tmp_path: Path, close: bool) -> None:
    client = _client("record_abort")
    started = asyncio.Event()
    joined = asyncio.Event()

    async def callback(frame: dict[str, Any]) -> str:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            joined.set()
        return "never"

    async def run() -> None:
        async with client.lease(str(tmp_path)) as peer:
            await peer.request("generate", _params("guided"), callback)

    async with asyncio.timeout(10):
        task = asyncio.create_task(run())
        await started.wait()
        if close:
            await client.close()
        else:
            task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert joined.is_set()
        assert json.loads((tmp_path / "cancel").read_text())["kind"] == "cancel"
        assert client._channel is None
        if close:
            with pytest.raises(AppleError, match="closed"):
                await run()
        else:
            async with client.lease(str(tmp_path)) as peer:
                assert (await peer.request("generate", _params()))["text"] == "Say hello"
            await client.close()


@pytest.mark.parametrize("mode", ["startup_stall", "ignore"])
async def test_cancel_partial_startup_or_unresponsive_child(tmp_path: Path, mode: str) -> None:
    client = _client(mode)

    async def run() -> None:
        async with client.lease(str(tmp_path)) as peer:
            await peer.request("generate", _params())

    async with asyncio.timeout(10):
        task = asyncio.create_task(run())
        await _started(tmp_path)
        assert client._channel is not None
        process = client._channel._process
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert process.returncode is not None
        assert client._channel is None
        await client.reset()


async def test_fifo_cwd_isolation_and_cancelled_waiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SYNTHETIC_SECRET", "never pass this")
    client = _client("cwd")
    active = asyncio.Event()
    release = asyncio.Event()
    order: list[int] = []
    peers: list[ApplePeer] = []
    original = Path.cwd()

    async def run(index: int) -> int:
        cwd = tmp_path / str(index)
        cwd.mkdir()
        async with client.lease(str(cwd)) as peer:
            assert all(previous._channel._process.returncode is not None for previous in peers)
            peers.append(peer)
            order.append(index)
            if not index:
                active.set()
                await release.wait()
            response = await peer.request("generate", _params())
            path, secret, argv = json.loads(response["text"])
            assert Path(path).samefile(cwd)
            assert secret is None and "Say hello" not in str(argv)
            return index

    async with asyncio.timeout(15):
        tasks = [asyncio.create_task(run(i)) for i in range(4)]
        await active.wait()
        tasks[1].cancel()
        with pytest.raises(asyncio.CancelledError):
            await tasks[1]
        independent = _client()
        async with independent.lease(str(tmp_path)) as other:
            assert (await other.request("generate", _params()))["text"] == "Say hello"
        await independent.close()
        assert order == [0]
        release.set()
        assert await asyncio.gather(tasks[0], *tasks[2:]) == [0, 2, 3]
    assert order == [0, 2, 3] and Path.cwd() == original
    await client.close()


async def test_uncertain_shutdown_is_fatal_and_disables_reuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = _Channel._shutdown

    async def uncertain(peer: _Channel) -> None:
        await original(peer)
        raise OSError("synthetic shutdown failure")

    client = _client()
    monkeypatch.setattr(_Channel, "_shutdown", uncertain)
    error = ProviderError("primary", failure_kind="provider_error")
    with pytest.raises(ProviderError) as caught:
        async with client.lease(str(tmp_path)):
            raise error
    assert caught.value is error and caught.value.failure_kind is None
    assert any("shutdown" in note for note in error.__notes__)
    with pytest.raises(AppleError, match="shutdown"):
        await client.reset()
    monkeypatch.setattr(_Channel, "_shutdown", original)
    await client.close()
