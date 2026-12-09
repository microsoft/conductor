"""Reconciliation semantics of :class:`conductor.service.supervisor.Supervisor`.

Driven entirely through the in-memory :class:`FakeAdapter` and a fake clock:
no processes, no sleeping through backoff.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from conductor.service.state import (
    MonitorState,
    PendingLaunch,
    ServiceStateError,
    StateStore,
    WorkItem,
)
from conductor.service.supervisor import (
    LaunchOutcome,
    LiveRun,
    Ownership,
    PendingCheck,
    PendingEvidence,
    ProcessIdentity,
    StopResult,
    Supervisor,
    TerminalInfo,
)

from .conftest import FakeAdapter, FakeClock, load

CONFIG = """\
defaults:
  restart:
    backoff_initial: 10s
    backoff_max: 40s
    healthy_after: 60s
monitors:
  mon:
    workflow: ./wf.yaml
    inputs:
      repo: a/b
"""


@pytest.fixture
def store(tmp_path: Path) -> StateStore:
    return StateStore(tmp_path / "state" / "state.json")


@pytest.fixture
def adapter(clock: FakeClock) -> FakeAdapter:
    return FakeAdapter(clock=clock)


def _supervisor(adapter: FakeAdapter, store: StateStore, clock: FakeClock) -> Supervisor:
    return Supervisor(adapter, store, clock=clock)


def _config(tmp_path: Path, text: str = CONFIG):
    return load(tmp_path, text)


class TestLaunchAndAdopt:
    def test_launches_when_nothing_runs_and_journals_identity(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        report = _supervisor(adapter, store, clock).reconcile(config)
        assert adapter.launches == [("mon", "run0001", 40001)]
        ms = store.load().monitors["mon"]
        assert ms.last_run_id == "run0001"
        assert ms.spec == config.monitors["mon"].spec.spec_hash
        assert ms.pending is None
        assert report.monitors["mon"].status == "running"

    def test_second_pass_keeps_the_run(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        assert adapter.stops == []

    def test_adopts_tagged_run_without_prior_state(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        spec = config.monitors["mon"].spec.spec_hash
        adapter.add_run("existing", "mon", spec, started_at=clock.now - 30)
        _supervisor(adapter, store, clock).reconcile(config)
        assert adapter.launches == []
        assert store.load().monitors["mon"].last_run_id == "existing"

    def test_adoption_clears_retry_without_forgiving_quick_failures(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        spec = config.monitors["mon"].spec.spec_hash
        state = store.load()
        state.monitors["mon"] = MonitorState(spec=spec, failures=2, retry_at=clock.now - 1)
        store.save(state)
        adapter.add_run("existing", "mon", spec, started_at=clock.now)
        _supervisor(adapter, store, clock).reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.retry_at is None
        assert ms.failures == 2

    def test_restarted_supervisor_does_not_duplicate(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        _supervisor(adapter, store, clock).reconcile(config)
        _supervisor(adapter, store, clock).reconcile(config)
        assert len(adapter.launches) == 1


class TestDuplicatesAndReplacement:
    def test_keeps_oldest_duplicate_and_stops_the_rest(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        spec = config.monitors["mon"].spec.spec_hash
        adapter.add_run("bbbb", "mon", spec, started_at=clock.now - 100)
        adapter.add_run("aaaa", "mon", spec, started_at=clock.now - 50)
        adapter.add_run("cccc", "mon", spec, started_at=clock.now - 100)
        _supervisor(adapter, store, clock).reconcile(config)
        assert sorted(adapter.stops) == ["aaaa", "cccc"]
        assert set(adapter.runs) == {"bbbb"}
        assert adapter.launches == []

    def test_prefers_the_journaled_run(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        spec = config.monitors["mon"].spec.spec_hash
        adapter.add_run("old", "mon", spec, started_at=clock.now - 100)
        sup = _supervisor(adapter, store, clock)
        from conductor.service.state import MonitorState

        state = store.load()

        state.monitors["mon"] = MonitorState(spec=spec, last_run_id="mine")
        store.save(state)
        adapter.add_run("mine", "mon", spec, started_at=clock.now - 10)
        sup.reconcile(config)
        assert adapter.stops == ["old"]

    def test_spec_edit_stops_then_replaces(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        edited = _config(tmp_path, CONFIG.replace("a/b", "c/d"))
        sup.reconcile(edited)
        assert adapter.stops == ["run0001"]
        assert [launch[1] for launch in adapter.launches] == ["run0001", "run0002"]
        ms = store.load().monitors["mon"]
        assert ms.spec == edited.monitors["mon"].spec.spec_hash
        # The deliberate stop is not counted as a failure.
        assert ms.failures == 0

    def test_failed_stop_blocks_replacement(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        adapter.stop_refusals["run0001"] = "survived"
        report = sup.reconcile(_config(tmp_path, CONFIG.replace("a/b", "c/d")))
        assert len(adapter.launches) == 1
        assert report.monitors["mon"].status == "blocked"

    @pytest.mark.parametrize("identity", [ProcessIdentity.ALIVE, ProcessIdentity.UNKNOWN])
    def test_unconfirmed_identity_is_neither_stopped_nor_replaced(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        identity: ProcessIdentity,
    ) -> None:
        adapter.add_run("old", "mon", "obsolete-spec", identity=identity)
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert adapter.stops == []
        assert adapter.launches == []
        assert report.monitors["mon"].status == "blocked"

    def test_gated_run_stays_alive_and_blocks_replacement(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        adapter.add_run("gated", "mon", "obsolete-spec", at_gate=True)
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert adapter.stops == []
        assert adapter.launches == []
        assert any("human gate" in p for p in report.monitors["mon"].problems)


class TestOwnershipBoundaries:
    def test_untagged_runs_are_never_stopped(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        adapter.add_run("user-run", None, None)
        _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert adapter.stops == []
        assert "user-run" in adapter.runs
        assert len(adapter.launches) == 1

    def test_unknown_background_ownership_blocks_launches(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        adapter.add_run("mystery", None, None, ownership=None)
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert adapter.launches == []
        assert report.unknown_runs == ["mystery"]
        assert adapter.stops == []

    def test_unknown_foreground_ownership_does_not_block(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        adapter.add_run("fg", None, None, ownership=None, mode="fg", port=None)
        _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert len(adapter.launches) == 1

    def test_journaled_run_without_tags_is_attributed_but_never_stopped(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        run = adapter.runs["run0001"]
        adapter.runs["run0001"] = type(run)(run.record, None, run.identity)
        sup.reconcile(_config(tmp_path))
        assert len(adapter.launches) == 1
        # An edit makes it obsolete, but without readable tags it is not stopped.
        sup.reconcile(_config(tmp_path, CONFIG.replace("a/b", "x/y")))
        assert adapter.stops == []
        assert len(adapter.launches) == 1

    def test_incomplete_discovery_changes_nothing(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        adapter.discover_error = "corrupt record"
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert report.error is not None and "corrupt record" in report.error
        assert adapter.launches == [] and adapter.stops == []
        assert not store.path.exists()


class TestDisableAndRemove:
    def test_disable_stops_and_reenable_relaunches(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        disabled = CONFIG.replace("    workflow:", "    enabled: false\n    workflow:")
        report = sup.reconcile(_config(tmp_path, disabled))
        assert adapter.stops == ["run0001"]
        assert report.monitors["mon"].status == "disabled"
        sup.reconcile(_config(tmp_path, disabled))
        assert len(adapter.launches) == 1
        sup.reconcile(_config(tmp_path))
        assert len(adapter.launches) == 2

    def test_removed_monitor_runs_are_stopped_and_state_forgotten(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        sup.reconcile(_config(tmp_path, "monitors: {}\n"))
        assert adapter.stops == ["run0001"]
        assert "mon" not in store.load().monitors

    def test_removed_monitor_is_handled_even_when_nothing_is_due(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        adapter.add_run("orphan", "gone", "spec")
        _supervisor(adapter, store, clock).reconcile(_config(tmp_path), due=set())
        assert adapter.stops == ["orphan"]
        assert adapter.launches == []


class TestBackoffAndAccounting:
    def test_launch_failures_back_off_exponentially_and_cap(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        sup = _supervisor(adapter, store, clock)
        delays = []
        for _ in range(4):
            adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
            sup.reconcile(config)
            ms = store.load().monitors["mon"]
            assert ms.retry_at is not None
            delays.append(ms.retry_at - clock.now)
            # Not due yet: nothing happens.
            before = len(adapter.launches)
            sup.reconcile(config)
            assert len(adapter.launches) == before
            clock.now = ms.retry_at
        assert delays == [10, 20, 40, 40]

    def test_quick_exit_is_counted_once_and_backs_off(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        clock.advance(5)
        adapter.end("run0001", "failed", ended_at=clock.now)
        sup.reconcile(config)
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 1
        assert ms.last_exit == "failed"
        assert len(adapter.launches) == 1
        clock.advance(10)
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        ms = store.load().monitors["mon"]
        assert ms.retry_at is None
        assert ms.failures == 1
        clock.advance(1)
        adapter.end("run0002", "failed", ended_at=clock.now)
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 2
        assert ms.retry_at == clock.now + 20

    def test_end_without_tombstone_counts_as_unknown(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        adapter.end("run0001", None)
        sup.reconcile(_config(tmp_path))
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "unknown"
        assert ms.failures == 1

    def test_healthy_run_resets_failures(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
        sup.reconcile(config)
        clock.advance(10)
        sup.reconcile(config)
        assert store.load().monitors["mon"].failures == 1
        clock.advance(61)
        sup.reconcile(config)
        assert store.load().monitors["mon"].failures == 0

    def test_long_successful_run_under_always_relaunches_immediately(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        clock.advance(120)
        adapter.end("run0001", "success", ended_at=clock.now)
        sup.reconcile(_config(tmp_path))
        assert len(adapter.launches) == 2
        assert store.load().monitors["mon"].failures == 0

    def test_backoff_survives_supervisor_restart(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="boom"))
        _supervisor(adapter, store, clock).reconcile(config)
        clock.advance(5)
        restarted_adapter = FakeAdapter(clock=clock)
        report = _supervisor(restarted_adapter, store, clock).reconcile(config)
        assert restarted_adapter.launches == []
        assert report.monitors["mon"].status == "backoff"
        assert len(adapter.launches) == 1
        retry_at = store.load().monitors["mon"].retry_at
        assert retry_at is not None
        clock.now = retry_at
        _supervisor(restarted_adapter, store, clock).reconcile(config)
        assert len(restarted_adapter.launches) == 1

    def test_live_record_takes_precedence_over_terminal_record(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        adapter.terminals["run0001"] = TerminalInfo(status="failed", ended_at=clock.now)
        sup.reconcile(_config(tmp_path))
        ms = store.load().monitors["mon"]
        assert ms.failures == 0 and ms.last_counted_run_id is None
        assert len(adapter.launches) == 1

    def test_unreadable_terminal_evidence_blocks_the_monitor(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path))
        adapter.end("run0001", None)
        adapter.terminal_errors.add("run0001")
        report = sup.reconcile(_config(tmp_path))
        assert report.monitors["mon"].status == "error"
        assert len(adapter.launches) == 1


class TestCompletion:
    ON_FAILURE = CONFIG.replace("    inputs:", "    restart: {policy: on-failure}\n    inputs:")

    def test_successful_on_failure_run_is_not_relaunched_even_after_restart(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path, self.ON_FAILURE)
        _supervisor(adapter, store, clock).reconcile(config)
        clock.advance(5)
        adapter.end("run0001", "success", ended_at=clock.now)
        _supervisor(adapter, store, clock).reconcile(config)
        clock.advance(1000)
        report = _supervisor(adapter, store, clock).reconcile(config)
        assert len(adapter.launches) == 1
        assert report.monitors["mon"].status == "completed"

    def test_failed_on_failure_run_is_relaunched(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path, self.ON_FAILURE)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        clock.advance(100)
        adapter.end("run0001", "failed", ended_at=clock.now)
        sup.reconcile(config)
        assert len(adapter.launches) == 2

    def test_spec_change_rearms_a_completed_monitor(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path, self.ON_FAILURE))
        adapter.end("run0001", "success", ended_at=clock.now)
        sup.reconcile(_config(tmp_path, self.ON_FAILURE))
        sup.reconcile(_config(tmp_path, self.ON_FAILURE.replace("a/b", "q/r")))
        assert len(adapter.launches) == 2

    @pytest.mark.parametrize("adopt", [False, True])
    def test_restoring_completed_spec_after_another_spec_rearms_it(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        adopt: bool,
    ) -> None:
        original = _config(tmp_path, self.ON_FAILURE)
        edited = _config(tmp_path, self.ON_FAILURE.replace("a/b", "q/r"))
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(original)
        adapter.end("run0001", "success", ended_at=clock.now)
        sup.reconcile(original)
        if adopt:
            adapter.add_run("existing", "mon", edited.monitors["mon"].spec.spec_hash)
        assert sup.reconcile(edited).monitors["mon"].status == "running"
        assert store.load().monitors["mon"].completed_spec is None
        restored = sup.reconcile(original)
        assert restored.monitors["mon"].status == "running"
        assert store.load().monitors["mon"].spec == original.monitors["mon"].spec.spec_hash
        assert len(adapter.launches) == (2 if adopt else 3)

    @pytest.mark.parametrize("policy", ["never", "on-failure"])
    def test_quick_completion_has_no_retry_deadline(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        policy: str,
    ) -> None:
        text = CONFIG.replace("    inputs:", f"    restart: {{policy: {policy}}}\n    inputs:")
        config = _config(tmp_path, text)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        state = store.load()
        state.monitors["mon"].failures = 2
        state.monitors["mon"].retry_at = clock.now - 1
        store.save(state)
        adapter.end("run0001", "success", ended_at=clock.now)
        report = sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert report.monitors["mon"].status == "completed"
        assert ms.retry_at is None
        assert ms.failures == 2

    def test_never_policy_does_not_relaunch(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = "monitors:\n  mon:\n    workflow: ./wf.yaml\n    restart: {policy: never}\n"
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(_config(tmp_path, text))
        adapter.end("run0001", "failed", ended_at=clock.now)
        clock.advance(10_000)
        sup.reconcile(_config(tmp_path, text))
        assert len(adapter.launches) == 1


class TestPendingLaunches:
    def _crash_after_intent(self, store: StateStore, spec: str, clock: FakeClock) -> None:
        from conductor.service.state import MonitorState, ServiceState

        store.save(
            ServiceState(
                monitors={
                    "mon": MonitorState(
                        spec=spec,
                        pending=PendingLaunch(
                            run_id="crashed1", port=45000, spec=spec, created_at=clock.now
                        ),
                    )
                }
            )
        )

    def test_unknown_evidence_blocks_any_launch(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        self._crash_after_intent(store, config.monitors["mon"].spec.spec_hash, clock)
        clock.advance(3600)
        report = _supervisor(adapter, store, clock).reconcile(config)
        assert adapter.launches == []
        assert report.monitors["mon"].status == "pending"
        assert store.load().monitors["mon"].pending is not None

    def test_recorded_pending_run_is_adopted(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        spec = config.monitors["mon"].spec.spec_hash
        self._crash_after_intent(store, spec, clock)
        state = store.load()
        state.monitors["mon"].failures = 2
        state.monitors["mon"].retry_at = clock.now - 1
        store.save(state)
        # Its tags are not readable yet; the journal attributes it.
        adapter.add_run("crashed1", None, None, ownership=None)
        _supervisor(adapter, store, clock).reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.pending is None and ms.last_run_id == "crashed1"
        assert ms.retry_at is None and ms.failures == 2
        assert adapter.launches == [] and adapter.stops == []

    def test_absent_pending_launch_is_released_and_counted(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        self._crash_after_intent(store, config.monitors["mon"].spec.spec_hash, clock)
        adapter.pending_checks["crashed1"] = PendingCheck(PendingEvidence.ABSENT, "gone")
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.pending is None and ms.failures == 1
        assert adapter.launches == []
        clock.advance(10)
        sup.reconcile(config)
        assert len(adapter.launches) == 1

    def test_completed_pending_launch_is_counted_from_its_tombstone(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        self._crash_after_intent(store, config.monitors["mon"].spec.spec_hash, clock)
        adapter.pending_checks["crashed1"] = PendingCheck(PendingEvidence.COMPLETED)
        adapter.terminals["crashed1"] = TerminalInfo("failed", clock.now + 1)
        _supervisor(adapter, store, clock).reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.pending is None and ms.last_counted_run_id == "crashed1"
        assert ms.last_exit == "failed"

    def test_unconfirmed_launch_stays_pending_with_its_evidence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        adapter.launch_outcomes.append(
            LaunchOutcome(kind="unconfirmed", error="helper timed out", candidate_pids=(77,))
        )
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        pending = store.load().monitors["mon"].pending
        assert pending is not None
        assert pending.stage == "unconfirmed" and pending.candidate_pids == [77]
        clock.advance(10_000)
        sup.reconcile(config)
        assert len(adapter.launches) == 1

    def test_unrecorded_launch_stays_pending(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        adapter.launch_outcomes.append(
            LaunchOutcome(kind="launched", url="http://127.0.0.1:1", run_record_written=False)
        )
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        adapter.pending_checks["run0001"] = PendingCheck(
            PendingEvidence.UNRECORDED, dashboard_pid=99
        )
        sup.reconcile(config)
        pending = store.load().monitors["mon"].pending
        assert pending is not None and pending.stage == "unrecorded"
        assert pending.candidate_pids == [99]
        assert len(adapter.launches) == 1

    def test_intent_is_journaled_before_spawning(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        seen = {}
        original = adapter.launch

        def _launch(monitor, run_id, port):  # type: ignore[no-untyped-def]
            seen["pending"] = store.load().monitors["mon"].pending
            return original(monitor, run_id, port)

        adapter.launch = _launch  # type: ignore[method-assign]
        _supervisor(adapter, store, clock).reconcile(config)
        assert seen["pending"] is not None and seen["pending"].run_id == "run0001"

    def test_state_write_failure_refuses_the_launch(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def _fail(state):  # type: ignore[no-untyped-def]
            raise ServiceStateError("disk full")

        monkeypatch.setattr(store, "save", _fail)
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert adapter.launches == []
        assert report.error is not None and "disk full" in report.error

    def test_unreadable_state_changes_nothing(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        store.path.parent.mkdir(parents=True)
        store.path.write_text("{not json", encoding="utf-8")
        adapter.add_run("dup", "mon", "x")
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        assert report.error is not None
        assert adapter.launches == [] and adapter.stops == []


class TestScheduling:
    def test_not_due_monitor_is_skipped(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        _supervisor(adapter, store, clock).reconcile(_config(tmp_path), due=set())
        assert adapter.launches == []

    def test_should_stop_interrupts_between_monitors(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = CONFIG + "  two:\n    workflow: ./two.yaml\n"
        calls = {"n": 0}

        def _stop() -> bool:
            calls["n"] += 1
            return calls["n"] > 1

        report = _supervisor(adapter, store, clock).reconcile(
            _config(tmp_path, text), should_stop=_stop
        )
        assert report.interrupted
        assert [launch[0] for launch in adapter.launches] == ["mon"]

    def test_failure_in_one_monitor_is_isolated(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = CONFIG + "  two:\n    workflow: ./two.yaml\n"
        original = adapter.launch

        def _launch(monitor, run_id, port):  # type: ignore[no-untyped-def]
            if monitor.name == "mon":
                raise RuntimeError("adapter bug")
            return original(monitor, run_id, port)

        adapter.launch = _launch  # type: ignore[method-assign]
        report = _supervisor(adapter, store, clock).reconcile(_config(tmp_path, text))
        assert report.monitors["mon"].problems
        assert report.monitors["mon"].status == "error"
        assert [launch[0] for launch in adapter.launches] == ["two"]


def test_ownership_dataclass_defaults() -> None:
    assert Ownership(tagged=False).monitor is None


# ---------------------------------------------------------------------------
# Scheduled single-pass monitors
# ---------------------------------------------------------------------------

SCHEDULED = """\
defaults:
  restart:
    backoff_initial: 10s
    backoff_max: 40s
