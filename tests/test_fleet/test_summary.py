"""Tests for ``conductor.fleet.summary`` (Fleet Manager E6/E9 — RunSummary and
RunDetail derivation).

Covers:
- Streaming JSONL reading (issue #485): whole small file, tolerance of a
  mid-line truncation, an empty file, a missing file, and the
  ``keep_types`` prefilter (including its "not first" fallback and its
  equivalence with an unfiltered scan).
- Every status in the design's vocabulary (`running`, `at-gate`, `paused`,
  `completed`, `failed`), including a gate opened then resolved returning to
  `running`.
- Current step / elapsed-on-step derivation for a plain agent, a for_each
  group, and non-LLM step types (script/wait/set/human_gate) that close via
  their own distinct completion event rather than `agent_completed`.
- Token/cost totals, completed-only labelling, and the unpriced-agent
  tracking convention (mirroring `engine.usage.WorkflowUsage`).
- Topology extraction from `workflow_started`.
- The gate payload carried onto the summary, and `gate_resolvable` per D4
  (true for `fg-web`/`bg`, false for `fg`).
- A resumed run's generation-aware reset: status/gate/current-step reset at
  each root `workflow_started`, while token/cost totals accumulate across
  every generation (issue #485, Q1).
- Per-agent `RunDetail` derivation used only by the run-detail screen:
  per-agent pending/running/completed/failed status, elapsed/tokens/cost per
  agent, and graceful degradation when the log or its `workflow_started`
  event is missing.
"""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from conductor.fleet import summary as summary_module
from conductor.fleet.records import RunRecord
from conductor.fleet.summary import (
    _SUMMARY_EVENT_TYPES,
    RunDetail,
    RunSummary,
    _scan_agent_details,
    _scan_events,
    derive_run_detail,
    derive_run_summary,
    derive_step_detail,
    stream_event_log,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _event(etype: str, data: dict[str, Any] | None = None, *, ts: float | None = None) -> str:
    """Serialize a single JSONL event line matching WorkflowEvent.to_dict()'s shape."""
    return json.dumps(
        {"type": etype, "timestamp": ts if ts is not None else time.time(), "data": data or {}}
    )


def _write_jsonl(path: Path, lines: list[str]) -> None:
    path.write_text("\n".join(lines) + "\n")


def _make_record(tmp_path: Path, **overrides: object) -> RunRecord:
    defaults: dict[str, object] = {
        "run_id": "abc123",
        "pid": os.getpid(),
        "workflow_path": "/tmp/workflow.yaml",
        "workflow_name": "workflow",
        "started_at": "2026-01-01T00:00:00+00:00",
        "event_log_path": str(tmp_path / "run.events.jsonl"),
        "port": 8080,
        "mode": "bg",
        "checkpoint_dir": "/tmp/conductor/checkpoints",
    }
    defaults.update(overrides)
    return RunRecord(**defaults)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# read_event_log_tail (E6-T1)
# ---------------------------------------------------------------------------


class TestStreamEventLog:
    def test_reads_all_events_oldest_first(self, tmp_path: Path) -> None:
        path = tmp_path / "small.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_completed", {"agent_name": "a"}),
            ],
        )

        events = list(stream_event_log(path))

        assert len(events) == 2
        assert events[0]["type"] == "agent_started"
        assert events[1]["type"] == "agent_completed"

    def test_reads_a_log_far_larger_than_the_old_bounded_windows(self, tmp_path: Path) -> None:
        """No cap at all (issue #485): every event in a log much larger
        than the old 512 KiB tail/head windows or the 8 MiB full-log cap
        is still read, including the very first line."""
        path = tmp_path / "large.events.jsonl"
        lines = [_event("workflow_started", {"name": "wf"})]
        lines += [_event("agent_started", {"agent_name": f"agent-{i}"}) for i in range(20000)]
        _write_jsonl(path, lines)
        assert path.stat().st_size > 512 * 1024

        events = list(stream_event_log(path))

        assert len(events) == 20001
        assert events[0]["type"] == "workflow_started"
        assert events[-1]["data"]["agent_name"] == "agent-19999"

    def test_tolerates_truncated_mid_line(self, tmp_path: Path) -> None:
        path = tmp_path / "truncated.events.jsonl"
        good1 = _event("agent_started", {"agent_name": "a"})
        bad = '{"type": "agent_completed", "data": {"agent_nam'  # cut mid-object
        good2 = _event("workflow_completed", {})
        path.write_text(f"{good1}\n{bad}\n{good2}\n")

        events = list(stream_event_log(path))

        types = [e["type"] for e in events]
        assert types == ["agent_started", "workflow_completed"]

    def test_empty_file_yields_no_events(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.events.jsonl"
        path.write_text("")

        assert list(stream_event_log(path)) == []

    def test_missing_file_raises_oserror_on_first_next(self, tmp_path: Path) -> None:
        """Unlike the bounded readers this replaces, a read failure is not
        swallowed -- it propagates on the generator's first `next()`, not
        at construction (issue #485). `derive_run_summary` is the caller
        that must wrap the *consumption*, not just this call, to keep its
        own never-raise contract -- see `TestStatusVocabulary`'s
        `test_missing_event_log_path_never_raises` and the sibling test
        for a genuinely missing (but declared) path below."""
        path = tmp_path / "does-not-exist.events.jsonl"

        gen = stream_event_log(path)

        with pytest.raises(OSError):
            next(gen)

    def test_missing_log_path_still_yields_a_usable_summary(self, tmp_path: Path) -> None:
        """`stream_event_log` raises for a missing file, but
        `derive_run_summary` must not -- it wraps the consumption."""
        record = _make_record(
            tmp_path, event_log_path=str(tmp_path / "does-not-exist.events.jsonl")
        )

        summary = derive_run_summary(record)

        assert summary.status == "running"
        assert summary.current_step is None
        assert summary.total_tokens == 0

    def test_keep_types_skips_uninteresting_lines_without_parsing_them(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_message", {"agent_name": "a", "content": "thinking..."}),
                _event("agent_completed", {"agent_name": "a", "tokens": 5}),
            ],
        )

        events = list(stream_event_log(path, keep_types=frozenset({"agent_started"})))

        assert [e["type"] for e in events] == ["agent_started"]

    def test_keep_types_none_parses_every_line(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_message", {"agent_name": "a", "content": "thinking..."}),
            ],
        )

        events = list(stream_event_log(path, keep_types=None))

        assert [e["type"] for e in events] == ["agent_started", "agent_message"]

    def test_a_type_key_not_first_is_parsed_regardless_of_keep_types(self, tmp_path: Path) -> None:
        """The prefilter is only ever an optimization: a line whose `type`
        key isn't first fails the anchored regex, so it falls through to
        being parsed (and yielded) unconditionally, regardless of
        `keep_types` -- it can never silently drop an event just because
        the writer happened to serialize it with a different key order.
        The accepted trade-off is the mirror image: such a line is *not*
        re-checked against `keep_types` after parsing either, so it can
        also survive a filter that would otherwise have excluded it."""
        path = tmp_path / "run.events.jsonl"
        reordered = json.dumps(
            {"timestamp": 1.0, "type": "agent_started", "data": {"agent_name": "a"}}
        )
        path.write_text(reordered + "\n")

        kept = list(stream_event_log(path, keep_types=frozenset({"agent_started"})))
        not_excluded = list(stream_event_log(path, keep_types=frozenset({"workflow_completed"})))

        assert [e["type"] for e in kept] == ["agent_started"]
        assert [e["type"] for e in not_excluded] == ["agent_started"]

    def test_prefilter_matches_an_unfiltered_scan(self, tmp_path: Path) -> None:
        """The strongest guard against prefilter drift (issue #485): build
        a log exercising every branch `_scan_events` handles, then assert
        a `keep_types=_SUMMARY_EVENT_TYPES` scan produces the identical
        `_ScanResult` as an unfiltered one. A future event type handled by
        the scanner but missing from `_SUMMARY_EVENT_TYPES` fails here
        instead of silently vanishing from the Runs screen. A
        self-policing assertion pins the fixture itself to
        `_SUMMARY_EVENT_TYPES` so forgetting to add a fixture line for a
        newly-added type (the same act of forgetting that would defeat
        this test) fails loudly instead of the two scans trivially
        agreeing on a type neither ever saw."""
        path = tmp_path / "run.events.jsonl"
        resume_line = _event("agent_resumed", {"agent_name": "b", "with_guidance": False}, ts=6.5)
        lines = [
            _event(
                "workflow_started",
                {
                    "name": "wf",
                    "entry_point": "a",
                    "agents": [{"name": "a", "type": "agent"}],
                    "system": {"cwd": "/tmp/proj"},
                    "inputs": {"question": "hi"},
                },
            ),
            _event("agent_started", {"agent_name": "a"}, ts=1.0),
            _event(
                "gate_presented",
                {"agent_name": "a", "prompt": "OK?", "options": ["yes"]},
                ts=2.0,
            ),
            _event("gate_resolved", {"agent_name": "a"}, ts=3.0),
            _event(
                "gate_presented",
                {
                    "agent_name": "a",
                    "prompt": "Still OK?",
                    "options": ["yes"],
                    "prompt_id": "a:2",
                    "deadline": 3.6,
                    "timeout": {"choose": "yes"},
                },
                ts=3.1,
            ),
            _event("gate_timed_out", {"agent_name": "a", "prompt_id": "a:2"}, ts=3.6),
            _event("gate_resolved", {"agent_name": "a", "resolved_by": "timeout"}, ts=3.7),
            _event(
                "agent_completed",
                {
                    "agent_name": "a",
                    "tokens": 10,
                    "cost_usd": 0.01,
                    "billing_mode": "subscription",
                },
                ts=4.0,
            ),
            _event("agent_started", {"agent_name": "b"}, ts=5.0),
            _event("agent_paused", {"agent_name": "b"}, ts=6.0),
            resume_line,
            _event("agent_started", {"agent_name": "b"}, ts=7.0),
            _event("parallel_started", {"group_name": "fanout"}, ts=8.0),
            _event(
                "parallel_agent_started",
                {"group_name": "fanout", "agent_name": "c"},
                ts=9.0,
            ),
            _event(
                "parallel_agent_completed",
                {
                    "group_name": "fanout",
                    "agent_name": "c",
                    "tokens": 3,
                    "billing_mode": "metered_api",
                },
                ts=10.0,
            ),
            _event("parallel_agent_failed", {"group_name": "fanout", "agent_name": "d"}),
            _event("parallel_completed", {"group_name": "fanout"}),
            _event("for_each_started", {"group_name": "triage"}, ts=11.0),
            _event("for_each_completed", {"group_name": "triage"}),
            _event("script_completed", {"agent_name": "e"}),
            _event("wait_completed", {"agent_name": "f"}),
            _event("set_completed", {"agent_name": "g"}),
            _event(
                "mcp_completed",
                {"agent_name": "g2", "server": "fs", "tool": "read", "result_bytes": 8},
            ),
            _event("subworkflow_completed", {"agent_name": "h"}),
            _event("questions_completed", {"agent_name": "i"}),
            _event("script_failed", {"agent_name": "j"}),
            _event("wait_failed", {"agent_name": "k"}),
            _event("set_failed", {"agent_name": "l"}),
            _event(
                "mcp_failed",
                {"agent_name": "l2", "server": "fs", "tool": "read", "error_type": "Error"},
            ),
            _event("subworkflow_failed", {"agent_name": "m"}),
            _event("agent_failed", {"agent_name": "n"}),
            _event("agent_started", {"agent_name": "o", "generation": 1}, ts=11.5),
            _event(
                "run_continued",
                {
                    "generation": 2,
                    "previous_generation": 1,
                    "entry_point": "a",
                    "lifetime_usage": {"total_tokens": 999, "cost_usd": 9.0},
                },
                ts=11.8,
            ),
            _event(
                "workflow_started",
                {"name": "wf", "agents": [{"name": "z", "type": "agent"}], "generation": 2},
                ts=12.0,
            ),
            _event("agent_started", {"agent_name": "z"}, ts=13.0),
            _event("workflow_failed", {"agent_name": "z"}, ts=14.0),
            _event("workflow_completed", {}),
        ]
        _write_jsonl(path, lines)

        fixture_types = {
            json.loads(line)["type"] for line in path.read_text().splitlines() if line.strip()
        }
        assert fixture_types >= _SUMMARY_EVENT_TYPES

        filtered = _scan_events(stream_event_log(path, keep_types=_SUMMARY_EVENT_TYPES))
        unfiltered = _scan_events(stream_event_log(path))

        assert filtered == unfiltered
        assert filtered.generation == 2
        # The marker's lifetime totals restate completion events already summed.
        assert filtered.total_tokens == 13
        # The billing counters ride the same prefiltered stream as the cost they label.
        assert filtered.billing == unfiltered.billing
        assert filtered.billing is not None
        assert dict(filtered.billing.breakdown) == {"subscription": 1, "metered_api": 1}

        # Later start/terminal events would mask a dropped resume in the full
        # log, so also compare a prefix that ends at the resume itself.
        prefix_path = tmp_path / "prefix.events.jsonl"
        _write_jsonl(prefix_path, lines[: lines.index(resume_line) + 1])
        prefix_filtered = _scan_events(
            stream_event_log(prefix_path, keep_types=_SUMMARY_EVENT_TYPES)
        )
        prefix_unfiltered = _scan_events(stream_event_log(prefix_path))

        assert prefix_filtered == prefix_unfiltered
        assert prefix_filtered.status == "running"


# ---------------------------------------------------------------------------
# Status vocabulary (E6-T2)
# ---------------------------------------------------------------------------


