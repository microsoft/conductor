"""Kubernetes target and wire contracts without a live cluster."""

from __future__ import annotations

import json
import os
from contextlib import aclosing
from importlib.util import find_spec
from pathlib import Path

import httpx
import pytest

import conductor.engine.kubernetes_api as api
import conductor.execution.kubernetes_client as kc
from conductor import install_hint
from conductor.execution import ExecutionSpecError
from conductor.execution.kubernetes_stream import V5


def config(path: Path, url: str, token: str = "first") -> None:
    data = {
        "current-context": "other",
        "contexts": [
            {"name": name, "context": {"cluster": name, "user": "u"}} for name in ("other", "ctx")
        ],
        "clusters": [
            {"name": "other", "cluster": {"server": "https://other.invalid"}},
            {"name": "ctx", "cluster": {"server": url}},
        ],
        "users": [{"name": "u", "user": {"token": token}}],
    }
    path.write_text(json.dumps(data), encoding="utf-8")


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "cfg"
    monkeypatch.setenv("KUBECONFIG", str(path))
    monkeypatch.setenv("KUBERNETES_SERVICE_HOST", "service.invalid")
    monkeypatch.setenv("KUBERNETES_SERVICE_PORT", "443")
    config(path, "https://one.invalid/proxy")
    return path


