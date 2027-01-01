"""Build the macOS helper. Only --sign on the protected release runner can export it."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib.metadata
import json
import os
import plistlib
import re
import subprocess
import tempfile
import tomllib
import zipfile
from contextlib import suppress
from pathlib import Path

from packaging.version import Version

from conductor.providers._apple import installation, protocol


def run(*args: str | Path) -> str:
    return subprocess.run(
        args, check=True, stdout=subprocess.PIPE, text=True, timeout=1800
    ).stdout.strip()


def package(app: Path, archive: Path) -> None:
    with zipfile.ZipFile(archive, "x", compression=zipfile.ZIP_DEFLATED) as bundle:
        for path in sorted(app.rglob("*")):
            if path.is_file():
                bundle.write(path, path.relative_to(app.parent))


async def check_build(helper: Path, version: str) -> None:
    """Probe the verified executable without starting inference or requiring a ready model."""
    process = await asyncio.create_subprocess_exec(
        helper,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        limit=protocol.MAX_FRAME_BYTES,
        env={"PATH": "/usr/bin:/bin"},
    )
    assert process.stdin and process.stdout
    try:
        async with asyncio.timeout(30):
            process.stdin.write(protocol.encode("describe", "release", {}))
            await process.stdin.drain()
            response = protocol.decode(await process.stdout.readline(), "release", "describe")
        if response["kind"] != "result" or response["version"] != version:
            raise SystemExit("Helper did not report the expected build and protocol")
        process.stdin.close()
        async with asyncio.timeout(5):
            if await process.stdout.read(1):
                raise SystemExit("Unexpected output after helper protocol response")
            if await process.wait():
                raise SystemExit("Helper failed to exit cleanly")
    except TimeoutError:
        raise SystemExit("Timed out waiting for helper response or exit") from None
    except (protocol.AppleError, ValueError, OSError):
        raise SystemExit("Invalid helper protocol response") from None
    finally:
        if process.returncode is None:
            process.stdin.close()
            with suppress(ProcessLookupError):
                process.kill()
            # A paused stdout pipe can prevent wait() completing even after a kill.
            async with asyncio.timeout(5):
                while await process.stdout.read(65536):
                    pass
                await process.wait()


def sign(app: Path, tag: str, destination: Path) -> None:
    identity = os.environ.get("APPLE_SIGNING_IDENTITY", "")
    if os.environ.get("APPLE_TEAM_ID") != installation.TEAM_ID or not re.fullmatch(
        "[0-9A-Fa-f]{40}", identity
    ):
        raise SystemExit(
            "Configure the approved Apple team and Developer ID certificate fingerprint"
        )

    run(
        "/usr/bin/codesign",
        "--force",
        "--timestamp",
        "--options",
        "runtime",
        "--sign",
        identity,
        app,
    )
    run("/usr/bin/codesign", "--verify", "--strict", f"-R={installation._REQUIREMENT}", app)
    submission = app.parent / "submit.zip"
    package(app, submission)
    result = run(
        "xcrun",
        "notarytool",
        "submit",
        submission,
        "--keychain-profile",
        "conductor-apple",
        "--wait",
        "--output-format",
        "json",
    )
    if json.loads(result)["status"] != "Accepted":
        raise SystemExit("Apple notarization did not return Accepted")
    run("xcrun", "stapler", "staple", app)
    run("xcrun", "stapler", "validate", app)
    archive = app.parent / installation.ASSET
    package(app, archive)
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    checksum = archive.with_suffix(".zip.sha256")
    checksum.write_bytes(f"{digest}  {archive.name}\n".encode("ascii"))
    # Round-trip the final bytes through the same extraction and trust checks
    # users get. Only the release job has developer tools to check the staple.
    installed = installation.install_archive(archive, tag)
    run("xcrun", "stapler", "validate", installed.parents[2])
    asyncio.run(check_build(installation.resolve_helper(), str(Version(tag[1:]))))
    destination.mkdir()
    archive.replace(destination / archive.name)
    checksum.replace(destination / checksum.name)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as stream:
        print(f"sha256={digest}", file=stream)
    print(f"Candidate {tag}: {digest}  {archive.name}")


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sign", action="store_true")
    args = parser.parse_args()
    raw = tomllib.loads(Path("pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    tag = f"v{raw}"
    version = importlib.metadata.version("conductor-cli")
    if str(Version(raw)) != version:
        raise SystemExit("Installed CLI does not match pyproject.toml")
    if os.getenv("GITHUB_REF_TYPE") == "tag" and os.getenv("GITHUB_REF_NAME") != tag:
        raise SystemExit("Tag does not match pyproject.toml")
    if run("uname", "-m") != "arm64" or Version(
        run("xcrun", "--sdk", "macosx", "--show-sdk-version")
    ) < Version("27"):
        raise SystemExit("An arm64 runner with the macOS 27+ SDK is required")
    run("bash", "native/conductor-apple/test.sh")
    with tempfile.TemporaryDirectory(dir=Path.cwd()) as work:
        app = Path(work) / installation.APP
        executable = app / installation.EXECUTABLE
        executable.parent.mkdir(parents=True)
        run("bash", "native/conductor-apple/build.sh", version, executable)
        if run("lipo", "-archs", executable) != "arm64":
            raise SystemExit("Expected a thin arm64 helper")
        if args.sign:
            info = {
                "CFBundleIdentifier": installation.IDENTIFIER,
                "CFBundleExecutable": executable.name,
                "CFBundleName": "ConductorApple",
                "CFBundlePackageType": "APPL",
                "CFBundleVersion": Version(version).base_version,
                "LSMinimumSystemVersion": "27.0",
                "ConductorVersion": version,
                "ConductorProtocol": "1",
            }
            (app / "Contents/Info.plist").write_bytes(plistlib.dumps(info))
            sign(app, tag, Path("apple-dist"))


if __name__ == "__main__":
    main()