class TestStatusVocabulary:
    def test_running_is_the_default(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path, [_event("workflow_started", {}), _event("agent_started", {"agent_name": "a"})]
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "running"

    def test_at_gate_from_gate_presented(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "review"}),
                _event(
                    "gate_presented",
                    {
                        "agent_name": "review",
                        "prompt": "OK?",
                        "options": ["yes", "no"],
                        "option_details": [],
                    },
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "at-gate"
        assert summary.gate is not None

    def test_gate_opened_then_resolved_returns_to_running(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "review"}),
                _event(
                    "gate_presented",
                    {
                        "agent_name": "review",
                        "prompt": "OK?",
                        "options": ["yes"],
                        "option_details": [],
                    },
                ),
                _event("gate_resolved", {"agent_name": "review", "selected_option": "yes"}),
                _event("agent_started", {"agent_name": "next"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "running"
        assert summary.gate is None
        assert summary.current_step == "next"

    def test_paused_from_agent_paused(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_paused", {"agent_name": "a", "partial_content": "..."}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "paused"

    def test_paused_then_next_agent_started_returns_to_running(self, tmp_path: Path) -> None:
        """Fallback for a log with no `agent_resumed`: the next start still clears the pause."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_paused", {"agent_name": "a", "partial_content": "..."}),
                _event("agent_started", {"agent_name": "a"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "running"

    @pytest.mark.parametrize("with_guidance", [True, False])
    def test_agent_resumed_returns_paused_to_running(self, with_guidance: bool) -> None:
        events = [
            json.loads(_event("agent_started", {"agent_name": "a"}, ts=1.0)),
            json.loads(_event("agent_paused", {"agent_name": "a", "partial_content": "..."})),
            json.loads(
                _event("agent_resumed", {"agent_name": "a", "with_guidance": with_guidance})
            ),
        ]

        scan = _scan_events(events)

        assert scan.status == "running"
        assert scan.open_steps == [("agent", "a", 1.0)]

    def test_paused_without_agent_resumed_stays_paused(self) -> None:
        events = [
            json.loads(_event("agent_started", {"agent_name": "a"}, ts=1.0)),
            json.loads(_event("agent_paused", {"agent_name": "a", "partial_content": "..."})),
        ]

        scan = _scan_events(events)

        assert scan.status == "paused"
        assert scan.open_steps == [("agent", "a", 1.0)]

    def test_agent_resumed_reaches_the_prefiltered_summary(self, tmp_path: Path) -> None:
        """The Runs screen reads through the `_SUMMARY_EVENT_TYPES` prefilter."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"name": "wf"}, ts=1.0),
                _event("agent_started", {"agent_name": "a"}, ts=2.0),
                _event("agent_paused", {"agent_name": "a", "partial_content": "..."}, ts=3.0),
                _event("agent_resumed", {"agent_name": "a", "with_guidance": True}, ts=4.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "running"
        assert summary.current_step == "a"
        assert summary.current_step_started_at == 2.0

    @pytest.mark.parametrize(
        ("prior", "expected"),
        [
            ([("agent_started", {"agent_name": "a"})], "running"),
            (
                [
                    ("agent_started", {"agent_name": "a"}),
                    ("gate_presented", {"agent_name": "a", "prompt": "OK?", "options": ["yes"]}),
                ],
                "at-gate",
            ),
            (
                [
                    ("agent_started", {"agent_name": "a"}),
                    ("agent_completed", {"agent_name": "a"}),
                    ("workflow_completed", {}),
                ],
                "completed",
            ),
            (
                [("agent_started", {"agent_name": "a"}), ("workflow_failed", {"agent_name": "a"})],
                "failed",
            ),
        ],
        ids=["running", "at-gate", "completed", "failed"],
    )
    def test_agent_resumed_leaves_non_paused_status_unchanged(
        self, prior: list[tuple[str, dict[str, Any]]], expected: str
    ) -> None:
        events = [json.loads(_event(etype, data, ts=1.0)) for etype, data in prior]
        before = _scan_events(events)
        resume = json.loads(
            _event("agent_resumed", {"agent_name": "a", "with_guidance": False}, ts=2.0)
        )

        after = _scan_events([*events, resume])

        assert after.status == expected
        assert after == before
        if expected == "at-gate":
            assert after.gate is not None
            assert after.gate.agent_name == "a"

    def test_paused_then_workflow_failed_without_resume_is_failed(self) -> None:
        events = [
            json.loads(_event("agent_started", {"agent_name": "a"})),
            json.loads(_event("agent_paused", {"agent_name": "a", "partial_content": "..."})),
            json.loads(_event("workflow_failed", {"agent_name": "a"})),
        ]

        assert _scan_events(events).status == "failed"

    def test_completed_from_workflow_completed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_completed", {"agent_name": "a", "tokens": 10, "cost_usd": 0.01}),
                _event("workflow_completed", {"elapsed": 5.0}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "completed"

    def test_failed_from_workflow_failed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("workflow_failed", {"error_type": "ProviderError", "message": "boom"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "failed"

    def test_no_events_yet_is_running(self, tmp_path: Path) -> None:
        """A log with no events yet (freshly created, empty) is still a normal
        'running' state -- the record itself is known-live."""
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.status == "running"
        assert summary.current_step is None
        assert summary.total_tokens == 0
        assert summary.total_cost_usd is None
        assert summary.gate is None

    def test_missing_event_log_path_never_raises(self, tmp_path: Path) -> None:
        record = _make_record(tmp_path, event_log_path="")

        summary = derive_run_summary(record)

        assert summary.status == "running"
        assert summary.current_step is None


# ---------------------------------------------------------------------------
# Current step / elapsed-on-step (E6-T3)
# ---------------------------------------------------------------------------


class TestCurrentStep:
    def test_agent_started_without_completed_is_current_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        start_ts = 1000.0
        _write_jsonl(path, [_event("agent_started", {"agent_name": "researcher"}, ts=start_ts)])
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step == "researcher"
        assert summary.current_step_type == "agent"
        # Elapsed is computed lazily by the accessor, which takes its own
        # `now` -- `derive_run_summary` has no time input to pin.
        assert summary.elapsed_on_step_seconds(now=start_ts + 42.0) == 42.0

    def test_agent_completed_closes_the_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_completed", {"agent_name": "a", "tokens": 5, "cost_usd": 0.001}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None
        assert summary.elapsed_on_step_seconds() is None

    def test_for_each_group_as_current_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "for_each_started",
                    {
                        "group_name": "triage",
                        "item_count": 7,
                        "max_concurrent": 3,
                        "failure_mode": "fail_fast",
                    },
                ),
                _event(
                    "for_each_item_started", {"group_name": "triage", "item_key": "0", "index": 0}
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step == "triage"
        assert summary.current_step_type == "for_each"

    def test_for_each_completed_closes_the_group_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("for_each_started", {"group_name": "triage", "item_count": 2}),
                _event("for_each_completed", {"group_name": "triage"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None

    def test_parallel_group_as_current_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path, [_event("parallel_started", {"group_name": "fanout", "agents": ["a", "b"]})]
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step == "fanout"
        assert summary.current_step_type == "parallel"

    def test_script_step_closes_via_script_completed_not_agent_completed(
        self, tmp_path: Path
    ) -> None:
        """script/wait/set/human_gate steps get agent_started but never
        agent_completed -- their own *_completed event must close the step
        so it doesn't appear stuck open forever."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "build", "agent_type": "script"}),
                _event("script_started", {"agent_name": "build", "command": "make"}),
                _event("script_completed", {"agent_name": "build", "exit_code": 0}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None

    def test_wait_and_set_steps_close_the_open_agent_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "cooldown", "agent_type": "wait"}),
                _event("wait_started", {"agent_name": "cooldown"}),
                _event("wait_completed", {"agent_name": "cooldown", "waited_seconds": 1.0}),
                _event("agent_started", {"agent_name": "bind", "agent_type": "set"}),
                _event("set_started", {"agent_name": "bind"}),
                _event("set_completed", {"agent_name": "bind"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None

    def test_human_gate_step_closes_via_gate_resolved(self, tmp_path: Path) -> None:
        """A human_gate step's `agent_started` never gets an `agent_completed` --
        `gate_resolved` must close it, or current_step would show the gate's
        agent forever after the workflow has moved on."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "review", "agent_type": "human_gate"}),
                _event(
                    "gate_presented",
                    {
                        "agent_name": "review",
                        "prompt": "OK?",
                        "options": ["yes"],
                        "option_details": [],
                    },
                ),
                _event("gate_resolved", {"agent_name": "review", "selected_option": "yes"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None
        assert summary.status == "running"

    def test_mcp_step_closes_via_mcp_completed(self, tmp_path: Path) -> None:
        """An mcp step opens via the generic `agent_started` (like script/wait/set)
        and must close via `mcp_completed` — `mcp_started` is NOT an opening
        event, otherwise one close would leave a second open record behind."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "fetch", "agent_type": "mcp"}),
                _event(
                    "mcp_started",
                    {
                        "agent_name": "fetch",
                        "iteration": 1,
                        "server": "filesystem",
                        "tool": "read_file",
                        "argument_keys": ["path"],
                    },
                ),
                _event(
                    "mcp_completed",
                    {
                        "agent_name": "fetch",
                        "elapsed": 0.5,
                        "server": "filesystem",
                        "tool": "read_file",
                        "is_error": False,
                        "result_bytes": 128,
                        "truncated": False,
                    },
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None
        assert summary.status == "running"

    def test_mcp_step_closes_via_mcp_failed(self, tmp_path: Path) -> None:
        """An mcp failure must also close the open step (as a failed one), not
        leave the step stuck "running" after the workflow has moved on."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_started", {"agent_name": "fetch", "agent_type": "mcp"}),
                _event(
                    "mcp_failed",
                    {
                        "agent_name": "fetch",
                        "elapsed": 0.1,
                        "server": "filesystem",
                        "tool": "read_file",
                        "error_type": "ConnectionError",
                        "message": "MCP step 'fetch' failed",
                    },
                ),
                _event(
                    "workflow_failed",
                    {"agent_name": "fetch", "error_type": "ConnectionError"},
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None
        assert summary.status == "failed"

    def test_mcp_step_in_for_each_group_closes_without_residual_open_step(
        self, tmp_path: Path
    ) -> None:
        """An mcp step inside a for_each group emits `mcp_completed` carrying
        `group_name`/`item_key`; the scanner closes by `agent_name` like any
        other step-close event, so no residual open step remains."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("for_each_started", {"group_name": "fanout"}),
                _event("agent_started", {"agent_name": "fetch", "agent_type": "mcp"}),
                _event(
                    "mcp_completed",
                    {
                        "agent_name": "fetch",
                        "elapsed": 0.2,
                        "server": "filesystem",
                        "tool": "read_file",
                        "is_error": False,
                        "result_bytes": 64,
                        "truncated": False,
                        "group_name": "fanout",
                        "item_key": "a",
                    },
                ),
                _event("for_each_completed", {"group_name": "fanout"}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None
        assert summary.status == "running"

    def test_total_elapsed_from_record_started_at(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(
            tmp_path, event_log_path=str(path), started_at="2026-01-01T00:00:00+00:00"
        )

        summary = derive_run_summary(record)

        from datetime import UTC, datetime

        start_epoch = datetime(2026, 1, 1, tzinfo=UTC).timestamp()
        elapsed = summary.total_elapsed_seconds(now=start_epoch + 100.0)
        assert elapsed == 100.0

    def test_total_elapsed_none_for_unparseable_started_at(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path), started_at="?")

        summary = derive_run_summary(record)

        assert summary.total_elapsed_seconds() is None


# ---------------------------------------------------------------------------
# Token / cost totals (E6-T4)
# ---------------------------------------------------------------------------


class TestTokenAndCostTotals:
    def test_sums_tokens_and_cost_across_completed_agents(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("agent_completed", {"agent_name": "a", "tokens": 100, "cost_usd": 0.01}),
                _event("agent_completed", {"agent_name": "b", "tokens": 200, "cost_usd": 0.02}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.total_tokens == 300
        assert summary.total_cost_usd is not None
        assert abs(summary.total_cost_usd - 0.03) < 1e-9
        assert summary.has_unpriced is False

    def test_unpriced_agent_tracked_not_summed_as_zero(self, tmp_path: Path) -> None:
        """An agent with tokens but null cost_usd must be excluded from the
        cost total and counted as unpriced -- never silently treated as $0."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "agent_completed", {"agent_name": "priced", "tokens": 100, "cost_usd": 0.05}
                ),
                _event(
                    "agent_completed", {"agent_name": "unpriced", "tokens": 50, "cost_usd": None}
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.total_tokens == 150
        assert summary.total_cost_usd == 0.05
        assert summary.unpriced_agent_count == 1
        assert summary.has_unpriced is True

    def test_all_unpriced_yields_none_cost_not_zero(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [_event("agent_completed", {"agent_name": "a", "tokens": 10, "cost_usd": None})],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.total_cost_usd is None
        assert summary.has_unpriced is True
        assert summary.unpriced_agent_count == 1

    def test_zero_token_null_cost_agent_not_counted_unpriced(self, tmp_path: Path) -> None:
        """An agent that consumed no tokens (e.g. a free/no-op path) with a
        null cost is not "unpriced" -- there was nothing to price."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [_event("agent_completed", {"agent_name": "a", "tokens": 0, "cost_usd": None})],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.unpriced_agent_count == 0
        assert summary.has_unpriced is False

    def test_no_completed_agents_yields_zero_tokens_none_cost(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_event("agent_started", {"agent_name": "a"})])
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.total_tokens == 0
        assert summary.total_cost_usd is None
        assert summary.has_unpriced is False

    def test_nan_or_infinite_tokens_and_cost_are_ignored_not_summed(self, tmp_path: Path) -> None:
        """`NaN`/`Infinity` are valid JSON (Python's `json` module accepts
        them by default) but are not legitimate token counts or costs --
        this must not crash the poll loop or silently poison the running
        total (`int(nan)` raises `ValueError`, `int(inf)` raises
        `OverflowError`)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "agent_completed",
                    {"agent_name": "good", "tokens": 100, "cost_usd": 0.01},
                ),
                _event(
                    "agent_completed",
                    {"agent_name": "bad", "tokens": float("nan"), "cost_usd": float("inf")},
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.total_tokens == 100
        assert summary.total_cost_usd == pytest.approx(0.01)


# ---------------------------------------------------------------------------
# Topology extraction (E6-T5)
# ---------------------------------------------------------------------------


class TestTopologyExtraction:
    def test_extracts_agents_and_entry_point(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "workflow_started",
                    {
                        "name": "my-workflow",
                        "entry_point": "researcher",
                        "agents": [
                            {
                                "name": "researcher",
                                "type": "agent",
                                "model": "gpt-5",
                                "provider_name": "copilot",
                            },
                            {
                                "name": "writer",
                                "type": "agent",
                                "model": "claude-sonnet",
                                "provider_name": "claude",
                            },
                        ],
                    },
                )
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.topology is not None
        assert summary.topology.entry_point == "researcher"
        assert len(summary.topology.agents) == 2
        assert summary.topology.agents[0].name == "researcher"
        assert summary.topology.agents[0].model == "gpt-5"
        assert summary.topology.agents[0].provider_name == "copilot"
        assert summary.topology.agents[1].name == "writer"

    def test_no_workflow_started_in_window_yields_none_topology(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_event("agent_started", {"agent_name": "a"})])
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.topology is None


# ---------------------------------------------------------------------------
# Gate payload + gate_resolvable (E6-T6)
# ---------------------------------------------------------------------------


class TestGatePayloadAndResolvable:
    def test_gate_payload_carries_prompt_and_options(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        option_details = [
            {"label": "Approve", "value": "approve", "route": "$end", "prompt_for": None}
        ]
        _write_jsonl(
            path,
            [
                _event(
                    "gate_presented",
                    {
                        "agent_name": "review",
                        "prompt": "Ship it?",
                        "options": ["approve", "reject"],
                        "option_details": option_details,
                    },
                )
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.gate is not None
        assert summary.gate.agent_name == "review"
        assert summary.gate.prompt == "Ship it?"
        assert summary.gate.options == ["approve", "reject"]
        assert summary.gate.option_details == option_details

    def test_gate_resolvable_true_for_fg_web(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path), mode="fg-web", port=9001)

        summary = derive_run_summary(record)

        assert summary.gate_resolvable is True

    def test_gate_resolvable_true_for_bg(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path), mode="bg", port=9002)

        summary = derive_run_summary(record)

        assert summary.gate_resolvable is True

    def test_gate_resolvable_false_for_fg(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path), mode="fg", port=None)

        summary = derive_run_summary(record)

        assert summary.gate_resolvable is False


# ---------------------------------------------------------------------------
# RunSummary identity fields pass through from the record
# ---------------------------------------------------------------------------


class TestRunSummaryIdentityFields:
    def test_passes_through_record_fields(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(
            tmp_path,
            run_id="run-xyz",
            workflow_name="my-flow",
            mode="fg-web",
            port=1234,
            started_at="2026-02-02T00:00:00+00:00",
            event_log_path=str(path),
        )

        summary = derive_run_summary(record)

        assert isinstance(summary, RunSummary)
        assert summary.run_id == "run-xyz"
        assert summary.workflow_name == "my-flow"
        assert summary.mode == "fg-web"
        assert summary.port == 1234
        assert summary.started_at == "2026-02-02T00:00:00+00:00"


# ---------------------------------------------------------------------------
# read_event_log_full (E9-T3)
# ---------------------------------------------------------------------------


def _workflow_started_event(agent_names: list[str], *, ts: float | None = None) -> str:
    return _event(
        "workflow_started",
        {
            "name": "wf",
            "entry_point": agent_names[0] if agent_names else None,
            "agents": [
                {"name": n, "type": "agent", "model": "gpt-5", "provider_name": "copilot"}
                for n in agent_names
            ],
        },
        ts=ts,
    )


class TestDeriveRunDetailNoCap:
    def test_reads_all_events_regardless_of_size(self, tmp_path: Path) -> None:
        path = tmp_path / "small.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["a"]),
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_completed", {"agent_name": "a", "tokens": 5, "cost_usd": 0.01}),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assert detail.topology is not None
        assert detail.agents[0].tokens == 5
        assert detail.agents[0].cost_usd == 0.01

    def test_trailing_events_survive_a_log_larger_than_the_old_8mib_cap(
        self, tmp_path: Path
    ) -> None:
        """A log far larger than the old 8 MiB full-log cap (issue #485)
        must still surface its trailing state -- including, in the worst
        case, the run's own terminal event -- rather than being silently
        truncated from the start forward."""
        path = tmp_path / "huge.events.jsonl"
        lines = [_workflow_started_event(["a"])]
        # Padding well past the old 8 MiB bound.
        lines += [
            _event("agent_message", {"agent_name": "a", "content": "x" * 900}) for _ in range(9500)
        ]
        lines += [
            _event("agent_started", {"agent_name": "a"}, ts=1000.0),
            _event(
                "agent_completed",
                {"agent_name": "a", "elapsed": 5.0, "tokens": 42, "cost_usd": 0.02},
                ts=1005.0,
            ),
        ]
        _write_jsonl(path, lines)
        assert path.stat().st_size > 8 * 1024 * 1024
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        agent = detail.agents[0]
        assert agent.status == "completed"
        assert agent.tokens == 42
        assert agent.cost_usd == 0.02

    def test_empty_file_yields_empty_detail(self, tmp_path: Path) -> None:
        path = tmp_path / "empty.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assert detail.topology is None
        assert detail.agents == []

    def test_missing_file_yields_empty_detail_never_raises(self, tmp_path: Path) -> None:
        record = _make_record(
            tmp_path, event_log_path=str(tmp_path / "does-not-exist.events.jsonl")
        )

        detail = derive_run_detail(record)

        assert detail.topology is None
        assert detail.agents == []

    def test_tolerates_truncated_mid_line(self, tmp_path: Path) -> None:
        path = tmp_path / "truncated.events.jsonl"
        good = _workflow_started_event(["a"])
        bad = '{"type": "agent_started", "data": {"agent_nam'
        path.write_text(f"{good}\n{bad}\n")
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assert detail.topology is not None
        assert [a.name for a in detail.agents] == ["a"]
        assert detail.agents[0].status == "pending"

    def test_topology_comes_from_the_last_workflow_started(self, tmp_path: Path) -> None:
        """A resumed run's detail screen must reflect the current
        generation's topology, not a stale earlier one (issue #485) --
        `_scan_agent_details` can no longer make two passes to find the
        *first* `workflow_started` once the log is a one-shot stream, and
        "last generation wins" is also the correct answer."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["first-gen-agent"]),
                _event("agent_started", {"agent_name": "first-gen-agent"}),
                _event("workflow_failed", {"error_type": "ValueError"}),
                _workflow_started_event(["second-gen-agent"]),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assert detail.topology is not None
        assert [a.name for a in detail.agents] == ["second-gen-agent"]


# ---------------------------------------------------------------------------
# derive_run_detail (E9-T3)
# ---------------------------------------------------------------------------


class TestDeriveRunDetailTopologyAndOrder:
    def test_agents_rendered_in_topology_order(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_workflow_started_event(["researcher", "writer", "reviewer"])])
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assert isinstance(detail, RunDetail)
        assert detail.topology is not None
        assert [a.name for a in detail.agents] == ["researcher", "writer", "reviewer"]

    def test_agent_fields_carried_from_topology(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_workflow_started_event(["researcher"])])
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        agent = detail.agents[0]
        assert agent.type == "agent"
        assert agent.model == "gpt-5"
        assert agent.provider_name == "copilot"


class TestDeriveRunDetailPerAgentStatus:
    def test_agent_never_started_is_pending(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["researcher", "writer"]),
                _event("agent_started", {"agent_name": "researcher"}, ts=1000.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        writer = next(a for a in detail.agents if a.name == "writer")
        assert writer.status == "pending"
        assert writer.elapsed_seconds() is None
        assert writer.tokens is None
        assert writer.cost_usd is None

    def test_agent_started_without_close_is_running(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        start_ts = 1000.0
        _write_jsonl(
            path,
            [
                _workflow_started_event(["researcher"]),
                _event("agent_started", {"agent_name": "researcher"}, ts=start_ts),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        researcher = detail.agents[0]
        assert researcher.status == "running"
        assert researcher.elapsed_seconds(now=start_ts + 30.0) == 30.0
        assert detail.current_step == "researcher"

    def test_agent_completed_reports_elapsed_tokens_cost(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["researcher"]),
                _event("agent_started", {"agent_name": "researcher"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {
                        "agent_name": "researcher",
                        "elapsed": 12.5,
                        "tokens": 200,
                        "cost_usd": 0.03,
                    },
                    ts=1012.5,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        researcher = detail.agents[0]
        assert researcher.status == "completed"
        assert researcher.elapsed_seconds() == 12.5
        assert researcher.tokens == 200
        assert researcher.cost_usd == 0.03
        assert detail.current_step is None

    def test_agent_failed_reports_failed_status(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["reviewer"]),
                _event("agent_started", {"agent_name": "reviewer"}, ts=1000.0),
                _event(
                    "agent_failed",
                    {"agent_name": "reviewer", "elapsed": 3.0, "error_type": "ValueError"},
                    ts=1003.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        reviewer = detail.agents[0]
        assert reviewer.status == "failed"
        assert reviewer.elapsed_seconds() == 3.0
        assert reviewer.tokens is None
        assert reviewer.cost_usd is None

    def test_parallel_agent_started_and_completed_reports_usage(self, tmp_path: Path) -> None:
        """Production-shaped sequence: parallel-group members never get a
        plain agent_started/agent_completed -- only parallel_agent_started/
        parallel_agent_completed (engine/workflow.py:5138,5181)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["fanout-agent"]),
                _event("parallel_started", {"group_name": "fanout"}, ts=999.0),
                _event(
                    "parallel_agent_started",
                    {"group_name": "fanout", "agent_name": "fanout-agent"},
                    ts=1000.0,
                ),
                _event(
                    "parallel_agent_completed",
                    {
                        "group_name": "fanout",
                        "agent_name": "fanout-agent",
                        "elapsed": 5.0,
                        "tokens": 150,
                        "cost_usd": 0.02,
                    },
                    ts=1005.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        agent = detail.agents[0]
        assert agent.status == "completed"
        assert agent.elapsed_seconds() == 5.0
        assert agent.tokens == 150
        assert agent.cost_usd == 0.02

    def test_parallel_agent_started_without_close_is_running(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["fanout-agent"]),
                _event("parallel_started", {"group_name": "fanout"}, ts=999.0),
                _event(
                    "parallel_agent_started",
                    {"group_name": "fanout", "agent_name": "fanout-agent"},
                    ts=1000.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        agent = detail.agents[0]
        assert agent.status == "running"
        assert agent.elapsed_seconds(now=1030.0) == 30.0

    def test_parallel_agent_failed_reports_failed_status(self, tmp_path: Path) -> None:
        """Production-shaped sequence: parallel-group members open via
        parallel_agent_started, not a plain agent_started."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["fanout-agent"]),
                _event("parallel_started", {"group_name": "fanout"}, ts=999.0),
                _event(
                    "parallel_agent_started",
                    {"group_name": "fanout", "agent_name": "fanout-agent"},
                    ts=1000.0,
                ),
                _event(
                    "parallel_agent_failed",
                    {
                        "group_name": "fanout",
                        "agent_name": "fanout-agent",
                        "elapsed": 2.0,
                        "error_type": "RuntimeError",
                    },
                    ts=1002.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        agent = detail.agents[0]
        assert agent.status == "failed"
        assert agent.elapsed_seconds() == 2.0

    def test_subworkflow_completed_closes_the_step(self, tmp_path: Path) -> None:
        """A `type: workflow` step closes via subworkflow_completed, not
        agent_completed (engine/workflow.py:3969)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["subflow"]),
                _event(
                    "agent_started", {"agent_name": "subflow", "agent_type": "workflow"}, ts=1000.0
                ),
                _event(
                    "subworkflow_started",
                    {"agent_name": "subflow", "iteration": 1, "workflow": "child.yaml"},
                    ts=1000.0,
                ),
                _event(
                    "subworkflow_completed",
                    {"agent_name": "subflow", "elapsed": 8.0, "output": {}},
                    ts=1008.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        subflow = detail.agents[0]
        assert subflow.status == "completed"
        assert subflow.elapsed_seconds() == 8.0
        assert detail.current_step is None

    def test_script_failed_marks_step_failed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["build"]),
                _event("agent_started", {"agent_name": "build", "agent_type": "script"}, ts=1000.0),
                _event("script_started", {"agent_name": "build"}, ts=1000.0),
                _event(
                    "script_failed",
                    {"agent_name": "build", "elapsed": 1.0, "error_type": "RuntimeError"},
                    ts=1001.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        build = detail.agents[0]
        assert build.status == "failed"
        assert build.elapsed_seconds() == 1.0
        assert detail.current_step is None

    def test_wait_failed_marks_step_failed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["pause"]),
                _event("agent_started", {"agent_name": "pause", "agent_type": "wait"}, ts=1000.0),
                _event(
                    "wait_failed",
                    {"agent_name": "pause", "elapsed": 0.5, "error_type": "ValueError"},
                    ts=1000.5,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        pause = detail.agents[0]
        assert pause.status == "failed"

    def test_set_failed_marks_step_failed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["assign"]),
                _event("agent_started", {"agent_name": "assign", "agent_type": "set"}, ts=1000.0),
                _event(
                    "set_failed",
                    {"agent_name": "assign", "elapsed": 0.1, "error_type": "ValueError"},
                    ts=1000.1,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assign = detail.agents[0]
        assert assign.status == "failed"

    def test_subworkflow_failed_marks_step_failed(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["subflow"]),
                _event(
                    "agent_started", {"agent_name": "subflow", "agent_type": "workflow"}, ts=1000.0
                ),
                _event(
                    "subworkflow_started",
                    {"agent_name": "subflow", "iteration": 1, "workflow": "child.yaml"},
                    ts=1000.0,
                ),
                _event(
                    "subworkflow_failed",
                    {"agent_name": "subflow", "elapsed": 3.0, "error_type": "RuntimeError"},
                    ts=1003.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        subflow = detail.agents[0]
        assert subflow.status == "failed"
        assert subflow.elapsed_seconds() == 3.0

    def test_workflow_failed_agent_name_marks_running_agent_failed(self, tmp_path: Path) -> None:
        """A plain agent's unhandled exception has no per-agent failure
        event -- it propagates straight to workflow_failed, which still
        carries the agent_name (engine/workflow.py:4208)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["researcher"]),
                _event("agent_started", {"agent_name": "researcher"}, ts=1000.0),
                _event(
                    "workflow_failed",
                    {"error_type": "ValueError", "message": "boom", "agent_name": "researcher"},
                    ts=1002.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        researcher = detail.agents[0]
        assert researcher.status == "failed"
        assert detail.current_step is None

    def test_workflow_failed_preserves_prior_specific_failure_elapsed(self, tmp_path: Path) -> None:
        """Real script/wait/set/subworkflow failures emit their own specific
        *_failed event (with elapsed) before workflow_failed. workflow_failed
        must not clobber that recorded elapsed with None."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["build"]),
                _event("agent_started", {"agent_name": "build", "agent_type": "script"}, ts=1000.0),
                _event(
                    "script_failed",
                    {"agent_name": "build", "elapsed": 4.5, "error_type": "RuntimeError"},
                    ts=1004.5,
                ),
                _event(
                    "workflow_failed",
                    {"error_type": "RuntimeError", "message": "boom", "agent_name": "build"},
                    ts=1004.6,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        build = detail.agents[0]
        assert build.status == "failed"
        assert build.elapsed_seconds() == 4.5

    def test_restarted_agent_sums_cumulative_tokens_and_cost(self, tmp_path: Path) -> None:
        """A loop-back restart's later completion adds to, not overwrites,
        an earlier attempt's usage."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["reviewer"]),
                _event("agent_started", {"agent_name": "reviewer"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "reviewer", "elapsed": 5.0, "tokens": 10, "cost_usd": 0.001},
                    ts=1005.0,
                ),
                _event("agent_started", {"agent_name": "reviewer"}, ts=1010.0),
                _event(
                    "agent_completed",
                    {"agent_name": "reviewer", "elapsed": 4.0, "tokens": 20, "cost_usd": 0.002},
                    ts=1014.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        reviewer = detail.agents[0]
        assert reviewer.status == "completed"
        assert reviewer.tokens == 30
        assert reviewer.cost_usd == 0.003

    def test_nested_subworkflow_agent_does_not_corrupt_root_row(self, tmp_path: Path) -> None:
        """A nested agent sharing a root agent's name (subworkflow_path
        stamped, engine/workflow.py:582) must not corrupt the root row."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["researcher"]),
                _event("agent_started", {"agent_name": "researcher"}, ts=1000.0),
                # A nested sub-workflow happens to reuse the name
                # "researcher" for one of its own inner agents.
                _event(
                    "agent_started",
                    {"agent_name": "researcher", "subworkflow_path": ["subflow"]},
                    ts=1001.0,
                ),
                _event(
                    "agent_completed",
                    {
                        "agent_name": "researcher",
                        "elapsed": 1.0,
                        "tokens": 999,
                        "cost_usd": 9.99,
                        "subworkflow_path": ["subflow"],
                    },
                    ts=1002.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        researcher = detail.agents[0]
        # Still "running" (from the root's own, unstamped agent_started) --
        # the nested completion must not close it or contribute usage.
        assert researcher.status == "running"
        assert researcher.tokens is None
        assert researcher.cost_usd is None
        assert detail.current_step == "researcher"

    def test_non_llm_step_completes_via_its_own_event_not_agent_completed(
        self, tmp_path: Path
    ) -> None:
        """A script step's agent_started never gets agent_completed --
        script_completed must still mark it "completed", matching the list
        screen's current-step tracking (E6-T3)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["build"]),
                _event("agent_started", {"agent_name": "build", "agent_type": "script"}, ts=1000.0),
                _event("script_started", {"agent_name": "build"}, ts=1000.0),
                _event("script_completed", {"agent_name": "build", "exit_code": 0}, ts=1001.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        build = detail.agents[0]
        assert build.status == "completed"
        assert detail.current_step is None

    def test_restarted_agent_reflects_latest_attempt(self, tmp_path: Path) -> None:
        """An agent that completed once, then restarted (e.g. a route
        loop-back) and is now running again must show "running", not a
        stale "completed" from its first pass."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["reviewer"]),
                _event("agent_started", {"agent_name": "reviewer"}, ts=1000.0),
                _event(
                    "agent_completed",
                    {"agent_name": "reviewer", "elapsed": 5.0, "tokens": 10, "cost_usd": 0.001},
                    ts=1005.0,
                ),
                _event("agent_started", {"agent_name": "reviewer"}, ts=1010.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        reviewer = detail.agents[0]
        assert reviewer.status == "running"
        assert reviewer.elapsed_seconds(now=1010.0 + 4.0) == 4.0


class TestScanAgentDetailsPrefilterEquivalence:
    def test_scan_agent_details_prefilter_matches_an_unfiltered_scan(self, tmp_path: Path) -> None:
        """Mirrors `TestStreamEventLog.test_prefilter_matches_an_unfiltered_scan`
        for `_scan_agent_details`, which now also reads with
        `keep_types=_SUMMARY_EVENT_TYPES` (issue #485 review): every branch
        `_scan_agent_details` handles is a strict subset of
        `_SUMMARY_EVENT_TYPES`, so a filtered and an unfiltered scan must
        agree exactly."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "workflow_started",
                    {"name": "wf", "agents": [{"name": "a"}, {"name": "b"}, {"name": "c"}]},
                    ts=0.0,
                ),
                _event("agent_started", {"agent_name": "a"}, ts=1.0),
                _event("gate_presented", {"agent_name": "a", "prompt": "OK?"}, ts=2.0),
                _event("gate_resolved", {"agent_name": "a"}, ts=3.0),
                _event(
                    "agent_completed",
                    {
                        "agent_name": "a",
                        "tokens": 10,
                        "cost_usd": 0.01,
                        "elapsed": 5.0,
                        "billing_mode": "subscription",
                    },
                    ts=4.0,
                ),
                _event("agent_started", {"agent_name": "b"}, ts=5.0),
                _event("agent_failed", {"agent_name": "b", "elapsed": 1.0}, ts=6.0),
                _event("parallel_started", {"group_name": "fanout"}, ts=7.0),
                _event(
                    "parallel_agent_started",
                    {"group_name": "fanout", "agent_name": "c"},
                    ts=8.0,
                ),
                _event(
                    "parallel_agent_completed",
                    {
                        "group_name": "fanout",
                        "agent_name": "c",
                        "tokens": 3,
                        "elapsed": 1.0,
                        "billing_mode": "metered_api",
                    },
                    ts=9.0,
                ),
                _event("parallel_completed", {"group_name": "fanout"}),
                _event("for_each_started", {"group_name": "triage"}, ts=10.0),
                _event("for_each_completed", {"group_name": "triage"}),
                _event("script_completed", {"agent_name": "d"}),
                _event("script_failed", {"agent_name": "e"}),
                _event("workflow_failed", {"agent_name": "a"}),
            ],
        )

        filtered = _scan_agent_details(stream_event_log(path, keep_types=_SUMMARY_EVENT_TYPES))
        unfiltered = _scan_agent_details(stream_event_log(path))

        assert filtered == unfiltered
        assert [a.billing for a in filtered[2]] == [a.billing for a in unfiltered[2]]
        assert any(a.billing is not None for a in filtered[2])


class TestDeriveRunDetailGracefulDegradation:
    def test_missing_event_log_path_yields_empty_detail(self, tmp_path: Path) -> None:
        record = _make_record(tmp_path, event_log_path="")

        detail = derive_run_detail(record)

        assert detail.topology is None
        assert detail.agents == []
        assert detail.current_step is None

    def test_nonexistent_log_file_yields_empty_detail(self, tmp_path: Path) -> None:
        record = _make_record(
            tmp_path, event_log_path=str(tmp_path / "does-not-exist.events.jsonl")
        )

        detail = derive_run_detail(record)

        assert detail.topology is None
        assert detail.agents == []

    def test_no_workflow_started_yet_yields_empty_detail(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(tmp_path, event_log_path=str(path))

        detail = derive_run_detail(record)

        assert detail.topology is None
        assert detail.agents == []

    def test_identity_fields_pass_through(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        path.write_text("")
        record = _make_record(
            tmp_path, run_id="run-detail-1", workflow_name="detail-flow", event_log_path=str(path)
        )

        detail = derive_run_detail(record)

        assert detail.run_id == "run-detail-1"
        assert detail.workflow_name == "detail-flow"


class TestStaleGateClosing:
    """A gate must not latch on forever when no ``gate_resolved`` arrives.

    A ``questions`` node emitted only ``gate_presented`` until the engine was
    fixed to pair the two, and every log written before that fix still has
    the unpaired events in it -- so the summary has to close a gate the run
    has visibly moved past, not just one it was told about.
    """

    def test_gate_closes_when_a_later_step_starts(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event("agent_started", {"agent_name": "ask_questions"}),
                _event("gate_presented", {"agent_name": "ask_questions", "prompt": "Q?"}),
                # No gate_resolved -- the run simply moves on.
                _event("agent_started", {"agent_name": "planner"}),
            ],
        )
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.gate is None
        assert summary.status == "running"

    def test_gate_closes_when_its_own_agent_completes(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event("agent_started", {"agent_name": "ask_questions"}),
                _event("gate_presented", {"agent_name": "ask_questions", "prompt": "Q?"}),
                _event("agent_completed", {"agent_name": "ask_questions", "tokens": 10}),
            ],
        )
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.gate is None
        assert summary.status == "running"

    def test_an_open_gate_still_reads_as_open(self, tmp_path: Path) -> None:
        """The closing rules must not swallow a gate that is genuinely open --
        the presenting agent stays started while it waits."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event("agent_started", {"agent_name": "ask_questions"}),
                _event("gate_presented", {"agent_name": "ask_questions", "prompt": "Q?"}),
            ],
        )
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.gate is not None
        assert summary.gate.agent_name == "ask_questions"
        assert summary.status == "at-gate"

    def test_repeated_prompts_from_one_node_stay_open(self, tmp_path: Path) -> None:
        """A questions node presents repeatedly under one name; each new
        prompt replaces the last rather than closing the gate."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event("agent_started", {"agent_name": "ask_questions"}),
                _event("gate_presented", {"agent_name": "ask_questions", "prompt": "Q1?"}),
                _event("gate_presented", {"agent_name": "ask_questions", "prompt": "Q2?"}),
            ],
        )
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.gate is not None
        assert summary.gate.prompt == "Q2?"
        assert summary.status == "at-gate"

    def test_explicit_gate_resolved_still_closes(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event("agent_started", {"agent_name": "plan_approval"}),
                _event("gate_presented", {"agent_name": "plan_approval", "prompt": "OK?"}),
                _event("gate_resolved", {"agent_name": "plan_approval", "selected_option": "yes"}),
            ],
        )
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.gate is None
        assert summary.status == "running"


class TestConcurrentGateSummary:
    """RunSummary retains every open presentation while exposing the newest."""

    @pytest.mark.parametrize("context", [[], ["batch[0]"]], ids=["root", "nested"])
    def test_new_presentation_replaces_the_old_gate_at_the_same_path_and_agent(
        self, tmp_path: Path, context: list[str]
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        gate_data: dict[str, Any] = {"agent_name": "review"}
        if context:
            gate_data["subworkflow_path"] = context
        events = [
            _event("workflow_started", {"name": "root"}),
            _event("gate_presented", {**gate_data, "prompt_id": "review:1"}),
            _event("agent_started", gate_data),
            _event("gate_presented", {**gate_data, "prompt_id": "review:2"}),
        ]
        _write_jsonl(path, events)
        scan = _scan_events([json.loads(e) for e in events])
        assert len(scan.open_gates) == 1
        assert scan.gate is not None
        assert scan.gate.prompt_id == "review:2"
        events.append(_event("gate_resolved", {**gate_data, "prompt_id": "review:2"}))
        _write_jsonl(path, events)
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.status == "running"
        assert summary.gate is None
        assert _scan_events([json.loads(e) for e in events]).open_gates == []

    @pytest.mark.parametrize("raw_path", [[0], ["child", 0], "child", {"slot": "child"}])
    @pytest.mark.parametrize(
        "event_type", ["workflow_completed", "workflow_failed", "workflow_started", "run_continued"]
    )
    def test_malformed_nested_event_cannot_change_root_generation_or_gate(
        self, tmp_path: Path, raw_path: object, event_type: str
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"name": "root", "generation": 1}),
                _event("gate_presented", {"agent_name": "review", "prompt_id": "review:1"}),
                _event(
                    event_type,
                    {
                        "name": "malformed",
                        "generation": 2,
                        "subworkflow_path": raw_path,
                    },
                ),
            ],
        )

        summary = derive_run_summary(_make_record(tmp_path))

        assert summary.status == "at-gate"
        assert summary.gate is not None
        assert summary.gate.agent_name == "review"
        assert summary.gate.prompt_id == "review:1"
        assert summary.generation == 1
        assert summary.workflow_name == "root"

    def test_malformed_gate_events_cannot_replace_or_close_a_root_gate(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"name": "root"}),
                _event("gate_presented", {"agent_name": "review", "prompt_id": "review:1"}),
                _event(
                    "gate_presented",
                    {
                        "agent_name": "other",
                        "prompt_id": "other:1",
                        "subworkflow_path": [0],
                    },
                ),
                _event(
                    "gate_resolved",
                    {
                        "agent_name": "review",
                        "prompt_id": "review:1",
                        "subworkflow_path": ["child", 0],
                    },
                ),
            ],
        )

        summary = derive_run_summary(_make_record(tmp_path))

        assert summary.status == "at-gate"
        assert summary.gate is not None
        assert summary.gate.agent_name == "review"
        assert summary.gate.prompt_id == "review:1"

    @pytest.mark.parametrize("resolve_first", ["batch[0]", "batch[1]"])
    def test_resolving_one_gate_keeps_the_other_open(
        self, tmp_path: Path, resolve_first: str
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        presentations = [
            _event("workflow_started", {"workflow_name": "wf"}),
            _event(
                "gate_presented",
                {
                    "agent_name": "review",
                    "prompt_id": "shared-token",
                    "prompt": "First?",
                    "subworkflow_path": ["batch[0]"],
                },
            ),
            _event(
                "gate_presented",
                {
                    "agent_name": "review",
                    "prompt_id": "shared-token",
                    "prompt": "Second?",
                    "subworkflow_path": ["batch[1]"],
                },
            ),
        ]
        other = "batch[1]" if resolve_first == "batch[0]" else "batch[0]"
        first_resolution = _event(
            "gate_resolved",
            {
                "agent_name": "review",
                "prompt_id": "shared-token",
                "subworkflow_path": [resolve_first],
            },
        )
        _write_jsonl(path, [*presentations, first_resolution])

        summary = derive_run_summary(_make_record(tmp_path))

        assert summary.status == "at-gate"
        assert summary.gate is not None
        assert summary.gate.subworkflow_path == [other]
        assert summary.gate.prompt == ("Second?" if other == "batch[1]" else "First?")

        _write_jsonl(
            path,
            [
                *presentations,
                first_resolution,
                _event(
                    "gate_resolved",
                    {
                        "agent_name": "review",
                        "prompt_id": "shared-token",
                        "subworkflow_path": [other],
                    },
                ),
            ],
        )
        completed = derive_run_summary(_make_record(tmp_path))
        assert completed.gate is None
        assert completed.status == "running"

    @pytest.mark.parametrize("closing_type", ["subworkflow_completed", "subworkflow_failed"])
    @pytest.mark.parametrize("closing_slot", ["batch[0]", "batch[1]"])
    def test_parent_close_clears_only_its_child_slot(
        self, tmp_path: Path, closing_type: str, closing_slot: str
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event(
                    "gate_presented",
                    {
                        "agent_name": "review",
                        "prompt_id": "review:0",
                        "prompt": "First?",
                        "subworkflow_path": ["batch[0]"],
                    },
                ),
                _event(
                    "gate_presented",
                    {
                        "agent_name": "review",
                        "prompt_id": "review:1",
                        "prompt": "Second?",
                        "subworkflow_path": ["batch[1]"],
                    },
                ),
                _event(
                    closing_type,
                    {
                        "agent_name": "batch",
                        "parent_path": [],
                        "slot_key": closing_slot,
                    },
                ),
            ],
        )

        summary = derive_run_summary(_make_record(tmp_path))

        assert summary.status == "at-gate"
        assert summary.gate is not None
        sibling = "batch[1]" if closing_slot == "batch[0]" else "batch[0]"
        assert summary.gate.subworkflow_path == [sibling]


class TestQuestionsNodeCloses:
    """A `questions` node closes with `questions_completed`, not
    `agent_completed` -- so it showed as "running" for the rest of the run,
    visibly wrong once the workflow had moved on to the next step."""

    def test_questions_completed_closes_the_step(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "workflow_started",
                    {"workflow_name": "wf", "agents": [{"name": "ask", "type": "questions"}]},
                ),
                _event("agent_started", {"agent_name": "ask"}),
                _event("questions_completed", {"agent_name": "ask", "outcome": "completed"}),
            ],
        )
        detail = derive_run_detail(_make_record(tmp_path))
        statuses = {a.name: a.status for a in detail.agents}
        assert statuses.get("ask") == "completed"

    def test_is_at_gate_before_it_completes(self, tmp_path: Path) -> None:
        """An unanswered question is *waiting on a person*, which is a
        sharper statement than "running" and the only one the run-detail
        screen makes now that it no longer repeats the gate prompt."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "workflow_started",
                    {"workflow_name": "wf", "agents": [{"name": "ask", "type": "questions"}]},
                ),
                _event("agent_started", {"agent_name": "ask"}),
                _event("gate_presented", {"agent_name": "ask", "prompt": "Q?"}),
            ],
        )
        detail = derive_run_detail(_make_record(tmp_path))
        statuses = {a.name: a.status for a in detail.agents}
        assert statuses.get("ask") == "at-gate"

    def test_it_also_closes_the_current_step(self, tmp_path: Path) -> None:
        """The Runs screen's current-step tracking reads the same set."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"workflow_name": "wf"}),
                _event("agent_started", {"agent_name": "ask"}),
                _event("questions_completed", {"agent_name": "ask"}),
            ],
        )
        summary = derive_run_summary(_make_record(tmp_path))
        assert summary.current_step is None


class TestDeclaredWorkflowName:
    """A repo that stores each workflow as `<name>/workflow.yaml` made every
    run show up as "workflow" on the Runs screen, while History (which reads
    the log filename) showed the real name."""

    def test_declared_name_wins_over_the_file_stem(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_event("workflow_started", {"name": "ship"})])
        summary = derive_run_summary(_make_record(tmp_path, workflow_name="workflow"))
        assert summary.workflow_name == "ship"

    def test_falls_back_to_the_record_when_undeclared(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_event("agent_started", {"agent_name": "a"})])
        summary = derive_run_summary(_make_record(tmp_path, workflow_name="from-record"))
        assert summary.workflow_name == "from-record"


class TestTopologySurvivesALongLog:
    """`workflow_started` is the log's first event; before issue #485, on
    any run long enough to outgrow the (now-removed) tail window it was
    the one event guaranteed to be outside it, so the step list
    disappeared exactly when a run got interesting enough to want it.
    There is no window to outgrow now -- `stream_event_log` is uncapped."""

    def test_topology_survives_a_log_far_larger_than_the_old_tail_window(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        lines = [
            _event(
                "workflow_started",
                {"name": "wf", "agents": [{"name": "first", "type": "agent"}]},
            )
        ]
        # Push the log well past the old (now-removed) 512 KiB tail window.
        lines += [
            _event("agent_message", {"agent_name": "a", "content": "x" * 2000}) for _ in range(500)
        ]
        _write_jsonl(path, lines)
        assert path.stat().st_size > 512 * 1024

        summary = derive_run_summary(_make_record(tmp_path))

        assert summary.topology is not None
        assert [a.name for a in summary.topology.agents] == ["first"]


# ---------------------------------------------------------------------------
# Issue #485 regression: current step / tokens / cost survive a log whose
# most recent agent_started sits far beyond the old 512 KiB tail window.
# ---------------------------------------------------------------------------


class TestIssue485CurrentStepTokensCostSurviveALongLog:
    def test_current_step_tokens_cost_and_topology_all_populated(self, tmp_path: Path) -> None:
        """The screenshot, reduced: a run whose most recent `agent_started`
        is padded well beyond the old bounded tail window used to report
        `current_step=None`, `total_tokens=0` -- and no topology, since the
        run was long enough for the old head-recovery path to matter too.
        None of that is bounded any more."""
        path = tmp_path / "run.events.jsonl"
        lines = [
            _event(
                "workflow_started",
                {"name": "implement", "agents": [{"name": "epic_reviewer", "type": "agent"}]},
            ),
            _event(
                "agent_completed",
                {"agent_name": "earlier", "tokens": 537_391_756, "cost_usd": 175.14},
            ),
        ]
        # Pad the log with realistic in-between activity -- tool calls and
        # message chunks -- until it is comfortably past the old 512 KiB
        # tail window, mirroring the real log that produced the issue.
        padding = [
            _event("agent_tool_start", {"agent_name": "epic_reviewer", "tool_name": "read"}),
            _event("agent_message", {"agent_name": "epic_reviewer", "content": "working..." * 50}),
        ]
        while sum(len(line) for line in lines) < 600 * 1024:
            lines.extend(padding)
        lines.append(_event("agent_started", {"agent_name": "epic_reviewer"}))
        _write_jsonl(path, lines)
        assert path.stat().st_size > 512 * 1024
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step == "epic_reviewer"
        assert summary.total_tokens == 537_391_756
        assert summary.total_cost_usd == pytest.approx(175.14)
        assert summary.topology is not None
        assert [a.name for a in summary.topology.agents] == ["epic_reviewer"]
        assert summary.status == "running"


# ---------------------------------------------------------------------------
# Resumed runs: generation-aware reset (issue #485, Q1/Q2)
# ---------------------------------------------------------------------------


class TestResumedRunGenerations:
    def test_status_resets_but_totals_accumulate_across_generations(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event(
                    "workflow_started",
                    {
                        "name": "wf",
                        "agents": [{"name": "a", "type": "agent"}],
                        "system": {"cwd": "/tmp/first"},
                        "inputs": {"question": "first"},
                    },
                    ts=1000.0,
                ),
                _event("agent_started", {"agent_name": "a"}, ts=1001.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "tokens": 100, "cost_usd": 0.01},
                    ts=1002.0,
                ),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1003.0),
                _event(
                    "workflow_started",
                    {
                        "name": "wf",
                        "agents": [{"name": "b", "type": "agent"}],
                        "system": {"cwd": "/tmp/second"},
                        "inputs": {"question": "second"},
                    },
                    ts=2000.0,
                ),
                _event("agent_started", {"agent_name": "b"}, ts=2001.0),
                _event(
                    "agent_completed",
                    {"agent_name": "c", "tokens": 50, "cost_usd": 0.02},
                    ts=2002.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        # Status/current-step reflect the *current* (resumed) generation --
        # not the dead one's "failed" outcome (issue #485).
        assert summary.status == "running"
        assert summary.current_step == "b"
        # Totals are a lifetime sum across every generation (Q1) -- the
        # first generation's usage is not lost on resume, AND the second
        # generation's own usage is added on top of it (a bug that
        # preserved the first generation's total but stopped accumulating
        # thereafter would satisfy a `total_tokens == 100`-only assertion).
        assert summary.total_tokens == 150
        assert summary.total_cost_usd == pytest.approx(0.03)
        assert summary.unpriced_agent_count == 0
        # Topology/cwd/inputs come from the *second* workflow_started
        # (differing agent lists prove which one won).
        assert summary.topology is not None
        assert [a.name for a in summary.topology.agents] == ["b"]
        assert summary.cwd == "/tmp/second"
        assert summary.inputs == {"question": "second"}

    def test_an_unresolved_gate_from_a_dead_generation_does_not_survive_a_resume(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"name": "wf"}, ts=1000.0),
                _event("agent_started", {"agent_name": "ask"}, ts=1001.0),
                _event("gate_presented", {"agent_name": "ask", "prompt": "OK?"}, ts=1002.0),
                # The process died with the gate still open -- no
                # gate_resolved, no workflow_failed even. A resume still
                # writes a fresh workflow_started.
                _event("workflow_started", {"name": "wf"}, ts=2000.0),
                _event("agent_started", {"agent_name": "next"}, ts=2001.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.gate is None
        assert summary.status == "running"
        assert summary.current_step == "next"

    def test_open_steps_from_a_dead_generation_do_not_survive_a_resume(
        self, tmp_path: Path
    ) -> None:
        """An open parallel group from a dead generation must not leak
        into the resumed generation's current-step tracking."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"name": "wf"}, ts=1000.0),
                _event("parallel_started", {"group_name": "fanout"}, ts=1001.0),
                _event("workflow_failed", {"error_type": "ValueError"}, ts=1002.0),
                _event("workflow_started", {"name": "wf"}, ts=2000.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.current_step is None
        assert summary.status == "running"

    def test_run_detail_does_not_report_a_dead_generations_open_gate(self, tmp_path: Path) -> None:
        """`derive_run_detail` (the run-detail screen) must reset the same
        way `derive_run_summary` (the Runs screen) already does at a resume
        boundary -- otherwise the two screens disagree about the same run:
        Runs correctly says "running, nothing open" while run-detail keeps
        reporting the dead generation's step as still at-gate, with an
        elapsed clock spanning the idle gap (issue #485)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["a"]),
                _event("agent_started", {"agent_name": "a"}, ts=101.0),
                _event("gate_presented", {"agent_name": "a", "prompt": "OK?"}, ts=102.0),
                # Generation 1 dies with the gate still open -- no
                # gate_resolved, no workflow_failed. A resume still writes a
                # fresh workflow_started.
                _workflow_started_event(["a"], ts=5000.0),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)
        detail = derive_run_detail(record)

        assert summary.status == "running"
        assert summary.current_step is None
        assert summary.gate is None

        assert detail.current_step is None
        assert [a.name for a in detail.agents] == ["a"]
        row = detail.agents[0]
        assert row.status != "at-gate"
        assert row.status != "running"

    def test_a_nested_subworkflow_start_is_not_a_resume_boundary(self, tmp_path: Path) -> None:
        """A nested sub-workflow's own `workflow_started` (`subworkflow_path`
        stamped) must not be mistaken for a root resume boundary -- both
        `_scan_events` (the Runs screen) and `_scan_agent_details` (the
        run-detail screen) guard against this, and this PR widened what
        their failure would cost: `_scan_events` now resets
        status/gate/open_steps at every `workflow_started` it sees, and
        `_scan_agent_details` now also resets topology, so an unguarded
        nested start would wipe out the root generation's real state."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["a"]),
                _event("agent_started", {"agent_name": "a"}, ts=1001.0),
                _event("gate_presented", {"agent_name": "a", "prompt": "OK?"}, ts=1002.0),
                # A nested sub-workflow starts (and completes) while the
                # root is still sitting at its gate.
                _event(
                    "workflow_started",
                    {"name": "sub", "agents": [{"name": "z"}], "subworkflow_path": ["sub"]},
                    ts=1003.0,
                ),
                _event(
                    "workflow_completed",
                    {"subworkflow_path": ["sub"]},
                    ts=1004.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)
        detail = derive_run_detail(record)

        assert summary.status == "at-gate"
        assert summary.gate is not None
        assert summary.current_step == "a"

        assert detail.current_step == "a"
        assert [a.name for a in detail.agents] == ["a"]


# ---------------------------------------------------------------------------
# Continue-as-new generations (issue #669)
# ---------------------------------------------------------------------------


def _continued_run_log(path: Path) -> None:
    """Generation 1 runs `plan` and gates `review`; generation 2 is running `plan` again."""
    _write_jsonl(
        path,
        [
            _event(
                "workflow_started",
                {
                    "name": "wf",
                    "entry_point": "plan",
                    "agents": [{"name": "plan"}, {"name": "review"}],
                    "inputs": {"topic": "first"},
                    "generation": 1,
                },
                ts=100.0,
            ),
            _event("agent_started", {"agent_name": "plan", "generation": 1}, ts=101.0),
            _event("agent_message", {"agent_name": "plan", "content": "old", "generation": 1}),
            _event(
                "agent_completed",
                {
                    "agent_name": "plan",
                    "tokens": 100,
                    "cost_usd": 0.5,
                    "output": {"v": 1},
                    "elapsed": 1.0,
                    "generation": 1,
                },
                ts=102.0,
            ),
            _event("agent_started", {"agent_name": "review", "generation": 1}, ts=103.0),
            _event(
                "gate_presented",
                {"agent_name": "review", "prompt": "OK?", "generation": 1},
                ts=104.0,
            ),
            _event(
                "run_continued",
                {
                    "generation": 2,
                    "previous_generation": 1,
                    "from_agent": "review",
                    "entry_point": "plan",
                    "carried_inputs": ["topic"],
                    "lifetime_usage": {"total_tokens": 100, "cost_usd": 0.5},
                },
                ts=110.0,
            ),
            _event("agent_started", {"agent_name": "plan", "generation": 2}, ts=111.0),
        ],
    )


class TestContinuedRunGenerations:
    def test_summary_resets_status_gate_and_steps_but_keeps_topology_and_usage(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _continued_run_log(path)
        record = _make_record(tmp_path, event_log_path=str(path))

        summary = derive_run_summary(record)

        assert summary.generation == 2
        assert summary.status == "running"
        assert summary.gate is None
        assert summary.current_step == "plan"
        assert summary.current_step_started_at == 111.0
        assert summary.topology is not None
        assert [a.name for a in summary.topology.agents] == ["plan", "review"]
        assert summary.inputs == {"topic": "first"}
        # The marker's lifetime totals are not added to the completions already summed.
        assert summary.total_tokens == 100
        assert summary.total_cost_usd == pytest.approx(0.5)

    def test_marker_after_an_open_gate_with_no_further_events_is_running(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["a"], ts=1.0),
                _event("agent_started", {"agent_name": "a"}, ts=2.0),
                _event("gate_presented", {"agent_name": "a", "prompt": "OK?"}, ts=3.0),
                _event("run_continued", {"generation": 2}, ts=4.0),
            ],
        )

        summary = derive_run_summary(_make_record(tmp_path, event_log_path=str(path)))

        assert summary.status == "running"
        assert summary.gate is None
        assert summary.current_step is None

    def test_run_detail_shows_the_latest_generation_with_lifetime_usage(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _continued_run_log(path)

        detail = derive_run_detail(_make_record(tmp_path, event_log_path=str(path)))

        assert detail.current_step == "plan"
        plan, review = detail.agents
        assert plan.status == "running"
        assert plan.started_at == 111.0
        assert plan.tokens == 100
        # `review` was gated in generation 1; generation 2 has not reached it.
        assert review.status == "pending"
        assert review.tokens is None

    def test_a_completed_step_reads_pending_with_lifetime_usage_after_continuing(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["a"], ts=1.0),
                _event("agent_started", {"agent_name": "a"}, ts=2.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "tokens": 7, "cost_usd": 0.07, "elapsed": 1.0},
                    ts=3.0,
                ),
                _event("run_continued", {"generation": 2}, ts=4.0),
            ],
        )

        [row] = derive_run_detail(_make_record(tmp_path, event_log_path=str(path))).agents

        assert row.status == "pending"
        assert row.tokens == 7
        assert row.cost_usd == pytest.approx(0.07)

    def test_step_detail_drops_the_previous_generations_prompt_output_and_activity(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "run.events.jsonl"
        _continued_run_log(path)
        record = _make_record(tmp_path, event_log_path=str(path))

        plan = derive_step_detail(record, "plan")
        review = derive_step_detail(record, "review")

        assert plan.status == "running"
        assert plan.output is None
        assert plan.activity == []
        assert review.status == "pending"

    def test_run_detail_prefilter_matches_an_unfiltered_scan(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _continued_run_log(path)

        filtered = _scan_agent_details(stream_event_log(path, keep_types=_SUMMARY_EVENT_TYPES))
        unfiltered = _scan_agent_details(stream_event_log(path))

        assert filtered == unfiltered
        assert _scan_events(
            stream_event_log(path, keep_types=_SUMMARY_EVENT_TYPES)
        ) == _scan_events(stream_event_log(path))

    def test_a_legacy_log_has_no_generation(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(path, [_workflow_started_event(["a"], ts=1.0)])

        summary = derive_run_summary(_make_record(tmp_path, event_log_path=str(path)))

        assert summary.generation is None


# ---------------------------------------------------------------------------
# Single-pass consumption (mirrors fleet.history's identical issue-#436 test)
# ---------------------------------------------------------------------------


class TestScanEventsAcceptsAOneShotIterator:
    def test_scan_events_consumes_a_one_shot_generator_exactly_once(self) -> None:
        consumed = 0

        def _events() -> Any:
            nonlocal consumed
            for evt in (
                {"type": "workflow_started", "timestamp": 1000.0, "data": {"name": "wf"}},
                {
                    "type": "agent_started",
                    "timestamp": 1001.0,
                    "data": {"agent_name": "a"},
                },
                {
                    "type": "agent_completed",
                    "timestamp": 1002.0,
                    "data": {"agent_name": "a", "tokens": 10, "cost_usd": 0.01},
                },
            ):
                consumed += 1
                yield evt

        scan = _scan_events(_events())

        assert consumed == 3
        assert scan.workflow_name == "wf"
        assert scan.total_tokens == 10
        assert scan.total_cost_usd == pytest.approx(0.01)


# ---------------------------------------------------------------------------
# derive_step_detail: a mid-stream OSError must not surface a partial scan
# ---------------------------------------------------------------------------


class TestDeriveStepDetailMidStreamReadFailure:
    def test_an_os_error_after_a_completed_step_does_not_report_partial_state(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """On `main`, `derive_step_detail` read the whole log in one shot
        (`read_event_log_full`), so an I/O failure was structurally
        all-or-nothing. Streaming introduced a `try` around the
        consumption loop whose locals (`status`, `output`, `activity`)
        survive an exception raised mid-iteration -- a step that actually
        completed with output must not render as `status="running"`,
        `output=None` just because the stream failed partway through
        something unrelated afterwards (issue #485 regression)."""
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _workflow_started_event(["a"]),
                _event("agent_started", {"agent_name": "a"}, ts=1001.0),
                _event(
                    "agent_completed",
                    {"agent_name": "a", "output": {"answer": "done"}},
                    ts=1002.0,
                ),
            ],
        )
        record = _make_record(tmp_path, event_log_path=str(path))

        real_stream = summary_module.stream_event_log

        def _flaky_stream(*args: Any, **kwargs: Any) -> Any:
            events = list(real_stream(*args, **kwargs))

            def _generator() -> Any:
                yield from events
                raise OSError("simulated mid-stream I/O failure")

            return _generator()

        monkeypatch.setattr(summary_module, "stream_event_log", _flaky_stream)

        detail = derive_step_detail(record, "a")

        # The pristine, pre-scan defaults -- never a scan that completed
        # (correctly deriving status="completed"/output={"answer": "done"})
        # but was discarded partway through being assigned.
        assert detail.status == "pending"
        assert detail.prompt is None
        assert detail.output is None
        assert detail.activity == []


# ---------------------------------------------------------------------------
# Billing provenance counters: one breakdown counter beside each cost/token total,
# incremented by the same predicate and on the same branches as the total it describes.
# ---------------------------------------------------------------------------


def _completion(
    etype: str,
    name: str = "a",
    *,
    mode: object = "subscription",
    tokens: object = 100,
    cost: object = 0.01,
    **extra: object,
) -> str:
    """A completion event; a ``mode`` of ``...`` omits ``billing_mode`` (a legacy log)."""
    data: dict[str, Any] = {"agent_name": name, "elapsed": 1.0, **extra}
    if tokens is not ...:
        data["tokens"] = tokens
    if cost is not ...:
        data["cost_usd"] = cost
    if mode is not ...:
        data["billing_mode"] = mode
    return _event(etype, data)


def _summary_for(tmp_path: Path, lines: list[str]) -> RunSummary:
    path = tmp_path / "run.events.jsonl"
    _write_jsonl(path, lines)
    return derive_run_summary(_make_record(tmp_path, event_log_path=str(path)))


def _counts(summary: RunSummary) -> dict[str, int]:
    return dict(summary.billing.breakdown) if summary.billing is not None else {}


def _child_completion(
    name: str = "child",
    *,
    tokens: object = 100,
    cost: object = 0.02,
    unpriced: object = 0,
    billing: object = ...,
    **extra: object,
) -> str:
    data: dict[str, Any] = {
        "agent_name": name,
        "parent_path": [],
        "slot_key": name,
        "tokens": tokens,
        "cost_usd": cost,
        "unpriced_agent_count": unpriced,
        **extra,
    }
    if billing is not ...:
        data["billing"] = billing
    return _event("subworkflow_completed", data)


class TestSubworkflowUsageInRunSummary:
    def test_legacy_child_completion_without_usage_still_just_closes_step(
        self, tmp_path: Path
    ) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("agent_started", {"agent_name": "child"}, ts=1.0),
                _event("subworkflow_completed", {"agent_name": "child"}, ts=2.0),
            ],
        )
        assert summary.current_step is None
        assert summary.total_tokens == 0
        assert summary.total_cost_usd is None
        assert summary.unpriced_agent_count == 0
        assert summary.billing is None

    def test_child_only_usage_is_visible_at_the_root(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("workflow_started", {"name": "parent"}),
                _completion(
                    "agent_completed",
                    "inside",
                    tokens=100,
                    cost=0.02,
                    subworkflow_path=["child"],
                ),
                _child_completion(
                    tokens=100,
                    cost=0.02,
                    billing={"state": "subscription", "breakdown": {"subscription": 2}},
                ),
                _event("workflow_completed", {}),
            ],
        )
        assert summary.status == "completed"
        assert summary.total_tokens == 100
        assert summary.total_cost_usd == pytest.approx(0.02)
        assert summary.unpriced_agent_count == 0
        assert _counts(summary) == {"subscription": 2}

    def test_root_and_nested_usage_do_not_double_count_or_collide(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("workflow_started", {"name": "parent"}),
                _completion("agent_completed", "child", tokens=10, cost=0.01, mode="metered_api"),
                _event("workflow_started", {"name": "nested", "subworkflow_path": ["child"]}),
                _completion(
                    "agent_completed",
                    "child",
                    tokens=40,
                    cost=0.04,
                    mode="subscription",
                    subworkflow_path=["child"],
                ),
                _child_completion(
                    "grandchild",
                    tokens=40,
                    cost=0.04,
                    billing={"state": "subscription", "breakdown": {"subscription": 1}},
                    subworkflow_path=["child"],
                ),
                _event(
                    "workflow_failed",
                    {"subworkflow_path": ["child"], "agent_name": "child"},
                ),
                _child_completion(
                    tokens=40,
                    cost=0.04,
                    billing={
                        "state": "mixed",
                        "breakdown": {"subscription": 1, "unknown": 1},
                    },
                ),
            ],
        )
        assert summary.status == "running"
        assert summary.workflow_name == "parent"
        assert summary.total_tokens == 50
        assert summary.total_cost_usd == pytest.approx(0.05)
        assert _counts(summary) == {"metered_api": 1, "subscription": 1, "unknown": 1}

    def test_repeated_child_calls_and_resume_accumulate_once_each(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("workflow_started", {"name": "parent"}, ts=1.0),
                _child_completion(
                    tokens=10,
                    cost=0.01,
                    billing={"state": "subscription", "breakdown": {"subscription": 1}},
                ),
                _child_completion(
                    tokens=20,
                    cost=0.02,
                    billing={"state": "metered_api", "breakdown": {"metered_api": 2}},
                ),
                _event("workflow_failed", {}, ts=2.0),
                _event("workflow_started", {"name": "parent"}, ts=3.0),
                _child_completion(
                    tokens=30,
                    cost=None,
                    unpriced=2,
                    billing={"state": "unknown", "breakdown": {"unknown": 2}},
                ),
            ],
        )
        assert summary.status == "running"
        assert summary.total_tokens == 60
        assert summary.total_cost_usd == pytest.approx(0.03)
        assert summary.unpriced_agent_count == 2
        assert _counts(summary) == {"subscription": 1, "metered_api": 2, "unknown": 2}

    @pytest.mark.parametrize("cost", [None, float("inf")])
    def test_explicit_zero_does_not_hide_missing_child_price(
        self, tmp_path: Path, cost: object
    ) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", "parent", tokens=10, cost=0.01),
                _child_completion(tokens=20, cost=cost, unpriced=0),
            ],
        )
        assert summary.total_cost_usd == pytest.approx(0.01)
        assert summary.unpriced_agent_count == 1

    @pytest.mark.parametrize("execution_count,expected", [(2, 2), (0, 1), (True, 1), (..., 1)])
    def test_unstated_child_execution_multiplicity(
        self, tmp_path: Path, execution_count: object, expected: int
    ) -> None:
        extras = {} if execution_count is ... else {"execution_count": execution_count}
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", "parent", tokens=10, cost=0.01),
                _child_completion(tokens=20, cost=None, unpriced=2, **extras),
            ],
        )
        assert _counts(summary) == {"subscription": 1, "unstated": expected}

    def test_partially_priced_child_keeps_unpriced_count_and_aggregate(
        self, tmp_path: Path
    ) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _child_completion(
                    tokens=50,
                    cost=0.03,
                    unpriced=2,
                    billing={
                        "state": "mixed",
                        "breakdown": {"subscription": 1, "unstated": 2},
                    },
                )
            ],
        )
        assert summary.total_tokens == 50
        assert summary.total_cost_usd == pytest.approx(0.03)
        assert summary.unpriced_agent_count == 2
        assert _counts(summary) == {"subscription": 1, "unstated": 2}

    def test_malformed_aggregate_ignores_envelope_billing_mode(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _child_completion(
                    tokens=10,
                    cost=0.01,
                    billing={"breakdown": {"subscription": True}},
                    billing_mode="subscription",
                )
            ],
        )
        assert _counts(summary) == {"unstated": 1}

    @pytest.mark.parametrize(
        (
            "tokens",
            "cost",
            "unpriced",
            "billing",
            "expected_tokens",
            "expected_cost",
            "expected_unpriced",
            "expected_billing",
        ),
        [
            (True, False, True, {"breakdown": {"subscription": 1}}, 0, None, 0, {}),
            ("50", float("nan"), -1, "subscription", 0, None, 0, {}),
            (10, None, "two", ["subscription"], 10, None, 1, {"unstated": 1}),
            (10, 0.01, 2.5, {"breakdown": {"subscription": True}}, 10, 0.01, 0, {"unstated": 1}),
            (10, 0.01, 0, {"breakdown": {"subscription": 2}}, 10, 0.01, 0, {"subscription": 2}),
        ],
    )
    def test_malformed_child_fields_are_bounded_and_do_not_corrupt_other_usage(
        self,
        tmp_path: Path,
        tokens: object,
        cost: object,
        unpriced: object,
        billing: object,
        expected_tokens: int,
        expected_cost: float | None,
        expected_unpriced: int,
        expected_billing: dict[str, int],
    ) -> None:
        summary = _summary_for(
            tmp_path,
            [_child_completion(tokens=tokens, cost=cost, unpriced=unpriced, billing=billing)],
        )
        assert summary.total_tokens == expected_tokens
        assert summary.total_cost_usd == expected_cost
        assert summary.unpriced_agent_count == expected_unpriced
        assert _counts(summary) == expected_billing

    def test_for_each_child_envelopes_count_once_per_item(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("for_each_started", {"group_name": "jobs"}, ts=1.0),
                _child_completion(
                    "jobs",
                    tokens=20,
                    cost=0.01,
                    item_key="a",
                    iteration=1,
                    slot_key="jobs[a]",
                    billing={"state": "subscription", "breakdown": {"subscription": 1}},
                ),
                _event(
                    "for_each_item_completed",
                    {"group_name": "jobs", "item_key": "a", "tokens": 20, "cost_usd": 0.01},
                ),
                _child_completion(
                    "jobs",
                    tokens=30,
                    cost=None,
                    unpriced=1,
                    item_key="b",
                    iteration=2,
                    slot_key="jobs[b]",
                    billing={"state": "metered_api", "breakdown": {"metered_api": 1}},
                ),
                _event("for_each_completed", {"group_name": "jobs", "tokens": 50}),
            ],
        )
        assert summary.total_tokens == 50
        assert summary.total_cost_usd == pytest.approx(0.01)
        assert summary.unpriced_agent_count == 1
        assert _counts(summary) == {"subscription": 1, "metered_api": 1}
        assert summary.current_step is None

    def test_single_pass_scanner_counts_child_aggregate(self) -> None:
        events = [
            json.loads(_event("workflow_started", {"name": "parent"})),
            json.loads(
                _child_completion(
                    tokens=12,
                    cost=0.03,
                    billing={"state": "mixed", "breakdown": {"subscription": 1, "unknown": 2}},
                )
            ),
        ]
        consumed = 0

        def one_shot() -> Any:
            nonlocal consumed
            for event in events:
                consumed += 1
                yield event

        scan = _scan_events(one_shot())
        assert consumed == len(events)
        assert scan.total_tokens == 12
        assert scan.total_cost_usd == pytest.approx(0.03)
        assert dict(scan.billing.breakdown) == {"subscription": 1, "unknown": 2}

    def test_prefilter_keeps_usage_bearing_child_completion(self, tmp_path: Path) -> None:
        path = tmp_path / "run.events.jsonl"
        _write_jsonl(
            path,
            [
                _event("workflow_started", {"name": "parent"}),
                _event("agent_message", {"content": "ignored"}),
                _child_completion(
                    tokens=25,
                    cost=0.04,
                    unpriced=1,
                    billing={
                        "state": "mixed",
                        "breakdown": {"metered_api": 1, "unknown": 1},
                    },
                ),
                _event("workflow_completed", {}),
            ],
        )
        assert "subworkflow_completed" in _SUMMARY_EVENT_TYPES
        filtered = _scan_events(stream_event_log(path, keep_types=_SUMMARY_EVENT_TYPES))
        unfiltered = _scan_events(stream_event_log(path))
        assert filtered == unfiltered
        assert filtered.total_tokens == 25
        assert filtered.total_cost_usd == pytest.approx(0.04)
        assert filtered.unpriced_agent_count == 1
        assert dict(filtered.billing.breakdown) == {"metered_api": 1, "unknown": 1}


