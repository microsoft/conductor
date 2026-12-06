"""Registry transport tests without network or credential access."""

from errno import ENOSPC
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from traceback import format_exception
from types import SimpleNamespace

import pytest
from oras.container import Container
from oras.provider import Registry
from requests import Response
from requests.exceptions import ConnectionError, SSLError, Timeout
from urllib3.response import HTTPResponse

from conductor.bundle import oci, oci_remote
from conductor.bundle.model import BundleEntry, BundleManifest, compute_bundle_digest

REF = "oci://localhost:5443/team/run:Release"
LAYER = b"fixture layer representation"


def digest(data: bytes) -> str:
    return f"sha256:{sha256(data).hexdigest()}"


def response(data: bytes = b"", status: int = 200) -> Response:
    result = Response()
    result.status_code = status
    result.raw = HTTPResponse(body=BytesIO(data), preload_content=False)
    return result


@pytest.fixture
def manifest() -> BundleManifest:
    entries = (
        BundleEntry(
            logical_path="tree/workflow.yaml",
            kind="file",
            digest=digest(b""),
            size=0,
            executable=False,
            link_target=None,
            origin_kind="workflow",
            origin_detail="workflow:root",
        ),
    )
    return BundleManifest(
        version=1,
        entries=entries,
        bundle_digest=compute_bundle_digest(entries, {}, {}),
        skills_topology={},
        plugins_topology={},
    )


@pytest.fixture(autouse=True)
def isolate_sdk(monkeypatch: pytest.MonkeyPatch) -> None:
    def unexpected(*args: object, **kwargs: object) -> None:
        pytest.fail("Unexpected SDK network or credential access")

    monkeypatch.setattr("requests.sessions.Session.request", unexpected)
    monkeypatch.setattr("oras.auth.TokenAuth.load_configs", lambda *_: None)


@pytest.mark.parametrize(
    ("status", "match"), [(201, ""), (403, "HTTP 403.*permissions"), (201, "header mismatch")]
)
def test_push_uses_direct_upload(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    manifest: BundleManifest,
    status: int,
    match: str,
) -> None:
    # Push uploads both blobs directly and publishes the exact manifest only on success.
    uploads: list[tuple[Path, bytes, str]] = []
    manifests: list[bytes] = []

    def put_upload(
        _: Registry, path: str, container: Container, descriptor: dict[str, str | int]
    ) -> Response:
        assert container.uri == REF.removeprefix("oci://")
        file = Path(path)
        body = file.read_bytes()
        assert descriptor["size"] == len(body)
        assert descriptor["digest"] == digest(body)
        uploads.append((file, body, str(descriptor["mediaType"])))
        return response(status=status)

    def put_manifest(
        _: Registry, url: str, method: str, *, data: bytes, headers: dict[str, str]
    ) -> Response:
        assert method == "PUT"
        assert url == "https://localhost:5443/v2/team/run/manifests/Release"
        assert headers == {"Content-Type": oci.MANIFEST_MEDIA_TYPE}
        manifests.append(data)
        result = response(status=201)
        result.headers["Docker-Content-Digest"] = digest(b"stale" if match else data)
        return result

    monkeypatch.setattr(Registry, "put_upload", put_upload)
    monkeypatch.setattr(Registry, "do_request", put_manifest)
    archive = tmp_path / "layer.tar.gz"
    archive.write_bytes(LAYER)
    config = b" \n" + oci.encode_oci_config(manifest) + b"\n"
    remote = oci_remote.OciRemote(oci.parse_oci_reference(REF))
    if match:
        with pytest.raises(oci_remote.OciRemoteError, match=match):
            remote.push(config, archive)
        assert len(uploads) == (1 if status == 403 else 2)
        assert len(manifests) == (0 if status == 403 else 1)
    else:
        assert remote.push(config, archive) == digest(manifests[0])
        assert [(body, media) for _, body, media in uploads] == [
            (config, oci.CONFIG_MEDIA_TYPE),
            (LAYER, oci.LAYER_MEDIA_TYPE),
        ]
        wire = oci.parse_oci_manifest(manifests[0])
        assert wire.config.digest == digest(uploads[0][1])
        assert wire.layers[0].digest == digest(LAYER)
    assert not uploads[0][0].exists()
    assert archive.read_bytes() == LAYER


