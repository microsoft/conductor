"""The file-based control channel between ``conductor service`` commands and the supervisor.

Client and endpoint are exercised in-process against a temporary service directory: no
supervisor process, no sleeping (the client's ``sleep`` drives the endpoint instead).
"""

from __future__ import annotations

import json
import os
import stat
import sys
import threading
import time
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from conductor.service import control as ctl
from conductor.service import state as state_mod
from conductor.service.control import (
    ControlEndpoint,
    ControlError,
    ControlResult,
    control_dir,
    descriptor_path,
    read_descriptor,
    request_from_dict,
    result_from_dict,
    result_to_dict,
    submit,
)
from conductor.service.state import HEARTBEAT_FILE_NAME, write_heartbeat


@pytest.fixture
def sdir(tmp_path: Path) -> Path:
    path = tmp_path / "service"
    path.mkdir()
    return path


def _endpoint(sdir: Path, **kwargs: Any) -> ControlEndpoint:
    endpoint = ControlEndpoint(sdir, **kwargs)
    endpoint.publish()
    return endpoint


def _serving(
    endpoint: ControlEndpoint, answer: Callable[[ctl.ControlRequest], ControlResult]
) -> Callable[[float], None]:
    """A client ``sleep`` that lets the endpoint serve whatever is waiting."""

    def _sleep(_seconds: float) -> None:
        for request in endpoint.claim(8):
            endpoint.reply(request, answer(request))

    return _sleep


def _ok(request: ctl.ControlRequest) -> ControlResult:
    return ControlResult(ok=True, outcome="paused", message=f"paused {request.monitor}")


def _request(sdir: Path, endpoint: ControlEndpoint, **overrides: Any) -> str:
    request_id = overrides.pop("id", uuid.uuid4().hex)
    payload = {
        "version": 1,
        "id": request_id,
        "session": endpoint.session,
        "action": "pause",
        "monitor": "mon",
        "created_at": time.time(),
        "admission_deadline": time.time() + 30,
        **overrides,
    }
    path = control_dir(sdir) / "requests" / f"{request_id}.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return request_id


def _reply(sdir: Path, request_id: str) -> ControlResult:
    path = control_dir(sdir) / "replies" / f"{request_id}.json"
    return result_from_dict(json.loads(path.read_text()), request_id)


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


class TestProtocol:
    def _valid(self) -> dict[str, Any]:
        return {
            "version": 1,
            "id": "a" * 32,
            "session": "b" * 32,
            "action": "trigger",
            "monitor": "mon",
            "created_at": 1.0,
            "admission_deadline": 31.0,
        }

    def test_valid_request(self) -> None:
        request = request_from_dict(self._valid())
        assert request.action == "trigger" and request.monitor == "mon"
        assert request_from_dict(request.to_dict()) == request

    @pytest.mark.parametrize(
        "change",
        [
            {"version": 2},
            {"version": True},
            {"id": "../../etc/passwd"},
            {"id": "A" * 32},
            {"session": 5},
            {"action": "stop"},
            {"monitor": ""},
            {"monitor": "x" * 300},
            {"monitor": "bad\nname"},
            {"monitor": ["mon"]},
            {"created_at": "now"},
            {"created_at": 10**400},
            {"admission_deadline": 10**400},
            {"admission_deadline": float("inf")},
            {"admission_deadline": True},
            {"extra": 1},
        ],
    )
    def test_invalid_requests_are_rejected(self, change: dict[str, Any]) -> None:
        with pytest.raises(ControlError):
            request_from_dict({**self._valid(), **change})

    def test_missing_field_is_rejected(self) -> None:
        data = self._valid()
        del data["monitor"]
        with pytest.raises(ControlError):
            request_from_dict(data)

    def test_reply_round_trip_and_validation(self) -> None:
        result = ControlResult(ok=False, outcome="failed", code="launch_failed", run_id="r1")
        data = result_to_dict("c" * 32, result)
        assert result_from_dict(data, "c" * 32) == result
        with pytest.raises(ControlError, match="another request"):
            result_from_dict(data, "d" * 32)
        for bad in (
            {"outcome": "maybe"},
            {"outcome": []},
            {"outcome": {}},
            {"ok": "yes"},
            {"run_id": 3},
            {"extra": 1},
        ):
            with pytest.raises(ControlError):
                result_from_dict({**data, **bad}, "c" * 32)

    def test_long_messages_are_truncated(self) -> None:
        data = result_to_dict(
            "c" * 32, ControlResult(ok=True, outcome="paused", message="x" * 5000)
        )
        assert len(data["message"]) == ctl.MAX_MESSAGE_CHARS

    def test_executed_classification(self) -> None:
        assert ControlResult.refused("paused", "x").executed is False
        assert ControlResult(ok=False, outcome="unknown", code="indeterminate").executed is None
        assert ControlResult(ok=False, outcome="failed", code="launch_failed").executed is True
        assert ControlResult(ok=True, outcome="launched").executed is True


