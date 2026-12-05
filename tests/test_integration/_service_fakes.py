"""Fake native service managers and uv for the install-script service tests.

Copied into a per-test ``bin`` directory that is placed first on ``PATH``
(see :func:`write_fakes`), so ``install.sh`` reaches these instead of the
developer's real ``launchctl``/``systemctl``. Each fake keeps its state as
marker files under ``$FAKE_STATE`` and appends one line per invocation to
``$FAKE_STATE/ops.log``, so tests assert on the real sequence of lifecycle
operations.

Failure injection: ``$FAKE_FAIL`` is a space-separated list of
``tool:verb`` tokens (``launchctl:bootstrap``, ``systemctl:disable``,
``conductor:refresh``...) that make that operation fail.

Filename starts with ``_`` so pytest does not collect it.
"""

from __future__ import annotations

import stat
import sys
from pathlib import Path

PRELUDE = r'''
import os, sys
from pathlib import Path
FAKE_STATE = Path(os.environ["FAKE_STATE"])


def log(line):
    with open(FAKE_STATE / "ops.log", "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def should_fail(token):
    """``tool:verb`` fails every time; ``tool:verb!once`` only the first time."""
    fails = os.environ.get("FAKE_FAIL", "").split()
    if token in fails:
        return True
    if token + "!once" in fails:
        marker = FAKE_STATE / ("failed-once-" + token.replace(":", "-"))
        if not marker.exists():
            marker.touch()
            return True
    return False
'''

LAUNCHCTL = r"""
state = FAKE_STATE / "launchd"
state.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]
log("launchctl " + " ".join(args))
verb = args[0] if args else ""
if should_fail("launchctl:" + verb):
    sys.stderr.write("launchctl %s: Input/output error\n" % verb)
    sys.exit(5)
label = "com.github.microsoft.conductor.service"
loaded, disabled = state / "loaded", state / "disabled"
if verb == "print":
    if loaded.exists():
        print("%s = {\n\tstate = running\n}" % args[1])
        sys.exit(0)
    sys.stderr.write("Could not find service\n")
    sys.exit(113)
if verb == "print-disabled":
    if os.environ.get("FAKE_UNKNOWN_ENABLEMENT") == "1":
        print('disabled services = {\n\t"%s" => maybe\n}' % label)
        sys.exit(0)
    value = "disabled" if disabled.exists() else "enabled"
    print('disabled services = {\n\t"other.label" => disabled\n\t"%s" => %s\n}' % (label, value))
    sys.exit(0)
if verb == "disable":
    disabled.touch()
elif verb == "enable":
    disabled.unlink(missing_ok=True)
elif verb == "bootout":
    if os.environ.get("FAKE_BOOTOUT_STUCK") != "1":
        loaded.unlink(missing_ok=True)
elif verb == "bootstrap":
    if disabled.exists():
        sys.stderr.write("Bootstrap failed: 119: Service is disabled\n")
        sys.exit(119)
    loaded.touch()
elif verb == "kickstart":
    pass
else:
    sys.stderr.write("fake launchctl: unsupported %r\n" % args)
    sys.exit(64)
"""

SYSTEMCTL = r"""
state = FAKE_STATE / "systemd"
state.mkdir(parents=True, exist_ok=True)
args = sys.argv[1:]
log("systemctl " + " ".join(args))
if args[:1] != ["--user"]:
    sys.stderr.write("fake systemctl: only --user is supported\n")
    sys.exit(64)
rest = args[1:]
verb = rest[0] if rest else ""
if os.environ.get("FAKE_NO_USER_MANAGER") == "1":
    sys.stderr.write("Failed to connect to bus: No medium found\n")
    sys.exit(1)
if should_fail("systemctl:" + verb):
    sys.stderr.write("Failed to %s unit: Access denied\n" % verb)
    sys.exit(1)
enabled, active = state / "enabled", state / "active"
now = "--now" in rest
if verb == "show-environment":
    print("PATH=/usr/bin")
elif verb == "show":
    definition = Path(os.environ["HOME"]) / ".config/systemd/user/conductor-service.service"
    loaded = definition.exists() or enabled.exists() or active.exists()
    print("LoadState=" + ("loaded" if loaded else "not-found"))
    print("ActiveState=" + ("active" if active.exists() else "inactive"))
elif verb == "is-enabled":
    if enabled.exists():
        print("enabled")
        sys.exit(0)
    print("disabled")
    sys.exit(1)
elif verb == "is-active":
    if active.exists() and os.environ.get("FAKE_STOP_STUCK") == "1":
        print("deactivating")
        sys.exit(0)
    if active.exists():
        print("active")
        sys.exit(0)
    print("inactive")
    sys.exit(3)
elif verb == "enable":
    enabled.touch()
    if now:
        active.touch()
elif verb == "disable":
    enabled.unlink(missing_ok=True)
    if now and os.environ.get("FAKE_STOP_STUCK") != "1":
        active.unlink(missing_ok=True)
elif verb == "restart":
    active.touch()
elif verb == "daemon-reload":
    pass
else:
    sys.stderr.write("fake systemctl: unsupported %r\n" % rest)
    sys.exit(64)
"""

