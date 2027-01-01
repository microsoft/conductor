"""Run the POSIX installer against recording release, uv, and service fakes."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from .test_install_script_service import World, _fake_release

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX installer")


def _sandbox(root: Path, kind: str = "launchd", *, installed: str = "1.0.0") -> World:
    world = World(root, kind).setup()
    _fake_release(world, installed=installed, latest="2.0.0")
    # Keep the manager and release fakes, adding just the Apple platform and
    # asset responses. Record the exact URL uv sees, including prerelease names.
    (world.bin / "uname").write_text(
        '#!/bin/sh\ncase "$1" in -m) echo "${ARCH:-arm64}";; *) echo "$FAKE_UNAME";; esac\n'
    )
    sw_vers = world.bin / "sw_vers"
    sw_vers.write_text('#!/bin/sh\necho "${OS_VERSION:-27.0}"\n')
    sw_vers.chmod(0o755)
    for name, script in (
        (
            "curl",
            """
case "$*" in
  *conductor-apple-*)
    echo "asset $*" >> "$FAKE_STATE/ops.log"
    [ "${NO_DOWNLOAD:-}" != 1 ] || exit 22
    while [ "$1" != -o ]; do shift; done
    printf 'fixture' > "$2"
    exit 0 ;;
esac
""",
        ),
        ("uv", 'echo "argv $*" >> "$FAKE_STATE/ops.log"\n'),
    ):
        original = world.bin / name
        original.rename(original.with_suffix(".orig"))
        original.write_text("#!/bin/sh\n" + script + 'exec "$0.orig" "$@"\n')
        original.chmod(0o755)
    return world


@pytest.mark.parametrize(
    "installed,tag,wheel",
    [
        ("1.0.0", "", "2.0.0"),
        ("2.0.0", "v2.0.0", "2.0.0"),
        ("2.0.0", "v1.2.3-beta.4", "1.2.3b4"),
    ],
)
def test_exact_release_helper_before_service_refresh(
    tmp_path: Path, installed: str, tag: str, wheel: str
) -> None:
    world = _sandbox(tmp_path, installed=installed)
    world.seed(enabled=False)
    args = ["--release", tag] if tag else []
    result = world.run(*args, "--extras", "service", source=False)
    assert result.returncode == 0, result.out
    base = f"https://github.com/microsoft/conductor/releases/download/{tag or 'v2.0.0'}"
    ops = "\n".join(result.ops)
    assert f"conductor-cli[service] @ {base}/conductor_cli-{wheel}-py3-none-any.whl" in ops
    assert f"{base}/conductor-apple-darwin-arm64.zip.sha256" in ops
    assert f"{base}/conductor-apple-darwin-arm64.zip\n" in ops
    helper = f"python {world.new_interpreter} -I -m conductor.providers._apple.installation"
    assert result.index("uv tool install end") < result.index("asset") < result.index(helper)
    assert result.ops[result.index(helper)].endswith(f".zip {tag or 'v2.0.0'}")
    assert result.index(helper) < result.index("conductor service install --no-start")
    assert not world.running and not world.enabled
    assert "Verified and installed the Apple helper" in result.out


@pytest.mark.parametrize("failure", ["download", "verification", "base"])
def test_optional_failure_does_not_mask_base_upgrade_or_break_recovery(
    tmp_path: Path, failure: str
) -> None:
    world = _sandbox(tmp_path)
    world.seed()
    if failure == "verification":
        (world.root / "templates/python").write_text(
            '#!/bin/sh\ncase "$*" in *installation*) exit 1;; esac\n'
        )
    result = world.run(
        source=False,
        NO_DOWNLOAD=str(int(failure == "download")),
        FAKE_UV_INSTALL="network" if failure == "base" else "ok",
    )
    if failure == "base":
        assert result.returncode == 1, result.out
        assert "uv tool install failed" in result.out
        assert not result.has("asset")
    else:
        assert result.returncode == 0, result.out
        assert "The base CLI remains usable" in result.out
        assert "install.sh --release v2.0.0" in result.out
        assert "Verified and installed" not in result.out
    assert world.running and world.enabled, result.out


@pytest.mark.parametrize(
    "kind,arch,os_version,custom",
    [
        ("systemd", "arm64", "27", False),
        ("launchd", "x86_64", "27", False),
        ("launchd", "arm64", "26", False),
        ("launchd", "arm64", "27", True),
    ],
)
def test_unrelated_installs_never_request_the_helper(
    tmp_path: Path, kind: str, arch: str, os_version: str, custom: bool
) -> None:
    world = _sandbox(tmp_path, kind)
    result = world.run(source=custom, ARCH=arch, OS_VERSION=os_version)
    assert result.returncode == 0, result.out
    assert not result.has("asset")
    assert not any("conductor_cli-" in op or "_apple.installation" in op for op in result.ops)


def test_same_version_explicit_repair_avoids_already_current_shortcut(tmp_path: Path) -> None:
    world = _sandbox(tmp_path, installed="2.0.0")
    current = world.run(source=False)
    assert not current.has("uv tool install")
    assert "install.sh --release v2.0.0" in current.out
    repair = world.run("--release", "v2.0.0", source=False)
    assert repair.returncode == 0, repair.out
    assert repair.has("asset")
