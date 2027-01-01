"""Build contexts for disposable kind images."""

import json
import re
import shutil
import tarfile
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import NamedTuple
from zipfile import ZipFile

from tests.test_execution.kubernetes_kind import KindCluster, KindSafetyError


class Images(NamedTuple):
    runner: str
    regular: str
    minimal: str


def candidate_context(root: Path) -> Path:
    """Stage only the candidate and runner build inputs."""
    wheels = [path for path in (root / "dist").iterdir() if path.suffix == ".whl"]
    if len(wheels) != 1:
        raise KindSafetyError("Expected exactly one candidate wheel")
    (wheel,) = wheels
    if (
        not wheel.name.startswith("conductor_cli-")
        or wheel.is_symlink()
        or not wheel.is_file()
        or not wheel.stat().st_size
    ):
        raise KindSafetyError("Invalid candidate wheel")
    context = root / "context"
    context.mkdir()
    shutil.copyfile(wheel, context / wheel.name)
    for name in ("Dockerfile", "install.py"):
        shutil.copyfile(Path("docker/kubernetes-runner") / name, context / name)
    return context


def _image_id(cluster: KindCluster, tag: str) -> str:
    result = cluster._run(("docker", "image", "ls", "-q", "--no-trunc", tag))
    identity = result.stdout.strip()
    if identity and not re.fullmatch(r"sha256:[0-9a-f]{64}", identity):
        raise KindSafetyError("Invalid or ambiguous Docker image ID")
    return identity


def _verify_images(cluster: KindCluster, owned: dict[str, str]) -> None:
    def unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise KindSafetyError("Docker image ownership verification failed")
        return fields

    cluster.verify_active()
    for tag, identity in owned.items():
        result = cluster._run(("docker", "image", "inspect", tag))
        try:
            images = json.loads(result.stdout, object_pairs_hook=unique_fields)
            (image,) = images
            labels = image["Config"]["Labels"]
            verified = (
                image["Id"] == identity
                and labels["io.conductor.kind.cluster"] == cluster.name
                and labels["omo.temporary"] == "true"
                and image["RepoTags"] == [tag]
            )
        except (ValueError, TypeError, KeyError, RecursionError):
            raise KindSafetyError("Docker image ownership verification failed") from None
        if not verified:
            raise KindSafetyError("Docker image ownership verification failed")


def verify_wheel_modules(cluster: KindCluster, runner: str) -> None:
    """Compare every installed Python module with the candidate wheel, including workspace."""
    (wheel,) = (cluster.root / "dist").glob("*.whl")
    archive = cluster.root / "runner.tar"
    cluster._run(("docker", "save", "-o", str(archive), runner))
    with ZipFile(wheel) as package:
        expected = {
            name: sha256(package.read(name)).hexdigest()
            for name in package.namelist()
            if name.startswith("conductor/") and name.endswith(".py")
        }
        script = sha256(package.read("conductor/runner/script.py")).hexdigest()
    assert "conductor/runner/workspace.py" in expected
    installed: dict[str, str] = {}
    entrypoint = ""
    with tarfile.open(archive) as outer:
        manifest_file = outer.extractfile("manifest.json")
        assert manifest_file is not None
        (manifest,) = json.load(manifest_file)
        for layer in manifest["Layers"]:
            payload = outer.extractfile(layer)
            assert payload is not None
            with tarfile.open(fileobj=payload) as inner:
                for member in inner:
                    name = member.name.removeprefix("./")
                    source = inner.extractfile(member) if member.isfile() else None
                    if source is None:
                        continue
                    if "/site-packages/conductor/" in name and name.endswith(".py"):
                        module = name.split("/site-packages/", 1)[1]
                        installed[module] = sha256(source.read()).hexdigest()
                    elif name == "opt/conductor/script.py":
                        entrypoint = sha256(source.read()).hexdigest()
    assert installed == expected
    assert entrypoint == script
    print("wheel-modules", len(installed), expected["conductor/runner/workspace.py"])


@contextmanager
def staged_images(cluster: KindCluster) -> Iterator[Images]:
    """Build fresh local images and load them into the owned kind nodes."""
    cluster.verify_active()
    dist = cluster.root / "dist"
    dist.mkdir()
    cluster._run(("uv", "build", "--wheel", "--out-dir", str(dist)), timeout=300)
    context = candidate_context(cluster.root)
    steps = cluster.root / "steps"
    steps.mkdir()
    shutil.copyfile(Path(__file__).parent / "fixtures/kubernetes/Dockerfile", steps / "Dockerfile")
    prefix = f"local/omo-tmp:{cluster.name}-"
    tags = Images(prefix + "runner", prefix + "regular", prefix + "minimal")
    owned: dict[str, str] = {}
    try:
        for target, tag in zip(Images._fields, tags, strict=True):
            args = ("--target", target, str(steps)) if target != "runner" else (str(context),)
            if _image_id(cluster, tag):
                raise KindSafetyError("A local image tag is already in use")
            build = (
                "docker",
                "build",
                "--pull=false",
                "-t",
                tag,
                "--label",
                "omo.temporary=true",
                "--label",
                f"io.conductor.kind.cluster={cluster.name}",
                *args,
            )
            try:
                cluster._run(build, timeout=1800)
            finally:
                # Tagging can succeed even when the CLI fails before returning.
                if identity := _image_id(cluster, tag):
                    owned[tag] = identity
            if tag not in owned:
                raise KindSafetyError("Docker did not produce the expected image")
        _verify_images(cluster, owned)
        verify_wheel_modules(cluster, tags.runner)
        cluster._run(
            (cluster._kind_binary, "load", "docker-image", *tags, "--name", cluster.name),
            timeout=600,
            network=True,
        )
        yield tags
    finally:
        _verify_images(cluster, owned)
        for image_id in owned.values():
            cluster._run(("docker", "image", "rm", "--no-prune", image_id))


@contextmanager
def broken_runner(cluster: KindCluster, runner: str) -> Iterator[str]:
    """Build a runner whose workspace process works but whose init installer is unreadable."""
    cluster.verify_active()
    tag = f"local/omo-tmp:{cluster.name}-bad-init"
    if _image_id(cluster, tag):
        raise KindSafetyError("A local image tag is already in use")
    owned: dict[str, str] = {}
    build = (
        "docker",
        "build",
        "--pull=false",
        "-t",
        tag,
        "--label",
        "omo.temporary=true",
        "--label",
        f"io.conductor.kind.cluster={cluster.name}",
        "--build-arg",
        f"RUNNER={runner}",
        "--target",
        "bad_init",
        str(cluster.root / "steps"),
    )
    try:
        try:
            cluster._run(build, timeout=300)
        finally:
            if identity := _image_id(cluster, tag):
                owned[tag] = identity
        if tag not in owned:
            raise KindSafetyError("Docker did not produce the expected image")
        _verify_images(cluster, owned)
        cluster._run(
            (cluster._kind_binary, "load", "docker-image", tag, "--name", cluster.name),
            timeout=600,
            network=True,
        )
        yield tag
    finally:
        _verify_images(cluster, owned)
        for image_id in owned.values():
            cluster._run(("docker", "image", "rm", "--no-prune", image_id))