UNAME = r"""
print(os.environ["FAKE_UNAME"])
"""

PS = r"""
# find_running_conductor: report a fake monitor run only when asked to.
if "-axo" in " ".join(sys.argv[1:]) and os.environ.get("FAKE_PS_CONDUCTOR") == "1":
    print("99999 /fake/bin/conductor run monitor.yaml --web-bg")
"""

SLEEP = r"""
"""

UV = r"""
import shutil, time
args = sys.argv[1:]
tools = Path(os.environ["FAKE_TOOLS"])
if args[:2] == ["tool", "dir"]:
    print(tools)
    sys.exit(0)
if args[:2] == ["python", "find"]:
    print(os.environ["FAKE_PARSER_PYTHON"])
    sys.exit(0)
if args[:2] == ["tool", "install"]:
    mode = os.environ.get("FAKE_UV_INSTALL", "ok")
    log("uv tool install start")
    if mode == "slow":
        time.sleep(float(os.environ.get("FAKE_UV_DELAY", "3")))
    if mode == "network":
        log("uv tool install end")
        sys.stderr.write("error: Failed to fetch: `https://pypi.org/simple/x/`\n"
                         "  Caused by: HTTP status client error (403 Forbidden)\n")
        sys.exit(2)
    if mode == "other":
        log("uv tool install end")
        sys.stderr.write("error: Failed to build `x`\n")
        sys.exit(2)
    env_dir = tools / "conductor-cli"
    if mode == "break":
        shutil.rmtree(env_dir, ignore_errors=True)
        log("uv tool install end")
        sys.stderr.write("error: failed to remove directory\n")
        sys.exit(2)
    bin_dir = env_dir / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    template = Path(os.environ["FAKE_TEMPLATES"])
    for name in ("conductor", "python"):
        shutil.copyfile(template / name, bin_dir / name)
        (bin_dir / name).chmod(0o755)
    marker = env_dir / "NO_SERVICE"
    if os.environ.get("FAKE_NEW_SERVICE", "1") != "1":
        marker.write_text("")
    else:
        marker.unlink(missing_ok=True)
    log("uv tool install end")
    sys.exit(0)
if args[:2] == ["tool", "update-shell"]:
    sys.exit(0)
sys.stderr.write("fake uv: unsupported %r\n" % args)
sys.exit(64)
"""

# The interpreter of a fake tool environment: answers the installer's
# "can this environment run the daemon?" probe.
ENV_PYTHON = r"""#!/bin/sh
env_dir=$(dirname "$(dirname "$0")")
printf 'python %s %s\n' "$0" "$*" >> "$FAKE_STATE/ops.log"
[ -f "$env_dir/NO_SERVICE" ] && exit 1
[ -f "$env_dir/BROKEN" ] && exit 1
exit 0
"""

