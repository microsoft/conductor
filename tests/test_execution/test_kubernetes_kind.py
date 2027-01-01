"""Hermetic safety tests for the opt-in kind cluster lifecycle."""

from __future__ import annotations

import inspect
import json
import platform
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Final

import pytest

from tests.test_execution import test_kubernetes_integration
from tests.test_execution.kubernetes_images import candidate_context, staged_images
from tests.test_execution.kubernetes_kind import (
    KIND_NODE_IMAGE,
    CommandResult,
    KindCluster,
    KindSafetyError,
)


class RecordingRunner:
    """Return synthetic command results and record every attempted operation."""

    def __init__(self, responder: Callable[[tuple[str, ...]], CommandResult]) -> None:
        self._responder = responder
        self.calls: list[tuple[str, ...]] = []

    def run(
        self,
        argv: Sequence[str],
        *,
        env: Mapping[str, str],
        timeout: float,
    ) -> CommandResult:
        del env, timeout
        call = tuple(argv)
        self.calls.append(call)
        return self._responder(call)


def _ok(stdout: str = "") -> CommandResult:
    return CommandResult(returncode=0, stdout=stdout, stderr="")


_LOOPBACK_SERVER: Final = "https://" + ".".join(("127", "0", "0", "1")) + ":6443"
_FOREIGN_SERVER: Final = _LOOPBACK_SERVER.replace("127", "198")


def _cluster(tmp_path: Path, runner: RecordingRunner, name: str) -> KindCluster:
    root = tmp_path / "cluster"
    root.mkdir()
    return KindCluster(root, runner=runner, name=name)


def _write_kubeconfig(
    cluster: KindCluster,
    *,
    server: str = _LOOPBACK_SERVER,
    context_name: str | None = None,
    current_context: str | None = None,
    insecure: bool = False,
    proxy: bool = False,
    user_payload: dict[str, str | dict[str, str]] | None = None,
) -> None:
    context = context_name or f"kind-{cluster.name}"
    cluster_data: dict[str, str | bool] = {
        "server": server,
        "certificate-authority-data": "c3ludGhldGlj",
    }
    if insecure:
        cluster_data["insecure-skip-tls-verify"] = True
    if proxy:
        cluster_data["proxy-url"] = "http://proxy.invalid:8080"
    user = (
        user_payload
        if user_payload is not None
        else {
            "client-certificate-data": "c3ludGhldGlj",
            "client-key-data": "c3ludGhldGlj",
        }
    )
    payload = {
        "apiVersion": "v1",
        "current-context": current_context or context,
        "clusters": [{"name": context, "cluster": cluster_data}],
        "contexts": [{"name": context, "context": {"cluster": context, "user": "synthetic-admin"}}],
        "users": [{"name": "synthetic-admin", "user": user}],
    }
    cluster.kubeconfig.write_text(json.dumps(payload), encoding="utf-8")


def _cleanup_runner(cluster: KindCluster, *, node_cluster: str | None = None) -> RecordingRunner:
    def respond(call: tuple[str, ...]) -> CommandResult:
        if call[:2] == ("docker", "info"):
            return _ok("daemon-owned\n")
        if call[:3] == ("docker", "network", "inspect"):
            network_id = call[-1]
            return _ok(f"{network_id}|{cluster.network_name}|{cluster.name}\n")
        if call[:2] == ("docker", "inspect"):
            node_id = call[-1]
            owner = node_cluster or cluster.name
            return _ok(f"{node_id}|{KIND_NODE_IMAGE}|{owner}\n")
        return _ok()

    return RecordingRunner(respond)


# Requirement: a name collision must stop setup before a network or cluster is created.
def test_create_refuses_existing_cluster_name_before_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = RecordingRunner(lambda _call: _ok("conductor-kb-owned\n"))
    cluster = _cluster(tmp_path, runner, "conductor-kb-owned")
    monkeypatch.setattr(cluster, "_verify_host", lambda: None)

    def forbidden_mutation() -> None:
        raise AssertionError("network creation was attempted for an existing cluster")

    monkeypatch.setattr(cluster, "_create_network", forbidden_mutation)

    with pytest.raises(KindSafetyError, match="already exists"):
        cluster.create()

    assert runner.calls == [("kind", "get", "clusters")]


