"""Direct target ownership against the existing executable fake Docker CLI."""

from __future__ import annotations

import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.types import (
    McpServerSpec,
    RunSpec,
)

type FakeRealm = tuple[DockerRunnerBackend, Path, Path]


@pytest.mark.parametrize(
    ("authored_cwd", "cwd_suffix", "oci"),
    [
        (None, "", False),
        ("data /.", "/data ", False),
        ("data/.", "/data", True),
        ("data /.", "/data ", True),
    ],
)
async def test_engine_mcp_pools_and_launches_at_non_main_bundle_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authored_cwd: str | None,
    cwd_suffix: str,
    oci: bool,
) -> None:
    # Requirement: the pool and launch share the same cwd, including significant whitespace.
    from conductor.bundle.collector import collect_bundle
    from conductor.bundle.importer import import_bundle, prepare_bundle_push
    from conductor.bundle.oci_source import OciWorkflowFiles, OciWorkflowIdentity, OciWorkflowSource
    from conductor.config.environment import EnvironmentDocument, ResolvedEnvironment
    from conductor.config.loader import ConfigLoader
    from conductor.engine.execution_resolution import BACKEND_FACTORIES
    from conductor.engine.workflow import WorkflowEngine
    from conductor.events import WorkflowEvent, WorkflowEventEmitter
    from tests.test_mcp.fixtures.docker_realm import create_realm
    from tests.test_mcp.fixtures.docker_stdio import LaunchReceipt, PeerReceipt

    realm = create_realm(tmp_path, monkeypatch)
    home = tmp_path / "home"
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    monkeypatch.setitem(BACKEND_FACTORIES, "docker", lambda: realm.backend)
    path = (
        tmp_path / "producer/workflow.yaml"
        if oci
        else home / "cache/registries/test/aaaaaaaaaaaa/workflow.yaml"
    )
    path.parent.mkdir(parents=True)
    script = "  - {name: script, type: script, command: echo, routes: [{to: first}]}\n"
    path.write_text(
        "workflow:\n"
        "  name: docker-mcp-cwd\n"
        f"  entry_point: {'script' if oci else 'first'}\n"
        "  runtime:\n"
        + (f"    working_dir: {json.dumps(authored_cwd)}\n" if authored_cwd is not None else "")
        + "    mcp_servers: {srv: {command: peer, args: ['--stdio']}}\n"
        "agents:\n"
        + (script if oci else "")
        + "  - {name: first, type: mcp, server: srv, tool: receive, routes: [{to: again}]}\n"
        "  - {name: again, type: mcp, server: srv, tool: receive, routes: [{to: '$end'}]}\n",
        encoding="utf-8",
    )
    environment = ResolvedEnvironment(
        document=EnvironmentDocument.model_validate(
            {
                "default": "docker",
                "profiles": {"docker": {"backend": "docker", "docker": {"image": "peer:image"}}},
            }
        ),
        name="test",
        source="path",
        path=None,
        digest="sha256:test",
    )
    files = None
    if oci:
        collected = collect_bundle(
            path,
            environment=environment,
            allow_network=False,
            on_warning=lambda _: None,
            oci=True,
        )
        with prepare_bundle_push(collected) as (bundle_config, _, layer):
            store = import_bundle(layer, bundle_config)
        pin = "oci://registry.example/repo@sha256:" + "f" * 64
        files = OciWorkflowFiles(
            OciWorkflowSource(
                OciWorkflowIdentity(
                    pin, pin, bundle_config.bundle_digest, bundle_config.entrypoint
                ),
                store,
                bundle_config.bindings,
            )
        )
        path = files.entrypoint
    config = ConfigLoader(oci_files=files).load(path)
    emitter = WorkflowEventEmitter()
    engine = WorkflowEngine(
        config,
        workflow_path=path,
        execution_environment=environment,
        event_emitter=emitter,
        oci_files=files,
    )
    observed_keys: list[str] = []

    def observe(event: WorkflowEvent) -> None:
        if event.type == "mcp_completed":
            (key,) = engine._mcp_step_managers
            observed_keys.append(key[-1])

    emitter.subscribe(observe)
    assert await engine.run({}) == {}
    log = (tmp_path / "docker.jsonl").read_text(encoding="utf-8")
    rows = [json.loads(line)["argv"] for line in log.splitlines()]
    creates = {
        row[row.index("--entrypoint") + 1]: row[row.index("-w") + 1]
        for row in rows
        if row[0] == "create" and "--env-file" in row
    }
    # Requirement: imported OCI uses the exact checked cwd for both consumer types.
    expected = f"/workspace/{'main' if oci else 'registry/test/aaaaaaaaaaaa'}{cwd_suffix}"
    assert creates == ({"echo": expected, "peer": expected} if oci else {"peer": expected})
    assert observed_keys == [creates["peer"], creates["peer"]]
    assert sum(row[0] == "create" and "--env-file" in row for row in rows) == len(creates)
    assert not any(row[3:5] == ["python", "-I"] for row in rows)
    (launcher,) = tmp_path.glob("conductor-*.launcher.json")
    receipt = launcher.with_name(launcher.name.replace(".launcher.json", ".json"))
    assert LaunchReceipt.model_validate_json(launcher.read_text()).joined
    proof = PeerReceipt.model_validate_json(receipt.read_text())
    assert proof.called and proof.closed
    state = json.loads((tmp_path / "state.json").read_text())
    assert state["containers"] == state["volumes"] == {}


