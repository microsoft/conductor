"""Reconciliation semantics of :class:`conductor.service.supervisor.Supervisor`.

Driven entirely through the in-memory :class:`FakeAdapter` and a fake clock:
no processes, no sleeping through backoff.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from conductor.service.state import MonitorState, PendingLaunch, ServiceStateError, StateStore
from conductor.service.supervisor import (
    LaunchOutcome,
    Ownership,
    PendingCheck,
    PendingEvidence,
    ProcessIdentity,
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
