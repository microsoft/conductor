"""Exercise the Linux init container's actual file installation without Docker."""

import runpy
import sys
from pathlib import Path
from stat import S_IMODE

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux runner filesystem")
install = runpy.run_path(str(Path(__file__).parents[2] / "docker/kubernetes-runner/install.py"))[
    "install"
]


@pytest.fixture
def image(tmp_path: Path) -> Path:
    source = tmp_path / "image"
    binary = source / "python/bin/python3.12"
    binary.parent.mkdir(parents=True)
    binary.write_bytes(bytes(range(256)))
    binary.chmod(0o700)
    (binary.parent / "python3").symlink_to("python3.12")
    (source / "script.py").write_bytes(b"raise SystemExit(42)\n")
    (source / "install.py").touch()
    (tmp_path / "volume").mkdir()
    return source


def test_installs_only_relocatable_payload_for_another_user(image: Path, tmp_path: Path) -> None:
    # Requirement: preserve bytes and relative links, granting read/execute to the step UID.
    volume = tmp_path / "volume"
    install(image, volume)
    python = volume / "python/bin/python3"
    assert set(volume.iterdir()) == {volume / "python", volume / "script.py"}
    assert python.readlink() == Path("python3.12")
    assert python.read_bytes() == bytes(range(256))
    assert (volume / "script.py").read_bytes() == b"raise SystemExit(42)\n"
    assert S_IMODE(python.stat().st_mode) == 0o755


@pytest.mark.parametrize("link", ["../../../outside", "/outside", "missing", "loop"])
def test_invalid_link_refused_before_copy(image: Path, tmp_path: Path, link: str) -> None:
    # Requirement: neither dangling nor escaping links may enter the step's filesystem.
    (tmp_path / "outside").touch()
    (image / "python/bin/loop").symlink_to(link)
    volume = tmp_path / "volume"
    with pytest.raises(OSError):
        install(image, volume)
    assert not list(volume.iterdir())


def test_occupied_mount_is_not_merged(image: Path, tmp_path: Path) -> None:
    # Requirement: a stale or interrupted installation must never be reused.
    volume = tmp_path / "volume"
    (volume / ".partial").touch()
    with pytest.raises(FileExistsError):
        install(image, volume)
    assert list(volume.iterdir()) == [volume / ".partial"]