class TestFleetBillingCounters:
    """``_scan_events``: the Runs cell / summary bar / MCP basis."""

    def test_runs_billing_counts_agent_completed(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [_completion("agent_completed", "a"), _completion("agent_completed", "b")],
        )
        assert _counts(summary) == {"subscription": 2}

    def test_runs_billing_counts_parallel_agent_completed(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("parallel_agent_completed", "a", mode="metered_api"),
                _completion("parallel_agent_completed", "b", mode="metered_api"),
            ],
        )
        assert _counts(summary) == {"metered_api": 2}

    def test_runs_billing_mixed_counts_are_exact(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", "a", mode="subscription"),
                _completion("agent_completed", "b", mode="subscription"),
                _completion("parallel_agent_completed", "c", mode="metered_api"),
                _completion("parallel_agent_completed", "d", mode="unknown"),
            ],
        )
        assert _counts(summary) == {"subscription": 2, "metered_api": 1, "unknown": 1}
        assert summary.billing is not None and summary.billing.state == "mixed"

    @pytest.mark.parametrize(
        ("tokens", "cost", "counted", "total_cost", "unpriced"),
        [
            (100, 0.01, True, 0.01, 0),  # priced
            (100, None, True, None, 1),  # unpriced execution
            (0, 0.0, False, 0.0, 0),  # a $0.00 zero-token member: sums 0.0, is not an execution
            (0, None, False, None, 0),
            (None, 0.5, True, 0.5, 0),  # hand-written log: a cost with no tokens
            (None, None, False, None, 0),
            (float("nan"), None, False, None, 0),  # non-finite is ignored, like the cost
            (float("inf"), float("nan"), False, None, 0),
            # bool is a subclass of int, but True/False are not token counts or dollars:
            # _finite_float rejects them, so they neither sum nor count as an execution.
            (True, None, False, None, 0),
            (False, None, False, None, 0),
            (None, True, False, None, 0),
            (None, False, False, None, 0),
            (True, True, False, None, 0),
            (100, True, True, None, 1),  # real tokens, boolean cost: an unpriced execution
            (100, False, True, None, 1),
            (True, 0.5, True, 0.5, 0),  # boolean tokens ignored; the real cost still contributes
        ],
    )
    def test_runs_billing_uses_the_same_predicate_as_cost(
        self,
        tmp_path: Path,
        tokens: object,
        cost: object,
        counted: bool,
        total_cost: float | None,
        unpriced: int,
    ) -> None:
        summary = _summary_for(
            tmp_path,
            [_completion("agent_completed", tokens=tokens, cost=cost, mode="subscription")],
        )
        # The counter and the figures it labels are asserted together so they cannot diverge.
        assert summary.total_cost_usd == total_cost
        assert summary.unpriced_agent_count == unpriced
        assert _counts(summary) == ({"subscription": 1} if counted else {})
        assert (summary.billing is not None) is counted

    def test_runs_billing_zero_usage_parallel_member_not_counted(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("parallel_agent_completed", "llm", mode="subscription"),
                # A ``set`` / ``mcp`` member: no usage row, no provenance.
                _completion("parallel_agent_completed", "tagger", mode=..., tokens=0, cost=0.0),
            ],
        )
        assert _counts(summary) == {"subscription": 1}
        assert summary.billing is not None and summary.billing.state == "subscription"

    def test_runs_billing_counts_unpriced_executions(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", "a", mode="subscription", cost=None),
                _completion("agent_completed", "b", mode="subscription", cost=0.02),
            ],
        )
        assert summary.unpriced_agent_count == 1
        assert _counts(summary) == {"subscription": 2}

    def test_runs_billing_total_equals_contributing_events(self, tmp_path: Path) -> None:
        events = [
            _completion("agent_completed", "a", mode="subscription"),
            _completion("agent_completed", "b", mode=..., cost=None),
            _completion("parallel_agent_completed", "c", mode="unknown", cost=None),
            _completion("parallel_agent_completed", "d", mode=..., tokens=0, cost=0.0),
            _completion("agent_completed", "e", mode="metered_api", tokens=0, cost=None),
        ]
        summary = _summary_for(tmp_path, events)
        assert summary.billing is not None
        assert summary.billing.total == 3  # a, b, c: the executions that consumed tokens

    def test_runs_billing_legacy_events_are_unstated(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", mode=...),
                _completion("agent_completed", "b", mode=...),
            ],
        )
        assert _counts(summary) == {"unstated": 2}
        assert summary.billing is not None
        assert summary.billing.to_wire() is None
        from conductor.billing import cell_label

        assert cell_label(summary.billing) is None

    def test_runs_billing_subscription_plus_legacy_is_mixed(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [_completion("agent_completed", "a"), _completion("agent_completed", "b", mode=...)],
        )
        assert _counts(summary) == {"subscription": 1, "unstated": 1}
        assert summary.billing is not None and summary.billing.state == "mixed"

    def test_runs_billing_null_is_unstated(self, tmp_path: Path) -> None:
        summary = _summary_for(tmp_path, [_completion("agent_completed", mode=None)])
        assert _counts(summary) == {"unstated": 1}

    def test_runs_billing_unrecognized_string_is_unknown(self, tmp_path: Path) -> None:
        summary = _summary_for(tmp_path, [_completion("agent_completed", mode="bedrock")])
        assert _counts(summary) == {"unknown": 1}

    @pytest.mark.parametrize("mode", [7, 1.5, True, ["subscription"], {"mode": "subscription"}])
    def test_runs_billing_non_string_is_unstated(self, tmp_path: Path, mode: object) -> None:
        summary = _summary_for(tmp_path, [_completion("agent_completed", mode=mode)])
        assert _counts(summary) == {"unstated": 1}

    def test_runs_billing_none_when_no_contributing_event(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("agent_started", {"agent_name": "a"}),
                _completion("agent_completed", mode="subscription", tokens=0, cost=None),
            ],
        )
        assert summary.billing is None

    def test_runs_billing_skips_nested_subworkflow_events(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", "root", mode="metered_api"),
                _completion(
                    "agent_completed", "nested", mode="subscription", subworkflow_path=["child"]
                ),
            ],
        )
        assert _counts(summary) == {"metered_api": 1}
        assert summary.total_tokens == 100  # the nested tokens are skipped too

    def test_runs_billing_accumulates_across_generations(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _event("workflow_started", {"name": "wf"}),
                _completion("agent_completed", "a", mode="subscription"),
                _event("workflow_started", {"name": "wf"}),
                _completion("agent_completed", "b", mode="metered_api"),
            ],
        )
        assert _counts(summary) == {"subscription": 1, "metered_api": 1}
        assert summary.total_tokens == 200  # the totals accumulate the same way

    def test_runs_billing_follows_the_gate_skip_of_the_cost(self, tmp_path: Path) -> None:
        """Synthetic: an ``agent_completed`` for the agent that owns the open gate adds nothing
        to tokens, cost, **or** billing. This is a pre-existing quirk of ``_scan_events``'s gate
        handling, not something the billing counter introduces: it increments on the same
        branch as tokens and cost, so it inherits the same skip."""
        gated = _summary_for(
            tmp_path,
            [
                _event("agent_started", {"agent_name": "X"}, ts=1.0),
                _event("gate_presented", {"agent_name": "X", "prompt": "ok?"}, ts=2.0),
                _completion("agent_completed", "X", mode="subscription"),
            ],
        )
        assert gated.total_tokens == 0
        assert gated.total_cost_usd is None
        assert gated.billing is None

        # Control: the same completion for a different agent is counted by all three.
        other = _summary_for(
            tmp_path,
            [
                _event("agent_started", {"agent_name": "X"}, ts=1.0),
                _event("gate_presented", {"agent_name": "X", "prompt": "ok?"}, ts=2.0),
                _completion("agent_completed", "Y", mode="subscription"),
            ],
        )
        assert other.total_tokens == 100
        assert other.total_cost_usd == 0.01
        assert _counts(other) == {"subscription": 1}

    def test_derive_run_summary_carries_billing(self, tmp_path: Path) -> None:
        summary = _summary_for(tmp_path, [_completion("agent_completed", mode="unknown")])
        assert isinstance(summary, RunSummary)
        assert summary.billing is not None
        assert summary.billing.state == "unknown"

    def test_derive_run_summary_without_a_log_has_no_billing(self, tmp_path: Path) -> None:
        summary = derive_run_summary(_make_record(tmp_path, event_log_path=""))
        assert summary.billing is None


