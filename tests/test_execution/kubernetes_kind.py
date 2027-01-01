"""Shared lifecycle for explicitly selected, disposable kind integration tests."""

# Keep the cluster identity and its cleanup in one ownership state machine.
from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import platform
import re
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Final, Protocol
from urllib.parse import urlsplit
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, ValidationError
from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

if TYPE_CHECKING:
    import kr8s

KIND_VERSION: Final = "0.33.0"
KIND_NODE_IMAGE: Final = (
    "kindest/node:v1.35.8@sha256:07b2536e30b803ed61d1677a79df6115f798ce64c80f9e22f6ed45afd09323c0"
)
KIND_SHA256: Final = {
    "amd64": "aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d",
    "arm64": "20022bee6cfcd5086cb7234d218e3454e6090022f2a8f55d1fa7fcf42c3867a2",
}
_ARCHITECTURES: Final = {"x86_64": ("amd64", "x86_64"), "aarch64": ("arm64", "aarch64")}
_CLUSTER_LABEL: Final = "io.conductor.kind.cluster"
_KIND_CLUSTER_LABEL: Final = "io.x-k8s.kind.cluster"


class KindSafetyError(RuntimeError):
    """Refuse an operation that cannot prove exclusive resource ownership."""


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


class CommandRunner(Protocol):
    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
    ) -> CommandResult: ...