def test_target_identity(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: only the named endpoint, context and namespace determine local identity.
    original = api.local_target("ctx", "ns")
    other = cfg.with_name("another")
    monkeypatch.setenv("KUBECONFIG", str(other))
    config(other, "https://ONE.invalid:443/proxy/", "next")
    assert api.local_target("ctx", "ns") == original
    assert api.local_target("ctx", "else") != original
    for url in ("https://one.invalid/Proxy", "https://two.invalid/proxy"):
        config(other, url)
        assert api.local_target("ctx", "ns") != original


@pytest.mark.parametrize(
    "url",
    ["http://a", "https://u@a", "https://a?x", "https://a#x", "https://a/../b", "https://"],
)
def test_target_rejects_ambiguous_endpoint(cfg: Path, url: str) -> None:
    # Requirement: no credentials, insecure transport or ambiguous proxy paths in identity.
    config(cfg, url)
    with pytest.raises(ExecutionSpecError):
        api.local_target("ctx", "ns")


async def test_missing_extra(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: local identity needs no SDK; only preparation gives the real install hint.
    if find_spec("kr8s"):
        monkeypatch.setattr(api, "find_spec", lambda name: None)
    assert api.local_target("ctx", "ns").startswith("sha256:")
    with pytest.raises(ExecutionSpecError) as error:
        await api.connect("ctx", "ns")
    assert install_hint.install_command("kubernetes") in str(error.value)


@pytest.mark.parametrize("case", ["empty", "paths", "missing", "context", "duplicate", "tls"])
async def test_target_no_fallback(cfg: Path, case: str, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: explicit unusable input never consults the current context or a service account.
    calls = intercept(monkeypatch, [])
    if case in ("empty", "paths", "missing"):
        value = {"empty": "", "paths": str(cfg) + os.pathsep, "missing": str(cfg) + ".missing"}
        monkeypatch.setenv("KUBECONFIG", value[case])
    else:
        data = json.loads(cfg.read_text())
        if case == "duplicate":
            data["contexts"].append(data["contexts"][1])
        if case == "tls":
            data["clusters"][1]["cluster"]["insecure-skip-tls-verify"] = True
        cfg.write_text(json.dumps(data))
    context = "absent" if case == "context" else "ctx"
    with pytest.raises(ExecutionSpecError):
        api.local_target(context, "ns")
    with pytest.raises(ExecutionSpecError):
        await api.connect(context, "ns")
    assert calls == []


def intercept(
    monkeypatch: pytest.MonkeyPatch, responses: list[httpx.Response]
) -> list[httpx.Request]:
    calls: list[httpx.Request] = []

    async def send(_: httpx.AsyncHTTPTransport, request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/version/"):
            return httpx.Response(200, json={"gitVersion": "v1.35.0"})
        if not responses:
            raise httpx.ReadError("private diagnostic")
        return responses.pop(0)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", send)
    return calls


async def test_target_session(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: the SDK cache cannot retarget an outstanding client or retain its token.
    calls = intercept(monkeypatch, [httpx.Response(200, json={}) for _ in range(2)])
    if not find_spec("kr8s"):
        with pytest.raises(ExecutionSpecError):
            await api.connect("ctx", "ns")
        assert not calls
        return
    async with aclosing(await api.connect("ctx", "ns")) as first:
        assert first.target == api.local_target("ctx", "ns")
        config(cfg, "https://two.invalid", "second")
        async with aclosing(await api.connect("ctx", "ns")) as second:
            assert second.target != first.target
            await first.get("pods", "p")
            await second.get("pods", "p")
    assert [r.url.host for r in calls] == ["one.invalid", "two.invalid"] * 2
    assert calls[2].url.path == "/proxy/api/v1/namespaces/ns/pods/p"
    assert calls[2].headers["authorization"] != calls[3].headers["authorization"]


async def test_inventory_and_writes(cfg: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # Requirement: preserve opaque continuation, JSON Patch and conditional DeleteOptions.
    pages = [
        {"items": [{"a": 1}], "metadata": {"continue": "a+/="}},
        {"items": [{"a": 2}], "metadata": {}},
    ]
    responses = [httpx.Response(200, json=x) for x in [*pages, {}, {}, {}]]
    calls = intercept(monkeypatch, responses)
    if not find_spec("kr8s"):
        with pytest.raises(ExecutionSpecError):
            await api.connect("ctx", "ns")
        assert not calls
        return
    async with aclosing(await api.connect("ctx", "ns")) as client:
        assert await client.list_pods() == [{"a": 1}, {"a": 2}]
        await client.create("pods", {"metadata": {"name": "p"}})
        await client.patch("pods", "p", [{"op": "test", "path": "/metadata/uid", "value": "a"}])
        await client.delete("persistentvolumeclaims", "v", uid="u", resource_version="4")
        # Requirement: a cyclic continuation must not yield a partial inventory.
        responses.extend(httpx.Response(200, json=pages[0]) for _ in range(2))
        with pytest.raises(kc.ApiError):
            _ = await client.list_pods()
        # Requirement: an arbitrary proxy 404 cannot authorize first creation.
        responses.append(httpx.Response(404, text="NotFound"))
        with pytest.raises(kc.ApiError) as failure:
            _ = await client.get("persistentvolumeclaims", "v")
        assert not isinstance(failure.value, kc.NotFound)
        missing = {"status": "Failure", "reason": "NotFound"}
        responses.append(httpx.Response(404, json=missing))
        with pytest.raises(kc.NotFound):
            _ = await client.get("persistentvolumeclaims", "v")
    expected = ["GET", "GET", "GET", "POST", "PATCH", "DELETE"] + ["GET"] * 4
    assert [r.method for r in calls] == expected
    assert calls[2].url.params["continue"] == "a+/="
    assert calls[4].headers["content-type"] == "application/json-patch+json"
    assert json.loads(calls[5].content) == {"preconditions": {"uid": "u", "resourceVersion": "4"}}


@pytest.mark.parametrize(
    "code,error",
    [(403, kc.Forbidden), (409, kc.Conflict), (503, kc.UncertainWrite), (0, kc.UncertainWrite)],
)
async def test_no_replay(
    cfg: Path, monkeypatch: pytest.MonkeyPatch, code: int, error: type[kc.ApiError]
) -> None:
    # Requirement: one POST even under RBAC denial, server failure or lost response.
    responses = [httpx.Response(code, text="private diagnostic")] if code else []
    calls = intercept(monkeypatch, responses)
    if not find_spec("kr8s"):
        with pytest.raises(ExecutionSpecError):
            await api.connect("ctx", "ns")
        assert not calls
        return
    async with aclosing(await api.connect("ctx", "ns")) as client:
        with pytest.raises(error) as failure:
            await client.create("pods", {"metadata": {"name": "p"}})
    assert "private" not in str(failure.value)
    assert [r.method for r in calls] == ["GET", "POST"]


@pytest.mark.parametrize("version", ["v4.channel.k8s.io", V5])
async def test_upgrade(cfg: Path, monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    # Requirement: negotiate only v5 and never reconnect on a disconnect inside kr8s.
    if not find_spec("kr8s"):
        with pytest.raises(ExecutionSpecError):
            await api.connect("ctx", "ns")
        return
    from httpx_ws import WebSocketDisconnect

    class Network:
        async def read(self, size: int) -> bytes:
            raise WebSocketDisconnect(403)

        async def write(self, data: bytes) -> None:
            return None

        async def aclose(self) -> None:
            return None

    response = httpx.Response(
        101, headers={"sec-websocket-protocol": version}, extensions={"network_stream": Network()}
    )
    calls = intercept(monkeypatch, [response])
    entered = False
    async with aclosing(await api.connect("ctx", "ns")) as client:
        with pytest.raises(kc.ApiError):
            async with client.exec(kc.Exec("p", "step", ("run", "-I"))) as socket:
                entered = True
                await socket.receive()
    assert entered == (version == V5)
    assert len(calls) == 2
    assert calls[1].headers["sec-websocket-protocol"] == V5
    assert calls[1].url.params.get_list("command") == ["run", "-I"]