monitors:
  mon:
    workflow: ./wf.yaml
    schedule: 60s
"""


def _scheduled(tmp_path: Path, extra: str = "", restart: str = ""):
    text = SCHEDULED + "".join(f"    {line}\n" for line in extra.splitlines() if line)
    if restart:
        text = text.replace("backoff_initial: 10s", restart)
    return load(tmp_path, text)


class TestScheduledPasses:
    def test_a_new_schedule_starts_at_its_next_occurrence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        report = sup.reconcile(config)
        assert adapter.launches == []
        assert report.monitors["mon"].status == "idle"
        st = store.load().monitors["mon"].schedule
        assert st is not None and st.anchor == t0 and st.next_due == t0 + 60

        clock.advance(60)
        report = sup.reconcile(config)
        assert adapter.launches == [("mon", "run0001", 40001)]
        assert adapter.occurrences[0] is not None
        assert adapter.occurrences[0].due_at == t0 + 60
        assert adapter.occurrences[0].missed is False
        st = store.load().monitors["mon"].schedule
        assert st is not None and st.active is not None and st.active.run_id == "run0001"
        assert st.work is None
        assert report.monitors["mon"].status == "running"
        assert report.monitors["mon"].scheduled is not None

    def test_success_waits_for_the_next_occurrence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, restart="backoff_initial: 10s\n    policy: on-failure")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        adapter.end("run0001", "success", ended_at=t0 + 70)
        clock.now = t0 + 75
        report = sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert report.monitors["mon"].status == "idle"
        assert ms.failures == 0 and ms.completed_spec is None
        assert ms.schedule is not None and ms.schedule.last_success_at == t0 + 70
        assert len(adapter.launches) == 1
        clock.now = t0 + 120
        sup.reconcile(config)
        assert [r for _, r, _ in adapter.launches] == ["run0001", "run0002"]

    def test_a_failed_pass_retries_between_occurrences_with_its_due_time(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        adapter.end("run0001", "failed", ended_at=t0 + 65, error="ExecutionError: boom")
        clock.now = t0 + 66
        report = sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at == t0 + 75
        assert ms.last_error == "ExecutionError: boom"
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.retry and ms.schedule.work.due_at == t0 + 60
        assert report.monitors["mon"].status == "backoff"
        assert report.monitors["mon"].health == "failing"
        clock.now = t0 + 70
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        clock.now = t0 + 75
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        assert adapter.occurrences[1] is not None and adapter.occurrences[1].due_at == t0 + 60
        # The diagnostic survives the retry launch until a pass succeeds.
        assert store.load().monitors["mon"].last_error == "ExecutionError: boom"
        adapter.end("run0002", "success", ended_at=t0 + 80)
        clock.now = t0 + 81
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 0 and ms.last_error is None and ms.retry_at is None

    def test_uptime_never_resets_failures(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, restart="backoff_initial: 10s\n    healthy_after: 1s")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        clock.now = t0 + 500
        adapter.end("run0001", "failed", ended_at=t0 + 400)
        sup.reconcile(config)
        assert store.load().monitors["mon"].failures == 1

    def test_never_records_failures_but_keeps_the_schedule(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = SCHEDULED.replace(
            "  restart:\n    backoff_initial: 10s\n    backoff_max: 40s\n",
            "  restart:\n    policy: never\n",
        )
        config = load(tmp_path, text)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        adapter.end("run0001", "failed", ended_at=t0 + 65)
        clock.now = t0 + 70
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at is None
        assert ms.schedule is not None and ms.schedule.work is None
        assert len(adapter.launches) == 1
        clock.now = t0 + 120
        sup.reconcile(config)
        assert len(adapter.launches) == 2

    def test_new_occurrence_coalesces_with_a_retry_without_bypassing_backoff(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = SCHEDULED.replace("backoff_initial: 10s", "backoff_initial: 90s").replace(
            "backoff_max: 40s", "backoff_max: 900s"
        )
        config = load(tmp_path, text)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        adapter.end("run0001", "failed", ended_at=t0 + 65)
        clock.now = t0 + 66
        sup.reconcile(config)
        clock.now = t0 + 125
        report = sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert report.monitors["mon"].status == "backoff"
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.due_at == t0 + 120 and not ms.schedule.work.retry
        assert len(adapter.launches) == 1
        clock.now = t0 + 155
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        assert adapter.occurrences[1] is not None and adapter.occurrences[1].due_at == t0 + 120

    @pytest.mark.parametrize("overlap", ["skip", "queue"])
    def test_three_blocked_occurrences_degrade_the_monitor(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        overlap: str,
    ) -> None:
        config = _scheduled(tmp_path, f"overlap: {overlap}")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        statuses = []
        for minute in (2, 3, 4):
            clock.now = t0 + 60 * minute + 1
            # Several checks within one occurrence count once.
            sup.reconcile(config)
            statuses.append(sup.reconcile(config).monitors["mon"].status)
        assert statuses == ["running", "running", "degraded"]
        ms = store.load().monitors["mon"]
        assert ms.schedule is not None and ms.schedule.blocked_streak == 3
        report = sup.reconcile(config)
        assert report.monitors["mon"].health == "degraded"
        assert any("3 consecutive occurrences" in p for p in report.monitors["mon"].problems)
        if overlap == "skip":
            assert ms.schedule.work is None
            assert ms.schedule.skipped == 3
            assert ms.schedule.last_skip is not None
            assert ms.schedule.last_skip.reason == "overlap"
        else:
            assert ms.schedule.work is not None and ms.schedule.work.due_at == t0 + 240
            assert ms.schedule.skipped == 0
        assert len(adapter.launches) == 1

        adapter.end("run0001", "success", ended_at=clock.now)
        clock.advance(1)
        report = sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.schedule is not None and ms.schedule.blocked_streak == 0
        assert report.monitors["mon"].health == "healthy"
        if overlap == "queue":
            assert len(adapter.launches) == 2
            assert adapter.occurrences[1] is not None
            assert adapter.occurrences[1].due_at == t0 + 240
        else:
            assert len(adapter.launches) == 1
            assert report.monitors["mon"].status == "idle"

    def test_blocked_occurrences_are_counted_not_ticks_across_a_late_check(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        clock.now = t0 + 60 * 4 + 1  # three occurrences came due since the last look
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "degraded"

    def test_missed_occurrences_after_a_restart_run_once(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = load(tmp_path, SCHEDULED.replace("60s", "5m"))
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 3600 + 90
        sup.reconcile(config, resumed={"mon"})
        assert len(adapter.launches) == 1
        occurrence = adapter.occurrences[0]
        assert occurrence is not None and occurrence.missed and occurrence.due_at == t0 + 3600
        assert store.load().monitors["mon"].pending is None

    def test_missed_occurrences_can_be_skipped(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = load(tmp_path, SCHEDULED.replace("60s", "5m") + "    missed: skip\n")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 3690
        report = sup.reconcile(config, resumed={"mon"})
        assert adapter.launches == []
        st = store.load().monitors["mon"].schedule
        assert st is not None and st.last_skip is not None and st.last_skip.reason == "missed"
        assert st.next_due == t0 + 3900
        assert report.monitors["mon"].status == "idle"

    def test_ordinary_lateness_is_not_missed(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, "missed: skip")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 300  # a busy supervisor, never suspended
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        assert adapter.occurrences[0] is not None and not adapter.occurrences[0].missed
        # A restart just after an occurrence is within the grace period.
        adapter.end("run0001", "success", ended_at=clock.now)
        clock.now = t0 + 365
        sup.reconcile(config, resumed={"mon"})
        assert len(adapter.launches) == 2
        assert adapter.occurrences[1] is not None and not adapter.occurrences[1].missed

    def test_a_clock_moving_backwards_replays_nothing(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        adapter.end("run0001", "success", ended_at=clock.now)
        clock.now = t0 + 10
        sup.reconcile(config)
        clock.now = t0 + 61
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        clock.now = t0 + 120
        sup.reconcile(config)
        assert len(adapter.launches) == 2

    def test_a_schedule_only_edit_reanchors_but_keeps_work_and_backoff(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, restart="backoff_initial: 30s")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        adapter.end("run0001", "failed", ended_at=t0 + 61)
        clock.now = t0 + 62
        sup.reconcile(config)
        before = store.load().monitors["mon"]
        edited = load(tmp_path, (SCHEDULED.replace("60s", "90s")).replace("10s", "30s"))
        assert edited.monitors["mon"].spec.spec_hash == config.monitors["mon"].spec.spec_hash
        clock.now = t0 + 63
        sup.reconcile(edited)
        after = store.load().monitors["mon"]
        assert after.schedule is not None and before.schedule is not None
        assert after.schedule.anchor == t0 + 63
        assert after.schedule.work == before.schedule.work
        assert after.retry_at == before.retry_at and after.failures == 1
        clock.now = t0 + 91
        sup.reconcile(edited)
        assert len(adapter.launches) == 2

    def test_input_edits_do_not_reanchor_the_cadence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        edited = load(tmp_path, SCHEDULED + "    inputs:\n      repo: x/y\n")
        clock.now = t0 + 30
        sup.reconcile(edited)
        st = store.load().monitors["mon"].schedule
        assert st is not None and st.anchor == t0 and st.next_due == t0 + 60

    def test_launch_spec_edit_clears_previous_backoff(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        adapter.end("run0001", "failed", ended_at=t0 + 61)
        clock.now = t0 + 62
        sup.reconcile(config)
        assert store.load().monitors["mon"].retry_at == t0 + 71
        edited = load(tmp_path, SCHEDULED + "    inputs:\n      repo: x/y\n")
        clock.now = t0 + 63
        sup.reconcile(edited)
        ms = store.load().monitors["mon"]
        assert ms.spec == edited.monitors["mon"].spec.spec_hash
        assert ms.failures == 0 and ms.retry_at is None
        assert len(adapter.launches) == 2
        assert adapter.occurrences[-1] is not None
        assert adapter.occurrences[-1].due_at == t0 + 60

    def test_close_large_intervals_reanchor_after_an_edit(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = load(tmp_path, SCHEDULED.replace("schedule: 60s", "schedule: 1000000s"))
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        clock.advance(30)
        edited = load(tmp_path, SCHEDULED.replace("schedule: 60s", "schedule: 1000001s"))
        assert config.monitors["mon"].spec.spec_hash == edited.monitors["mon"].spec.spec_hash
        sup.reconcile(edited)
        st = store.load().monitors["mon"].schedule
        assert st is not None
        assert st.anchor == clock.now and st.cursor == clock.now
        assert st.next_due == clock.now + 1000001


class TestScheduledLaunchJournal:
    def test_work_and_launch_intent_are_journaled_together(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        seen: list = []

        def snooping_launch(monitor, run_id, port, occurrence=None):  # noqa: ANN001, ANN202
            seen.append(store.load().monitors["mon"])
            return LaunchOutcome(kind="unconfirmed", error="lost contact")

        adapter.launch = snooping_launch  # type: ignore[method-assign]
        sup.reconcile(config)
        journaled = seen[0]
        assert journaled.pending is not None and journaled.pending.due_at == t0 + 60
        assert journaled.schedule is not None and journaled.schedule.work is None
        assert journaled.schedule.active is not None

        # An unconfirmed launch blocks replacement, even when the next occurrence is due.
        clock.now = t0 + 121
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "pending"
        assert len(seen) == 1

    def test_positive_absence_requeues_the_occurrence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        adapter.launch_outcomes.append(LaunchOutcome(kind="unconfirmed", error="?"))
        sup.reconcile(config)
        pending = store.load().monitors["mon"].pending
        assert pending is not None
        adapter.pending_checks[pending.run_id] = PendingCheck(PendingEvidence.ABSENT, "gone")
        clock.now = t0 + 62
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.pending is None and ms.failures == 1
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.due_at == t0 + 60 and ms.schedule.work.retry
        clock.now = t0 + 72
        sup.reconcile(config)
        assert adapter.occurrences[-1] is not None and adapter.occurrences[-1].due_at == t0 + 60

    def test_a_launch_failure_keeps_the_occurrence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="registry down"))
        report = sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert report.monitors["mon"].status == "backoff"
        assert ms.last_exit == "launch-failed" and ms.last_error == "registry down"
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.due_at == t0 + 60

    def test_a_quick_terminal_failure_reports_the_real_error(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        clock.advance(60)
        adapter.launch_outcomes.append(
            LaunchOutcome(
                kind="failed",
                error="process exited with code 1",
                terminal=TerminalInfo(
                    status="failed",
                    ended_at=clock.now,
                    error="HumanGatePolicyError: Human gate 'approve' needs a human decision",
                ),
            )
        )
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "failed"
        assert ms.last_error is not None and "HumanGatePolicyError" in ms.last_error
        assert ms.failures == 1

    def test_crash_after_launch_adopts_the_run(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        adapter.launch_outcomes.append(LaunchOutcome(kind="unconfirmed", error="crash"))
        sup.reconcile(config)
        pending = store.load().monitors["mon"].pending
        assert pending is not None
        adapter.add_run(pending.run_id, "mon", config.monitors["mon"].spec.spec_hash)
        restarted = _supervisor(adapter, store, clock)
        clock.now = t0 + 70
        report = restarted.reconcile(config, resumed={"mon"})
        ms = store.load().monitors["mon"]
        assert report.monitors["mon"].status == "running"
        assert ms.pending is None
        assert ms.schedule is not None and ms.schedule.active is not None
        assert ms.schedule.active.due_at == t0 + 60
        assert len(adapter.launches) == 1

    def test_unreadable_fast_completion_waits_for_evidence_without_retrying(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        from conductor.service.adapter import CliServiceAdapter

        config = _scheduled(tmp_path)
        cli_adapter = CliServiceAdapter(interpreter="py")
        monkeypatch.setattr(cli_adapter, "terminal", adapter.terminal)
        monkeypatch.setattr(adapter, "launch", cli_adapter.launch)
        monkeypatch.setattr(adapter, "check_pending", cli_adapter.check_pending)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        adapter.terminal_errors.add("run0001")
        with patch(
            "conductor.cli.bg_runner.launch_background",
            side_effect=RuntimeError("readiness failed"),
        ) as launch:
            sup.reconcile(config)
            ms = store.load().monitors["mon"]
            assert ms.pending is not None and ms.pending.run_id == "run0001"
            assert ms.failures == 0 and ms.last_counted_run_id is None
            clock.advance(20)
            report = sup.reconcile(config)
            assert report.monitors["mon"].status == "pending"
            assert store.load().monitors["mon"].pending is not None
            adapter.terminal_errors.clear()
            adapter.terminals["run0001"] = TerminalInfo("success", t0 + 61)
            sup.reconcile(config)
            sup.reconcile(config)
            launch.assert_called_once()
        ms = store.load().monitors["mon"]
        assert ms.pending is None and ms.last_counted_run_id == "run0001"
        assert ms.last_exit == "success" and ms.failures == 0 and ms.last_error is None
        assert ms.schedule is not None and ms.schedule.last_success_at == t0 + 61
        assert ms.schedule.work is None

    def test_fast_terminal_success_clears_a_launcher_readiness_error(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        clock.advance(60)
        adapter.launch_outcomes.append(
            LaunchOutcome(
                kind="failed",
                error="dashboard readiness failed",
                terminal=TerminalInfo("success", clock.now),
            )
        )
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "success" and ms.last_error is None
        assert ms.failures == 0 and ms.retry_at is None
        assert ms.schedule is not None and ms.schedule.work is None
        assert ms.schedule.last_success_at == clock.now


class TestPassTimeout:
    def _running(self, tmp_path, adapter, store, clock, extra="pass_timeout: 30s"):  # noqa: ANN001, ANN202
        config = _scheduled(tmp_path, extra)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.advance(60)
        sup.reconcile(config)
        return config, sup, t0

    def test_a_timed_out_pass_is_stopped_and_counted_once(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        st = store.load().monitors["mon"].schedule
        assert st is not None and st.active is not None and st.active.deadline == t0 + 90
        clock.now = t0 + 91
        sup.reconcile(config)
        assert adapter.timeout_stops == ["run0001"]
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "timeout" and ms.failures == 1
        assert ms.last_error is not None and "pass_timeout" in ms.last_error
        assert ms.schedule is not None and ms.schedule.active is None
        assert ms.schedule.work is not None and ms.schedule.work.retry
        clock.now = t0 + 95
        sup.reconcile(config)
        assert store.load().monitors["mon"].failures == 1

    def test_a_pass_at_a_gate_is_stopped_on_timeout(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        run = adapter.runs["run0001"]
        adapter.runs["run0001"] = type(run)(run.record, run.ownership, run.identity, True)
        clock.now = t0 + 91
        sup.reconcile(config)
        assert adapter.timeout_stops == ["run0001"]
        assert adapter.stops == []

    @pytest.mark.parametrize("identity", [ProcessIdentity.CONFIRMED, ProcessIdentity.ALIVE])
    def test_a_spec_edit_does_not_remove_an_active_gate_pass_deadline(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        identity: ProcessIdentity,
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        run = adapter.runs["run0001"]
        adapter.runs["run0001"] = LiveRun(run.record, run.ownership, identity, at_gate=True)
        edited = load(tmp_path, SCHEDULED + "    inputs:\n      repo: x/y\n")
        clock.now = t0 + 70
        sup.reconcile(edited)
        st = store.load().monitors["mon"].schedule
        assert st is not None and st.active is not None and st.active.deadline == t0 + 90
        clock.now = t0 + 91
        report = sup.reconcile(edited)
        ms = store.load().monitors["mon"]
        assert adapter.stops == []
        if identity is ProcessIdentity.CONFIRMED:
            assert adapter.timeout_stops == ["run0001"]
            assert ms.last_exit == "timeout" and ms.last_counted_run_id == "run0001"
            assert len(adapter.launches) == 2
        else:
            assert adapter.timeout_stops == [] and len(adapter.launches) == 1
            assert report.monitors["mon"].status == "stop-unconfirmed"
            assert ms.schedule is not None and ms.schedule.active is not None
            assert ms.schedule.active.timeout_requested_at == t0 + 91

    def test_a_finished_pass_is_not_stopped(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        adapter.terminals["run0001"] = TerminalInfo(status="success", ended_at=t0 + 89)
        clock.now = t0 + 91
        sup.reconcile(config)
        assert adapter.timeout_stops == []
        adapter.runs.pop("run0001")
        clock.now = t0 + 92
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "success" and ms.failures == 0

    def test_a_matching_run_cannot_replace_the_unconfirmed_timeout_journal(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        run = adapter.runs["run0001"]
        adapter.runs["run0001"] = LiveRun(
            run.record, run.ownership, ProcessIdentity.ALIVE, at_gate=True
        )
        edited = load(tmp_path, SCHEDULED + "    inputs:\n      repo: x/y\n")
        adapter.add_run(
            "matching", "mon", edited.monitors["mon"].spec.spec_hash, started_at=t0 + 80
        )
        clock.now = t0 + 91
        sup.reconcile(edited)
        ms = store.load().monitors["mon"]
        assert ms.last_run_id == "run0001"
        assert ms.schedule is not None and ms.schedule.active is not None
        assert ms.schedule.active.run_id == "run0001"
        assert ms.schedule.active.timeout_requested_at == t0 + 91
        assert adapter.timeout_stops == [] and adapter.stops == []

    def test_an_unconfirmed_timeout_stop_blocks_and_is_reported(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        adapter.timeout_stop_refusals["run0001"] = "still alive after SIGKILL"
        clock.now = t0 + 91
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "stop-unconfirmed"
        assert report.monitors["mon"].health == "degraded"
        clock.now = t0 + 121
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        # The process finally disappears: the timeout is counted exactly once.
        adapter.runs.pop("run0001")
        clock.now = t0 + 125
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "timeout" and ms.failures == 1

    def test_an_unidentified_pass_is_not_stopped(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)
        run = adapter.runs["run0001"]
        adapter.runs["run0001"] = type(run)(run.record, run.ownership, ProcessIdentity.ALIVE)
        clock.now = t0 + 91
        report = sup.reconcile(config)
        assert adapter.timeout_stops == []
        assert report.monitors["mon"].status == "stop-unconfirmed"

    @pytest.mark.parametrize("terminal_status", ["failed", None])
    def test_a_crash_during_the_timeout_stop_still_counts_a_timeout(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
        terminal_status: str | None,
    ) -> None:
        class SimulatedCrash(BaseException):
            pass

        config, sup, t0 = self._running(tmp_path, adapter, store, clock)

        def crash_during_stop(run: LiveRun) -> StopResult:
            persisted = store.load().monitors["mon"]
            assert persisted.schedule is not None and persisted.schedule.active is not None
            assert persisted.schedule.active.timeout_requested_at == t0 + 91
            assert persisted.last_counted_run_id != run.run_id
            adapter.timeout_stops.append(run.run_id)
            adapter.end(
                run.run_id, terminal_status, ended_at=t0 + 92, error="InterruptError: stopped"
            )
            raise SimulatedCrash

        monkeypatch.setattr(adapter, "stop_timed_out", crash_during_stop)
        clock.now = t0 + 91
        with pytest.raises(SimulatedCrash):
            sup.reconcile(config)
        persisted = store.load().monitors["mon"]
        assert persisted.failures == 0
        assert persisted.schedule is not None and persisted.schedule.active is not None
        clock.now = t0 + 93
        restarted = _supervisor(adapter, store, clock)
        restarted.reconcile(config, resumed={"mon"})
        restarted.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "timeout" and ms.failures == 1
        assert ms.last_counted_run_id == "run0001"
        assert ms.schedule is not None and ms.schedule.active is None
        assert ms.schedule.work is not None and ms.schedule.work.retry
        assert ms.retry_at == t0 + (102 if terminal_status else 103)
        assert adapter.timeout_stops == ["run0001"]
        assert len(adapter.launches) == 1

    def test_a_failed_timeout_journal_write_prevents_the_stop(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config, sup, t0 = self._running(tmp_path, adapter, store, clock)

        def refuse_save(state) -> None:  # noqa: ANN001
            raise ServiceStateError("disk full")

        clock.now = t0 + 91
        with monkeypatch.context() as patcher:
            patcher.setattr(store, "save", refuse_save)
            report = sup.reconcile(config)
        assert report.error is not None and "Could not journal" in report.error
        assert adapter.timeout_stops == [] and adapter.stops == []
        assert len(adapter.launches) == 1
        ms = store.load().monitors["mon"]
        assert ms.schedule is not None and ms.schedule.active is not None
        assert ms.schedule.active.timeout_requested_at is None
        assert ms.last_counted_run_id is None and ms.failures == 0


class TestScheduledStateCompatibility:
    def test_long_lived_state_has_no_scheduled_fields(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        _supervisor(adapter, store, clock).reconcile(_config(tmp_path))
        raw = store.path.read_text(encoding="utf-8")
        assert "schedule" not in raw and "due_at" not in raw and "missed" not in raw

    def test_disabling_a_scheduled_monitor_forgets_its_cadence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        disabled = load(tmp_path, SCHEDULED + "    enabled: false\n")
        sup.reconcile(disabled)
        assert store.load().monitors["mon"].schedule is None


class TestLeavingASchedule:
    def test_removing_the_schedule_drops_queued_work(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = SCHEDULED.replace(
            "  restart:\n    backoff_initial: 10s\n    backoff_max: 40s\n",
            "  restart:\n    policy: on-failure\n",
        )
        config = load(tmp_path, text + "    overlap: queue\n")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        clock.now = t0 + 121
        sup.reconcile(config)
        queued = store.load().monitors["mon"].schedule
        assert queued is not None and queued.work is not None

        long_lived = load(tmp_path, text.replace("    schedule: 60s\n", ""))
        clock.now = t0 + 122
        sup.reconcile(long_lived)
        ms = store.load().monitors["mon"]
        assert adapter.stops == ["run0001"]
        assert ms.schedule is None
        assert adapter.occurrences[-1] is None
        new_run = ms.last_run_id
        assert new_run == "run0002"

        # The long-lived run follows long-lived rules: on-failure success completes it.
        adapter.end(new_run, "success", ended_at=clock.now)
        clock.now = t0 + 130
        report = sup.reconcile(long_lived)
        assert report.monitors["mon"].status == "completed"
        assert len(adapter.launches) == 2


class TestWithoutTheServiceExtra:
    def test_an_unavailable_scheduled_monitor_is_an_error_and_others_run(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys

        from conductor.service.supervisor import report_to_dict

        monkeypatch.setitem(sys.modules, "croniter", None)
        config = load(
            tmp_path,
            SCHEDULED + "  plain:\n    workflow: ./plain.yaml\n",
        )
        sup = _supervisor(adapter, store, clock)
        report = sup.reconcile(config)
        clock.advance(120)
        report = sup.reconcile(config)
        mon = report.monitors["mon"]
        assert mon.status == "error"
        assert any("'service' extra" in p and "Install it with" in p for p in mon.problems)
        assert report_to_dict(report)["monitors"]["mon"]["health"] == "unavailable"
        # The long-lived monitor is unaffected; the scheduled one launched nothing.
        assert [name for name, _, _ in adapter.launches] == ["plain"]
        assert report.monitors["plain"].status == "running"


# ---------------------------------------------------------------------------
# Per-monitor control: trigger, pause and resume
# ---------------------------------------------------------------------------


def _control(sup: Supervisor, config, action: str, name: str = "mon", **kwargs):  # noqa: ANN001, ANN202
    result, _report = sup.control(config, action, name, **kwargs)
    return result


def _schedule(store: StateStore):  # noqa: ANN202
    st = store.load().monitors["mon"].schedule
    assert st is not None
    return st


class TestTrigger:
    @pytest.mark.parametrize("owed", [False, True])
    def test_allocation_failure_refuses_without_admitting_manual_work(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        owed: bool,
    ) -> None:
        config = _scheduled(tmp_path, restart="backoff_initial: 30s")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        if owed:
            clock.now = t0 + 60
            sup.reconcile(config)
            adapter.end("run0001", "failed", ended_at=t0 + 61)
            clock.now = t0 + 62
            sup.reconcile(config)
        before = store.load().monitors["mon"]
        assert before.schedule is not None
        clock.advance(1)
        with patch.object(adapter, "allocate", side_effect=OSError("no free port")):
            result = _control(sup, config, "trigger")
        assert not result.ok and result.executed is False and "no free port" in result.message
        after = store.load().monitors["mon"]
        assert after.schedule is not None and after.schedule.work == before.schedule.work
        assert after.retry_at == before.retry_at and after.failures == before.failures
        assert after.pending is None
        sup.reconcile(config)
        assert len(adapter.launches) == int(owed)
        if owed:
            assert before.retry_at is not None
            clock.now = before.retry_at
            sup.reconcile(config)
            occurrence = adapter.occurrences[-1]
            assert occurrence is not None and occurrence.due_at == t0 + 60
        else:
            clock.now = t0 + 60
            sup.reconcile(config)
            occurrence = adapter.occurrences[-1]
            assert occurrence is not None and occurrence.due_at == t0 + 60
        assert len(adapter.launches) == int(owed) + 1

    def test_first_use_launches_now_and_starts_the_cadence_there(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        result = _control(sup, config, "trigger")
        assert result.ok and result.outcome == "launched" and result.run_id == "run0001"
        assert result.code is None
        occurrence = adapter.occurrences[0]
        assert occurrence is not None and occurrence.due_at == t0 and not occurrence.missed
        st = _schedule(store)
        assert st.anchor == t0 and st.next_due == t0 + 60
        assert st.work is None and st.active is not None and st.active.run_id == "run0001"
        assert store.load().monitors["mon"].pending is None

    def test_interval_cadence_is_unchanged(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 30
        assert _control(sup, config, "trigger").outcome == "launched"
        st = _schedule(store)
        assert (st.anchor, st.cursor, st.next_due) == (t0, t0, t0 + 60)
        adapter.end("run0001", "success", ended_at=t0 + 35)
        clock.now = t0 + 60
        sup.reconcile(config)
        assert [r for _, r, _ in adapter.launches] == ["run0001", "run0002"]
        assert adapter.occurrences[1] is not None and adapter.occurrences[1].due_at == t0 + 60

    def test_cron_cadence_is_unchanged(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = load(tmp_path, SCHEDULED.replace("schedule: 60s", "schedule: '*/5 * * * *'"))
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        before = _schedule(store)
        clock.advance(10)
        assert _control(sup, config, "trigger").outcome == "launched"
        after = _schedule(store)
        assert (after.key, after.anchor, after.cursor, after.next_due) == (
            before.key,
            before.anchor,
            before.cursor,
            before.next_due,
        )

    def test_a_just_finished_pass_does_not_block_the_trigger(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        adapter.end("run0001", "success", ended_at=t0 + 65)
        clock.now = t0 + 66
        result = _control(sup, config, "trigger")
        assert result.outcome == "launched" and result.run_id == "run0002"
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "success" and ms.last_counted_run_id == "run0001"

    def test_skip_overlap_refuses_while_a_pass_runs(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        clock.now = t0 + 70
        result = _control(sup, config, "trigger")
        assert not result.ok and result.code == "already_running"
        assert result.run_id == "run0001" and result.executed is False
        assert _schedule(store).work is None
        assert len(adapter.launches) == 1

    def test_queue_overlap_coalesces_repeated_triggers_into_one_follow_up(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, "overlap: queue")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        clock.now = t0 + 70
        first = _control(sup, config, "trigger")
        assert first.ok and first.outcome == "queued" and first.run_id == "run0001"
        clock.now = t0 + 75
        second = _control(sup, config, "trigger")
        assert second.ok and second.outcome == "queued" and "already" in second.message
        work = _schedule(store).work
        assert work is not None and work.manual and work.due_at == t0 + 70 and not work.missed
        # A routine tick while the pass runs cannot overwrite the manual work.
        clock.now = t0 + 121
        sup.reconcile(config)
        st = _schedule(store)
        assert st.work is not None and st.work.manual and st.work.due_at == t0 + 70
        assert st.cursor == t0 + 120
        adapter.end("run0001", "success", ended_at=t0 + 125)
        clock.now = t0 + 126
        sup.reconcile(config)
        assert [r for _, r, _ in adapter.launches] == ["run0001", "run0002"]
        assert adapter.occurrences[1] is not None and adapter.occurrences[1].due_at == t0 + 70
        assert _schedule(store).work is None
        clock.now = t0 + 127
        sup.reconcile(config)
        assert len(adapter.launches) == 2

    def test_trigger_coinciding_with_a_tick_launches_once(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        assert _control(sup, config, "trigger").outcome == "launched"
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        st = _schedule(store)
        assert st.cursor == t0 + 60 and st.next_due == t0 + 120 and st.work is None

    def test_bypasses_backoff_once_and_a_manual_failure_retries_normally(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, restart="backoff_initial: 30s")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        adapter.end("run0001", "failed", ended_at=t0 + 61, error="boom")
        clock.now = t0 + 62
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at == t0 + 91
        clock.now = t0 + 63
        result = _control(sup, config, "trigger")
        assert result.outcome == "launched" and result.run_id == "run0002"
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.last_error == "boom"
        adapter.end("run0002", "failed", ended_at=t0 + 64)
        clock.now = t0 + 65
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 2 and ms.retry_at == t0 + 104
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.retry and not ms.schedule.work.manual
        clock.now = t0 + 100
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        clock.now = t0 + 104
        sup.reconcile(config)
        assert len(adapter.launches) == 3

    def test_queued_trigger_bypasses_backoff_from_the_pass_it_waited_for(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, "overlap: queue", restart="backoff_initial: 30s")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        clock.now = t0 + 65
        assert _control(sup, config, "trigger").outcome == "queued"
        adapter.end("run0001", "failed", ended_at=t0 + 66)
        clock.now = t0 + 67
        sup.reconcile(config)
        assert [r for _, r, _ in adapter.launches] == ["run0001", "run0002"]
        assert adapter.occurrences[1] is not None and adapter.occurrences[1].due_at == t0 + 65
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at is None

    def test_launch_failure_is_reported_with_its_queued_retry(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="failed", error="no such workflow"))
        result = _control(sup, config, "trigger")
        assert not result.ok and result.code == "launch_failed" and result.outcome == "failed"
        assert result.run_id == "run0001" and "no such workflow" in result.message
        assert "retry is queued" in result.message
        work = _schedule(store).work
        assert work is not None and work.retry and not work.manual

    def test_a_launch_that_succeeded_during_launch_is_reported_launched(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.launch_outcomes.append(
            LaunchOutcome(
                kind="failed",
                error="readiness",
                terminal=TerminalInfo(status="success", ended_at=clock.now),
            )
        )
        result = _control(sup, config, "trigger")
        assert result.ok and result.outcome == "launched"

    def test_unconfirmed_launch_is_reported_as_unknown(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="unconfirmed", error="helper died"))
        result = _control(sup, config, "trigger")
        assert not result.ok and result.code == "launch_unconfirmed"
        assert result.outcome == "unknown" and result.executed is None
        assert result.run_id == "run0001"
        assert store.load().monitors["mon"].pending is not None

    def test_failed_intent_journal_refuses_without_launching(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)

        def _fail(state):  # type: ignore[no-untyped-def]
            raise ServiceStateError("disk full")

        monkeypatch.setattr(store, "save", _fail)
        result = _control(sup, config, "trigger")
        assert not result.ok and result.code == "state_error" and result.executed is False
        assert adapter.launches == []

    def test_failed_outcome_journal_still_reports_the_launch(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        real_save = store.save
        calls = {"n": 0}

        def _second_fails(state):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            if calls["n"] >= 2:
                raise ServiceStateError("disk full")
            real_save(state)

        monkeypatch.setattr(store, "save", _second_fails)
        result = _control(sup, config, "trigger")
        assert result.ok and result.outcome == "launched" and "disk full" in result.message
        monkeypatch.undo()
        # The journaled intent keeps the launch from being repeated.
        assert store.load().monitors["mon"].pending is not None
        sup.reconcile(config)
        assert len(adapter.launches) == 1

    def test_unknown_ownership_refuses_without_losing_scheduled_work(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        adapter.add_run("stranger", None, None, ownership=None)
        clock.now = t0 + 60
        sup.reconcile(config)
        result = _control(sup, config, "trigger")
        assert not result.ok and result.code == "blocked"
        assert "ownership" in result.message
        work = _schedule(store).work
        assert work is not None and not work.manual and work.due_at == t0 + 60
        assert adapter.launches == []

    def test_unresolved_pending_launch_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.launch_outcomes.append(LaunchOutcome(kind="unconfirmed", error="?"))
        _control(sup, config, "trigger")
        clock.advance(5)
        result = _control(sup, config, "trigger")
        assert result.code == "blocked" and result.run_id == "run0001"
        assert len(adapter.launches) == 1

    def test_incomplete_discovery_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.discover_error = "corrupt record"
        result = _control(sup, config, "trigger")
        assert result.code == "discovery_incomplete" and result.executed is False
        assert adapter.launches == []

    def test_unreadable_terminal_evidence_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        _control(sup, config, "trigger")
        adapter.end("run0001", "success")
        adapter.terminal_errors.add("run0001")
        result = _control(sup, config, "trigger")
        assert result.code == "blocked" and "corrupt" in result.message
        assert len(adapter.launches) == 1

    def test_unconfirmed_timeout_stop_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, "overlap: queue\npass_timeout: 30s")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        adapter.timeout_stop_refusals["run0001"] = "still alive"
        clock.now = t0 + 95
        result = _control(sup, config, "trigger")
        assert result.code == "blocked" and "still alive" in result.message
        assert _schedule(store).work is None
        assert len(adapter.launches) == 1

    @pytest.mark.parametrize("problem", ["stop_refused", "identity_unknown", "terminal_unreadable"])
    def test_newly_adopted_timeout_blocker_refuses_without_replacing_owed_work(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        problem: str,
    ) -> None:
        config = _scheduled(tmp_path, "overlap: queue\npass_timeout: 30s")
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        state = store.load()
        st = state.monitors["mon"].schedule
        assert st is not None
        work = WorkItem(due_at=clock.now - 10, queued_at=clock.now, retry=True)
        st.work = work
        store.save(state)
        adapter.add_run(
            "adopted",
            "mon",
            config.monitors["mon"].spec.spec_hash,
            started_at=clock.now - 60,
            identity=(
                ProcessIdentity.UNKNOWN
                if problem == "identity_unknown"
                else ProcessIdentity.CONFIRMED
            ),
        )
        if problem == "stop_refused":
            adapter.timeout_stop_refusals["adopted"] = "still alive"
        elif problem == "terminal_unreadable":
            adapter.terminal_errors.add("adopted")
        result = _control(sup, config, "trigger")
        assert not result.ok and result.code == "blocked" and result.executed is False
        assert _schedule(store).work == work
        assert adapter.launches == []

    def test_newly_adopted_timed_out_pass_with_terminal_record_allows_queued_trigger(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path, "overlap: queue\npass_timeout: 30s")
        sup = _supervisor(adapter, store, clock)
        adapter.add_run(
            "finishing",
            "mon",
            config.monitors["mon"].spec.spec_hash,
            started_at=clock.now - 60,
        )
        adapter.terminals["finishing"] = TerminalInfo(status="success", ended_at=clock.now)
        result = _control(sup, config, "trigger")
        assert result.ok and result.outcome == "queued" and result.run_id == "finishing"
        st = _schedule(store)
        assert st.work is not None and st.work.manual
        assert st.active is not None and st.active.stop_problem is None
        assert adapter.timeout_stops == [] and adapter.launches == []

    def test_obsolete_run_that_cannot_be_stopped_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        adapter.add_run("gated", "mon", "obsolete-spec", at_gate=True)
        result = _control(sup, config, "trigger")
        assert result.code == "blocked" and "human gate" in result.message
        assert adapter.launches == [] and adapter.stops == []

    @pytest.mark.parametrize(
        ("text", "name", "code"),
        [
            (SCHEDULED, "nope", "unknown_monitor"),
            (
                SCHEDULED.replace("schedule: 60s", "schedule: 60s\n    enabled: false"),
                "mon",
                "disabled",
            ),
            (CONFIG, "mon", "not_scheduled"),
        ],
    )
    def test_ineligible_monitors_are_refused_without_reconciling(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        text: str,
        name: str,
        code: str,
    ) -> None:
        config = load(tmp_path, text)
        result, report = _supervisor(adapter, store, clock).control(config, "trigger", name)
        assert result.code == code and result.executed is False
        assert report is None
        assert adapter.discover_calls == 0 and adapter.launches == []

    def test_invalid_reload_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        result = _control(
            _supervisor(adapter, store, clock), config, "trigger", config_error="bad yaml"
        )
        assert result.code == "config_invalid" and "bad yaml" in result.message
        assert adapter.launches == []

    def test_unavailable_schedule_refuses(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import sys

        monkeypatch.setitem(sys.modules, "croniter", None)
        config = _scheduled(tmp_path)
        result = _control(_supervisor(adapter, store, clock), config, "trigger")
        assert result.code == "unavailable" and "'service' extra" in result.message

    @pytest.mark.parametrize("state_directory", ["state", "discovery-state"])
    def test_unreadable_state_refuses(
        self, tmp_path: Path, adapter: FakeAdapter, clock: FakeClock, state_directory: str
    ) -> None:
        from conductor.service.supervisor import report_to_dict

        store = StateStore(tmp_path / state_directory / "state.json")
        store.path.parent.mkdir(parents=True)
        store.path.write_text("{not json", encoding="utf-8")
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        for action in ("trigger", "pause", "resume"):
            assert _control(sup, config, action).code == "state_error"
        assert adapter.launches == []
        report = sup.reconcile(config)
        assert report.failure_kind == "state"
        assert report_to_dict(report) == {
            "started_at": clock.now,
            "error": report.error,
            "unknown_runs": [],
            "interrupted": False,
            "monitors": {},
        }


class TestPauseResume:
    @pytest.mark.parametrize(
        ("busy", "overlap", "failed_discovery"),
        [
            (None, "skip", False),
            (None, "skip", True),
            ("active", "skip", True),
            ("active", "queue", False),
            ("pending", "skip", False),
            ("pending", "queue", True),
        ],
    )
    def test_resume_accounts_for_unprocessed_pre_pause_ticks_without_discovery(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        busy: str | None,
        overlap: str,
        failed_discovery: bool,
    ) -> None:
        config = _scheduled(tmp_path, f"overlap: {overlap}")
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        if busy is not None:
            clock.now = t0 + 1
            if busy == "pending":
                adapter.launch_outcomes.append(LaunchOutcome(kind="unconfirmed"))
            _control(sup, config, "trigger")
        clock.now = t0 + 61
        _control(sup, config, "pause")
        calls = adapter.discover_calls
        if failed_discovery:
            adapter.discover_error = "unreadable inventory"
            assert sup.reconcile(config).error is not None
            calls += 1
        resume_at = t0 + (182 if failed_discovery else 62)
        clock.now = resume_at
        assert _control(sup, config, "resume").ok
        assert adapter.discover_calls == calls
        st = _schedule(store)
        assert st.cursor == resume_at and st.anchor == t0
        assert st.next_due == t0 + (240 if failed_discovery else 120)
        assert st.blocked_streak == int(busy is not None)
        if busy is not None and overlap == "skip":
            assert st.work is None and st.skipped == 1
            assert st.last_skip is not None and st.last_skip.due_at == t0 + 60
        else:
            assert st.work is not None and st.work.due_at == t0 + 60 and not st.work.missed
            assert st.skipped == 0
        adapter.discover_error = None
        if busy is None:
            sup.reconcile(config, resumed={"mon"})
            assert len(adapter.launches) == 1
            occurrence = adapter.occurrences[0]
            assert occurrence is not None and occurrence.due_at == t0 + 60

    def test_resume_keeps_existing_work_and_backoff_when_pre_pause_tick_is_unprocessed(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._launched(
            tmp_path, adapter, store, clock, restart="backoff_initial: 30s"
        )
        adapter.end("run0001", "failed", ended_at=t0 + 110)
        clock.now = t0 + 111
        sup.reconcile(config)
        before = store.load().monitors["mon"]
        clock.now = t0 + 121
        _control(sup, config, "pause")
        clock.now = t0 + 122
        _control(sup, config, "resume")
        after = store.load().monitors["mon"]
        assert after.schedule is not None and before.schedule is not None
        assert after.schedule.work == before.schedule.work
        assert after.retry_at == before.retry_at == t0 + 140
        assert after.failures == before.failures == 1
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        clock.now = t0 + 140
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        occurrence = adapter.occurrences[-1]
        assert occurrence is not None and occurrence.due_at == t0 + 60

    @pytest.mark.parametrize("lookup", ["latest_in", "next_after"])
    def test_resume_schedule_errors_preserve_unaccounted_ticks(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        lookup: str,
    ) -> None:
        from conductor.service.schedule import ScheduleError

        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 61
        _control(sup, config, "pause")
        before = store.load()
        clock.now = t0 + 62
        sc = config.monitors["mon"].scheduled
        assert sc is not None
        with patch.object(type(sc.schedule), lookup, side_effect=ScheduleError("cannot evaluate")):
            result = _control(sup, config, "resume")
        if lookup == "latest_in":
            assert not result.ok and result.code == "blocked"
            assert "remains paused" in result.message and "cannot evaluate" in result.message
            assert store.load() == before
            assert _control(sup, config, "resume").ok
        else:
            assert result.ok
            assert _schedule(store).next_due is None
        st = _schedule(store)
        assert st.work is not None and st.work.due_at == t0 + 60
        assert st.cursor == t0 + 62
        sup.reconcile(config)
        assert len(adapter.launches) == 1

    def _launched(self, tmp_path, adapter, store, clock, extra="", restart=""):  # noqa: ANN001, ANN202
        config = _scheduled(tmp_path, extra, restart=restart)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        return config, sup, t0

    def test_pause_and_resume_are_idempotent(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        t0 = clock.now
        assert _control(sup, config, "resume").outcome == "not_paused"
        assert _control(sup, config, "pause").outcome == "paused"
        clock.advance(5)
        again = _control(sup, config, "pause")
        assert again.ok and again.outcome == "already_paused"
        assert store.load().monitors["mon"].paused_at == t0
        clock.advance(500)
        assert _control(sup, config, "resume").outcome == "resumed"
        cursor = _schedule(store).cursor
        assert cursor == t0 + 505
        clock.advance(500)
        repeat = _control(sup, config, "resume")
        assert repeat.ok and repeat.outcome == "not_paused"
        assert _schedule(store).cursor == cursor
        assert adapter.discover_calls == 1  # pause and resume never scan runs

    def test_pause_needs_no_run_discovery(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        adapter.discover_error = "corrupt"
        sup = _supervisor(adapter, store, clock)
        assert _control(sup, config, "pause").outcome == "paused"
        assert _control(sup, config, "pause", name="nope").code == "unknown_monitor"
        assert store.load().monitors["mon"].paused

    def test_paused_idle_monitor_discards_ticks_and_resumes_at_the_next_one(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 10
        _control(sup, config, "pause")
        for minute in (1, 2, 3, 4, 5):
            clock.now = t0 + 60 * minute + 1
            report = sup.reconcile(config)
            assert report.monitors["mon"].status == "paused"
            assert report.monitors["mon"].paused
        st = _schedule(store)
        assert st.work is None and st.skipped == 0 and st.blocked_streak == 0
        assert st.anchor == t0
        assert adapter.launches == []
        clock.now = t0 + 330
        assert _control(sup, config, "resume").outcome == "resumed"
        st = _schedule(store)
        assert st.cursor == t0 + 330 and st.next_due == t0 + 360 and st.anchor == t0
        sup.reconcile(config, resumed={"mon"})
        assert adapter.launches == []
        clock.now = t0 + 360
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        assert adapter.occurrences[0] is not None and adapter.occurrences[0].due_at == t0 + 360
        assert not adapter.occurrences[0].missed

    @pytest.mark.parametrize("overlap", ["skip", "queue"])
    def test_active_pass_keeps_running_and_paused_ticks_are_not_counted(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        overlap: str,
    ) -> None:
        config, sup, t0 = self._launched(tmp_path, adapter, store, clock, f"overlap: {overlap}")
        clock.now = t0 + 61
        _control(sup, config, "pause")
        for minute in (2, 3, 4, 5):
            clock.now = t0 + 60 * minute + 1
            report = sup.reconcile(config)
            assert report.monitors["mon"].status == "running"
            assert report.monitors["mon"].paused
        st = _schedule(store)
        assert st.work is None and st.skipped == 0 and st.blocked_streak == 0
        assert st.active is not None and st.active.run_id == "run0001"
        assert adapter.stops == [] and adapter.timeout_stops == []
        adapter.end("run0001", "success", ended_at=clock.now)
        clock.advance(1)
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "paused"
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "success" and ms.schedule is not None
        assert ms.schedule.active is None and ms.schedule.last_success_at is not None
        assert len(adapter.launches) == 1

    def test_pass_timeout_is_enforced_while_paused(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._launched(tmp_path, adapter, store, clock, "pass_timeout: 30s")
        _control(sup, config, "pause")
        clock.now = t0 + 91
        sup.reconcile(config)
        assert adapter.timeout_stops == ["run0001"]
        ms = store.load().monitors["mon"]
        assert ms.last_exit == "timeout" and ms.failures == 1
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.retry
        assert len(adapter.launches) == 1

    @pytest.mark.parametrize("missed", ["run_once", "skip"])
    def test_failure_during_pause_keeps_one_retry_and_its_deadline_across_restart(
        self,
        tmp_path: Path,
        adapter: FakeAdapter,
        store: StateStore,
        clock: FakeClock,
        missed: str,
    ) -> None:
        config, sup, t0 = self._launched(
            tmp_path, adapter, store, clock, f"missed: {missed}", restart="backoff_initial: 30s"
        )
        clock.now = t0 + 62
        _control(sup, config, "pause")
        adapter.end("run0001", "failed", ended_at=t0 + 63, error="boom")
        clock.now = t0 + 64
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at == t0 + 93
        assert ms.schedule is not None and ms.schedule.work is not None
        retry = ms.schedule.work
        assert retry.retry and retry.due_at == t0 + 60 and not retry.manual
        # Paused ticks, a supervisor restart and later checks add nothing.
        for at in (t0 + 121, t0 + 400, t0 + 3700):
            clock.now = at
            restarted = _supervisor(adapter, store, clock)
            restarted.reconcile(config, resumed={"mon"})
        ms = store.load().monitors["mon"]
        assert ms.paused and ms.retry_at == t0 + 93 and ms.failures == 1
        assert ms.schedule is not None and ms.schedule.work == retry
        assert ms.schedule.skipped == 0 and ms.schedule.blocked_streak == 0
        assert len(adapter.launches) == 1
        # The deadline elapsed while paused: resuming allows that one pass promptly.
        _control(restarted, config, "resume")
        restarted.reconcile(config, resumed={"mon"})
        assert len(adapter.launches) == 2
        occurrence = adapter.occurrences[1]
        assert occurrence is not None and occurrence.due_at == t0 + 60
        restarted.reconcile(config)
        assert len(adapter.launches) == 2

    def test_resume_before_backoff_expiry_does_not_launch_early(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._launched(
            tmp_path, adapter, store, clock, restart="backoff_initial: 30s"
        )
        _control(sup, config, "pause")
        adapter.end("run0001", "failed", ended_at=t0 + 61)
        clock.now = t0 + 62
        sup.reconcile(config)
        clock.now = t0 + 70
        result = _control(sup, config, "resume")
        assert "backoff" in result.message
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "backoff"
        assert len(adapter.launches) == 1
        ms = store.load().monitors["mon"]
        assert ms.retry_at == t0 + 91 and ms.schedule is not None and ms.schedule.work is not None
        clock.now = t0 + 91
        sup.reconcile(config)
        assert len(adapter.launches) == 2

    def test_existing_queued_pass_is_kept_rather_than_adding_a_retry(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._launched(
            tmp_path, adapter, store, clock, "overlap: queue", restart="backoff_initial: 30s"
        )
        clock.now = t0 + 121
        sup.reconcile(config)  # the next occurrence queues behind the running pass
        queued = _schedule(store).work
        assert queued is not None and queued.due_at == t0 + 120 and not queued.retry
        _control(sup, config, "pause")
        adapter.end("run0001", "failed", ended_at=t0 + 122)
        clock.now = t0 + 123
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.schedule is not None and ms.schedule.work == queued
        assert ms.retry_at == t0 + 152

    def test_never_policy_invents_no_retry_during_pause(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        text = SCHEDULED.replace(
            "  restart:\n    backoff_initial: 10s\n    backoff_max: 40s\n",
            "  restart:\n    policy: never\n",
        )
        config = load(tmp_path, text)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        clock.now = t0 + 60
        sup.reconcile(config)
        _control(sup, config, "pause")
        adapter.end("run0001", "failed", ended_at=t0 + 61)
        clock.now = t0 + 62
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at is None
        assert ms.schedule is not None and ms.schedule.work is None

    def test_resume_with_no_owed_work_waits_for_the_next_occurrence(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        _control(sup, config, "pause")
        clock.now = t0 + 3600 + 30
        result = _control(sup, config, "resume")
        assert "next occurrence" in result.message
        sup.reconcile(config, resumed={"mon"})
        assert adapter.launches == []
        assert _schedule(store).next_due == t0 + 3660

    def test_manual_trigger_held_by_a_pause_keeps_its_backoff_override(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._launched(
            tmp_path, adapter, store, clock, "overlap: queue", restart="backoff_initial: 30s"
        )
        clock.now = t0 + 61
        assert _control(sup, config, "trigger").outcome == "queued"
        _control(sup, config, "pause")
        assert _control(sup, config, "trigger").code == "paused"
        adapter.end("run0001", "failed", ended_at=t0 + 62)
        clock.now = t0 + 63
        sup.reconcile(config)
        ms = store.load().monitors["mon"]
        assert ms.retry_at == t0 + 92
        assert ms.schedule is not None and ms.schedule.work is not None
        assert ms.schedule.work.manual
        clock.now = t0 + 70
        result = _control(sup, config, "resume")
        assert "the triggered pass retains its one-time backoff bypass" in result.message
        assert "may run now" in result.message and "waits for" not in result.message
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        assert adapter.occurrences[1] is not None and adapter.occurrences[1].due_at == t0 + 61

    def test_a_clock_moving_backwards_keeps_the_cursor(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        sup = _supervisor(adapter, store, clock)
        t0 = clock.now
        sup.reconcile(config)
        _control(sup, config, "pause")
        clock.now = t0 + 200
        sup.reconcile(config)
        assert _schedule(store).cursor == t0 + 200
        clock.now = t0 + 50
        _control(sup, config, "resume")
        st = _schedule(store)
        assert st.cursor == t0 + 200 and st.next_due == t0 + 240
        sup.reconcile(config)
        assert adapter.launches == []

    def test_paused_continuous_monitor_counts_ends_and_resumes_its_policy(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        assert _control(sup, config, "pause").outcome == "paused"
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "running" and report.monitors["mon"].paused
        assert adapter.stops == []
        adapter.end("run0001", "failed")
        clock.advance(5)
        report = sup.reconcile(config)
        assert report.monitors["mon"].status == "paused"
        ms = store.load().monitors["mon"]
        assert ms.failures == 1 and ms.retry_at == clock.now + 10
        clock.advance(60)
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        # A paused monitor's spec edit still stops its obsolete run, and launches nothing.
        _control(sup, config, "resume")
        sup.reconcile(config)
        assert len(adapter.launches) == 2
        _control(sup, config, "pause")
        sup.reconcile(_config(tmp_path, CONFIG.replace("a/b", "c/d")))
        assert adapter.stops == ["run0002"]
        assert len(adapter.launches) == 2
        assert store.load().monitors["mon"].paused

    def test_resumed_continuous_monitor_waits_for_its_backoff(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _config(tmp_path)
        sup = _supervisor(adapter, store, clock)
        sup.reconcile(config)
        _control(sup, config, "pause")
        adapter.end("run0001", "failed")
        clock.advance(1)
        sup.reconcile(config)
        retry_at = store.load().monitors["mon"].retry_at
        assert retry_at is not None
        _control(sup, config, "resume")
        sup.reconcile(config)
        assert len(adapter.launches) == 1
        clock.now = retry_at
        sup.reconcile(config)
        assert len(adapter.launches) == 2

    def test_pause_survives_a_supervisor_restart(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config = _scheduled(tmp_path)
        t0 = clock.now
        _supervisor(adapter, store, clock).reconcile(config)
        _control(_supervisor(adapter, store, clock), config, "pause")
        clock.now = t0 + 3600
        report = _supervisor(adapter, store, clock).reconcile(config, resumed={"mon"})
        assert report.monitors["mon"].status == "paused"
        assert adapter.launches == []

    def test_disable_keeps_its_existing_semantics_and_the_pause(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, t0 = self._launched(tmp_path, adapter, store, clock, "overlap: queue")
        _control(sup, config, "pause")
        disabled = _scheduled(tmp_path, "overlap: queue\nenabled: false")
        sup.reconcile(disabled)
        assert adapter.stops == ["run0001"]
        assert store.load().monitors["mon"].paused
        assert _control(sup, disabled, "trigger").code == "disabled"
        sup.reconcile(config)
        assert len(adapter.launches) == 1

    def test_removal_forgets_the_pause_through_safe_state_removal(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        config, sup, _t0 = self._launched(tmp_path, adapter, store, clock)
        _control(sup, config, "pause")
        empty = load(tmp_path, "monitors: {}\n")
        assert _control(sup, empty, "resume").code == "unknown_monitor"
        sup.reconcile(empty)
        assert "mon" not in store.load().monitors

    def test_status_summary_shows_the_pause_and_held_work(
        self, tmp_path: Path, adapter: FakeAdapter, store: StateStore, clock: FakeClock
    ) -> None:
        from conductor.service.supervisor import report_to_dict

        config, sup, t0 = self._launched(tmp_path, adapter, store, clock)
        _control(sup, config, "pause")
        adapter.end("run0001", "failed", ended_at=t0 + 61)
        clock.now = t0 + 62
        report = sup.reconcile(config)
        summary = report.monitors["mon"].scheduled
        assert summary is not None
        assert summary["paused"] is True and summary["paused_at"]
        assert summary["next_due"] is None and summary["retry_at"]
        assert summary["queued"]["retry"] is True and summary["queued"]["manual"] is False
        assert report_to_dict(report)["monitors"]["mon"]["paused"] is True
        _control(sup, config, "resume")
        clock.advance(1)
        report = sup.reconcile(config)
        assert "paused" not in report_to_dict(report)["monitors"]["mon"]
