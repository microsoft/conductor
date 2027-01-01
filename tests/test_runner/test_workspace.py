"""Workspace transfer across the service process boundary."""

import hashlib
import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from typing import Final

import pytest

from conductor.execution import BundleRef, WorkspaceAttachError
from conductor.execution.workspace_transfer import WorkspaceRequest

DIGEST: Final = "sha256:" + "a" * 64
OTHER: Final = "sha256:" + "b" * 64
MARKER: Final = ".conductor-staged"
BOOT: Final = """
import sys
from pathlib import Path
from conductor.runner import workspace
volume = Path(sys.argv.pop())
if sys.argv[1] == "interrupt":
    sys.argv[1] = "stage"
    def interrupt(source, target):
        if target.name == ".conductor-staged":
            raise InterruptedError
        publish(source, target)
    publish = workspace._publish
    workspace._publish = interrupt
sys.exit(workspace._main(volume))
"""


def _call(volume: Path, op: str, data: bytes) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        [sys.executable, "-I", "-B", "-c", BOOT, op, volume],
        cwd=volume.parent,
        input=data,
        capture_output=True,
        timeout=10,
    )


def _archive(*entries: str) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for entry in ("main/file", *entries):
            name, sep, target = entry.partition("=")
            member = tarfile.TarInfo(name)
            if sep:
                member.type = tarfile.SYMTYPE
                member.linkname = target
            if name in {"hard", "fifo"}:
                member.type = tarfile.LNKTYPE if name == "hard" else tarfile.FIFOTYPE
                member.linkname = "main/file"
            tar.addfile(member)
    return buf.getvalue()