@pytest.mark.parametrize(
    ("server", "context_name", "current_context", "insecure"),
    [
        (_FOREIGN_SERVER, None, None, False),
        (_LOOPBACK_SERVER.replace("https", "http"), None, None, False),
        (_LOOPBACK_SERVER, "kind-foreign", None, False),
        (_LOOPBACK_SERVER, None, "kind-foreign", False),
        (_LOOPBACK_SERVER, None, None, True),
    ],
)
# Requirement: only the named kind context on an authenticated HTTPS loopback is trusted.
def test_kubeconfig_rejects_foreign_or_ambiguous_targets(
    tmp_path: Path,
    server: str,
    context_name: str | None,
    current_context: str | None,
    insecure: bool,
) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    _write_kubeconfig(
        cluster,
        server=server,
        context_name=context_name,
        current_context=current_context,
        insecure=insecure,
    )

    with pytest.raises(KindSafetyError):
        cluster._validate_kubeconfig()


@pytest.mark.parametrize(
    "user_payload",
    [
        {
            "client-certificate-data": "c3ludGhldGlj",
            "client-key-data": "c3ludGhldGlj",
            "exec": {"command": "false"},
        },
        {
            "client-certificate-data": "c3ludGhldGlj",
            "client-key-data": "c3ludGhldGlj",
            "client-key": "/foreign/key",
        },
    ],
)
# Requirement: kubeconfig data must never authorize credential plugins or foreign key paths.
def test_kubeconfig_rejects_external_credential_behavior(
    tmp_path: Path, user_payload: dict[str, str | dict[str, str]]
) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    _write_kubeconfig(cluster, user_payload=user_payload)

    with pytest.raises(KindSafetyError, match="kubeconfig"):
        cluster._validate_kubeconfig()


# Requirement: a kubeconfig proxy is an external target and must remain inert.
def test_kubeconfig_rejects_proxy(tmp_path: Path) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    _write_kubeconfig(cluster, proxy=True)

    with pytest.raises(KindSafetyError, match="kubeconfig"):
        cluster._validate_kubeconfig()


# Requirement: malformed kubeconfig input must be refused instead of reaching the Kubernetes API.
def test_kubeconfig_rejects_malformed_input(tmp_path: Path) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    cluster.kubeconfig.write_text("{not valid", encoding="utf-8")

    with pytest.raises(KindSafetyError, match="kubeconfig"):
        cluster._validate_kubeconfig()


# Requirement: a valid owned loopback kubeconfig passes without importing or calling an SDK.
def test_kubeconfig_accepts_own_loopback_context(tmp_path: Path) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    _write_kubeconfig(cluster)

    cluster._validate_kubeconfig()


# Requirement: an observed cluster UID mismatch forbids every create/delete cleanup operation.
def test_cleanup_refuses_foreign_cluster_uid_without_calling_docker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = RecordingRunner(lambda _call: _ok())
    cluster = _cluster(tmp_path, runner, "conductor-kb-owned")
    cluster._cluster_uid = "owned-uid"
    cluster._node_ids = ("owned-node",)
    cluster._network_id = "owned-network"
    monkeypatch.setattr(cluster, "_read_cluster_uid", lambda: "foreign-uid")

    with pytest.raises(KindSafetyError, match="identity"):
        cluster.cleanup()

    assert runner.calls == []


@pytest.mark.parametrize("wheels", [[], ["conductor_cli-a.whl", "conductor_cli-b.whl"]])
# Requirement: missing or ambiguous candidates must fail before staging any build inputs.
def test_refuse_uncertain_wheel(tmp_path: Path, wheels: list[str]) -> None:
    dist = tmp_path / "dist"
    dist.mkdir()
    for name in wheels:
        (dist / name).write_bytes(b"wheel")
    with pytest.raises(KindSafetyError, match="wheel"):
        candidate_context(tmp_path)
    assert not (tmp_path / "context").exists()


