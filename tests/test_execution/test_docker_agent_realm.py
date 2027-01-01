"""Daemon-free Docker agent realm contract tests."""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import os
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from conductor.bundle.collector import collect_bundle
from conductor.exceptions import ConfigurationError, ProviderError
from conductor.execution import docker_agent
from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.docker_paths import map_agent_paths
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.types import (
    AgentResult,
    AgentSpec,
    BundleRef,
    CommandSpec,
    ResolvedExecutionSpec,
    RunSpec,
    WorkspaceIdentity,
)


def _bundle(tmp_path: Path) -> BundleRef:
    store = tmp_path / "bundle"
    (store / "tree/main").mkdir(parents=True)
    (store / "bundle.json").write_text(
        json.dumps({"entries": [], "skills_topology": {}, "plugins_topology": {}}),
        encoding="utf-8",
    )
    return BundleRef("sha256:test", str(store), source_roots=((str(tmp_path), "main"),))


def _spec(image: str = "runner:2") -> AgentSpec:
    return AgentSpec(
        name="agent",
        execution_id="exec-1",
        model_provider="copilot",
        model=None,
        rendered_prompt="work",
        execution=ResolvedExecutionSpec(image=image),
        provider_credentials={"api_key": "never-in-argv"},
        env_overlay={"TOKEN": "secret-overlay"},
    )


