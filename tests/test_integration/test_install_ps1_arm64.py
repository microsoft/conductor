"""Windows ARM64 dependency-build failures in ``install.ps1`` (issue #716).

Some of Conductor's dependencies have shipped without Windows ARM64 wheels
(tiktoken in older releases, cryptography today), so an ARM64 Python makes uv
compile them from source and the install fails without a Rust toolchain. The
installer recognises that failure and points at uv's own ``UV_PYTHON`` to
select an x64 Python, without changing the interpreter itself.

The helpers are loaded from the real script with PowerShell's parser, and the
orchestration runs through ``Invoke-ConductorInstall`` with only the native
boundaries (uv, Task Scheduler, the new executable) and the architecture
evidence replaced. Nothing here needs ARM64 hardware, and nothing here is
evidence that the workaround installs on it.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from . import test_install_script_service as harness

# Every native PowerShell available: PowerShell 7 anywhere, plus Windows
# PowerShell 5.1 on Windows, which is what `irm | iex` usually runs in.
_SHELLS: list[tuple[str, str]] = []
if harness.PWSH and Path(harness.PWSH).stem.lower() == "pwsh":
    _SHELLS.append(("pwsh", harness.PWSH))
if sys.platform == "win32":
    _desktop = shutil.which("powershell.exe")
    if _desktop:
        _SHELLS.append(("powershell", _desktop))

pytestmark = pytest.mark.skipif(not _SHELLS, reason="native PowerShell required")

X64_COMMAND = "$env:UV_PYTHON = 'cpython-3.12-windows-x86_64-none'"
INSTALL_COMMAND = "irm https://aka.ms/conductor/install.ps1 | iex"
README_LINK = "https://github.com/microsoft/conductor#windows-arm64"
GENERIC_ADVICE = "Add-MpPreference"

# uv's output, in its ASCII shape (the real one draws boxes; see
# test_unicode_uv_output_is_classified).
TIKTOKEN_NO_RUST = """\
Resolved 98 packages in 1.21s
   Building tiktoken==0.9.0
  x Failed to build `tiktoken==0.9.0`
  |-> The build backend returned an error
  `-> Call to `setuptools.build_meta.build_wheel` failed (exit code: 1)

      [stdout]
      running build_rust

      [stderr]
      error: can't find Rust compiler

      If you did intend to build this package from source, try installing a
      Rust compiler from your system package manager.

      hint: This usually indicates a problem with the package or the build environment.
  help: `tiktoken` (v0.9.0) was included because `conductor-cli` (v0.1.52) depends on
        `pydantic-ai-slim[openai]` (v1.0.0) which depends on `tiktoken`
"""

CRYPTOGRAPHY_NO_CARGO = """\
   Building cryptography==46.0.3
  x Failed to build `cryptography==46.0.3`
  |-> The build backend returned an error
  `-> Call to `maturin.build_wheel` failed (exit code: 1)

      [stderr]
      Cargo, the Rust package manager, is not installed or is not on PATH.
      This package requires Rust and Cargo to compile extensions. Install it through
      the system's package manager or via https://rustup.rs/

      hint: This usually indicates a problem with the package or the build environment.
  help: `cryptography` (v46.0.3) was included because `conductor-cli` (v0.1.52) depends on
        `mcp` which depends on `pyjwt[crypto]` which depends on `cryptography`
"""

# Rust is present; the build still failed. A retry may or may not help.
CRYPTOGRAPHY_LINKER = """\
  x Failed to build `cryptography==46.0.3`
  |-> The build backend returned an error
  `-> Call to `maturin.build_wheel` failed (exit code: 1)

      [stderr]
      error: linker `link.exe` not found
      error: could not compile `cryptography-rust` (lib) due to 1 previous error
      Caused by: `cargo rustc --target aarch64-pc-windows-msvc` exited with code 101
"""

CRYPTOGRAPHY_WIN_ARM64 = CRYPTOGRAPHY_NO_CARGO.replace(
    "   Building cryptography==46.0.3",
    "   Building cryptography==46.0.3 (cryptography-46.0.3-cp311-abi3-win_arm64.whl)",
)

# Names an affected package without any build having happened.
PACKAGE_NAME_ONLY = """\
  x No solution found when resolving dependencies:
  `-> Because cryptography==46.0.3 has no wheels with a matching platform tag and you
      require cryptography==46.0.3, we can conclude that your requirements are unsatisfiable.
  help: `tiktoken` (v0.9.0) was included because `conductor-cli` depends on `tiktoken`
      hint: can't find Rust compiler is a common reason to see this
