"""Namespaced resource ownership for a single Kubernetes workspace issuance."""

from __future__ import annotations

import json
import re
from asyncio import (
    CancelledError,
    Task,
    create_task,
    current_task,
    get_running_loop,
    sleep,
    timeout_at,
)
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from hashlib import sha256
from typing import Final
from uuid import uuid4

from conductor.execution import kubernetes_client as api
from conductor.execution.admission import WorkspaceAdmission
from conductor.execution.errors import ExecutionSpecError, WorkspaceAttachError
from conductor.execution.kubernetes_pod import (
    is_document,
    ready_container,
    script_pod,
    workspace_pod,
)
from conductor.execution.types import CommandSpec, RunSpec, WorkspaceIdentity, WorkspaceLease

PVC: Final = "persistentvolumeclaims"
OWNER: Final = "io.conductor.owner"
STATE: Final = "io.conductor.state"
PUBLICATION: Final = "io.conductor.publication"
STAGED: Final = "io.conductor.staged"
MANUAL: Final = (
    "Kubernetes workspace unconfirmed; verify ownership, requests and Pod termination "
    "manually before reuse."
)


def reservation_name(run_id: str) -> str:
    """Derive a discovery key, never authority, from the exact root identifier."""
    return "conductor-ws-r-" + sha256(run_id.encode()).hexdigest()[:40]


def require(condition: bool) -> None:
    if not condition:
        raise WorkspaceAttachError(MANUAL)


def document(value: object) -> api.Document:
    if not is_document(value):
        raise WorkspaceAttachError(MANUAL)
    return value


