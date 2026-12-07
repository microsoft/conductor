"""Tests for ``conductor.gate_resolution`` (single-winner gate arbitration)."""

from __future__ import annotations

import ast
import asyncio
import threading
from pathlib import Path

import pytest

from conductor import gate_resolution
from conductor.gate_resolution import (
    GateResolver,
    GateSubmission,
    remaining_seconds,
    validate_deadline_seconds,
)


class _Clock:
    """A controllable wall clock (monotonic time is never consulted)."""

    def __init__(self, now: float = 1_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


def _answer(value: str = "approve", prompt_id: str | None = "g:1") -> GateSubmission:
    return GateSubmission(channel="web", value=value, label=value.title(), prompt_id=prompt_id)


class TestLeafModule:
    def test_imports_only_the_standard_library(self) -> None:
        tree = ast.parse(Path(gate_resolution.__file__).read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                assert not (node.module or "").startswith("conductor")
            elif isinstance(node, ast.Import):
                assert not any(alias.name.startswith("conductor") for alias in node.names)


class TestDeadlineBoundaries:
    def test_answer_before_deadline_wins(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id="g:1", deadline=1_010.0, clock=clock)
        clock.now = 1_009.999

        result = resolver.claim(_answer())

        assert result.accepted
        winner = resolver.winner
        assert winner is not None
        assert (winner.channel, winner.value, winner.accepted_at) == ("web", "approve", 1_009.999)

    def test_answer_at_the_deadline_loses_to_the_timeout(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id="g:1", deadline=1_010.0, clock=clock)
        clock.now = 1_010.0

        result = resolver.claim(_answer())

        assert (result.accepted, result.reason) == (False, "expired")
        winner = resolver.winner
        assert winner is not None and winner.channel == "timeout"
        assert winner.accepted_at == 1_010.0

    def test_untimed_resolver_never_times_out(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id=None, clock=clock)
        clock.now += 10**9

        assert resolver.claim_timeout() is False
        assert resolver.remaining() is None
        assert resolver.claim(_answer(prompt_id=None)).accepted


class TestWallClock:
    def test_forward_jump_is_noticed_without_monotonic_progress(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id="g:1", deadline=1_000.0 + 3600, clock=clock)
        assert resolver.claim_timeout() is False

        clock.now += 7200  # e.g. the laptop slept through the deadline

        assert resolver.claim_timeout() is True
        assert resolver.remaining() == 0.0

    def test_backward_jump_extends_remaining_time(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id="g:1", deadline=1_100.0, clock=clock)
        clock.now = 900.0

        assert resolver.remaining() == 200.0

    async def test_waiter_wakes_on_a_jump_within_one_poll(self) -> None:
        clock = _Clock()
        resolver = GateResolver(
            prompt_id="g:1", deadline=1_000.0 + 3600, clock=clock, poll_interval=0.02
        )
        waiter = asyncio.create_task(resolver.wait())
        await asyncio.sleep(0.05)
        assert not waiter.done()

        clock.now += 3600

        winner = await asyncio.wait_for(waiter, timeout=1.0)
        assert winner.channel == "timeout"


class TestSingleWinner:
    @pytest.mark.parametrize("restored", [False, True])
    async def test_winner_input_is_defensively_copied_and_immutable(self, restored: bool) -> None:
        inputs = {"feedback": "accepted"}
        submission = GateSubmission(
            channel="restored" if restored else "web", additional_input=inputs, prompt_id="g:1"
        )
        inputs["feedback"] = "changed before claim"
        resolver = GateResolver(prompt_id="g:1", clock=_Clock())
        if restored:
            resolver.resolve_restored(submission)
        else:
            assert resolver.claim(submission).accepted
        inputs["feedback"] = "changed after claim"

        winner = resolver.winner
        assert winner is not None
        assert winner.additional_input == {"feedback": "accepted"}
        with pytest.raises(TypeError):
            winner.additional_input["feedback"] = "changed through winner"  # type: ignore[index]
        returned = await resolver.wait()
        with pytest.raises(TypeError):
            returned.additional_input["feedback"] = "changed through wait"  # type: ignore[index]
        assert resolver.winner is winner
        assert winner.additional_input == {"feedback": "accepted"}

    def test_duplicate_claim_is_refused(self) -> None:
        resolver = GateResolver(prompt_id="g:1", clock=_Clock())

        assert resolver.claim(_answer("approve")).accepted
        second = resolver.claim(_answer("reject"))

        assert (second.accepted, second.reason) == (False, "resolved")
        winner = resolver.winner
        assert winner is not None and winner.value == "approve"

    def test_stale_prompt_is_refused(self) -> None:
        resolver = GateResolver(prompt_id="g:2", clock=_Clock())

        result = resolver.claim(_answer(prompt_id="g:1"))

        assert (result.accepted, result.reason) == (False, "stale")
        assert resolver.winner is None

    def test_closed_resolver_refuses(self) -> None:
        resolver = GateResolver(prompt_id="g:1", clock=_Clock())
        resolver.close()

        assert resolver.claim(_answer()).reason == "closed"

    def test_timer_cannot_displace_an_accepted_answer(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id="g:1", deadline=1_010.0, clock=clock)
        assert resolver.claim(_answer()).accepted

        clock.now = 2_000.0

        assert resolver.claim_timeout() is False
        winner = resolver.winner
        assert winner is not None and winner.channel == "web"

    async def test_answer_accepted_before_expiry_but_observed_after_still_wins(self) -> None:
        clock = _Clock()
        resolver = GateResolver(prompt_id="g:1", deadline=1_010.0, clock=clock, poll_interval=0.01)
        assert resolver.claim(_answer()).accepted
        clock.now = 5_000.0  # the awaiting task only resumes after the deadline

        winner = await asyncio.wait_for(resolver.wait(), timeout=1.0)

        assert winner.channel == "web"
        assert winner.accepted_at == 1_000.0

    def test_concurrent_claims_from_threads_have_one_winner(self) -> None:
        resolver = GateResolver(prompt_id="g:1", deadline=10**12, clock=_Clock())
        barrier = threading.Barrier(8)
        accepted: list[bool] = []
        lock = threading.Lock()

        def _claim(i: int) -> None:
            barrier.wait()
            result = resolver.claim(_answer(f"v{i}"))
            with lock:
                accepted.append(result.accepted)

        threads = [threading.Thread(target=_claim, args=(i,)) for i in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(5)

        assert accepted.count(True) == 1

    async def test_claim_from_another_thread_wakes_the_waiter(self) -> None:
        resolver = GateResolver(prompt_id="g:1", clock=_Clock(), poll_interval=30)
        waiter = asyncio.create_task(resolver.wait())
        await asyncio.sleep(0)

        threading.Thread(target=resolver.claim, args=(_answer(),)).start()

        winner = await asyncio.wait_for(waiter, timeout=2.0)
        assert winner.value == "approve"

    async def test_cancelled_waiter_leaves_state_untouched(self) -> None:
        resolver = GateResolver(prompt_id="g:1", deadline=10**12, clock=_Clock())
        waiter = asyncio.create_task(resolver.wait())
        await asyncio.sleep(0)
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter

        assert resolver.winner is None
        assert resolver.claim(_answer()).accepted

    def test_restored_winner_bypasses_the_deadline(self) -> None:
        clock = _Clock(5_000.0)
        resolver = GateResolver(prompt_id="g:9", deadline=1_010.0, clock=clock)

        resolver.resolve_restored(
            GateSubmission(channel="restored", value="approve", accepted_at=1_005.0)
        )

        winner = resolver.winner
        assert winner is not None and winner.channel == "restored"
        assert resolver.claim_timeout() is False


class TestHelpers:
    def test_remaining_seconds_is_never_negative(self) -> None:
        assert remaining_seconds(10.0, 20.0) == 0.0
        assert remaining_seconds(None, 20.0) is None

    @pytest.mark.parametrize("value", [float("inf"), float("nan"), -1.0])
    def test_rejects_unusable_durations(self, value: float) -> None:
        with pytest.raises(ValueError):
            validate_deadline_seconds(value)

    def test_rejects_non_finite_deadline(self) -> None:
        with pytest.raises(ValueError):
            GateResolver(prompt_id=None, deadline=float("inf"))
