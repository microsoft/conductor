"""Explicitly compile and install the bundled Swift sources on the user's Mac."""

from __future__ import annotations

import argparse
import asyncio
import os
import subprocess
import tempfile
from contextlib import suppress
from pathlib import Path

from packaging.version import Version

from conductor.exceptions import ProviderError
from conductor.filesystem import exists_strict
from conductor.providers._apple import installation, protocol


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


def _compile(work: Path, version: str, executable: Path) -> None:
    xcrun = ["/usr/bin/xcrun", "--sdk", "macosx"]
    env = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "TMPDIR": str(work)}
    try:
        sdk = subprocess.run(
            [*xcrun, "--show-sdk-version"],
            cwd=work,
            env=env,
            check=True,
            timeout=30,
            stdout=subprocess.PIPE,
            text=True,
        ).stdout.strip()
        if Version(sdk) < Version("27"):
            raise ValueError
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise SystemExit(
            "Install or update Xcode Command Line Tools with the macOS 27+ SDK "
            "(xcode-select --install)."
        ) from exc
    version_file = work / "Version.swift"
    version_file.write_text(f'let buildVersion = "{version}"\n', encoding="ascii")
    subprocess.run(
        [
            *xcrun,
            "swiftc",
            "-swift-version",
            "6",
            "-target",
            "arm64-apple-macosx27.0",
            "-module-cache-path",
            work / "cache",
            "-O",
            "-parse-as-library",
            *installation.SOURCES,
            version_file,
            "-o",
            executable,
        ],
        cwd=work,
        env=env,
        check=True,
        timeout=600,
    )


def _activate(staged: Path, directory: Path) -> None:
    if not exists_strict(directory):
        os.replace(staged, directory)
        return
    # Darwin's RENAME_SWAP keeps the previous executable and receipt together
    # until the verified replacement is visible.
    import ctypes

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.renamex_np(os.fsencode(staged), os.fsencode(directory), 0x00000002):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def install() -> Path:
    """Compile in private staging space and probe before atomic activation."""
    directory, version = installation.location()
    directory.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory.parent) as temp:
        work = Path(temp)
        staged = work / "local"
        staged.mkdir(mode=0o700)
        executable = staged / installation.EXECUTABLE
        _compile(work, version, executable)
        executable.chmod(0o700)
        record = staged / installation.RECEIPT
        record.write_bytes(installation.receipt(executable, version))
        record.chmod(0o600)
        installation.verify(staged, version)
        asyncio.run(check_build(executable, version))
        _activate(staged, directory)
    return directory / installation.EXECUTABLE


def main() -> None:
    argparse.ArgumentParser(description=__doc__).parse_args()
    try:
        path = install()
    except (ProviderError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(f"Apple helper build failed: {exc}") from exc
    print(f"Installed {path}\nRun conductor doctor --provider apple --check to verify readiness.")


if __name__ == "__main__":
    main()
