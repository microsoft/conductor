"""Bind a Kubernetes client to one explicit, verified CLI target."""

from __future__ import annotations

import base64
import json
import os
from asyncio import timeout
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from ruamel.yaml import YAML
from ruamel.yaml.error import YAMLError

import conductor.execution.kubernetes_client as kc
from conductor import install_hint
from conductor.digest import canonical_json_digest
from conductor.execution.errors import ExecutionSpecError
from conductor.execution.kubernetes_stream import V5

if TYPE_CHECKING:
    from httpx import AsyncClient
    from httpx_ws import AsyncWebSocketSession
    from kr8s.asyncio import Api


def _target(server: str, context: str, namespace: str) -> str:
    return canonical_json_digest(kc.target_fields(server, context, namespace))


def _config(context: str, namespace: str, directory: Path | None = None) -> str:
    """Resolve locally; optionally freeze just the chosen records for kr8s."""
    try:
        path = os.environ.get("KUBECONFIG", "~/.kube/config")
        if not path.strip() or os.pathsep in path:
            raise ExecutionSpecError("Expected one kubeconfig file")
        source = Path(path).expanduser().absolute()
        config = YAML(typ="safe").load(source.read_bytes())

        def select(kind: str, name: str) -> dict[str, str]:
            if not isinstance(name, str) or not name.strip():
                raise ExecutionSpecError("Missing kubeconfig reference")
            (entry,) = [row for row in config[kind + "s"] if row["name"] == name]
            config[kind + "s"] = [entry]
            return entry[kind]

        chosen = select("context", context)
        cluster = select("cluster", chosen["cluster"])
        if cluster.get("insecure-skip-tls-verify", False) is not False:
            raise ExecutionSpecError("Kubernetes requires TLS verification")
        target = _target(cluster["server"], context, namespace)
        if directory is not None:
            user = select("user", chosen["user"])
            # kr8s writes inline certificates with delete=False, even on auth
            # failure. Own their paths before starting the SDK.
            if "exec" in user:
                raise ExecutionSpecError("Dynamic Kubernetes credential plugins are unsupported")
            for record, key in (
                (cluster, "certificate-authority"),
                (user, "client-key"),
                (user, "client-certificate"),
            ):
                if data := record.pop(key + "-data", None):
                    dest = directory / key
                    raw = data.encode() if "-----" in data else base64.b64decode(data)
                    _ = dest.write_bytes(raw)
                    record[key] = str(dest)
                elif key in record:
                    record[key] = str(source.parent / record[key])
            snapshot = {key: config[key] for key in ("contexts", "clusters", "users")}
            _ = (directory / "config").write_text(json.dumps(snapshot), encoding="ascii")
        return target
    except ExecutionSpecError:
        raise
    except (OSError, YAMLError, LookupError, TypeError, ValueError, AttributeError, RuntimeError):
        raise ExecutionSpecError("Cannot resolve the named Kubernetes target") from None


def local_target(context: str, namespace: str) -> str:
    """Compute checkpoint identity without importing the SDK or authenticating."""
    return _config(context, namespace)


async def connect(context: str, namespace: str) -> kc.KubernetesClient:
    """Use a unique cache key and pin the authenticated session for its lifetime."""
    if any(find_spec(name) is None for name in ("kr8s", "httpx_ws")):
        raise ExecutionSpecError(
            f"Install Kubernetes: {install_hint.install_command('kubernetes')}"
        )
    import kr8s.asyncio

    try:
        with TemporaryDirectory() as tmp:
            target = _config(context, namespace, Path(tmp))
            async with timeout(30):
                api = await kr8s.asyncio.api(
                    context=context,
                    namespace=namespace,
                    kubeconfig=str(Path(tmp) / "config"),
                    serviceaccount="",
                )
            # kr8s 0.20 opens this during /version; it has no public close method.
            session = api._session
            if session is None:
                raise kc.ApiError("Missing Kubernetes session")
            session.follow_redirects = False
            client = _Client(api, session, namespace, target)
            try:
                client.check()
            except (kc.ApiError, ValueError):
                await session.aclose()
                raise
            return client
    except ExecutionSpecError:
        raise
    except Exception:
        # SDK exceptions can carry entire credentials, server responses or URLs.
        raise kc.ApiError("Kubernetes authentication failed") from None


@dataclass(frozen=True, slots=True, repr=False)
class _Socket:
    ws: AsyncWebSocketSession

    async def receive(self) -> bytes | None:
        from httpx_ws import WebSocketDisconnect

        try:
            return await self.ws.receive_bytes()
        except WebSocketDisconnect as exc:
            if exc.code == 1000:
                return None
            raise kc.ApiError("Kubernetes exec disconnected") from None
        except Exception:
            raise kc.ApiError("Kubernetes exec read failed") from None

    async def send(self, message: bytes) -> None:
        try:
            await self.ws.send_bytes(message)
        except Exception:
            raise kc.ApiError("Kubernetes exec write failed") from None


