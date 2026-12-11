"""Exercise OCI transfer through the installed CLI and a real TLS registry."""

from __future__ import annotations

import base64
import json
import logging
import os
import re
import socket
import ssl
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from shutil import which
from textwrap import dedent
from typing import TYPE_CHECKING, Final, NoReturn

import anyio
import httpx
import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator, Mapping

pytestmark = pytest.mark.docker_integration

_FIXTURES: Final = Path(__file__).resolve().parents[1] / "fixtures" / "oci-registry"
_IMAGE: Final = (
    "registry:2.8.3@sha256:a3d8aaa63ed8681a604f1dea0aa03f100d5895b6a58ace528858a7b332415373"
)
_DIGEST: Final = r"sha256:[0-9a-f]{64}"
_ENTRYPOINT: Final = "tree/main/workflow.yaml"
_RESULT: Final = "oci-pinned-script-ran"


def _run(
    command: list[str], env: Mapping[str, str], *, timeout: int = 120
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, env=env, capture_output=True, text=True, timeout=timeout)


def _run_cli(command: list[str], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
    result = _run(command, env)
    logging.getLogger(__name__).info(
        "%r exited %s\n%s%s", command, result.returncode, result.stdout, result.stderr
    )
    return result


@pytest.fixture
def base_env(tmp_path: Path) -> Mapping[str, str]:
    """Allowlist subprocess environment before probing Docker or starting the CLI."""
    home = tmp_path / "docker-home"
    docker_config = home / ".docker"
    docker_config.mkdir(parents=True)
    return {
        **{name: os.environ[name] for name in ("PATH", "SYSTEMROOT") if name in os.environ},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "DOCKER_CONFIG": str(docker_config),
        "TMPDIR": str(tmp_path),
        "TEMP": str(tmp_path),
        "TMP": str(tmp_path),
        "CONDUCTOR_HOME": str(home / ".conductor"),
        "CONDUCTOR_NO_UPDATE_CHECK": "1",
        "GIT_CONFIG_NOSYSTEM": "1",
        "NO_COLOR": "1",
    }


def _docker_unavailable(reason: str) -> NoReturn:
    if os.environ.get("CI") or os.environ.get("GITHUB_ACTIONS"):
        pytest.fail(f"Docker daemon unavailable in CI: {reason}")
    pytest.skip(f"Docker daemon unavailable: {reason}")


async def _wait_for_registry_listener(command: list[str], env: Mapping[str, str]) -> None:
    # Docker replays startup output before following, so the listen event cannot be missed.
    async with await anyio.open_process(command, env=env, stderr=subprocess.STDOUT) as logs:
        assert logs.stdout is not None
        output = bytearray()
        try:
            with anyio.move_on_after(15):
                async for chunk in logs.stdout:
                    output.extend(chunk)
                    if b'msg="listening on [::]:5000, tls"' in output:
                        return
            pytest.fail(
                f"Registry did not report its TLS listener: {output.decode(errors='replace')}"
            )
        finally:
            with suppress(ProcessLookupError):
                logs.kill()


@pytest.fixture
def registry(
    base_env: Mapping[str, str], request: pytest.FixtureRequest
) -> Iterator[tuple[str, str]]:
    """Start a loopback-only registry and remove only the container we created."""
    docker = which("docker", path=base_env.get("PATH", ""))
    if docker is None:
        return _docker_unavailable("Docker CLI not found")
    try:
        probe = _run([docker, "info", "--format", "{{.ServerVersion}}"], base_env, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return _docker_unavailable(str(exc))
    if probe.returncode:
        _docker_unavailable(f"docker info exited {probe.returncode}: {probe.stderr.strip()}")

    basic = getattr(request, "param", True)
    auth_options = [
        "--env",
        "REGISTRY_AUTH=htpasswd",
        "--env",
        "REGISTRY_AUTH_HTPASSWD_REALM=Conductor OCI test",
        "--env",
        "REGISTRY_AUTH_HTPASSWD_PATH=/test-fixtures/htpasswd",
    ]
    created = _run(
        [
            docker,
            "create",
            "--publish",
            "127.0.0.1::5000",
            "--mount",
            f"type=bind,source={_FIXTURES},target=/test-fixtures,readonly",
            "--tmpfs",
            "/var/lib/registry",
            "--env",
            "REGISTRY_HTTP_TLS_CERTIFICATE=/test-fixtures/server.pem",
            "--env",
            "REGISTRY_HTTP_TLS_KEY=/test-fixtures/server.key",
            *(auth_options if basic else []),
            _IMAGE,
        ],
        base_env,
    )
    assert created.returncode == 0, created.stderr
    container = created.stdout.strip()
    assert re.fullmatch(r"[0-9a-f]{64}", container), created.stdout
    logger = logging.getLogger(__name__)
    logger.info("Owned registry container: %s", container)
    try:
        started = _run([docker, "start", container], base_env)
        assert started.returncode == 0, started.stderr
        port = _run([docker, "port", container, "5000/tcp"], base_env)
        assert port.returncode == 0, port.stderr
        authority = port.stdout.strip()
        assert re.fullmatch(r"127\.0\.0\.1:[0-9]+", authority), port.stdout

        anyio.run(_wait_for_registry_listener, [docker, "logs", "--follow", container], base_env)
        context = ssl.create_default_context(cafile=str(_FIXTURES / "ca.pem"))
        with httpx.Client(verify=context, trust_env=False, timeout=1) as client:
            anonymous = client.get(f"https://{authority}/v2/")
        assert anonymous.status_code == (401 if basic else 200), anonymous.text
        if basic:
            assert anonymous.headers["www-authenticate"].lower().startswith("basic ")
        logger.info("Registry %s TLS probe: HTTP %s", authority, anonymous.status_code)
        yield authority, container
    finally:
        removed = _run([docker, "rm", "--force", "--volumes", container], base_env, timeout=30)
        assert removed.returncode == 0, (
            f"Could not remove owned container {container}: {removed.stderr}"
        )
        remaining = _run(
            [docker, "ps", "--all", "--quiet", "--filter", f"id={container}"], base_env, timeout=30
        )
        assert remaining.returncode == 0, remaining.stderr
        assert not remaining.stdout.strip(), remaining.stdout
        logger.info("Owned registry container absent after teardown: %s", container)


def _cli_env(
    base_env: Mapping[str, str], home: Path, authority: str | None = None
) -> Mapping[str, str]:
    home.mkdir()
    config = home / ".docker"
    config.mkdir()
    if authority is not None:
        auth = base64.b64encode(b"conductor-test:conductor-oci-test-password").decode("ascii")
        (config / "config.json").write_text(
            json.dumps({"auths": {authority: {"auth": auth}}}), encoding="utf-8"
        )
    return {
        **{name: value for name, value in base_env.items() if name != "DOCKER_CONFIG"},
        "HOME": str(home),
        "USERPROFILE": str(home),
        "CONDUCTOR_HOME": str(home / ".conductor"),
        "REQUESTS_CA_BUNDLE": str(_FIXTURES / "ca.pem"),
    }


def test_oci_bundle_round_trip_over_https_basic(
    tmp_path: Path, registry: tuple[str, str], base_env: Mapping[str, str]
) -> None:
    # Requirement: the real CLI transfers a verified bundle into a fresh CAS via TLS and Basic auth.
    authority, container = registry
    producer = tmp_path / "producer"
    producer.mkdir()
    workflow = producer / "workflow.yaml"
    workflow.write_text(
        "workflow:\n"
        "  name: oci-script\n"
        "  entry_point: probe\n"
        "agents:\n"
        "  - name: probe\n"
        "    type: script\n"
        f"    command: {json.dumps(sys.executable)}\n"
        f"    args: {json.dumps(['-c', f'print({_RESULT!r}, end="")'])}\n"
        "    routes:\n"
        "      - to: $end\n"
        "output:\n"
        '  result: "{{ probe.output.stdout }}"\n',
        encoding="utf-8",
    )
    executable = Path(sys.executable).with_name("conductor.exe" if os.name == "nt" else "conductor")
    command = [str(executable), "bundle"]
    repository = f"oci://{authority}/test/runbundle"
    push_env = _cli_env(base_env, tmp_path / "push-home", authority)
    pull_env = _cli_env(base_env, tmp_path / "pull-home", authority)

    pushed = _run_cli(
        [*command, "push", str(workflow), "--to", f"{repository}:round-trip", "--auth", "basic"],
        push_env,
    )
    assert pushed.returncode == 0, pushed.stdout + pushed.stderr
    manifest = re.search(
        rf"^OCI manifest: ({re.escape(repository)}@{_DIGEST})$", pushed.stdout, re.M
    )
    bundle = re.search(rf"^Bundle digest: ({_DIGEST})$", pushed.stdout, re.M)
    assert manifest and bundle, pushed.stdout
    assert f"Entrypoint: {_ENTRYPOINT}" in pushed.stdout.splitlines()

    pull_cache = Path(pull_env["CONDUCTOR_HOME"]) / "cache" / "bundles"
    assert not pull_cache.exists()
    pulled = _run_cli([*command, "pull", manifest[1], "--auth", "basic"], pull_env)
    assert pulled.returncode == 0, pulled.stdout + pulled.stderr
    assert f"OCI manifest: {manifest[1]}" in pulled.stdout.splitlines()
    assert f"Bundle digest: {bundle[1]}" in pulled.stdout.splitlines()
    assert f"Entrypoint: {_ENTRYPOINT}" in pulled.stdout.splitlines()
    key = bundle[1].replace(":", "-")
    # Requirement: online pull prints the verified CAS path as its last stdout line.
    assert pulled.stdout.splitlines()[-1] == f"Store: {pull_cache / key}"
    assert (pull_cache / key / _ENTRYPOINT).read_bytes() == workflow.read_bytes()

    docker = which("docker", path=base_env.get("PATH", ""))
    assert docker is not None
    before = _run([docker, "logs", container], base_env)
    assert before.returncode == 0, before.stderr
    request_count = (before.stdout + before.stderr).count("http.request.method=")
    assert request_count > 0

    # Requirement: cold validation refuses to fetch and tells the operator which pin to pull.
    cold_env = {**_cli_env(base_env, tmp_path / "cold-home", authority), "COLUMNS": "160"}
    validated = _run_cli([str(executable), "validate", manifest[1]], cold_env)
    assert validated.returncode == 1, validated.stdout + validated.stderr
    diagnostic = validated.stdout + validated.stderr
    assert "No local OCI receipt" in diagnostic, diagnostic
    suggestion = " ".join(line.strip(" │") for line in diagnostic.splitlines())
    assert f"conductor bundle pull {manifest[1]} without --offline" in suggestion, diagnostic
    after = _run([docker, "logs", container], base_env)
    assert after.returncode == 0, after.stderr
    assert (after.stdout + after.stderr).count("http.request.method=") == request_count

    producer.rename(tmp_path / "offline-producer")
    stopped = _run([docker, "stop", container], base_env, timeout=30)
    assert stopped.returncode == 0, stopped.stderr
    host, _, port = authority.partition(":")
    with pytest.raises(ConnectionRefusedError), socket.create_connection((host, int(port)), 1):
        pytest.fail("The registry is still reachable")

    # Requirement: a pinned run executes from the verified local copy without a second pull.
    ran = _run_cli([str(executable), "run", manifest[1], "--no-interactive"], pull_env)
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert f'"result": "{_RESULT}"' in ran.stdout, ran.stdout


@pytest.mark.parametrize("registry", [False], indirect=True, ids=["anonymous-tls"])
def test_oci_composition_cold_run_primes_exact_pin_for_offline_use(
    tmp_path: Path, registry: tuple[str, str], base_env: Mapping[str, str]
) -> None:
    # Requirement: a cold pinned run acquires ordinary, inline, and transitive OCI children.
    authority, container = registry
    executable = Path(sys.executable).with_name("conductor.exe" if os.name == "nt" else "conductor")
    producer = tmp_path / "producer"
    producer.mkdir()
    producer_env = _cli_env(base_env, tmp_path / "push-home")
    consumer_env = {**_cli_env(base_env, tmp_path / "run-home"), "COLUMNS": "240"}
    repository = f"oci://{authority}/test"
    cache = Path(consumer_env["CONDUCTOR_HOME"]) / "cache" / "bundles"

    def cli(args: list[str], env: Mapping[str, str]) -> subprocess.CompletedProcess[str]:
        return _run_cli([str(executable), *args], env)

    workflows = {
        "parent": f"""
            workflow:
              name: parent
              entry_point: ordinary
              input:
                items: {{type: array, default: [one]}}
            agents:
              - name: ordinary
                type: workflow
                workflow: {repository}/ordinary:live
                routes: [{{to: batch}}]
            for_each:
              - name: batch
                type: for_each
                source: workflow.input.items
                as: item
                agent:
                  name: each
                  type: workflow
                  workflow: {repository}/inline:live
                  routes: [{{to: '$end'}}]
            output:
              direct: '{{{{ ordinary.output.result }}}}'
              inline: '{{{{ batch.outputs[0].result }}}}'
            """,
        "ordinary": f"""
            workflow: {{name: ordinary, entry_point: nested}}
            agents:
              - name: nested
                type: workflow
                workflow: {repository}/grandchild:live
                routes: [{{to: '$end'}}]
            output: {{result: '{{{{ nested.output.result }}}}'}}
            """,
        "inline": """
            workflow: {name: inline, entry_point: value}
            agents:
              - {name: value, type: set, value: inline-ran, routes: [{to: '$end'}]}
            output: {result: '{{ value.output }}'}
            """,
        "grandchild": """
            workflow: {name: grandchild, entry_point: value}
            agents:
              - name: value
                type: set
                value: '${COMPOSITION_TEST_RESULT}'
                routes: [{to: '$end'}]
            output: {result: '{{ value.output }}'}
            """,
    }
    pins: dict[str, str] = {}
    bundles: dict[str, str] = {}
    # Publish parents before descendants: the child refs need not exist at push time.
    for name, yaml in workflows.items():
        path = producer / name / "workflow.yaml"
        path.parent.mkdir()
        path.write_text(dedent(yaml).lstrip(), encoding="utf-8")
        env = (
            {**producer_env, "COMPOSITION_TEST_RESULT": "producer-only"}
            if name == "grandchild"
            else producer_env
        )
        pushed = cli(["bundle", "push", str(path), "--to", f"{repository}/{name}:live"], env)
        assert pushed.returncode == 0, pushed.stdout + pushed.stderr
        pin = re.search(rf"^OCI manifest: (\S+@{_DIGEST})$", pushed.stdout, re.M)
        bundle = re.search(rf"^Bundle digest: ({_DIGEST})$", pushed.stdout, re.M)
        assert pin and bundle, pushed.stdout
        pins[name], bundles[name] = pin[1], bundle[1].replace(":", "-")

    assert not cache.exists()
    run = ["run", pins["parent"], "--no-interactive"]
    run_env = {**consumer_env, "COMPOSITION_TEST_RESULT": "grandchild-ran"}
    cold = cli(run, run_env)
    assert cold.returncode == 0, cold.stdout + cold.stderr
    assert '"direct": "grandchild-ran"' in cold.stdout, cold.stdout
    assert '"inline": "inline-ran"' in cold.stdout, cold.stdout

    # Requirement: the exact requested pin is ready for offline use after a cold run.
    docker = which("docker", path=base_env.get("PATH", ""))
    assert docker is not None
    stopped = _run([docker, "stop", container], base_env, timeout=30)
    assert stopped.returncode == 0, stopped.stderr
    host, _, port = authority.partition(":")
    with pytest.raises(ConnectionRefusedError), socket.create_connection((host, int(port)), 1):
        pytest.fail("The registry is still reachable")
    logging.getLogger(__name__).info("Stopped registry port refused connection: %s", container)
    offline = cli(["bundle", "pull", pins["parent"], "--offline"], consumer_env)
    assert offline.returncode == 0, offline.stdout + offline.stderr
    assert re.search(rf"^Composition snapshot: {_DIGEST}$", offline.stdout, re.M), offline.stdout
    warm = cli(run, run_env)
    assert warm.returncode == 0, warm.stdout + warm.stderr
    assert '"direct": "grandchild-ran"' in warm.stdout, warm.stdout
    assert '"inline": "inline-ran"' in warm.stdout, warm.stdout

    # Requirement: a missing transitive CAS entry fails local validation before child env loading.
    assert len(set(bundles.values())) == len(workflows)
    grandchild = cache / bundles["grandchild"]
    grandchild.rename(tmp_path / "quarantined-grandchild")
    damaged = cli(["validate", pins["parent"]], consumer_env)
    diagnostic = damaged.stdout + damaged.stderr
    assert damaged.returncode == 1, diagnostic
    assert bundles["grandchild"] in diagnostic, diagnostic
    assert "COMPOSITION_TEST_RESULT" not in diagnostic, diagnostic
