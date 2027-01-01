"""Linux subprocess tests for the standalone batch runner."""

from __future__ import annotations

import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import Final, final
from uuid import uuid4

import anyio
import pytest
from anyio.abc import Process

import conductor.execution.script_stream as client
from conductor.execution import CommandSpec

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux batch runner")
SCRIPT: Final = Path(__file__).resolve().parents[2] / "src/conductor/runner/script.py"
PYTHON: Final = [sys.executable, "-I", "-B", "-S"]
BOOT: Final = """
import os, runpy, sys
runner = runpy.run_path(sys.argv[1])
scope = runner["_main"].__globals__
sys.argv[1:] = ["run"]
"""
START: Final = 'raise SystemExit(runner["_main"](os.getcwd()))'
type Header = dict[str, str | int | list[str] | dict[str, str]]


def frame(tag: bytes, body: bytes) -> bytes:
    return tag + len(body).to_bytes(4) + body


def records(data: bytes) -> list[tuple[bytes, bytes]]:
    result: list[tuple[bytes, bytes]] = []
    start = 0
    while start < len(data):
        body = start + 5
        end = body + int.from_bytes(data[start + 1 : body])
        assert end <= len(data)
        result.append((data[start : start + 1], data[body:end]))
        start = end
    return result


def fields(root: Path, source: str, data: bytes) -> Header:
    return {
        "nonce": str(uuid4()),
        "argv": [*PYTHON, "-c", source],
        "cwd": str(root),
        "env": {},
        "has_stdin": True,
        "stdin_bytes": len(data),
        "stdin_sha256": sha256(data).hexdigest(),
    }


def request(root: Path, source: str, data: bytes = b"") -> bytes:
    header = fields(root, source, data)
    chunks = (frame(b"I", data[i : i + 65536]) for i in range(0, len(data), 65536))
    go = frame(b"G", json.dumps({"nonce": header["nonce"]}).encode())
    return frame(b"Q", json.dumps(header).encode()) + b"".join(chunks) + go


def invoke(root: Path, wire: bytes, boot: str = BOOT) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [*PYTHON, "-c", boot + START, SCRIPT],
        cwd=root,
        input=wire,
        capture_output=True,
        timeout=15,
        env={"HOME": str(root)},
    )


def test_early_exit_proves_three_after_full_upload(tmp_path: Path) -> None:
    # Requirement: a child that ignores stdin still owns its output and exit status.
    data = bytes(range(256)) * 16384
    wire = request(tmp_path, "print('done', end=''); raise SystemExit(3)", data)
    proc = invoke(tmp_path, wire)
    assert proc.stderr == b""
    replies = records(proc.stdout)
    assert [tag for tag, _ in replies] == [b"H", b"R", b"S", b"O", b"Z"]
    assert replies[3][1] == b"done"
    assert json.loads(replies[-1][1]) == {
        "nonce": json.loads(records(wire)[0][1])["nonce"],
        "returncode": 3,
        "stdout_bytes": 4,
        "stdout_sha256": sha256(b"done").hexdigest(),
        "stderr_bytes": 0,
        "stderr_sha256": sha256(b"").hexdigest(),
    }
    assert proc.returncode == 0


@pytest.mark.parametrize(
    "fault", ["absent", "empty", "wrong", "truncated", "twice", "tail", "early", "oversize"]
)
def test_invalid_go_never_starts(tmp_path: Path, fault: str) -> None:
    # Requirement: only a complete input, one matching G and immediate EOF permit Popen.
    wire = request(tmp_path, "open('marker','w')", b"v")
    (_, header), (_, payload), (_, grant) = records(wire)
    go = frame(b"G", grant)
    suffix = {
        "absent": b"",
        "empty": frame(b"G", b""),
        "wrong": frame(b"G", b'{"nonce":"other"}'),
        "truncated": go[:-1],
        "twice": go * 2,
        "tail": go + b"x",
    }
    data = {"early": go, "oversize": frame(b"I", b"x" * 65537)}
    tail = data[fault] if fault in data else frame(b"I", payload) + suffix[fault]
    proc = invoke(tmp_path, frame(b"Q", header) + tail)
    assert proc.returncode != 0 and not proc.stderr
    assert [k for k, _ in records(proc.stdout)] == ([b"H"] if fault in data else [b"H", b"R"])
    assert not (tmp_path / "marker").exists()