def _stage(body: bytes, **changes: str | int) -> bytes:
    fields = {
        "version": 1,
        "staging_digest": DIGEST,
        "length": len(body),
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    return json.dumps(fields | changes).encode() + b"\n" + body


@pytest.mark.parametrize("composed", [False, True])
def test_stage_then_verify_preserves_edits(tmp_path: Path, composed: bool) -> None:
    # Requirement: publish the selected namespace once, retaining links, modes and later edits.
    store = tmp_path / "store"
    store.mkdir()
    _ = (store / "bundle.tar.gz").write_bytes(b"not the workspace")
    _ = (store / "bundle.json").write_bytes(
        b'{"entries":[{"logical_path":"tree/assets/run","executable":true}]}'
    )
    projection = tmp_path / "projection" if composed else None
    bundle = BundleRef(
        DIGEST,
        str(store),
        projection_path=str(projection) if projection else None,
        workspace_digest=OTHER if composed else None,
    )
    root = (projection or store) / "tree"
    (root / "main").mkdir(parents=True)
    (root / "assets").mkdir()
    script = root / "assets/run"
    _ = script.write_bytes(b"done" * 40000)
    if os.name == "posix":
        script.chmod(0o700)
        (root / "main/link").symlink_to("../assets/run")
    child = Path("oci") / ("c" * 64) / "main/child"
    if composed:
        (root / child).parent.mkdir(parents=True)
        _ = (root / child).write_bytes(b"child")
    volume = tmp_path / "volume"
    lost = volume / "lost+found"
    lost.mkdir(parents=True)
    _ = (lost / "saved").write_bytes(b"keep")
    before = lost.stat()
    request = WorkspaceRequest("stage", bundle)
    with request.chunks() as chunks:
        parts = list(chunks)
    assert max(map(len, parts)) <= 65536
    result = _call(volume, "stage", b"".join(parts))
    assert result.returncode == 0 and not result.stderr
    request.confirm(result.stdout, True)
    assert json.loads(result.stdout)["staging_digest"] == (OTHER if composed else DIGEST)
    assert lost.stat().st_mtime_ns == before.st_mtime_ns
    assert (lost / "saved").read_bytes() == b"keep"
    tree = volume / "tree"
    assert (tree / "assets/run").read_bytes() == script.read_bytes()
    if os.name == "posix":
        assert os.readlink(tree / "main/link") == "../assets/run"
        assert (tree / "main/link").stat().st_mode & 0o777 == 0o700
    if composed:
        assert (tree / child).read_bytes() == b"child"
    edited = tree / "main/result.txt"
    _ = edited.write_bytes(b"new")
    verify = WorkspaceRequest("verify", bundle)
    with verify.chunks() as chunks:
        checked = _call(volume, "verify", b"".join(chunks))
    verify.confirm(checked.stdout, checked.returncode == 0)
    assert _call(volume, "stage", b"".join(parts)).returncode != 0
    assert edited.read_bytes() == b"new"


@pytest.mark.parametrize(
    "entries",
    [
        ("../outside",),
        ("/absolute",),
        ("main/file",),
        ("main/file/child",),
        ("alias=main", "alias/child"),
        ("a/b=../main", "a/c=b/../../outside"),
        ("main/alias=..",),
        ("x=/absolute",),
        ("hard",),
        ("fifo",),
        ("MAIN/name",),
        ("C:\\escape",),
    ],
)
def test_unsafe_members_never_publish(tmp_path: Path, entries: tuple[str, ...]) -> None:
    # Requirement: no write through a link, ambiguous parent, or special tar member.
    volume = tmp_path / "volume"
    volume.mkdir()
    result = _call(volume, "stage", _stage(_archive(*entries)))
    assert result.returncode == 1 and not result.stdout
    assert not list(volume.iterdir()) and not (tmp_path / "outside").exists()


@pytest.mark.parametrize("fault", ["version", "digest", "hash", "short", "tail", "tar", "length"])
def test_incomplete_or_corrupt_transfer(tmp_path: Path, fault: str) -> None:
    # Requirement: neither framing errors nor hidden tar data can produce readiness.
    body = _archive()
    data = {
        "version": _stage(body, version=True),
        "digest": _stage(body, staging_digest="not a digest"),
        "hash": _stage(body, sha256="0" * 64),
        "short": _stage(body)[:-1],
        "tail": _stage(body) + b"READY",
        "tar": _stage(body[:-1] + b"!"),
        "length": _stage(body, length=-1),
    }[fault]
    volume = tmp_path / "volume"
    volume.mkdir()
    result = _call(volume, "stage", data)
    assert result.returncode == 1 and not result.stdout
    assert not list(volume.iterdir())


@pytest.mark.parametrize("name", ["lost+found", "pending", "tree"])
def test_occupied_volume_is_untouched(tmp_path: Path, name: str) -> None:
    # Requirement: only a real lost+found directory is exempt from the empty-volume check.
    volume = tmp_path / "volume"
    volume.mkdir()
    entry = volume / name
    if name == "lost+found" and os.name == "posix":
        entry.symlink_to(tmp_path, target_is_directory=True)
    elif name == "tree":
        entry.mkdir()
    else:
        _ = entry.write_bytes(b"keep")
    before = entry.lstat()
    result = _call(volume, "stage", _stage(_archive()))
    assert result.returncode == 1 and not result.stdout
    assert list(volume.iterdir()) == [entry] and entry.lstat() == before


def test_interrupted_publication_cannot_be_repaired(tmp_path: Path) -> None:
    # Requirement: an interruption after tree rename cannot license verify or replacement.
    volume = tmp_path / "volume"
    volume.mkdir()
    data = _stage(_archive())
    result = _call(volume, "interrupt", data)
    assert result.returncode == 1 and not result.stdout
    path = volume / "tree/main/file"
    assert path.is_file() and not (volume / MARKER).exists()
    _ = path.write_bytes(b"keep")
    for op, wire in [("verify", _verify()), ("stage", data)]:
        result = _call(volume, op, wire)
        assert result.returncode == 1 and not result.stdout
    assert path.read_bytes() == b"keep"


def _verify() -> bytes:
    return json.dumps({"version": 1, "staging_digest": DIGEST}).encode() + b"\n"


@pytest.mark.parametrize("fault", ["link", "tree", "stale", "version", "missing", "tail"])
def test_verify_requires_live_identity(tmp_path: Path, fault: str) -> None:
    # Requirement: never follow a substituted marker or tree and never repair either.
    volume = tmp_path / "volume"
    volume.mkdir()
    tree = volume / "tree"
    marker = volume / MARKER
    saved = tmp_path / "saved"
    _ = saved.write_bytes(_verify())
    if fault == "tree":
        tree.symlink_to(tmp_path, target_is_directory=True)
    else:
        tree.mkdir()
    if fault == "link":
        marker.symlink_to(saved)
    elif fault != "missing":
        _ = marker.write_bytes(
            {
                "stale": _verify().replace(b"a" * 64, b"b" * 64),
                "version": _verify().replace(b"1", b"2"),
            }.get(fault, _verify())
        )
    before = list(volume.iterdir())
    result = _call(volume, "verify", _verify() + (b"!" if fault == "tail" else b""))
    assert result.returncode == 1 and not result.stdout
    assert list(volume.iterdir()) == before and saved.read_bytes() == _verify()


def test_confirmation_needs_both_proofs() -> None:
    # Requirement: one exact acknowledgment and successful transport are both mandatory.
    request = WorkspaceRequest("verify", BundleRef(DIGEST, "unused"))
    ack = _verify()[:-2] + b', "operation": "verify"}\n'
    request.confirm(ack, True)
    for reply in [b"", ack * 2, ack.replace(b"verify", b"stage"), ack.replace(b"1", b"2")]:
        with pytest.raises(WorkspaceAttachError, match="runner_image"):
            request.confirm(reply, True)
    with pytest.raises(WorkspaceAttachError):
        request.confirm(ack, False)