async def test_open_mcp_builds_shared_workspace_target(
    fake_realm: FakeRealm, mcp_run: RunSpec, mcp_spec: McpServerSpec
) -> None:
    # Requirement: the target carries profile/cwd/volume and private payload, preserving CLI env.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    row = next(
        json.loads(line)
        for line in log.read_text().splitlines()
        if "--env-file" in json.loads(line)["argv"]
    )
    create = row["argv"]
    # Requirement: direct MCP exec names hash the server name, not its executable.
    assert target.identity == "conductor-mcp-test-a1f13b3b-1"
    identifier = json.loads(store.read_text())["containers"][target.identity]["Id"]
    assert target.args == ("start", "--attach", "--interactive", identifier)
    assert target.cwd is None and target.env == backend._cli_env == row["env"]
    assert "TOP_SECRET" not in repr(target) + repr(mcp_spec) + repr(create)
    assert create[0] == "create" and "--interactive" in create and "--rm" not in create
    assert create[create.index("-w") + 1] == "/workspace/main/nested"
    assert create[create.index("-v") + 1] == "conductor-ws-mcp-test:/workspace"
    assert row["env_file_content"] == "ONLY_PAYLOAD=TOP_SECRET\n"
    assert sys.platform == "win32" or row["env_file_mode"] == 0o600
    env_file = Path(create[create.index("--env-file") + 1])
    assert not env_file.exists()
    target.mark_launch_attempted()
    assert (await backend._run_docker(target.args))[0] == 0
    await target.validate_started()
    for flag in (
        "--init",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges",
        "--tmpfs",
        "--cpus",
        "--memory",
        "--pids-limit",
        "--network",
        "--user",
    ):
        assert flag in row["argv"]
    await target.aclose()
    assert not env_file.exists()
    state = json.loads(store.read_text())
    assert target.identity not in state["containers"]
    assert state["containers"] == {}
    await backend.finalize_run(lease, "succeeded")
    assert json.loads(store.read_text())["containers"] == {}
    assert json.loads(store.read_text())["volumes"] == {}


@pytest.mark.parametrize("inherit", [False, True])
async def test_docker_env_and_extra_hosts_reach_direct_mcp(
    fake_realm: FakeRealm, mcp_run: RunSpec, mcp_spec: McpServerSpec, inherit: bool
) -> None:
    # Requirement: consumer values win while host inheritance stays opt-in and CLI env is intact.
    backend, log, _store = fake_realm
    backend._cli_env = {
        name: value
        for name, value in backend._cli_env.items()
        if name.startswith("FAKE_DOCKER_")
        or name.upper() in {"PATH", "SYSTEMROOT", "COMSPEC", "PATHEXT", "PROMPT"}
    }
    backend._cli_env["HOST_ONLY"] = "inherited"
    backend._cli_env["PROFILE_VALUE"] = "host"
    assert mcp_spec.execution is not None
    execution = replace(
        mcp_spec.execution,
        env=(("PROFILE_VALUE", "profile"), ("ONLY_PAYLOAD", "overridden"), ("CLEAR", "")),
        extra_hosts=(("zeta", "192.0.2.1"), ("alpha", "host-gateway")),
    )
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(
        replace(mcp_spec, execution=execution, inherit_control_environment=inherit), lease
    )
    try:
        rows = [json.loads(line) for line in log.read_text().splitlines()]
        row = next(row for row in rows if "env_file_content" in row)
        env = dict(line.split("=", 1) for line in row["env_file_content"].splitlines())
        assert env["PROFILE_VALUE"] == "profile"
        assert env["ONLY_PAYLOAD"] == "TOP_SECRET" and env["CLEAR"] == ""
        assert env.get("HOST_ONLY") == ("inherited" if inherit else None)
        assert row["env"]["PROFILE_VALUE"] == "host"
        argv = row["argv"]
        assert [argv[i + 1] for i, val in enumerate(argv) if val == "--add-host"] == [
            "alpha:host-gateway",
            "zeta:192.0.2.1",
        ]
    finally:
        await target.aclose()
        await backend.finalize_run(lease, "succeeded")