# Requirement: the stream cluster must schedule only one worker, not the later pair.
def test_stream_topology(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    runner = RecordingRunner(lambda _call: _ok())
    cluster = KindCluster(tmp_path, runner=runner, workers=1)
    monkeypatch.setattr(cluster, "_verify_host", lambda: None)
    monkeypatch.setattr(cluster, "_create_network", lambda: None)
    with pytest.raises(KindSafetyError, match="nodes"):
        cluster.create()
    from ruamel.yaml import YAML

    assert YAML(typ="safe").load(cluster.kind_config)["nodes"] == [
        {"role": "control-plane"},
        {"role": "worker"},
    ]


@pytest.mark.parametrize("substitute,extra_tag", [(False, False), (True, False), (False, True)])
# Requirement: a failed build may leave a tag; only a verified full image ID may be removed.
# Requirement: a substituted ID or an extra tag on the last image blocks all removals.
def test_partial_image_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, substitute: bool, extra_tag: bool
) -> None:
    built: dict[str, str] = {}
    removed: list[str] = []
    replaced = False

    def respond(call: tuple[str, ...]) -> CommandResult:
        nonlocal replaced
        if call[:2] == ("uv", "build"):
            (Path(call[-1]) / "conductor_cli-test.whl").write_bytes(b"candidate")
        elif call[:2] == ("docker", "build"):
            tag = call[call.index("-t") + 1]
            built[tag] = "sha256:" + ("a" if not built else "b") * 64
            if len(built) == 2:
                replaced = substitute
                return CommandResult(1, "success", "")
        elif call[:3] == ("docker", "image", "ls"):
            return _ok(built.get(call[-1], ""))
        elif call[:3] == ("docker", "image", "inspect"):
            if "--format" in call:
                return CommandResult(1, "", "template execution failed")
            tag = call[-1]
            identity = built[tag]
            if replaced and identity.endswith("a"):
                identity = identity[:-1] + "c"
            tags = [tag, "foreign:latest"] if extra_tag and identity.endswith("b") else [tag]
            labels = {"io.conductor.kind.cluster": cluster.name, "omo.temporary": "true"}
            return _ok(
                json.dumps([{"Id": identity, "Config": {"Labels": labels}, "RepoTags": tags}])
            )
        elif call[:3] == ("docker", "image", "rm"):
            removed.append(call[-1])
        else:
            raise AssertionError(call)
        return _ok()

    cluster = KindCluster(tmp_path, runner=RecordingRunner(respond))
    monkeypatch.setattr(cluster, "verify_active", lambda: None)
    with (
        pytest.raises(KindSafetyError, match="ownership" if substitute or extra_tag else "exit 1"),
        staged_images(cluster),
    ):
        pytest.fail("A failed build reached the caller")
    assert len(built) == 2
    assert sorted(removed) == ([] if substitute or extra_tag else sorted(built.values()))


# Requirement: additional admin entries cannot become an ambiguous application target.
def test_refuse_additional_cluster(tmp_path: Path) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    _write_kubeconfig(cluster)
    config = json.loads(cluster.kubeconfig.read_text())
    config["clusters"].append({**config["clusters"][0], "name": "unrelated"})
    cluster.kubeconfig.write_text(json.dumps(config))
    with pytest.raises(KindSafetyError, match="exclusive"):
        cluster._validate_kubeconfig()


# Requirement: a same-name Docker object with foreign ownership must not be removed.
def test_cleanup_refuses_foreign_node_name_before_removal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    runner = _cleanup_runner(cluster, node_cluster="conductor-kb-foreign")
    cluster._runner = runner
    cluster._cluster_uid = "owned-uid"
    cluster._node_ids = ("owned-node",)
    monkeypatch.setattr(cluster, "_read_cluster_uid", lambda: "owned-uid")

    with pytest.raises(KindSafetyError, match="ownership"):
        cluster.cleanup()

    assert not any(call[:2] == ("docker", "rm") for call in runner.calls)
    assert not any(call[:3] == ("docker", "network", "rm") for call in runner.calls)


# Requirement: cleanup uses only verified immutable IDs and repeated cleanup does no work.
def test_cleanup_removes_verified_owned_ids_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cluster = _cluster(tmp_path, RecordingRunner(lambda _call: _ok()), "conductor-kb-owned")
    runner = _cleanup_runner(cluster)
    cluster._runner = runner
    cluster._cluster_uid = "owned-uid"
    cluster._daemon_id = "daemon-owned"
    cluster._node_ids = ("node-a", "node-b")
    cluster._network_id = "network-owned"
    monkeypatch.setattr(cluster, "_read_cluster_uid", lambda: "owned-uid")

    cluster.cleanup()
    calls_after_first_cleanup = list(runner.calls)
    cluster.cleanup()

    assert ["docker", "rm", "-f", "-v", "node-a", "node-b"] in [list(call) for call in runner.calls]
    assert ["docker", "network", "rm", "network-owned"] in [list(call) for call in runner.calls]
    assert runner.calls == calls_after_first_cleanup
    assert not any(call[:2] == ("kind", "delete") for call in runner.calls)


