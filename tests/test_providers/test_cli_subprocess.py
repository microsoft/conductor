"""Real-process tests for the CLI streaming subprocess boundary."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import sys
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from conductor.exceptions import ProviderError
from conductor.providers import _cli_subprocess, diagnostics
from conductor.providers._cli_subprocess import (
    SubprocessStreamResult,
    approval_prompt,
    run_cli_command,
    run_streaming_subprocess,
    sanitize_cli_stderr,
)
from conductor.providers.cursor import CursorProvider


@pytest.fixture
def fake_cli(tmp_path: Path) -> Path:
    script = tmp_path / "cli.py"
    script.write_text(
        """
import os, signal, subprocess, sys, time
from pathlib import Path

mode = sys.argv[1]
if mode == "grandchild":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    Path(sys.argv[2]).write_text(str(os.getpid()))
    while True:
        time.sleep(.05)
if mode == "hold":
    Path(sys.argv[2]).write_text(str(os.getpid()))
    subprocess.Popen([sys.executable, __file__, "grandchild", sys.argv[3]])
    while not Path(sys.argv[3]).exists():
        time.sleep(.01)
    if len(sys.argv) > 4 and sys.argv[4] == "exit":
        print("ready", flush=True)
        sys.exit(0)
    while True:
        time.sleep(.05)
if mode == "sleep":
    Path(sys.argv[2]).write_text(str(os.getpid()))
    while True:
        time.sleep(.05)
if mode == "large":
    try:
        sys.stdout.write("x" * (17 * 1024 * 1024))
        sys.stdout.flush()
    except BrokenPipeError:
        pass
    time.sleep(5)
if mode == "callback":
    print("line", flush=True)
    time.sleep(5)
if mode == "burst":
    for i in range(12):
        print(str(i), flush=True)
    print("result", flush=True)
if mode == "stderr_split":
    key = sys.argv[2].encode()
    os.write(2, b"x" * 1000 + key[:150])
    time.sleep(.05)
    os.write(2, key[150:] + b"y" * 4000)
    sys.exit(3)
if mode == "echo":
    data = sys.stdin.buffer.read()
    print(data.decode(), flush=True)
if mode == "nonzero":
    print("not a terminal event", flush=True)
    print("error detail", file=sys.stderr, flush=True)
    sys.exit(7)
if mode == "empty":
    sys.exit(0)
if mode == "helper":
    assert sys.stdin.read() == ""
    Path(sys.argv[2]).write_text(str(os.getpid()))
    time.sleep(5)
if mode == "approval":
    print("approval required: press enter", file=sys.stderr, flush=True)
    time.sleep(5)