@pytest.mark.parametrize(
    ("fault", "message", "blob_requests"),
    [
        ("none", "", 2),
        ("manifest-only", "", 0),
        ("header", "header mismatch", 0),
        ("selector", "requested digest", 0),
        ("encoding", "content encoding", 0),
        ("config", "does not match", 1),
        ("layer", "does not match", 2),
        ("overflow", "byte limit", 2),
        ("short-config", "does not match", 1),
        ("short-layer", "does not match", 2),
        ("bad-format", "Invalid OCI RunBundle manifest", 0),
    ],
)
def test_pull_verifies_wire_before_handoff(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    manifest: BundleManifest,
    fault: str,
    message: str,
    blob_requests: int,
) -> None:
    # Requirement: resolve reads only M, and pull hands off only fully verified M/C/L.
    initial_paths = set(tmp_path.iterdir())
    config = oci.encode_oci_config(manifest)
    wire = (
        b" "
        + oci.encode_oci_manifest(
            oci.OciDescriptor(
                mediaType=oci.CONFIG_MEDIA_TYPE,
                digest=digest(config),
                size=len(config) + (fault == "short-config"),
            ),
            oci.OciDescriptor(
                mediaType=oci.LAYER_MEDIA_TYPE,
                digest=digest(LAYER),
                size=len(LAYER) + (fault == "short-layer"),
            ),
        )
        + b"\n"
    )
    if fault == "bad-format":
        wire = b'{"layers":[],"schemaVersion":"synthetic secret"}'
    fetched: list[Response] = []
    selectors: list[str] = []
    blobs: list[str] = []
    ref = oci.parse_oci_reference(
        f"{REF.removesuffix(':Release')}@{digest(b'stale')}" if fault == "selector" else REF
    )

    def get_manifest(
        _: Registry, url: str, method: str, *, headers: dict[str, str], stream: bool
    ) -> Response:
        assert method == "GET" and stream
        assert headers == {"Accept": oci.MANIFEST_MEDIA_TYPE, "Accept-Encoding": "identity"}
        selectors.append(url.rsplit("/", 1)[-1])
        result = response(wire)
        result.headers["Docker-Content-Digest"] = digest(b"stale" if fault == "header" else wire)
        if fault == "encoding":
            result.headers["Content-Encoding"] = "gzip"
        fetched.append(result)
        return result

    def get_blob(_: Registry, container: Container, key: str, *, stream: bool) -> Response:
        assert stream and container.uri == REF.removeprefix("oci://")
        blobs.append(key)
        if key == digest(config):
            result = response(b"x" + config[1:] if fault == "config" else config)
        else:
            assert key == digest(LAYER)
            body = b"x" + LAYER[1:] if fault == "layer" else LAYER
            result = response(body + b"x" if fault == "overflow" else body)
        result.headers["Content-Length"] = str(
            len(config) + (fault == "short-config")
            if key == digest(config)
            else len(LAYER) + (fault == "short-layer")
        )
        fetched.append(result)
        return result

    monkeypatch.setattr(Registry, "do_request", get_manifest)
    monkeypatch.setattr(Registry, "get_blob", get_blob)
    remote = oci_remote.OciRemote(ref)
    if message:
        error_type = oci.OciFormatError if fault == "bad-format" else oci_remote.OciRemoteError
        with pytest.raises(error_type, match=message) as error, remote.pull():
            pytest.fail("An invalid pull reached the consumer")
        assert "synthetic secret" not in "".join(format_exception(error.value))
    elif fault == "manifest-only":
        verified = remote.resolve()
        assert verified.pin.selector == digest(wire)
        assert verified.manifest.config.digest == digest(config)
    else:
        with remote.pull() as bundle:
            assert bundle.manifest_digest == digest(wire)
            assert bundle.config.bundle_digest == manifest.bundle_digest
            assert bundle.layer_path.read_bytes() == LAYER
        assert not bundle.layer_path.exists()
    assert selectors == [ref.selector]
    assert len(blobs) == blob_requests
    assert all(item.raw.closed for item in fetched)
    if fault.startswith("short-"):
        assert set(tmp_path.iterdir()) == initial_paths


@pytest.mark.parametrize(
    ("authority", "repository", "separator", "selector"),
    [
        ("registry.example", "team.name/project/run", ":", "Release"),
        ("localhost", "team.name/run", "@", digest(b"wire")),
        ("localhost", "run", ":", "Release"),
    ],
)
def test_real_sdk_resolves_repository_and_selector(
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    repository: str,
    separator: str,
    selector: str,
) -> None:
    # ORAS itself must resolve the exact host and path before loading credentials.
    ref = f"oci://{authority}/{repository}{separator}{selector}"
    resolved: list[Container] = []
    monkeypatch.setattr("oras.auth.TokenAuth.load_configs", lambda _, c: resolved.append(c))
    oci_remote.OciRemote(oci.parse_oci_reference(ref))
    (container,) = resolved
    assert container.uri == ref.removeprefix("oci://")
    assert container.manifest_url() == f"{authority}/v2/{repository}/manifests/{selector}"