@pytest.mark.parametrize(
    ("create_fails", "expected_nodes"),
    [
        (False, tuple(character * 64 for character in "abc")),
        (True, ("a" * 64,)),
    ],
    ids=["success", "partial-create"],
)
# Requirement: the real fixture must clean up full owned IDs after short `docker ps` output.
def test_kind_cluster_cleans_full_ids_after_short_docker_ps(
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
    create_fails: bool,
    expected_nodes: tuple[str, ...],
) -> None:
    network_id = "d" * 64
    runners: list[RecordingRunner] = []
    clusters: list[KindCluster] = []

    def respond(call: tuple[str, ...]) -> CommandResult:
        cluster = clusters[0]
        if call[:2] == ("docker", "info"):
            return _ok("daemon-owned\n")
        if call[:3] == ("kind", "get", "clusters"):
            return _ok()
        if call[:3] == ("docker", "network", "create"):
            return _ok(f"{network_id}\n")
        if call[:3] == ("docker", "network", "inspect"):
            return _ok(f"{network_id}|{cluster.network_name}|{cluster.name}\n")
        if call[:3] == ("kind", "create", "cluster"):
            if create_fails:
                return CommandResult(
                    returncode=1,
                    stdout="cluster created successfully",
                    stderr="synthetic create failure",
                )
            _write_kubeconfig(cluster)
            return _ok()
        if call[:2] == ("docker", "ps"):
            nodes = [node if "--no-trunc" in call else node[:12] for node in expected_nodes]
            return _ok("\n".join(nodes) + "\n")
        if call[:2] == ("docker", "inspect"):
            full_id = next(node for node in expected_nodes if node.startswith(call[-1]))
            return _ok(f"{full_id}|{KIND_NODE_IMAGE}|{cluster.name}\n")
        if call[:2] == ("docker", "exec"):
            return _ok(f"{platform.machine()}\n")
        if call[:2] == ("docker", "rm") or call[:3] == ("docker", "network", "rm"):
            return _ok()
        raise AssertionError(call)

    def make_cluster(root: Path, runner: object) -> KindCluster:
        del runner
        recording_runner = RecordingRunner(respond)
        cluster = KindCluster(root, runner=recording_runner, name="conductor-kb-owned")
        runners.append(recording_runner)
        clusters.append(cluster)
        return cluster

    def verify_host(cluster: KindCluster) -> None:
        cluster._daemon_id = "daemon-owned"

    def create_namespace(cluster: KindCluster) -> None:
        cluster._namespace_uid = "namespace-owned"

    monkeypatch.setattr(KindCluster, "_verify_host", verify_host)
    monkeypatch.setattr(KindCluster, "_read_cluster_uid", lambda _cluster: "cluster-owned")
    monkeypatch.setattr(KindCluster, "_create_namespace", create_namespace)
    monkeypatch.setattr(test_kubernetes_integration, "KindCluster", make_cluster)
    fixture_factory = inspect.unwrap(test_kubernetes_integration.kind_cluster)
    fixture = fixture_factory(tmp_path_factory)

    if create_fails:
        with pytest.raises(KindSafetyError, match="exit 1"):
            next(fixture)
    else:
        assert next(fixture) is clusters[0]
        fixture.close()

    cluster = clusters[0]
    runner = runners[0]
    assert cluster._node_ids == expected_nodes
    assert [call for call in runner.calls if call[:2] == ("docker", "ps")] == [
        (
            "docker",
            "ps",
            "-aq",
            "--no-trunc",
            "--filter",
            "label=io.x-k8s.kind.cluster=conductor-kb-owned",
        )
    ]
    assert [call for call in runner.calls if call[:2] == ("docker", "rm")] == [
        ("docker", "rm", "-f", "-v", *expected_nodes)
    ]
    assert [call for call in runner.calls if call[:3] == ("docker", "network", "rm")] == [
        ("docker", "network", "rm", network_id)
    ]
    calls_after_teardown = list(runner.calls)
    cluster.cleanup()
    assert runner.calls == calls_after_teardown


# Requirement: a stale or substituted kind binary is rejected before any CLI or daemon operation.
def test_host_preflight_rejects_wrong_kind_binary_hash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    runner = RecordingRunner(lambda _call: _ok())
    cluster = _cluster(tmp_path, runner, "conductor-kb-owned")
    binary = tmp_path / "kind"
    binary.write_bytes(b"not the pinned kind release")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr("platform.machine", lambda: "x86_64")
    monkeypatch.setattr("shutil.which", lambda _name: str(binary))

    with pytest.raises(KindSafetyError, match="SHA-256"):
        cluster._verify_host()

    assert runner.calls == []