def _rows(log: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


async def test_realm_cache_ttl_reaches_usage_cost(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    from conductor.engine.pricing import calculate_cost
    from conductor.engine.usage import UsageTracker
    from conductor.providers.base import AgentOutput

    backend, _, _ = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-cache-ttl"
    lease = await backend.prepare_run(RunSpec("cache-ttl", bundle=_bundle(tmp_path)))
    result = await backend.run_agent(_spec(), lease)
    assert result.cache_write_tokens == 80 and result.cache_write_1h_tokens == 50
    output = AgentOutput(
        content=result.content,
        raw_response=None,
        model=result.model,
        input_tokens=result.input_tokens,
        cache_write_tokens=result.cache_write_tokens,
        cache_write_1h_tokens=result.cache_write_1h_tokens,
    )
    cost = UsageTracker().record("agent", output, 0).cost_usd
    default = calculate_cost(result.model, 100, 0, cache_write_tokens=80)
    assert cost is not None and default is not None and cost > default


async def test_independent_runner_stop(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: stop all runners once without waiting for a peer or sweeping other resources.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(RunSpec("release", bundle=_bundle(tmp_path)))
    for image in ("runner:a", "runner:b"):
        await backend.run_agent(_spec(image), lease)
    first, second = [c["Id"] for c in json.loads(store.read_text())["containers"].values()]
    scratch = backend._scratch_argv(lease, ResolvedExecutionSpec("image"), "conductor-orphan")
    rc, receipt, _ = await backend._run_docker(scratch)
    assert rc == 0
    original = backend._run_docker
    held, released, resume = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def pause(argv: Sequence[str], *, timeout: float = 300) -> tuple[int, str, str]:
        if argv[0] == "stop" and argv[-1] == first:
            held.set()
            await resume.wait()
        result = await original(argv, timeout=timeout)
        if tuple(argv) == ("rm", "-f", second):
            released.set()
        return result

    monkeypatch.setattr(backend, "_run_docker", pause)
    before = len(_rows(log))
    stopping = backend.begin_release(lease, "succeeded", deadline=None, retain=False)
    try:
        assert backend.begin_release(lease, "failed", deadline=None, retain=True) is stopping
        with pytest.raises(ConfigurationError, match="finalizing"):
            await backend.run_agent(_spec(), lease)
        async with asyncio.timeout(15):
            await held.wait()
            await released.wait()
            assert not stopping.done()
    finally:
        resume.set()
        await asyncio.wait_for(stopping, 15)
    assert list(json.loads(store.read_text())["containers"]) == ["conductor-orphan"]
    assert not any(row["argv"][0] == "ps" for row in _rows(log)[before:])
    await backend.finalize_run(lease, "failed", retain=True)
    commands = [row["argv"] for row in _rows(log)[before:]]
    for identifier in (first, second):
        assert commands.count(["stop", "-t", "5", identifier]) == 1
        assert commands.count(["rm", "-f", identifier]) == 1
    assert ["rm", "-f", receipt.strip()] in commands
    state = json.loads(store.read_text())
    assert state["containers"] == state["volumes"] == {}


@pytest.mark.parametrize("role", ["scratch", "exec", "runner"])
@pytest.mark.parametrize("receipt", ["", "a" * 12], ids=["empty", "truncated"])
async def test_invalid_create_receipt_cannot_authorize_use_or_direct_cleanup(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    role: str,
    receipt: str,
) -> None:
    # Requirement: exit zero without a full ID authorizes neither use nor removal by name.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(RunSpec("invalid", bundle=_bundle(tmp_path)))
    original = backend._run_docker

    async def lose_receipt(argv: Sequence[str], **kwargs: Any) -> tuple[int, str, str]:
        rc, output, error = await original(argv, **kwargs)
        if argv[0] == "create" and f"io.conductor.resource={role}" in argv:
            assert rc == 0
            return rc, receipt, error
        return rc, output, error

    monkeypatch.setattr(backend, "_run_docker", lose_receipt)
    if role == "runner":
        with pytest.raises(ExecutionSpecError, match="container ID"):
            await backend.run_agent(_spec(), lease)
    else:
        result = await backend.run_command(CommandSpec("true", execution=_spec().execution), lease)
        assert result.outcome == "start_failed" and "container ID" in result.stderr

    commands = [row["argv"] for row in _rows(log)]
    create = next(i for i, argv in enumerate(commands) if f"io.conductor.resource={role}" in argv)
    assert not any(a[0] in {"start", "exec", "cp", "kill", "rm"} for a in commands[create + 1 :])
    (pending,) = json.loads(store.read_text())["containers"].values()
    assert pending["Config"]["Labels"]["io.conductor.resource"] == role
    # Only the later verified sweep can recover the container.
    await backend.finalize_run(lease, "failed")
    assert json.loads(store.read_text())["containers"] == {}


async def test_reassigned_names_cannot_redirect_staging_or_execution(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: even before the first copy or start, only create receipts identify our targets.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(RunSpec("redirect", bundle=_bundle(tmp_path)))
    original = backend._run_docker
    receipts: dict[str, list[str]] = {"scratch": [], "runner": [], "exec": []}
    replacements = {}

    async def reassign_name(argv: Sequence[str], **kwargs: Any) -> tuple[int, str, str]:
        result = await original(argv, **kwargs)
        if argv[0] == "create":
            state = json.loads(store.read_text())
            name = argv[argv.index("--name") + 1]
            owned = state["containers"].pop(name)
            receipts[owned["Config"]["Labels"]["io.conductor.resource"]].append(result[1].strip())
            renamed = f"original-{name}"
            state["containers"][renamed] = {**owned, "Name": f"/{renamed}"}
            replacements[name] = {**owned, "Id": f"{len(replacements) + 1:064x}", "Volume": "other"}
            state["containers"][name] = replacements[name]
            store.write_text(json.dumps(state))
        return result

    monkeypatch.setattr(backend, "_run_docker", reassign_name)
    assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
    result = await backend.run_command(CommandSpec("true", execution=_spec().execution), lease)
    assert result.outcome == "completed"
    await backend.finalize_run(lease, "succeeded")

    stage, probe = receipts["scratch"]
    (runner,) = receipts["runner"]
    (script,) = receipts["exec"]
    commands = [row["argv"] for row in _rows(log)]
    assert [a[-1] for a in commands if a[0] == "start"] == [runner, script]
    assert {a[2] for a in commands if a[0] == "exec"} == {runner}
    copies = [a for a in commands if a[0] == "cp"]
    assert [a[-1].split(":")[0] for a in copies if a[1] == "-a"] == [stage, stage]
    assert [a[1].split(":")[0] for a in copies if a[1] != "-a"] == [probe]
    assert json.loads(store.read_text())["containers"] == replacements


@pytest.mark.parametrize("change", ["missing-labels", "retained"])
async def test_runner_refuses_replaced_workspace_before_start(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    # Requirement: losing the volume during runner creation must prevent start and dispatch.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(RunSpec("race", bundle=_bundle(tmp_path)))
    original = backend._run_docker

    async def lose_volume(argv: list[str], **kwargs: Any) -> tuple[int, str, str]:
        result = await original(argv, **kwargs)
        if argv[0] == "create" and "io.conductor.resource=runner" in argv:
            state = json.loads(store.read_text())
            labels = state["volumes"][backend._volume_name(lease)]
            if change == "retained":
                labels["io.conductor.retention"] = "durable"
            else:
                labels.clear()
            store.write_text(json.dumps(state))
        return result

    monkeypatch.setattr(backend, "_run_docker", lose_volume)
    with pytest.raises(WorkspaceAttachError, match="label mismatch"):
        await backend.run_agent(_spec(), lease)
    assert not any(row["argv"][0] in {"start", "exec"} for row in _rows(log))
    assert json.loads(store.read_text())["containers"] == {}


async def test_surviving_runner_blocks_resume_without_mutation(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: an unconfirmed runner can still write to a retained workspace.
    backend, _, store = fake_realm
    run = RunSpec("survivor", bundle=_bundle(tmp_path), workspace_persistence="durable")
    lease = await backend.prepare_run(run)
    await backend.run_agent(_spec(), lease)
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "termination-fails"
    await backend.finalize_run(lease, "cancelled", retain=True)
    before = store.read_bytes()
    (runner,) = json.loads(before)["containers"].values()
    assert runner["Config"]["Labels"]["io.conductor.resource"] == "runner"
    identity = WorkspaceIdentity("docker", lease.lease_id, lease.incarnation)
    with pytest.raises(WorkspaceAttachError, match="surviving"):
        await DockerRunnerBackend().attach_run(run, identity, expect_staged=True)
    assert store.read_bytes() == before


@pytest.mark.asyncio
async def test_missing_bundle_fails_before_docker_io(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
) -> None:
    # Requirement: a Docker agent cannot start an unstaged runner container.
    backend, log, _state = fake_realm
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1"))
    with pytest.raises(ConfigurationError, match="published run bundle"):
        await backend.run_agent(_spec(), lease)
    assert not log.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("endpoint", "disabled", "expected_disabled"),
    [
        (None, None, "true"),
        (None, "false", "true"),
        ("http://collector:4318", None, "false"),
        ("http://collector:4318", "true", "true"),
    ],
)
async def test_image_otel_runner_reuses_container_and_cleans_all_resources(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    endpoint: str | None,
    disabled: str | None,
    expected_disabled: str,
) -> None:
    # Requirement: calls share a lease-owned runner; finalize leaves no labeled resources.
    backend, log, state = fake_realm
    backend._cli_env["OTEL_EXPORTER_OTLP_ENDPOINT"] = "http://host-only:4318"
    backend._cli_env["HOST_ONLY"] = "not-for-runner"
    backend._cli_env["FAKE_DOCKER_FEATURES"] = "interrupt"
    spec = _spec()
    assert spec.execution is not None
    explicit = {
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint,
        "OTEL_SDK_DISABLED": disabled,
        "COPILOT_OTEL_ENABLED": "true",
    }
    spec = replace(
        spec,
        execution=replace(
            spec.execution,
            env=tuple((name, value) for name, value in explicit.items() if value is not None),
        ),
    )
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    assert backend.capabilities().interrupt is False
    assert (await backend.run_agent(spec, lease)).content == {"answer": "agent"}
    assert backend.capabilities().interrupt is True
    assert (await backend.run_agent(spec, lease)).content == {"answer": "agent"}
    creates = [
        row
        for row in _rows(log)
        if row["argv"][0] == "create" and "io.conductor.resource=runner" in row["argv"]
    ]
    assert len(creates) == 1
    argv = creates[0]["argv"]
    assert argv[-5:] == ["--entrypoint", "python", "runner:2", "-m", "conductor.aca_runner"]
    # Requirement: old runner images cannot activate telemetry through their baked environment.
    assert "--publish" not in argv and "-p" not in argv and "--env-file" in argv
    env = dict(line.split("=", 1) for line in creates[0]["env_file_content"].splitlines())
    assert env == {
        "ACA_RUNNER_HOST": "127.0.0.1",
        "ACA_RUNNER_PORT": "8080",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "",
        "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": endpoint or "",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "",
        "OTEL_EXPORTER_OTLP_TRACES_PROTOCOL": "",
        "OTEL_EXPORTER_OTLP_HEADERS": "",
        "OTEL_EXPORTER_OTLP_TRACES_HEADERS": "",
        "OTEL_RESOURCE_ATTRIBUTES": "",
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT": "",
        "OTEL_INSTRUMENTATION_GENAI_CAPTURE_CONTENT": "",
        "OTEL_SDK_DISABLED": expected_disabled,
        "COPILOT_OTEL_ENABLED": "false",
    }
    assert "secret-overlay" not in json.dumps(argv) and "never-in-argv" not in json.dumps(argv)
    assert any(
        row["argv"][:2] == ["exec", "-i"] and "--health" in row["argv"] for row in _rows(log)
    )
    runner_name = argv[argv.index("--name") + 1]
    identifier = json.loads(state.read_text())["containers"][runner_name]["Id"]
    await backend.finalize_run(lease, "succeeded")
    await backend.finalize_run(lease, "succeeded")
    # Requirement: normal runner retirement allows a graceful stop before removal.
    assert [
        row["argv"]
        for row in _rows(log)
        if row["argv"][-1] in (identifier, runner_name) and row["argv"][0] in {"kill", "stop", "rm"}
    ] == [
        ["stop", "-t", "5", identifier],
        ["rm", "-f", identifier],
    ]
    assert backend.capabilities().interrupt is False
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["timeout", "nonzero", "exception", "absent"])
async def test_runner_stop_failure_warns_but_removal_still_confirms(
    failure: str,
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: removal confirms cleanup, not a graceful telemetry drain.
    from conductor.execution.docker import _CLI_TIMEOUT_RC

    backend, log, state = fake_realm
    assert backend._resolved_binary() == str(next((tmp_path / "bin").iterdir()))
    lease = await backend.prepare_run(RunSpec(run_id="stop-timeout", bundle=_bundle(tmp_path)))
    assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
    run_docker = backend._run_docker

    async def fail_stop(args: tuple[str, ...], **kwargs: Any) -> tuple[int, str, str]:
        if args[0] == "stop":
            assert args[:3] == ("stop", "-t", "5")
            assert kwargs["timeout"] == 10
            if failure == "exception":
                raise OSError("private diagnostic")
            if failure == "nonzero":
                return 1, "", "private diagnostic"
            if failure == "absent":
                return 1, "", f"No such container: {args[-1]}"
            return _CLI_TIMEOUT_RC, "", "Docker CLI command timed out"
        return await run_docker(args, **kwargs)

    monkeypatch.setattr(backend, "_run_docker", fail_stop)
    await backend.finalize_run(lease, "succeeded")
    if failure == "absent":
        assert "Docker runner stop" not in caplog.text
    else:
        reason = "timed out" if failure == "timeout" else "failed"
        assert f"Docker runner stop {reason}" in caplog.text
    assert "private diagnostic" not in caplog.text
    assert "cleanup unconfirmed" not in caplog.text
    assert not any(row["argv"][0] == "kill" for row in _rows(log))
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}


@pytest.mark.asyncio
async def test_realm_handshake_rejects_old_image_before_execute(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: a v1 image is refused at startup and its container removed.
    backend, log, state = fake_realm
    backend._cli_env["FAKE_DOCKER_PROTOCOL_VERSION"] = "1"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ConfigurationError, match="runner:2.*protocol 1.*Rebuild"):
        await backend.run_agent(_spec(), lease)
    assert not any(
        row["argv"][:2] == ["exec", "-i"] and "--health" not in row["argv"] for row in _rows(log)
    )
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}


@pytest.mark.asyncio
async def test_realm_handshake_names_bridge_less_image_and_rebuild(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: a pre-bridge image fails with its image name and rebuild remedy.
    backend, log, state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-no-bridge"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ConfigurationError, match="runner:2.*bridge.*Rebuild"):
        await backend.run_agent(_spec(), lease)
    assert not any("--interrupt" in row["argv"] for row in _rows(log))
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}


@pytest.mark.asyncio
async def test_realm_handshake_keeps_daemon_failure_distinct(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: a failed Docker daemon connection is not diagnosed as an old image.
    backend, _log, state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-daemon-error"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ConfigurationError, match="Docker daemon") as failure:
        await backend.run_agent(_spec(), lease)
    assert "Rebuild" not in str(failure.value)
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}


@pytest.mark.asyncio
async def test_realm_interrupt_capability_requires_health_feature(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: a feature-less v2 runner never claims graceful interrupt support.
    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_FEATURES"] = ""
    assert backend.capabilities().interrupt is False
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    signal = asyncio.Event()
    for _ in range(2):
        assert (await backend.run_agent(_spec(), lease, interrupt_signal=signal)).content == {
            "answer": "agent"
        }
    assert backend.capabilities().interrupt is False
    assert sum("does not advertise interrupt" in row.message for row in caplog.records) == 1
    await backend.finalize_run(lease, "succeeded")


@pytest.mark.asyncio
async def test_realm_without_interrupt_feature_aborts_read_without_watcher(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Requirement: feature-less runners locally abort an interrupt without an unsupported exec.
    backend, log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_FEATURES"] = ""
    connected = asyncio.Event()

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        await reader.read(1)
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    task: asyncio.Task[AgentResult] | None = None
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        signal = asyncio.Event()
        task = asyncio.create_task(backend.run_agent(_spec(), lease, interrupt_signal=signal))
        await asyncio.wait_for(connected.wait(), 20)
        assert not task.done()
        signal.set()
        result = await asyncio.wait_for(task, 20)
        assert result.partial is True and result.content == {}
        assert backend.capabilities().interrupt is False
        assert not any("--interrupt" in row["argv"] for row in _rows(log))
        assert sum("does not advertise interrupt" in row.message for row in caplog.records) == 1
        await backend.finalize_run(lease, "succeeded")
    finally:
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_agent_error_frame_scrubs_credentials(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: no wire credential value may surface in host diagnostics.
    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-error"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ProviderError) as failure:
        await backend.run_agent(_spec(), lease)
    assert "secret-overlay" not in str(failure.value)
    assert "[REDACTED]" in str(failure.value)
    await backend.finalize_run(lease, "failed")


@pytest.mark.asyncio
async def test_old_bridge_422_includes_runner_image_rebuild_guidance(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: an old in-image bridge's generic 422 gets actionable host-side guidance.
    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-old-422"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))

    with pytest.raises(ProviderError, match="runner HTTP 422.*Rebuild the runner image"):
        await backend.run_agent(_spec(), lease)

    await backend.finalize_run(lease, "failed")


@pytest.mark.asyncio
async def test_malformed_ndjson_is_rejected(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: an unparseable runner frame fails before a fabricated result can escape.
    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-malformed"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ConfigurationError, match="malformed NDJSON"):
        await backend.run_agent(_spec(), lease)
    await backend.finalize_run(lease, "failed")


@pytest.mark.asyncio
async def test_truncated_runner_stream_is_not_a_result(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: an event stream without one terminal frame cannot report success.
    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-truncated"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ConfigurationError, match="without a terminal frame"):
        await backend.run_agent(_spec(), lease)
    await backend.finalize_run(lease, "failed")


@pytest.mark.asyncio
async def test_runner_identity_includes_security_and_resource_options(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: distinct container options get distinct lease runners, each fully configured.
    backend, log, state = fake_realm
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
    hardened = replace(
        _spec(),
        execution=ResolvedExecutionSpec(
            image="runner:2",
            network="none",
            user="1000",
            init=True,
            read_only=True,
            cap_drop_all=True,
            no_new_privileges=True,
            tmpfs="128m",
            cpu=1.5,
            memory="512m",
            pids=100,
        ),
    )
    assert (await backend.run_agent(hardened, lease)).content == {"answer": "agent"}
    runners = [
        row["argv"]
        for row in _rows(log)
        if row["argv"][0] == "create" and "io.conductor.resource=runner" in row["argv"]
    ]
    assert len(runners) == 2
    argv = runners[1]
    for flag in ("--init", "--read-only", "--cap-drop=ALL", "--security-opt=no-new-privileges"):
        assert flag in argv
    for flag, value in (
        ("--network", "none"),
        ("--user", "1000"),
        ("--tmpfs", "/tmp:size=128m"),
        ("--cpus", "1.5"),
        ("--memory", "512m"),
        ("--pids-limit", "100"),
    ):
        assert argv[argv.index(flag) + 1] == value
    await backend.finalize_run(lease, "succeeded")
    assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}


@pytest.mark.asyncio
async def test_concurrent_agent_calls_use_exclusive_runners(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: overlapping calls own separate runners and neither blocks the other.
    backend, log, _state = fake_realm
    original = backend._run_docker
    state_lock = asyncio.Lock()

    async def serialized_docker(argv, **kwargs):
        # The file-backed fake must serialize writes as a real daemon does.
        async with state_lock:
            return await original(argv, **kwargs)

    monkeypatch.setattr(backend, "_run_docker", serialized_docker)
    both_events = asyncio.Event()
    released = asyncio.Event()
    received: list[str] = []

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await released.wait()
        writer.write(b"1")
        await writer.drain()
        writer.close()

    def on_event(kind: str, _data: Mapping[str, Any]) -> None:
        received.append(kind)
        if len(received) == 2:
            both_events.set()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    tasks: list[asyncio.Task[AgentResult]] = []
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        tasks = [
            asyncio.create_task(
                backend.run_agent(
                    replace(_spec(), execution_id=f"exec-{index}"), lease, on_event=on_event
                )
            )
            for index in (1, 2)
        ]
        await asyncio.wait_for(both_events.wait(), 20)
        assert all(not task.done() for task in tasks)
        released.set()
        assert [result.content for result in await asyncio.gather(*tasks)] == [
            {"answer": "agent"},
            {"answer": "agent"},
        ]
        assert (
            len(
                [
                    row
                    for row in _rows(log)
                    if row["argv"][0] == "create" and "io.conductor.resource=runner" in row["argv"]
                ]
            )
            == 2
        )
        await backend.finalize_run(lease, "succeeded")
    finally:
        released.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_cancelling_one_call_preserves_concurrent_call_and_its_runner(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: cancellation retires its runner, not the concurrently active sibling's.
    backend, log, state = fake_realm
    original = backend._run_docker
    state_lock = asyncio.Lock()

    async def serialized_docker(argv, **kwargs):
        # The file-backed fake must serialize writes as a real daemon does.
        async with state_lock:
            return await original(argv, **kwargs)

    monkeypatch.setattr(backend, "_run_docker", serialized_docker)
    received: set[str] = set()
    both_streaming = asyncio.Event()
    release = asyncio.Event()

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await release.wait()
        writer.write(b"1")
        await writer.drain()
        writer.close()

    def event_for(execution_id: str):
        def record(_kind: str, _data: Mapping[str, Any]) -> None:
            received.add(execution_id)
            if len(received) == 2:
                both_streaming.set()

        return record

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    tasks: list[asyncio.Task[AgentResult]] = []
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        tasks = [
            asyncio.create_task(
                backend.run_agent(
                    replace(_spec(), execution_id=execution_id),
                    lease,
                    on_event=event_for(execution_id),
                )
            )
            for execution_id in ("exec-1", "exec-2")
        ]
        await asyncio.wait_for(both_streaming.wait(), 20)
        assert len(json.loads(state.read_text(encoding="utf-8"))["containers"]) == 2
        tasks[0].cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(tasks[0], 20)
        assert not tasks[1].done()
        assert len(json.loads(state.read_text(encoding="utf-8"))["containers"]) == 1
        release.set()
        assert (await asyncio.wait_for(tasks[1], 20)).content == {"answer": "agent"}
        assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
        assert (
            sum(
                row["argv"][0] == "create" and "io.conductor.resource=runner" in row["argv"]
                for row in _rows(log)
            )
            == 2
        )
        await backend.finalize_run(lease, "cancelled")
    finally:
        release.set()
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("finalize_first", [False, True])
async def test_cancellation_and_lease_finalization_share_runner_retirement(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    finalize_first: bool,
) -> None:
    # Requirement: overlapping owners remove the runner once and finish lease cleanup.
    backend, log, state = fake_realm
    backend._cli_env["FAKE_DOCKER_FEATURES"] = "interrupt,validator_continuation"
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "validator-competing"
    lease = await backend.prepare_run(RunSpec(run_id="validator-race", bundle=_bundle(tmp_path)))
    grading = asyncio.Event()
    release_grader = asyncio.Event()
    retiring = asyncio.Event()
    release_cleanup = asyncio.Event()
    other_owner_joined = asyncio.Event()
    finalizing = asyncio.Event()
    cleanup_container = backend._cleanup_container
    retire = backend._retire_runner
    requests = 0

    async def hold_cleanup(lease, name, *, kill):
        if kill:
            retiring.set()
            await release_cleanup.wait()
        return await cleanup_container(lease, name, kill=kill)

    def observe_retirement(*args):
        nonlocal requests
        requests += 1
        if requests == 2:
            other_owner_joined.set()
        return retire(*args)

    monkeypatch.setattr(backend, "_cleanup_container", hold_cleanup)
    monkeypatch.setattr(backend, "_retire_runner", observe_retirement)

    async def hold_grader(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        grading.set()
        try:
            await release_grader.wait()
        finally:
            writer.close()
            await writer.wait_closed()

    async def finalize() -> None:
        finalizing.set()
        await backend.finalize_run(lease, "cancelled")

    server = await asyncio.start_server(hold_grader, "127.0.0.1", 0)
    try:
        async with asyncio.TaskGroup() as tasks, backend.agent_validation_cycle() as cycle:
            primary = replace(_spec(), name="writer")
            await cycle.run_agent(primary, lease)
            backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
            grader = tasks.create_task(
                cycle.run_agent(
                    replace(
                        primary,
                        name="writer (validator)",
                        execution_id="grade",
                        output_schema={"passed": {"type": "boolean"}},
                    ),
                    lease,
                )
            )
            try:
                await asyncio.wait_for(grading.wait(), 20)
                if finalize_first:
                    finalization = tasks.create_task(finalize())
                    await asyncio.wait_for(retiring.wait(), 20)
                    grader.cancel()
                    await asyncio.wait_for(other_owner_joined.wait(), 20)
                else:
                    grader.cancel()
                    await asyncio.wait_for(retiring.wait(), 20)
                    finalization = tasks.create_task(finalize())
                    await asyncio.wait_for(finalizing.wait(), 20)
                release_cleanup.set()
                with pytest.raises(asyncio.CancelledError):
                    await grader
                await asyncio.wait_for(finalization, 20)
            finally:
                release_cleanup.set()
                release_grader.set()
        assert len([row for row in _rows(log) if row["argv"][0] == "kill"]) == 1
        assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_realm_cancel_preserves_streaming_and_retires_its_runner(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: cancellation reaps the bridge and its exclusive runner before returning.
    backend, log, state = fake_realm
    received = asyncio.Event()
    released = asyncio.Event()

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await released.wait()
        writer.write(b"1")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        events: list[str] = []

        def on_event(kind: str, _data: Mapping[str, Any]) -> None:
            events.append(kind)
            received.set()

        task = asyncio.create_task(backend.run_agent(_spec(), lease, on_event=on_event))
        await asyncio.wait_for(received.wait(), 20)
        assert not task.done() and events == ["agent_message"]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}
        released.set()
        assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
        assert (
            len(
                [
                    row
                    for row in _rows(log)
                    if row["argv"][0] == "create" and "io.conductor.resource=runner" in row["argv"]
                ]
            )
            == 2
        )
        await backend.finalize_run(lease, "cancelled")
    finally:
        released.set()
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_cancellation_while_runner_starts_retires_only_its_reservation(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: cancellation during startup waits for that runner's cleanup, then propagates.
    backend, log, state = fake_realm
    entered = asyncio.Event()
    release = asyncio.Event()
    original = backend._bridge_health

    async def gated_health(name: str, image: str):
        entered.set()
        await release.wait()
        return await original(name, image)

    monkeypatch.setattr(backend, "_bridge_health", gated_health)
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    task = asyncio.create_task(backend.run_agent(_spec(), lease))
    try:
        await asyncio.wait_for(entered.wait(), 20)
        task.cancel()
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 20)
        assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}
        assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
        assert (
            sum(
                row["argv"][0] == "create" and "io.conductor.resource=runner" in row["argv"]
                for row in _rows(log)
            )
            == 2
        )
        await backend.finalize_run(lease, "cancelled")
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_interrupt_bridge_error_fails_active_invocation(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: a failed targeted interrupt cannot leave the invocation waiting indefinitely.
    backend, _log, _state = fake_realm
    streamed = asyncio.Event()
    release = asyncio.Event()
    attempted = asyncio.Event()
    original = backend._run_docker

    async def run_docker(argv, **kwargs):
        if "--interrupt" in argv:
            attempted.set()
            return 1, "", "runner interrupt HTTP 404"
        return await original(argv, **kwargs)

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await release.wait()
        writer.write(b"1")
        await writer.drain()
        writer.close()

    monkeypatch.setattr(backend, "_run_docker", run_docker)
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    task: asyncio.Task[AgentResult] | None = None
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        signal = asyncio.Event()
        task = asyncio.create_task(
            backend.run_agent(
                _spec(),
                lease,
                interrupt_signal=signal,
                on_event=lambda _kind, _data: streamed.set(),
            )
        )
        await asyncio.wait_for(streamed.wait(), 20)
        signal.set()
        await asyncio.wait_for(attempted.wait(), 20)
        with pytest.raises(ConfigurationError, match="interrupt.*404"):
            await asyncio.wait_for(task, 5)
        await backend.finalize_run(lease, "failed")
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("release_result", [True, False])
async def test_acknowledged_interrupt_requires_partial_terminal(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    release_result: bool,
) -> None:
    # Requirement: HTTP 200 alone is insufficient; a missing or full result fails and retires.
    backend, _log, state = fake_realm
    streamed = asyncio.Event()
    connected = asyncio.Event()
    release = asyncio.Event()
    acknowledged = asyncio.Event()
    original = backend._run_docker

    async def run_docker(argv, **kwargs):
        if "--interrupt" in argv:
            acknowledged.set()
            return 0, "", ""
        return await original(argv, **kwargs)

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        await release.wait()
        writer.write(b"1")
        await writer.drain()
        writer.close()

    monkeypatch.setattr(backend, "_run_docker", run_docker)
    if not release_result:
        monkeypatch.setattr(docker_agent, "_INTERRUPT_TIMEOUT_SECONDS", 0)
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    task: asyncio.Task[AgentResult] | None = None
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        signal = asyncio.Event()
        task = asyncio.create_task(
            backend.run_agent(
                _spec(),
                lease,
                interrupt_signal=signal,
                on_event=lambda _kind, _data: streamed.set(),
            )
        )
        await asyncio.wait_for(streamed.wait(), 20)
        await asyncio.wait_for(connected.wait(), 20)
        signal.set()
        await asyncio.wait_for(acknowledged.wait(), 20)
        if release_result:
            release.set()
        with pytest.raises(ConfigurationError, match="acknowledged without a partial result"):
            await asyncio.wait_for(task, 20)
        assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}
        await backend.finalize_run(lease, "failed")
    finally:
        release.set()
        if task is not None and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_cancellation_during_post_eof_reap_propagates(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: cancellation after stdout EOF does not wait for an unresponsive wait().
    backend, _log, state = fake_realm
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    entered = asyncio.Event()
    release = asyncio.Event()
    wait_cancelled = asyncio.Event()
    original = docker_agent._reap
    gated_once = True

    async def gated_reap(process: asyncio.subprocess.Process, *, kill: bool) -> bool:
        nonlocal gated_once
        if not kill and gated_once:
            gated_once = False
            process_wait = process.wait
            first_wait = True

            async def wait() -> int:
                nonlocal first_wait
                if not first_wait:
                    return await process_wait()
                first_wait = False
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    wait_cancelled.set()
                    raise
                return await process_wait()

            monkeypatch.setattr(process, "wait", wait)
        return await original(process, kill=kill)

    monkeypatch.setattr(docker_agent, "_reap", gated_reap)
    task = asyncio.create_task(backend.run_agent(_spec(), lease))
    try:
        await asyncio.wait_for(entered.wait(), 20)
        task.cancel()
        done, _pending = await asyncio.wait({task}, timeout=3)
        assert task in done, "cancellation remained blocked on the post-EOF wait"
        with pytest.raises(asyncio.CancelledError):
            await task
        assert wait_cancelled.is_set()
        assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}
        assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
        await backend.finalize_run(lease, "cancelled")
    finally:
        release.set()
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("phase", ["process_exit", "stderr"])
@pytest.mark.parametrize(
    ("interrupt_exit", "message"),
    [
        (1, "delivery failed"),
        (0, "acknowledged without a partial result"),
        (3, "conflicted without completing its terminal drain"),
    ],
)
async def test_interrupt_is_monitored_through_post_eof_waits(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    phase: str,
    interrupt_exit: int,
    message: str,
) -> None:
    # Requirement: delivery failure and its deadline remain observable after stdout EOF.
    backend, _log, state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-truncated"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    entered = asyncio.Event()
    release = asyncio.Event()
    original_docker = backend._run_docker
    original_reap = docker_agent._reap
    original_stderr = docker_agent._stderr_tail

    async def run_docker(argv, **kwargs):
        if "--interrupt" in argv:
            return interrupt_exit, "", "delivery failed" if interrupt_exit == 1 else ""
        return await original_docker(argv, **kwargs)

    async def gated_reap(process: asyncio.subprocess.Process, *, kill: bool) -> bool:
        if not kill:
            entered.set()
            await release.wait()
        return await original_reap(process, kill=kill)

    async def gated_stderr(stream: asyncio.StreamReader) -> bytes:
        tail = await original_stderr(stream)
        entered.set()
        await release.wait()
        return tail

    monkeypatch.setattr(backend, "_run_docker", run_docker)
    if phase == "process_exit":
        monkeypatch.setattr(docker_agent, "_reap", gated_reap)
    else:
        monkeypatch.setattr(docker_agent, "_stderr_tail", gated_stderr)
    if interrupt_exit != 1:
        monkeypatch.setattr(docker_agent, "_INTERRUPT_TIMEOUT_SECONDS", 0)
    signal = asyncio.Event()
    task = asyncio.create_task(backend.run_agent(_spec(), lease, interrupt_signal=signal))
    try:
        await asyncio.wait_for(entered.wait(), 20)
        signal.set()
        with pytest.raises(ConfigurationError, match=message):
            await asyncio.wait_for(task, 5)
        assert json.loads(state.read_text(encoding="utf-8"))["containers"] == {}
        await backend.finalize_run(lease, "failed")
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_interrupt_uses_second_exec_and_returns_partial(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: an interrupt targets the active execution through a second bridge process.
    backend, log, _state = fake_realm
    received = asyncio.Event()
    connected = asyncio.Event()
    interrupted = asyncio.Event()
    waiting: list[asyncio.StreamWriter] = []

    async def handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        if not waiting:
            waiting.append(writer)
            connected.set()
            await interrupted.wait()
            return
        assert await reader.read(1) == b"I"
        interrupted.set()
        for pending in waiting:
            pending.write(b"I")
            await pending.drain()
            pending.close()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        signal = asyncio.Event()
        task = asyncio.create_task(
            backend.run_agent(
                _spec(),
                lease,
                interrupt_signal=signal,
                on_event=lambda _kind, _data: received.set(),
            )
        )
        await asyncio.wait_for(received.wait(), 20)
        await asyncio.wait_for(connected.wait(), 20)
        signal.set()
        await asyncio.wait_for(interrupted.wait(), 20)
        result = await asyncio.wait_for(task, 20)
        assert result.partial is True
        assert any("--interrupt" in row["argv"] and "exec-1" in row["argv"] for row in _rows(log))
        await backend.finalize_run(lease, "succeeded")
    finally:
        for writer in waiting:
            writer.close()
        server.close()
        await server.wait_closed()


async def test_completed_result_does_not_send_a_late_interrupt(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: a signal after terminal receipt cannot discard a completed result.
    backend, log, _state = fake_realm
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    entered = asyncio.Event()
    release = asyncio.Event()
    signal = asyncio.Event()
    original_reap = docker_agent._reap

    async def gated_reap(process: asyncio.subprocess.Process, *, kill: bool) -> bool:
        if not kill:
            entered.set()
            await release.wait()
        return await original_reap(process, kill=kill)

    monkeypatch.setattr(docker_agent, "_reap", gated_reap)
    task = asyncio.create_task(backend.run_agent(_spec(), lease, interrupt_signal=signal))
    try:
        await asyncio.wait_for(entered.wait(), 20)
        signal.set()
        # Run the signal's ready callbacks before releasing the post-terminal wait.
        asyncio.get_running_loop().call_soon(release.set)
        result = await asyncio.wait_for(task, 20)
        assert result.content == {"answer": "agent"}
        assert result.partial is False
        assert not any("--interrupt" in row["argv"] for row in _rows(log))
        await backend.finalize_run(lease, "succeeded")
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.parametrize("partial", [False, True])
async def test_interrupt_conflict_drains_the_racing_terminal_result(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    partial: bool,
) -> None:
    # Requirement: typed HTTP 409 preserves either full or partial racing terminal output.
    backend, _log, _state = fake_realm
    connected = asyncio.Event()
    release = asyncio.Event()
    streamed = asyncio.Event()
    original_docker = backend._run_docker

    async def run_docker(argv, **kwargs):
        if "--interrupt" in argv:
            release.set()
            return 3, "", "diagnostic text is not an outcome discriminator"
        return await original_docker(argv, **kwargs)

    async def handle(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set()
        try:
            await release.wait()
            writer.write(b"I" if partial else b"1")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr(backend, "_run_docker", run_docker)
    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    task: asyncio.Task[AgentResult] | None = None
    try:
        backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
        lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
        signal = asyncio.Event()
        task = asyncio.create_task(
            backend.run_agent(
                _spec(),
                lease,
                interrupt_signal=signal,
                on_event=lambda _kind, _data: streamed.set(),
            )
        )
        await asyncio.wait_for(streamed.wait(), 20)
        await asyncio.wait_for(connected.wait(), 20)
        signal.set()
        result = await asyncio.wait_for(task, 20)
        assert result.content == {"answer": "agent"}
        assert result.partial is partial
        await backend.finalize_run(lease, "succeeded")
    finally:
        release.set()
        if task is not None:
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        server.close()
        await server.wait_closed()


def test_staged_paths_match_bundle_topology(tmp_path: Path) -> None:
    # Requirement: skills match staged topology while cwd candidates only require declared roots.
    bundle = _bundle(tmp_path)
    skill = tmp_path / "skills" / "review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("skill", encoding="utf-8")
    plugin = tmp_path / "plug" / "skills" / "lint"
    plugin.mkdir(parents=True)
    (plugin / "SKILL.md").write_text("plugin skill", encoding="utf-8")
    (plugin.parent.parent / ".github/plugin").mkdir(parents=True)
    (plugin.parent.parent / ".github/plugin/plugin.json").write_text("{}", encoding="utf-8")
    bundle = replace(
        bundle,
        agent_paths=(
            (str(skill), "skills/review"),
            (str(plugin.parent.parent), "plugins/plug"),
            (str(plugin), "plugins/plug/skills/lint"),
        ),
    )
    entries = []
    for path, logical in (
        (skill / "SKILL.md", "tree/skills/review/SKILL.md"),
        (plugin / "SKILL.md", "tree/plugins/plug/skills/lint/SKILL.md"),
        (
            plugin.parent.parent / ".github/plugin/plugin.json",
            "tree/plugins/plug/.github/plugin/plugin.json",
        ),
    ):
        entries.append(
            {
                "logical_path": logical,
                "digest": "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest(),
            }
        )
    (Path(bundle.store_path) / "bundle.json").write_text(
        json.dumps(
            {
                "entries": entries,
                "skills_topology": {
                    "review": "tree/skills/review/SKILL.md",
                    "lint": "tree/plugins/plug/skills/lint/SKILL.md",
                },
                "plugins_topology": {"plug": "tree/plugins/plug/.github/plugin/plugin.json"},
            }
        ),
        encoding="utf-8",
    )
    spec = _spec()
    mapped = map_agent_paths(
        replace(
            spec,
            skill_directories=(str(skill), str(plugin)),
            working_dir=str(tmp_path),
            mcp_servers={"server": {"command": "npx", "args": ["mcp-server"]}},
        ),
        bundle,
    )
    assert mapped.spec.skill_directories == (
        "/workspace/skills/review",
        "/workspace/plugins/plug/skills/lint",
    )
    assert mapped.working_dir_candidates == ("/workspace/main",)
    assert map_agent_paths(
        replace(spec, working_dir="generated/../other"), bundle
    ).working_dir_candidates == ("/workspace/main/other",)
    invalid = [("../outside", "escapes the staged bundle"), ("bad\0path", "NUL")]
    if os.name == "posix":
        invalid.extend(
            (path, "escapes the staged bundle")
            for path in ("/workspace/../shared/job", "/workspace//../shared/job")
        )
        declared = replace(bundle, source_roots=(("/workspace", "host"), ("/shared", "shared")))
        assert map_agent_paths(
            replace(spec, working_dir="/workspace//generated"), declared
        ).working_dir_candidates == ("/workspace/generated",)
        assert map_agent_paths(
            replace(spec, working_dir="/shared/job"), declared
        ).working_dir_candidates == ("/workspace/shared/job",)
        invalid.append(("/shared/job", "outside the staged Docker bundle"))
    for path, diagnostic in invalid:
        with pytest.raises(ConfigurationError, match=diagnostic):
            map_agent_paths(replace(spec, working_dir=path), bundle)
    assert mapped.spec.mcp_servers == {"server": {"command": "npx", "args": ["mcp-server"]}}
    extra = tmp_path / "external"
    overlap = (str(extra), "roots/00")
    extra_bundle = replace(bundle, source_roots=(*bundle.source_roots, overlap, overlap))
    assert map_agent_paths(
        replace(spec, working_dir=str(extra / "job")), extra_bundle
    ).working_dir_candidates == ("/workspace/roots/00/job", "/workspace/main/external/job")
    assert map_agent_paths(
        replace(spec, working_dir=str(extra / "../sibling")), extra_bundle
    ).working_dir_candidates == ("/workspace/main/sibling",)
    with pytest.raises(ConfigurationError, match="staged bundle topology"):
        map_agent_paths(replace(spec, skill_directories=(str(tmp_path / "other"),)), bundle)
    clone = tmp_path / "other" / "review"
    clone.mkdir(parents=True)
    (clone / "SKILL.md").write_text("skill", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="staged bundle topology"):
        map_agent_paths(replace(spec, skill_directories=(str(clone),)), bundle)
    with pytest.raises(ConfigurationError, match="outside the staged Docker bundle"):
        map_agent_paths(replace(spec, working_dir=str(tmp_path.parent / "unbundled")), bundle)
    (skill / "SKILL.md").write_text("modified after collection", encoding="utf-8")
    with pytest.raises(ConfigurationError, match="staged bundle topology"):
        map_agent_paths(replace(spec, skill_directories=(str(skill),)), bundle)


def test_collector_exposes_only_authored_agent_directory_paths(tmp_path: Path) -> None:
    # Requirement: runtime path mapping uses collector provenance, not digest-only guesses.
    skill = tmp_path / "skills/review"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: review\ndescription: Review code\n---\nInstructions", encoding="utf-8"
    )
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "workflow:\n  name: demo\n  entry_point: agent\n"
        "  runtime:\n    skills: [./skills/review]\n"
        "agents:\n  - name: agent\n    prompt: work\n"
        "    routes:\n      - to: $end\n",
        encoding="utf-8",
    )
    collected = collect_bundle(
        workflow, environment=None, allow_network=False, on_warning=lambda _message: None
    )
    assert (str(skill), "skills/review") in collected.agent_paths


def _execute_bodies(log: Path) -> list[dict[str, Any]]:
    return [
        json.loads(row["stdin"])
        for row in _rows(log)
        if row["argv"][:2] == ["exec", "-i"]
        and row["argv"][3:5] == ["python", "-m"]
        and "--health" not in row["argv"]
        and "--interrupt" not in row["argv"]
        and row["stdin"]
    ]


@pytest.mark.parametrize(
    ("authored", "expected", "event_cwd", "oci"),
    [
        (None, "/workspace/main", None, False),
        (".", "/workspace/main", ".", False),
        ("{{ workflow.dir }}", "/workspace/main", None, False),
        ("/workspace/generated", "/workspace/generated", "/workspace/***redacted***", False),
        ("~/generated", None, "~/***redacted***", False),
        ("/workspace", None, "/workspace", False),
        ("/workspace/generated/..", None, "/workspace/***redacted***/..", False),
        ("/workspace", "/workspace", "/workspace", True),
        ("data /.", "/workspace/main/data ", "data /.", True),
    ],
)
async def test_engine_docker_primary_and_grader_share_cwd_provenance(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authored: str | None,
    expected: str | None,
    event_cwd: str | None,
    oci: bool,
) -> None:
    # Requirement: only container candidates reach the probe without a declared host mapping.
    from conductor.bundle.importer import import_bundle, prepare_bundle_push
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
    from conductor.config.environment import (
        DockerProfileOptions,
        EnvironmentDocument,
        ProfileDefinition,
        ResolvedEnvironment,
    )
    from conductor.config.loader import ConfigLoader
    from conductor.engine.execution_resolution import BACKEND_FACTORIES
    from conductor.engine.secrets import SecretValueCache
    from conductor.engine.workflow import WorkflowEngine
    from conductor.events import WorkflowEvent, WorkflowEventEmitter
    from conductor.redaction import RunRedactor

    backend, log, state = fake_realm
    backend._cli_env.update(
        FAKE_DOCKER_CWD_REPLY='{"status":"selected","index":0}',
        FAKE_DOCKER_CWD_RC="0",
        FAKE_DOCKER_FEATURES="interrupt,validator_continuation",
        FAKE_DOCKER_SCENARIO="validator-pass",
    )
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: backend)
    monkeypatch.setenv("COPILOT_GITHUB_TOKEN", "fixed-test-token")
    expanduser = Path.expanduser

    def expand(path: Path) -> Path:
        return Path("/workspace/generated") if path == Path("~/generated") else expanduser(path)

    monkeypatch.setattr(Path, "expanduser", expand)
    workflow = tmp_path / "workflow.yaml"
    workflow.write_text(
        "workflow: {name: docker-cwd, entry_point: writer}\n"
        "agents:\n"
        "  - name: writer\n"
        "    prompt: '{{ workflow.file }}'\n"
        "    validator: {criteria: accurate, max_retries: 0}\n"
        "    routes: [{to: '$end'}]\n"
        + (f"    working_dir: {json.dumps(authored)}\n" if authored is not None else ""),
        encoding="utf-8",
    )
    environment = ResolvedEnvironment(
        document=EnvironmentDocument(
            default="docker",
            profiles={
                "docker": ProfileDefinition(
                    backend="docker",
                    docker=DockerProfileOptions(image="script:test", runner_image="runner:test"),
                )
            },
        ),
        name="test",
        source="path",
        path=None,
        digest="sha256:test",
    )
    emitter = WorkflowEventEmitter()
    events: list[WorkflowEvent] = []
    emitter.subscribe(events.append)
    redactor = RunRedactor()
    redactor.register(["generated"])
    files = None
    if oci:
        collected = collect_bundle(
            workflow,
            environment=environment,
            allow_network=False,
            on_warning=lambda _: None,
            oci=True,
        )
        with prepare_bundle_push(collected) as (config, _, layer):
            store = import_bundle(layer, config)
        pin = "oci://registry.example/repo@sha256:" + "f" * 64
        files = OciWorkflowFiles(
            OciWorkflowSource(
                OciWorkflowIdentity(pin, pin, config.bundle_digest, config.entrypoint),
                store,
                config.bindings,
            )
        )
        workflow = files.entrypoint
    engine = WorkflowEngine(
        ConfigLoader(oci_files=files).load(workflow),
        workflow_path=workflow,
        execution_environment=environment,
        event_emitter=emitter,
        secret_cache=SecretValueCache(environment, redactor),
        oci_files=files,
    )
    if expected is None:
        with pytest.raises(ConfigurationError, match="outside the staged Docker bundle"):
            await engine.run({})
    else:
        assert await engine.run({}) == {}

    probes = [
        json.loads(row["stdin"].split("\n", 1)[1])
        for row in (_rows(log) if log.exists() else [])
        if row["argv"][3:5] == ["python", "-I"]
    ]
    requests = _execute_bodies(log) if log.exists() else []
    (started,) = [event for event in events if event.type == "agent_started"]
    assert started.data["working_dir"] == event_cwd
    if expected is None:
        assert probes == requests == []
    else:
        assert probes == [[expected], [expected]]
        assert [request["agent"]["working_dir"] for request in requests] == [expected, expected]
        assert requests[0]["rendered_prompt"] == "/workspace/main/workflow.yaml"
        assert "passed" in requests[1]["agent"]["output"]
    if state.exists():
        resources = json.loads(state.read_text(encoding="utf-8"))
        assert resources["containers"] == resources["volumes"] == {}


@pytest.mark.parametrize(
    ("reply", "exit_code", "diagnostic"),
    [
        pytest.param(
            {"status": "no_candidate"},
            0,
            "not found in the live Docker workspace",
            id="no_candidate",
        ),
        pytest.param(
            {"status": "filesystem_error", "index": 1, "errno": 13, "errno_name": "EACCES"},
            0,
            r"filesystem error.*EACCES.*13.*'/workspace/main/child'[\s\S]*ancestors",
            id="filesystem_error",
        ),
        pytest.param(
            {"status": "filesystem_error", "index": 0, "errno": 40, "errno_name": "ELOOP"},
            0,
            r"filesystem error.*ELOOP.*40",
            id="linux_symlink_loop",
        ),
        pytest.param(
            {"status": "filesystem_error", "index": 0, "errno": 36, "errno_name": "ENAMETOOLONG"},
            0,
            r"filesystem error.*ENAMETOOLONG.*36",
            id="linux_name_too_long",
        ),
        pytest.param(
            {"status": "filesystem_error", "index": 0, "errno": 1234, "errno_name": None},
            0,
            r"filesystem error: errno 1234 at",
            id="unnamed_errno",
        ),
        pytest.param(
            {"status": "filesystem_error", "index": 0, "errno": None, "errno_name": None},
            0,
            r"filesystem error: unknown errno at",
            id="missing_errno",
        ),
        pytest.param(
            {"status": "selected", "index": 0},
            1,
            "Docker working_dir probe failed",
            id="transport_failure",
        ),
    ],
)
async def test_working_dir_preflight_refuses_without_dispatch(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reply: dict[str, str | int | None],
    exit_code: int,
    diagnostic: str,
) -> None:
    # Requirement: a staged cwd does not bypass live validation or allow dispatch on failure.
    # Simulate a host whose errno assignments differ from those in the Linux probe.
    monkeypatch.setitem(errno.errorcode, 40, "EMSGSIZE")
    monkeypatch.setitem(errno.errorcode, 36, "EINPROGRESS")
    backend, log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_CWD_REPLY"] = json.dumps(reply)
    backend._cli_env["FAKE_DOCKER_CWD_RC"] = str(exit_code)
    child = tmp_path / "child"
    bundle = _bundle(tmp_path)
    bundle = replace(bundle, source_roots=(*bundle.source_roots, (str(child), "roots/00")))
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=bundle))
    dispatched = asyncio.Event()
    with pytest.raises(ConfigurationError, match=diagnostic):
        await backend.run_agent(
            replace(_spec(), working_dir=str(child)), lease, on_dispatch=dispatched.set
        )
    assert not dispatched.is_set()
    assert _execute_bodies(log) == []
    (probe,) = [row for row in _rows(log) if row["argv"][3:5] == ["python", "-I"]]
    assert probe["argv"][:2] == ["exec", "-i"]
    assert probe["argv"][3:] == [
        "python",
        "-I",
        "-S",
        "-c",
        "import sys;exec(bytes.fromhex(sys.stdin.readline()))",
    ]
    program, candidates = probe["stdin"].split("\n", 1)
    assert bytes.fromhex(program).decode("utf-8").strip()
    assert json.loads(candidates) == ["/workspace/roots/00", "/workspace/main/child"]


@pytest.mark.parametrize(
    "reply",
    [
        pytest.param("{", id="invalid_json"),
        pytest.param('{"status":"selected","index":0,"index":0}', id="duplicate_key"),
        pytest.param('{"status":"selected","index":false}', id="boolean_index"),
        pytest.param('{"status":"selected","index":-1}', id="negative_index"),
        pytest.param('{"status":"selected","index":1}', id="out_of_range_index"),
        pytest.param('{"status":"selected","index":0,"extra":0}', id="unexpected_field"),
        pytest.param(
            '{"status":"filesystem_error","index":0,"errno":13,"errno_name":"EACCES\\n"}',
            id="invalid_errno_name",
        ),
        pytest.param(
            '{"status":"filesystem_error","index":0,"errno":null,"errno_name":"EACCES"}',
            id="errno_name_without_code",
        ),
        pytest.param(
            '{"status":"filesystem_error","index":0,"errno":true,"errno_name":null}',
            id="boolean_errno",
        ),
    ],
)
async def test_malformed_working_dir_probe_response_refuses_without_dispatch(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path, reply: str
) -> None:
    # Requirement: malformed probe output cannot select a directory or start an agent.
    backend, log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_CWD_REPLY"] = reply
    backend._cli_env["FAKE_DOCKER_CWD_RC"] = "0"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    dispatched = asyncio.Event()
    with pytest.raises(
        ConfigurationError, match="Docker working_dir probe returned an invalid response"
    ):
        await backend.run_agent(
            replace(_spec(), working_dir=str(tmp_path)), lease, on_dispatch=dispatched.set
        )
    assert not dispatched.is_set()
    assert _execute_bodies(log) == []


async def test_working_dir_probe_surfaces_launch_failure(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Requirement: the launch diagnosis is visible without a traceback and no agent starts.
    backend, log, _state = fake_realm
    original = asyncio.create_subprocess_exec
    cause = OSError(errno.EMFILE, "Too many open files")

    async def launch(program: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
        if args[0:2] == ("exec", "-i") and args[3:5] == ("python", "-I"):
            raise cause
        return await original(program, *args, **kwargs)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    dispatched = asyncio.Event()
    with pytest.raises(ConfigurationError, match="failed to launch.*Too many open files") as error:
        await backend.run_agent(
            replace(_spec(), working_dir=str(tmp_path)), lease, on_dispatch=dispatched.set
        )
    assert error.value.__cause__ is cause
    assert not dispatched.is_set()
    assert _execute_bodies(log) == []


@pytest.mark.parametrize(
    "features",
    [
        pytest.param("interrupt,trace_context_v1", id="negotiated"),
        pytest.param("interrupt,trace_context_v2", id="pre_trace"),
    ],
)
async def test_trace_context_is_sent_only_after_negotiation(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path, features: str
) -> None:
    # Requirement: only exact v1 advertisement permits a carrier on the bridge wire.
    backend, log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_FEATURES"] = features
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    carrier = {
        "traceparent": "00-0123456789abcdef0123456789abcdef-0123456789abcdef-01",
        "run_id": "run_ABC-1",
    }

    await backend.run_agent(replace(_spec(), trace_context=carrier), lease)
    await backend.run_agent(_spec(), lease)
    await backend.finalize_run(lease, "succeeded")

    traced, control = _execute_bodies(log)
    if "trace_context_v1" in features.split(","):
        assert traced.pop("trace_context") == carrier
    assert traced == control


@pytest.mark.parametrize("host_active", [True, False], ids=["native-host", "disabled-host"])
async def test_pre_trace_runner_warns_once_only_with_active_host(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    record_property: Callable[[str, str], None],
    host_active: bool,
) -> None:
    # Requirement: only a real host carrier for Pydantic on a supported pre-trace peer warns.
    pytest.importorskip("opentelemetry.sdk")
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    from conductor.executor.agent import _capture_trace_context
    from conductor.telemetry import guards, setup

    backend, _, fake_state = fake_realm
    binary = backend._resolved_binary()
    assert binary is not None
    assert Path(binary).parent == tmp_path / "bin"
    assert os.access(binary, os.X_OK)
    backend._cli_env["FAKE_DOCKER_FEATURES"] = "interrupt"
    run_id = "run_ABC-1"
    lease = await backend.prepare_run(RunSpec(run_id=run_id, bundle=_bundle(tmp_path)))
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://127.0.0.1:4318")
    monkeypatch.setenv("OTEL_SDK_DISABLED", str(not host_active).lower())
    monkeypatch.setattr(setup, "_create_otlp_exporter", lambda *_: InMemorySpanExporter())
    provider = setup.init_tracer_provider(run_id=run_id)
    try:
        assert (provider is not None) is host_active
        with (
            provider.get_tracer(__name__).start_as_current_span("host-agent")
            if provider is not None
            else contextlib.nullcontext()
        ):
            carrier = _capture_trace_context()
        assert (carrier is not None) is host_active
        spec = replace(_spec(), model_provider="openai", trace_context=carrier)
        await backend.run_agent(spec, lease)
        await backend.run_agent(spec, lease)
    finally:
        guards.reset_telemetry_context()
        if provider is not None:
            provider.shutdown()
        await backend.finalize_run(lease, "succeeded")

    warning_count = sum(
        "trace_context_v1" in record.message and "fallback" in record.message
        for record in caplog.records
    )
    assert warning_count == int(host_active)
    resources = json.loads(fake_state.read_text(encoding="utf-8"))
    assert resources["containers"] == resources["volumes"] == {}
    record_property("legacy_warning_count", str(warning_count))
    record_property("legacy_fake_docker_cleanup", "containers=0 volumes=0; private executable")


@pytest.mark.asyncio
async def test_routing_preference_reaches_advertising_runner(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: a runner advertising routing support receives the resolved tier.
    backend, log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_FEATURES"] = "interrupt,copilot_model_routing"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))

    await backend.run_agent(replace(_spec(), model="fusion", fusion_tier="max"), lease)
    await backend.run_agent(_spec(), lease)

    tiered, plain = _execute_bodies(log)
    assert plain["agent"]["working_dir"] is None
    assert not any(row["argv"][3:5] == ["python", "-I"] for row in _rows(log))
    assert tiered["agent"]["fusion_tier"] == "max"
    assert "auto_tier" not in tiered["agent"]
    assert "fusion_tier" not in plain["agent"] and "auto_tier" not in plain["agent"]
    await backend.finalize_run(lease, "succeeded")


@pytest.mark.asyncio
async def test_routing_preference_is_refused_by_old_runner_before_dispatch(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: an image without the feature is refused with a rebuild remedy, and
    # requests without tiers still run on it.
    backend, log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_FEATURES"] = "interrupt"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))

    with pytest.raises(ConfigurationError, match="copilot_model_routing.*Rebuild"):
        await backend.run_agent(replace(_spec(), model="auto", auto_tier="efficiency"), lease)
    assert _execute_bodies(log) == []

    assert (await backend.run_agent(_spec(), lease)).content == {"answer": "agent"}
    await backend.finalize_run(lease, "succeeded")


@pytest.mark.asyncio
async def test_classified_error_frame_is_routable_after_clean_drain(
    fake_realm: tuple[DockerRunnerBackend, Path, Path], tmp_path: Path
) -> None:
    # Requirement: a classified terminal error survives only a fully drained, clean bridge.
    from conductor.exceptions import failure_kind_of

    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "realm-classified"
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(ProviderError, match="request timed out") as failure:
        await backend.run_agent(_spec(), lease)
    assert failure_kind_of(failure.value) == "timeout"
    await backend.finalize_run(lease, "failed")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,error",
    [
        ("realm-classified-then-event", ConfigurationError),
        ("realm-classified-bridge-fails", ConfigurationError),
        ("realm-classified-unknown", ProviderError),
        ("realm-classified-retire-fails", ProviderError),
    ],
)
async def test_unconfirmed_classified_error_stays_fatal(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    scenario: str,
    error: type[Exception],
) -> None:
    # Requirement: malformed streams, bridge failures, unknown kinds and a failed
    # runner retirement never expose a routable failure.
    from conductor.exceptions import failure_kind_of

    backend, _log, _state = fake_realm
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = scenario
    lease = await backend.prepare_run(RunSpec(run_id="run_ABC-1", bundle=_bundle(tmp_path)))
    with pytest.raises(error) as failure:
        await backend.run_agent(_spec(), lease)
    assert failure_kind_of(failure.value) is None
    if scenario == "realm-classified-unknown":
        assert "request timed out" in str(failure.value)
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = ""
    with contextlib.suppress(Exception):
        await backend.finalize_run(lease, "failed")


def _bridge_process(monkeypatch: pytest.MonkeyPatch, frames: list[dict[str, Any]]) -> MagicMock:
    stdout = asyncio.StreamReader()
    stdout.feed_data(b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
    stdout.feed_eof()
    stderr = asyncio.StreamReader()
    stderr.feed_eof()
    process = MagicMock(
        stdout=stdout,
        stderr=stderr,
        returncode=0,
        wait=AsyncMock(return_value=0),
    )
    process.stdin.drain = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", AsyncMock(return_value=process))
    return process


@pytest.mark.parametrize(
    ("reason", "diagnostic"), [("configuration", "endpoint or protocol"), ("exporter", "exporter")]
)
async def test_runner_telemetry_warning_is_safe_on_host(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, reason: str, diagnostic: str
) -> None:
    # Requirement: even without an event sink the host warns without trusting runner messages.
    _bridge_process(
        monkeypatch,
        [
            {"type": "runner_telemetry_warning", "data": {"reason": reason, "message": "private"}},
            {"type": "result", "data": {"content": {"answer": "done"}}},
        ],
    )
    result = await docker_agent.stream_agent(
        "docker", {}, "c", _spec(), None, None, False, AsyncMock()
    )
    assert result.content == {"answer": "done"}
    assert diagnostic in caplog.text and "docker.env" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "trailing_frame",
    [
        pytest.param({"type": "bridge_ready", "data": {}}, id="bridge-ready"),
        pytest.param(
            {"type": "error", "data": {"message": "slow", "failure_kind": "timeout"}},
            id="duplicate-error",
        ),
        pytest.param({"type": "result", "data": {"content": {}}}, id="result"),
        pytest.param({"type": "message", "data": {"content": "late"}}, id="ordinary-event"),
    ],
)
async def test_frame_after_classified_error_is_not_routable(
    monkeypatch: pytest.MonkeyPatch, trailing_frame: dict[str, Any]
) -> None:
    from conductor.exceptions import failure_kind_of

    frames = [
        {"type": "error", "data": {"message": "slow", "failure_kind": "timeout"}},
        trailing_frame,
    ]
    process = _bridge_process(monkeypatch, frames)
    on_event = MagicMock()
    send_interrupt = AsyncMock()

    with pytest.raises(ConfigurationError, match="frame after its terminal error") as failure:
        await docker_agent.stream_agent(
            "docker", {}, "c", _spec(), on_event, None, False, send_interrupt
        )

    assert failure_kind_of(failure.value) is None
    on_event.assert_not_called()
    process.wait.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancellation_outranks_a_classified_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: cancelling the drain of a classified error frame propagates
    # cancellation, never the routable error.
    class _Stream:
        def __init__(self, lines: list[bytes]) -> None:
            self._lines = lines

        async def readline(self) -> bytes:
            if self._lines:
                return self._lines.pop(0)
            await asyncio.Event().wait()  # never reaches EOF
            return b""

        async def read(self, _n: int) -> bytes:
            return b""

    class _Stdin:
        def write(self, _data: bytes) -> None:
            return None

        async def drain(self) -> None:
            return None

        def close(self) -> None:
            return None

    class _Process:
        pid = 1
        returncode: int | None = None

        def __init__(self) -> None:
            frame = {"type": "error", "data": {"message": "slow", "failure_kind": "timeout"}}
            self.stdin = _Stdin()
            self.stdout = _Stream([json.dumps(frame).encode() + b"\n"])
            self.stderr = _Stream([])

        def kill(self) -> None:
            self.returncode = -9

        async def wait(self) -> int:
            return self.returncode or 0

    async def launch(*_args: Any, **_kwargs: Any) -> _Process:
        return _Process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)

    async def no_interrupt(_execution_id: str) -> docker_agent.InterruptOutcome:
        return "accepted"

    task = asyncio.create_task(
        docker_agent.stream_agent("docker", {}, "c", _spec(), None, None, False, no_interrupt)
    )
    for _ in range(20):
        await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