def _detail_for(tmp_path: Path, agents: list[str], lines: list[str]) -> RunDetail:
    path = tmp_path / "run.events.jsonl"
    _write_jsonl(path, [_workflow_started_event(agents), *lines])
    return derive_run_detail(_make_record(tmp_path, event_log_path=str(path)))


def _row(detail: RunDetail, name: str) -> Any:
    return next(a for a in detail.agents if a.name == name)


class TestRunDetailBillingCounters:
    """``_scan_agent_details``: one cumulative counter per agent name, feeding the
    run-detail screen's per-agent rows."""

    def test_run_detail_row_billing_from_agent_completed(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["a"],
            [
                _event("agent_started", {"agent_name": "a"}, ts=1.0),
                _completion("agent_completed", "a", mode="subscription"),
            ],
        )
        row = _row(detail, "a")
        assert row.billing is not None
        assert dict(row.billing.breakdown) == {"subscription": 1}

    def test_child_unpriced_counts_accumulate_across_resume(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["child"],
            [
                _child_completion(tokens=10, cost=0.25, unpriced=1),
                _event("workflow_started", {"name": "parent", "agents": [{"name": "child"}]}),
                _child_completion(tokens=20, cost=None, unpriced=2),
            ],
        )
        row = _row(detail, "child")
        assert row.cost_usd == pytest.approx(0.25)
        assert row.unpriced_agent_count == 3

    def test_run_detail_row_billing_from_parallel_agent_completed(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["w"],
            [
                _event("parallel_started", {"group_name": "g"}, ts=1.0),
                _event("parallel_agent_started", {"group_name": "g", "agent_name": "w"}, ts=2.0),
                _completion("parallel_agent_completed", "w", mode="metered_api", group_name="g"),
            ],
        )
        row = _row(detail, "w")
        assert row.billing is not None
        assert dict(row.billing.breakdown) == {"metered_api": 1}

    def test_run_detail_row_billing_accumulates_across_attempts(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["loop"],
            [
                _event("agent_started", {"agent_name": "loop"}, ts=1.0),
                _completion("agent_completed", "loop", mode="subscription", cost=0.01),
                _event("agent_started", {"agent_name": "loop"}, ts=2.0),
                _completion("agent_completed", "loop", mode="metered_api", cost=0.02),
            ],
        )
        row = _row(detail, "loop")
        assert row.cost_usd == pytest.approx(0.03)  # cumulative, like the billing
        assert row.billing is not None
        assert dict(row.billing.breakdown) == {"subscription": 1, "metered_api": 1}
        assert row.billing.state == "mixed"

    def test_run_detail_zero_usage_member_has_no_billing(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["tagger"],
            [
                _event("parallel_started", {"group_name": "g"}, ts=1.0),
                _event(
                    "parallel_agent_started", {"group_name": "g", "agent_name": "tagger"}, ts=2.0
                ),
                _completion("parallel_agent_completed", "tagger", mode=..., tokens=0, cost=0.0),
            ],
        )
        row = _row(detail, "tagger")
        assert row.cost_usd == 0.0
        assert row.billing is None

    def test_run_detail_pending_row_has_no_billing(self, tmp_path: Path) -> None:
        detail = _detail_for(tmp_path, ["a", "later"], [_completion("agent_completed", "a")])
        later = _row(detail, "later")
        assert later.status == "pending"
        assert later.billing is None

    def test_run_detail_unpriced_row_has_billing_but_no_cost(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["a"],
            [
                _event("agent_started", {"agent_name": "a"}, ts=1.0),
                _completion("agent_completed", "a", mode="subscription", cost=None),
            ],
        )
        row = _row(detail, "a")
        assert row.cost_usd is None
        assert row.billing is not None
        assert dict(row.billing.breakdown) == {"subscription": 1}

    def test_run_detail_running_agent_keeps_its_earlier_attempts_billing(
        self, tmp_path: Path
    ) -> None:
        detail = _detail_for(
            tmp_path,
            ["loop"],
            [
                _event("agent_started", {"agent_name": "loop"}, ts=1.0),
                _completion("agent_completed", "loop", mode="subscription"),
                _event("agent_started", {"agent_name": "loop"}, ts=2.0),
            ],
        )
        row = _row(detail, "loop")
        assert row.status == "running"
        assert row.billing is not None
        assert dict(row.billing.breakdown) == {"subscription": 1}

    def test_run_detail_legacy_log_rows_are_unstated(self, tmp_path: Path) -> None:
        detail = _detail_for(tmp_path, ["a"], [_completion("agent_completed", "a", mode=...)])
        row = _row(detail, "a")
        assert row.billing is not None
        assert row.billing.to_wire() is None
        assert dict(row.billing.breakdown) == {"unstated": 1}


