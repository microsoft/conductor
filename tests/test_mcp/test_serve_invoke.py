"""Tests for the invocation layer: always-detached launches, `_wait_seconds`
resolution and bounding, the DD11 never-skip-gates guarantee, the E9-T3
metadata stamp, gate short-circuiting, progress notifications, and the R3
`--max-concurrent-runs` cap (FR4, FR5, G3, G4, DD2, DD11, R3, E9-T8).
"""

from __future__ import annotations

import os
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from conductor.cli.bg_runner import BackgroundLaunch
from conductor.exceptions import BackgroundLaunchUnconfirmedError
from conductor.fleet.launch import LaunchError
from conductor.fleet.records import (
    RunRecord,
    TerminalRunRecord,
    remove_run_record,
    write_run_record,
    write_terminal_record,
)
from conductor.fleet.summary import GateInfo, RunSummary
from conductor.mcp.serve.catalogue import build_catalogue
from conductor.mcp.serve.invoke import (
    ConcurrentRunLimitError,
    LaunchTracker,
    UnknownToolError,
    _await_terminal_or_gate,
    invoke_workflow_tool,
    resolve_wait_seconds,
)
from conductor.mcp.serve.options import ServeOptions
from conductor.registry.config import RegistriesConfig
from tests.test_mcp.conftest import write_path_registry

_REVIEW_PR_YAML = """\
workflow:
  name: review-pr
  description: Reviews a pull request.
  entry_point: worker
  input:
    pr_number:
      type: number
      required: true
    depth:
      type: string
      default: standard
  mcp:
    mode: async
agents:
  - name: worker
    prompt: "Review PR {{ pr_number }}"
    output:
      result:
        type: string
output:
  result: "{{ worker.output.result }}"
"""

_SYNC_JOB_YAML = """\
workflow:
  name: sync-job
  description: A workflow that defaults to synchronous invocation.
  entry_point: worker
  input:
    topic:
      type: string
      required: true
  mcp:
    mode: sync
agents:
  - name: worker
    prompt: "Work on {{ topic }}"
    output:
      result:
        type: string
output:
  result: "{{ worker.output.result }}"
"""


def _build_catalogue(tmp_path: Path) -> tuple[RegistriesConfig, Any]:
    entry = write_path_registry(
        tmp_path,
        name="official",
        workflows={"review-pr": _REVIEW_PR_YAML, "sync-job": _SYNC_JOB_YAML},
    )
    registries_config = RegistriesConfig(registries={"official": entry})
    catalogue = build_catalogue(ServeOptions(), registries_config=registries_config)
    return registries_config, catalogue


def _make_fake_launch_background(calls: list[dict[str, Any]]) -> Any:
    """A ``launch_background`` stand-in that records its kwargs and writes a
    real, discoverable :class:`RunRecord` -- mirroring the real function's
    D2 guarantee that a successful return means the run is already
    discoverable via ``read_run_record()`` before it returns.
    """

    def _fake(
        *,
        workflow_path: Path,
        inputs: dict[str, Any],
        provider_override: str | None = None,
        skip_gates: bool = False,
        web_port: int = 0,
        metadata: dict[str, str] | None = None,
        cwd: Path | None = None,
        reparent: bool = False,
        **_ignored: Any,
    ) -> BackgroundLaunch:
        calls.append(
            {
                "workflow_path": workflow_path,
                "inputs": inputs,
                "provider_override": provider_override,
                "skip_gates": skip_gates,
                "web_port": web_port,
                "metadata": metadata,
                "cwd": cwd,
                "reparent": reparent,
            }
        )
        run_id = f"run{len(calls):05d}"
        port = 9000 + len(calls)
        write_run_record(
            RunRecord(
                run_id=run_id,
                pid=os.getpid(),
                workflow_path=str(workflow_path),
                workflow_name=workflow_path.stem,
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path="",
                port=port,
                mode="bg",
                checkpoint_dir=None,
            )
        )
        return BackgroundLaunch(
            url=f"http://127.0.0.1:{port}",
            stderr_log=Path(f"/tmp/conductor-x-{run_id}.bg.stderr.log"),
            stdout_log=Path(f"/tmp/conductor-x-{run_id}.bg.stdout.log"),
            run_id=run_id,
            workflow_started=True,
            still_running=True,
        )

    return _fake