@pytest.mark.parametrize(
    "fault",
    ["empty", "nul", "unicode", "name", "equals", "type", "extra", "sha", "relative", "escape"],
)
def test_invalid_request_never_ready(tmp_path: Path, fault: str) -> None:
    # Requirement: drain valid lengths before a safe refusal; validate physical cwd components.
    root = tmp_path / "root"
    root.mkdir()
    sibling = tmp_path / "root-more"
    sibling.mkdir()
    (root / "link").symlink_to(sibling)
    data = b"x" * 65536
    changes: dict[str, Header] = {
        "empty": {"argv": [""]},
        "nul": {"argv": ["broken\0"]},
        "unicode": {"env": {"X": "\ud800"}},
        "name": {"env": {"": "private"}},
        "equals": {"env": {"A=B": "private"}},
        "type": {"has_stdin": 1},
        "extra": {"other": True},
        "sha": {"stdin_sha256": "0" * 64},
        "relative": {"cwd": "."},
        "escape": {"cwd": str(root / "link")},
    }
    body = fields(root, "pass", data) | changes[fault]
    proc = invoke(root, frame(b"Q", json.dumps(body).encode()) + frame(b"I", data))
    assert (proc.returncode, proc.stderr) == (0, b"")
    hello, refusal = records(proc.stdout)
    assert (hello[0], refusal[0]) == (b"H", b"F")
    reason = "invalid_cwd" if fault in ("relative", "escape") else "invalid_request"
    assert json.loads(refusal[1]) == {"nonce": body["nonce"], "stage": "prepare", "reason": reason}


def test_hold_reaps_and_exits_on_term(tmp_path: Path) -> None:
    # Requirement: hold reaps independently, without adopting a child's status as its own.
    hold = """
import signal
sys.argv[1:] = ["hold"]
pid = os.fork()
if not pid:
    os._exit(42)
os.waitid(os.P_PID, pid, os.WEXITED | os.WNOWAIT)
wait = signal.sigwait
def ready(events):
    try:
        os.waitpid(pid, os.WNOHANG)
    except ChildProcessError:
        os.kill(os.getpid(), signal.SIGTERM)
        return wait(events)
    raise AssertionError("unreaped child")
signal.sigwait = ready
"""
    proc = invoke(tmp_path, b"", BOOT + hold)
    assert (proc.returncode, proc.stdout, proc.stderr) == (0, b"", b"")


@final
class Pipes:
    def __init__(self, process: Process) -> None:
        self.process = process
        self.dispatches = 0

    async def check(self) -> bool:
        return self.process.returncode is None

    def dispatch(self) -> None:
        self.dispatches += 1

    async def send(self, data: bytes) -> None:
        assert self.process.stdin
        await self.process.stdin.send(data)

    async def send_eof(self) -> None:
        assert self.process.stdin
        await self.process.stdin.aclose()

    async def receive(self) -> bytes:
        assert self.process.stdout
        try:
            return await self.process.stdout.receive()
        except anyio.EndOfStream:
            return b""

    async def confirm(self) -> bool:
        assert self.process.stderr
        errors = [chunk async for chunk in self.process.stderr]
        assert not errors
        return await self.process.wait() == 0


async def exchange(
    root: Path, spec: CommandSpec, boot: str = BOOT
) -> tuple[client.ScriptOutcome, int]:
    with anyio.fail_after(20):
        async with await anyio.open_process(
            [*PYTHON, "-c", boot + START, str(SCRIPT)],
            cwd=root,
            env={"HOME": str(root), "ORIGIN": "image", "LAYER": "image"},
        ) as process:
            stream = Pipes(process)
            attempt = client.ScriptRequest(
                spec, str(root), {"LAYER": "profile", "VALUE": "profile"}
            )
            result = await client.run_script(
                stream, attempt, client.Admission(stream.check, stream.dispatch)
            )
            return result, stream.dispatches


@pytest.mark.parametrize("code", [0, 42, 125, 126, 127, -15])
async def test_real_status_and_literal_fields(tmp_path: Path, code: int) -> None:
    # Requirement: resolve via final PATH and preserve argv, environment and signed status.
    python = Path(sys.executable)
    value = " '\" =\r\n🍎 $() $$; touch ignored"
    source = """
import os, sys, json
keys = ('ORIGIN', 'LAYER', 'VALUE')
print(json.dumps([sys.argv[1:], os.getcwd(), *(os.environ[k] for k in keys)]))
print('warning', file=sys.stderr)
"""
    end = f"raise SystemExit({code})" if code >= 0 else "os.kill(os.getpid(), 15)"
    spec = CommandSpec(
        python.name,
        ("-u", "-c", source + end, "", value),
        env={"VALUE": value, "PATH": str(python.parent)},
    )
    result, count = await exchange(tmp_path, spec)
    expected = [["", value], str(tmp_path), "image", "profile", value]
    assert (result, count) == (
        client.ScriptResult(code, json.dumps(expected) + "\n", "warning\n", None),
        1,
    )


@pytest.mark.parametrize("data", [None, b"", b"no LF", pytest.param(bytes(range(256)), id="raw")])
async def test_independent_bytes_and_eof(tmp_path: Path, data: bytes | None) -> None:
    # Requirement: even a plausible status or terminal record is opaque child data.
    fake = b'{"status":"Success"}' + frame(b"Z", b'{"returncode":0}')
    source = f"""
import sys
sys.stdout.buffer.write(sys.stdin.buffer.read())
sys.stderr.buffer.write({fake!r})
"""
    step = CommandSpec(sys.executable, ("-c", source), stdin=data)
    result, count = await exchange(tmp_path, step)
    expected = (data or b"").decode(errors="replace")
    length = None if data is None else len(data)
    assert (result, count) == (client.ScriptResult(0, expected, fake.decode(), length), 1)