class TestFiniteFloat:
    """``_finite_float`` is the one normalizer behind every Fleet total and billing counter."""

    @pytest.mark.parametrize(
        ("value", "expected"),
        [
            (0, 0.0),
            (1, 1.0),
            (100, 100.0),
            (-3, -3.0),
            (0.05, 0.05),
            (0.0, 0.0),
        ],
    )
    def test_numbers_are_returned_as_floats(self, value: object, expected: float) -> None:
        result = summary_module._finite_float(value)
        assert result == expected
        assert isinstance(result, float)

    @pytest.mark.parametrize("value", [True, False])
    def test_booleans_are_rejected(self, value: bool) -> None:
        # bool is a subclass of int; without an explicit check True would become 1.0.
        assert summary_module._finite_float(value) is None

    @pytest.mark.parametrize(
        "value", [float("nan"), float("inf"), float("-inf"), None, "1", "1.5", [1], {"a": 1}, b"1"]
    )
    def test_non_finite_and_non_numbers_are_rejected(self, value: object) -> None:
        assert summary_module._finite_float(value) is None

    def test_history_shares_the_same_rule(self) -> None:
        from conductor.fleet import history

        for value in (True, False, float("nan"), None):
            assert history._finite_float(value) is None
        assert history._finite_float(2) == 2.0


