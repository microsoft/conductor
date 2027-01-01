"""Passive return probes installed only in the disposable wheel interpreter."""

import json
import os
import sys
from hashlib import sha256
from pathlib import Path
from types import CodeType

import httpx
import httpx_ws


def record(*fields: str) -> None:
    with Path(os.environ["CLI_TRACE"]).open("a", encoding="utf-8") as trace:
        print(json.dumps(fields), file=trace)


def inspect_response(_code: CodeType, _offset: int, response: httpx.Response) -> None:
    """Keep only receipts, never URLs, headers, owner tokens or raw objects."""
    request = response.request
    url = request.url
    marker = os.environ["CLI_INPUT"].encode()
    if (
        marker in str(url).encode()
        or marker in request.content
        or any(marker in name or marker in value for name, value in request.headers.raw)
    ):
        record("leak")
    if url.path.endswith("/exec"):
        record("exec", url.path.split("/")[-2], url.params.get_list("command")[-1])
        return
    if marker in response.content:
        record("leak")
    if not response.is_success:
        return
    body = response.json()
    if body.get("kind") == "PersistentVolumeClaim":
        meta = body["metadata"]
        if request.method == "POST":
            omitted = "storageClassName" not in json.loads(request.content)["spec"]
            record("create", meta["name"], meta["uid"], str(omitted))
        if body.get("status", {}).get("phase") == "Bound":
            owner = meta["annotations"]["io.conductor.owner"]
            record("bound", meta["uid"], sha256(owner.encode()).hexdigest())
    if request.method == "POST" and body.get("kind") == "Pod":
        spec = body["spec"]
        meta = body["metadata"]
        (claim,) = [
            v["persistentVolumeClaim"]["claimName"]
            for v in spec["volumes"]
            if "persistentVolumeClaim" in v
        ]
        record(
            "pod",
            meta["name"],
            meta["uid"],
            claim,
            spec["containers"][0]["image"],
            str(spec["automountServiceAccountToken"]),
        )


def inspect_packet(_code: CodeType, _offset: int, packet: bytes) -> None:
    if os.environ["CLI_INPUT"].encode() in packet:
        record("leak")
    if packet == b"\x02Workspace operation failed; check volume and rebuild runner_image.\n":
        record("receiver-error")


if __name__ == "sitecustomize":
    # Local monitoring does not replace CLI, SDK or transport methods.
    monitor = sys.monitoring
    tool = monitor.PROFILER_ID
    monitor.use_tool_id(tool, "cli-receipts")
    http = httpx.AsyncClient.send.__code__
    ws = httpx_ws.AsyncWebSocketSession.receive_bytes.__code__

    def observe(code: CodeType, offset: int, result: httpx.Response | bytes) -> None:
        if isinstance(result, httpx.Response):
            inspect_response(code, offset, result)
        else:
            inspect_packet(code, offset, result)

    monitor.register_callback(tool, monitor.events.PY_RETURN, observe)
    for target in (http, ws):
        monitor.set_local_events(tool, target, monitor.events.PY_RETURN)
    record("ready")
