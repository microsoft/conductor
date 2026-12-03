"""Tests for the JSONL event log subscriber."""

from __future__ import annotations

import json
import time
from typing import Any

import pytest

from conductor.engine.event_log import EventLogSubscriber
from conductor.events import WorkflowEvent
from conductor.run_id import is_valid_run_id


class TestEventLogSubscriber:
    """Tests for EventLogSubscriber."""

    def test_creates_file_in_temp_dir(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("test-workflow")
        assert sub.path.exists()
        assert sub.path.suffix == ".jsonl"
        assert "test-workflow" in sub.path.name
        sub.close()

    def test_writes_events_as_jsonl(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("test-workflow")

        event = WorkflowEvent(
            type="agent_started",
            timestamp=time.time(),
            data={"agent_name": "researcher", "iteration": 1},
        )
        sub.on_event(event)
        sub.close()

        lines = sub.path.read_text().strip().split("\n")
        assert len(lines) == 1
        parsed = json.loads(lines[0])
        assert parsed["type"] == "agent_started"
        assert parsed["data"]["agent_name"] == "researcher"

    def test_writes_multiple_events(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("multi")

        for i in range(5):
            sub.on_event(WorkflowEvent(type=f"event_{i}", timestamp=time.time(), data={"i": i}))
        sub.close()

        lines = sub.path.read_text().strip().split("\n")
        assert len(lines) == 5
        for i, line in enumerate(lines):
            assert json.loads(line)["type"] == f"event_{i}"

    def test_handles_non_serializable_data(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("serialization")

        from pathlib import Path

        event = WorkflowEvent(
            type="test",
            timestamp=time.time(),
            data={"path": Path("/some/path"), "raw": b"bytes-data"},
        )
        sub.on_event(event)
        sub.close()

        parsed = json.loads(sub.path.read_text().strip())
        assert parsed["data"]["path"] == str(Path("/some/path"))
        assert parsed["data"]["raw"] == "bytes-data"

    def test_safe_after_close(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("close-test")
        sub.close()

        # Should not raise
        sub.on_event(WorkflowEvent(type="late", timestamp=time.time(), data={}))
        sub.close()  # Double close should be safe

    def test_filenames_unique_for_simultaneous_starts(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        # A pinned CONDUCTOR_RUN_ID (e.g. from running this suite inside a
        # --web-bg conductor session) would make every subscriber below
        # adopt the same id and hence the same filename, defeating the
        # very uniqueness this test checks.
        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)
        subs = [EventLogSubscriber("same-workflow") for _ in range(3)]
        paths = [s.path for s in subs]
        # All paths must be distinct even when created in rapid succession
        assert len(set(paths)) == len(paths), f"Expected unique paths, got {paths}"
        for s in subs:
            s.close()

    def test_filename_contains_random_suffix(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("ts-test")
        # Filename should match pattern: conductor-<name>-YYYYMMDD-HHMMSS-<8 hex chars>.events.jsonl
        import re

        assert re.search(r"\d{8}-\d{6}-[0-9a-f]{8}\.events\.jsonl$", sub.path.name), (
            f"Filename lacks random suffix: {sub.path.name}"
        )
        sub.close()

    def test_honours_conductor_run_id_env_var(self, tmp_path, monkeypatch):
        """``CONDUCTOR_RUN_ID`` (set by bg_runner) is used in the filename and run_id.

        This is what cross-correlates the bg ``.bg.stderr.log`` file with
        the child's ``.events.jsonl`` file. See issue #116.
        """
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "abcdef01")

        sub = EventLogSubscriber("env-runid-test")
        try:
            assert sub.run_id == "abcdef01"
            assert "abcdef01" in sub.path.name
        finally:
            sub.close()

    def test_adopts_mixed_case_run_id_verbatim(self, tmp_path, monkeypatch):
        """Mixed-case run ids are adopted verbatim, not folded to lowercase.

        A resumed run reuses a checkpoint's ``run_id`` exactly as written
        (see ``conductor.run_id``), and the parent's launch gate
        (``cli/bg_runner.py::_finalize_background_launch``) polls for that
        exact same key. Lowercasing it here would make the gate poll a key
        this subscriber never actually writes its record/log under,
        terminating a perfectly healthy resumed run (issue #435).
        """
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "ABCDEF01")

        sub = EventLogSubscriber("env-runid-case")
        try:
            assert sub.run_id == "ABCDEF01"
        finally:
            sub.close()

    def test_rejects_invalid_run_id_env(self, tmp_path, monkeypatch):
        """Non-path-safe / overlong env values are rejected; a fresh random id is used.

        This keeps the filename safe from accidental injection via the env
        var (e.g. path separators, control characters, very long values).
        """
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "../etc/passwd")

        sub = EventLogSubscriber("env-runid-bad")
        try:
            assert sub.run_id != "../etc/passwd"
            # Falls back to a fresh 8-hex random id.
            import re

            assert re.fullmatch(r"[0-9a-f]{8}", sub.run_id), sub.run_id
        finally:
            sub.close()

    def test_empty_run_id_env_falls_back_to_random(self, tmp_path, monkeypatch):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "")

        sub = EventLogSubscriber("env-runid-empty")
        try:
            import re

            assert re.fullmatch(r"[0-9a-f]{8}", sub.run_id), sub.run_id
        finally:
            sub.close()

    def test_accepts_32_char_hex_run_id(self, tmp_path, monkeypatch):
        """Upper boundary: a 32-char hex string is well within the accepted length."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "a" * 32)

        sub = EventLogSubscriber("env-runid-32")
        try:
            assert sub.run_id == "a" * 32
            assert "a" * 32 in sub.path.name
        finally:
            sub.close()

    def test_rejects_201_char_run_id(self, tmp_path, monkeypatch):
        """One past the upper boundary: a 201-char id is rejected, falls back to random.

        Guards against an accidental relaxation of the shared
        ``conductor.run_id`` pattern's upper bound (200 characters), which
        would let arbitrary-length env values into the filename.
        """
        import re

        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "a" * 201)

        sub = EventLogSubscriber("env-runid-201")
        try:
            assert sub.run_id != "a" * 201
            assert re.fullmatch(r"[0-9a-f]{8}", sub.run_id), sub.run_id
        finally:
            sub.close()

    def test_integrates_with_emitter(self, tmp_path, monkeypatch):
        from conductor.events import WorkflowEventEmitter

        monkeypatch.setenv("TMPDIR", str(tmp_path))
        emitter = WorkflowEventEmitter()
        sub = EventLogSubscriber("integration")
        emitter.subscribe(sub.on_event)

        emitter.emit(
            WorkflowEvent(type="workflow_started", timestamp=time.time(), data={"name": "test"})
        )
        emitter.emit(
            WorkflowEvent(type="workflow_completed", timestamp=time.time(), data={"elapsed": 1.5})
        )
        sub.close()

        lines = sub.path.read_text().strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0])["type"] == "workflow_started"
        assert json.loads(lines[1])["type"] == "workflow_completed"

    def test_appends_to_existing_log(self, tmp_path, monkeypatch):
        """Resume mode: reuse an existing path + run_id and append.

        Regression coverage for issue #167 — a resumed run must continue
        writing to the original JSONL log so a multi-resume session
        produces one continuous log file.
        """
        monkeypatch.setenv("TMPDIR", str(tmp_path))

        # Seed an "original" log with one event
        original = EventLogSubscriber("appending")
        original.on_event(WorkflowEvent(type="agent_started", timestamp=1.0, data={"a": 1}))
        original.close()

        seeded_path = original.path
        seeded_run_id = original.run_id

        # Resumed subscriber: reuse path + run_id
        resumed = EventLogSubscriber(
            "appending",
            existing_path=seeded_path,
            existing_run_id=seeded_run_id,
        )
        assert resumed.path == seeded_path
        assert resumed.run_id == seeded_run_id

        resumed.on_event(WorkflowEvent(type="agent_completed", timestamp=2.0, data={"a": 1}))
        resumed.close()

        lines = seeded_path.read_text().strip().split("\n")
        assert len(lines) == 2
        assert json.loads(lines[0])["type"] == "agent_started"
        assert json.loads(lines[1])["type"] == "agent_completed"

    def test_falls_back_to_new_log_when_existing_path_missing(self, tmp_path, monkeypatch):
        """If the existing path is missing, create a replacement log under the same id."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "feedface")
        missing = tmp_path / "does-not-exist.events.jsonl"

        sub = EventLogSubscriber("fallback", existing_path=missing, existing_run_id="abc12345")
        try:
            assert sub.path != missing
            assert sub.path.exists()
            # Log availability must not change the run's identity.
            assert sub.run_id == "abc12345"
            assert "abc12345" in sub.path.name
        finally:
            sub.close()

    def test_invalid_existing_run_id_gets_fresh_id(self, tmp_path, monkeypatch):
        """A path-unsafe checkpoint id is never adopted for a replacement log."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)
        missing = tmp_path / "does-not-exist.events.jsonl"

        sub = EventLogSubscriber("fallback", existing_path=missing, existing_run_id="../etc")
        try:
            assert sub.run_id != "../etc"
        finally:
            sub.close()

    def test_generation_markers_append_to_one_log(self, tmp_path, monkeypatch):
        """Generations of one run share a single append-only log and run id."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("gens")
        try:
            sub.on_event(WorkflowEvent("workflow_started", 1.0, {"generation": 1}))
            sub.on_event(WorkflowEvent("run_continued", 2.0, {"generation": 2}))
            sub.on_event(WorkflowEvent("agent_started", 3.0, {"generation": 2}))
        finally:
            sub.close()
        resumed = EventLogSubscriber("gens", existing_path=sub.path, existing_run_id=sub.run_id)
        try:
            resumed.on_event(WorkflowEvent("workflow_started", 4.0, {"generation": 2}))
        finally:
            resumed.close()
        lines = [json.loads(line) for line in sub.path.read_text().splitlines()]
        assert resumed.run_id == sub.run_id
        assert [line["type"] for line in lines] == [
            "workflow_started",
            "run_continued",
            "agent_started",
            "workflow_started",
        ]
        assert [line["data"]["generation"] for line in lines] == [1, 2, 2, 2]

    def test_falls_back_when_no_existing_run_id(self, tmp_path, monkeypatch):
        """Without a paired run_id, ignore the existing path."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        seed = tmp_path / "seed.events.jsonl"
        seed.write_text('{"type":"x","timestamp":0,"data":{}}\n')

        sub = EventLogSubscriber("no-id", existing_path=seed, existing_run_id=None)
        try:
            assert sub.path != seed
            assert sub.path.exists()
        finally:
            sub.close()

    def test_records_working_dir_on_agent_start_events(self, tmp_path, monkeypatch):
        """Requirement: the JSONL log preserves the resolved ``working_dir``
        carried by the additive ``parallel_agent_started`` /
        ``for_each_agent_started`` events, including an explicit ``None`` when
        no working directory was configured."""
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("working-dir-events")

        sub.on_event(
            WorkflowEvent(
                type="parallel_agent_started",
                timestamp=time.time(),
                data={
                    "group_name": "fan",
                    "agent_name": "explicit_a",
                    "working_dir": "/repo/a",
                },
            )
        )
        sub.on_event(
            WorkflowEvent(
                type="for_each_agent_started",
                timestamp=time.time(),
                data={
                    "group_name": "fans",
                    "agent_name": "fan_agent[0]",
                    "item_key": "0",
                    "working_dir": None,
                },
            )
        )
        sub.close()

        lines = sub.path.read_text().strip().split("\n")
        assert len(lines) == 2
        parallel = json.loads(lines[0])
        assert parallel["type"] == "parallel_agent_started"
        assert parallel["data"]["working_dir"] == "/repo/a"
        for_each = json.loads(lines[1])
        assert for_each["type"] == "for_each_agent_started"
        assert for_each["data"]["agent_name"] == "fan_agent[0]"
        assert for_each["data"]["item_key"] == "0"
        assert for_each["data"]["working_dir"] is None

    def test_writes_compaction_events_verbatim(self, tmp_path, monkeypatch):
        """Compaction lifecycle events must be written to the JSONL log verbatim.

        Regression guard: an allowlist or handler lookup that omits these
        event names would silently drop them from the structured log.
        """
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        sub = EventLogSubscriber("compaction-events")

        cases: list[tuple[str, dict[str, Any]]] = [
            (
                "agent_compaction_config",
                {
                    "agent_name": "researcher",
                    "model": "claude-sonnet-5",
                    "context_window": 200000,
                    "context_window_source": "provider",
                    "output_limit": 32000,
                    "output_limit_source": "default",
                    "trigger_tokens": 160000,
                    "target_tokens": 120000,
                },
            ),
            (
                "agent_compaction_start",
                {
                    "agent_name": "researcher",
                    "strategy": "tiered",
                    "model": "claude-sonnet-5",
                    "context_window": 200000,
                    "context_window_source": "provider",
                    "output_limit": 32000,
                    "output_limit_source": "default",
                    "trigger_tokens": 160000,
                    "target_tokens": 120000,
                    "messages_before": 42,
                    "tokens_before": 180000,
                },
            ),
            (
                "agent_compaction_complete",
                {
                    "agent_name": "researcher",
                    "strategy": "tiered",
                    "model": "claude-sonnet-5",
                    "context_window": 200000,
                    "context_window_source": "provider",
                    "messages_before": 42,
                    "messages_after": 12,
                    "tokens_before": 180000,
                    "tokens_after": 65000,
                    "tokens_saved": 115000,
                    "elapsed": 1.25,
                    "errored": False,
                },
            ),
        ]
        for event_type, payload in cases:
            sub.on_event(
                WorkflowEvent(
                    type=event_type,
                    timestamp=time.time(),
                    data=payload,
                )
            )
        sub.close()

        lines = sub.path.read_text().strip().split("\n")
        assert len(lines) == len(cases)
        for (event_type, payload), line in zip(cases, lines, strict=True):
            parsed = json.loads(line)
            assert parsed["type"] == event_type
            assert parsed["data"] == payload


class TestRunIdContractAgreement:
    """The subscriber's env-var adoption and ``conductor.run_id.is_valid_run_id`` agree.

    Before issue #435, ``EventLogSubscriber`` enforced its own narrower
    hex-only rule (and lowercased its input) while the fleet run-record
    store enforced a broader one -- so a value the fleet considered a valid
    run id could be silently rejected or reshaped here. This test makes
    that kind of divergence unrepeatable: for any candidate, the subscriber
    must adopt it verbatim if and only if the shared contract accepts it.
    """

    @pytest.mark.parametrize(
        "candidate",
        [
            "deadbeef",
            "DEADBEEF",
            "custom-run_ID-42",
            "a" * 200,
            "a" * 201,
            "run.id",
            "foo/bar",
            "..",
            "",
        ],
    )
    def test_env_run_id_adopted_iff_valid(self, tmp_path, monkeypatch, candidate):
        monkeypatch.setenv("TMPDIR", str(tmp_path))
        monkeypatch.setenv("CONDUCTOR_RUN_ID", candidate)

        # Short workflow name: a 200-char run id plus a longer name/timestamp
        # would overflow the filesystem's per-component filename limit
        # (irrelevant to the contract this test is checking).
        sub = EventLogSubscriber("w")
        try:
            if is_valid_run_id(candidate):
                assert sub.run_id == candidate
            else:
                assert sub.run_id != candidate
                import re

                assert re.fullmatch(r"[0-9a-f]{8}", sub.run_id), sub.run_id
        finally:
            sub.close()


class TestExplicitFallbackRunId:
    """``fallback_run_id`` carries the CLI's consumed launcher identity (issue #671).

    The CLI removes ``CONDUCTOR_RUN_ID`` from the environment at entry so
    nested ``conductor`` processes cannot adopt it, then passes the captured
    value here. Direct callers that pass nothing keep the env-var fallback.
    """

    def test_explicit_fallback_is_adopted_without_environment(self, monkeypatch):
        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)

        sub = EventLogSubscriber("explicit", fallback_run_id="abcdef01")
        try:
            assert sub.run_id == "abcdef01"
            assert "abcdef01" in sub.path.name
        finally:
            sub.close()

    def test_explicit_fallback_wins_over_environment(self, monkeypatch):
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "envenv01")

        sub = EventLogSubscriber("explicit-wins", fallback_run_id="abcdef01")
        try:
            assert sub.run_id == "abcdef01"
        finally:
            sub.close()

    def test_explicit_none_does_not_consult_environment(self, monkeypatch):
        """``None`` means "the launcher supplied no id", not "read the env"."""
        import re

        monkeypatch.setenv("CONDUCTOR_RUN_ID", "envenv01")

        sub = EventLogSubscriber("explicit-none", fallback_run_id=None)
        try:
            assert sub.run_id != "envenv01"
            assert re.fullmatch(r"[0-9a-f]{8}", sub.run_id), sub.run_id
        finally:
            sub.close()

    def test_explicit_fallback_preserves_case(self, monkeypatch):
        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)

        sub = EventLogSubscriber("explicit-case", fallback_run_id="DEADBEEF-42")
        try:
            assert sub.run_id == "DEADBEEF-42"
        finally:
            sub.close()

    @pytest.mark.parametrize("candidate", ["../etc/passwd", "a" * 201, "", "run.id"])
    def test_malformed_explicit_fallback_uses_random_id(self, monkeypatch, candidate):
        import re

        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)

        sub = EventLogSubscriber("w", fallback_run_id=candidate)
        try:
            assert sub.run_id != candidate
            assert re.fullmatch(r"[0-9a-f]{8}", sub.run_id), sub.run_id
        finally:
            sub.close()

    def test_existing_log_takes_precedence_over_fallback(self, tmp_path, monkeypatch):
        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)
        existing = tmp_path / "original.events.jsonl"
        existing.write_text('{"type":"old"}\n')

        sub = EventLogSubscriber(
            "resume",
            existing_path=existing,
            existing_run_id="cpcpcp01",
            fallback_run_id="abcdef01",
        )
        try:
            assert sub.run_id == "cpcpcp01"
            assert sub.path == existing
        finally:
            sub.close()

    def test_missing_existing_log_falls_back_to_explicit_id(self, tmp_path, monkeypatch):
        """A vanished checkpoint log takes the launcher id, as ``bg_runner`` predicts."""
        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)

        sub = EventLogSubscriber(
            "resume",
            existing_path=tmp_path / "gone.events.jsonl",
            existing_run_id="cpcpcp01",
            fallback_run_id="cpcpcp01",
        )
        try:
            assert sub.run_id == "cpcpcp01"
            assert sub.path != tmp_path / "gone.events.jsonl"
        finally:
            sub.close()

    def test_unwritable_existing_log_falls_back_to_explicit_id(self, tmp_path, monkeypatch):
        import builtins

        monkeypatch.delenv("CONDUCTOR_RUN_ID", raising=False)
        existing = tmp_path / "locked.events.jsonl"
        existing.write_text("")
        real_open = builtins.open

        def _refuse_append(file: Any, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if mode == "a":
                raise PermissionError("read-only")
            return real_open(file, mode, *args, **kwargs)

        monkeypatch.setattr("conductor.engine.event_log.open", _refuse_append, raising=False)

        sub = EventLogSubscriber(
            "resume",
            existing_path=existing,
            existing_run_id="cpcpcp01",
            fallback_run_id="abcdef01",
        )
        try:
            assert sub.run_id == "abcdef01"
            assert sub.path != existing
        finally:
            sub.close()

    def test_direct_callers_keep_environment_fallback(self, monkeypatch):
        monkeypatch.setenv("CONDUCTOR_RUN_ID", "envenv01")

        sub = EventLogSubscriber("direct")
        try:
            assert sub.run_id == "envenv01"
        finally:
            sub.close()
