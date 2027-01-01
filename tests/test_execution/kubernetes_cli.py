"""Installed CLI, isolated inputs and independent kind observations."""

from __future__ import annotations

import json
import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final
from uuid import uuid4

import anyio
import pytest
from pydantic import JsonValue

from tests.test_execution.kubernetes_access import prepare_application
from tests.test_execution.kubernetes_images import Images
from tests.test_execution.kubernetes_kind import KindCluster
from tests.test_execution.kubernetes_observe import observing

ENVIRONMENT: Final = """default: host
profiles:
  host: {{backend: local}}
  regular: {{backend: kubernetes, kubernetes: {{image: {images.regular}}}}}
  minimal: {{backend: kubernetes, kubernetes: {{image: {images.minimal}}}}}
kubernetes:
  context: {cluster.app_context}
  namespace: {cluster.namespace}
  runner_image: {images.runner}
  workspace: {{size: 64Mi, access_mode: ReadWriteOnce}}
  run_as_user: 65532
  run_as_group: 65532
secrets:
  sample: {{source: {{env: CLI_INPUT}}, allow: [script]}}
"""


@pytest.fixture(scope="module")
def installed_cli(kind_cluster: KindCluster, cluster_images: Images) -> Path:
    """Install the very same wheel used for the runner, with locked dependencies."""
    cluster = kind_cluster
    (wheel,) = (cluster.root / "dist").glob("*.whl")
    venv = cluster.root / "cli"
    env = {**cluster._environment(), "UV_PROJECT_ENVIRONMENT": str(venv)}
    python = str(venv / "bin/python")
    for args in (
        ("sync", "--locked", "--no-install-project", "--no-dev", "--extra", "kubernetes"),
        ("pip", "install", "--python", python, "--no-deps", f"{wheel}[kubernetes]"),
    ):
        result = cluster._runner.run(("uv", *args), env=env, timeout=300)
        assert result.returncode == 0
    (site,) = (venv / "lib").glob("python*/site-packages")
    assert (site / "conductor/__init__.py").is_file()
    probe = site / "sitecustomize.py"
    assert not probe.exists()
    shutil.copyfile(Path(__file__).with_name("kubernetes_cli_observer.py"), probe)
    return venv / "bin/conductor"


@dataclass(frozen=True, slots=True)
class Run:
    stdout: str
    stderr: str
    trace: list[list[str]]
    events: list[dict[str, JsonValue]]

    def rows(self, kind: str) -> list[list[str]]:
        return [row[1:] for row in self.trace if row[0] == kind]

    def event(self, kind: str, agent: str) -> dict[str, JsonValue]:
        (item,) = [e for e in self.events if e["type"] == kind and e.get("agent_name") == agent]
        return item


@dataclass(frozen=True, slots=True)
class Case:
    root: Path
    cluster: KindCluster
    images: Images
    binary: Path
    config: Path
    secret: str = field(default_factory=lambda: uuid4().hex, repr=False)

    @property
    def flow(self) -> Path:
        return self.root / "case/flow.yaml"

    def private(self, data: bytes) -> None:
        if self.secret.encode() in data:
            pytest.fail("Scoped value escaped the script", pytrace=False)

    async def invoke(self, *args: str, expected: int = 0) -> Run:
        trace = self.root / f"{uuid4().hex}.trace"
        environment = self.root / "environment.yaml"
        assert environment.read_text() == ENVIRONMENT.format(
            cluster=self.cluster, images=self.images
        )
        tmp = str(self.root / "tmp")
        env = {
            "PATH": "/usr/bin:/bin",
            "TMPDIR": tmp,
            "TEMP": tmp,
            "TMP": tmp,
            "HOME": str(self.root / "home"),
            "CONDUCTOR_HOME": os.environ["CONDUCTOR_HOME"],
            "KUBECONFIG": str(self.config),
            "CONDUCTOR_NO_UPDATE_CHECK": "1",
            "CONDUCTOR_DISABLE_UPDATE_CHECK": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
            "CLI_INPUT": self.secret,
            "CLI_TRACE": str(trace),
            "COLUMNS": "300",
            "NO_COLOR": "1",
        }
        command = [str(self.binary), *args, "--environment", str(environment)]
        if args[0] != "validate":
            command.append("--no-interactive")
        logs = self.root / "tmp/conductor"
        offsets = {p: p.stat().st_size for p in logs.glob("*.events.jsonl")}
        with anyio.fail_after(360):
            async with observing(self.cluster) as watch:
                proc = await anyio.run_process(command, cwd=self.root, env=env, check=False)
                self.private(proc.stdout + proc.stderr)
                for directory in (logs, Path(env["CONDUCTOR_HOME"]), self.root / "home"):
                    for path in directory.rglob("*"):
                        if path.is_file():
                            self.private(path.read_bytes())
                events = []
                for path in logs.glob("*.events.jsonl"):
                    for line in path.read_bytes()[offsets.get(path, 0) :].splitlines():
                        event = json.loads(line)
                        events.append({**event["data"], "type": event["type"]})
                receipts = [json.loads(line) for line in trace.read_bytes().splitlines()]
                run = Run(proc.stdout.decode(), proc.stderr.decode(), receipts, events)
                print("cli", args[0], proc.returncode, [e["type"] for e in events])
                assert run.rows("ready") == [[]] and not run.rows("leak")
                assert proc.returncode == expected
                pods = run.rows("pod")
                for name, uid, claim, image, mount in pods:
                    assert mount == "False"
                    assert (await watch.running(uid)).name == name
                    await watch.deleted(uid)
                    print("accepted", uid, claim, image.rsplit("-", 1)[-1])
                assert set(watch.events) == {pod[1] for pod in pods}
                assert sorted(row[0] for row in run.rows("exec")) == sorted(p[0] for p in pods)
                return run

    async def start(self, selector: str | None = None, *, expected: int = 0) -> Run:
        target = selector or str(self.flow)
        validation = await self.invoke("validate", target)
        assert self.cluster.namespace in validation.stdout and validation.trace == [["ready"]]
        return await self.invoke("run", target, expected=expected)


@pytest.fixture
async def cli_case(
    tmp_path: Path, installed_cli: Path, kind_cluster: KindCluster, cluster_images: Images
) -> Case:
    config = await prepare_application(kind_cluster, "workspace", identity=f"cli-{uuid4().hex}")
    case = Case(tmp_path, kind_cluster, cluster_images, installed_cli, config)
    for directory in ("tmp", "home", "case/sub"):
        (tmp_path / directory).mkdir(parents=True)
    (tmp_path / "environment.yaml").write_text(
        ENVIRONMENT.format(cluster=kind_cluster, images=cluster_images), encoding="utf-8"
    )
    return case