async def test_bulk_then_early(tmp_path: Path) -> None:
    # Requirement: both outputs can fill before any child read; early close loses no proof.
    bulk = bytes(range(256)) * 16384
    source = """
import sys
data = bytes(range(256))*16384
sys.stderr.buffer.write(data[::-1])
sys.stdout.buffer.write(data)
raise SystemExit(0 if sys.stdin.buffer.read() == data else 1)
"""
    command = CommandSpec(sys.executable, ("-c", source), stdin=bulk)
    result, count = await exchange(tmp_path, command)
    assert count == 1
    assert result == client.ScriptResult(
        0, bulk.decode(errors="replace"), bulk[::-1].decode(errors="replace"), len(bulk)
    )
    command = CommandSpec(sys.executable, ("-c", "print('done',end='');exit(3)"), stdin=bulk)
    assert await exchange(tmp_path, command) == (client.ScriptResult(3, "done", "", len(bulk)), 1)


@pytest.mark.parametrize(
    "program,reason",
    [
        ("missing", "not_found"),
        ("directory", "permission"),
        ("denied", "permission"),
        ("interpreter", "os_error"),
    ],
)
async def test_preparation_vs_spawn(tmp_path: Path, program: str, reason: str) -> None:
    # Requirement: only proven absence before dispatch means command not found.
    (tmp_path / "directory").mkdir()
    (tmp_path / "denied").touch(mode=0o600)
    target = tmp_path / "interpreter"
    _ = target.write_text("#!/nonexistent/batch-test\n")
    target.chmod(0o700)
    spec = CommandSpec(program, env={"PATH": "."}, stdin=b"x" * 262144)
    spawn = program == "interpreter"
    expected = client.Refused("spawn" if spawn else "prepare", client.Reason(reason))
    assert await exchange(tmp_path, spec) == (expected, int(spawn))


@pytest.mark.parametrize("fault", ["lost-status", "before-S"])
async def test_real_start_cannot_become_refusal_or_zero(tmp_path: Path, fault: str) -> None:
    # Requirement: losing S or wait ownership after a real side effect must not replay it.
    injection = """
def lost(pid, flags):
    wait(pid, 0)
    raise ChildProcessError
wait = os.waitpid
os.waitpid = lost
"""
    if fault == "before-S":
        injection = """
def send(tag, **fields):
    if tag == b"S":
        os.waitid(os.P_ALL, 0, os.WEXITED | os.WNOWAIT)
        raise BrokenPipeError
    original(tag, **fields)
original = scope["_send"]
scope["_send"] = send
"""
    source = "open('marker','a').write('x')"
    step = CommandSpec(sys.executable, ("-c", source))
    result, count = await exchange(tmp_path, step, BOOT + injection)
    assert (result, count) == (client.Unconfirmed(True), 1)
    assert (tmp_path / "marker").read_text() == "x"


@pytest.mark.parametrize("case", ["quiet", "progress", "late-byte", "deadline-byte", "late-eof"])
def test_drain_deadline_tracks_only_idle_time(tmp_path: Path, case: str) -> None:
    # Requirement: only timely progress resets the 30s drain; late bytes or EOF cannot revive it.
    clock = """
import selectors, subprocess
now = 0
scope["monotonic"] = lambda: now
spawn = subprocess.Popen
def start(*args, **kwargs):
    global writer
    child = spawn(*args, **kwargs)
    child.stdout.close()
    reader, writer = os.pipe()
    child.stdout = os.fdopen(reader, "rb")
    os.waitid(os.P_PID, child.pid, os.WEXITED | os.WNOWAIT)
    return child
subprocess.Popen = start
class Clocked(selectors.DefaultSelector):
    def select(self, timeout=None):
        global now
        if 1 not in self.get_map():
            assert timeout == 30
            if case == "progress":
                now += 20
                if now <= 40:
                    os.write(writer, b"x")
                else:
                    os.close(writer)
            elif case == "quiet":
                now += timeout
            elif now == 0:
                now = 30 if case == "deadline-byte" else 31
                if case != "late-eof":
                    os.write(writer, b"x")
                os.close(writer)
        return super().select(0)
selectors.DefaultSelector = Clocked
"""
    proc = invoke(tmp_path, request(tmp_path, "pass"), BOOT + f"case={case!r}\n" + clock)
    response = records(proc.stdout)
    progress = case == "progress"
    assert proc.stderr == b""
    assert b"".join(k for k, _ in response) == (b"HRSOOZ" if progress else b"HRS")
    assert proc.returncode == (0 if progress else 1)
    assert b"".join(v for k, v in response if k == b"O") == (b"xx" if progress else b"")
