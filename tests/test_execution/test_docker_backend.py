"""Contract tests for DockerRunnerBackend using a daemon-free fake CLI."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import subprocess
import sys
from collections.abc import Callable, Sequence
from dataclasses import replace
from pathlib import Path
from typing import TypedDict, cast

import pytest

from conductor.exceptions import ConfigurationError
from conductor.execution.docker import (
    _CLI_TIMEOUT_RC,
    DockerRunnerBackend,
    _copy_tree_preserving_symlinks,
    _map_working_dir,
)
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.types import (
    BundleRef,
    CommandSpec,
    McpServerSpec,
    ResolvedExecutionSpec,
    RunSpec,
    WorkspaceIdentity,
    WorkspaceLease,
)


def _write_fake(bin_dir: Path) -> str:
    helper = Path(__file__).with_name("docker_fake.py")
    if sys.platform == "win32":
        wrapper = bin_dir / "docker.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{helper}" %*\n', encoding="utf-8")
    else:
        wrapper = bin_dir / "docker"
        wrapper.write_text(
            f"#!{sys.executable}\nexec(open({str(helper)!r}).read())\n", encoding="utf-8"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    return wrapper.name


@pytest.fixture
def fake_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DockerRunnerBackend, Path]:
    """Return an isolated backend and its JSONL invocation log."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    binary = _write_fake(bin_dir)
    log = tmp_path / "docker.jsonl"
    state = tmp_path / "state.json"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    return DockerRunnerBackend(binary), log


class _Record(TypedDict):
    argv: list[str]
    env: dict[str, str]
    stdin: str
    env_file_content: str
    env_file_mode: int


def test_fake_docker_concurrent_removals_preserve_both_updates(tmp_path: Path) -> None:
    # Requirement: overlapping fake daemon removals must not resurrect either container.
    helper = Path(__file__).with_name("docker_fake.py")
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps({"containers": {name: {"Id": name} for name in ("first", "second", "keep")}}),
        encoding="utf-8",
    )
    env = {
        **{key: value for key, value in os.environ.items() if key.upper() == "SYSTEMROOT"},
        "FAKE_DOCKER_LOG": str(tmp_path / "docker.jsonl"),
        "FAKE_DOCKER_STATE": str(state),
        "FAKE_DOCKER_DELAY_COMMAND": "rm -f first",
    }
    # Run the second CLI to completion during the first CLI's existing delay, without sleeping.
    overlapping_remove = """\
import runpy
import subprocess
import sys
from time import sleep
from unittest.mock import patch

helper = sys.argv[1]
sys.argv = [helper, "rm", "-f", "first"]

def remove_second(_delay):
    with patch("time.sleep", sleep):
        subprocess.run(
            [sys.executable, helper, "rm", "-f", "second"],
            input=b"", check=True, timeout=5,
        )

with patch("time.sleep", remove_second):
    runpy.run_path(helper, run_name="__main__")
"""
    subprocess.run(
        [sys.executable, "-c", overlapping_remove, str(helper)],
        input=b"",
        env=env,
        check=True,
        timeout=15,
    )
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {"keep": {"Id": "keep"}}


def _records(log: Path) -> list[_Record]:
    return [
        cast(_Record, json.loads(line)) for line in log.read_text(encoding="utf-8").splitlines()
    ]


async def _lease(backend: DockerRunnerBackend, *, bundle: BundleRef | None = None):
    return await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=bundle))


def _minimal() -> ResolvedExecutionSpec:
    return ResolvedExecutionSpec(image="alpine:3.20")


@pytest.mark.asyncio
async def test_capabilities_and_prepare_have_no_io(tmp_path: Path) -> None:
    # Requirement: construction, capabilities, and lease preparation never touch Docker.
    backend = DockerRunnerBackend(str(tmp_path / "missing"))
    capabilities = backend.capabilities()
    lease = await backend.prepare_run(RunSpec(run_id="run-one"))
    assert (capabilities.batch, capabilities.sessions) == (True, False)
    assert (capabilities.shared_workspace, capabilities.snapshots) == (True, False)
    assert lease.backend == "docker" and lease.lease_id == "run-one"
    assert len(lease.incarnation) == 12


@pytest.mark.asyncio
async def test_missing_payload_is_spec_error(fake_docker: tuple[DockerRunnerBackend, Path]) -> None:
    # Requirement: backend/payload inconsistency is a leaf specification error.
    backend, _log = fake_docker
    lease = await _lease(backend)
    with pytest.raises(ExecutionSpecError, match="execution specification"):
        await backend.run_command(CommandSpec(command="true"), lease)


@pytest.mark.asyncio
async def test_missing_cli_is_command_not_found(tmp_path: Path) -> None:
    # Requirement: an unresolved Docker CLI is represented as command_not_found data.
    backend = DockerRunnerBackend(str(tmp_path / "missing-docker"))
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "command_not_found"
    assert result.resolved_command == str(tmp_path / "missing-docker")