class SubprocessRunner:
    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
    ) -> CommandResult:
        try:
            result = subprocess.run(
                list(argv),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env=dict(env),
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise KindSafetyError("Unable to execute the isolated kind command") from exc
        return CommandResult(result.returncode, result.stdout, result.stderr)


class _Model(BaseModel):
    model_config = ConfigDict(extra="ignore", populate_by_name=True)


class _StrictModel(_Model):
    model_config = ConfigDict(extra="forbid")


class _ClusterSpec(_StrictModel):
    server: str
    certificate_authority_data: str = Field(alias="certificate-authority-data")
    insecure: bool = Field(False, alias="insecure-skip-tls-verify")


class _NamedCluster(_Model):
    name: str
    cluster: _ClusterSpec


class _ContextSpec(_StrictModel):
    cluster: str
    user: str


class _NamedContext(_Model):
    name: str
    context: _ContextSpec


class _UserSpec(_StrictModel):
    client_certificate_data: str = Field(alias="client-certificate-data")
    client_key_data: str = Field(alias="client-key-data")


class _NamedUser(_Model):
    name: str
    user: _UserSpec


class _Kubeconfig(_Model):
    current_context: str = Field(alias="current-context")
    clusters: list[_NamedCluster]
    contexts: list[_NamedContext]
    users: list[_NamedUser]


class KindCluster:
    """Mutable lifecycle state for one owned cluster; IDs are learned as creation advances."""

    def __init__(
        self,
        root: Path,
        *,
        runner: CommandRunner,
        name: str | None = None,
        workers: int = 2,
    ) -> None:
        if type(workers) is not int or workers not in (1, 2):
            raise KindSafetyError("Expected one or two kind workers")
        self.workers = workers
        token = uuid4().hex
        self.root = root
        self.name = name or f"conductor-kb-{token}"
        self.namespace = f"conductor-kb-{token}"
        self.network_name = f"conductor-kb-net-{token}"
        self.kubeconfig = root / "kubeconfig"
        self.app_context = f"app-{self.name}"
        self.app_kubeconfig = root / "application.yaml"
        self.kind_config = root / "kind.yaml"
        self._runner = runner
        self._kind_binary = "kind"
        self._cluster_uid: str | None = None
        self._namespace_uid: str | None = None
        self._daemon_id: str | None = None
        self._network_id: str | None = None
        self._node_ids: tuple[str, ...] = ()
        self._cleaned = False
        self.rwx_path: Path | None = None

    def _environment(self, *, network: bool = False) -> dict[str, str]:
        env = {
            "PATH": os.environ.get("PATH", ""),
            "HOME": str(self.root / "home"),
            "TMPDIR": str(self.root / "tmp"),
            "TEMP": str(self.root / "tmp"),
            "TMP": str(self.root / "tmp"),
            "DOCKER_CONFIG": str(self.root / "docker-config"),
            "UV_CACHE_DIR": str(self.root / "uv-cache"),
            "PYTHONDONTWRITEBYTECODE": "1",
            "NO_COLOR": "1",
        }
        if network:
            env["KIND_EXPERIMENTAL_DOCKER_NETWORK"] = self.network_name
        return env

    def _run(
        self, argv: Sequence[str], timeout: float = 30.0, *, network: bool = False
    ) -> CommandResult:
        result = self._runner.run(argv, env=self._environment(network=network), timeout=timeout)
        if result.returncode != 0:
            raise KindSafetyError(
                f"Isolated command {Path(argv[0]).name} failed with exit {result.returncode}"
            )
        return result

    def _prepare_root(self) -> None:
        if not self.root.is_dir() or any(self.root.iterdir()):
            raise KindSafetyError("The kind working directory must already exist and be empty")
        for name in ("home", "tmp", "docker-config"):
            (self.root / name).mkdir()

    def _verify_host(self) -> None:
        if platform.system() != "Linux":
            raise KindSafetyError("The kind integration fixture requires native Linux")
        architecture = _ARCHITECTURES.get(platform.machine())
        if architecture is None:
            raise KindSafetyError("The kind integration fixture requires amd64 or arm64")
        kind_arch, docker_arch = architecture
        binary = shutil.which("kind")
        if binary is None:
            raise KindSafetyError("The pinned kind binary is not available on PATH")
        digest = hashlib.sha256()
        with Path(binary).open("rb") as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != KIND_SHA256[kind_arch]:
            raise KindSafetyError("The kind binary SHA-256 does not match the pinned release")
        self._kind_binary = binary
        version = self._run((binary, "version")).stdout.split()
        if version[:2] != ["kind", f"v{KIND_VERSION}"] or version[-1:] != [f"linux/{kind_arch}"]:
            raise KindSafetyError("The kind version or native architecture does not match")
        info = self._run(
            ("docker", "info", "--format", "{{.ID}}|{{.Architecture}}|{{.OSType}}")
        ).stdout.strip()
        daemon_id, actual_arch, os_name = info.split("|") if info.count("|") == 2 else ("", "", "")
        if not daemon_id or actual_arch != docker_arch or os_name != "linux":
            raise KindSafetyError("The Docker daemon identity or native architecture is invalid")
        self._daemon_id = daemon_id

    def _create_network(self) -> None:
        result = self._run(
            (
                "docker",
                "network",
                "create",
                "--driver",
                "bridge",
                "--label",
                f"{_CLUSTER_LABEL}={self.name}",
                self.network_name,
            )
        )
        identity = result.stdout.strip()
        if not re.fullmatch(r"[a-f0-9]{64}", identity):
            raise KindSafetyError("Docker did not return the owned network ID")
        self._network_id = identity
        self._verify_owned_network()

    def create(self) -> None:
        if self._cleaned or self._cluster_uid is not None or self._network_id is not None:
            raise KindSafetyError("A finalized or active kind fixture cannot be created again")
        self._prepare_root()
        self._verify_host()
        existing = self._run((self._kind_binary, "get", "clusters")).stdout.splitlines()
        if self.name in existing:
            raise KindSafetyError("The uniquely named kind cluster already exists")
        if self.rwx_path is not None and (
            not self.rwx_path.is_absolute()
            or not self.rwx_path.is_dir()
            or any(self.rwx_path.iterdir())
        ):
            raise KindSafetyError("The RWX fixture directory must be absolute and empty")
        self._create_network()
        nodes: list[dict[str, object]] = [{"role": "control-plane"}]
        for _ in range(self.workers):
            node: dict[str, object] = {"role": "worker"}
            if self.rwx_path is not None:
                mount = str(self.rwx_path)
                node["extraMounts"] = [{"hostPath": mount, "containerPath": mount}]
            nodes.append(node)
        self.kind_config.write_text(
            json.dumps({"kind": "Cluster", "apiVersion": "kind.x-k8s.io/v1alpha4", "nodes": nodes}),
            encoding="utf-8",
        )
        try:
            self._run(
                (
                    self._kind_binary,
                    "create",
                    "cluster",
                    "--config",
                    str(self.kind_config),
                    "--name",
                    self.name,
                    "--image",
                    KIND_NODE_IMAGE,
                    "--kubeconfig",
                    str(self.kubeconfig),
                    "--wait",
                    "120s",
                ),
                timeout=180.0,
                network=True,
            )
        finally:
            self._capture_nodes()
        if len(self._node_ids) != self.workers + 1:
            raise KindSafetyError("Unexpected number of owned kind nodes")
        self._verify_owned_nodes()
        self._verify_node_architecture()
        self._validate_kubeconfig()
        self._cluster_uid = self._read_cluster_uid()
        self._create_namespace()

    def _capture_nodes(self) -> None:
        nodes = self._run(
            (
                "docker",
                "ps",
                "-aq",
                "--no-trunc",
                "--filter",
                f"label={_KIND_CLUSTER_LABEL}={self.name}",
            )
        ).stdout.split()
        if any(not re.fullmatch(r"[a-f0-9]{64}", node) for node in nodes):
            raise KindSafetyError("Expected full Docker node IDs")
        self._node_ids = tuple(sorted(set(nodes)))

    def _verify_owned_nodes(self) -> None:
        for node_id in self._node_ids:
            info = self._run(
                (
                    "docker",
                    "inspect",
                    "--format",
                    f"{{{{.Id}}}}|{{{{.Config.Image}}}}|"
                    f'{{{{index .Config.Labels "{_KIND_CLUSTER_LABEL}"}}}}',
                    node_id,
                )
            ).stdout.strip()
            observed_id, image, cluster_name = (
                info.split("|") if info.count("|") == 2 else ("", "", "")
            )
            if observed_id != node_id or image != KIND_NODE_IMAGE or cluster_name != self.name:
                raise KindSafetyError("Docker node ownership verification failed")

    def _verify_node_architecture(self) -> None:
        expected = platform.machine()
        for node_id in self._node_ids:
            actual = self._run(("docker", "exec", node_id, "uname", "-m")).stdout.strip()
            if actual != expected:
                raise KindSafetyError("A kind node has a different native architecture")

    def _validate_kubeconfig(self) -> _ClusterSpec:
        try:
            raw = YAML(typ="safe").load(self.kubeconfig.read_text(encoding="utf-8"))
            document = _Kubeconfig.model_validate(raw)
        except (OSError, YAMLError, ValidationError):
            raise KindSafetyError("The owned kind kubeconfig is malformed") from None
        expected = f"kind-{self.name}"
        contexts = [item for item in document.contexts if item.name == expected]
        clusters = [item for item in document.clusters if item.name == expected]
        if (
            document.current_context != expected
            or len(document.contexts) != 1
            or len(document.clusters) != 1
            or len(contexts) != 1
            or len(clusters) != 1
            or contexts[0].context.cluster != expected
            or len(document.users) != 1
            or document.users[0].name != contexts[0].context.user
            or clusters[0].cluster.insecure
            or not clusters[0].cluster.certificate_authority_data.strip()
        ):
            raise KindSafetyError("The kubeconfig context or cluster name is not exclusive")
        try:
            parsed = urlsplit(clusters[0].cluster.server)
            port = parsed.port
            loopback = ipaddress.ip_address(parsed.hostname or "").is_loopback
        except ValueError as exc:
            raise KindSafetyError("The kubeconfig server is not an HTTPS loopback") from exc
        if (
            parsed.scheme != "https"
            or not loopback
            or port is None
            or parsed.username is not None
            or parsed.password is not None
            or parsed.path not in ("", "/")
            or parsed.query
            or parsed.fragment
        ):
            raise KindSafetyError("The kubeconfig server is not an authenticated HTTPS loopback")
        return clusters[0].cluster

    def _kube_api(self) -> kr8s.Api:
        import kr8s

        return kr8s.api(
            kubeconfig=str(self.kubeconfig),
            context=f"kind-{self.name}",
            namespace=self.namespace,
            serviceaccount="",
        )

    def _read_cluster_uid(self) -> str:
        import kr8s

        namespace = kr8s.objects.Namespace.get("kube-system", api=self._kube_api())
        uid = namespace.metadata.get("uid")
        if not isinstance(uid, str) or not uid:
            raise KindSafetyError("The kind cluster identity is unavailable")
        return uid

    def _create_namespace(self) -> None:
        import kr8s

        if self._cluster_uid is None:
            raise KindSafetyError("Cannot create a namespace without a cluster identity")
        namespace = kr8s.objects.Namespace(
            {
                "metadata": {
                    "name": self.namespace,
                    "labels": {_CLUSTER_LABEL: self.name, "io.conductor.managed": "true"},
                }
            },
            api=self._kube_api(),
        )
        namespace.create()
        uid = namespace.metadata.get("uid")
        if not isinstance(uid, str) or not uid:
            raise KindSafetyError("The owned namespace did not return a UID")
        self._namespace_uid = uid

    def _read_daemon_id(self) -> str:
        return self._run(("docker", "info", "--format", "{{.ID}}")).stdout.strip()

    def _verify_owned_network(self) -> None:
        if self._network_id is None:
            return
        info = self._run(
            (
                "docker",
                "network",
                "inspect",
                "--format",
                f'{{{{.Id}}}}|{{{{.Name}}}}|{{{{index .Labels "{_CLUSTER_LABEL}"}}}}',
                self._network_id,
            )
        ).stdout.strip()
        network_id, name, cluster_name = info.split("|") if info.count("|") == 2 else ("", "", "")
        if network_id != self._network_id or name != self.network_name or cluster_name != self.name:
            raise KindSafetyError("Docker network ownership verification failed")

    def verify_active(self) -> None:
        """Only prepare workloads on an intact fixture created by this process."""
        if self._cleaned or not self._namespace_uid or not self._cluster_uid:
            raise KindSafetyError("An active kind namespace is required")
        self._verify_ownership()

    def _verify_ownership(self) -> None:
        if self._cluster_uid is not None and self._read_cluster_uid() != self._cluster_uid:
            raise KindSafetyError("Refusing cleanup after a kind cluster identity mismatch")
        if self._daemon_id is not None and self._read_daemon_id() != self._daemon_id:
            raise KindSafetyError("Refusing cleanup after a Docker daemon identity mismatch")
        self._verify_owned_nodes()
        self._verify_owned_network()

    def cleanup(self) -> None:
        if self._cleaned:
            return
        self._verify_ownership()
        if self._node_ids:
            self._run(("docker", "rm", "-f", "-v", *self._node_ids))
        if self._network_id is not None:
            self._run(("docker", "network", "rm", self._network_id))
        self._cleaned = True
