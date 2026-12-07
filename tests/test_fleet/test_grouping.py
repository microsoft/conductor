"""Attributing runs to service monitors (:mod:`conductor.fleet.grouping`)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conductor.fleet import grouping
from conductor.fleet.records import TerminalRunRecord, write_terminal_record


def _tags(monitor: str, spec: str = "s1", **extra: str) -> dict[str, str]:
    return {
        "conductor_service": "true",
        "conductor_service_monitor": monitor,
        "conductor_service_spec": spec,
        **extra,
    }


def _log(path: Path, *events: dict) -> Path:
    path.write_text("".join(json.dumps(e) + "\n" for e in events), encoding="utf-8")
    return path


def _started(metadata: dict | None, nested: bool = False) -> dict:
    data: dict = {"metadata": metadata}
    if nested:
        data["subworkflow_path"] = ["child"]
    return {"type": "workflow_started", "data": data}


def _terminal(run_id: str, service: dict[str, str] | None) -> TerminalRunRecord:
    return TerminalRunRecord(
        run_id=run_id,
        workflow_path="/w.yaml",
        workflow_name="w",
        started_at="2026-01-01T00:00:00+00:00",
        ended_at="2026-01-01T00:01:00+00:00",
        status="success",
        output={},
        error_type=None,
        error_message=None,
        total_tokens=None,
        total_cost_usd=None,
        unpriced_agent_count=0,
        event_log_path="",
        bg_stderr_log=None,
        bg_stdout_log=None,
        service=service,
    )


@pytest.fixture()
def fleet_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("CONDUCTOR_HOME", str(home))
    return home


class TestAttribution:
    def test_monitor_identity_survives_spec_changes(self) -> None:
        a = grouping.attribution_from_metadata(_tags("nightly", "spec-1"))
        b = grouping.attribution_from_metadata(_tags("nightly", "spec-2"))
        assert a.bucket == b.bucket == "monitor:nightly"

    def test_due_and_missed_are_decoded(self) -> None:
        attribution = grouping.attribution_from_metadata(
            _tags(
                "nightly",
                conductor_service_due_at="2026-12-07T02:00:00-05:00",
                conductor_service_missed="true",
            )
        )
        assert attribution.due_at == "2026-12-07T02:00:00-05:00"
        assert attribution.missed is True

    @pytest.mark.parametrize("metadata", [None, {}, {"team": "x"}, {"conductor_service": "no"}])
    def test_untagged_runs_are_ordinary(self, metadata: object) -> None:
        attribution = grouping.attribution_from_metadata(metadata)
        assert attribution == grouping.ORDINARY
        assert attribution.bucket == grouping.ORDINARY_BUCKET

    def test_incomplete_claims_are_ordinary_but_flagged(self) -> None:
        attribution = grouping.attribution_from_metadata({"conductor_service": "true"})
        assert attribution.monitor is None and attribution.incomplete
        assert attribution.bucket == grouping.ORDINARY_BUCKET

    def test_bucket_round_trip(self) -> None:
        assert grouping.monitor_of_bucket(grouping.bucket_key("m")) == "m"
        assert grouping.monitor_of_bucket(grouping.bucket_key(None)) is None


class TestLogFallback:
    def test_first_root_event_is_the_evidence(self, tmp_path: Path) -> None:
        log = _log(
            tmp_path / "a.events.jsonl",
            _started(_tags("decoy"), nested=True),
            _started(_tags("nightly")),
            _started(_tags("later")),
        )
        assert grouping.read_log_attribution(log).monitor == "nightly"

    def test_nested_events_alone_are_not_evidence(self, tmp_path: Path) -> None:
        log = _log(tmp_path / "a.events.jsonl", _started(_tags("decoy"), nested=True))
        assert grouping.read_log_attribution(log) == grouping.ORDINARY

    def test_unreadable_logs_are_unknown(self, tmp_path: Path) -> None:
        assert grouping.read_log_attribution(tmp_path / "missing.jsonl") == grouping.UNKNOWN
        assert grouping.UNKNOWN.bucket != grouping.ORDINARY_BUCKET
        assert grouping.read_log_attribution(None) == grouping.ORDINARY

    @pytest.mark.parametrize(
        "prefix",
        ["\n", "broken json\n", "{}\n", "null\n", '{"type":"agent_completed","data":{}}\n'],
    )
    @pytest.mark.parametrize("root_line", [200, 201])
    def test_scan_is_bounded_by_raw_lines(
        self, tmp_path: Path, prefix: str, root_line: int
    ) -> None:
        log = tmp_path / "a.events.jsonl"
        log.write_text(prefix * (root_line - 1) + json.dumps(_started(_tags("nightly"))) + "\n")
        attribution = grouping.read_log_attribution(log)
        assert attribution.monitor == ("nightly" if root_line == 200 else None)

    def test_workflow_names_are_never_evidence(self, tmp_path: Path) -> None:
        log = _log(
            tmp_path / "conductor-nightly-20260101-000000-r1.events.jsonl",
            {"type": "workflow_started", "data": {"name": "nightly", "metadata": {}}},
        )
        assert grouping.read_log_attribution(log) == grouping.ORDINARY


class TestTerminalPreference:
    def test_terminal_snapshot_wins_over_the_log(self, tmp_path: Path, fleet_env: Path) -> None:
        write_terminal_record(_terminal("r1", _tags("from-terminal")))
        log = _log(tmp_path / "a.events.jsonl", _started(_tags("from-log")))
        assert grouping.attribute("r1", log).monitor == "from-terminal"

    def test_older_terminal_records_fall_back_to_the_log(
        self, tmp_path: Path, fleet_env: Path
    ) -> None:
        write_terminal_record(_terminal("r2", None))
        log = _log(tmp_path / "a.events.jsonl", _started(_tags("from-log")))
        assert grouping.attribute("r2", log).monitor == "from-log"

    def test_removed_monitors_keep_their_bucket(self, tmp_path: Path, fleet_env: Path) -> None:
        # No service.yaml exists at all: attribution never consults it.
        log = _log(tmp_path / "a.events.jsonl", _started(_tags("retired")))
        assert grouping.attribute(None, log).bucket == "monitor:retired"


class TestSelectPerBucket:
    def test_limits_apply_per_bucket_in_order(self) -> None:
        items = ["a1", "b1", "a2", "a3", "b2", "o1"]
        kept = grouping.select_per_bucket(items, bucket=lambda s: s[0], limit=2)
        assert kept == ["a1", "b1", "a2", "b2", "o1"]

    @pytest.mark.parametrize("limit", [None, 0, -3])
    def test_non_positive_limits_keep_everything(self, limit: int | None) -> None:
        assert grouping.select_per_bucket([1, 2, 3], bucket=str, limit=limit) == [1, 2, 3]
