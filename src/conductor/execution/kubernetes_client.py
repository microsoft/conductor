"""Namespaced Kubernetes operations used by a single workspace owner."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Literal, Protocol
from urllib.parse import urlsplit

from conductor.execution.errors import ExecutionSpecError

type Resource = Literal["pods", "persistentvolumeclaims"]
type Document = Mapping[str, object]


class ApiError(OSError):
    """A sanitized control-plane failure, never a command exit code."""


class NotFound(ApiError):
    """The named object was absent."""


class Forbidden(ApiError):
    """The API denied access."""


class Conflict(ApiError):
    """The name or conditional write conflicted."""


class UncertainWrite(ApiError):
    """A mutation may have taken effect. Never retry implicitly."""


def resource_name(value: str) -> str:
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?", value):
        raise ExecutionSpecError("Invalid Kubernetes resource name")
    return value


def target_fields(server: str, context: str, namespace: str) -> Document:
    """Canonical identity fields shared by offline and authenticated discovery."""
    url = urlsplit(server)
    if (
        url.scheme != "https"
        or not url.hostname
        or url.port == 0
        or not re.fullmatch(r"(?:[a-zA-Z0-9.-]+|\[[0-9A-Fa-f:.]+\])(?::[0-9]+)?", url.netloc)
        or re.search(r"[\x00-\x20\\@?#%]", server)
        or set(url.path.split("/")) & {".", ".."}
        or "//" in url.path
        or not context.strip()
    ):
        raise ExecutionSpecError("Expected an unambiguous HTTPS Kubernetes endpoint")
    return {
        "host": url.hostname,
        "port": url.port or 443,
        "path": url.path.removesuffix("/"),
        "context": context,
        "namespace": resource_name(namespace),
    }


def resource_path(resource: Resource, name: str) -> str:
    """Refuse other endpoints even when called from untyped code."""
    if resource not in ("pods", "persistentvolumeclaims"):
        raise ExecutionSpecError("Unsupported Kubernetes resource")
    return f"{resource}/{resource_name(name)}"


@dataclass(frozen=True, slots=True)
class Exec:
    """Only infrastructure commands belong here, never the step's argv."""

    pod: str
    container: str
    command: tuple[str, ...]


class Socket(Protocol):
    """One negotiated v5 session. Fail with OSError, never reconnect."""

    async def send(self, message: bytes) -> None: ...
    async def receive(self) -> bytes | None:
        """Return one complete binary message; None only on normal peer close."""
        ...


type Connection = AbstractAsyncContextManager[Socket]


class KubernetesClient(Protocol):
    @property
    def target(self) -> str: ...
    async def get(self, resource: Resource, name: str) -> Document: ...
    async def create(self, resource: Resource, body: Document) -> Document: ...
    async def patch(
        self, resource: Resource, name: str, changes: Sequence[Document]
    ) -> Document: ...
    async def delete(
        self, resource: Resource, name: str, *, uid: str, resource_version: str | None = None
    ) -> Document: ...
    async def list_pods(self) -> list[Document]: ...
    def exec(self, request: Exec) -> Connection: ...
    async def aclose(self) -> None: ...


type ClientFactory = Callable[[str, str], Awaitable[KubernetesClient]]
