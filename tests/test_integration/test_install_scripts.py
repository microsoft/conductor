"""End-to-end tests for ``install.ps1`` (Windows) and ``install.sh`` (POSIX).

These tests build versioned wheels of ``conductor-cli``, install them into
isolated ``UV_TOOL_DIR`` sandboxes via the install scripts, and verify the
resulting binaries respond correctly.

Run with::

    uv run pytest -m install_scripts -v

Excluded from the default ``make test`` run, and auto-skipped by plain
``pytest`` / ``pytest -m "not performance"`` invocations (and CI's main test
job) via the ``tests/conftest.py`` collection hook — see issue #331. Without
that hook, these tests would run under any of those invocations; combined
with ``install.sh``'s ``find_running_conductor()`` scanning the whole *host*
process table, a test that opts into ``--auto-stop`` could SIGTERM-kill an
unrelated live ``conductor run --web-bg`` process. ``run_install_script()``
now defaults to ``auto_stop=False`` for the same reason.

The tests are deliberately Windows-focused because the upgrade reliability
problems they exercise are Windows-specific (file locking on a venv whose
``python.exe`` is the running interpreter). The POSIX tests still run as a
parity sanity check.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

from .install_scripts_helpers import (
    INSTALL_PS1,
    IS_WINDOWS,
    InstallResult,
    Sandbox,
    WheelPair,
    get_installed_version,
    run_install_script,
    seed_install,
)

pytestmark = pytest.mark.install_scripts


# ---------------------------------------------------------------------------
# Helpers local to this module
# ---------------------------------------------------------------------------


def _assert_install_ok(result: InstallResult, version: str) -> None:
    assert result.returncode == 0, f"install script failed:\n{result.combined}"
    # The script prints "[OK] Verified: conductor v0.0.2 ..." or similar; tolerate
    # cases where post-install verify fell back to a warning.
    assert "Conductor" in (result.stdout + result.stderr) or "conductor" in (
        result.stdout + result.stderr
    )


_SHIM_SOURCE = Path(__file__).parent / "_uv_shim.py"

# A phrase that appears only in the scripts' blocked-index guidance -- not in
# the git-host guidance, and not in any generic failure message. Asserting on
# the guidance body rather than the one-line terminator is what distinguishes
# "the user was told how to fix this" from "the run failed".
INDEX_GUIDANCE_MARKER = "public Python package index"


def _install_uv_shim(sandbox: Sandbox, mode: str = "lock-once") -> dict[str, str]:
    """Install a ``uv`` shim that fakes a canned failure.

    ``mode`` selects the failure the shim injects — ``lock-once`` (a
    Windows file-lock error on the first install only) or
    ``network-always`` (a blocked-package-index error on every install).
    See ``_uv_shim.py``'s docstring.

    Returns an ``extra_env`` mapping that callers should merge into the
    install script's environment. The mapping prepends the shim's
    directory to ``PATH`` (so bare-``uv`` resolution finds the shim
    first), captures the real ``uv`` path for the shim to defer to, and
    points the shim at a per-sandbox state file.

    The shim itself lives in ``_uv_shim.py`` next to this file; see that
    module's docstring for behavior. The shim intercepts only
    ``uv tool install --force`` calls and forwards every other ``uv``
    invocation to the real binary.

    Why this approach (Option B from issue #174): no synthetic Win32 file
    handle can simultaneously trigger ``Test-LockError`` AND let
    ``Move-ConductorToolDirAside`` succeed against modern uv on Windows.
    Without ``FILE_SHARE_DELETE``, NTFS blocks the parent-directory
    rename; with it, Rust ≥ 1.66's POSIX-semantics unlinks bypass the
    lock entirely. See PR #177 for the full investigation. The shim
    trades fidelity-to-real-Windows-locks for a deterministic test of
    the install scripts' control flow — which is the actually
    load-bearing invariant the test should protect.
    """
    real_uv = shutil.which("uv")
    if not real_uv:
        raise RuntimeError("could not locate `uv` on PATH for shim setup")

    shim_dir = sandbox.root / "uv-shim"
    shim_dir.mkdir()
    shim_py = shim_dir / "_uv_shim.py"
    shutil.copy(_SHIM_SOURCE, shim_py)

    # Use the test runner's sys.executable (absolute path) so the shim
    # works regardless of what's on PATH inside the install script's env.
    if IS_WINDOWS:
        # uv.bat: PowerShell's bare-command resolution finds .bat via PATHEXT.
        (shim_dir / "uv.bat").write_text(
            f'@echo off\r\n"{sys.executable}" "{shim_py}" %*\r\n',
            encoding="utf-8",
        )
    else:
        shim_exe = shim_dir / "uv"
        shim_exe.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" "{shim_py}" "$@"\n',
            encoding="utf-8",
        )
        shim_exe.chmod(0o755)

    return {
        "PATH": str(shim_dir) + os.pathsep + os.environ.get("PATH", ""),
        "CONDUCTOR_TEST_REAL_UV": real_uv,
        "CONDUCTOR_TEST_SHIM_STATE": str(shim_dir / "state"),
        "CONDUCTOR_TEST_SHIM_MODE": mode,
        # Clear any index override the developer's own shell exports. The
        # scripts echo it, which would satisfy a "UV_DEFAULT_INDEX appears in
        # the output" assertion from the echo line rather than the guidance.
        "UV_DEFAULT_INDEX": "",
        "UV_INDEX_URL": "",
    }


def _shim_attempts(shim_env: dict[str, str]) -> int:
    """Number of ``uv tool install --force`` calls the shim intercepted."""
    state = Path(shim_env["CONDUCTOR_TEST_SHIM_STATE"])
    return int(state.read_text()) if state.exists() else 0


def _kill(proc: subprocess.Popen) -> None:
    """Best-effort kill + reap. Surfaces leaks to stderr instead of swallowing."""
    try:
        proc.kill()
    except OSError as exc:
        print(f"WARNING: kill(pid={proc.pid}) failed: {exc!r}", file=sys.stderr)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        print(
            f"WARNING: subprocess pid={proc.pid} did not exit within 10s after kill; "
            f"may leak a file handle into pytest tmp_path teardown",
            file=sys.stderr,
        )


def _run_pwsh(script: str) -> subprocess.CompletedProcess[str]:
    """Run a PowerShell snippet via ``powershell.exe -Command`` (Windows-only).

    Sets the standard non-interactive flags so the snippet can't pop a prompt
    or load a profile. Returns the completed process; callers do their own
    assertion on returncode/stdout/stderr.
    """
    return subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            script,
        ],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_fresh_install(sandbox: Sandbox, wheels: WheelPair) -> None:
    """Install into an empty sandbox; verify version is reported correctly."""
    result = run_install_script(sandbox, source=wheels.new)
    _assert_install_ok(result, "0.0.2")
    assert sandbox.conductor_exe.exists(), (
        f"conductor exe not at {sandbox.conductor_exe} after install:\n{result.combined}"
    )
    version = get_installed_version(sandbox)
    assert version == "0.0.2", f"expected 0.0.2, got {version!r}\n{result.combined}"


@pytest.mark.skipif(IS_WINDOWS, reason="POSIX shell-profile isolation check")
def test_install_does_not_touch_shell_profiles(
    sandbox: Sandbox, wheels: WheelPair, tmp_path: Path
) -> None:
    """The install script must not edit the user's shell profiles under test.

    Regression guard: ``install.sh`` once ran ``uv tool update-shell``
    unconditionally, which appended each test's throwaway
    ``UV_TOOL_BIN_DIR`` to the developer's real ``~/.zshenv`` and shadowed
    their actual conductor install with a stale ``v0.0.2`` test fixture
    (``uv tool update-shell`` deliberately edits the shell and ignores
    ``UV_NO_MODIFY_PATH``). The install scripts now honor
    ``CONDUCTOR_INSTALL_SKIP_PATH_UPDATE=1`` — set by default in
    :func:`run_install_script` — to skip that step.
    """
    fake_home = tmp_path / "home"
    fake_home.mkdir()

    result = run_install_script(sandbox, source=wheels.new, extra_env={"HOME": str(fake_home)})
    _assert_install_ok(result, "0.0.2")

    assert "Skipping shell PATH update" in result.combined, (
        f"install script did not honor CONDUCTOR_INSTALL_SKIP_PATH_UPDATE:\n{result.combined}"
    )

    profiles = (".zshenv", ".zshrc", ".zprofile", ".bashrc", ".bash_profile", ".profile")
    touched = [name for name in profiles if (fake_home / name).exists()]
    assert not touched, (
        f"install script modified shell profiles {touched} despite skip hook:\n{result.combined}"
    )


def test_upgrade_clean(sandbox: Sandbox, wheels: WheelPair) -> None:
    """Seed an old install; upgrade via the install script; verify new version."""
    seed_install(sandbox, wheels.old)
    assert get_installed_version(sandbox) == "0.0.1"

    result = run_install_script(sandbox, source=wheels.new)
    _assert_install_ok(result, "0.0.2")
    assert get_installed_version(sandbox) == "0.0.2", (
        f"upgrade did not produce 0.0.2:\n{result.combined}"
    )


def test_upgrade_clears_stale_old_files(sandbox: Sandbox, wheels: WheelPair) -> None:
    """Stale ``*.exe.old`` files from prior failed updates must not block install."""
    seed_install(sandbox, wheels.old)

    if IS_WINDOWS:
        scripts = sandbox.tool_dir / "conductor-cli" / "Scripts"
    else:
        scripts = sandbox.tool_dir / "conductor-cli" / "bin"
    stale = scripts / "conductor.exe.old"
    stale.write_bytes(b"stale")
    assert stale.exists()

    result = run_install_script(sandbox, source=wheels.new)
    _assert_install_ok(result, "0.0.2")
    assert get_installed_version(sandbox) == "0.0.2"
    # Stale file should be gone after install
    assert not stale.exists(), f"stale .old file survived install:\n{result.combined}"


@pytest.mark.skipif(not IS_WINDOWS, reason="install.ps1 rename-fallback is Windows-specific")
def test_upgrade_with_running_process_uses_rename_fallback(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """Verify the install.ps1 rename-fallback control flow end-to-end.

    Installs a ``uv`` shim (see ``_install_uv_shim``) that intercepts the
    first ``uv tool install --force`` call and returns a canned lock-error
    matching ``Test-LockError``'s needles. ``install.ps1`` must then:

    1. Detect the lock error and log ``"Install blocked by a file lock"``.
    2. Call ``Move-ConductorToolDirAside`` and log
       ``"Moved existing install to <path>"`` once the rename succeeds.
    3. Retry ``uv tool install --force`` — which now hits the real ``uv``
       (the shim only fakes attempt #1) and installs into a fresh
       ``conductor-cli`` directory.
    4. Report success and verify the new version responds.

    All three assertions below are load-bearing — see issue #174 for what
    happens when they're missing (the test passes whenever ``uv tool
    install --force`` happens to succeed on the first attempt, silently
    masking regressions in ``Test-LockError`` or
    ``Move-ConductorToolDirAside``).

    Uses ``-Force`` to skip the running-process safety check; the shim
    deliberately produces only the lock-error diagnostic and isn't a
    ``conductor.exe`` process so wouldn't trip that check anyway.
    """
    seed_install(sandbox, wheels.old)

    result = run_install_script(
        sandbox, source=wheels.new, force=True, extra_env=_install_uv_shim(sandbox)
    )

    _assert_install_ok(result, "0.0.2")
    version = get_installed_version(sandbox)
    assert version == "0.0.2", f"expected 0.0.2, got {version!r}\n{result.combined}"

    # Load-bearing assertions for issue #174 — these prove the fallback
    # ran end-to-end. Without them, this test would pass even if
    # Test-LockError or Move-ConductorToolDirAside silently regressed.
    assert "Install blocked by a file lock" in result.combined, (
        "rename-fallback did not trigger; install.ps1 didn't recognize the "
        "shim's canned lock-error as a lock-shaped failure. Did "
        f"Test-LockError's needle list change?\n{result.combined}"
    )
    assert "Moved existing install to" in result.combined, (
        "Move-ConductorToolDirAside did not log the renamed-aside path; "
        f"the rename either failed or the success log was removed:\n{result.combined}"
    )


def test_blocked_package_index_reports_guidance_and_skips_retries(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """A blocked package index must be diagnosed, not retried into the ground.

    Networks that block the public Python index (managed corporate devices
    in particular) make ``uv tool install`` fail with a fetch/403/DNS-shaped
    error. uv has already exhausted *its own* retries by then, so the
    install scripts' 2s/5s/10s backoff cannot help — it only delays the one
    message that does. Before this was classified, the user saw three silent
    retries and then generic file-lock advice (including a suggestion to add
    a Windows Defender exclusion), which is both useless and actively
    misleading for a network policy block.

    Drives the shim in ``network-always`` mode and asserts the scripts:

    1. Stop after a single ``uv tool install --force`` attempt.
    2. Name the actual problem (the package index was unreachable).
    3. Point at ``UV_DEFAULT_INDEX``, which is the setting that fixes it —
       and specifically *not* at pip's config, which uv never reads.

    Assertion 1 is the one that protects the *skip-the-retries* behavior
    specifically. Deleting the classifier outright would fail assertions
    2-4 as well, since the guidance would never print — but the classifier
    is also consulted after the retry loop, so removing only the early exit
    would leave 2-4 passing after four attempts and 17 seconds. Assertion 1
    is the only one that notices.
    """
    shim_env = _install_uv_shim(sandbox, mode="network-always")
    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"

    attempts = _shim_attempts(shim_env)
    assert attempts == 1, (
        f"expected the install script to stop after 1 attempt on a blocked "
        f"index, but uv was invoked {attempts} times. The early exit on a "
        f"definitive index block (is_definitive_index_block / "
        f"Test-DefinitiveIndexBlock) either regressed or no longer matches "
        f"uv's error text.\n{result.combined}"
    )

    combined = result.combined
    assert INDEX_GUIDANCE_MARKER in combined, (
        f"install script did not name the blocked index as the cause:\n{combined}"
    )
    assert "UV_DEFAULT_INDEX" in combined, (
        f"install script did not point at the setting that fixes this:\n{combined}"
    )
    assert "does not read pip" in combined, (
        "guidance must say uv ignores pip's config -- otherwise users follow "
        f"`pip config set global.index-url` and it silently does nothing:\n{combined}"
    )
    # Defender-exclusion advice is for file-lock failures. Suggesting it for a
    # policy-enforced network block tells the user to poke at security tooling
    # over a problem it did not cause. `Add-MpPreference` only exists in
    # install.ps1, so the POSIX leg needs its own witness: install.sh's
    # generic terminator, which is what prints when the classifier misses.
    assert "Add-MpPreference" not in combined, (
        f"Defender-exclusion advice leaked into the blocked-index path:\n{combined}"
    )
    assert "failed after retries" not in combined, (
        f"blocked index fell through to the generic failure message:\n{combined}"
    )


def test_blocked_index_offers_credential_safe_pip_bridge(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """Offer a bridge without reading or printing the configured index URL."""
    shim_env = _install_uv_shim(sandbox, mode="network-always")

    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"
    combined = result.combined
    assert "If pip already works" in combined
    if IS_WINDOWS:
        expected = (
            "      $pipIndex = pip config get global.index-url 2>$null\n"
            "      if ($pipIndex) {\n"
            '          $env:UV_DEFAULT_INDEX = "internal=$pipIndex"\n'
            "          irm https://aka.ms/conductor/install.ps1 | iex\n"
            "      } else {\n"
            '          Write-Host "No pip global.index-url; '
            'use the approved mirror URL above."\n'
            "      }\n"
        )
    else:
        expected = (
            '      pip_index="$(pip config get global.index-url 2>/dev/null || true)"\n'
            '      if [ -n "$pip_index" ]; then\n'
            '          export UV_DEFAULT_INDEX="internal=${pip_index}"\n'
            "          curl -sSfL https://aka.ms/conductor/install.sh | sh\n"
            "      else\n"
            "          printf '%s\\n' "
            "'No pip global.index-url; use the approved mirror URL above.'\n"
            "      fi\n"
        )
    assert expected in combined


def test_ordinary_failure_still_retries_and_shows_no_index_guidance(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """The negative direction: a plain build failure must be left alone.

    This is the guard against the classifier over-firing. A user whose
    build dies on a missing system header must still get the full retry
    schedule (a genuinely transient local failure may heal) and must *not*
    be told to configure ``UV_DEFAULT_INDEX`` — advice that cannot possibly
    help and that sends them chasing a network problem they do not have.

    Without this test the classifier can widen indefinitely and nothing
    notices; the blocked-index test above passes either way.
    """
    shim_env = _install_uv_shim(sandbox, mode="other-always")
    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"

    attempts = _shim_attempts(shim_env)
    assert attempts == 4, (
        f"an ordinary build failure must use the full retry schedule, but uv "
        f"was invoked {attempts} times. The classifier is over-firing.\n{result.combined}"
    )

    combined = result.combined
    assert INDEX_GUIDANCE_MARKER not in combined, (
        f"index guidance printed for a failure that is not an index problem:\n{combined}"
    )
    assert "UV_DEFAULT_INDEX" not in combined, (
        f"a build failure must not send the user to configure an index:\n{combined}"
    )


def test_transient_blip_does_not_cut_the_retry_schedule_short(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """A connection blip must not be mistaken for a blocked index.

    ``connection reset`` is a network fault but not evidence that uv gave
    up — unlike ``request failed after``/``403``, a retry really can fix
    it. Treating every network-shaped string as definitive traded a working
    install for a faster wrong answer: one blip mid-run would abort the
    remaining attempts *and* report the run as a blocked index, even when
    the persistent failure was an ordinary build error.

    The shim emits a blip on attempt 2 only, with a build failure either
    side, so the run must go the distance and be reported as what it
    finally failed on.
    """
    shim_env = _install_uv_shim(sandbox, mode="transient-then-other")
    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"

    attempts = _shim_attempts(shim_env)
    assert attempts == 4, (
        f"a transient blip must not abort the retry schedule, but uv was "
        f"invoked only {attempts} times.\n{result.combined}"
    )
    assert INDEX_GUIDANCE_MARKER not in result.combined, (
        f"a blip on one attempt relabeled the whole run as a blocked index:\n{result.combined}"
    )


def test_blocked_index_on_a_later_attempt_still_short_circuits(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """The early exit must be evaluated on every attempt, not just the first.

    An install can fail for an unrelated reason once and hit the blocked
    index on the retry. Classifying only the first attempt left the POSIX
    script burning the full 17s backoff while Windows stopped at two — the
    same input producing different behavior on the two platforms.
    """
    shim_env = _install_uv_shim(sandbox, mode="network-after-first")
    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"

    attempts = _shim_attempts(shim_env)
    assert attempts == 2, (
        f"expected the script to stop on the attempt that hit the block "
        f"(2), but uv was invoked {attempts} times.\n{result.combined}"
    )
    assert INDEX_GUIDANCE_MARKER in result.combined, (
        f"a block arriving on attempt 2 was not diagnosed:\n{result.combined}"
    )


def test_lock_fallback_does_not_starve_the_index_classifier(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """Output matching *both* classifiers must still reach the index branch.

    A TLS-inspecting proxy can produce a fetch failure and a permission
    error in the same output — plausible on exactly the managed devices
    this feature targets. ``install.ps1`` runs its lock fallback first and
    then ``continue``s, and the fallback's guard used to be the *result* of
    the rename. ``Move-ConductorToolDirAside`` returns ``$null`` when there
    is no existing tool dir (a fresh install), so the guard never flipped,
    the branch fired on all four attempts, and the index classifier was
    never reached — restoring the exact pre-feature behavior, Defender
    advice included.

    Deliberately run against a *fresh* sandbox (no ``seed_install``), since
    that is the case that regressed. Needs no ``skipif``: install.sh has no
    lock branch, so it classifies on attempt 1 and stops even sooner.
    """
    shim_env = _install_uv_shim(sandbox, mode="lock-and-network-always")
    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"

    attempts = _shim_attempts(shim_env)
    assert attempts <= 2, (
        f"the lock fallback starved the index classifier: uv was invoked "
        f"{attempts} times instead of stopping once the block was seen."
        f"\n{result.combined}"
    )
    assert INDEX_GUIDANCE_MARKER in result.combined, (
        f"an error matching both classifiers was never diagnosed as an index "
        f"block:\n{result.combined}"
    )


def test_unreachable_git_host_is_not_reported_as_a_blocked_index(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    """A blocked github.com must not be diagnosed as a blocked package index.

    The installer fetches Conductor itself from ``git+https://github.com/...``,
    and uv words a failed git fetch with the same "failed to fetch" phrase it
    uses for the index. Matching that phrase alone told a user whose network
    blocks github.com that their *package index* was the problem — so they
    would set a perfectly correct ``UV_DEFAULT_INDEX``, fail identically, and
    conclude the index URL was wrong. github.com is on the primary path for
    every real install, so this is not an edge case.
    """
    shim_env = _install_uv_shim(sandbox, mode="git-host-always")
    result = run_install_script(sandbox, source=wheels.new, force=True, extra_env=shim_env)

    assert result.returncode != 0, f"install should have failed:\n{result.combined}"

    combined = result.combined
    assert INDEX_GUIDANCE_MARKER not in combined, (
        f"a git-remote failure was misdiagnosed as a blocked package index:\n{combined}"
    )
    assert "github.com" in combined, (
        f"guidance did not name the host that was actually unreachable:\n{combined}"
    )


def test_running_process_auto_stop_kills_and_continues(sandbox: Sandbox, wheels: WheelPair) -> None:
    """``--auto-stop`` must stop other conductor processes and proceed.

    Spawns the real ``conductor.exe`` (not python.exe) so it shows up under
    ``Get-CimInstance Win32_Process -Filter "Name = 'conductor.exe'"``.
    Uses ``conductor run`` with a workflow containing an unconditional human
    gate so the process hangs on stdin; with ``--auto-stop`` (and no
    ``--force``) the install script detects the running process, stops it,
    and proceeds to a successful install.
    """
    if not IS_WINDOWS:
        pytest.skip("running-process detection only wired for Windows in this test")

    seed_install(sandbox, wheels.old)

    # A minimal workflow that immediately hits a human gate (waiting on stdin).
    wf = sandbox.root / "wait.yaml"
    wf.write_text(
        "name: wait\n"
        "agents:\n"
        "  - name: pause\n"
        "    type: human_gate\n"
        "    prompt: 'paused'\n"
        "    options: ['continue']\n",
        encoding="utf-8",
    )

    proc = subprocess.Popen(
        [str(sandbox.conductor_exe), "run", str(wf)],
        env=sandbox.env(),
        cwd=str(sandbox.root),
        stdin=subprocess.PIPE,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        time.sleep(3.0)  # let it boot and reach the gate
        # With --auto-stop (and no --force), the install script kills the
        # running conductor and proceeds. Verify the install ultimately
        # succeeds.
        result = run_install_script(sandbox, source=wheels.new, force=False, auto_stop=True)
    finally:
        _kill(proc)

    _assert_install_ok(result, "0.0.2")
    assert get_installed_version(sandbox) == "0.0.2", result.combined


@pytest.mark.skipif(not IS_WINDOWS, reason="PowerShell required to test irm | iex parse path")
def test_install_ps1_parses_via_iex_pipeline() -> None:
    """``install.ps1`` must parse cleanly when delivered via ``irm | iex``.

    The README install command is::

        irm https://aka.ms/conductor/install.ps1 | iex

    ``Invoke-RestMethod`` returns the body as a single string. If the file
    starts with a UTF-8 BOM (``EF BB BF``), the BOM survives as ``U+FEFF``
    at index 0 and PowerShell's in-memory parser (``Invoke-Expression`` /
    ``[ScriptBlock]::Create``) chokes on the first real token after the
    comment header, producing::

        Unexpected attribute 'CmdletBinding'.

    The existing tests in this module all use ``powershell.exe -File
    install.ps1``, which uses PowerShell's file loader. The file loader
    detects the BOM as an encoding sniff and *strips* it from the string
    before parsing.  ``Invoke-RestMethod``, by contrast, decodes the HTTP
    body without that special handling, so the U+FEFF survives as a
    literal character that ``iex`` / ``[ScriptBlock]::Create`` then sees
    at offset 0.  This test mirrors the ``irm`` path exactly by reading
    the raw bytes with ``ReadAllBytes`` and decoding via
    ``Encoding.UTF8.GetString`` (which preserves the BOM in the returned
    string), then handing the result to ``[ScriptBlock]::Create``, which
    is what ``Invoke-Expression`` uses internally to parse its input.
    It does **not** execute the script, so it's safe and fast.

    DO NOT swap ``ReadAllBytes`` + ``UTF8.GetString`` for ``ReadAllText``:
    the one-arg ``ReadAllText`` overload constructs a ``StreamReader`` with
    ``detectEncodingFromByteOrderMarks: true``, which silently *consumes*
    the BOM. That would make this test a tautology and miss the regression.
    """
    # Build the PowerShell snippet via a Python f-string, embedding the
    # script path inside a PowerShell single-quoted string. Escape any ``'``
    # in the path per PowerShell single-quoted-string rules (a single
    # quote is doubled) so paths containing one don't break the snippet.
    escaped_path = str(INSTALL_PS1).replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        # ReadAllBytes + UTF8.GetString preserves a leading BOM as U+FEFF
        # in the resulting string, exactly as Invoke-RestMethod would.
        # See the docstring above -- do NOT replace this with ReadAllText.
        f"$bytes = [System.IO.File]::ReadAllBytes('{escaped_path}'); "
        "$content = [System.Text.Encoding]::UTF8.GetString($bytes); "
        "try { "
        "  [void][ScriptBlock]::Create($content); "
        "  Write-Output 'PARSE_OK' "
        "} catch { "
        '  Write-Error "PARSE_FAIL: $_"; '
        "  exit 1 "
        "}"
    )
    proc = _run_pwsh(ps_script)
    assert proc.returncode == 0 and "PARSE_OK" in proc.stdout, (
        "install.ps1 failed to parse via the `irm | iex` code path "
        "(`[ScriptBlock]::Create`). This usually means the file has a "
        "leading UTF-8 BOM (EF BB BF) that breaks `irm <url> | iex`. "
        f"\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


@pytest.mark.skipif(not IS_WINDOWS, reason="PowerShell required to test the test")
def test_iex_pipeline_test_actually_catches_bom_regression() -> None:
    """Test-the-test: prepending a UTF-8 BOM must make the parse path fail.

    This proves the harness in :func:`test_install_ps1_parses_via_iex_pipeline`
    actually catches a regressed BOM.  We read the (BOM-free) install script,
    prepend a BOM byte sequence in PowerShell, and assert that
    ``[ScriptBlock]::Create`` rejects the result.  If this test ever starts
    passing without raising, the parse-path test above has rotted into a
    tautology and must be re-checked.
    """
    escaped_path = str(INSTALL_PS1).replace("'", "''")
    ps_script = (
        "$ErrorActionPreference = 'Stop'; "
        f"$bytes = [System.IO.File]::ReadAllBytes('{escaped_path}'); "
        "$content = [System.Text.Encoding]::UTF8.GetString($bytes); "
        # Prepend a literal U+FEFF, simulating a BOM that survived `irm`.
        "$withBom = [char]0xFEFF + $content; "
        "try { "
        "  [void][ScriptBlock]::Create($withBom); "
        "  Write-Output 'UNEXPECTED_PASS' "
        "} catch { "
        "  Write-Output 'EXPECTED_FAIL' "
        "}"
    )
    proc = _run_pwsh(ps_script)
    assert "EXPECTED_FAIL" in proc.stdout, (
        "Expected `[ScriptBlock]::Create` to reject install.ps1 when a BOM "
        "is prepended, but it did not. The parse-path test in this file is "
        "no longer protecting against the issue #175 regression. "
        f"\nstdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
    )


# ---------------------------------------------------------------------------
# conductor service across a real wheel upgrade (issue #694)
# ---------------------------------------------------------------------------
#
# The sandbox's record-only launchctl/systemctl shims stand in for the user's
# service manager (see install_scripts_helpers). `force=True` skips only the
# host-wide process check, which would otherwise trip on unrelated Conductor
# processes; it does not bypass any service-lifecycle step. The installed wheel's real
# `conductor service install` writes the definition under the sandbox HOME and
# reaches the shims through the PATH the registration captured.

_SERVICE_KIND = "launchd" if sys.platform == "darwin" else "systemd"
_LABEL = "com.github.microsoft.conductor.service"


def _service_definition(sandbox: Sandbox) -> Path:
    if _SERVICE_KIND == "launchd":
        return sandbox.home / "Library" / "LaunchAgents" / f"{_LABEL}.plist"
    return sandbox.home / ".config" / "systemd" / "user" / "conductor-service.service"


def _seed_service(sandbox: Sandbox, *, enabled: bool) -> bytes:
    """Register the sandbox's tool environment as `conductor service install` would."""
    from conductor.service.platforms import InstallSpec
    from conductor.service.platforms.launchd import render_plist
    from conductor.service.platforms.systemd import render_unit

    spec = InstallSpec(
        interpreter=str(sandbox.python_exe),
        home=sandbox.conductor_home,
        path_env=f"{sandbox.service_bin}:/usr/bin:/bin",
        log_dir=sandbox.conductor_home / "service" / "logs",
    )
    definition = _service_definition(sandbox)
    definition.parent.mkdir(parents=True, exist_ok=True)
    payload = render_plist(spec) if _SERVICE_KIND == "launchd" else render_unit(spec).encode()
    definition.write_bytes(payload)
    state = sandbox.service_state / _SERVICE_KIND
    state.mkdir(parents=True, exist_ok=True)
    if _SERVICE_KIND == "launchd":
        (state / ("loaded" if enabled else "disabled")).touch()
    elif enabled:
        (state / "enabled").touch()
        (state / "active").touch()
    return payload