"""

# Rust is missing, but for a package this guidance knows nothing about.
OTHER_PACKAGE_NO_RUST = """\
  x Failed to build `orjson==3.10.0`
      error: can't find Rust compiler
"""

MIXED_PACKAGE_NO_RUST = "   Building cryptography==46.0.3\n" + OTHER_PACKAGE_NO_RUST
CRYPTOGRAPHY_ACCESS_DENIED = CRYPTOGRAPHY_LINKER + "\nerror: Access is denied: C:\\uv\\cache\n"

INDEX_BLOCKED = """\
error: Request failed after 3 retries
  Caused by: Failed to fetch: `https://files.pythonhosted.org/packages/tiktoken-0.9.0.tar.gz`
  Caused by: HTTP status client error (403 Forbidden)
"""

GIT_BLOCKED = """\
error: Git operation failed
  Caused by: failed to fetch into: C:\\Users\\me\\AppData\\Local\\uv\\cache\\git-v0\\db
"""

TRANSIENT_NETWORK = "error: error sending request: connection reset\n"

INTEGRITY = """\
error: Hash mismatch for `tiktoken==0.9.0`

Expected:
  sha256:aaaa

Computed:
  sha256:bbbb
"""

UNRELATED = "error: The system cannot find the path specified. (os error 3)\n"

OUTPUTS = {
    "tiktoken-rust": TIKTOKEN_NO_RUST,
    "cryptography-cargo": CRYPTOGRAPHY_NO_CARGO,
    "cryptography-linker": CRYPTOGRAPHY_LINKER,
    "cryptography-win-arm64": CRYPTOGRAPHY_WIN_ARM64,
    "package-name-only": PACKAGE_NAME_ONLY,
    "other-package-rust": OTHER_PACKAGE_NO_RUST,
    "mixed-package-rust": MIXED_PACKAGE_NO_RUST,
    "cryptography-access-denied": CRYPTOGRAPHY_ACCESS_DENIED,
    "index": INDEX_BLOCKED,
    "git": GIT_BLOCKED,
    "rust-and-index": CRYPTOGRAPHY_NO_CARGO + INDEX_BLOCKED,
    "rust-and-git": CRYPTOGRAPHY_NO_CARGO + GIT_BLOCKED,
    "rust-and-network": CRYPTOGRAPHY_NO_CARGO + TRANSIENT_NETWORK,
    "integrity": INTEGRITY,
    "unrelated": UNRELATED,
}

# Architecture evidence, as Get-HostArchitectureEvidence reports it.
NATIVE_ARM64 = {"IsWindows": True, "ProcessorArchitecture": "ARM64", "NativeArchitecture": "ARM64"}
EMULATED_X64_SHELL = {
    "IsWindows": True,
    "ProcessorArchitecture": "AMD64",
    "ProcessorArchiteW6432": "ARM64",
}
EMULATED_X86_SHELL = {
    "IsWindows": True,
    "ProcessorArchitecture": "x86",
    "ProcessorArchiteW6432": "ARM64",
}
X64_WINDOWS = {
    "IsWindows": True,
    "ProcessorArchitecture": "AMD64",
    "NativeArchitecture": "AMD64",
    "OSArchitecture": "X64",
}
NON_WINDOWS_ARM64 = {"IsWindows": False, "OSArchitecture": "Arm64"}
UNKNOWN_WINDOWS: dict[str, object] = {"IsWindows": True}


@pytest.fixture(params=[name for name, _ in _SHELLS] or ["none"])
def shell(request: pytest.FixtureRequest) -> str:
    return dict(_SHELLS)[request.param]


@pytest.fixture(autouse=True)
def _isolated_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = tmp_path / "user-home"
    home.mkdir()
    for key in ("HOME", "USERPROFILE"):
        monkeypatch.setenv(key, str(home))
    for key in (
        "UV_PYTHON",
        "UV_DEFAULT_INDEX",
        "UV_INDEX_URL",
        "CONDUCTOR_HOME",
        "CONDUCTOR_INSTALL_SOURCE",
        "CONDUCTOR_INSTALL_EXTRAS",
        "PROCESSOR_ARCHITEW6432",
    ):
        monkeypatch.delenv(key, raising=False)


# ---------------------------------------------------------------------------
# The helpers
# ---------------------------------------------------------------------------


def run_helpers(shell: str, tmp_path: Path, body: str, data: object = None) -> object:
    """Run *body* with every install.ps1 function loaded; return its JSON result.

    *data* reaches the script as ``$Data`` through an ASCII JSON file, so
    non-ASCII input survives Windows PowerShell 5.1's BOM-less file decoding.
    """
    data_path = tmp_path / "data.json"
    data_path.write_text(json.dumps(data), encoding="ascii")
    result_path = tmp_path / "result.json"
    result_path.unlink(missing_ok=True)
    source = str(harness.INSTALL_PS1).replace("'", "''")
    script = tmp_path / "arm64-helpers.ps1"
    script.write_text(
        "$ErrorActionPreference = 'Stop'\n"
        "$tokens = $null; $errors = $null\n"
        "$ast = [System.Management.Automation.Language.Parser]::ParseFile("
        f"'{source}', [ref]$tokens, [ref]$errors)\n"
        "if ($errors.Count) { throw ($errors | Out-String) }\n"
        "$ast.FindAll({ param($n) $n -is "
        "[System.Management.Automation.Language.FunctionDefinitionAst] }, $false) | "
        "ForEach-Object { Invoke-Expression $_.Extent.Text }\n"
        f"$Data = Get-Content -LiteralPath '{str(data_path).replace(chr(39), chr(39) * 2)}' "
        "-Raw | ConvertFrom-Json\n"
        "$Result = & {\n" + body + "\n}\n"
        # Windows PowerShell 5.1 emits nothing for a top-level null.
        "ConvertTo-Json -InputObject @{ Result = $Result } -Depth 4 -Compress | "
        "Set-Content -LiteralPath "
        f"'{str(result_path).replace(chr(39), chr(39) * 2)}' -Encoding ASCII\n",
        encoding="utf-8-sig",
    )
    proc = subprocess.run(
        [shell, "-NoProfile", "-NonInteractive", "-File", str(script)],
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "TMPDIR": str(tmp_path), "TMP": str(tmp_path), "TEMP": str(tmp_path)},
        stdin=subprocess.DEVNULL,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    return json.loads(result_path.read_text(encoding="ascii"))["Result"]


def test_helper_results_preserve_null(shell: str, tmp_path: Path) -> None:
    assert run_helpers(shell, tmp_path, "$null") is None


# Turns ``$Data`` into the hashtable Get-HostArchitectureEvidence returns.
EVIDENCE_FROM_DATA = (
    "$e = @{ IsWindows = [bool]$Data.IsWindows; "
    "ProcessorArchitecture = $Data.ProcessorArchitecture; "
    "ProcessorArchiteW6432 = $Data.ProcessorArchiteW6432; "
    "NativeArchitecture = $Data.NativeArchitecture; "
    "OSArchitecture = $Data.OSArchitecture }\n"
)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (NATIVE_ARM64, "ARM64"),
        (EMULATED_X64_SHELL, "ARM64"),
        (EMULATED_X86_SHELL, "ARM64"),
        (
            {"IsWindows": True, "ProcessorArchitecture": "AMD64", "NativeArchitecture": "ARM64"},
            "ARM64",
        ),
        ({"IsWindows": True, "ProcessorArchitecture": "AMD64", "OSArchitecture": "Arm64"}, "ARM64"),
        (X64_WINDOWS, "AMD64"),
        ({"IsWindows": True, "ProcessorArchitecture": "x86"}, "X86"),
        (NON_WINDOWS_ARM64, None),
        (UNKNOWN_WINDOWS, None),
        ({"IsWindows": True, "ProcessorArchitecture": "IA64-ish"}, None),
    ],
    ids=[
        "native-arm64",
        "emulated-x64-shell",
        "emulated-x86-shell",
        "registry-only",
        "os-architecture-only",
        "x64-windows",
        "x86-windows",
        "non-windows-arm64",
        "unknown",
        "unrecognised",
    ],
)
def test_host_architecture_prefers_native_evidence(
    shell: str, tmp_path: Path, raw: dict[str, object], expected: str | None
) -> None:
    result = run_helpers(
        shell,
        tmp_path,
        EVIDENCE_FROM_DATA + "@{ Arch = (Get-WindowsHostArchitecture -Evidence $e); "
        "Arm64 = (Test-WindowsArm64Host -Evidence $e) }",
        raw,
    )

    assert result == {"Arch": expected, "Arm64": expected == "ARM64"}


def test_an_unavailable_probe_is_unknown_not_fatal(shell: str, tmp_path: Path) -> None:
    result = run_helpers(
        shell,
        tmp_path,
        "function Get-HostArchitectureEvidence { throw 'no architecture information' }\n"
        "@{ Arch = (Get-WindowsHostArchitecture); Arm64 = (Test-WindowsArm64Host) }",
    )

    assert result == {"Arch": None, "Arm64": False}


def test_the_real_probe_reads_the_emulation_variable(shell: str, tmp_path: Path) -> None:
    result = run_helpers(
        shell,
        tmp_path,
        # Windows initializes architecture variables when the child process starts.
        "$env:PROCESSOR_ARCHITEW6432 = 'ARM64'\n"
        "$e = Get-HostArchitectureEvidence\n"
        "@{ W6432 = $e.ProcessorArchiteW6432; IsWindows = $e.IsWindows; "
        "Arch = (Get-WindowsHostArchitecture) }",
    )

    assert isinstance(result, dict)
    assert result["W6432"] == "ARM64"
    assert result["IsWindows"] is (sys.platform == "win32")
    # Only a Windows host is ever reported, whatever the variables say.
    assert result["Arch"] == ("ARM64" if sys.platform == "win32" else None)


@pytest.mark.parametrize(
    ("name", "packages", "missing_rust"),
    [
        ("tiktoken-rust", ["tiktoken"], True),
        ("cryptography-cargo", ["cryptography"], True),
        ("cryptography-linker", ["cryptography"], False),
        ("package-name-only", None, None),
        ("other-package-rust", None, None),
        ("mixed-package-rust", None, None),
        ("index", None, None),
        ("git", None, None),
        ("integrity", None, None),
        ("unrelated", None, None),
    ],
)
def test_build_failures_need_concrete_evidence(
    shell: str,
    tmp_path: Path,
    name: str,
    packages: list[str] | None,
    missing_rust: bool | None,
) -> None:
    result = run_helpers(shell, tmp_path, "Get-NativeBuildFailure -Output $Data", OUTPUTS[name])

    if packages is None:
        assert result is None
    else:
        assert result == {"Packages": packages, "MissingRust": missing_rust}


@pytest.mark.parametrize(
    "output",
    [
        "   Building cryptography==46.0.3\n      error: can't find Rust compiler\n",
        "Building wheel for tiktoken (pyproject.toml)\n'cargo' is not recognized as an "
        "internal or external command\n",
    ],
    ids=["uv-progress", "pip-style"],
)
def test_a_build_in_progress_counts_only_with_missing_rust(
    shell: str, tmp_path: Path, output: str
) -> None:
    with_rust = run_helpers(shell, tmp_path, "Get-NativeBuildFailure -Output $Data", output)
    without_rust = run_helpers(
        shell,
        tmp_path,
        "Get-NativeBuildFailure -Output $Data",
        output.split("\n")[0] + "\nerror: something else\n",
    )

    assert isinstance(with_rust, dict) and with_rust["MissingRust"] is True
    assert without_rust is None


def test_unicode_uv_output_is_classified(shell: str, tmp_path: Path) -> None:
    boxed = (
        TIKTOKEN_NO_RUST.replace("  x ", "  \u00d7 ")
        .replace("  |-> ", "  \u251c\u2500\u25b6 ")
        .replace("  `-> ", "  \u2570\u2500\u25b6 ")
    )
    assert boxed != TIKTOKEN_NO_RUST

    result = run_helpers(shell, tmp_path, "Get-NativeBuildFailure -Output $Data", boxed)

    assert result == {"Packages": ["tiktoken"], "MissingRust": True}


def test_helpers_support_unicode_paths(
    shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "José"
    root.mkdir()
    source = root / "install.ps1"
    shutil.copyfile(harness.INSTALL_PS1, source)
    monkeypatch.setattr(harness, "INSTALL_PS1", source)

    result = run_helpers(shell, root, "Get-NativeBuildFailure -Output $Data", TIKTOKEN_NO_RUST)

    assert result == {"Packages": ["tiktoken"], "MissingRust": True}


def test_both_packages_are_reported(shell: str, tmp_path: Path) -> None:
    result = run_helpers(
        shell,
        tmp_path,
        "Get-NativeBuildFailure -Output $Data",
        CRYPTOGRAPHY_LINKER + TIKTOKEN_NO_RUST,
    )

    assert result == {"Packages": ["cryptography", "tiktoken"], "MissingRust": True}


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("cryptography-win-arm64", True),
        ("cryptography-linker", True),
        ("cryptography-cargo", False),
        ("tiktoken-rust", False),
    ],
)
def test_the_build_target_comes_from_uv_output(
    shell: str, tmp_path: Path, name: str, expected: bool
) -> None:
    result = run_helpers(shell, tmp_path, "Test-OutputTargetsArm64 -Output $Data", OUTPUTS[name])

    assert result is expected


# ---------------------------------------------------------------------------
# The orchestration: Invoke-ConductorInstall against fake boundaries
# ---------------------------------------------------------------------------

ARM64_OVERRIDES = r"""
$global:Arm = Get-Content -LiteralPath '__ARM__' -Raw | ConvertFrom-Json
function Get-HostArchitectureEvidence {
    $global:Ops.Add('architecture probe')
    if ($global:Arm.ProbeFails) { throw 'architecture information unavailable' }
    $a = $global:Arm.Arch
    return @{
        IsWindows             = [bool]$a.IsWindows
        ProcessorArchitecture = $a.ProcessorArchitecture
        ProcessorArchiteW6432 = $a.ProcessorArchiteW6432
        NativeArchitecture    = $a.NativeArchitecture
        OSArchitecture        = $a.OSArchitecture
    }
}
"""


class Arm64World:
    """A sandboxed Windows user whose uv fails the way the test says."""

    def __init__(self, root: Path, shell: str) -> None:
        self.root = root
        self.arm_path = root / "arm64.json"
        overrides = ARM64_OVERRIDES.replace("__ARM__", str(self.arm_path).replace("'", "''"))
        self.ps = harness.PsWorld(root, shell=shell, overrides=overrides)

    def run(
        self,
        *,
        arch: dict[str, object] | None,
        uv: tuple[str, ...],
        enabled_service: bool = True,
    ) -> harness.PsRun:
        self.arm_path.write_text(
            json.dumps({"Arch": arch or {}, "ProbeFails": arch is None}),
            encoding="ascii",
        )
        interpreter = self.ps.seed_env()
        xml = self.ps.xml(interpreter, self.ps.conductor_home, enabled=enabled_service)
        return self.ps.run(task_xml=xml, instances=int(enabled_service), uv=uv, uv_failures=OUTPUTS)


@pytest.fixture()
def arm(tmp_path: Path, shell: str) -> Arm64World:
    return Arm64World(tmp_path, shell)


def attempts(result: harness.PsRun) -> int:
    return sum(op.startswith("uv tool install") for op in result.ops)


def uv_python_seen(result: harness.PsRun) -> set[str]:
    return {op for op in result.ops if op.startswith("UV_PYTHON=")}


def assert_service_recovered(result: harness.PsRun, arm: Arm64World) -> None:
    assert result.out.count("Restoring the Conductor service registration") == 1, result.out
    assert result.enabled == "true" and result.instances == 1
    assert result.command == str(arm.ps.new_interpreter)
    assert arm.ps.recovery_dirs() == []


def assert_guidance(result: harness.PsRun) -> None:
    assert X64_COMMAND in result.out
    assert result.out.index(X64_COMMAND) < result.out.index(INSTALL_COMMAND)
    assert README_LINK in result.out
    assert "Installing Rust alone is not a complete fix" in result.out
    assert GENERIC_ADVICE not in result.out


def assert_no_guidance(result: harness.PsRun) -> None:
    assert X64_COMMAND not in result.out
    assert README_LINK not in result.out


@pytest.mark.parametrize(
    ("arch", "output", "raw_line"),
    [
        (NATIVE_ARM64, "tiktoken-rust", "error: can't find Rust compiler"),
        (EMULATED_X64_SHELL, "tiktoken-rust", "error: can't find Rust compiler"),
        (NATIVE_ARM64, "cryptography-cargo", "Cargo, the Rust package manager, is not installed"),
        (EMULATED_X86_SHELL, "cryptography-cargo", "This package requires Rust and Cargo"),
    ],
    ids=["native-tiktoken", "emulated-tiktoken", "native-cryptography", "emulated-x86-crypto"],
)
def test_missing_rust_on_arm64_stops_retrying_and_explains(
    arm: Arm64World, arch: dict[str, object], output: str, raw_line: str
) -> None:
    result = arm.run(arch=arch, uv=(f"out:{output}",))

    assert result.returncode == 1, result.out
    assert attempts(result) == 1
    assert raw_line in result.out
    assert_guidance(result)
    # The raw uv output comes first, then the explanation.
    assert result.out.index(raw_line) < result.out.index(X64_COMMAND)
    assert "could not be built from source on Windows ARM64" in result.out
    # The output never established the target, so neither does the advice.
    assert "does not show which Python uv selected" in result.out
    assert uv_python_seen(result) == {"UV_PYTHON="}
    assert_service_recovered(result, arm)


def test_a_known_arm64_target_is_stated(arm: Arm64World) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=("out:cryptography-win-arm64",))

    assert result.returncode == 1, result.out
    assert "shows uv building for Windows ARM64" in result.out
    assert "does not show which Python" not in result.out


def test_an_ambiguous_build_failure_keeps_retrying(arm: Arm64World) -> None:
    result = arm.run(arch=EMULATED_X64_SHELL, uv=("out:cryptography-linker",))

    assert result.returncode == 1, result.out
    assert attempts(result) == 4
    assert "error: linker `link.exe` not found" in result.out
    assert_guidance(result)
    assert "'cryptography'" in result.out
    assert_service_recovered(result, arm)


def test_build_access_errors_retain_file_access_guidance(arm: Arm64World) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=("out:cryptography-access-denied",))

    assert result.returncode == 1, result.out
    assert attempts(result) == 4
    assert "Access is denied: C:\\uv\\cache" in result.out
    assert "Check permissions on the reported path" in result.out
    assert "close processes holding it open" in result.out
    assert_guidance(result)
    assert_service_recovered(result, arm)


def test_installer_harness_supports_unicode_paths(
    shell: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "José"
    root.mkdir()
    source = root / "install.ps1"
    shutil.copyfile(harness.INSTALL_PS1, source)
    monkeypatch.setattr(harness, "INSTALL_PS1", source)
    world = Arm64World(root, shell)

    result = world.run(arch=NATIVE_ARM64, uv=("out:tiktoken-rust",))

    assert result.returncode == 1, result.out
    assert attempts(result) == 1
    assert_guidance(result)
    assert_service_recovered(result, world)


def test_a_retry_that_succeeds_is_an_ordinary_install(arm: Arm64World) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=("out:cryptography-linker", "ok"))

    assert result.returncode == 0, result.out
    assert attempts(result) == 2
    assert_no_guidance(result)
    assert result.enabled == "true" and result.has("refresh")


def test_a_successful_arm64_install_is_untouched(arm: Arm64World) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=("ok",))

    assert result.returncode == 0, result.out
    assert attempts(result) == 1
    assert_no_guidance(result)
    assert "Python selection (UV_PYTHON)" not in result.out
    assert uv_python_seen(result) == {"UV_PYTHON="}
    assert "Restarted the Conductor service" in result.out


@pytest.mark.parametrize(
    "arch",
    [X64_WINDOWS, NON_WINDOWS_ARM64, UNKNOWN_WINDOWS, None],
    ids=["x64-windows", "non-windows-arm64", "unknown", "probe-unavailable"],
)
@pytest.mark.parametrize("output", ["tiktoken-rust", "cryptography-cargo"])
def test_other_hosts_keep_the_existing_diagnosis(
    arm: Arm64World, arch: dict[str, object] | None, output: str
) -> None:
    result = arm.run(arch=arch, uv=(f"out:{output}",))

    assert result.returncode == 1, result.out
    assert result.has("architecture probe")
    assert attempts(result) == 4
    assert_no_guidance(result)
    assert GENERIC_ADVICE in result.out
    assert_service_recovered(result, arm)


@pytest.mark.parametrize(
    ("output", "expected_attempts", "marker"),
    [
        ("package-name-only", 4, GENERIC_ADVICE),
        ("other-package-rust", 4, GENERIC_ADVICE),
        ("mixed-package-rust", 4, GENERIC_ADVICE),
        ("integrity", 4, GENERIC_ADVICE),
        ("unrelated", 4, GENERIC_ADVICE),
        ("index", 1, "A package index this installer needs could not be reached"),
        ("git", 4, "Conductor's source repository could not be reached"),
        ("rust-and-index", 1, "A package index this installer needs could not be reached"),
        ("rust-and-git", 4, "Conductor's source repository could not be reached"),
        ("rust-and-network", 4, "A package index this installer needs could not be reached"),
    ],
)
def test_unrelated_failures_on_arm64_are_not_misdiagnosed(
    arm: Arm64World, output: str, expected_attempts: int, marker: str
) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=(f"out:{output}",))

    assert result.returncode == 1, result.out
    assert attempts(result) == expected_attempts
    assert marker in result.out
    assert_no_guidance(result)
    assert_service_recovered(result, arm)


def test_the_diagnosis_follows_the_final_attempt(arm: Arm64World) -> None:
    result = arm.run(
        arch=NATIVE_ARM64,
        uv=("out:cryptography-linker", "out:cryptography-linker", "out:unrelated"),
    )

    assert result.returncode == 1, result.out
    assert attempts(result) == 4
    assert_no_guidance(result)
    assert GENERIC_ADVICE in result.out


def test_a_file_lock_is_still_recovered_before_the_build_failure(arm: Arm64World) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=("lock", "out:tiktoken-rust"))

    assert result.returncode == 1, result.out
    assert attempts(result) == 2
    assert "Install blocked by a file lock" in result.out
    assert "The previous install was moved to" in result.out
    assert "Moved the previous install back" in result.out
    assert (arm.ps.env_dir / "OLD").exists()
    assert not list(arm.ps.tools.glob("conductor-cli.old-*"))
    assert_guidance(result)
    assert_service_recovered(result, arm)


def test_a_stopped_service_stays_stopped_after_the_early_exit(arm: Arm64World) -> None:
    result = arm.run(arch=NATIVE_ARM64, uv=("out:tiktoken-rust",), enabled_service=False)

    assert result.returncode == 1, result.out
    assert attempts(result) == 1
    assert "remains disabled" in result.out
    assert result.enabled == "false" and result.instances == 0
    assert not result.has("schtasks /Run")


@pytest.mark.parametrize(
    "selection",
    ["cpython-3.12-windows-x86_64-none", "C:\\Program Files\\Python312\\python.exe"],
    ids=["managed", "path"],
)
def test_a_user_python_selection_is_reported_and_never_changed(
    arm: Arm64World, monkeypatch: pytest.MonkeyPatch, selection: str
) -> None:
    monkeypatch.setenv("UV_PYTHON", selection)

    result = arm.run(arch=NATIVE_ARM64, uv=("out:cryptography-cargo",))

    assert result.returncode == 1, result.out
    assert f"Python selection (UV_PYTHON): {selection}" in result.out
    assert f"UV_PYTHON is already set to '{selection}'" in result.out
    assert uv_python_seen(result) == {f"UV_PYTHON={selection}"}
    assert_guidance(result)