@dataclass(frozen=True, slots=True, repr=False)
class _Client:
    api: Api
    session: AsyncClient
    namespace: str
    target: str

    def check(self) -> None:
        auth = self.api.auth
        if (
            self.session.is_closed
            or self.api._session is not self.session
            or auth.namespace != self.namespace
            or any(
                _target(server, auth.active_context, self.namespace) != self.target
                for server in (auth.server, str(self.session.base_url))
            )
        ):
            raise kc.ApiError("Kubernetes target changed")

    async def aclose(self) -> None:
        await self.session.aclose()

    async def _request(
        self,
        method: str,
        path: str,
        body: kc.Document | Sequence[kc.Document] | None = None,
        token: str = "",
    ) -> kc.Document:
        self.check()
        # call_api can reauthenticate and replay even a POST on 403 or TLS error.
        error = kc.ApiError if method == "GET" else kc.UncertainWrite
        headers = {"Content-Type": "application/json-patch+json"} if method == "PATCH" else {}
        sni = self.api.auth.tls_server_name
        try:
            async with timeout(30):
                response = await self.session.request(
                    method,
                    f"api/v1/namespaces/{self.namespace}/{path}",
                    json=body,
                    params={"continue": token} if token else {},
                    headers=headers,
                    extensions={"sni_hostname": sni} if sni else {},
                    follow_redirects=False,
                )
            if response.status_code in (401, 403):
                raise kc.Forbidden("Kubernetes access denied")
            if response.status_code == 409:
                raise kc.Conflict("Kubernetes write conflict")
            result = response.json()
            if (
                response.status_code == 404
                and result.get("reason") == "NotFound"
                and result.get("status") == "Failure"
            ):
                raise kc.NotFound("Kubernetes resource not found")
            if not response.is_success or not isinstance(result, dict):
                raise error("Invalid Kubernetes response")
            return result
        except kc.ApiError:
            raise
        except Exception:
            raise error("Kubernetes request failed") from None

    async def get(self, resource: kc.Resource, name: str) -> kc.Document:
        return await self._request("GET", kc.resource_path(resource, name))

    async def create(self, resource: kc.Resource, body: kc.Document) -> kc.Document:
        match body:
            case {"metadata": {"name": str() as name}}:
                _ = kc.resource_path(resource, name)
            case _:
                raise ExecutionSpecError("Expected a named Kubernetes resource")
        return await self._request("POST", resource, body)

    async def patch(
        self, resource: kc.Resource, name: str, changes: Sequence[kc.Document]
    ) -> kc.Document:
        return await self._request("PATCH", kc.resource_path(resource, name), changes)

    async def delete(
        self, resource: kc.Resource, name: str, *, uid: str, resource_version: str | None = None
    ) -> kc.Document:
        if not uid or (resource == "persistentvolumeclaims" and not resource_version):
            raise ExecutionSpecError("Missing Kubernetes deletion precondition")
        conditions = {"uid": uid}
        if resource_version:
            conditions["resourceVersion"] = resource_version
        return await self._request(
            "DELETE", kc.resource_path(resource, name), {"preconditions": conditions}
        )

    async def list_pods(self) -> list[kc.Document]:
        pods: list[kc.Document] = []
        seen: set[str] = set()
        token = ""
        while True:
            page = await self._request("GET", "pods", token=token)
            match page:
                case {"metadata": dict() as metadata, "items": list() as items} if all(
                    isinstance(item, dict) for item in items
                ):
                    pods.extend(items)
                    token = metadata.get("continue", "")
                    if token == "":
                        return pods
                    if isinstance(token, str) and token not in seen:
                        seen.add(token)
                        continue
            raise kc.ApiError("Incomplete Kubernetes inventory")

    @asynccontextmanager
    async def exec(self, request: kc.Exec) -> AsyncGenerator[kc.Socket]:
        from httpx_ws import WebSocketUpgradeError

        self.check()
        params = [("command", arg) for arg in request.command]
        params.extend([("container", kc.resource_name(request.container)), ("tty", "false")])
        params.extend((key, "true") for key in ("stdin", "stdout", "stderr"))
        try:
            async with self.api.open_websocket(
                namespace=self.namespace,
                url=f"pods/{kc.resource_name(request.pod)}/exec",
                params=params,
                subprotocols=[V5],
                follow_redirects=False,
            ) as ws:
                if ws.subprotocol != V5:
                    raise kc.ApiError("Kubernetes exec requires v5")
                yield _Socket(ws)
        except WebSocketUpgradeError as exc:
            if exc.response.status_code in (401, 403):
                raise kc.Forbidden("Kubernetes exec denied") from None
            raise kc.ApiError("Kubernetes exec rejected") from None
        except Exception:
            raise kc.ApiError("Kubernetes exec failed") from None