def _service_state(sandbox: Sandbox) -> tuple[bool, bool]:
    """(persistently enabled, running) as the shims see it."""
    state = sandbox.service_state / _SERVICE_KIND
    if _SERVICE_KIND == "launchd":
        return not (state / "disabled").exists(), (state / "loaded").exists()
    return (state / "enabled").exists(), (state / "active").exists()


def _registered_interpreter(sandbox: Sandbox) -> str:
    import plistlib

    from conductor.service.platforms.systemd import parse_exec_start

    definition = _service_definition(sandbox)
    if _SERVICE_KIND == "launchd":
        return plistlib.loads(definition.read_bytes())["ProgramArguments"][0]
    argv = parse_exec_start(definition.read_text(encoding="utf-8"))
    assert argv
    return argv[0]


def _stop_op() -> str:
    return "launchctl disable" if _SERVICE_KIND == "launchd" else "systemctl --user disable --now"


_STARTING = (
    "launchctl enable",
    "launchctl bootstrap",
    "launchctl kickstart",
    "systemctl --user enable",
    "systemctl --user restart",
)


@pytest.fixture(scope="session")
def wheel_without_no_start(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """A 0.0.3 wheel whose `service install` predates `--no-start`."""
    from .install_scripts_helpers import build_versioned_wheel

    def drop_no_start(tree: Path) -> None:
        cli = tree / "src" / "conductor" / "cli" / "service.py"
        text = cli.read_text(encoding="utf-8")
        assert "--no-start" in text
        cli.write_text(text.replace("--no-start", "--legacy-test-flag"), encoding="utf-8")

    return build_versioned_wheel(
        "0.0.3",
        tmp_path_factory.mktemp("wheels-legacy"),
        tmp_path_factory.mktemp("wheel-build-legacy"),
        patch=drop_no_start,
    )


@pytest.mark.skipif(IS_WINDOWS, reason="launchd/systemd lifecycle; Windows is covered below")
def test_upgrade_restarts_an_enabled_service_with_the_new_environment(
    sandbox: Sandbox, wheels: WheelPair
) -> None:
    seed_install(sandbox, wheels.old)
    _seed_service(sandbox, enabled=True)

    result = run_install_script(sandbox, source=wheels.new, force=True)

    _assert_install_ok(result, "0.0.2")
    assert get_installed_version(sandbox) == "0.0.2"
    ops = sandbox.service_ops()
    stop = next(i for i, op in enumerate(ops) if op.startswith(_stop_op()))
    assert any(op.startswith(_STARTING) for op in ops[stop + 1 :]), ops
    assert _service_state(sandbox) == (True, True)
    assert _registered_interpreter(sandbox) == str(sandbox.python_exe)
    assert "Restarted the Conductor service" in result.combined


@pytest.mark.skipif(IS_WINDOWS, reason="launchd/systemd lifecycle; Windows is covered below")
def test_failed_upgrade_restores_the_enabled_service(sandbox: Sandbox, wheels: WheelPair) -> None:
    seed_install(sandbox, wheels.old)
    payload = _seed_service(sandbox, enabled=True)

    result = run_install_script(
        sandbox,
        source=wheels.new,
        force=True,
        extra_env=_install_uv_shim(sandbox, "network-always"),
    )

    assert result.returncode != 0, result.combined
    assert "Re-enabled and restarted the Conductor service" in result.combined
    assert _service_definition(sandbox).read_bytes() == payload
    assert _service_state(sandbox) == (True, True)
    assert get_installed_version(sandbox) == "0.0.1"


@pytest.mark.skipif(IS_WINDOWS, reason="launchd/systemd lifecycle; Windows is covered below")
def test_upgrade_keeps_a_stopped_service_stopped(sandbox: Sandbox, wheels: WheelPair) -> None:
    seed_install(sandbox, wheels.old)
    _seed_service(sandbox, enabled=False)

    result = run_install_script(sandbox, source=wheels.new, force=True)

    _assert_install_ok(result, "0.0.2")
    ops = sandbox.service_ops()
    stop = next(i for i, op in enumerate(ops) if op.startswith(_stop_op()))
    assert not any(op.startswith(_STARTING) for op in ops[stop + 1 :]), ops
    assert _service_state(sandbox) == (False, False)
    assert _registered_interpreter(sandbox) == str(sandbox.python_exe)
    assert "remains stopped and disabled" in result.combined


@pytest.mark.skipif(IS_WINDOWS, reason="launchd/systemd lifecycle; Windows is covered below")
def test_an_older_target_without_no_start_keeps_the_stopped_registration(
    sandbox: Sandbox, wheels: WheelPair, wheel_without_no_start: Path
) -> None:
    seed_install(sandbox, wheels.old)
    payload = _seed_service(sandbox, enabled=False)

    result = run_install_script(sandbox, source=wheel_without_no_start, force=True)

    _assert_install_ok(result, "0.0.3")
    assert "no interpreter refresh is needed" in result.combined
    assert _service_definition(sandbox).read_bytes() == payload
    assert _service_state(sandbox) == (False, False)


# install.ps1 cannot be pointed at a fake Task Scheduler from outside (the
# new conductor.exe would reach the real one through System32), so this
# loads the real script's functions, replaces only the Task Scheduler and
# `service install` boundaries, and runs the real orchestration against a
# real uv, real wheels and the lock-once uv shim.
_WINDOWS_SERVICE_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$tokens = $null; $errors = $null
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    '__SCRIPT__', [ref]$tokens, [ref]$errors)
if ($errors.Count -gt 0) { Write-Error ($errors | Out-String); exit 1 }
$ast.FindAll({ param($n)
    $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $false) |
    ForEach-Object { Invoke-Expression $_.Extent.Text }

$global:TaskXml = [System.IO.File]::ReadAllText('__XML__')
$global:Instances = 1
$global:Ops = New-Object System.Collections.Generic.List[string]
function Set-FakeEnabled {
    param([bool]$Enabled)
    $global:TaskXml = $global:TaskXml -replace '<Enabled>(true|false)</Enabled>(\s*<Hidden>)',
        ('<Enabled>' + $Enabled.ToString().ToLowerInvariant() + '</Enabled>$2')
}
function Test-ServiceTaskMissing { return $false }
function Get-ServiceTaskInstanceCount { return $global:Instances }
function Invoke-Schtasks {
    param([string[]]$Arguments)
    $global:Ops.Add('schtasks ' + ($Arguments -join ' '))
    switch ($Arguments[0]) {
        '/Query'  { return @{ ExitCode = 0; Output = $global:TaskXml } }
        '/Change' { Set-FakeEnabled ($Arguments[-1] -eq '/ENABLE') }
        '/End'    { $global:Instances = 0 }
        '/Run'    { $global:Instances = 1 }
        '/Create' { $global:TaskXml = [System.IO.File]::ReadAllText($Arguments[4]) }
    }
    return @{ ExitCode = 0; Output = 'SUCCESS' }
}
function Invoke-ServiceRefresh {
    param([string]$Exe, [string]$ConductorHome, [switch]$NoStart)
    $global:Ops.Add("refresh $Exe")
    if ('__REFRESH_FAILS__' -eq 'True') { return 1 }
    Set-FakeEnabled (-not $NoStart)
    if (-not $NoStart) { $global:Instances = 1 }
    return 0
}

try {
    Invoke-ConductorInstall -Source '__WHEEL__' -SkipPathUpdate -Force
} finally {
    $enabledPattern = '<Enabled>(true|false)</Enabled>\s*<Hidden>'
    $enabled = [regex]::Match($global:TaskXml, $enabledPattern).Groups[1].Value
    Write-Host "RESULT enabled=$enabled instances=$($global:Instances)"
    $global:Ops | ForEach-Object { Write-Host "OP $_" }
}
"""


@pytest.mark.skipif(not IS_WINDOWS, reason="install.ps1 service lifecycle is Windows-specific")
@pytest.mark.parametrize("refresh_fails", [False, True], ids=["refreshed", "refresh-fails"])
def test_windows_service_refresh_with_rename_fallback(
    sandbox: Sandbox, wheels: WheelPair, refresh_fails: bool
) -> None:
    from conductor.service.platforms import InstallSpec
    from conductor.service.platforms.windows import render_task_xml

    seed_install(sandbox, wheels.old)
    interpreter = sandbox.tool_dir / "conductor-cli" / "Scripts" / "pythonw.exe"
    spec = InstallSpec(
        interpreter=str(interpreter),
        home=sandbox.conductor_home,
        path_env=None,
        log_dir=sandbox.conductor_home / "service" / "logs",
    )
    xml_file = sandbox.root / "task.xml"
    xml_file.write_text(render_task_xml(spec, "DOMAIN\\me"), encoding="utf-8")
    harness = sandbox.root / "harness.ps1"
    harness.write_text(
        _WINDOWS_SERVICE_HARNESS.replace("__SCRIPT__", str(INSTALL_PS1).replace("'", "''"))
        .replace("__XML__", str(xml_file).replace("'", "''"))
        .replace("__WHEEL__", str(wheels.new).replace("'", "''"))
        .replace("__REFRESH_FAILS__", str(refresh_fails)),
        encoding="utf-8",
    )
    env = sandbox.env({**_install_uv_shim(sandbox), "CONDUCTOR_INSTALL_SKIP_PATH_UPDATE": "1"})
    proc = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(harness),
        ],
        env=env,
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    out = proc.stdout + proc.stderr

    assert "Moved existing install to" in out, out
    asides = list(sandbox.tool_dir.glob("conductor-cli.old-*"))
    assert "RESULT enabled=true instances=1" in out, out
    if refresh_fails:
        assert proc.returncode == 1, out
        # The new install is in place, so the renamed-aside copy is kept,
        # never deleted, and the old registration is resumed.
        assert asides, out
        assert "it was not moved back" in out
        assert "Re-enabled and restarted the Conductor service" in out
    else:
        assert proc.returncode == 0, out
        assert not asides, out
        assert "Restarted the Conductor service" in out
    assert get_installed_version(sandbox) == "0.0.2"
