"""Stateful fake Docker CLI used by DockerRunnerBackend contract tests."""

from __future__ import annotations

import json
import os
import socket
import sys
import time
from collections.abc import Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from typing import Any


def _load(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {"volumes": {}, "containers": {}, "volume_creates": 0}


def _save(path: Path, state: dict[str, Any]) -> None:
    temporary = path.with_suffix(f".{os.getpid()}.tmp")
    temporary.write_text(json.dumps(state), encoding="utf-8")
    os.replace(temporary, path)


def _labels(argv: list[str]) -> dict[str, str]:
    labels: dict[str, str] = {}
    for index, value in enumerate(argv[:-1]):
        if value == "--label":
            key, label_value = argv[index + 1].split("=", 1)
            labels[key] = label_value
    return labels


def _option(argv: list[str], name: str) -> str | None:
    try:
        return argv[argv.index(name) + 1]
    except (ValueError, IndexError):
        return None


def _record(log_path: Path, argv: list[str], stdin: bytes) -> None:
    record: dict[str, Any] = {
        "argv": argv,
        "env": dict(os.environ),
        "stdin": stdin.decode("utf-8", errors="replace"),
    }
    if argv and argv[0] in {"create", "run"} and "--env-file" in argv:
        path = _option(argv, "--env-file")
        assert path is not None
        record["env_file_content"] = Path(path).read_text(encoding="utf-8")
        record["env_file_mode"] = Path(path).stat().st_mode & 0o777
    _append_line(log_path, json.dumps(record) + "\n")


def _append_line(log_path: Path, line: str) -> None:
    """Append one line without tearing against concurrent fake invocations.

    Finalize/cancellation tests run several fake ``docker`` processes at once.
    On Windows, append mode is emulated (seek to EOF, then write), so two
    writers can land on the same offset, and a record larger than the write
    buffer -- each carries the whole environment -- is split across several
    writes. Either tears a JSONL line.
    """
    with _exclusive(log_path.with_name(log_path.name + ".lock")), log_path.open("ab") as stream:
        stream.write(line.encode("utf-8"))


@contextmanager
def _exclusive(lock_path: Path) -> Iterator[None]:
    """Hold an OS lock on ``lock_path``; the kernel releases it if the holder is killed."""
    with lock_path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            lock.seek(0)
            msvcrt.locking(lock.fileno(), msvcrt.LK_LOCK, 1)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_UNLCK, 1)


def state_lock(state_path: Path) -> AbstractContextManager[None]:
    """Serialize ``state_path`` access across concurrent fake ``docker`` processes.

    Without it, two concurrent commands (e.g. ``rm -f`` of two containers) each load,
    mutate and save the whole file, so the later save resurrects what the earlier one
    removed. On Windows, ``os.replace`` onto the file also fails while another process
    is reading it, which turns a successful removal into a non-zero exit.
    """
    return _exclusive(state_path.with_name(state_path.name + ".lock"))


def load_state(state_path: Path) -> dict[str, Any]:
    """Read ``state_path`` consistently with concurrent writers."""
    with state_lock(state_path):
        return _load(state_path)


def main() -> int:
    """Execute one canned Docker command against a JSON state file."""
    argv = sys.argv[1:]
    stdin = sys.stdin.buffer.read() if not sys.stdin.isatty() else b""
    log_path = Path(os.environ["FAKE_DOCKER_LOG"])
    state_path = Path(os.environ["FAKE_DOCKER_STATE"])
    _record(log_path, argv, stdin)
    scenario = os.environ.get("FAKE_DOCKER_SCENARIO", "")
    delay_command = os.environ.get("FAKE_DOCKER_DELAY_COMMAND")
    if delay_command and delay_command in " ".join(argv):
        marker = os.environ.get("FAKE_DOCKER_DELAY_MARKER")
        if marker:
            Path(marker).write_text("started", encoding="utf-8")
        ready_port = os.environ.get("FAKE_DOCKER_DELAY_READY_PORT")
        if ready_port:
            with socket.create_connection(("127.0.0.1", int(ready_port)), timeout=10) as ready:
                ready.sendall(f"{os.getpid()} {argv[-1]}\n".encode())
                ready.recv(1)
        else:
            time.sleep(float(os.environ.get("FAKE_DOCKER_DELAY", "30")))

    if argv and argv[0] == "exec":
        # exec can block on a test's release socket and never writes state, so holding the
        # lock through it would stall every concurrent command.
        return _dispatch(argv, stdin, state_path, load_state(state_path), scenario)
    with state_lock(state_path):
        return _dispatch(argv, stdin, state_path, _load(state_path), scenario)


