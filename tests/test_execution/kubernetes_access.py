"""Namespaced identities for the disposable kind integration fixtures."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Literal, assert_never

import anyio

from tests.test_execution.kubernetes_kind import KindCluster, KindSafetyError

type Access = Literal["stream", "workspace", "no_pvc_create", "no_exec"]


async def prepare_application(
    cluster: KindCluster, access: Access = "workspace", *, identity: str | None = None
) -> Path:
    """Issue one named, namespace-only identity for the selected fixture."""
    import kr8s

    target = cluster._validate_kubeconfig()
    if cluster._cleaned or not cluster._namespace_uid or not cluster._cluster_uid:
        raise KindSafetyError("An active kind namespace is required")
    with anyio.fail_after(60):
        api = await kr8s.asyncio.api(
            kubeconfig=str(cluster.kubeconfig),
            context=f"kind-{cluster.name}",
            namespace=cluster.namespace,
            serviceaccount="",
        )
        for name, uid in (
            ("kube-system", cluster._cluster_uid),
            (cluster.namespace, cluster._namespace_uid),
        ):
            async with api.call_api(url=f"namespaces/{name}") as response:
                if response.json()["metadata"]["uid"] != uid:
                    raise KindSafetyError("Refusing application setup after UID mismatch")
        rbac = "rbac.authorization.k8s.io"
        # Keep pytest IDs stable while using DNS-compatible names throughout RBAC.
        identity = identity or access.replace("_", "-")
        metadata = {"name": identity, "namespace": cluster.namespace}
        account = {"kind": "ServiceAccount", **metadata}
        pods = {
            "apiGroups": [""],
            "resources": ["pods"],
            "verbs": ["create", "get", "list", "delete"],
        }
        execute = {
            "apiGroups": [""],
            "resources": ["pods/exec"],
            "verbs": ["get", "create"],
        }
        claims = {
            "apiGroups": [""],
            "resources": ["persistentvolumeclaims"],
            "verbs": ["create", "get", "patch", "delete"],
        }
        match access:
            case "stream":
                rules = [pods, execute]
            case "workspace":
                rules = [pods, execute, claims]
            case "no_pvc_create":
                rules = [pods, execute, {**claims, "verbs": ["get", "patch", "delete"]}]
            case "no_exec":
                rules = [pods, claims]
            case unreachable:
                assert_never(unreachable)
        binding = {
            "roleRef": {"apiGroup": rbac, "kind": "Role", "name": identity},
            "subjects": [account],
        }
        for version, kind, body in (
            ("v1", "ServiceAccount", {"automountServiceAccountToken": False}),
            (f"{rbac}/v1", "Role", {"rules": rules}),
            (f"{rbac}/v1", "RoleBinding", binding),
        ):
            async with api.call_api(
                "POST",
                version=version,
                namespace=cluster.namespace,
                url=kind.lower() + "s",
                json={"apiVersion": version, "kind": kind, "metadata": metadata, **body},
            ) as response:
                response.raise_for_status()
        async with api.call_api(
            "POST",
            namespace=cluster.namespace,
            url=f"serviceaccounts/{identity}/token",
            json={
                "apiVersion": "authentication.k8s.io/v1",
                "kind": "TokenRequest",
                "spec": {"expirationSeconds": 3600},
            },
        ) as response:
            token = response.json()["status"]["token"]
    if not isinstance(token, str) or not token.strip():
        raise KindSafetyError("No application token was issued")
    context = {"cluster": cluster.name, "namespace": cluster.namespace, "user": identity}
    config = {
        "apiVersion": "v1",
        "kind": "Config",
        "clusters": [
            {
                "name": cluster.name,
                "cluster": target.model_dump(by_alias=True, exclude_defaults=True),
            }
        ],
        "contexts": [{"name": cluster.app_context, "context": context}],
        "current-context": cluster.app_context,
        "users": [{"name": identity, "user": {"token": token}}],
    }
    path = cluster.app_kubeconfig if identity == "workspace" else cluster.root / f"{identity}.yaml"
    with open(
        path,
        "x",
        encoding="utf-8",
        opener=lambda name, flags: os.open(name, flags, 0o600),
    ) as stream:
        json.dump(config, stream)
    return path