class TestBooleanUsageValuesAreIgnoredEverywhere:
    """Boolean tokens/costs contribute to no total, count and label, on any Fleet screen."""

    @pytest.mark.parametrize("etype", ["agent_completed", "parallel_agent_completed"])
    @pytest.mark.parametrize("flag", [True, False])
    def test_runs_totals_ignore_booleans(self, tmp_path: Path, etype: str, flag: bool) -> None:
        summary = _summary_for(
            tmp_path, [_completion(etype, tokens=flag, cost=flag, mode="subscription")]
        )
        assert summary.total_tokens == 0
        assert summary.total_cost_usd is None
        assert summary.unpriced_agent_count == 0
        assert summary.billing is None

    def test_a_boolean_never_adds_to_a_real_total(self, tmp_path: Path) -> None:
        summary = _summary_for(
            tmp_path,
            [
                _completion("agent_completed", "a", tokens=100, cost=0.05, mode="subscription"),
                _completion("agent_completed", "b", tokens=True, cost=True, mode="metered_api"),
            ],
        )
        assert summary.total_tokens == 100
        assert summary.total_cost_usd == 0.05
        assert _counts(summary) == {"subscription": 1}  # the boolean row is not an execution

    @pytest.mark.parametrize("etype", ["agent_completed", "parallel_agent_completed"])
    @pytest.mark.parametrize("flag", [True, False])
    def test_run_detail_row_ignores_booleans(self, tmp_path: Path, etype: str, flag: bool) -> None:
        lines = [_event("agent_started", {"agent_name": "a"}, ts=1.0)]
        lines.append(_completion(etype, "a", tokens=flag, cost=flag, mode="subscription"))
        row = _row(_detail_for(tmp_path, ["a"], lines), "a")
        assert row.tokens is None
        assert row.cost_usd is None
        assert row.billing is None

    def test_run_detail_boolean_does_not_add_to_a_real_attempt(self, tmp_path: Path) -> None:
        detail = _detail_for(
            tmp_path,
            ["loop"],
            [
                _event("agent_started", {"agent_name": "loop"}, ts=1.0),
                _completion("agent_completed", "loop", tokens=100, cost=0.05, mode="subscription"),
                _event("agent_started", {"agent_name": "loop"}, ts=2.0),
                _completion("agent_completed", "loop", tokens=True, cost=True, mode="metered_api"),
            ],
        )
        row = _row(detail, "loop")
        assert row.tokens == 100
        assert row.cost_usd == 0.05
        assert row.billing is not None
        assert dict(row.billing.breakdown) == {"subscription": 1}