@pytest.mark.asyncio
async def test_minimal_create_argv_and_secret_env(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: secrets travel only through a protected temporary container env file.
    backend, log = fake_docker
    lease = await _lease(backend)
    secret = "top-secret-value"
    result = await backend.run_command(
        CommandSpec(
            command="printf",
            args=("ok",),
            env={"TOKEN": secret},
            inherit_control_environment=False,
            execution=_minimal(),
            name="step",
        ),
        lease,
    )
    assert result.outcome == "completed" and result.exit_code == 0
    create = next(row for row in _records(log) if row["argv"][0] == "create")
    argv = create["argv"]
    assert argv[-4:] == ["--entrypoint", "printf", "alpine:3.20", "ok"]
    assert "--env" not in argv
    assert "--env-file" in argv
    assert secret not in json.dumps(argv)
    assert create["env_file_content"] == f"TOKEN={secret}\n"
    assert "TOKEN" not in create["env"]
    assert not Path(argv[argv.index("--env-file") + 1]).exists()
    if sys.platform != "win32":
        assert create["env_file_mode"] == 0o600
    for forbidden in (
        "--init",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "--network",
        "--platform",
        "--user",
        "--cpus",
        "--memory",
        "--pids-limit",
        "--interactive",
    ):
        assert forbidden not in argv
    assert not any(value == "run" or value == "--rm" for value in argv)


@pytest.mark.asyncio
async def test_create_entrypoint_replaces_image_defaults(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: the authored executable precedes the image as --entrypoint, never as an arg.
    backend, log = fake_docker
    lease = await _lease(backend)
    result = await backend.run_command(
        CommandSpec(command="python3", args=("-c", "print(1)"), execution=_minimal()), lease
    )
    assert result.outcome == "completed"
    argv = next(row["argv"] for row in _records(log) if row["argv"][0] == "create")
    assert argv[argv.index("--entrypoint") + 1 :] == [
        "python3",
        "alpine:3.20",
        "-c",
        "print(1)",
    ]
    assert argv.count("python3") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("variable", ["DOCKER_HOST", "DOCKER_CONTEXT", "DOCKER_CONFIG", "HOME"])
async def test_payload_docker_settings_do_not_change_cli_environment(
    fake_docker: tuple[DockerRunnerBackend, Path], variable: str
) -> None:
    # Requirement: Docker client settings supplied as payload never redirect any Docker CLI call.
    backend, log = fake_docker
    control = backend._cli_env.get(variable)
    lease = await _lease(backend)
    payload = f"payload-{variable}"
    result = await backend.run_command(
        CommandSpec(command="true", env={variable: payload}, execution=_minimal()), lease
    )
    assert result.outcome == "completed"
    await backend.finalize_run(lease, "succeeded")
    rows = _records(log)
    assert rows
    assert all(row["env"].get(variable) == control for row in rows)
    assert all(payload not in json.dumps(row["argv"]) for row in rows)
    create = next(row for row in rows if row["argv"][0] == "create")
    assert f"{variable}={payload}\n" in create["env_file_content"]
    assert not Path(create["argv"][create["argv"].index("--env-file") + 1]).exists()


@pytest.mark.asyncio
async def test_container_environment_without_inheritance(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: disabling control inheritance passes only declared variables to the container.
    backend, log = fake_docker
    lease = await _lease(backend)
    result = await backend.run_command(
        CommandSpec(
            command="true",
            env={"ONLY_PAYLOAD": "value"},
            inherit_control_environment=False,
            execution=_minimal(),
        ),
        lease,
    )
    assert result.outcome == "completed"
    create = next(row for row in _records(log) if row["argv"][0] == "create")
    assert create["env_file_content"] == "ONLY_PAYLOAD=value\n"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("BAD=NAME", "secret"),
        ("#COMMENTED", "secret"),
        ("BAD\nNAME", "secret"),
        ("TOKEN", "secret\nsecond-line"),
        ("TOKEN", "secret\x00tail"),
    ],
)
async def test_invalid_container_environment_fails_without_disclosing_value(
    fake_docker: tuple[DockerRunnerBackend, Path], variable: str, value: str
) -> None:
    # Requirement: env-file entries the line format cannot represent fail before
    # create without leaking values.
    backend, log = fake_docker
    lease = await _lease(backend)
    result = await backend.run_command(
        CommandSpec(
            command="true",
            env={variable: value},
            inherit_control_environment=False,
            execution=_minimal(),
        ),
        lease,
    )
    assert result.outcome == "start_failed"
    assert result.start_error is not None
    assert variable.split("\n")[0].split("=")[0] in result.start_error.message
    assert "secret" not in result.start_error.message
    assert not any(row["argv"][0] == "create" for row in _records(log))


@pytest.mark.asyncio
async def test_representable_non_identifier_names_pass_to_env_file(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: env names the env-file line format can represent (e.g. the
    # Windows host's "CommonProgramFiles(x86)") reach the container through the
    # inherited host snapshot even though they are not shell identifiers.
    _backend, log = fake_docker
    # The backend snapshots os.environ at construction, so the variable must be
    # set before the backend is built — the same pattern as the scenario tests below.
    monkeypatch.setenv("CommonProgramFiles(x86)", r"C:\Program Files (x86)")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "completed"
    create = next(row for row in _records(log) if row["argv"][0] == "create")
    # The host env is case-insensitive on Windows: os.environ may hand the
    # snapshot back in a different case, so compare the whole line case-insensitively.
    lines = {line.casefold() for line in create["env_file_content"].splitlines()}
    assert r"commonprogramfiles(x86)=c:\program files (x86)" in lines


@pytest.mark.asyncio
async def test_create_failure_removes_container_env_file(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: failed docker create removes its temporary env file before returning.
    _backend, log = fake_docker
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "createfail")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    result = await backend.run_command(
        CommandSpec(command="true", env={"TOKEN": "private"}, execution=_minimal()), lease
    )
    assert result.outcome == "start_failed"
    create = next(row for row in _records(log) if row["argv"][0] == "create")
    assert not Path(create["argv"][create["argv"].index("--env-file") + 1]).exists()


@pytest.mark.asyncio
async def test_cancel_create_removes_container_env_file(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Requirement: cancelling docker create removes the env file after its subprocess is reaped.
    _backend, log = fake_docker
    marker = tmp_path / "creating"
    monkeypatch.setenv("FAKE_DOCKER_DELAY_COMMAND", "create --name conductor-run_")
    monkeypatch.setenv("FAKE_DOCKER_DELAY_MARKER", str(marker))
    monkeypatch.setenv("FAKE_DOCKER_DELAY", "30")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    task = asyncio.create_task(
        backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    )
    for _ in range(300):
        if marker.exists():
            break
        await asyncio.sleep(0.01)
    assert marker.exists()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    create = next(row for row in _records(log) if row["argv"][0] == "create")
    assert not Path(create["argv"][create["argv"].index("--env-file") + 1]).exists()


@pytest.mark.asyncio
async def test_cancel_unconfirmed_create_does_not_remove_foreign_container(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: cancellation before create confirms ownership cannot remove a name collision.
    backend, log = fake_docker
    lease = await _lease(backend)
    entered = asyncio.Event()
    original = backend._run_docker
    foreign_name: list[str] = []

    async def unconfirmed_create(
        argv: Sequence[str],
        *,
        stdin_bytes: bytes | None = None,
        timeout: float | None = 300.0,
        diagnostics: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        if argv[0] == "create" and "--env-file" in argv:
            name = argv[argv.index("--name") + 1]
            foreign_name.append(name)
            state_path = Path(os.environ["FAKE_DOCKER_STATE"])
            state = json.loads(state_path.read_text(encoding="utf-8"))
            state["containers"][name] = {
                "Name": f"/{name}",
                "Config": {"Labels": {}},
                "State": {"ExitCode": 0},
            }
            state_path.write_text(json.dumps(state), encoding="utf-8")
            entered.set()
            await asyncio.Event().wait()
        return await original(
            argv, stdin_bytes=stdin_bytes, timeout=timeout, diagnostics=diagnostics
        )

    monkeypatch.setattr(backend, "_run_docker", unconfirmed_create)
    task = asyncio.create_task(
        backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    )
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert foreign_name
    state = json.loads(Path(os.environ["FAKE_DOCKER_STATE"]).read_text(encoding="utf-8"))
    assert foreign_name[0] in state["containers"]
    assert not any(row["argv"][:2] == ["rm", "-f"] for row in _records(log))


@pytest.mark.asyncio
async def test_concurrent_fake_cli_records_are_complete(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: concurrent CLI processes append one complete JSON object per log line.
    backend, log = fake_docker
    results = await asyncio.gather(
        *(backend._run_docker(("image", "inspect", "alpine:3.20")) for _ in range(24))
    )
    assert all(rc == 0 for rc, _stdout, _stderr in results)
    assert len(_records(log)) == len(results)


@pytest.mark.asyncio
async def test_fully_hardened_create_and_stdin(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: every explicit hardening/resource option maps to its Docker create flag.
    backend, log = fake_docker
    lease = await _lease(backend)
    execution = ResolvedExecutionSpec(
        image="alpine:3.20",
        platform="linux/amd64",
        network="host",
        user="root",
        init=True,
        read_only=True,
        cap_drop_all=True,
        no_new_privileges=True,
        tmpfs="512m",
        cpu=1.5,
        memory="2g",
        pids=128,
    )
    result = await backend.run_command(
        CommandSpec(command="cat", stdin=b"payload", execution=execution), lease
    )
    assert result.outcome == "completed"
    records = _records(log)
    create = next(row for row in records if row["argv"][0] == "create")
    argv = create["argv"]
    for expected in (
        "--init",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "--network",
        "--platform",
        "--user",
        "--cpus",
        "--memory",
        "--pids-limit",
        "--interactive",
    ):
        assert expected in argv
    start = next(row for row in records if row["argv"][0] == "start")
    assert "--interactive" in start["argv"] and start["stdin"] == "payload"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "expected"),
    [("pullfail", "start_failed"), ("createfail", "start_failed"), ("startfail", "start_failed")],
)
async def test_infrastructure_failures(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected: str,
) -> None:
    # Requirement: daemon, pull, create, and start failures are start_failed outcomes.
    backend, _log = fake_docker
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", scenario)
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == expected
    assert result.start_error is not None


@pytest.mark.asyncio
async def test_nonzero_container_exit_is_completed(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a started container's non-zero command exit remains routable completed data.
    _backend, _log = fake_docker
    monkeypatch.setenv("FAKE_DOCKER_EXIT_CODE", "42")
    monkeypatch.setenv("FAKE_DOCKER_START_RC", "42")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="false", execution=_minimal()), lease)
    assert result.outcome == "completed" and result.exit_code == 42


@pytest.mark.asyncio
async def test_timeout_kills_and_removes(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Requirement: timeout invokes Docker kill then rm and returns timed_out.
    _backend, log = fake_docker
    monkeypatch.setenv("FAKE_DOCKER_DELAY_COMMAND", "start --attach")
    monkeypatch.setenv("FAKE_DOCKER_DELAY", "30")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    result = await backend.run_command(
        CommandSpec(command="sleep", timeout=0.05, execution=_minimal()), lease
    )
    assert result.outcome == "timed_out"
    commands = [row["argv"][0] for row in _records(log)]
    assert "kill" in commands and "rm" in commands


@pytest.mark.asyncio
async def test_cancel_propagates_after_cleanup(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # Requirement: cancellation remains cancellation after shielded kill/rm cleanup.
    _backend, log = fake_docker
    marker = tmp_path / "started"
    monkeypatch.setenv("FAKE_DOCKER_DELAY_COMMAND", "start --attach")
    monkeypatch.setenv("FAKE_DOCKER_DELAY_MARKER", str(marker))
    monkeypatch.setenv("FAKE_DOCKER_DELAY", "30")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    task = asyncio.create_task(
        backend.run_command(CommandSpec(command="sleep", execution=_minimal()), lease)
    )
    for _ in range(200):
        if marker.exists():
            break
        await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    commands = [row["argv"][0] for row in _records(log)]
    assert "kill" in commands and "rm" in commands


@pytest.mark.asyncio
async def test_cancel_during_final_removal_drains_before_propagating(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: cancellation at final rm waits for removal and never returns completed data.
    backend, _log = fake_docker
    lease = await _lease(backend)
    original = backend._run_docker
    removing = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def delayed_rm(argv: Sequence[str], **kwargs: object) -> tuple[int, str, str]:
        if argv[:2] == ("rm", "-f"):
            removing.set()
            await release.wait()
            result = await original(argv)
            finished.set()
            return result
        return await original(argv)

    monkeypatch.setattr(backend, "_run_docker", delayed_rm)
    task = asyncio.create_task(
        backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    )
    await asyncio.wait_for(removing.wait(), 10)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_timeout_with_unconfirmed_termination_warns_and_preserves_outcome(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: failed kill and rm leave timeout data intact and identify the live container.
    from collections.abc import Awaitable

    from conductor.execution import docker

    _backend, log = fake_docker
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "termination-fails")
    monkeypatch.setenv("FAKE_DOCKER_DELAY_COMMAND", "start --attach")
    connected: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
        asyncio.get_running_loop().create_future()
    )
    native_start: list[str] = []
    reaped: list[asyncio.subprocess.Process] = []
    wait_for = asyncio.wait_for
    kill_and_reap = docker._kill_and_reap

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set_result((reader, writer))

    async def after_native_start[T](pending: Awaitable[T], timeout: float | None) -> T:
        if timeout == 0.05:
            # The budget measures the running scenario, not Python/shim startup.
            reader, _writer = await wait_for(asyncio.shield(connected), 10)
            native_start.extend((await wait_for(reader.readline(), 10)).decode().strip().split())
        return await wait_for(pending, timeout)

    async def observe_reap(
        process: asyncio.subprocess.Process,
        communicate_task: asyncio.Task[tuple[bytes, bytes]],
    ) -> bool:
        absorbed = await kill_and_reap(process, communicate_task)
        assert process.returncode is not None and communicate_task.done()
        assert not communicate_task.cancelled() and communicate_task.exception() is None
        reaped.append(process)
        return absorbed

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        monkeypatch.setenv("FAKE_DOCKER_DELAY_READY_PORT", str(server.sockets[0].getsockname()[1]))
        backend = DockerRunnerBackend("docker")
        lease = await _lease(backend)
        monkeypatch.setattr(asyncio, "wait_for", after_native_start)
        monkeypatch.setattr(docker, "_kill_and_reap", observe_reap)
        try:
            result = await wait_for(
                backend.run_command(
                    CommandSpec(command="sleep", timeout=0.05, execution=_minimal()), lease
                ),
                20,
            )
            assert connected.done() and len(native_start) == 2, "Native start readiness missing"
            assert len(reaped) == 1
            reader, _writer = connected.result()
            try:
                assert await wait_for(reader.read(), 10) == b""
            except ConnectionResetError as exc:
                # Requirement: a reaped Windows peer may close with ERROR_NETNAME_DELETED.
                if not (sys.platform == "win32" and exc.winerror == 64):
                    raise
        finally:
            primary = sys.exception()
            if connected.done() and not connected.cancelled():
                _reader, writer = connected.result()
                try:
                    writer.close()
                    try:
                        await wait_for(writer.wait_closed(), 10)
                    except ConnectionResetError as exc:
                        if not (
                            sys.platform == "win32" and exc.winerror == 64 and len(reaped) == 1
                        ):
                            raise
                finally:
                    # Requirement: observer teardown must preserve the original failure.
                    if primary is not None:
                        raise primary
    assert len(reaped) == 1
    if sys.platform != "win32":
        assert reaped[0].pid == int(native_start[0])
    name = next(row["argv"][-1] for row in _records(log) if row["argv"][0] == "start")
    assert native_start[1] == name
    assert [row["argv"] for row in _records(log) if row["argv"][0] == "kill"] == [["kill", name]]
    assert result.outcome == "timed_out"
    assert "kill: exit 1" in caplog.text and "rm -f: exit 1" in caplog.text
    assert "kill denied" not in caplog.text and "remove denied" not in caplog.text
    assert f"container={name}" in caplog.text
    assert f"docker rm -f {name}" in caplog.text
    containers = json.loads(Path(os.environ["FAKE_DOCKER_STATE"]).read_text())["containers"]
    assert [container["Id"] for container in containers.values()] == [name]
    assert sum(row["argv"][:2] == ["rm", "-f"] for row in _records(log)) >= 2


@pytest.mark.parametrize(
    ("failure", "detail"),
    [(1, "exit 1"), (_CLI_TIMEOUT_RC, "timed out"), (None, "FileNotFoundError")],
)
async def test_script_removal_warns_without_disclosing_docker_output(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    failure: int | None,
    detail: str,
) -> None:
    # Requirement: ordinary removal failures identify the operation and cause without raw text.
    backend, _ = fake_docker
    lease = await _lease(backend)
    original = backend._run_docker

    async def fail_removal(argv: Sequence[str], **kwargs: object) -> tuple[int, str, str]:
        if argv[0] == "rm":
            if failure is None:
                raise FileNotFoundError("PRIVATE_DOCKER_PATH")
            return failure, "", "PRIVATE_DOCKER_STDERR"
        return await original(argv)

    monkeypatch.setattr(backend, "_run_docker", fail_removal)
    result = await backend.run_command(CommandSpec("true", execution=_minimal()), lease)
    assert result.outcome == "completed"
    assert f"rm -f: {detail}" in caplog.text
    assert "PRIVATE_DOCKER" not in caplog.text


@pytest.mark.parametrize(
    ("value", "mapped"),
    [
        (None, "/workspace"),
        (".", "/workspace/main"),
        ("src/pkg", "/workspace/main/src/pkg"),
        ("/app", "/app"),
        ("/app/data ", "/app/data"),
    ],
)
def test_working_dir_mapping(value: str | None, mapped: str) -> None:
    # Requirement: relative paths map below main while POSIX absolute paths remain verbatim.
    assert _map_working_dir(value) == mapped


@pytest.mark.parametrize("value", [" ", "../escape", r"dir\child", "C:/repo", r"\\server\share"])
def test_working_dir_refusals(value: str) -> None:
    # Requirement: empty, escaping, backslash, drive, and UNC values fail before create.
    with pytest.raises(ExecutionSpecError, match="working_dir"):
        _map_working_dir(value)


@pytest.mark.asyncio
async def test_staging_layout_archive_copy_and_reentry(
    fake_docker: tuple[DockerRunnerBackend, Path], tmp_path: Path
) -> None:
    # Requirement: the bundle tree is copied once via archive-preserving trailing-dot cp.
    backend, log = fake_docker
    store = tmp_path / "store"
    (store / "tree/main").mkdir(parents=True)
    (store / "tree/main/file.txt").write_text("main", encoding="utf-8")
    (store / "tree/roots/00").mkdir(parents=True)
    (store / "tree/roots/00/root.txt").write_text("root", encoding="utf-8")
    lease = await _lease(backend, bundle=BundleRef("sha256:test", str(store)))
    spec = CommandSpec(command="true", execution=replace(_minimal(), user="65532:65532"))
    await asyncio.gather(backend.run_command(spec, lease), backend.run_command(spec, lease))
    records = _records(log)
    cp_rows = [row for row in records if row["argv"][0] == "cp"]
    assert len(cp_rows) == 2
    assert cp_rows[0]["argv"][1] == "-a"
    assert cp_rows[0]["argv"][2].endswith("/.")
    assert cp_rows[0]["argv"][3].endswith(":/workspace")
    assert cp_rows[1]["argv"][3].endswith(":/workspace/.conductor-staged")
    assert sum(row["argv"][:2] == ["volume", "create"] for row in records) == 1


@pytest.mark.asyncio
async def test_scratch_create_has_placeholder_entrypoint(
    fake_docker: tuple[DockerRunnerBackend, Path], tmp_path: Path
) -> None:
    # Requirement: scratch creation does not require image CMD or ENTRYPOINT defaults.
    backend, log = fake_docker
    store = tmp_path / "store"
    (store / "tree/main").mkdir(parents=True)
    (store / "tree/main/file.txt").write_text("payload", encoding="utf-8")
    lease = await _lease(backend, bundle=BundleRef("sha256:test", str(store)))
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "completed"
    scratch = next(
        row["argv"]
        for row in _records(log)
        if row["argv"][0] == "create"
        and row["argv"][row["argv"].index("--name") + 1].startswith("conductor-stage-")
    )
    assert scratch[-3:] == ["--entrypoint", "/conductor-staging-placeholder", "alpine:3.20"]


def test_symlink_walker_preserves_internal_and_rejects_escape(tmp_path: Path) -> None:
    # Requirement: staged links remain links and cannot escape their declared source root.
    source = tmp_path / "source"
    source.mkdir()
    (source / "target").write_text("value", encoding="utf-8")
    (source / "inside").symlink_to("target")
    destination = tmp_path / "destination"
    _copy_tree_preserving_symlinks(source, destination)
    assert (destination / "inside").is_symlink()
    assert os.readlink(destination / "inside") == "target"
    (source / "escape").symlink_to("../outside")
    with pytest.raises(ExecutionSpecError, match="escapes"):
        _copy_tree_preserving_symlinks(source, tmp_path / "rejected")


def test_staging_walker_preserves_main_to_additional_root_link(tmp_path: Path) -> None:
    # Requirement: relocated main-to-root links remain valid in the mirrored volume topology.
    tree = tmp_path / "tree"
    main = tree / "main"
    root = tree / "roots/00"
    main.mkdir(parents=True)
    root.mkdir(parents=True)
    (root / "shared.txt").write_text("shared", encoding="utf-8")
    # Native separators keep the source link traversable on every host; the
    # staged copy must preserve the stored target verbatim, so the staged
    # readlink is pinned against the source link's own stored target rather
    # than a literal (a host's symlink readback spelling is not portable).
    target = os.path.normpath("../roots/00/shared.txt")
    (main / "shared").symlink_to(target)
    staging = tmp_path / "staging"
    DockerRunnerBackend._build_staging_tree(BundleRef("sha256:test", str(tmp_path)), staging)
    assert (staging / "main/shared").is_symlink()
    assert os.readlink(staging / "main/shared") == os.readlink(main / "shared")
    assert (staging / "main/shared").read_text(encoding="utf-8") == "shared"


def test_staging_walker_preserves_forward_slash_link_without_following_it(
    tmp_path: Path,
) -> None:
    # Requirement: a Linux-authored relative link (forward-slash target) is
    # staged verbatim even where the host cannot traverse such a link
    # (Windows stat-through fails with WinError 123) -- the walker resolves
    # the target lexically and must never os.stat through the link object.
    tree = tmp_path / "tree"
    main = tree / "main"
    root = tree / "roots/00"
    main.mkdir(parents=True)
    root.mkdir(parents=True)
    (root / "shared.txt").write_text("shared", encoding="utf-8")
    (main / "shared").symlink_to("../roots/00/shared.txt")
    staging = tmp_path / "staging"
    DockerRunnerBackend._build_staging_tree(BundleRef("sha256:test", str(tmp_path)), staging)
    assert (staging / "main/shared").is_symlink()
    assert os.readlink(staging / "main/shared") == os.readlink(main / "shared")
    if sys.platform != "win32":
        assert (staging / "main/shared").read_text(encoding="utf-8") == "shared"


def test_staging_copies_every_bundle_namespace(tmp_path: Path) -> None:
    # Requirement: local roots retain registry children, plugins, skills, and additional roots.
    tree = tmp_path / "store/tree"
    paths = (
        "main/workflow.yaml",
        "roots/00/asset.txt",
        "registry/team/aaaaaaaaaaaa/child.yaml",
        "plugins/helper/plugin.json",
        "skills/review/SKILL.md",
    )
    for relative in paths:
        file = tree / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(relative, encoding="utf-8")
    staging = tmp_path / "staging"
    DockerRunnerBackend._build_staging_tree(BundleRef("sha256:test", str(tree.parent)), staging)
    for relative in paths:
        assert (staging / relative).read_text(encoding="utf-8") == relative


def test_staging_rejects_missing_tree(tmp_path: Path) -> None:
    # Requirement: missing bundle trees fail independently of the optional main namespace.
    with pytest.raises(ExecutionSpecError, match="bundle tree does not exist"):
        DockerRunnerBackend._build_staging_tree(
            BundleRef("sha256:test", str(tmp_path)), tmp_path / "staging"
        )


@pytest.mark.asyncio
async def test_registry_root_without_main_stages_and_maps_working_dir(
    fake_docker: tuple[DockerRunnerBackend, Path], tmp_path: Path
) -> None:
    # Requirement: a registry-root bundle without main stages and maps relative cwd safely.
    backend, log = fake_docker
    store = tmp_path / "store"
    root = "registry/team/aaaaaaaaaaaa"
    workflow = store / "tree" / root / "workflow.yaml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text("workflow", encoding="utf-8")
    lease = await _lease(backend, bundle=BundleRef("sha256:test", str(store), root=root))
    result = await backend.run_command(
        CommandSpec(command="true", working_dir="scripts", execution=_minimal()), lease
    )
    assert result.outcome == "completed"
    create = next(
        row["argv"]
        for row in _records(log)
        if row["argv"][0] == "create"
        and "--entrypoint" in row["argv"]
        and row["argv"][row["argv"].index("--entrypoint") + 1] == "true"
    )
    assert create[create.index("-w") + 1] == "/workspace/registry/team/aaaaaaaaaaaa/scripts"
    staging = tmp_path / "staging"
    DockerRunnerBackend._build_staging_tree(BundleRef("sha256:test", str(store), root), staging)
    assert (staging / root / "workflow.yaml").read_text(encoding="utf-8") == "workflow"
    with pytest.raises(ExecutionSpecError, match="escape"):
        _map_working_dir("../escape", root)


@pytest.mark.asyncio
async def test_finalize_is_idempotent_and_backend_can_prepare_again(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: closing one incarnation does not close the reusable backend instance.
    backend, log = fake_docker
    first = await _lease(backend)
    spec = CommandSpec(command="true", execution=_minimal())
    await backend.run_command(spec, first)
    await backend.finalize_run(first, "succeeded")
    await backend.finalize_run(first, "succeeded")
    with pytest.raises(ExecutionSpecError, match="finalizing"):
        await backend.run_command(spec, first)
    second = await _lease(backend)
    await backend.run_command(spec, second)
    await backend.finalize_run(second, "succeeded")
    records = _records(log)
    assert sum(row["argv"][:2] == ["volume", "create"] for row in records) == 2


@pytest.mark.asyncio
async def test_incarnation_mismatch_recreates_volume(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: a same-run-id lease with a fresh incarnation fully restages stale state.
    backend, log = fake_docker
    first = await _lease(backend)
    await backend.run_command(CommandSpec(command="true", execution=_minimal()), first)
    second = await _lease(backend)
    await backend.run_command(CommandSpec(command="true", execution=_minimal()), second)
    records = _records(log)
    assert sum(row["argv"][:3] == ["volume", "rm", "-f"] for row in records) == 1
    assert sum(row["argv"][:2] == ["volume", "create"] for row in records) == 2


@pytest.mark.parametrize("conflict", ["foreign", "retained", "incomplete"])
async def test_ephemeral_run_preserves_conflicting_volume(
    fake_docker: tuple[DockerRunnerBackend, Path], conflict: str
) -> None:
    # Requirement: only an identifiable older ephemeral workspace may be replaced.
    backend, log = fake_docker
    old = await _lease(backend)
    labels = backend._labels(old, "workspace")
    if conflict == "foreign":
        labels["io.conductor.run_id"] = "other"
    elif conflict == "retained":
        labels["io.conductor.retention"] = "durable"
    else:
        del labels["io.conductor.incarnation"]
    volume = backend._volume_name(old)
    rc, _, _ = await backend._run_docker(("volume", "create", *backend._label_args(labels), volume))
    assert rc == 0
    lease = await _lease(backend)
    with pytest.raises(WorkspaceAttachError):
        await backend.run_command(CommandSpec("true", execution=_minimal()), lease)
    await backend.finalize_run(lease, "failed")
    assert await backend._inspect_labels("volume", volume) == labels
    assert not any(row["argv"][:2] == ["volume", "rm"] for row in _records(log))


async def test_finalize_preserves_volume_when_only_retention_changes(
    fake_docker: tuple[DockerRunnerBackend, Path], caplog: pytest.LogCaptureFixture
) -> None:
    # Requirement: matching ownership and incarnation do not override a retention conflict.
    backend, log = fake_docker
    lease = await _lease(backend)
    volume = backend._volume_name(lease)
    labels = backend._labels(lease, "workspace") | {"io.conductor.retention": "durable"}
    rc, _, _ = await backend._run_docker(("volume", "create", *backend._label_args(labels), volume))
    assert rc == 0

    await backend.finalize_run(lease, "succeeded", retain=False)

    assert await backend._inspect_labels("volume", volume) == labels
    assert not any(row["argv"][:2] == ["volume", "rm"] for row in _records(log))
    assert f"volume {volume} failed label verification" in caplog.text


async def test_scratch_name_conflict_preserves_existing_container(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    mcp_run: RunSpec,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: failed staging create grants no right to remove the conflicting container.
    backend, _, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    original = backend._run_docker
    foreign = ""

    async def occupy_name(argv: Sequence[str], **kwargs: object) -> tuple[int, str, str]:
        nonlocal foreign
        if argv[0] == "create" and "io.conductor.resource=scratch" in argv:
            name = argv[argv.index("--name") + 1]
            rc, output, _ = await original(("create", "--name", name, "other"))
            assert rc == 0
            foreign = output.strip()
        return await original(argv)

    monkeypatch.setattr(backend, "_run_docker", occupy_name)
    result = await backend.run_command(CommandSpec("true", execution=_minimal()), lease)
    assert result.outcome == "start_failed" and "already in use" in result.stderr
    await backend.finalize_run(lease, "failed")
    assert [c["Id"] for c in json.loads(store.read_text())["containers"].values()] == [foreign]


async def test_script_does_not_remove_same_name_replacement(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a name reassigned after exit cannot redirect step cleanup or the final sweep.
    backend, _, store = fake_realm
    lease = await _lease(backend)
    original = backend._run_docker
    replacement_id = "b" * 64

    async def replace_after_exit(argv: Sequence[str], **kwargs: object) -> tuple[int, str, str]:
        result = await original(argv)
        if "{{json .State}}" in argv:
            state = json.loads(store.read_text())
            (container,) = state["containers"].values()
            container["Id"] = replacement_id
            store.write_text(json.dumps(state))
        return result

    monkeypatch.setattr(backend, "_run_docker", replace_after_exit)
    result = await backend.run_command(CommandSpec("true", execution=_minimal()), lease)
    assert result.outcome == "completed"
    await backend.finalize_run(lease, "succeeded", retain=True)
    containers = json.loads(store.read_text())["containers"]
    assert [c["Id"] for c in containers.values()] == [replacement_id]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "detail"),
    [
        ("inspect-error", "Cannot connect to the Docker daemon"),
        ("inspect-no-such-host", "no such host"),
        ("inspect-malformed", "malformed labels"),
        ("inspect-nondict", "non-dict labels"),
    ],
)
async def test_volume_inspect_failure_aborts_staging(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    detail: str,
) -> None:
    # Requirement: unverifiable volume labels stop staging instead of creating a replacement.
    _backend, log = fake_docker
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", scenario)
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "start_failed"
    assert result.start_error is not None
    assert f"Docker volume conductor-ws-{lease.lease_id}" in result.start_error.message
    assert detail in result.start_error.message
    assert [row["argv"][:2] for row in _records(log)] == [["volume", "inspect"]]


@pytest.mark.asyncio
async def test_volume_inspect_timeout_with_absence_text_is_not_missing(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: a CLI timeout cannot confirm absence even if its stderr mentions "no such".
    backend, _log = fake_docker
    original = backend._run_docker

    async def timed_out_inspect(
        argv: Sequence[str],
        *,
        stdin_bytes: bytes | None = None,
        timeout: float | None = 300.0,
        diagnostics: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        if argv[:2] == ["volume", "inspect"]:
            return _CLI_TIMEOUT_RC, "", "no such volume (CLI timed out)"
        return await original(
            argv, stdin_bytes=stdin_bytes, timeout=timeout, diagnostics=diagnostics
        )

    monkeypatch.setattr(backend, "_run_docker", timed_out_inspect)
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "start_failed"
    assert result.start_error is not None
    assert "no such volume (CLI timed out)" in result.start_error.message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("scenario", "detail"),
    [
        ("inspect-error", "Cannot connect to the Docker daemon"),
        ("inspect-no-such-host", "no such host"),
        ("inspect-malformed", "malformed labels"),
        ("inspect-nondict", "non-dict labels"),
    ],
)
async def test_volume_inspect_failure_warns_on_finalize(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    scenario: str,
    detail: str,
) -> None:
    # Requirement: unverifiable volume labels retain storage and emit a cleanup warning.
    backend, log = fake_docker
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "completed"
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", scenario)
    backend._cli_env = dict(os.environ)
    await backend.finalize_run(lease, "succeeded")
    assert f"Docker cleanup failed for run_id={lease.lease_id}" in caplog.text
    assert detail in caplog.text
    # Requirement: an unverified volume must not trigger destructive recovery advice.
    assert "docker volume rm" not in caplog.text and "xargs" not in caplog.text
    assert not any(row["argv"][:3] == ["volume", "rm", "-f"] for row in _records(log))
    state = json.loads(Path(os.environ["FAKE_DOCKER_STATE"]).read_text(encoding="utf-8"))
    assert backend._volume_name(lease) in state["volumes"]


@pytest.mark.asyncio
async def test_volume_inspect_timeout_warns_on_finalize(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: a timed-out volume inspection leaves storage intact and warns on cleanup.
    backend, log = fake_docker
    lease = await _lease(backend)
    result = await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    assert result.outcome == "completed"
    original = backend._run_docker

    async def timed_out_inspect(
        argv: Sequence[str],
        *,
        stdin_bytes: bytes | None = None,
        timeout: float | None = 300.0,
        diagnostics: Callable[[str], None] | None = None,
    ) -> tuple[int, str, str]:
        if argv[:2] == ["volume", "inspect"]:
            return _CLI_TIMEOUT_RC, "", "Docker CLI command timed out"
        return await original(
            argv, stdin_bytes=stdin_bytes, timeout=timeout, diagnostics=diagnostics
        )

    monkeypatch.setattr(backend, "_run_docker", timed_out_inspect)
    await backend.finalize_run(lease, "succeeded")
    assert "Docker cleanup failed" in caplog.text
    assert "Docker CLI command timed out" in caplog.text
    assert not any(row["argv"][:3] == ["volume", "rm", "-f"] for row in _records(log))


@pytest.mark.asyncio
async def test_finalize_refuses_spoofed_container_name(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: matching labels cannot authorize deletion of a non-Conductor name.
    backend, log = fake_docker
    lease = await _lease(backend)
    state_path = Path(os.environ["FAKE_DOCKER_STATE"])
    labels = backend._labels(lease, "exec")
    identifier = "a" * 64
    state = {
        "volumes": {},
        "containers": {
            "unrelated-service": {
                "Id": identifier,
                "Name": "/unrelated-service",
                "Config": {"Labels": labels},
                "State": {"ExitCode": 0},
            }
        },
        "volume_creates": 0,
    }
    state_path.write_text(json.dumps(state), encoding="utf-8")
    await backend.finalize_run(lease, "failed")
    remaining = json.loads(state_path.read_text(encoding="utf-8"))["containers"]
    assert remaining["unrelated-service"]["Id"] == identifier
    assert not any(row["argv"][0] == "rm" for row in _records(log))


@pytest.mark.asyncio
@pytest.mark.parametrize("delayed", ["pull", "cp -a"])
async def test_finalize_cancels_inflight_staging_before_volume_cleanup(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    delayed: str,
) -> None:
    # Requirement: finalize drains pull/cp staging before removing the run volume.
    _backend, log = fake_docker
    store = tmp_path / "store"
    (store / "tree/main").mkdir(parents=True)
    (store / "tree/main/file.txt").write_text("payload", encoding="utf-8")
    marker = tmp_path / "staging-started"
    monkeypatch.setenv("FAKE_DOCKER_SCENARIO", "pull" if delayed == "pull" else "")
    monkeypatch.setenv("FAKE_DOCKER_DELAY_COMMAND", delayed)
    monkeypatch.setenv("FAKE_DOCKER_DELAY_MARKER", str(marker))
    monkeypatch.setenv("FAKE_DOCKER_DELAY", "30")
    backend = DockerRunnerBackend("docker")
    lease = await _lease(backend, bundle=BundleRef("sha256:test", str(store)))
    command = asyncio.create_task(
        backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
    )
    for _ in range(300):
        if marker.exists():
            break
        await asyncio.sleep(0.01)
    assert marker.exists()
    await backend.finalize_run(lease, "cancelled")
    with pytest.raises(asyncio.CancelledError):
        await command
    records = _records(log)
    volume_rm_index = next(
        index for index, row in enumerate(records) if row["argv"][:3] == ["volume", "rm", "-f"]
    )
    delayed_index = next(
        index for index, row in enumerate(records) if delayed in " ".join(row["argv"])
    )
    assert delayed_index < volume_rm_index


@pytest.mark.asyncio
async def test_finalize_during_scratch_removal_cleans_host_staging(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    # Requirement: cancelling staging at scratch rm drains cleanup and removes its host tree.
    _backend, log = fake_docker
    store = tmp_path / "store"
    (store / "tree/main").mkdir(parents=True)
    (store / "tree/main/file.txt").write_text("payload", encoding="utf-8")
    connected: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
        asyncio.get_running_loop().create_future()
    )
    finalizing = asyncio.Event()

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if connected.done():
            writer.close()
            return
        connected.set_result((reader, writer))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        monkeypatch.setenv("FAKE_DOCKER_DELAY_COMMAND", "rm -f")
        monkeypatch.setenv("FAKE_DOCKER_DELAY_READY_PORT", str(server.sockets[0].getsockname()[1]))
        backend = DockerRunnerBackend("docker")
        lease = await _lease(backend, bundle=BundleRef("sha256:test", str(store)))

        async def finalize() -> None:
            finalizing.set()
            await backend.finalize_run(lease, "cancelled")

        async with asyncio.timeout(25), asyncio.TaskGroup() as tasks:
            command = tasks.create_task(
                backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)
            )
            reader, writer = await connected
            try:
                _pid, scratch = (await reader.readline()).decode().split()
                state = json.loads(Path(os.environ["FAKE_DOCKER_STATE"]).read_text())
                (container,) = state["containers"].values()
                assert container["Name"].startswith("/conductor-stage-")
                assert scratch == container["Id"]
                source = next(row["argv"][2] for row in _records(log) if row["argv"][0] == "cp")
                staging = Path(source.removesuffix("/."))
                assert staging.exists()

                cleanup = tasks.create_task(finalize())
                await finalizing.wait()
                assert not cleanup.done()
                writer.write(b"\n")
                await writer.drain()
                await cleanup
                assert not staging.exists()
                # The test deadline must not count as cancellation by the backend.
                await asyncio.wait({command})
                assert command.cancelled()
            finally:
                writer.close()
                await writer.wait_closed()


@pytest.mark.asyncio
async def test_cancel_finalize_drains_resources_and_propagates(
    fake_docker: tuple[DockerRunnerBackend, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: caller cancellation during finalization waits for owned cleanup, then propagates.
    backend, _log = fake_docker
    lease = await _lease(backend)
    entered = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()

    async def delayed_resources(_lease: object) -> None:
        entered.set()
        await release.wait()
        finished.set()

    monkeypatch.setattr(backend, "_finalize_resources", delayed_resources)
    task = asyncio.create_task(backend.finalize_run(lease, "cancelled"))
    await asyncio.wait_for(entered.wait(), 10)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 10)
    assert finished.is_set()


@pytest.mark.asyncio
async def test_command_arriving_during_finalize_is_rejected(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: finalize closes the lease before it begins resource discovery.
    backend, _log = fake_docker
    lease = await _lease(backend)
    await backend.finalize_run(lease, "succeeded")
    with pytest.raises(ExecutionSpecError, match="backend is finalizing"):
        await backend.run_command(CommandSpec(command="true", execution=_minimal()), lease)


@pytest.mark.asyncio
async def test_executor_translates_missing_payload_to_configuration_error(
    fake_docker: tuple[DockerRunnerBackend, Path],
) -> None:
    # Requirement: a container backend receiving no execution payload raises the
    # leaf ExecutionSpecError, and ScriptExecutor translates it into the
    # engine/CLI ConfigurationError vocabulary with the leaf error as __cause__.
    from conductor.config.schema import ScriptStepDef
    from conductor.exceptions import ConfigurationError
    from conductor.executor.script import ScriptExecutor

    backend, _log = fake_docker
    executor = ScriptExecutor(backend)
    agent = ScriptStepDef(name="nopayload", command="true")

    with pytest.raises(ConfigurationError) as exc_info:
        await executor.execute(agent, {})

    assert isinstance(exc_info.value.__cause__, ExecutionSpecError)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespace", "authored_cwd", "cwd_suffix"),
    [
        ("main", None, ""),
        ("registry/test/aaaaaaaaaaaa", None, ""),
        ("registry/test/aaaaaaaaaaaa", "data /.", "/data "),
    ],
)
async def test_engine_routes_docker_step_through_fake_cli(
    fake_docker: tuple[DockerRunnerBackend, Path],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    namespace: str,
    authored_cwd: str | None,
    cwd_suffix: str,
) -> None:
    # Requirement: end-to-end wiring -- a script step with a docker profile is
    # routed through DockerRunnerBackend via the registered factory, the run
    # bundle is staged into the workspace volume, and the completed
    # CommandResult carries the container stdout back into the workflow output.
    import textwrap

    import conductor.engine.execution_resolution as execution_resolution_module
    from conductor.config.environment import (
        DockerProfileOptions,
        EnvironmentDocument,
        ProfileDefinition,
        ResolvedEnvironment,
    )
    from conductor.config.loader import load_config
    from conductor.engine.workflow import WorkflowEngine

    _backend, log = fake_docker
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "home"))
    # Requirement: the fake CLI is canned -- it echoes FAKE_DOCKER_STDOUT from
    # the started container, which stands in for the real workload stdout.
    monkeypatch.setenv("FAKE_DOCKER_STDOUT", "hello-from-container")
    monkeypatch.setitem(
        execution_resolution_module.BACKEND_FACTORIES,
        "docker",
        lambda: DockerRunnerBackend("docker"),
    )
    document = EnvironmentDocument(
        default="local",
        profiles={
            "local": ProfileDefinition(backend="local"),
            "docker": ProfileDefinition(
                backend="docker",
                docker=DockerProfileOptions(image="alpine:3.20"),
            ),
        },
    )
    environment = ResolvedEnvironment(
        document=document,
        name="test",
        source="path",
        path=None,
        digest="sha256:test",
    )
    workflow = tmp_path / "workflow.yaml"
    if namespace != "main":
        workflow = tmp_path / "home/cache/registries/test/aaaaaaaaaaaa/workflow.yaml"
        workflow.parent.mkdir(parents=True)
    workflow.write_text(
        textwrap.dedent(
            """\
            workflow:
              name: docker-e2e
              entry_point: run
            agents:
              - name: run
                type: script
                command: echo
                args: ["{{ workflow.file }}"]
                execution:
                  profile: docker
                routes:
                  - to: $end
            output:
              result: "{{ run.output.stdout }}"
            """
        ),
        encoding="utf-8",
    )

    config = load_config(workflow)
    if authored_cwd is not None:
        config.agents[0] = config.agents[0].model_copy(update={"working_dir": authored_cwd})
    engine = WorkflowEngine(
        config,
        workflow_path=workflow,
        execution_environment=environment,
    )

    result = await engine.run({})

    assert result == {"result": "hello-from-container"}
    commands = [row["argv"] for row in _records(log)]
    # Requirement: the docker CLI really drove the lifecycle -- workspace
    # volume created, bundle staged via archive cp, container created/started.
    assert any(argv[:2] == ["volume", "create"] for argv in commands)
    assert any(
        argv[0] == "cp" and argv[1] == "-a" and argv[3].endswith(":/workspace") for argv in commands
    )
    # Requirement: the exec (non-scratch) create uses the rendered command as
    # entrypoint, with only args after the image reference.
    create = next(
        argv for argv in commands if argv[0] == "create" and "--name" in argv and "echo" in argv
    )
    # Requirement: the bundle cwd preserves significant whitespace after path normalization.
    assert create[create.index("-w") + 1] == f"/workspace/{namespace}{cwd_suffix}"
    assert not any(argv[3:5] == ["python", "-I"] for argv in commands)
    assert create[-4:] == [
        "--entrypoint",
        "echo",
        "alpine:3.20",
        f"/workspace/{namespace}/workflow.yaml",
    ]
    assert any(argv[0] == "start" for argv in commands)


@pytest.fixture
def stateful_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[DockerRunnerBackend, Path, Path, str]:
    """Use a disk-backed fake Docker daemon shared across backend instances."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    helper = Path(__file__).with_name("docker_fake_stateful.py")
    if sys.platform == "win32":
        wrapper = bin_dir / "docker.cmd"
        wrapper.write_text(f'@"{sys.executable}" "{helper}" %*\n', encoding="utf-8")
    else:
        wrapper = bin_dir / "docker"
        wrapper.write_text(
            f"#!{sys.executable}\nexec(open({str(helper)!r}).read())\n", encoding="utf-8"
        )
        wrapper.chmod(wrapper.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "stateful.jsonl"
    store = tmp_path / "daemon"
    monkeypatch.setenv("PATH", str(bin_dir))
    monkeypatch.setenv("FAKE_DOCKER_LOG", str(log))
    monkeypatch.setenv("FAKE_DOCKER_STORE", str(store))
    return DockerRunnerBackend(wrapper.name), log, store, wrapper.name


def _stateful_commands(log: Path) -> list[list[str]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


def _stateful_bundle(tmp_path: Path, digest: str = "sha256:one") -> BundleRef:
    tree = tmp_path / "bundle/tree/main"
    tree.mkdir(parents=True)
    (tree / "payload").write_text("payload", encoding="utf-8")
    return BundleRef(digest, str(tmp_path / "bundle"))


@pytest.mark.parametrize("reuse_for_native_skill", [False, True])
@pytest.mark.parametrize("composition", [False, True], ids=["file", "composition"])
async def test_oci_file_child_script_stages_existing_bundle_and_maps_cwd(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reuse_for_native_skill: bool,
    composition: bool,
) -> None:
    # Requirement: Docker stages the source tree and uses the child's prefixed cwd, while a
    # reused volume still cannot be used to prove an OCI agent's native skills.
    from conductor.bundle.collector import _Collector, collect_bundle
    from conductor.bundle.importer import import_bundle, prepare_bundle_push
    from conductor.bundle.oci_remote import PulledBundle
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
    from conductor.config.environment import (
        DockerProfileOptions,
        EnvironmentDocument,
        ProfileDefinition,
        ResolvedEnvironment,
    )
    from conductor.config.loader import ConfigLoader
    from conductor.engine.execution_resolution import BACKEND_FACTORIES
    from conductor.engine.workflow import RunContext, WorkflowEngine
    from conductor.exceptions import ConfigurationError
    from tests.oci_handoff_fixture import Artifact, publish_composition

    backend, log, daemon, _ = stateful_docker
    producer = tmp_path / "producer"
    (producer / "nested").mkdir(parents=True)
    root = producer / "root.yaml"
    child_yaml = producer / "nested/child.yaml"
    child_ref = "oci://registry.example/child:v1" if composition else "./nested/child.yaml"
    root.write_text(
        "workflow: {name: root, entry_point: call, workspace: {persistence: durable}}\n"
        "agents:\n"
        f"  - {{name: call, type: workflow, workflow: '{child_ref}', routes: [{{to: '$end'}}]}}\n",
        encoding="utf-8",
    )
    next_step = "native" if reuse_for_native_skill else "$end"
    native = ""
    if reuse_for_native_skill:
        skill = producer / "nested/review"
        skill.mkdir()
        (skill / "SKILL.md").write_text(
            "---\nname: review\ndescription: A review skill.\n---\nReview.\n", encoding="utf-8"
        )
        native = (
            "  - name: native\n"
            "    prompt: Cannot get native paths from an unverified reused volume\n"
            "    skills: [./review]\n"
            "    execution: {profile: docker}\n"
            "    routes: [{to: '$end'}]\n"
        )
    child_yaml.write_text(
        "workflow: {name: docker-child, entry_point: step}\n"
        "agents:\n"
        "  - name: step\n"
        "    type: script\n"
        "    command: true-command\n"
        "    args: ['{{ workflow.file }}']\n"
        "    execution: {profile: docker}\n"
        "    working_dir: '{{ workflow.dir }}'\n"
        f"    routes: [{{to: '{next_step}'}}]\n" + native,
        encoding="utf-8",
    )
    environment = ResolvedEnvironment(
        document=EnvironmentDocument(
            default="local",
            profiles={
                "local": ProfileDefinition(backend="local"),
                "docker": ProfileDefinition(
                    backend="docker",
                    docker=DockerProfileOptions(image="alpine:test", runner_image="runner:test"),
                ),
            },
        ),
        name="qa",
        source="builtin",
        path=None,
        digest="sha256:docker-test",
    )
    collected = collect_bundle(
        root, environment=environment, allow_network=False, on_warning=lambda _: None, oci=True
    )
    monkeypatch.setenv("CONDUCTOR_HOME", str(tmp_path / "consumer"))
    pin = "oci://registry.example/repo@sha256:" + "f" * 64
    with prepare_bundle_push(collected) as (config, _, layer):
        store = import_bundle(layer, config)
    if composition:
        child_collected = collect_bundle(
            child_yaml,
            environment=environment,
            allow_network=False,
            on_warning=lambda _: None,
            oci=True,
        )
        child_m = "a" * 64
        with prepare_bundle_push(child_collected) as (child_config, _, layer):
            child_store = import_bundle(layer, child_config)
        root_ref = "oci://registry.example/repo:v1"
        files = OciWorkflowFiles(
            publish_composition(
                root_ref,
                {
                    root_ref: Artifact(
                        PulledBundle("sha256:" + "f" * 64, config, store / "bundle.tar.gz")
                    ),
                    child_ref: Artifact(
                        PulledBundle(
                            "sha256:" + child_m, child_config, child_store / "bundle.tar.gz"
                        )
                    ),
                },
            )
        )
        staged_cwd = f"oci/{child_m}/main"
        original_child = child_store / child_config.entrypoint
    else:
        files = OciWorkflowFiles(
            OciWorkflowSource(
                OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
                store,
                config.bindings,
            )
        )
        staged_cwd = "main/nested"
        original_child = store / "tree/main/nested/child.yaml"
    producer.rename(tmp_path / "unavailable")
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    monkeypatch.setattr(_Collector, "collect", lambda _: pytest.fail("OCI recollected a bundle"))
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(files.entrypoint),
        workflow_path=files.entrypoint,
        oci_files=files,
        run_context=RunContext(run_id="owned-oci-docker"),
        execution_environment=environment,
    )
    if reuse_for_native_skill:
        with pytest.raises(ConfigurationError, match="Cannot verify OCI native skills"):
            await engine.run({})
    else:
        assert await engine.run({}) == {}
    commands = _stateful_commands(log)
    assert not any("runner:test" in argv for argv in commands)
    launch = next(argv for argv in commands if argv[0] == "create" and "true-command" in argv)
    assert launch[launch.index("-w") + 1] == f"/workspace/{staged_cwd}"
    assert launch[-1] == f"/workspace/{staged_cwd}/child.yaml"
    assert engine._run_bundle is not None and engine._run_bundle.store_path == str(store)
    volume = daemon / "volumes/conductor-ws-owned-oci-docker"
    assert (volume / staged_cwd / "child.yaml").read_bytes() == original_child.read_bytes()


@pytest.mark.asyncio
@pytest.mark.parametrize("composition", [False, True])
async def test_retain_attach_marker_across_backend_instances(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str], tmp_path: Path, composition: bool
) -> None:
    # Requirement: a new process verifies the stored marker without recopying
    # or deleting retained data; a different composition cannot attach with the same parent B.
    backend, log, daemon, binary = stateful_docker
    bundle = _stateful_bundle(tmp_path)
    prefix = f"oci/{'a' * 64}"
    if composition:
        projection = tmp_path / "projection"
        payload = projection / "tree" / prefix / "main/payload"
        payload.parent.mkdir(parents=True)
        payload.write_text("child-sentinel", encoding="utf-8")
        bundle = replace(bundle, projection_path=str(projection), workspace_digest="sha256:one")
    run = RunSpec("retained", bundle=bundle, workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    spec = CommandSpec("true", execution=_minimal(), attempt_id="dispatch-uuid")
    assert (await backend.run_command(spec, lease)).outcome == "completed"
    await backend.finalize_run(lease, "succeeded", retain=True)
    before = len(_stateful_commands(log))
    second = DockerRunnerBackend(binary)
    identity = WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
    attached = await second.attach_run(run, identity, expect_staged=True)
    assert (await second.run_command(spec, attached)).outcome == "completed"
    commands = _stateful_commands(log)[before:]
    cp = [argv for argv in commands if argv[0] == "cp"]
    assert len(cp) == 1 and cp[0][1].endswith(":/workspace/.conductor-staged")
    assert not any(argv[:2] == ["volume", "create"] for argv in commands)
    assert not any(argv[:2] == ["volume", "rm"] for argv in commands)
    exec_create = next(argv for argv in commands if argv[0] == "create" and "--env-file" in argv)
    assert "io.conductor.attempt_id=dispatch-uuid" in exec_create
    assert "io.conductor.attempt=1" in exec_create
    assert all(argv[0] != "cp" or argv[1] != "-a" for argv in commands)
    if composition:
        volume = daemon / "volumes/conductor-ws-retained"
        assert (volume / prefix / "main/payload").read_text(encoding="utf-8") == "child-sentinel"
        assert (volume / ".conductor-staged").read_text(encoding="utf-8") == "sha256:one"
        changed = replace(run, bundle=replace(bundle, workspace_digest="sha256:two"))
        third = DockerRunnerBackend(binary)
        mismatched = await third.attach_run(changed, identity, expect_staged=True)
        with pytest.raises(WorkspaceAttachError, match="marker"):
            await third.run_command(spec, mismatched)


@pytest.mark.asyncio
@pytest.mark.parametrize("expect_staged", [False, True])
async def test_attach_missing_marker_policy(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
    tmp_path: Path,
    expect_staged: bool,
) -> None:
    # Requirement: only an uncommitted owned workspace may be staged on first use.
    backend, log, store, binary = stateful_docker
    run = RunSpec(
        "missing-marker", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable"
    )
    lease = await backend.prepare_run(run)
    second = DockerRunnerBackend(binary)
    attached = await second.attach_run(
        run,
        WorkspaceIdentity("docker", lease.lease_id, lease.incarnation),
        expect_staged=expect_staged,
    )
    before = len(_stateful_commands(log))
    if expect_staged:
        with pytest.raises(WorkspaceAttachError, match="marker"):
            await second.run_command(CommandSpec("true", execution=_minimal()), attached)
        commands = _stateful_commands(log)[before:]
        assert not any(argv[0] == "cp" and argv[1] == "-a" for argv in commands)
    else:
        result = await second.run_command(CommandSpec("true", execution=_minimal()), attached)
        assert result.outcome == "completed"
        assert (store / "volumes/conductor-ws-missing-marker/.conductor-staged").read_text() == (
            run.bundle.digest if run.bundle is not None else ""
        )
        commands = _stateful_commands(log)[before:]
        assert any(argv[0] == "cp" and argv[1] == "-a" for argv in commands)
    assert not any(argv[:2] == ["volume", "rm"] for argv in commands)
    assert not any(argv[:2] == ["volume", "create"] for argv in commands)
    if not expect_staged:
        assert (store / "volumes/conductor-ws-missing-marker/main/payload").read_text() == (
            "payload"
        )


@pytest.mark.asyncio
async def test_eager_retention_and_legacy_labels(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
) -> None:
    # Requirement: retained workspaces exist before a command; legacy ones stay lazy and unlabeled.
    backend, log, store, _binary = stateful_docker
    lease = await backend.prepare_run(RunSpec("eager", workspace_persistence="on-failure"))
    assert lease.incarnation
    assert (store / "volumes/conductor-ws-eager/labels.json").exists()
    commands = _stateful_commands(log)
    assert not any(argv[0] == "cp" for argv in commands)
    create = next(argv for argv in commands if argv[:2] == ["volume", "create"])
    assert "io.conductor.retention=on-failure" in create
    assert f"io.conductor.incarnation={lease.incarnation}" in create
    await backend.prepare_run(RunSpec("legacy"))
    assert not (store / "volumes/conductor-ws-legacy").exists()
    legacy = await backend.prepare_run(RunSpec("legacy-argv"))
    await backend.run_command(CommandSpec("true", execution=_minimal()), legacy)
    legacy_create = next(
        argv
        for argv in _stateful_commands(log)
        if argv[:2] == ["volume", "create"] and argv[-1] == "conductor-ws-legacy-argv"
    )
    assert not any("io.conductor.retention=" in arg for arg in legacy_create)
    legacy_exec = next(
        argv for argv in _stateful_commands(log) if argv[0] == "create" and "--env-file" in argv
    )
    assert not any("io.conductor.attempt_id=" in arg for arg in legacy_exec)


@pytest.mark.asyncio
async def test_eager_retention_never_replaces_another_incarnation(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
) -> None:
    # Requirement: preparing a retained run cannot delete an existing incarnation.
    backend, log, store, binary = stateful_docker
    await backend.prepare_run(RunSpec("eager-collision", workspace_persistence="durable"))
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="label mismatch"):
        await DockerRunnerBackend(binary).prepare_run(
            RunSpec("eager-collision", workspace_persistence="durable")
        )
    assert not any(
        argv[:2] in (["volume", "create"], ["volume", "rm"])
        for argv in _stateful_commands(log)[before:]
    )
    assert (store / "volumes/conductor-ws-eager-collision").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["fail-tree-once", "fail-marker-once"])
async def test_staging_retries_without_early_marker(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str], tmp_path: Path, failure: str
) -> None:
    # Requirement: failed tree or marker copy leaves no committed marker,
    # and a later command retries.
    backend, log, store, _binary = stateful_docker
    run = RunSpec("retry", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    (store / failure).touch()
    spec = CommandSpec("true", execution=_minimal())
    assert (await backend.run_command(spec, lease)).outcome == "start_failed"
    assert not (store / "volumes/conductor-ws-retry/.conductor-staged").exists()
    assert (await backend.run_command(spec, lease)).outcome == "completed"
    cp = [argv for argv in _stateful_commands(log) if argv[0] == "cp"]
    assert sum(argv[1] == "-a" and argv[-1].endswith(":/workspace") for argv in cp) == 2
    assert sum(argv[1] == "-a" and argv[-1].endswith("/.conductor-staged") for argv in cp) == (
        1 if failure == "fail-tree-once" else 2
    )


@pytest.mark.asyncio
async def test_attach_mismatch_and_missing_never_replace(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str], tmp_path: Path
) -> None:
    # Requirement: unknown identity, missing volume, and label drift fail without mutation.
    backend, log, store, binary = stateful_docker
    run = RunSpec("identity", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    identity = WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
    second = DockerRunnerBackend(binary)
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="identity"):
        await second.attach_run(run, WorkspaceIdentity("local", lease.lease_id, lease.incarnation))
    with pytest.raises(WorkspaceAttachError, match="identity"):
        await second.attach_run(run, WorkspaceIdentity("docker", "other", lease.incarnation))
    with pytest.raises(WorkspaceAttachError, match="label mismatch"):
        await second.attach_run(run, WorkspaceIdentity("docker", lease.lease_id, "other"))
    labels = store / "volumes/conductor-ws-identity/labels.json"
    original = labels.read_text()
    labels.write_text(original.replace(lease.incarnation, "wrong"))
    with pytest.raises(WorkspaceAttachError, match="label mismatch"):
        await second.attach_run(run, identity)
    labels.write_text(
        original.replace('io.conductor.run_id": "identity', 'io.conductor.run_id": "wrong')
    )
    with pytest.raises(WorkspaceAttachError, match="label mismatch"):
        await second.attach_run(run, identity)
    labels.write_text(original)
    required = {
        key: value
        for key, value in json.loads(original).items()
        if key
        in {
            "io.conductor.managed",
            "io.conductor.run_id",
            "io.conductor.resource",
            "io.conductor.incarnation",
        }
    }
    labels.write_text(json.dumps(required))
    assert await second.attach_run(run, identity) == lease
    labels.write_text(original)
    # An absent volume is a distinct failure once the run id matches.
    missing_run = RunSpec("never-created", workspace_persistence="durable")
    with pytest.raises(WorkspaceAttachError, match="missing"):
        await second.attach_run(missing_run, WorkspaceIdentity("docker", "never-created", "token"))
    assert not any(
        argv[:2] in (["volume", "rm"], ["volume", "create"])
        for argv in _stateful_commands(log)[before:]
    )


@pytest.mark.asyncio
async def test_attach_digest_mismatch_is_fatal(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str], tmp_path: Path
) -> None:
    # Requirement: a committed marker with another digest is never overwritten,
    # even if staging is allowed.
    backend, log, _store, binary = stateful_docker
    run = RunSpec("digest", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    await backend.run_command(CommandSpec("true", execution=_minimal()), lease)
    assert run.bundle is not None
    changed = replace(run, bundle=BundleRef("sha256:other", run.bundle.store_path))
    second = DockerRunnerBackend(binary)
    attached = await second.attach_run(
        changed, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
    )
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="digest mismatch"):
        await second.run_command(CommandSpec("true", execution=_minimal()), attached)
    assert not any(argv[0] == "cp" and argv[1] == "-a" for argv in _stateful_commands(log)[before:])


@pytest.mark.asyncio
@pytest.mark.parametrize("expect_staged", [False, True])
async def test_attached_command_rechecks_marker_after_tampering(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
    tmp_path: Path,
    expect_staged: bool,
) -> None:
    # Requirement: every command on an attached lease rejects a marker changed after staging.
    backend, log, store, binary = stateful_docker
    run = RunSpec("tamper", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    spec = CommandSpec("true", execution=_minimal())
    assert (await backend.run_command(spec, lease)).outcome == "completed"
    attached_backend = DockerRunnerBackend(binary)
    attached = await attached_backend.attach_run(
        run,
        WorkspaceIdentity("docker", lease.lease_id, lease.incarnation),
        expect_staged=expect_staged,
    )
    assert (await attached_backend.run_command(spec, attached)).outcome == "completed"
    marker = store / "volumes/conductor-ws-tamper/.conductor-staged"
    marker.write_text("sha256:foreign", encoding="utf-8")
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="digest mismatch"):
        await attached_backend.run_command(spec, attached)
    commands = _stateful_commands(log)[before:]
    assert sum(argv[0] == "cp" and argv[1].endswith("/.conductor-staged") for argv in commands) == 1
    assert not any(argv[0] == "cp" and argv[1] == "-a" for argv in commands)
    assert not any(argv[0] == "create" and "--env-file" in argv for argv in commands)


@pytest.mark.asyncio
async def test_dispatch_callback_only_after_attached_precreate_checks(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
    tmp_path: Path,
) -> None:
    # Requirement: one callback per Docker create, none when marker verification refuses it.
    backend, log, store, binary = stateful_docker
    run = RunSpec(
        "dispatch-notify", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable"
    )
    lease = await backend.prepare_run(run)
    spec = CommandSpec("true", execution=_minimal())
    dispatched: list[str] = []

    def notify() -> None:
        dispatched.append("create")

    assert (await backend.run_command(spec, lease, on_dispatch=notify)).outcome == "completed"
    assert dispatched == ["create"]
    attached_backend = DockerRunnerBackend(binary)
    attached = await attached_backend.attach_run(
        run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation), expect_staged=True
    )
    marker = store / "volumes/conductor-ws-dispatch-notify/.conductor-staged"
    marker.write_text("sha256:foreign", encoding="utf-8")
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="digest mismatch"):
        await attached_backend.run_command(spec, attached, on_dispatch=notify)
    assert dispatched == ["create"]
    assert not any(
        argv[0] == "create" and "--env-file" in argv for argv in _stateful_commands(log)[before:]
    )


@pytest.mark.asyncio
async def test_concurrent_attached_commands_probe_marker_independently(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: an attached command cannot inherit another command's in-flight marker read.
    owner, log, store, binary = stateful_docker
    run = RunSpec("concurrent", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable")
    lease = await owner.prepare_run(run)
    spec = CommandSpec("true", execution=_minimal())
    assert (await owner.run_command(spec, lease)).outcome == "completed"
    backend = DockerRunnerBackend(binary)
    attached = await backend.attach_run(
        run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation), expect_staged=True
    )
    original_probe = backend._probe_marker
    original_ensure = backend._ensure_staged
    first_probed = asyncio.Event()
    second_entered = asyncio.Event()
    release_first = asyncio.Event()
    probe_calls = 0
    ensure_calls = 0

    async def paused_probe(
        current_lease: WorkspaceLease, execution: ResolvedExecutionSpec
    ) -> str | None:
        nonlocal probe_calls
        marker = await original_probe(current_lease, execution)
        probe_calls += 1
        if probe_calls == 1:
            first_probed.set()
            await release_first.wait()
        return marker

    async def signaled_ensure(
        current_lease: WorkspaceLease,
        execution: ResolvedExecutionSpec,
        diagnostics: Callable[[str], None] | None,
    ) -> None:
        nonlocal ensure_calls
        ensure_calls += 1
        if ensure_calls == 2:
            second_entered.set()
        await original_ensure(current_lease, execution, diagnostics)

    monkeypatch.setattr(backend, "_probe_marker", paused_probe)
    monkeypatch.setattr(backend, "_ensure_staged", signaled_ensure)
    before = len(_stateful_commands(log))
    first = asyncio.create_task(backend.run_command(spec, attached))
    try:
        await asyncio.wait_for(first_probed.wait(), 10)
        (store / "volumes/conductor-ws-concurrent/.conductor-staged").write_text(
            "sha256:foreign", encoding="utf-8"
        )
        second = asyncio.create_task(backend.run_command(spec, attached))
        await asyncio.wait_for(second_entered.wait(), 10)
    finally:
        release_first.set()
    await asyncio.wait_for(first, 10)
    with pytest.raises(WorkspaceAttachError, match="digest mismatch"):
        await asyncio.wait_for(second, 10)
    commands = _stateful_commands(log)[before:]
    assert sum(argv[0] == "cp" and argv[1].endswith("/.conductor-staged") for argv in commands) == 2
    assert not any(argv[0] == "cp" and argv[1] == "-a" for argv in commands)


@pytest.mark.asyncio
async def test_attach_marker_probe_error_never_stages(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str], tmp_path: Path
) -> None:
    # Requirement: a failed marker read is not mistaken for an absent marker.
    backend, log, store, binary = stateful_docker
    run = RunSpec("probe", bundle=_stateful_bundle(tmp_path), workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    attached_backend = DockerRunnerBackend(binary)
    attached = await attached_backend.attach_run(
        run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
    )
    (store / "fail-probe-once").touch()
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="probe failed"):
        await attached_backend.run_command(CommandSpec("true", execution=_minimal()), attached)
    commands = _stateful_commands(log)[before:]
    assert any(argv[0] == "cp" and argv[1].endswith("/.conductor-staged") for argv in commands)
    assert not any(argv[0] == "cp" and argv[1] == "-a" for argv in commands)
    assert not any(argv[:2] in (["volume", "create"], ["volume", "rm"]) for argv in commands)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["drift", "gone", "auto-create"])
async def test_attach_drift_or_loss_before_first_command(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    # Requirement: a retained lease never replaces a missing or relabeled
    # volume on command dispatch.
    backend, log, store, binary = stateful_docker
    run = RunSpec("race", workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    attached_backend = DockerRunnerBackend(binary)
    attached = await attached_backend.attach_run(
        run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
    )
    volume = store / "volumes/conductor-ws-race"
    if change == "drift":
        (volume / "labels.json").write_text("{}")
    elif change == "gone":
        import shutil

        shutil.rmtree(volume)
    else:
        monkeypatch.setenv("FAKE_DOCKER_DROP_ON_EXEC_CREATE", "1")
        attached_backend._cli_env = dict(os.environ)
    before = len(_stateful_commands(log))
    with pytest.raises(WorkspaceAttachError, match="missing|mismatch"):
        await attached_backend.run_command(CommandSpec("true", execution=_minimal()), attached)
    commands = _stateful_commands(log)[before:]
    assert not any(argv[:2] in (["volume", "create"], ["volume", "rm"]) for argv in commands)
    assert not any(argv[0] == "cp" for argv in commands)
    if change == "auto-create":
        assert any(argv[:2] == ["rm", "-f"] for argv in commands)
        assert json.loads((volume / "labels.json").read_text()) == {}
    else:
        assert not any(argv[0] == "create" for argv in commands)


@pytest.mark.asyncio
async def test_retain_skips_volume_removal_but_reclaims_containers(
    stateful_docker: tuple[DockerRunnerBackend, Path, Path, str],
) -> None:
    # Requirement: retain only the owned volume; orphaned managed containers are still removed.
    backend, log, store, _binary = stateful_docker
    lease = await backend.prepare_run(RunSpec("keep", workspace_persistence="durable"))
    rc, output, _ = await backend._run_docker(
        backend._scratch_argv(lease, _minimal(), "conductor-orphan")
    )
    assert rc == 0 and len(output.strip()) == 64
    before = len(_stateful_commands(log))
    await backend.finalize_run(lease, "failed", retain=True)
    commands = _stateful_commands(log)[before:]
    assert ["rm", "-f", output.strip()] in commands
    assert json.loads((store / "containers.json").read_text()) == {}
    assert not any(argv[:2] == ["volume", "rm"] for argv in commands)
    assert (store / "volumes/conductor-ws-keep").exists()


async def test_same_instance_reattach(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], mcp_run: RunSpec, mcp_spec: McpServerSpec
) -> None:
    # Requirement: only the new handle may use the retained volume, without restaging it.
    from tests.test_execution.test_docker_agent_realm import _spec

    backend, log, store = fake_realm
    run = replace(mcp_run, workspace_persistence="on-failure")
    old = await backend.prepare_run(run)
    identity = WorkspaceIdentity("docker", old.lease_id, old.incarnation)
    target = await backend.open_mcp_stdio(mcp_spec, old)
    target.mark_launch_attempted()
    await backend.finalize_run(old, "failed", retain=True)
    retained = json.loads(store.read_text())
    before = len(_records(log))
    current = await backend.attach_run(run, identity, expect_staged=True)
    assert current == old and current is not old
    spec = CommandSpec("true", execution=_minimal())
    assert (await backend.run_command(spec, current)).exit_code == 0
    with pytest.raises(WorkspaceAttachError):
        await backend.attach_run(run, identity)
    checkpoint = len(_records(log))
    with pytest.raises(ExecutionSpecError, match="backend is finalizing"):
        await backend.run_command(spec, old)
    with pytest.raises(ConfigurationError):
        await backend.run_agent(_spec(), old)
    with pytest.raises(ExecutionSpecError):
        await backend.open_mcp_stdio(mcp_spec, old)
    with pytest.raises(ExecutionSpecError):
        await target.validate_started()
    await backend.finalize_run(old, "succeeded")
    assert len(_records(log)) == checkpoint
    assert json.loads(store.read_text()) == retained
    assert not any(row["argv"][:2] == ["cp", "-a"] for row in _records(log)[before:])
    await target.aclose()
    assert _records(log)[-1]["argv"] == ["rm", "-f", target.args[-1]]
    await backend.finalize_run(current, "succeeded")
    assert json.loads(store.read_text())["volumes"] == {}


@pytest.mark.parametrize("conflict", ["unstaged", "exec", "runner", "inventory"])
async def test_same_instance_reattach_ephemeral(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], conflict: str
) -> None:
    # Requirement: revoke even an unused handle; never replace an occupied or unknown volume.
    backend, log, store = fake_realm
    old = await _lease(backend)
    spec = CommandSpec("true", execution=_minimal())
    if conflict == "unstaged":
        current = await _lease(backend)
        assert (await backend.run_command(spec, current)).exit_code == 0
        snapshot = store.read_bytes()
        before = len(_records(log))
        with pytest.raises(ExecutionSpecError, match="backend is finalizing"):
            await backend.run_command(spec, old)
        await backend.finalize_run(old, "failed")
        assert len(_records(log)) == before
        assert store.read_bytes() == snapshot
        return

    assert (await backend.run_command(spec, old)).exit_code == 0
    if conflict == "inventory":
        backend._cli_env["FAKE_DOCKER_SCENARIO"] = "mcp-inventory-fails"
        reason = "could not list"
    else:
        labels = backend._label_args(backend._labels(old, conflict))
        rc, _, _ = await backend._run_docker(
            (
                "create",
                "--name",
                "conductor-survivor",
                *labels,
                "-v",
                f"{backend._volume_name(old)}:/workspace",
                "alpine",
            )
        )
        assert rc == 0
        reason = "surviving execution containers"
    snapshot = store.read_bytes()
    before = len(_records(log))
    current = await _lease(backend)
    with pytest.raises(WorkspaceAttachError, match=reason):
        await backend.run_command(spec, current)
    assert store.read_bytes() == snapshot
    assert not any(
        row["argv"][:2] in (["volume", "rm"], ["volume", "create"])
        for row in _records(log)[before:]
    )


async def test_duplicate_finalize_joins(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Requirement: even a repeatedly cancelled waiter joins one sweep with the first policy.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(RunSpec("join", workspace_persistence="on-failure"))
    entered, joined, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
    finalize = backend._finalize_resources

    async def hold(current: WorkspaceLease, *, retain: bool = False) -> None:
        entered.set()
        await release.wait()
        await finalize(current, retain=retain)

    async def duplicate() -> None:
        joined.set()
        await backend.finalize_run(lease, "succeeded")

    monkeypatch.setattr(backend, "_finalize_resources", hold)
    async with asyncio.timeout(15), asyncio.TaskGroup() as tasks:
        first = tasks.create_task(backend.finalize_run(lease, "failed", retain=True))
        try:
            await entered.wait()
            second = tasks.create_task(duplicate())
            await joined.wait()
            for _ in range(2):
                second.cancel()
                await asyncio.sleep(0)
                assert not second.done()
        finally:
            release.set()
    assert first.result() is None and second.cancelled()
    assert sum(row["argv"][0] == "ps" for row in _records(log)) == 1
    assert "conductor-ws-join" in json.loads(store.read_text())["volumes"]


@pytest.mark.parametrize("retain", [False, True])
async def test_mcp_orphan_cleanup_only_verified_ids(fake_realm, mcp_run, retain):
    # Requirement: terminal owners permit reclaiming verified MCP orphans under ordinary retention.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    from conductor.execution.types import McpServerSpec

    target = await backend.open_mcp_stdio(
        McpServerSpec("peer", ("peer",), {}, execution=_minimal()), lease
    )
    identifier = target.args[-1]
    before = len(log.read_text().splitlines())
    await backend.finalize_run(lease, "failed", retain=retain)

    after = json.loads(store.read_text())
    assert after["containers"] == {}
    assert bool(after["volumes"]) is retain
    rows = [json.loads(line)["argv"] for line in log.read_text().splitlines()[before:]]
    removals = [row for row in rows if row[0] == "rm"]
    assert removals == [["rm", "-f", identifier]]


async def test_mcp_orphan_mismatch_refuses_attach_without_removal(fake_realm, mcp_run, mcp_spec):
    # Requirement: retained resources block attachment without adoption, cleanup, or staging.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    await target.aclose()
    await backend.finalize_run(lease, "failed", retain=True)
    name = target.identity
    assert (
        await backend._run_docker(
            (
                "create",
                "--name",
                name,
                *backend._label_args(
                    backend._labels(lease, "exec") | {"io.conductor.incarnation": "old"}
                ),
                "--entrypoint",
                "peer",
                "peer:image",
            )
        )
    )[0] == 0
    before = len(log.read_text().splitlines())
    other = DockerRunnerBackend("docker")
    with pytest.raises(WorkspaceAttachError, match="ownership|surviving"):
        await other.attach_run(
            mcp_run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
        )
    after = [json.loads(line)["argv"] for line in log.read_text().splitlines()[before:]]
    assert not any(row[0] in {"cp", "start", "run", "rm"} for row in after)
    assert name in json.loads(store.read_text())["containers"]


async def test_mcp_cleanup_complete_proof_allows_retained_attach(fake_realm, mcp_run, mcp_spec):
    # Requirement: confirmed cleanup removes the target and resumes the same staged volume.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    target.mark_launch_attempted()
    assert (await backend._run_docker(target.args))[0] == 0
    await target.validate_started()
    await target.aclose()
    old = json.loads(store.read_text())
    assert old["containers"] == {}
    first_id = target.args[-1]
    await backend.finalize_run(lease, "failed", retain=True)
    before = len(log.read_text().splitlines())
    other = DockerRunnerBackend("docker")
    resumed = await other.attach_run(
        mcp_run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation), expect_staged=True
    )
    target = await other.open_mcp_stdio(mcp_spec, resumed)
    new = json.loads(store.read_text())
    assert target.args[-1] != first_id
    assert new["volumes"] == old["volumes"]
    target.mark_launch_attempted()
    assert (await other._run_docker(target.args))[0] == 0
    await target.validate_started()
    await target.aclose()
    await other.finalize_run(resumed, "succeeded")
    later = [json.loads(line)["argv"] for line in log.read_text().splitlines()[before:]]
    assert not any(row[:2] == ["cp", "-a"] for row in later)
    final = json.loads(store.read_text())
    assert final["volumes"] == {} and final["containers"] == {}


@pytest.mark.parametrize("phase", ["volume", "pull"])
async def test_non_mcp_attach_and_pull_keep_daemon_diagnostics(fake_realm, mcp_run, phase):
    # Requirement: ordinary Docker attach/script diagnostics retain their existing detail.
    backend, log, store = fake_realm
    run = replace(mcp_run, workspace_persistence="on-failure")
    lease = await backend.prepare_run(run)
    other = DockerRunnerBackend("docker")
    other._cli_env["FAKE_DOCKER_SCENARIO"] = f"attach-{phase}-error"
    before = len(log.read_text().splitlines())
    original = json.loads(store.read_text())
    if phase == "volume":
        with pytest.raises(WorkspaceAttachError, match="SECRET_DAEMON_VALUE"):
            await other.attach_run(
                run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
            )
    else:
        attached = await other.attach_run(
            run, WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
        )
        diagnostics = []
        result = await other.run_command(
            CommandSpec("true", execution=_minimal()), attached, diagnostics=diagnostics.append
        )
        assert result.outcome == "start_failed"
        assert result.start_error is not None
        assert "SECRET_DAEMON_VALUE" in result.start_error.message
        assert any("SECRET_DAEMON_VALUE" in line for line in diagnostics)
    assert json.loads(store.read_text()) == original
    rows = [json.loads(line)["argv"] for line in log.read_text().splitlines()[before:]]
    assert not any(row[0] in {"create", "run", "start", "rm"} for row in rows)
    assert not any(row[:2] == ["volume", "rm"] for row in rows)