def text(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise WorkspaceAttachError(MANUAL)
    return value


def quantity(value: object) -> int:
    """Compare binary quantities by exact bytes, including API canonicalization."""
    match = re.fullmatch(r"([0-9]+)(Ki|Mi|Gi|Ti|Pi|Ei)?", text(value))
    if not match:
        raise WorkspaceAttachError(MANUAL)
    amount = int(match[1]) << (10 * ("", "Ki", "Mi", "Gi", "Ti", "Pi", "Ei").index(match[2] or ""))
    require(amount > 0)
    return amount


def check_cancellation() -> None:
    """An adapter returning from a cancelled await must not reopen admission."""
    task = current_task()
    if task is not None and task.cancelling():
        raise CancelledError


def now() -> float:
    return get_running_loop().time()


def _unique(items: list[tuple[str, object]]) -> api.Document:
    fields = dict(items)
    require(len(fields) == len(items))
    return fields


class Workspace:
    """Keep the live UID and generation separate from checkpoint data."""

    def __init__(
        self, run: RunSpec, client: api.KubernetesClient, gate: WorkspaceAdmission
    ) -> None:
        if run.kubernetes is None or run.bundle is None:
            raise ExecutionSpecError("Expected Kubernetes target and workspace bundle")
        self.options = run.kubernetes
        require(bool(re.fullmatch(r"0*[1-9][0-9]*(Mi|Gi|Ti)", self.options.workspace_size)))
        require(self.options.access_mode in ("ReadWriteOnce", "ReadWriteMany"))
        require(self.options.storage_class is None or bool(self.options.storage_class.strip()))
        self.bundle = run.bundle
        self.run_id = run.run_id
        self.policy = run.workspace_persistence or "ephemeral"
        self.retained = run.workspace_persistence is not None
        self.client = client
        self.admission = gate
        self.target = client.target
        self.name = (
            reservation_name(run.run_id) if self.retained else "conductor-ws-e-" + uuid4().hex
        )
        self.uid = ""
        self.incarnation = uuid4().hex
        self.owner = uuid4().hex
        self.previous: str | None = None
        self.uncertain = False
        self.closing = False
        self.node: str | None = None
        self.published = False
        self.virgin = True
        self.verified_version = ""
        self.revoked = False

    def check(self, *, cleanup: bool = False) -> None:
        check_cancellation()
        if self.admission.check_target:
            try:
                self.admission.check_target(self.target)
            except (OSError, RuntimeError, ValueError):
                raise WorkspaceAttachError(MANUAL) from None
        require(not self.revoked and self.admission.open and self.client.target == self.target)
        if not cleanup:
            require(not self.closing and not self.uncertain and not self.admission.lost)

    @asynccontextmanager
    async def control(self, *, cleanup: bool = False) -> AsyncIterator[None]:
        """One API call: at most 30 seconds, never beyond the root deadline."""
        self.check(cleanup=cleanup)
        end = now() + 30
        if self.admission.deadline is not None:
            end = min(end, self.admission.deadline)
        async with timeout_at(end):
            yield
            check_cancellation()
        require(now() < end)
        self.check(cleanup=cleanup)

    @asynccontextmanager
    async def write(
        self, *, cleanup: bool = False, reservation: bool = False
    ) -> AsyncIterator[None]:
        """Count sent writes through receipt validation; absence is not a receipt."""
        gate = self.admission
        self.check(cleanup=cleanup)
        gate.writes += 1
        confirmed = False
        try:
            if reservation and gate.begin_create:
                gate.begin_create(self.target, self.name)
            refused = None
            async with self.control(cleanup=cleanup):
                try:
                    yield
                except (api.Forbidden, api.Conflict) as exc:
                    refused = exc
            # A buffered or cancellation-resistant reply can arrive past the
            # deadline without giving the loop's timer a chance to fire.
            if reservation and gate.confirm_create:
                gate.confirm_create()
            confirmed = True
            if refused is not None:
                raise refused
        finally:
            gate.finish(confirmed)

    def metadata(self, name: str, role: str, attempt: str | None = None) -> api.Document:
        annotations = {
            "io.conductor.run_id": self.run_id,
            "io.conductor.incarnation": self.incarnation,
            "io.conductor.retention": self.policy,
            OWNER: self.owner,
            STATE: "active",
        }
        if role == "workspace":
            annotations[PUBLICATION] = "new"
        if attempt:
            annotations["io.conductor.attempt_id"] = attempt
        return {
            "name": name,
            "namespace": self.options.namespace,
            "labels": {"io.conductor.managed": "true", "io.conductor.role": role},
            "annotations": annotations,
        }

    def validate(self, claim: api.Document, *, idle: bool = False) -> api.Document:
        meta = document(claim.get("metadata"))
        expected = self.metadata(self.name, "workspace")
        require(claim.get("kind") == "PersistentVolumeClaim" and not meta.get("deletionTimestamp"))
        require(meta.get("name") == self.name and meta.get("namespace") == self.options.namespace)
        require(not self.uid or meta.get("uid") == self.uid)
        text(meta.get("resourceVersion"))
        require(document(expected["labels"]).items() <= document(meta.get("labels")).items())
        annotations = document(meta.get("annotations"))
        wanted = dict(document(expected["annotations"]))
        wanted.pop(PUBLICATION)
        if idle:
            wanted.update({STATE: "idle", OWNER: self.previous or text(annotations.get(OWNER))})
        require(wanted.items() <= annotations.items())
        spec = document(claim.get("spec"))
        require(
            spec.get("accessModes") == [self.options.access_mode]
            and spec.get("volumeMode") == "Filesystem"
        )
        if self.options.storage_class is not None:
            require(spec.get("storageClassName") == self.options.storage_class)
        resources = document(spec.get("resources"))
        require(
            quantity(document(resources.get("requests")).get("storage"))
            == quantity(self.options.workspace_size)
        )
        status = document(claim.get("status", {}))
        require(status.get("phase") in (None, "Pending", "Bound"))
        if self.published or STAGED in annotations:
            require(annotations.get(STAGED) == self.bundle.staging_digest)
        return meta

    async def create(self) -> None:
        spec: dict[str, object] = {
            "accessModes": [self.options.access_mode],
            "volumeMode": "Filesystem",
            "resources": {"requests": {"storage": self.options.workspace_size}},
        }
        if self.options.storage_class is not None:
            spec["storageClassName"] = self.options.storage_class
        body = {
            "apiVersion": "v1",
            "kind": "PersistentVolumeClaim",
            "spec": spec,
            "metadata": self.metadata(self.name, "workspace"),
        }
        if self.retained:
            async with self.control():
                try:
                    await self.client.get(PVC, self.name)
                except api.NotFound:
                    pass  # Only an authoritative absence permits the single reservation attempt.
                else:
                    raise WorkspaceAttachError(MANUAL)
        async with self.write(reservation=self.retained):
            claim = await self.client.create(PVC, body)
            meta = self.validate(claim)
            annotations = document(meta["annotations"])
            require(annotations.get(PUBLICATION) == "new" and STAGED not in annotations)
            self.uid = text(meta.get("uid"))

    def location(self) -> api.Document:
        return {
            "v": 1,
            "target": self.target,
            "namespace": self.options.namespace,
            "pvc": self.name,
            "uid": self.uid,
        }

    def issue(self) -> WorkspaceLease:
        location = json.dumps(self.location(), separators=(",", ":"))
        return WorkspaceLease(self.run_id, "kubernetes", self.incarnation, location)

    async def current(self, *, cleanup: bool = False, bound: bool = False) -> api.Document:
        async with self.control(cleanup=cleanup):
            claim = await self.client.get(PVC, self.name)
        try:
            if bound:
                require(document(claim.get("status")).get("phase") == "Bound")
            meta = self.validate(claim, idle=self.previous is not None)
            if self.virgin and not self.published:
                annotations = document(meta["annotations"])
                require(annotations.get(PUBLICATION) == "new" and STAGED not in annotations)
            return meta
        except WorkspaceAttachError:
            self.uncertain = True
            raise

    async def inventory(self, *, cleanup: bool = False) -> None:
        async with self.control(cleanup=cleanup):
            pods = await self.client.list_pods()
        for pod in pods:
            volumes = document(pod.get("spec")).get("volumes", [])
            if not isinstance(volumes, list):
                raise WorkspaceAttachError(MANUAL)
            for volume in volumes:
                item = document(volume)
                if "persistentVolumeClaim" in item:
                    claim = document(item["persistentVolumeClaim"])
                    require(text(claim.get("claimName")) != self.name)

    async def attach(self, identity: WorkspaceIdentity, expect_staged: bool) -> None:
        """Record an idle snapshot, not permission to mutate it."""
        require(
            self.retained and identity.backend == "kubernetes" and identity.lease_id == self.run_id
        )
        require(bool(re.fullmatch("[0-9a-f]{32}", identity.incarnation)))
        self.incarnation = identity.incarnation
        location = document(json.loads(text(identity.location), object_pairs_hook=_unique))
        self.uid = text(location.get("uid"))
        require(type(location.get("v")) is int and location == self.location())
        async with self.control():
            claim = await self.client.get(PVC, self.name)
        meta = self.validate(claim, idle=True)
        annotations = document(meta["annotations"])
        self.previous = text(annotations.get(OWNER))
        self.verified_version = text(meta["resourceVersion"])
        self.published = STAGED in annotations
        # An absent marker proves nothing. Only a never-used issuance is
        # eligible for the receiver's atomic, empty-volume-only first stage.
        self.virgin = (
            not (expect_staged or self.published) and annotations.get(PUBLICATION) == "new"
        )
        await self.inventory()

    async def transition(self, updates: Mapping[str, str], *, cleanup: bool = False) -> None:
        """CAS the exact UID, revision, owner and state in one JSON Patch."""
        meta = await self.current(cleanup=cleanup)
        version = self.verified_version if self.previous else meta["resourceVersion"]
        tests = {
            "uid": self.uid,
            "resourceVersion": version,
            "annotations/" + OWNER: self.previous or self.owner,
            "annotations/" + STATE: "idle" if self.previous else "active",
        }
        changes: list[api.Document] = [
            {"op": "test", "path": "/metadata/" + key, "value": value}
            for key, value in tests.items()
        ]
        changes.extend(
            {"op": "add", "path": "/metadata/annotations/" + key, "value": value}
            for key, value in updates.items()
        )
        async with self.write(cleanup=cleanup):
            result = await self.client.patch(PVC, self.name, changes)
            self.previous = None
            after = self.validate(result, idle=updates.get(STATE) == "idle")
            require(updates.items() <= document(after["annotations"]).items())
            require(document(after["annotations"]).get(OWNER) == self.owner)

    async def activate(self, *, cleanup: bool = False) -> None:
        if self.previous:
            try:
                await self.transition({OWNER: self.owner, STATE: "active"}, cleanup=cleanup)
            except api.Conflict:
                self.revoked = True
                raise
            await self.inventory(cleanup=cleanup)

    async def release(self, retain: bool) -> None:
        require(self.admission.safe and not self.uncertain)
        await self.activate(cleanup=True)
        await self.inventory(cleanup=True)
        if retain and self.retained:
            await self.transition({STATE: "idle"}, cleanup=True)
            return
        meta = await self.current(cleanup=True)
        async with self.write(cleanup=True):
            await self.client.delete(
                PVC, self.name, uid=self.uid, resource_version=text(meta["resourceVersion"])
            )
        while True:
            async with self.control(cleanup=True):
                try:
                    result = await self.client.get(PVC, self.name)
                except api.NotFound:
                    return
                require(document(result.get("metadata")).get("uid") == self.uid)
            await sleep(0.25)


class Pod:
    """One unique POST intent, its validated receipt, and one shared stop task."""

    def __init__(self, workspace: Workspace, role: str, spec: CommandSpec | None = None) -> None:
        self.workspace = workspace
        self.name = "conductor-" + role + "-" + uuid4().hex
        self.container = "script" if spec else "workspace"
        attempt = (spec.attempt_id if spec else None) or uuid4().hex
        self.meta = workspace.metadata(self.name, role, attempt)
        options = workspace.options
        if spec and spec.kubernetes:
            step = spec.kubernetes
            self.body = script_pod(
                name=self.name,
                image=step.image,
                runner_image=options.runner_image,
                pvc=workspace.name,
                node=workspace.node,
                run_as_user=options.run_as_user,
                run_as_group=options.run_as_group,
                requests=step.requests,
                limits=step.limits,
            )
        else:
            self.body = workspace_pod(self.name, workspace.name, options)
        self.body["metadata"] = self.meta
        self.sent = False
        self.uid: str | None = None
        self.container_id: str | None = None
        self.completed = False
        self.stopping: Task[bool] | None = None

    def validate(self, pod: api.Document) -> str:
        meta = document(pod.get("metadata"))
        require(pod.get("kind") == "Pod" and not meta.get("deletionTimestamp"))
        require(document(pod.get("status", {})).get("reason") != "NodeLost")
        require(
            meta.get("name") == self.name
            and meta.get("namespace") == self.workspace.options.namespace
        )
        for field in ("labels", "annotations"):
            require(document(self.meta[field]).items() <= document(meta.get(field)).items())
        uid = text(meta.get("uid"))
        require(self.uid is None or uid == self.uid)
        spec = document(pod.get("spec"))
        volumes = spec.get("volumes")
        require(
            isinstance(volumes, list)
            and any(
                is_document(v)
                and v.get("name") == "workspace"
                and document(v.get("persistentVolumeClaim")).get("claimName") == self.workspace.name
                for v in volumes
            )
        )
        expected = document(self.body["spec"])
        for key in ("containers", "initContainers"):
            actual, requested = spec.get(key, []), expected.get(key, [])
            if not isinstance(actual, list) or not isinstance(requested, list):
                raise WorkspaceAttachError(MANUAL)
            for live, sent in zip(actual, requested, strict=True):
                for field in ("name", "image", "command", "volumeMounts"):
                    require(document(live).get(field) == document(sent).get(field))
        return uid

    async def start(self) -> None:
        ws = self.workspace
        await ws.current()
        async with ws.write():
            self.sent = True
            self.uid = self.validate(await ws.client.create("pods", self.body))
        # WaitForFirstConsumer: bind only after the service Pod exists. All
        # polls share one absolute readiness budget, not 300s per GET.
        end = now() + 300
        async with timeout_at(end):
            while not await self.observe():
                await sleep(0.25)
            require(now() < end)

    async def observe(self) -> bool:
        ws = self.workspace
        async with ws.control():
            pod = await ws.client.get("pods", self.name)
        try:
            self.validate(pod)
        except ValueError:
            ws.uncertain = True
            raise
        container = ready_container(document(pod.get("status", {})), self.container)
        if container is None:
            return False
        require(self.container_id is None or container == self.container_id)
        self.container_id = container
        node = text(document(pod["spec"]).get("nodeName"))
        if ws.options.access_mode == "ReadWriteOnce":
            require(ws.node is None or ws.node == node)
            ws.node = node
        await ws.current(bound=True)
        return True

    async def check(self) -> bool:
        """Do not let control-plane exceptions escape the stream's task group."""
        try:
            require(await self.observe())
            return True
        except (OSError, ValueError, RuntimeError):
            self.workspace.uncertain = True
            return False

    @asynccontextmanager
    async def connect(self, command: tuple[str, ...]) -> AsyncIterator[api.Socket]:
        ws = self.workspace
        ws.check()
        request = api.Exec(self.name, self.container, command)
        async with ws.client.exec(request) as socket:
            if self.container == "workspace" and not await self.check():
                raise api.ApiError(MANUAL)
            yield socket

    def stop(self) -> Task[bool]:
        if self.stopping is None:
            self.stopping = create_task(self._stop())
        return self.stopping

    async def _stop(self) -> bool:
        ws = self.workspace
        if self.uid is None:
            return not self.sent or not ws.admission.lost
        confirmed = False
        try:
            async with timeout_at(min(now() + 30, ws.admission.deadline or float("inf"))):
                async with ws.control(cleanup=True):
                    try:
                        current = await ws.client.get("pods", self.name)
                    except api.NotFound:
                        # Without our DELETE, only a fully witnessed child exit suffices.
                        require(self.completed)
                        current = None
                    else:
                        self.validate(current)
                await ws.current(cleanup=True)
                if current is None:
                    confirmed = True
                    return True
                async with ws.write(cleanup=True):
                    await ws.client.delete("pods", self.name, uid=self.uid)
                while True:
                    async with ws.control(cleanup=True):
                        try:
                            pod = await ws.client.get("pods", self.name)
                        except api.NotFound:
                            pod = None
                    if pod is None:
                        confirmed = True
                        return True
                    require(document(pod.get("metadata")).get("uid") == self.uid)
                    require(document(pod.get("status", {})).get("reason") != "NodeLost")
                    await sleep(0.25)
        except (OSError, ValueError, RuntimeError):
            return False
        finally:
            if not confirmed:
                ws.uncertain = True