async def test_aclose_is_idempotent(
    fake_realm: FakeRealm, mcp_run: RunSpec, mcp_spec: McpServerSpec
) -> None:
    # Requirement: even a peer that ignores EOF is removed once, by ID, on concurrent close.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    backend._cli_env["FAKE_DOCKER_SCENARIO"] = "ignores-eof"
    target.mark_launch_attempted()
    await backend._run_docker(target.args)
    await target.validate_started()
    peer = json.loads(store.read_text())["containers"][target.identity]
    assert peer["State"]["Status"] == "running"
    identifier = peer["Id"]
    await asyncio.gather(target.aclose(), target.aclose())
    await target.aclose()
    rows = [json.loads(line)["argv"] for line in log.read_text().splitlines()]
    assert rows.count(["rm", "-f", identifier]) == 1
    assert ["rm", "-f", target.identity] not in rows
    await backend.finalize_run(lease, "succeeded")


async def test_missing_lease_refuses_without_daemon_contact(
    fake_realm: FakeRealm, mcp_spec: McpServerSpec
) -> None:
    # Requirement: an unleased request cannot allocate a target or silently fall back.
    backend, log, _store = fake_realm
    with pytest.raises(ExecutionSpecError, match="workspace lease"):
        await backend.open_mcp_stdio(mcp_spec, None)
    assert not log.exists()


@pytest.mark.parametrize("change", ["foreign", "same_labels"])
async def test_sweep_preserves_replacement_after_confirmed_target_removal(
    fake_realm: FakeRealm, mcp_run: RunSpec, mcp_spec: McpServerSpec, change: str
) -> None:
    # Requirement: neither foreign labels nor recycled owned labels authorize replacement removal.
    backend, _log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    target.mark_launch_attempted()
    await backend._run_docker(target.args)
    await target.validate_started()
    state = json.loads(store.read_text())
    await target.aclose()
    state["containers"][target.identity]["Id"] = "b" * 64
    if change == "foreign":
        state["containers"][target.identity]["Config"]["Labels"] = {}
    store.write_text(json.dumps(state))
    await backend.finalize_run(lease, "failed", retain=True)
    remaining = json.loads(store.read_text())
    assert remaining["containers"][target.identity]["Id"] == "b" * 64
    assert "conductor-ws-mcp-test" in remaining["volumes"]


async def test_volume_loss_after_spawn_refuses_without_adoption(
    fake_realm: FakeRealm, mcp_run: RunSpec, mcp_spec: McpServerSpec
) -> None:
    # Requirement: unverified volume ownership preserves foreign storage, not a proven-owned target.
    backend, log, store = fake_realm
    workspace = store.parent / "workspace"
    backend._cli_env["FAKE_DOCKER_WORKSPACE_ROOT"] = str(workspace)
    lease = await backend.prepare_run(mcp_run)
    target = await backend.open_mcp_stdio(mcp_spec, lease)
    state = json.loads(store.read_text())
    payload = workspace / "conductor-ws-mcp-test/main/payload"
    assert payload.read_bytes() == b"shared"
    state["volumes"]["conductor-ws-mcp-test"] = {}
    store.write_text(json.dumps(state))
    target.mark_launch_attempted()
    await backend._run_docker(target.args)
    owned = json.loads(store.read_text())["containers"][target.identity]
    with pytest.raises(WorkspaceAttachError, match="missing or label mismatch"):
        await target.validate_started()
    await target.aclose()
    await backend.finalize_run(lease, "failed")
    final = json.loads(store.read_text())
    assert final["containers"] == {} and final["volumes"] == state["volumes"]
    assert payload.read_bytes() == b"shared"
    rows = [json.loads(line)["argv"] for line in log.read_text().splitlines()]
    assert rows.count(["rm", "-f", owned["Id"]]) == 1
    assert ["rm", "-f", target.identity] not in rows
    refused_at = len(rows)
    with pytest.raises(ExecutionSpecError):
        await backend.open_mcp_stdio(mcp_spec, lease)
    assert len(log.read_text().splitlines()) == refused_at


@pytest.mark.parametrize("change", ["argv", "env", "cwd", "execution"])
async def test_malformed_input_does_not_allocate_target(
    fake_realm: FakeRealm, mcp_run: RunSpec, mcp_spec: McpServerSpec, change: str
) -> None:
    # Requirement: malformed inputs never become launchable targets or disclose payload values.
    backend, log, store = fake_realm
    lease = await backend.prepare_run(mcp_run)
    variants = {
        "argv": replace(mcp_spec, argv=()),
        "env": replace(mcp_spec, env={"X": "secret\n"}),
        "cwd": replace(mcp_spec, working_dir="../outside"),
        "execution": replace(mcp_spec, execution=None),
    }
    with pytest.raises(ExecutionSpecError) as failure:
        await backend.open_mcp_stdio(variants[change], lease)
    assert "secret" not in str(failure.value)
    rows = (
        [json.loads(line)["argv"] for line in log.read_text().splitlines()] if log.exists() else []
    )
    assert not any(row[0] == "start" or "--env-file" in row for row in rows)
    await backend.finalize_run(lease, "failed")
    if change in {"argv", "execution"}:
        assert not store.exists()  # Rejected before lazy workspace creation.
    else:
        assert json.loads(store.read_text())["containers"] == {}