@pytest.mark.parametrize(
    ("status", "backend", "message"),
    [(200, "basic", ""), (401, "basic", "ORAS_USER"), (401, "token", "credentials")],
)
def test_real_sdk_challenge_or_success_without_credentials(
    monkeypatch: pytest.MonkeyPatch,
    manifest: BundleManifest,
    status: int,
    backend: oci_remote.AuthBackend,
    message: str,
) -> None:
    # The real SDK must accept an anonymous 200 and diagnose a challenge without credentials.
    monkeypatch.delenv("ORAS_USER", raising=False)
    monkeypatch.delenv("ORAS_PASS", raising=False)
    monkeypatch.setattr("oras.auth.BasicAuth.load_configs", lambda *_: None)
    monkeypatch.setattr("oras.decorator.time", SimpleNamespace(sleep=lambda _: None))
    config = oci.encode_oci_config(manifest)
    wire = oci.encode_oci_manifest(
        oci.OciDescriptor(mediaType=oci.CONFIG_MEDIA_TYPE, digest=digest(config), size=len(config)),
        oci.OciDescriptor(mediaType=oci.LAYER_MEDIA_TYPE, digest=digest(LAYER), size=len(LAYER)),
    )
    payloads = {"Release": wire, digest(config): config, digest(LAYER): LAYER}

    def request(_: object, method: str, url: str, **_kwargs: object) -> Response:
        assert method == "GET"
        if status != 200:
            return response(b"synthetic secret", status)
        return response(payloads[url.rsplit("/", 1)[-1]])

    monkeypatch.setattr("requests.sessions.Session.request", request)
    remote = oci_remote.OciRemote(oci.parse_oci_reference(REF), backend)
    if status == 200:
        with remote.pull() as bundle:
            assert bundle.layer_path.read_bytes() == LAYER
            assert bundle.manifest_digest == digest(wire)
    else:
        with pytest.raises(oci_remote.OciRemoteError, match=message) as error, remote.pull():
            pytest.fail("Invalid registry response reached the consumer")
        assert "synthetic secret" not in "".join(format_exception(error.value))


@pytest.mark.parametrize(
    ("failure", "message"),
    [
        (SSLError("synthetic secret"), "TLS"),
        (Timeout("synthetic secret"), "timed out"),
        (ConnectionError("synthetic secret"), "network"),
        (OSError(ENOSPC, "synthetic secret"), "free disk space"),
        (KeyError("bug"), None),
        (TypeError("bug"), None),
        (AttributeError("bug", name="_basic_auth", obj=None), None),
    ],
)
def test_live_failures_are_safe_without_masking_programming_errors(
    monkeypatch: pytest.MonkeyPatch, failure: Exception, message: str | None
) -> None:
    # The SDK boundary translates only known operational failures, without their raw details.
    def fail(*_args: object, **_kwargs: object) -> Response:
        raise failure

    monkeypatch.setattr(Registry, "do_request", fail)
    monkeypatch.setattr("oras.auth.BasicAuth.load_configs", lambda *_: None)
    monkeypatch.delenv("ORAS_USER", raising=False)
    monkeypatch.delenv("ORAS_PASS", raising=False)
    remote = oci_remote.OciRemote(oci.parse_oci_reference(REF), "basic")
    expected_error = type(failure) if message is None else oci_remote.OciRemoteError
    with pytest.raises(expected_error, match=message) as error, remote.pull():
        pytest.fail("Failed registry response reached the consumer")
    assert "synthetic secret" not in "".join(format_exception(error.value))


def test_sdk_rewrite_is_refused_before_auth(monkeypatch: pytest.MonkeyPatch) -> None:
    # A repository changed by ORAS must not reach credential loading.
    original = Container.parse

    def rewrite(container: Container, name: str) -> None:
        original(container, name)
        container.repository = "changed"

    def unexpected_auth(*_: object) -> None:
        pytest.fail("Reference rewrite reached credential loading")

    monkeypatch.setattr(Container, "parse", rewrite)
    monkeypatch.setattr("oras.auth.TokenAuth.load_configs", unexpected_auth)
    with pytest.raises(oci_remote.OciRemoteError, match="changed the OCI reference"):
        oci_remote.OciRemote(oci.parse_oci_reference(REF))