class TestServiceAttribution:
    TAGS = {
        "conductor_service": "true",
        "conductor_service_monitor": "nightly",
        "conductor_service_spec": "abc",
        "conductor_service_due_at": "2026-12-07T02:00:00-05:00",
        "conductor_service_missed": "true",
    }

    def test_first_root_workflow_started_attributes_the_run(self, tmp_path: Path) -> None:
        record = _make_record(tmp_path)
        _write_jsonl(
            Path(record.event_log_path),
            [
                _event("workflow_started", {"metadata": self.TAGS, "agents": []}),
                _event("agent_started", {"agent_name": "a"}),
                _event("agent_completed", {"agent_name": "a", "tokens": 5, "cost_usd": 0.1}),
                # A resume writes a second root event; ownership never changes.
                _event("workflow_started", {"metadata": {}, "agents": []}),
            ],
        )
        summary = derive_run_summary(record)
        assert summary.service_monitor == "nightly"
        assert summary.service_due_at == "2026-12-07T02:00:00-05:00"
        assert summary.service_missed is True
        assert summary.total_tokens == 5
        assert summary.status == "running"

    def test_nested_tags_are_ignored(self, tmp_path: Path) -> None:
        record = _make_record(tmp_path)
        _write_jsonl(
            Path(record.event_log_path),
            [
                _event("workflow_started", {"metadata": {}, "agents": []}),
                _event(
                    "workflow_started",
                    {"metadata": self.TAGS, "subworkflow_path": ["child"], "agents": []},
                ),
            ],
        )
        summary = derive_run_summary(record)
        assert summary.service_monitor is None and summary.service_due_at is None

    def test_ordinary_runs_have_no_attribution(self, tmp_path: Path) -> None:
        record = _make_record(tmp_path)
        _write_jsonl(Path(record.event_log_path), [_event("workflow_started", {"agents": []})])
        summary = derive_run_summary(record)
        assert (summary.service_monitor, summary.service_missed) == (None, None)