# ---------------------------------------------------------------------------
# E9-T1: dispatch / unknown tool
# ---------------------------------------------------------------------------


class TestDispatch:
    async def test_unknown_tool_raises_instructive_error(self, conductor_home: Path) -> None:
        _, catalogue = _build_catalogue(conductor_home)
        with pytest.raises(UnknownToolError, match="Unknown tool"):
            await invoke_workflow_tool(
                "not_a_real_tool",
                {},
                catalogue=catalogue,
                options=ServeOptions(),
                tracker=LaunchTracker(),
            )

    async def test_missing_required_input_raises_launch_error(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        with pytest.raises(LaunchError, match="pr_number"):
            await invoke_workflow_tool(
                "review_pr",
                {},
                catalogue=catalogue,
                options=ServeOptions(),
                tracker=LaunchTracker(),
                registries_config=registries_config,
            )
        assert calls == []


# ---------------------------------------------------------------------------
# G3/DD2/DD11/G4/E9-T3: always detached, never skip_gates, handle shape
# ---------------------------------------------------------------------------


class TestAlwaysDetached:
    @pytest.mark.parametrize(
        ("tool", "arguments"),
        [
            ("review_pr", {"pr_number": 7}),
            ("review_pr", {"pr_number": 7, "_wait_seconds": 0}),
            ("review_pr", {"pr_number": 7, "_wait_seconds": 30}),
            ("review_pr", {"pr_number": 7, "_wait_seconds": 120}),
            ("sync_job", {"topic": "x"}),
            ("sync_job", {"topic": "x", "_wait_seconds": 0}),
        ],
        ids=[
            "async-omitted",
            "async-zero",
            "async-positive",
            "async-large",
            "sync-omitted",
            "sync-zero",
        ],
    )
    async def test_every_invocation_requests_the_reparenting_handoff(
        self,
        conductor_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        tool: str,
        arguments: dict[str, Any],
    ) -> None:
        """Immediate and bounded-wait calls share the detached launch contract."""
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.derive_run_summary",
            lambda record: _summary(record.run_id, status="completed"),
        )

        options = ServeOptions()
        content, structured = await invoke_workflow_tool(
            tool,
            arguments,
            catalogue=catalogue,
            options=options,
            tracker=LaunchTracker(),
            registries_config=registries_config,
        )

        assert content and structured
        assert len(calls) == 1
        call = calls[0]
        assert call["reparent"] is True
        assert call["skip_gates"] is False
        assert call["web_port"] == 0
        assert call["provider_override"] is None
        assert call["metadata"] == {
            "conductor_mcp_server": "true",
            "conductor_mcp_tool": tool,
        }
        assert call["inputs"] == (
            {"pr_number": 7, "depth": "standard"} if tool == "review_pr" else {"topic": "x"}
        )
        assert call["cwd"] == options.launch_dir
        assert call["workflow_path"].is_absolute()

    async def test_result_always_carries_a_dashboard_url(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """G4: every invocation returns a dashboard URL, in every mode."""
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )

        _, structured = await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=ServeOptions(),
            tracker=LaunchTracker(),
            registries_config=registries_config,
        )
        assert structured["url"].startswith("http://127.0.0.1:")
        assert structured["status"] == "running"
        assert structured["workflow"] == {
            "name": "review-pr",
            "registry": "official",
            "pinned": structured["workflow"]["pinned"],
        }
        assert structured["workflow"]["pinned"].startswith("hash:")

    async def test_handle_carries_the_port_and_observation_commands(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller reporting a background run to a human quotes the port
        and a terminal command far more often than the whole URL, so both
        are first-class handle fields rather than something the caller has
        to parse back out of ``url``."""
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )

        content, structured = await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=ServeOptions(),
            tracker=LaunchTracker(),
            registries_config=registries_config,
        )

        port = structured["port"]
        assert isinstance(port, int)
        assert structured["url"].endswith(f":{port}")
        assert structured["observe"]["dashboard"] == structured["url"]
        assert structured["observe"]["fleet"] == "conductor fleet"
        assert structured["observe"]["status"] == "conductor status"
        assert structured["observe"]["stop"] == f"conductor stop --port {port}"
        assert set(structured["logs"]) == {"stderr", "stdout"}
        # The human-readable block names the port and the watch command too,
        # since that is the text a calling agent echoes back verbatim.
        text = content[0].text  # type: ignore[union-attr]
        assert f"port {port}" in text
        assert "conductor fleet" in text
        assert "background" in text

    async def test_immediate_next_action_does_not_lead_with_a_blocking_call(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Regression guard: the handle used to open with "call
        conductor_await_run(...)", which reads as an instruction to block
        on a run that is already detached. The blocking option is still
        offered, but only after the non-blocking ones and explicitly
        conditioned on the user having asked for it."""
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )

        _, structured = await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=ServeOptions(),
            tracker=LaunchTracker(),
            registries_config=registries_config,
        )

        next_action = structured["next"]
        assert not next_action.startswith("Call conductor_await_run")
        assert next_action.index("conductor fleet") < next_action.index("conductor_await_run")
        assert "only if the user asked you to block" in next_action

    async def test_every_observe_command_actually_exists_in_the_cli(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The ``observe`` block is handed to a human to paste into a
        terminal, so an invented-but-plausible command is worse than no
        entry at all -- it fails in front of the user, at the exact moment
        they were told how to watch their run.

        This resolves each command against the real Typer app rather than a
        hardcoded list, so a command that is later renamed or removed fails
        here instead of in someone's shell. (``conductor fleet list --json``
        shipped in a draft of this block and does not exist.)
        """
        import shlex

        import typer

        from conductor.cli.app import app

        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )

        _, structured = await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=ServeOptions(),
            tracker=LaunchTracker(),
            registries_config=registries_config,
        )

        root = typer.main.get_command(app)
        checked = 0
        for key, value in structured["observe"].items():
            if key == "dashboard":
                continue
            tokens = shlex.split(value)
            assert tokens[0] == "conductor", f"{key!r} is not a conductor command: {value!r}"
            command: Any = root
            expect_value = False
            for token in tokens[1:]:
                if token.startswith("-"):
                    # An option: it must belong to the command resolved so far.
                    names = {opt for param in command.params for opt in param.opts}
                    assert token in names, f"{key!r}: {token!r} is not an option of {value!r}"
                    expect_value = True
                    continue
                if expect_value:
                    # The value of the option we just validated.
                    expect_value = False
                    continue
                lookup = getattr(command, "get_command", None)
                resolved = lookup(None, token) if lookup is not None else None
                assert resolved is not None, (
                    f"{key!r}: {token!r} is not a subcommand of "
                    f"{' '.join(tokens[: tokens.index(token)])!r} in {value!r}"
                )
                command = resolved
            checked += 1
        assert checked >= 3, "observe block shrank -- this guard is no longer covering it"


# ---------------------------------------------------------------------------
# FR5/E9-T4: _wait_seconds resolution (pure function, all four cases)
# ---------------------------------------------------------------------------


class TestResolveWaitSeconds:
    def test_zero_returns_immediately(self) -> None:
        assert resolve_wait_seconds(0, mcp_mode="async", max_wait_seconds=300) == 0.0

    def test_negative_treated_as_zero(self) -> None:
        assert resolve_wait_seconds(-5, mcp_mode="async", max_wait_seconds=300) == 0.0

    def test_positive_value_under_ceiling_is_honored(self) -> None:
        assert resolve_wait_seconds(30, mcp_mode="async", max_wait_seconds=300) == 30.0

    def test_ceiling_caps_an_over_large_request(self) -> None:
        assert resolve_wait_seconds(99_999, mcp_mode="async", max_wait_seconds=300) == 300.0

    def test_omitted_defers_to_async_mode_returns_immediately(self) -> None:
        assert resolve_wait_seconds(None, mcp_mode="async", max_wait_seconds=300) == 0.0

    def test_omitted_defers_to_sync_mode_resolves_to_ceiling(self) -> None:
        assert resolve_wait_seconds(None, mcp_mode="sync", max_wait_seconds=300) == 300.0

    def test_omitted_defers_to_auto_mode_returns_immediately(self) -> None:
        assert resolve_wait_seconds(None, mcp_mode="auto", max_wait_seconds=300) == 0.0

    def test_zero_ceiling_forces_every_call_non_blocking(self) -> None:
        """``--max-wait-seconds 0`` is the operator's hard guarantee that no
        tool call ever blocks, regardless of what a caller requests or what
        a workflow declares -- the ceiling applies to *every* blocking path,
        including the ``mode: sync`` branch that would otherwise resolve to
        it."""
        assert resolve_wait_seconds(300, mcp_mode="async", max_wait_seconds=0) == 0.0
        assert resolve_wait_seconds(None, mcp_mode="sync", max_wait_seconds=0) == 0.0
        assert resolve_wait_seconds(99_999, mcp_mode="sync", max_wait_seconds=0) == 0.0


# ---------------------------------------------------------------------------
# DD2/E9-T4/T5: the bounded poll loop -- gate short-circuit, deadline, progress
# ---------------------------------------------------------------------------


def _summary(run_id: str, *, status: str, gate: GateInfo | None = None) -> RunSummary:
    return RunSummary(
        run_id=run_id,
        workflow_name="review-pr",
        mode="bg",
        port=9001,
        started_at="2026-01-01T00:00:00+00:00",
        status=status,  # type: ignore[arg-type]
        current_step="worker",
        current_step_type="agent",
        current_step_started_at=time.time(),
        total_tokens=0,
        total_cost_usd=None,
        unpriced_agent_count=0,
        gate=gate,
        gate_resolvable=True,
        topology=None,
    )


class TestBoundedWait:
    async def test_reaching_a_gate_ends_the_wait_early(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_run_record(
            RunRecord(
                run_id="atgate01",
                pid=os.getpid(),
                workflow_path="wf.yaml",
                workflow_name="wf",
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path="",
                port=9010,
                mode="bg",
                checkpoint_dir=None,
            )
        )
        gate = GateInfo(
            agent_name="worker", prompt="Approve?", options=["yes", "no"], option_details=[]
        )
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.derive_run_summary",
            lambda record: _summary(record.run_id, status="at-gate", gate=gate),
        )

        start = time.monotonic()
        summary, terminal = await _await_terminal_or_gate(
            "atgate01",
            deadline=time.monotonic() + 100.0,  # would hang for 100s if not short-circuited
            progress_token=None,
            send_progress=None,
        )
        elapsed = time.monotonic() - start

        assert elapsed < 2.0
        assert terminal is None
        assert summary is not None
        assert summary.status == "at-gate"
        assert summary.gate is not None
        assert summary.gate.agent_name == "worker"

    async def test_deadline_reached_while_still_running(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_run_record(
            RunRecord(
                run_id="stillrun",
                pid=os.getpid(),
                workflow_path="wf.yaml",
                workflow_name="wf",
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path="",
                port=9011,
                mode="bg",
                checkpoint_dir=None,
            )
        )
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.derive_run_summary",
            lambda record: _summary(record.run_id, status="running"),
        )

        start = time.monotonic()
        summary, terminal = await _await_terminal_or_gate(
            "stillrun",
            deadline=time.monotonic() + 0.1,
            progress_token=None,
            send_progress=None,
        )
        elapsed = time.monotonic() - start

        assert elapsed < 2.0
        assert terminal is None
        assert summary is not None
        assert summary.status == "running"

    async def test_progress_emitted_only_when_token_supplied(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        write_run_record(
            RunRecord(
                run_id="progress1",
                pid=os.getpid(),
                workflow_path="wf.yaml",
                workflow_name="wf",
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path="",
                port=9012,
                mode="bg",
                checkpoint_dir=None,
            )
        )
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.derive_run_summary",
            lambda record: _summary(record.run_id, status="running"),
        )

        progress_calls: list[tuple[Any, ...]] = []

        async def _record_progress(
            token: Any, progress: float, total: float | None, message: str | None
        ) -> None:
            progress_calls.append((token, progress, total, message))

        # With a token + sender: progress is emitted.
        await _await_terminal_or_gate(
            "progress1",
            deadline=time.monotonic() + 0.1,
            progress_token="tok-1",
            send_progress=_record_progress,
        )
        assert len(progress_calls) >= 1
        assert progress_calls[0][0] == "tok-1"

        # Without a token: silently skipped, even with a sender available.
        progress_calls.clear()
        await _await_terminal_or_gate(
            "progress1",
            deadline=time.monotonic() + 0.1,
            progress_token=None,
            send_progress=_record_progress,
        )
        assert progress_calls == []


# ---------------------------------------------------------------------------
# R3: --max-concurrent-runs
# ---------------------------------------------------------------------------


class TestConcurrencyCap:
    async def test_default_unbounded_never_rejects(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        tracker = LaunchTracker()
        for _ in range(5):
            await invoke_workflow_tool(
                "review_pr",
                {"pr_number": 1, "_wait_seconds": 0},
                catalogue=catalogue,
                options=ServeOptions(),  # max_concurrent_runs=0 (default) = unbounded
                tracker=tracker,
                registries_config=registries_config,
            )
        assert len(calls) == 5

    async def test_rejects_at_the_cap_with_an_instructive_message_and_nothing_forked(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        tracker = LaunchTracker()
        options = ServeOptions(max_concurrent_runs=1)

        await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=options,
            tracker=tracker,
            registries_config=registries_config,
        )
        assert len(calls) == 1

        with pytest.raises(ConcurrentRunLimitError, match="max-concurrent-runs=1"):
            await invoke_workflow_tool(
                "review_pr",
                {"pr_number": 2, "_wait_seconds": 0},
                catalogue=catalogue,
                options=options,
                tracker=tracker,
                registries_config=registries_config,
            )
        # Nothing new was forked for the rejected call.
        assert len(calls) == 1

    async def test_a_run_that_has_since_exited_frees_a_slot(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        tracker = LaunchTracker()
        # Tracked, but no run record was ever written for it -- simulating a
        # run that has already exited (and whose record was removed).
        tracker.register("ghost0001")
        options = ServeOptions(max_concurrent_runs=1)

        await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=options,
            tracker=tracker,
            registries_config=registries_config,
        )
        assert len(calls) == 1

    async def test_a_live_run_this_server_did_not_launch_does_not_count(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        # A live run record exists (as if a human ran `conductor run` by
        # hand), but this server never launched it, so it must not count
        # against this tracker's cap.
        write_run_record(
            RunRecord(
                run_id="humanrun",
                pid=os.getpid(),
                workflow_path="wf.yaml",
                workflow_name="wf",
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path="",
                port=9099,
                mode="bg",
                checkpoint_dir=None,
            )
        )
        tracker = LaunchTracker()
        options = ServeOptions(max_concurrent_runs=1)

        await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=options,
            tracker=tracker,
            registries_config=registries_config,
        )
        assert len(calls) == 1


class TestUnconfirmedLaunch:
    """Issue #668: a handoff the server cannot confirm is surfaced, and its
    preallocated run ID still counts against `--max-concurrent-runs`."""

    @pytest.mark.parametrize("record_before_failure", [False, True])
    async def test_unconfirmed_launch_is_tracked_and_raised(
        self,
        conductor_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        record_before_failure: bool,
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)
        calls: list[dict[str, Any]] = []

        def _write_record() -> None:
            write_run_record(
                RunRecord(
                    run_id="lost0001",
                    pid=os.getpid(),
                    workflow_path="wf.yaml",
                    workflow_name="review-pr",
                    started_at="2026-01-01T00:00:00+00:00",
                    event_log_path="",
                    port=9555,
                    mode="bg",
                    checkpoint_dir=None,
                )
            )

        def _unconfirmed(**kwargs: Any) -> BackgroundLaunch:
            calls.append(kwargs)
            if record_before_failure:
                _write_record()
            raise BackgroundLaunchUnconfirmedError(
                run_id="lost0001",
                web_port=9555,
                reason="the launch helper exited with code -9 and no launch result",
                log_pattern="/tmp/conductor/conductor-*-lost0001.bg.*.log",
            )

        monkeypatch.setattr("conductor.mcp.serve.invoke.launch_background", _unconfirmed)
        tracker = LaunchTracker()
        options = ServeOptions(max_concurrent_runs=1)

        with pytest.raises(BackgroundLaunchUnconfirmedError, match="may still be running"):
            await invoke_workflow_tool(
                "review_pr",
                {"pr_number": 1, "_wait_seconds": 0},
                catalogue=catalogue,
                options=options,
                tracker=tracker,
                registries_config=registries_config,
            )

        assert calls[0]["reparent"] is True
        assert calls[0]["skip_gates"] is False
        assert calls[0]["metadata"] == {
            "conductor_mcp_server": "true",
            "conductor_mcp_tool": "review_pr",
        }
        assert tracker.unconfirmed_run_ids == {"lost0001"}
        assert tracker.live_count() == 1
        # The possibly-live run still occupies the only slot.
        with pytest.raises(ConcurrentRunLimitError, match="verifying termination.*restart"):
            await invoke_workflow_tool(
                "review_pr",
                {"pr_number": 2, "_wait_seconds": 0},
                catalogue=catalogue,
                options=options,
                tracker=tracker,
                registries_config=registries_config,
            )
        assert len(calls) == 1
        _write_record()
        assert tracker.live_count() == 1
        remove_run_record("lost0001")
        assert tracker.live_count() == 1
        _write_record()
        monkeypatch.setattr("conductor.mcp.serve.invoke.is_process_alive", lambda pid: False)
        assert tracker.live_count() == 0
        assert tracker.unconfirmed_run_ids == set()
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )
        await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 3, "_wait_seconds": 0},
            catalogue=catalogue,
            options=options,
            tracker=tracker,
            registries_config=registries_config,
        )
        assert len(calls) == 2

    async def test_ordinary_launch_error_registers_nothing(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        registries_config, catalogue = _build_catalogue(conductor_home)

        def _fails(**_kwargs: Any) -> BackgroundLaunch:
            raise RuntimeError("Background process exited immediately with code 2.")

        monkeypatch.setattr("conductor.mcp.serve.invoke.launch_background", _fails)
        tracker = LaunchTracker()
        with pytest.raises(RuntimeError, match="exited immediately"):
            await invoke_workflow_tool(
                "review_pr",
                {"pr_number": 1, "_wait_seconds": 0},
                catalogue=catalogue,
                options=ServeOptions(),
                tracker=tracker,
                registries_config=registries_config,
            )
        assert tracker.launched_run_ids == set()


class TestLaunchTracker:
    def test_terminal_record_releases_unconfirmed_reservation(self, conductor_home: Path) -> None:
        tracker = LaunchTracker()
        tracker.register_unconfirmed("lost0001")
        assert tracker.live_count() == 1
        write_terminal_record(
            TerminalRunRecord.from_dict({"run_id": "lost0001", "status": "success"})
        )
        assert tracker.live_count() == 0
        assert tracker.unconfirmed_run_ids == set()

    def test_live_count_prunes_run_ids_that_are_no_longer_alive(self, conductor_home: Path) -> None:
        write_run_record(
            RunRecord(
                run_id="alive001",
                pid=os.getpid(),
                workflow_path="wf.yaml",
                workflow_name="wf",
                started_at="2026-01-01T00:00:00+00:00",
                event_log_path="",
                port=9100,
                mode="bg",
                checkpoint_dir=None,
            )
        )
        tracker = LaunchTracker()
        tracker.register("alive001")
        tracker.register("gone0001")  # never written -- simulates "already exited"

        assert tracker.live_count() == 1
        assert tracker.launched_run_ids == {"alive001"}


# ---------------------------------------------------------------------------
# issue #544: the frozen `options.launch_dir` reaches every launch
# ---------------------------------------------------------------------------


class TestLaunchDirectoryReachesLaunch:
    """The server's frozen ``launch_dir`` -- not the process cwd, not a
    workflow-dir's own directory, and not a caller-supplied input -- is
    what every launch's ``cwd=`` carries."""

    async def test_relative_workflow_dir_launch_uses_absolute_original_path(
        self, conductor_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A workflow discovered via ``--workflow-dir`` must still reach
        ``launch_background`` with its absolute *original* YAML path --
        not one rebased onto the server's (separately configured) launch
        directory -- while the launch itself still carries that separate
        directory as its ``cwd``."""
        catalogue_root = tmp_path / "catalogue"
        execution_root = tmp_path / "execution"
        catalogue_root.mkdir()
        execution_root.mkdir()

        wf_dir = catalogue_root / "workflows"
        wf_dir.mkdir()
        (wf_dir / "review-pr.yaml").write_text(_REVIEW_PR_YAML, encoding="utf-8")

        options = ServeOptions(workflow_dirs=(wf_dir,), launch_dir=execution_root)
        catalogue = build_catalogue(options)

        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )

        await invoke_workflow_tool(
            "review_pr",
            {"pr_number": 1, "_wait_seconds": 0},
            catalogue=catalogue,
            options=options,
            tracker=LaunchTracker(),
        )

        assert len(calls) == 1
        launched_path = calls[0]["workflow_path"]
        assert launched_path.is_absolute()
        assert launched_path == Path(os.path.abspath(wf_dir / "review-pr.yaml"))
        assert calls[0]["cwd"] == execution_root

    async def test_workflow_input_named_like_launch_dir_cannot_override_it(
        self, conductor_home: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """A caller-supplied input value -- even one literally named
        ``cwd`` -- can never reach ``launch_background``'s ``cwd=``: that
        keyword only ever carries the server's own frozen
        ``options.launch_dir``, decided at startup and independent of any
        per-call argument."""
        cwd_yaml = textwrap.dedent("""\
            workflow:
              name: cwd-echo
              description: Accepts an input literally named cwd.
              entry_point: worker
              input:
                cwd:
                  type: string
                  required: true
            agents:
              - name: worker
                prompt: "Echo {{ cwd }}"
                output:
                  result:
                    type: string
            output:
              result: "{{ worker.output.result }}"
            """)
        entry = write_path_registry(tmp_path, name="official", workflows={"cwd-echo": cwd_yaml})
        registries_config = RegistriesConfig(registries={"official": entry})
        attacker_supplied_dir = tmp_path / "attacker-supplied"
        attacker_supplied_dir.mkdir()
        options = ServeOptions(launch_dir=tmp_path)
        catalogue = build_catalogue(options, registries_config=registries_config)

        calls: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(calls)
        )

        await invoke_workflow_tool(
            "cwd_echo",
            {"cwd": str(attacker_supplied_dir), "_wait_seconds": 0},
            catalogue=catalogue,
            options=options,
            tracker=LaunchTracker(),
            registries_config=registries_config,
        )

        assert len(calls) == 1
        # The workflow's own declared `cwd` input travels as an ordinary
        # input value...
        assert calls[0]["inputs"] == {"cwd": str(attacker_supplied_dir)}
        # ...and never as the launch's actual working directory.
        assert calls[0]["cwd"] == options.launch_dir
        assert calls[0]["cwd"] != attacker_supplied_dir


# ---------------------------------------------------------------------------
# Declared registry requirements reach the pinned invocation fetch (#690)
# ---------------------------------------------------------------------------


class TestInvokeAcquiresDeclaredRequirements:
    """Catalogue construction stays metadata-only (tier-1 index schema);
    invocation fetches the workflow and its requirements at the pinned SHA
    before launching. Only GitHub transport/auth and the launch are faked."""

    _OWNER = "acme"
    _REPO = "workflows"
    _SHA = "c" * 40
    _MOVED_SHA = "d" * 40

    def _files(self) -> dict[str, bytes]:
        return {
            "index.yaml": textwrap.dedent(
                """\
                workflows:
                  triage:
                    description: Triage an issue.
                    path: flows/triage/workflow.yaml
                    requires: [shared-lib]
                    input:
                      issue:
                        type: number
                        required: true
                    mcp:
                      mode: async
                  shared-lib:
                    description: Shared helpers.
                    path: lib/shared/workflow.yaml
                    input: {}
                    mcp:
                      expose: false
                """
            ).encode(),
            "flows/triage/workflow.yaml": textwrap.dedent(
                """\
                workflow:
                  name: triage
                  entry_point: worker
                  input:
                    issue:
                      type: number
                      required: true
                agents:
                  - name: worker
                    prompt: "Triage {{ issue }}"
                    routes:
                      - to: $end
                """
            ).encode(),
            "flows/triage/scripts/run.py": b"import sharedpkg\n",
            "lib/shared/workflow.yaml": b"workflow:\n  name: shared-lib\n",
            "lib/shared/sharedpkg/__init__.py": b"VALUE = 1\n",
        }

    def _transport(
        self, *, unavailable: frozenset[str] = frozenset()
    ) -> tuple[Any, list[str], list[str], dict[str, bool]]:
        from tests.test_registry.test_integration import _make_github_http_get

        pinned_get, downloaded = _make_github_http_get(
            owner=self._OWNER,
            repo=self._REPO,
            sha=self._SHA,
            default_branch="main",
            files=self._files(),
            unavailable_paths=unavailable,
        )
        urls: list[str] = []
        state = {"moved": False}

        def _get(url: str, *args: object, **kwargs: object) -> object:
            urls.append(url)
            response = pinned_get(url, *args, **kwargs)
            if state["moved"] and url.endswith("/commits/main"):
                response.json.return_value = {"sha": self._MOVED_SHA}  # type: ignore[attr-defined]
            return response

        return _get, downloaded, urls, state

    def _catalogue(self, monkeypatch: pytest.MonkeyPatch, get: Any) -> tuple[RegistriesConfig, Any]:
        from unittest.mock import patch

        from conductor.registry.config import RegistryEntry, RegistryType

        monkeypatch.setattr("conductor.registry.github._get_auth_token", lambda: None)
        registries_config = RegistriesConfig(
            registries={
                "acme": RegistryEntry(
                    type=RegistryType.github, source=f"{self._OWNER}/{self._REPO}"
                )
            }
        )
        with patch("conductor.registry.github.httpx.get", side_effect=get):
            catalogue = build_catalogue(ServeOptions(), registries_config=registries_config)
        return registries_config, catalogue

    async def test_invocation_fetches_requirements_at_catalogue_sha_before_launch(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from conductor.registry.cache import _read_readiness_marker, _sentinel_path

        get, downloaded, urls, state = self._transport()
        registries_config, catalogue = self._catalogue(monkeypatch, get)

        assert set(catalogue.reverse) == {"triage"}
        assert downloaded == ["index.yaml"]
        sha_root = conductor_home / "cache" / "registries" / "acme" / self._SHA[:12]
        assert not sha_root.exists()

        state["moved"] = True
        urls.clear()
        launched: list[dict[str, Any]] = []
        record_launch = _make_fake_launch_background(launched)

        def _launch(**kwargs: Any) -> BackgroundLaunch:
            assert (sha_root / "lib/shared/sharedpkg/__init__.py").is_file()
            assert (sha_root / "flows/triage/scripts/run.py").is_file()
            assert _read_readiness_marker(_sentinel_path("acme", self._SHA, "triage")) == {
                "shared-lib": "lib/shared/workflow.yaml"
            }
            assert _read_readiness_marker(_sentinel_path("acme", self._SHA, "shared-lib")) == {}
            return record_launch(**kwargs)

        monkeypatch.setattr("conductor.mcp.serve.invoke.launch_background", _launch)
        with patch("conductor.registry.github.httpx.get", side_effect=get):
            await invoke_workflow_tool(
                "triage",
                {"issue": 7, "_wait_seconds": 0},
                catalogue=catalogue,
                options=ServeOptions(),
                tracker=LaunchTracker(),
                registries_config=registries_config,
            )

        assert len(launched) == 1
        assert launched[0]["workflow_path"] == sha_root / "flows/triage/workflow.yaml"
        raw = [url for url in urls if url.startswith("https://raw.githubusercontent.com/")]
        assert raw and all(f"/{self._SHA}/" in url for url in raw)
        assert not any(self._MOVED_SHA in url for url in urls)
        assert not any(url.endswith("/commits/main") for url in urls)

    async def test_requirement_failure_prevents_launch(
        self, conductor_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from unittest.mock import patch

        from conductor.registry.cache import _sentinel_path
        from conductor.registry.errors import RegistryError

        failing = "lib/shared/sharedpkg/__init__.py"
        get, _downloaded, _urls, _state = self._transport(unavailable=frozenset({failing}))
        registries_config, catalogue = self._catalogue(monkeypatch, get)
        launched: list[dict[str, Any]] = []
        monkeypatch.setattr(
            "conductor.mcp.serve.invoke.launch_background", _make_fake_launch_background(launched)
        )

        with (
            patch("conductor.registry.github.httpx.get", side_effect=get),
            pytest.raises(RegistryError, match=failing),
        ):
            await invoke_workflow_tool(
                "triage",
                {"issue": 7},
                catalogue=catalogue,
                options=ServeOptions(),
                tracker=LaunchTracker(),
                registries_config=registries_config,
            )

        assert launched == []
        assert not _sentinel_path("acme", self._SHA, "triage").exists()