# The newly installed `conductor`: registers through the real
# conductor.service.platforms managers, whose commands are routed to the fakes.
CONDUCTOR = r"""
args = sys.argv[1:]
if args == ["--version"]:
    if should_fail("conductor:version"):
        sys.exit(1)
    print("Conductor v9.9.9")
    sys.exit(0)
if args[:2] != ["service", "install"]:
    sys.exit(2)
env_dir = Path(os.path.abspath(sys.argv[0])).parent.parent
if os.environ.get("FAKE_NEW_SERVICE", "1") != "1":
    sys.stderr.write("No such command 'service'.\n")
    sys.exit(2)
no_start_supported = os.environ.get("FAKE_NEW_NO_START", "1") == "1"
if "--help" in args:
    print("Usage: conductor service install [OPTIONS]")
    print("  --force     Replace an existing registration.")
    if no_start_supported:
        print("  --no-start  Register disabled and stopped.")
    sys.exit(0)
start = "--no-start" not in args
if not start and not no_start_supported:
    sys.stderr.write("No such option: --no-start\n")
    sys.exit(2)
log("conductor service install%s CONDUCTOR_HOME=%s PATH=%s" % (
    "" if start else " --no-start",
    os.environ.get("CONDUCTOR_HOME", "<unset>"),
    os.environ.get("PATH", "<unset>"),
))
if should_fail("conductor:refresh"):
    sys.stderr.write("Error: refresh failed\n")
    sys.exit(1)
sys.path.insert(0, os.environ["FAKE_REPO_SRC"])
from conductor.service.platforms import InstallSpec, get_manager, run_command
fake_bin = Path(os.environ["FAKE_BIN"])
def runner(argv):
    return run_command([str(fake_bin / argv[0]), *argv[1:]])
platform = "darwin" if os.environ["FAKE_UNAME"] == "Darwin" else "linux"
home = Path(os.environ["CONDUCTOR_HOME"])
spec = InstallSpec(
    interpreter=str(env_dir / "bin" / "python"),
    home=home,
    path_env=os.environ.get("PATH"),
    log_dir=home / "service" / "logs",
)
try:
    get_manager(platform, runner=runner).install(spec, start=start)
except Exception as exc:
    sys.stderr.write("Error: %s\n" % exc)
    sys.exit(1)
print("Installed the Conductor service")
"""