""",
        encoding="utf-8",
    )
    return script


async def _run(fake_cli: Path, mode: str, *args: str, **kwargs: Any) -> SubprocessStreamResult:
    return await run_streaming_subprocess(
        [sys.executable, str(fake_cli), mode, *args],
        stdin_payload=kwargs.pop("stdin_payload", b""),
        cwd=str(fake_cli.parent),
        env=None,
        on_line=kwargs.pop("on_line", lambda _: None),
        provider_name="cursor",
        **kwargs,
    )


async def _stopped(pid: int) -> bool:
    if os.name == "nt":
        return False
    for _ in range(30):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_timeout_interrupt_and_cancel_stop_child(fake_cli: Path) -> None:
    for action in ("timeout", "interrupt", "cancel"):
        pid_file = fake_cli.parent / f"{action}.pid"
        event = asyncio.Event()
        kwargs = {"timeout_seconds": 0.2} if action == "timeout" else {}
        if action == "interrupt":
            kwargs["interrupt_signal"] = event
        task = asyncio.create_task(_run(fake_cli, "sleep", str(pid_file), **kwargs))
        if action != "timeout":
            while not pid_file.exists():
                await asyncio.sleep(0.01)
            if action == "interrupt":
                event.set()
            else:
                task.cancel()
        if action == "cancel":
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            result = await task
            assert result.timed_out is (action == "timeout")
            assert result.interrupted is (action == "interrupt")
        assert await _stopped(int(pid_file.read_text()))


async def test_large_stdin_never_read_still_obeys_deadline_and_interrupt(fake_cli: Path) -> None:
    for action in ("timeout", "interrupt"):
        pid_file = fake_cli.parent / f"stdin-{action}.pid"
        event = asyncio.Event()
        kwargs = {"stdin_payload": b"x" * (8 * 1024 * 1024)}
        if action == "timeout":
            kwargs["timeout_seconds"] = 0.2
        else:
            kwargs["interrupt_signal"] = event
        task = asyncio.create_task(_run(fake_cli, "sleep", str(pid_file), **kwargs))
        if action == "interrupt":
            while not pid_file.exists():
                await asyncio.sleep(0.01)
            event.set()
        result = await task
        assert result.timed_out is (action == "timeout")
        assert result.interrupted is (action == "interrupt")
        assert await _stopped(int(pid_file.read_text()))


async def test_oversized_stdout_and_callback_exception_clean_up(fake_cli: Path) -> None:
    with pytest.raises(ProviderError, match="oversized stdout line"):
        await _run(fake_cli, "large", timeout_seconds=5)

    def fail(_: str) -> None:
        raise RuntimeError("callback failure")

    with pytest.raises(ProviderError, match="RuntimeError") as caught:
        await _run(fake_cli, "callback", on_line=fail, timeout_seconds=5)
    assert isinstance(caught.value.__cause__, RuntimeError)


async def test_exit_watched_while_grandchild_keeps_stdout_open(fake_cli: Path) -> None:
    parent_pid = fake_cli.parent / "parent.pid"
    child_pid = fake_cli.parent / "child.pid"
    started = time.monotonic()
    try:
        lines: list[str] = []
        result = await _run(
            fake_cli,
            "hold",
            str(parent_pid),
            str(child_pid),
            "exit",
            on_line=lines.append,
            timeout_seconds=5,
        )
        assert result.returncode == 0
        assert lines == ["ready"]
        assert time.monotonic() - started < 2
    finally:
        if child_pid.exists() and os.name != "nt":
            with contextlib.suppress(ProcessLookupError):
                os.kill(int(child_pid.read_text()), signal.SIGKILL)


async def test_default_deadline_is_none_even_when_clock_advances(fake_cli: Path) -> None:
    now = [0.0]

    def clock() -> float:
        now[0] += 31
        return now[0]

    lines: list[str] = []
    with pytest.MonkeyPatch.context() as patcher:
        patcher.setattr(_cli_subprocess, "time", SimpleNamespace(monotonic=clock))
        result = await _run(fake_cli, "echo", stdin_payload=b"ok", on_line=lines.append)
    assert not result.timed_out
    assert lines == ["ok"]


async def test_exit_drain_refreshes_for_buffered_lines(fake_cli: Path) -> None:
    lines: list[str] = []

    def slow_callback(line: str) -> None:
        lines.append(line)
        time.sleep(0.06)

    result = await _run(fake_cli, "burst", on_line=slow_callback, timeout_seconds=5)
    assert result.returncode == 0
    assert lines == [str(i) for i in range(12)] + ["result"]


def test_redaction_happens_before_bounding_at_the_cut() -> None:
    key = "secret-" + "k" * 300
    text = "x" * 9000 + key + "y" * 4000
    result = sanitize_cli_stderr(text, key)
    assert key not in result
    assert "k" * 20 not in result
    assert "[REDACTED]" in result
    assert len(result.encode()) <= 4096


async def test_stderr_drain_redacts_key_split_across_chunks_and_cut(fake_cli: Path) -> None:
    key = "secret-" + "k" * 300
    result = await run_streaming_subprocess(
        [sys.executable, str(fake_cli), "stderr_split", key],
        stdin_payload=b"",
        cwd=str(fake_cli.parent),
        env={**os.environ, "CURSOR_API_KEY": key},
        on_line=lambda _: None,
        provider_name="cursor",
    )
    assert result.returncode == 3
    assert key not in result.stderr
    assert "k" * 20 not in result.stderr
    assert "[REDACTED]" in result.stderr
    assert len(result.stderr.encode()) <= 4096


def test_approval_prompts_exclude_similar_ordinary_log_lines() -> None:
    for prompt in (
        "Approval required: press enter",
        "Permission required!",
        "Waiting for approval.",
        "Do you trust this workspace?",
        "Press enter to approve.",
        "Warning: approval required: press enter",
    ):
        assert approval_prompt(prompt)
    for log in (
        "do you trust the log?",
        "we approve this request",
        "the previous action requires approval from a reviewer",
        "workspace trust was checked earlier",
        "the tool does not require approval",
        "the output said Workspace Trust Required before continuing",
        "the model explained why a workspace trust is required",
        "the response mentioned Do you trust the contents of this directory? in passing",
        "the model asked, 'Do you trust the contents of this directory?' as an example",
        "the output says: Do you trust the contents of this directory?",
        "Do you trust the contents of this directory? Here is a follow-up.",
        "⚠ the output quotes Workspace Trust Required as an example",
        "⚠ the model asked: Do you trust the contents of this directory?",
    ):
        assert not approval_prompt(log)


@pytest.mark.skipif(os.name == "nt", reason="POSIX process group assertion")
async def test_timeout_kills_grandchild_even_when_it_ignores_sigint(fake_cli: Path) -> None:
    parent_pid = fake_cli.parent / "parent.pid"
    child_pid = fake_cli.parent / "child.pid"
    result = await _run(fake_cli, "hold", str(parent_pid), str(child_pid), timeout_seconds=0.3)
    assert result.timed_out
    for _ in range(30):
        if not child_pid.exists():
            await asyncio.sleep(0.01)
            continue
        pid = int(child_pid.read_text())
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            break
        # An orphan can remain a zombie briefly on Linux/macOS; it is no longer running.
        proc = await asyncio.create_subprocess_exec(
            "ps",
            "-o",
            "stat=",
            "-p",
            str(pid),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await proc.communicate()
        if b"Z" in stdout:
            break
        await asyncio.sleep(0.05)
    else:
        pytest.fail("grandchild survived timeout")


async def test_nonzero_empty_echo_and_approval(fake_cli: Path) -> None:
    result = await _run(fake_cli, "nonzero")
    assert result.returncode == 7
    assert result.stderr == "error detail"
    assert (await _run(fake_cli, "empty")).returncode == 0
    lines: list[str] = []
    await _run(fake_cli, "echo", stdin_payload=b"hello", on_line=lines.append)
    assert lines == ["hello"]
    with pytest.raises(ProviderError, match="interactive approval"):
        await _run(fake_cli, "approval", timeout_seconds=5)


async def test_helper_stdin_devnull_and_kills_on_timeout(fake_cli: Path) -> None:
    pid_file = fake_cli.parent / "helper.pid"
    with pytest.raises(TimeoutError):
        await run_cli_command([sys.executable, str(fake_cli), "helper", str(pid_file)], timeout=0.2)
    assert await _stopped(int(pid_file.read_text()))


async def test_diagnostics_honors_explicit_cli_path(
    fake_cli: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[str | None] = []

    def resolve(name: str, cli_path: str | None = None) -> bool:
        seen.append(cli_path)
        return True

    async def ready(self: CursorProvider) -> bool:
        return True

    fake_cli.chmod(0o755)
    monkeypatch.setattr(diagnostics, "_sdk_available", resolve)
    monkeypatch.setattr(CursorProvider, "validate_connection", ready)
    report = await diagnostics.gather(
        sections=("providers",), provider="cursor", check=True, cli_path=str(fake_cli)
    )
    assert report.providers is not None and report.providers[0].connection_ok
    assert seen == [str(fake_cli)]
