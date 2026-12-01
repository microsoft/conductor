"""Transfer exact RunBundle representations through the public ORAS SDK."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from errno import ENOSPC
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, BinaryIO, Final, Literal

from conductor.bundle.errors import BundleError
from conductor.bundle.oci import (
    CONFIG_MEDIA_TYPE,
    LAYER_MEDIA_TYPE,
    MANIFEST_MEDIA_TYPE,
    MAX_LAYER_BYTES,
    MAX_MANIFEST_BYTES,
    OciConfig,
    OciDescriptor,
    OciFormatError,
    OciReference,
    encode_oci_manifest,
    parse_oci_config,
    parse_oci_manifest,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from requests import Response

_CHUNK: Final = 64 * 1024
AuthBackend = Literal["token", "basic"]


class OciRemoteError(BundleError):
    """An OCI registry operation did not produce a verified result."""


@dataclass(frozen=True, slots=True)
class PulledBundle:
    """Verified wire result; the layer path is valid within the pull context."""

    manifest_digest: str
    config: OciConfig
    layer_path: Path


@contextmanager
def _local_io() -> Iterator[None]:
    try:
        yield
    except OSError as exc:
        if exc.errno == ENOSPC:
            raise OciRemoteError("OCI local I/O failed; free disk space and try again") from None
        raise OciRemoteError("OCI local I/O failed; check file access and permissions") from None


@contextmanager
def _network_io() -> Iterator[None]:
    from requests.exceptions import HTTPError as RequestHTTPError
    from requests.exceptions import RequestException, SSLError, Timeout
    from urllib3.exceptions import HTTPError, TimeoutError
    from urllib3.exceptions import SSLError as UrllibSSLError

    # RequestException inherits OSError, so this boundary must run before local I/O handling.
    try:
        yield
    except (SSLError, UrllibSSLError):
        raise OciRemoteError("OCI registry TLS failed; check the registry certificate") from None
    except (Timeout, TimeoutError):
        raise OciRemoteError("OCI registry request timed out; check connectivity") from None
    except RequestHTTPError as exc:
        if exc.response is not None:
            raise _http_failure(exc.response.status_code, "request") from None
        raise OciRemoteError("OCI registry HTTP request failed") from None
    except (RequestException, HTTPError):
        raise OciRemoteError("OCI registry network request failed; check connectivity") from None


def _http_failure(status: int, phase: str) -> OciRemoteError:
    detail = {
        401: "; check registry credentials",
        403: "; check registry permissions for this repository",
    }.get(status, "")
    return OciRemoteError(f"OCI {phase} returned HTTP {status}{detail}")


def _check_status(response: Response, expected: int, phase: str) -> None:
    if response.status_code != expected:
        raise _http_failure(response.status_code, phase)


def _stream(response: Response, sink: BinaryIO, limit: int) -> tuple[str, int]:
    _check_status(response, 200, "download")
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise OciRemoteError("OCI download has unsupported content encoding")
    digest = sha256()
    size = 0
    while True:
        with _network_io():
            chunk = response.raw.read(min(_CHUNK, limit - size + 1), decode_content=False)
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise OciRemoteError("OCI download exceeds its byte limit")
        digest.update(chunk)
        sink.write(chunk)
    return f"sha256:{digest.hexdigest()}", size


def _check_manifest_header(response: Response, digest: str) -> None:
    if response.headers.get("Docker-Content-Digest", digest) != digest:
        raise OciRemoteError("OCI manifest digest header mismatch")


def _parse_wire[T](parse: Callable[[bytes], T], raw: bytes) -> T:
    try:
        return parse(raw)
    except OciFormatError as exc:
        # Validation causes may include values controlled by the registry.
        raise OciFormatError(str(exc)) from None


class OciRemote:
    """One online command's registry client and verified repository reference."""

    def __init__(self, reference: OciReference, auth_backend: AuthBackend = "token") -> None:
        try:
            from oras.container import Container
            from oras.provider import Registry
        except ImportError:
            raise OciRemoteError("OCI registry support requires ORAS") from None

        self._reference = reference
        self._auth_backend = auth_backend
        namespace, _, leaf = reference.repository_with_selector.rpartition("/")
        # A dotted namespace would be treated as an authority by ORAS 0.2.44.
        try:
            self._container = Container(leaf, registry=reference.authority)
        except ValueError:
            raise OciRemoteError("ORAS could not resolve the OCI reference") from None
        self._container.namespace = namespace or None
        if (
            self._container.registry != reference.authority
            or self._container.api_prefix != reference.repository
            or self._container.uri != str(reference).removeprefix("oci://")
        ):
            raise OciRemoteError("ORAS changed the OCI reference")
        self._registry = Registry(
            hostname=reference.authority,
            insecure=False,
            tls_verify=True,
            auth_backend=auth_backend,
        )
        with _local_io(), self._sdk_request("credential loading"):
            self._registry.auth.load_configs(self._container)
        self._registry.set_header("Accept-Encoding", "identity")
        self._manifest_url = f"https://{self._container.manifest_url()}"

    @contextmanager
    def _sdk_request(self, phase: str) -> Iterator[None]:
        from oras.auth import AuthenticationException

        with _network_io():
            try:
                yield
            except AuthenticationException:
                raise OciRemoteError(
                    "OCI registry authentication failed; check credentials"
                ) from None
            except AttributeError as exc:
                if (
                    self._auth_backend == "basic"
                    and exc.name == "_basic_auth"
                    and exc.obj is self._registry.auth
                ):
                    raise OciRemoteError(
                        "OCI registry requires Basic credentials; configure ORAS_USER and "
                        "ORAS_PASS or a Docker credential source"
                    ) from None
                raise
            except ValueError as exc:
                # ORAS discards the original 401/403 when it cannot answer a challenge.
                if exc.args == ("Cannot respond to request for authentication.",):
                    raise OciRemoteError(
                        "OCI registry authentication failed; "
                        "check credentials and authentication mode"
                    ) from None
                raise OciRemoteError(
                    f"OCI {phase} failed; check registry or credential metadata"
                ) from None
            except SubprocessError:
                raise OciRemoteError(
                    "OCI credential helper failed; check its configuration"
                ) from None

    def push(self, config_bytes: bytes, layer_path: Path) -> str:
        """Publish a locally prepared archive and return the exact manifest digest."""
        from oras.oci import NewLayer

        if self._reference.is_digest:
            raise OciRemoteError("OCI push requires a tag")
        with _local_io(), TemporaryDirectory() as directory:
            if layer_path.stat().st_size > MAX_LAYER_BYTES:
                raise OciRemoteError("OCI layer exceeds its byte limit")
            config_path = Path(directory) / "config.json"
            config_path.write_bytes(config_bytes)
            config = NewLayer(str(config_path), media_type=CONFIG_MEDIA_TYPE)
            layer = NewLayer(str(layer_path), media_type=LAYER_MEDIA_TYPE)
            raw = encode_oci_manifest(
                OciDescriptor.model_validate(config), OciDescriptor.model_validate(layer)
            )
            digest = f"sha256:{sha256(raw).hexdigest()}"
            # A preliminary HEAD can cache a pull-only token in ORAS 0.2.44.
            for path, descriptor in ((config_path, config), (layer_path, layer)):
                with self._sdk_request("blob upload"):
                    response = self._registry.put_upload(str(path), self._container, descriptor)
                with response:
                    _check_status(response, 201, "blob upload")
            with self._sdk_request("manifest upload"):
                response = self._registry.do_request(
                    self._manifest_url,
                    "PUT",
                    data=raw,
                    headers={"Content-Type": MANIFEST_MEDIA_TYPE},
                )
            with response:
                _check_status(response, 201, "manifest upload")
                _check_manifest_header(response, digest)
        return digest

    def _download_blob(self, descriptor: OciDescriptor, sink: BinaryIO) -> None:
        with self._sdk_request("blob download"):
            response = self._registry.get_blob(self._container, descriptor.digest, stream=True)
        with response:
            digest, size = _stream(response, sink, descriptor.size)
        if size != descriptor.size or digest != descriptor.digest:
            raise OciRemoteError("OCI blob does not match its descriptor")

    @contextmanager
    def pull(self) -> Iterator[PulledBundle]:
        """Download and verify M/C/L before giving the caller a temporary layer."""
        with ExitStack() as stack:
            with _local_io():
                directory = stack.enter_context(TemporaryDirectory())
                with self._sdk_request("manifest download"):
                    response = self._registry.do_request(
                        self._manifest_url,
                        "GET",
                        headers={
                            "Accept": MANIFEST_MEDIA_TYPE,
                            "Accept-Encoding": "identity",
                        },
                        stream=True,
                    )
                with BytesIO() as manifest_bytes, response:
                    digest, _ = _stream(response, manifest_bytes, MAX_MANIFEST_BYTES)
                    _check_manifest_header(response, digest)
                    if self._reference.is_digest and self._reference.selector != digest:
                        raise OciRemoteError("OCI manifest does not match the requested digest")
                    manifest = _parse_wire(parse_oci_manifest, manifest_bytes.getvalue())
                with BytesIO() as config_bytes:
                    self._download_blob(manifest.config, config_bytes)
                    config = _parse_wire(parse_oci_config, config_bytes.getvalue())
                layer_path = Path(directory) / "layer.tar.gz"
                with layer_path.open("wb") as layer_file:
                    self._download_blob(manifest.layers[0], layer_file)
            yield PulledBundle(digest, config, layer_path)