class TestGateTimeoutMetadata:
    """Timed gate metadata and timeout closure in the summary scan (#700)."""

    @staticmethod
    def _scan(*events: dict[str, Any]):
        return _scan_events(iter(events))

    @staticmethod
    def _evt(etype: str, data: dict[str, Any], ts: float = 1.0) -> dict[str, Any]:
        return {"type": etype, "timestamp": ts, "data": data}

    def test_gate_carries_optional_timeout_metadata(self) -> None:
        scan = self._scan(
            self._evt(
                "gate_presented",
                {
                    "agent_name": "review",
                    "prompt": "ok?",
                    "options": ["approve"],
                    "prompt_id": "review:1",
                    "activation_id": "act",
                    "deadline": 1_500.0,
                    "timeout": {"choose": "approve"},
                },
            )
        )

        assert scan.status == "at-gate"
        assert scan.gate is not None
        assert scan.gate.prompt_id == "review:1"
        assert scan.gate.activation_id == "act"
        assert scan.gate.deadline == 1_500.0
        assert scan.gate.timeout == {"choose": "approve"}

    def test_legacy_gate_has_no_metadata(self) -> None:
        scan = self._scan(self._evt("gate_presented", {"agent_name": "review"}))

        assert scan.gate is not None
        assert (scan.gate.prompt_id, scan.gate.deadline, scan.gate.timeout) == (None, None, None)

    def test_timeout_closes_the_gate_idempotently(self) -> None:
        presented = self._evt("gate_presented", {"agent_name": "review", "prompt_id": "review:1"})
        timed_out = self._evt("gate_timed_out", {"agent_name": "review", "prompt_id": "review:1"})
        resolved = self._evt("gate_resolved", {"agent_name": "review", "resolved_by": "timeout"})

        for events in ((presented, timed_out), (presented, timed_out, resolved)):
            scan = self._scan(*events)
            assert scan.gate is None
            assert scan.status == "running"

    def test_timeout_for_an_older_prompt_keeps_the_current_gate(self) -> None:
        scan = self._scan(
            self._evt("gate_presented", {"agent_name": "ask", "prompt_id": "ask:2"}),
            self._evt("gate_timed_out", {"agent_name": "ask", "prompt_id": "ask:1"}),
        )

        assert scan.gate is not None and scan.gate.prompt_id == "ask:2"
        assert scan.status == "at-gate"

    def test_new_generation_resets_a_timed_gate(self) -> None:
        scan = self._scan(
            self._evt("gate_presented", {"agent_name": "review", "deadline": 5.0}),
            self._evt("workflow_started", {"name": "wf", "agents": []}, ts=2.0),
        )

        assert scan.gate is None