def _write(path: Path, text: str, *, python: bool = True) -> None:
    body = f"#!{sys.executable}\n{PRELUDE}\n{text}" if python else text
    path.write_text(body, encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def write_fakes(bin_dir: Path, templates: Path) -> None:
    """Write the fake managers, uv and helpers into ``bin_dir``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    templates.mkdir(parents=True, exist_ok=True)
    _write(bin_dir / "launchctl", LAUNCHCTL)
    _write(bin_dir / "systemctl", SYSTEMCTL)
    _write(bin_dir / "uname", UNAME)
    _write(bin_dir / "ps", PS)
    _write(bin_dir / "sleep", "#!/bin/sh\nexit 0\n", python=False)
    _write(bin_dir / "uv", UV)
    _write(templates / "conductor", CONDUCTOR)
    _write(templates / "python", ENV_PYTHON, python=False)


# This PATH shim guards bare PowerShell calls, not Python's native executable resolution.
SCHTASKS_CMD = (
    "@echo off\r\n"
    'echo schtasks %*>> "%FAKE_STATE%\\ops.log"\r\n'
    'if /I "%~1"=="/Query" (\r\n'
    "  echo ERROR: The system cannot find the file specified. 1>&2\r\n"
    "  exit /b 1\r\n"
    ")\r\n"
    "echo ERROR: refused by the install-script test sandbox 1>&2\r\n"
    "exit /b 1\r\n"
)


def write_manager_fakes(bin_dir: Path) -> None:
    """Write manager shims for real-uv sandboxes.

    ``schtasks.cmd`` guards bare PowerShell calls only; installed Python needs
    explicit subprocess and COM boundaries to avoid the real Task Scheduler.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    _write(bin_dir / "launchctl", LAUNCHCTL)
    _write(bin_dir / "systemctl", SYSTEMCTL)
    (bin_dir / "schtasks.cmd").write_text(SCHTASKS_CMD, encoding="utf-8")


def write_env_python(env_dir: Path) -> Path:
    """Create a fake tool environment interpreter at ``env_dir/bin/python``."""
    target = env_dir / "bin" / "python"
    target.parent.mkdir(parents=True, exist_ok=True)
    _write(target, ENV_PYTHON, python=False)
    return target


WINDOWS_TASK_BOUNDARY = r"""
import os
import sys
from pathlib import Path
import xml.etree.ElementTree as ET

STATE = Path(os.environ["FAKE_TASK_STATE"])
XML = STATE / "task.xml"
NS = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
TASK = "Conductor Service"


def log(line):
    with (STATE / "ops.log").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def dispatch(args, origin):
    log(origin + " " + " ".join(args))
    if args == ["instances"]:
        return 0, (STATE / "instances").read_text(), ""
    verb = args[0] if args else ""
    expected = {
        "/Query": ["/Query", "/TN", TASK, "/XML", "ONE"],
        "/Change": ["/Change", "/TN", TASK, args[-1] if args else ""],
        "/End": ["/End", "/TN", TASK],
        "/Run": ["/Run", "/TN", TASK],
        "/Create": ["/Create", "/TN", TASK, "/XML", args[4] if len(args) > 4 else "", "/F"],
    }
    if args != expected.get(verb) or (
        verb == "/Change" and args[-1] not in ("/ENABLE", "/DISABLE")
    ):
        return 64, "", "Unsupported scheduler operation"
    failure = os.environ.get("FAKE_TASK_FAIL", "")
    marker = STATE / "failed-once"
    if origin == "cli" and failure == verb and not marker.exists():
        marker.touch()
        return 5, "", "Injected scheduler failure"
    if verb == "/Query":
        if not XML.exists():
            return 1, "", "ERROR: The system cannot find the file specified."
        return 0, XML.read_text(encoding="utf-8"), ""
    if verb == "/Create":
        XML.write_text(Path(args[4]).read_text(encoding="utf-16"), encoding="utf-8")
    elif verb == "/Change":
        root = ET.fromstring(XML.read_text(encoding="utf-8").split("?>", 1)[-1])
        root.find("t:Settings/t:Enabled", NS).text = (
            "true" if args[-1] == "/ENABLE" else "false"
        )
        ET.register_namespace("", NS["t"])
        XML.write_text(ET.tostring(root, encoding="unicode"), encoding="utf-8")
    elif verb in ("/End", "/Run"):
        (STATE / "instances").write_text("0" if verb == "/End" else "1")
    return 0, "SUCCESS", ""


if __name__ == "__main__":
    code, out, err = dispatch(sys.argv[1:], "installer")
    print(out)
    if err:
        print(err, file=sys.stderr)
    sys.exit(code)
"""

WINDOWS_SITECUSTOMIZE = r"""
import subprocess
import sys


class RefuseSpawn(subprocess.Popen):
    def __new__(cls, *args, **kwargs):
        raise RuntimeError("Unexpected process creation in installed CLI sandbox")


subprocess.Popen = RefuseSpawn
from task_boundary import dispatch, log
log("cli interpreter " + sys.prefix)


def run(argv, *args, **kwargs):
    command = argv[0].lower()
    if command == "schtasks":
        code, out, err = dispatch(list(argv[1:]), "cli")
    elif (
        command == "powershell.exe"
        and list(argv[1:4]) == ["-NoProfile", "-NonInteractive", "-Command"]
        and len(argv) == 5
        and "New-Object -ComObject 'Schedule.Service'" in argv[4]
        and "GetTask('Conductor Service').GetInstances(0).Count" in argv[4]
    ):
        code, out, err = dispatch(["instances"], "cli")
    else:
        raise RuntimeError("Unexpected subprocess in installed CLI: " + repr(argv))
    result = subprocess.CompletedProcess(argv, code, out, err)
    if kwargs.get("check"):
        result.check_returncode()
    return result


subprocess.run = run
"""


def write_windows_task_boundary(directory: Path) -> None:
    """Stage shared scheduler state access and fail-closed installed-CLI process hooks."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "task_boundary.py").write_text(WINDOWS_TASK_BOUNDARY, encoding="utf-8")
    (directory / "sitecustomize.py").write_text(WINDOWS_SITECUSTOMIZE, encoding="utf-8")


__all__ = [
    "write_env_python",
    "write_fakes",
    "write_manager_fakes",
    "write_windows_task_boundary",
]