def _dispatch(
    argv: list[str], stdin: bytes, state_path: Path, state: dict[str, Any], scenario: str
) -> int:
    """Run one command against ``state``; the caller decides whether it holds the lock."""
    if argv[:2] == ["image", "inspect"]:
        if scenario in {"pull", "pullfail", "attach-pull-error"}:
            return 1
        print("{}")
        return 0
    if argv and argv[0] == "pull":
        if scenario == "attach-pull-error":
            print("pull denied: SECRET_DAEMON_VALUE", file=sys.stderr)
            return 1
        if scenario == "pullfail":
            print("registry unavailable", file=sys.stderr)
            return 1
        print("pulled")
        return 0
    if argv[:2] == ["volume", "create"]:
        name = argv[-1]
        state["volumes"][name] = _labels(argv)
        state["volume_creates"] += 1
        _save(state_path, state)
        print(name)
        return 0
    if argv[:2] == ["volume", "inspect"]:
        if scenario == "attach-volume-error":
            print("volume inspection denied: SECRET_DAEMON_VALUE", file=sys.stderr)
            return 1
        if scenario == "inspect-error":
            print("Cannot connect to the Docker daemon", file=sys.stderr)
            return 1
        if scenario == "inspect-no-such-host":
            print("lookup docker.example: no such host", file=sys.stderr)
            return 1
        if scenario == "inspect-malformed":
            print("{invalid")
            return 0
        if scenario == "inspect-nondict":
            print("null")
            return 0
        name = argv[-1]
        labels = state["volumes"].get(name)
        if labels is None:
            print("no such volume", file=sys.stderr)
            return 1
        print(json.dumps(labels))
        return 0
    if argv[:3] == ["volume", "rm", "-f"]:
        state["volumes"].pop(argv[-1], None)
        _save(state_path, state)
        if scenario == "volume-removal-committed-unconfirmed":
            # Adversarial unknown-commit model, not evidence from a live Docker daemon.
            print("removal response lost: SECRET_DAEMON_VALUE", file=sys.stderr)
            return 1
        return 0
    if argv and argv[0] in {"create", "run"}:
        if scenario == "createfail":
            print("create failed", file=sys.stderr)
            return 1
        name = _option(argv, "--name")
        assert name is not None
        if name in state["containers"]:
            print("container name already in use", file=sys.stderr)
            return 1
        mount = next(
            (
                argv[index + 1]
                for index, flag in enumerate(argv[:-1])
                if flag == "-v" and argv[index + 1].endswith(":/workspace")
            ),
            None,
        )
        from uuid import uuid4

        identifier = uuid4().hex + uuid4().hex
        state["containers"][name] = {
            "Id": identifier,
            "Name": f"/{name}",
            "Volume": mount.rsplit(":", 1)[0] if mount else None,
            "Config": {"Labels": _labels(argv)},
            "State": {
                "ExitCode": int(os.environ.get("FAKE_DOCKER_EXIT_CODE", "0")),
                "Status": "created" if argv[0] == "create" else "running",
            },
        }
        _save(state_path, state)
        print(identifier)
        return 0
    container = None
    if argv and argv[0] in {"cp", "start", "exec", "inspect"}:
        if argv[0] == "cp":
            endpoint = argv[-1] if argv[1] == "-a" else argv[1]
            reference = endpoint.split(":", 1)[0]
        else:
            reference = argv[2] if argv[0] == "exec" else argv[-1]
        container = next(
            (
                item
                for key, item in state["containers"].items()
                if key == reference or item.get("Id") == reference
            ),
            None,
        )
        if container is None:
            print(f"no such container: {reference}", file=sys.stderr)
            return 1
        if argv[0] == "inspect":
            if "{{json .State}}" in argv:
                print(json.dumps(container["State"]))
            elif "{{json .Config.Labels}}" in argv:
                print(json.dumps(container["Config"]["Labels"]))
            else:
                print(json.dumps(container))
            return 0
    if container is not None and argv[0] == "cp":
        if scenario == "cpfail":
            print("copy failed", file=sys.stderr)
            return 1
        # Remember the staging marker per volume so the backend's marker probe
        # (docker cp <scratch>:/workspace/.conductor-staged) sees what was staged.
        marker_path = ":/workspace/.conductor-staged"
        markers = state.setdefault("markers", {})
        volume = container["Volume"]
        workspace_root = os.environ.get("FAKE_DOCKER_WORKSPACE_ROOT")
        if workspace_root and argv[-2].endswith("/."):
            from shutil import copytree

            copytree(
                argv[-2][:-2],
                Path(workspace_root) / volume,
                dirs_exist_ok=True,
                symlinks=True,
            )
        if argv[-1].endswith(marker_path):
            markers[volume] = Path(argv[-2]).read_text(encoding="utf-8")
            _save(state_path, state)
        elif argv[1].endswith(marker_path):
            marker = markers.get(volume)
            if marker is None:
                print(
                    f"Could not find the file /workspace/.conductor-staged in {container['Name']}",
                    file=sys.stderr,
                )
                return 1
            Path(argv[2]).write_text(marker, encoding="utf-8")
        return 0
    if container is not None and argv[0] == "start":
        if scenario == "startfail":
            print("working directory does not exist", file=sys.stderr)
            return 1
        if scenario == "ignores-eof":
            container["State"]["Status"] = "running"
            _save(state_path, state)
        # Canned output goes out as raw UTF-8 bytes, mirroring a real
        # container's byte stream: a text-mode write would translate newlines
        # (\n -> \r\n) and fail on characters the pipe's encoding cannot
        # represent (cp1252 on Windows, e.g. U+FFFD).
        sys.stdout.buffer.write(os.environ.get("FAKE_DOCKER_STDOUT", "command output").encode())
        sys.stderr.buffer.write(os.environ.get("FAKE_DOCKER_STDERR", "").encode())
        return int(os.environ.get("FAKE_DOCKER_START_RC", "0"))
    if argv and argv[0] == "exec":
        if "--health" in argv:
            if scenario == "realm-no-bridge":
                print("python: No module named conductor.runner.bridge", file=sys.stderr)
                return 1
            if scenario == "realm-daemon-error":
                print("Cannot connect to the Docker daemon", file=sys.stderr)
                return 1
            features = os.environ.get("FAKE_DOCKER_FEATURES", "interrupt")
            print(
                json.dumps(
                    {
                        "ready": True,
                        "protocol_version": int(
                            os.environ.get("FAKE_DOCKER_PROTOCOL_VERSION", "2")
                        ),
                        "features": features.split(",") if features else [],
                    }
                )
            )
            return 0
        if "--interrupt" in argv:
            release_port = os.environ.get("FAKE_DOCKER_RELEASE_PORT")
            if release_port:
                with socket.create_connection(("127.0.0.1", int(release_port))) as release:
                    release.sendall(b"I")
            print('{"accepted":true}')
            return 0
        if argv[1:2] == ["-i"] and argv[3:8] == [
            "python",
            "-I",
            "-S",
            "-c",
            "import sys;exec(bytes.fromhex(sys.stdin.readline()))",
        ]:
            print(os.environ["FAKE_DOCKER_CWD_REPLY"])
            return int(os.environ["FAKE_DOCKER_CWD_RC"])
        request = json.loads(stdin)
        if "--release-continuation" in argv:
            return 0
        if scenario.startswith("validator-") and request["agent"]["name"].startswith("writer"):
            grader = "passed" in (request["agent"]["output"] or {})
            continued = "continuation_handle" in request
            if continued and scenario == "validator-refuse":
                print('{"type":"continuation_unavailable","data":{}}', flush=True)
                return 4
            if continued and scenario == "validator-lost":
                print('{"type":"bridge_ready","data":{}}', flush=True)
                return 1
            if grader:
                release_port = os.environ.get("FAKE_DOCKER_RELEASE_PORT")
                if release_port:
                    with socket.create_connection(("127.0.0.1", int(release_port))) as release:
                        release.recv(1)
                content = {"passed": scenario == "validator-pass", "issues": ["fix the draft"]}
            else:
                content = {
                    "answer": "revised"
                    if continued or "fix the draft" in (request["rendered_prompt"])
                    else "original"
                }
            result_data: dict[str, Any] = {
                "content": content,
                "partial": grader and scenario == "validator-partial",
            }
            if request.get("retain_continuation"):
                result_data["continuation_handle"] = "ec" * 16
            print(json.dumps({"type": "result", "data": result_data}), flush=True)
            return 0
        if scenario == "realm-malformed":
            sys.stdout.buffer.write(b"{not-json}\n")
            sys.stdout.buffer.flush()
            return 0
        if scenario == "realm-error":
            sys.stdout.buffer.write(
                json.dumps({"type": "error", "data": {"message": "secret-overlay"}}).encode()
                + b"\n"
            )
            sys.stdout.buffer.flush()
            return 0
        if scenario.startswith("realm-classified"):
            # A terminal error frame carrying the provider's failure classification.
            kind = "mystery" if scenario == "realm-classified-unknown" else "timeout"
            frame = {
                "type": "error",
                "data": {"message": "request timed out", "failure_kind": kind},
            }
            sys.stdout.buffer.write(json.dumps(frame).encode() + b"\n")
            if scenario == "realm-classified-then-event":
                event = {"type": "agent_message", "data": {"text": "late"}}
                sys.stdout.buffer.write(json.dumps(event).encode() + b"\n")
            sys.stdout.buffer.flush()
            return 1 if scenario == "realm-classified-bridge-fails" else 0
        if scenario == "realm-old-422":
            sys.stdout.buffer.write(
                json.dumps({"type": "error", "data": {"message": "runner HTTP 422"}}).encode()
                + b"\n"
            )
            sys.stdout.buffer.flush()
            return 0
        event = {"type": "agent_message", "data": {"text": "streamed"}}
        sys.stdout.buffer.write(json.dumps(event).encode() + b"\n")
        sys.stdout.buffer.flush()
        if scenario == "realm-truncated":
            return 0
        release_port = os.environ.get("FAKE_DOCKER_RELEASE_PORT")
        release_byte = b""
        if release_port:
            with socket.create_connection(("127.0.0.1", int(release_port))) as release:
                release_byte = release.recv(1)
        result = {
            "type": "result",
            "data": {
                "content": {"answer": request["agent"]["name"]},
                "partial": release_byte == b"I",
            },
        }
        if scenario == "realm-cache-ttl":
            result["data"].update(
                model="claude-sonnet-4-20250514",
                input_tokens=100,
                cache_write_tokens=80,
                cache_write_1h_tokens=50,
            )
        sys.stdout.buffer.write(json.dumps(result).encode() + b"\n")
        sys.stdout.buffer.flush()
        return 0
    if argv[:2] == ["ps", "-aq"]:
        if scenario == "mcp-inventory-fails":
            print("inventory denied: SECRET_DAEMON_VALUE", file=sys.stderr)
            return 1
        requested = dict(
            argv[i + 1].removeprefix("label=").split("=", 1)
            for i, flag in enumerate(argv[:-1])
            if flag == "--filter"
        )
        for name, data in state["containers"].items():
            if all(data["Config"]["Labels"].get(k) == v for k, v in requested.items()):
                print(data["Id"] if "--no-trunc" in argv else name)
        return 0
    if argv and argv[0] == "kill":
        if scenario in {"termination-fails", "realm-classified-retire-fails"}:
            print("kill denied", file=sys.stderr)
            return 1
        return 0
    if argv[:3] == ["stop", "-t", "5"] and len(argv) == 4:
        return 0
    if argv[:2] == ["rm", "-f"]:
        if scenario in {"termination-fails", "realm-classified-retire-fails"}:
            print("remove denied", file=sys.stderr)
            return 1
        name = next(
            (
                key
                for key, item in state["containers"].items()
                if key == argv[-1] or item.get("Id") == argv[-1]
            ),
            argv[-1],
        )
        state["containers"].pop(name, None)
        _save(state_path, state)
        return 0
    print(f"unsupported fake docker argv: {argv}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