class TestDescriptor:
    def test_publish_and_retire(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir, pid=1234)
        descriptor = read_descriptor(sdir)
        assert descriptor is not None
        assert descriptor.session == endpoint.session and descriptor.pid == 1234
        endpoint.retire()
        assert read_descriptor(sdir) is None

    def test_retire_leaves_another_sessions_descriptor(self, sdir: Path) -> None:
        old = _endpoint(sdir)
        new = _endpoint(sdir)
        old.retire()
        descriptor = read_descriptor(sdir)
        assert descriptor is not None and descriptor.session == new.session

    @pytest.mark.parametrize(
        "payload",
        [
            "{broken",
            json.dumps({"version": 9, "session": "a" * 32, "pid": 1, "started_at": 1}),
            json.dumps({"version": 1, "session": "x", "pid": 1, "started_at": 1}),
            json.dumps({"version": 1, "session": "a" * 32, "pid": True, "started_at": 1}),
            json.dumps({"version": 1, "session": "a" * 32, "pid": 1, "started_at": 10**400}),
        ],
    )
    def test_malformed_descriptor_is_an_error(self, sdir: Path, payload: str) -> None:
        descriptor_path(sdir).write_text(payload)
        with pytest.raises(ControlError):
            read_descriptor(sdir)

    @pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
    def test_files_and_directories_are_owner_only(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        assert stat.S_IMODE(descriptor_path(sdir).stat().st_mode) == 0o600
        for directory in (endpoint.root, endpoint.requests, endpoint.claimed, endpoint.replies):
            assert stat.S_IMODE(directory.stat().st_mode) == 0o700
        response = submit(sdir, "pause", "mon", sleep=_serving(endpoint, _ok))
        assert response.ok
        assert stat.S_IMODE(endpoint.requests.stat().st_mode) == 0o700


class TestClient:
    def test_request_and_reply_are_matched(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        response = submit(sdir, "pause", "mon", sleep=_serving(endpoint, _ok))
        assert response.ok and response.result.outcome == "paused"
        assert response.request_id is not None
        assert response.to_dict() == {
            "ok": True,
            "action": "pause",
            "monitor": "mon",
            "request_id": response.request_id,
            "outcome": "paused",
            "run_id": None,
            "code": None,
            "message": "paused mon",
            "executed": True,
        }
        # The client consumes its reply; nothing is left behind.
        for directory in (endpoint.requests, endpoint.claimed, endpoint.replies):
            assert list(directory.iterdir()) == []

    def test_no_descriptor_and_no_heartbeat_is_not_running(self, sdir: Path) -> None:
        response = submit(sdir, "trigger", "mon")
        assert not response.ok and response.result.code == ctl.NOT_RUNNING
        assert response.request_id is None
        assert response.result.executed is False
        assert not control_dir(sdir).exists()

    def test_fresh_heartbeat_without_descriptor_is_an_older_supervisor(self, sdir: Path) -> None:
        write_heartbeat(
            sdir / HEARTBEAT_FILE_NAME,
            {"updated_at_epoch": time.time(), "heartbeat_interval": 15.0, "stopping": False},
        )
        response = submit(sdir, "trigger", "mon")
        assert response.result.code == ctl.UNSUPPORTED

    def test_stopped_heartbeat_without_descriptor_is_not_running(self, sdir: Path) -> None:
        write_heartbeat(
            sdir / HEARTBEAT_FILE_NAME,
            {"updated_at_epoch": time.time(), "heartbeat_interval": 15.0, "stopping": True},
        )
        assert submit(sdir, "trigger", "mon").result.code == ctl.NOT_RUNNING

    def test_unsupported_descriptor_version(self, sdir: Path) -> None:
        descriptor_path(sdir).write_text(
            json.dumps({"version": 2, "session": "a" * 32, "pid": os.getpid(), "started_at": 1})
        )
        assert submit(sdir, "pause", "mon").result.code == ctl.UNSUPPORTED

    def test_descriptor_of_a_dead_process_is_stale(self, sdir: Path) -> None:
        _endpoint(sdir, pid=999_999)
        response = submit(sdir, "pause", "mon", pid_alive=lambda pid: False)
        assert response.result.code == ctl.STALE_ENDPOINT
        assert list((control_dir(sdir) / "requests").iterdir()) == []

    def test_invalid_monitor_name_is_refused_without_a_request(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        response = submit(sdir, "pause", "bad\x00name")
        assert response.result.code == ctl.INVALID_REQUEST
        assert list(endpoint.requests.iterdir()) == []

    def test_unknown_action_is_a_programming_error(self, sdir: Path) -> None:
        with pytest.raises(ValueError):
            submit(sdir, "stop", "mon")

    def test_admission_timeout_withdraws_the_request(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        clock = FakeClock()

        def _sleep(seconds: float) -> None:
            clock.now += seconds

        response = submit(
            sdir, "trigger", "mon", clock=clock, monotonic=clock, sleep=_sleep, admission_timeout=1
        )
        assert response.result.code == ctl.ADMISSION_TIMEOUT
        assert response.result.executed is False
        assert list(endpoint.requests.iterdir()) == []
        # A late supervisor finds nothing to execute.
        assert endpoint.claim(8) == []

    @pytest.mark.parametrize("wall_jump", [-3600, 3600])
    @pytest.mark.parametrize("claimed", [False, True])
    def test_wait_bounds_ignore_wall_clock_changes(
        self, sdir: Path, wall_jump: int, claimed: bool
    ) -> None:
        wall = FakeClock()
        elapsed = FakeClock()
        endpoint = _endpoint(sdir, clock=wall)
        sleeps: list[float] = []
        requests: list[dict[str, Any]] = []

        def _sleep(seconds: float) -> None:
            if not sleeps:
                [path] = endpoint.requests.iterdir()
                requests.append(json.loads(path.read_text()))
                if claimed:
                    assert len(endpoint.claim(8)) == 1
            sleeps.append(seconds)
            elapsed.now += seconds
            wall.now += wall_jump
            assert len(sleeps) < 20

        response = submit(
            sdir,
            "trigger",
            "mon",
            clock=wall,
            monotonic=elapsed,
            sleep=_sleep,
            admission_timeout=1,
            completion_timeout=1,
        )
        assert response.result.code == (ctl.INDETERMINATE if claimed else ctl.ADMISSION_TIMEOUT)
        assert 1 <= sum(sleeps) <= 1.2
        assert requests[0]["created_at"] == 1_000
        assert requests[0]["admission_deadline"] == 1_001

    def test_claim_wins_the_race_against_cancellation(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        endpoint = _endpoint(sdir, clock=clock)
        real_unlink = ctl._unlink
        claimed: list[ctl.ControlRequest] = []

        def _unlink(path: Path) -> bool:
            if path.parent == endpoint.requests and not claimed:
                # The supervisor takes it just before the client's withdrawal.
                claimed.extend(endpoint.claim(8))
            return real_unlink(path)

        def _sleep(seconds: float) -> None:
            clock.now += seconds
            for request in claimed:
                endpoint.reply(request, ControlResult(ok=True, outcome="launched", run_id="r1"))
            claimed.clear()

        monkeypatch.setattr(ctl, "_unlink", _unlink)
        response = submit(
            sdir, "trigger", "mon", clock=clock, monotonic=clock, sleep=_sleep, admission_timeout=0
        )
        assert response.ok and response.result.run_id == "r1"

    def test_lost_reply_after_claim_is_indeterminate_and_not_retried(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        clock = FakeClock()
        endpoint = _endpoint(sdir, clock=clock)
        writes: list[Path] = []
        real_write = ctl.atomic_write_json

        def _write(path: Path, payload: dict[str, Any]) -> None:
            writes.append(path)
            real_write(path, payload)

        def _sleep(seconds: float) -> None:
            clock.now += 10
            endpoint.claim(8)  # taken, never answered

        monkeypatch.setattr(ctl, "atomic_write_json", _write)
        response = submit(
            sdir,
            "trigger",
            "mon",
            clock=clock,
            monotonic=clock,
            sleep=_sleep,
            completion_timeout=60,
        )
        assert response.result.code == ctl.INDETERMINATE
        assert response.result.outcome == "unknown" and response.result.executed is None
        assert [p.parent.name for p in writes] == ["requests"]
        assert "timeout does not cancel a claimed request" in response.result.message
        assert "may have executed or may still execute" in response.result.message
        assert "status alone does not make retrying safe" in response.result.message

    def test_interrupt_before_claim_withdraws_the_request(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            raise KeyboardInterrupt

        response = submit(sdir, "trigger", "mon", sleep=_sleep)
        assert response.result.code == ctl.CANCELLED and response.result.executed is False
        assert endpoint.claim(8) == []
        assert list(endpoint.requests.iterdir()) == []

    @pytest.mark.parametrize("claimed", [False, True])
    def test_interrupt_immediately_after_publication(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch, claimed: bool
    ) -> None:
        endpoint = _endpoint(sdir)
        write = ctl.atomic_write_json
        taken: list[ctl.ControlRequest] = []

        def _write(path: Path, payload: dict[str, Any]) -> None:
            write(path, payload)
            if path.parent == endpoint.requests:
                if claimed:
                    taken.extend(endpoint.claim(8))
                raise KeyboardInterrupt

        monkeypatch.setattr(ctl, "atomic_write_json", _write)
        response = submit(sdir, "trigger", "mon")
        assert response.result.code == (ctl.INDETERMINATE if claimed else ctl.CANCELLED)
        assert response.result.executed is (None if claimed else False)
        assert endpoint.claim(8) == []
        assert len(taken) == int(claimed)
        assert list(endpoint.requests.iterdir()) == []

    def test_submission_io_error_is_not_an_interruption(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        endpoint = _endpoint(sdir)

        def _write(path: Path, payload: dict[str, Any]) -> None:
            raise OSError("read-only filesystem")

        monkeypatch.setattr(ctl, "atomic_write_json", _write)
        response = submit(sdir, "trigger", "mon")
        assert response.result.code == ctl.IO_ERROR
        assert response.result.executed is False
        assert endpoint.claim(8) == []

    def test_interrupt_after_claim_is_indeterminate(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            if endpoint.claim(8):
                return
            raise KeyboardInterrupt

        response = submit(sdir, "trigger", "mon", sleep=_sleep)
        assert response.result.code == ctl.INDETERMINATE
        assert response.result.executed is None

    def test_other_exceptions_withdraw_and_propagate(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            raise SystemExit(3)

        with pytest.raises(SystemExit):
            submit(sdir, "trigger", "mon", sleep=_sleep)
        assert list(endpoint.requests.iterdir()) == []

    def test_supervisor_exit_before_claim_is_not_executed(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            descriptor_path(sdir).unlink()

        response = submit(sdir, "trigger", "mon", sleep=_sleep)
        assert response.result.code == ctl.SUPERVISOR_STOPPED
        assert list(endpoint.requests.iterdir()) == []

    def test_supervisor_exit_after_claim_is_indeterminate(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            if endpoint.claim(8):
                descriptor_path(sdir).unlink()

        response = submit(sdir, "trigger", "mon", sleep=_sleep)
        assert response.result.code == ctl.INDETERMINATE

    def test_unreadable_reply_is_indeterminate(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            for request in endpoint.claim(8):
                (endpoint.replies / f"{request.id}.json").write_text("{not json")

        response = submit(sdir, "trigger", "mon", sleep=_sleep)
        assert response.result.code == ctl.INDETERMINATE

    def test_non_string_reply_outcome_is_indeterminate(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)

        def _sleep(_seconds: float) -> None:
            for request in endpoint.claim(8):
                payload = result_to_dict(request.id, _ok(request))
                payload["outcome"] = []
                (endpoint.replies / f"{request.id}.json").write_text(json.dumps(payload))

        response = submit(sdir, "trigger", "mon", sleep=_sleep)
        assert response.result.code == ctl.INDETERMINATE
        assert response.result.executed is None

    def test_client_never_writes_supervisor_state(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        before = sorted(p.relative_to(sdir) for p in sdir.rglob("*"))
        submit(sdir, "trigger", "mon", sleep=_serving(endpoint, _ok))
        after = sorted(p.relative_to(sdir) for p in sdir.rglob("*"))
        assert after == before
        assert not (sdir / "state.json").exists()

    def test_concurrent_submissions_each_get_their_own_reply(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        stop = threading.Event()

        def _serve() -> None:
            while not stop.is_set():
                for request in endpoint.claim(3):
                    endpoint.reply(
                        request,
                        ControlResult(ok=True, outcome="paused", message=request.monitor),
                    )
                time.sleep(0.01)

        server = threading.Thread(target=_serve)
        server.start()
        results: dict[str, Any] = {}

        def _client(name: str) -> None:
            results[name] = submit(sdir, "pause", name, poll=0.01)

        clients = [threading.Thread(target=_client, args=(f"m{i}",)) for i in range(12)]
        try:
            for thread in clients:
                thread.start()
            for thread in clients:
                thread.join(timeout=30)
        finally:
            stop.set()
            server.join(timeout=30)
        assert {name: r.result.message for name, r in results.items()} == {
            f"m{i}": f"m{i}" for i in range(12)
        }
        assert len({r.request_id for r in results.values()}) == 12


class TestEndpoint:
    def test_claim_is_bounded_and_oldest_first(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        ids = []
        for i in range(5):
            request_id = _request(sdir, endpoint, monitor=f"m{i}")
            path = endpoint.requests / f"{request_id}.json"
            os.utime(path, (1_000 + i, 1_000 + i))
            ids.append(request_id)
        first = endpoint.claim(2)
        assert [r.id for r in first] == ids[:2]
        assert endpoint.has_requests()
        rest = endpoint.claim(8)
        assert [r.id for r in rest] == ids[2:]
        assert not endpoint.has_requests()

    def test_has_requests_ignores_temporary_files(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        (endpoint.requests / f".{'a' * 32}.json.x.tmp").write_text("{}")
        assert not endpoint.has_requests()

    def test_stale_session_is_refused_not_executed(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        request_id = _request(sdir, endpoint, session="f" * 32)
        assert endpoint.claim(8) == []
        assert _reply(sdir, request_id).code == ctl.STALE_SESSION

    def test_expired_request_is_refused(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        request_id = _request(sdir, endpoint, admission_deadline=time.time() - 1)
        assert endpoint.claim(8) == []
        assert _reply(sdir, request_id).code == ctl.EXPIRED

    @pytest.mark.parametrize(
        "content",
        ["{broken", "[]", json.dumps({"version": 1}), "x" * (ctl.MAX_REQUEST_BYTES + 10)],
    )
    def test_invalid_or_oversized_request_is_refused(self, sdir: Path, content: str) -> None:
        endpoint = _endpoint(sdir)
        request_id = uuid.uuid4().hex
        (endpoint.requests / f"{request_id}.json").write_text(content)
        assert endpoint.claim(8) == []
        assert _reply(sdir, request_id).code == ctl.INVALID_REQUEST
        assert list(endpoint.claimed.iterdir()) == []

    def test_request_whose_id_differs_from_its_name_is_refused(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        request_id = _request(sdir, endpoint)
        path = endpoint.requests / f"{request_id}.json"
        payload = json.loads(path.read_text())
        payload["id"] = "e" * 32
        path.write_text(json.dumps(payload))
        assert endpoint.claim(8) == []
        assert _reply(sdir, request_id).code == ctl.INVALID_REQUEST

    @pytest.mark.skipif(sys.platform == "win32", reason="symlinks need privileges on Windows")
    def test_symlinked_request_is_discarded_unread(self, sdir: Path, tmp_path: Path) -> None:
        endpoint = _endpoint(sdir)
        target = tmp_path / "secret.json"
        target.write_text("{}")
        link = endpoint.requests / f"{uuid.uuid4().hex}.json"
        link.symlink_to(target)
        assert endpoint.claim(8) == []
        assert not link.exists() and not link.is_symlink()
        assert target.read_text() == "{}"
        assert list(endpoint.replies.iterdir()) == []

    def test_directory_named_like_a_request_is_discarded(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        (endpoint.requests / f"{uuid.uuid4().hex}.json").mkdir()
        assert endpoint.claim(8) == []

    def test_duplicate_request_id_is_not_processed_twice(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        request_id = _request(sdir, endpoint)
        [request] = endpoint.claim(8)
        endpoint.reply(request, _ok(request))
        _request(sdir, endpoint, id=request_id)
        assert endpoint.claim(8) == []
        assert not (endpoint.requests / f"{request_id}.json").exists()

    def test_publish_refuses_earlier_sessions_requests_without_replay(self, sdir: Path) -> None:
        old = _endpoint(sdir)
        waiting = _request(sdir, old)
        abandoned = _request(sdir, old)
        # A crash: one request was claimed but never answered, one never claimed.
        os.rename(old.requests / f"{abandoned}.json", old.claimed / f"{abandoned}.json")
        new = _endpoint(sdir)
        assert new.session != old.session
        assert _reply(sdir, waiting).code == ctl.STALE_SESSION
        interrupted = _reply(sdir, abandoned)
        assert interrupted.code == ctl.INTERRUPTED and interrupted.outcome == "unknown"
        assert new.claim(8) == []
        assert list(new.claimed.iterdir()) == []

    def test_retire_refuses_unclaimed_requests(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        request_id = _request(sdir, endpoint)
        endpoint.retire()
        assert _reply(sdir, request_id).code == ctl.SHUTTING_DOWN

    def test_cleanup_removes_only_expired_artifacts(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        old_reply = endpoint.replies / f"{'1' * 32}.json"
        new_reply = endpoint.replies / f"{'2' * 32}.json"
        old_tmp = endpoint.requests / ".x.json.abc.tmp"
        old_request = endpoint.requests / f"{'3' * 32}.json"
        for path in (old_reply, new_reply, old_tmp, old_request):
            path.write_text("{}")
        ancient = time.time() - ctl.ARTIFACT_RETENTION_SECONDS - 10
        for path in (old_reply, old_tmp, old_request):
            os.utime(path, (ancient, ancient))
        endpoint.cleanup(force=True)
        assert not old_reply.exists() and not old_tmp.exists()
        assert new_reply.exists()
        # A request is answered, never silently aged out.
        assert old_request.exists()

    def test_cleanup_is_rate_limited(self, sdir: Path) -> None:
        endpoint = _endpoint(sdir)
        stale = endpoint.replies / f"{'1' * 32}.json"
        stale.write_text("{}")
        ancient = time.time() - ctl.ARTIFACT_RETENTION_SECONDS - 10
        os.utime(stale, (ancient, ancient))
        endpoint.cleanup()
        assert stale.exists()  # publish just cleaned up
        endpoint.cleanup(now=time.time() + 120)
        assert not stale.exists()

    def test_scan_is_bounded(self, sdir: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(ctl, "MAX_SCAN_ENTRIES", 3)
        endpoint = _endpoint(sdir)
        for i in range(10):
            _request(sdir, endpoint, monitor=f"m{i}")
        assert len(endpoint.claim(100)) <= 3


class TestWindowsSharingViolation:
    def test_claim_retries_a_sharing_violation(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        endpoint = _endpoint(sdir)
        _request(sdir, endpoint)
        real_rename = os.rename
        calls = {"n": 0}

        def _flaky(src: Any, dst: Any) -> None:
            calls["n"] += 1
            if calls["n"] < 3:
                raise PermissionError("sharing violation")
            real_rename(src, dst)

        monkeypatch.setattr(state_mod.sys, "platform", "win32")
        monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(os, "rename", _flaky)
        assert len(endpoint.claim(8)) == 1
        assert calls["n"] == 3

    def test_persistent_violation_on_withdrawal_is_bounded(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _endpoint(sdir)
        clock = FakeClock()
        calls = {"n": 0}
        real_unlink = os.unlink

        def _locked(path: Any, *args: Any, **kwargs: Any) -> None:
            if Path(path).parent.name == "requests":
                calls["n"] += 1
                raise PermissionError("sharing violation")
            real_unlink(path, *args, **kwargs)

        def _sleep(seconds: float) -> None:
            clock.now += 31

        monkeypatch.setattr(state_mod.sys, "platform", "win32")
        monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(state_mod.os, "chmod", lambda *_a: None)
        monkeypatch.setattr(os, "unlink", _locked)
        response = submit(
            sdir,
            "trigger",
            "mon",
            clock=clock,
            monotonic=clock,
            sleep=_sleep,
            completion_timeout=60,
        )
        # The withdrawal could not be confirmed, so the outcome is not claimed either way.
        assert response.result.code == ctl.INDETERMINATE
        assert calls["n"] == state_mod._SHARING_VIOLATION_RETRIES

    def test_read_reply_retries_a_sharing_violation(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        endpoint = _endpoint(sdir)
        real_open = os.open
        calls = {"n": 0}

        def _flaky(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            candidate = Path(path)
            if candidate.parent.name == "replies" and candidate.exists():
                calls["n"] += 1
                if calls["n"] < 3:
                    raise PermissionError("sharing violation")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(state_mod.sys, "platform", "win32")
        monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(os, "open", _flaky)
        response = submit(sdir, "pause", "mon", sleep=_serving(endpoint, _ok))
        assert response.ok
        assert calls["n"] == 3

    def test_persistent_violation_on_read_reply_is_bounded(
        self, sdir: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        endpoint = _endpoint(sdir)
        real_open = os.open
        calls = {"n": 0}

        def _locked(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
            candidate = Path(path)
            if candidate.parent.name == "replies" and candidate.exists():
                calls["n"] += 1
                raise PermissionError("sharing violation")
            return real_open(path, flags, *args, **kwargs)

        monkeypatch.setattr(state_mod.sys, "platform", "win32")
        monkeypatch.setattr(state_mod.time, "sleep", lambda _s: None)
        monkeypatch.setattr(os, "open", _locked)
        response = submit(sdir, "pause", "mon", sleep=_serving(endpoint, _ok))
        assert response.result.code == ctl.INDETERMINATE
        assert calls["n"] == state_mod._SHARING_VIOLATION_RETRIES
