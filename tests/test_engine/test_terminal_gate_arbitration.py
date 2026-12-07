"""Terminal submissions claim before reader results reach the event loop."""

from __future__ import annotations

import asyncio
import io
import os
import sys
import threading
from collections.abc import Callable
from typing import Any
from unittest.mock import MagicMock

import pytest

from conductor.config.schema import (
    QuestionDef,
    QuestionsStepDef,
    RouteDef,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.console import make_console
from conductor.engine.workflow import WorkflowEngine
from conductor.gate_resolution import GateResolver, GateSubmission
from conductor.gates import input as gate_input
from conductor.gates.human import (
    GateChoice,
    GatePrompt,
    GateResponse,
    HumanGateHandler,
    read_on_daemon_thread,
)
from conductor.providers.copilot import CopilotProvider


async def _until(predicate: Callable[[], bool]) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.001)


@pytest.mark.parametrize("cooperative", [False, True])
async def test_stdin_guard_blocks_plain_and_cooperative_readers(
    monkeypatch: pytest.MonkeyPatch, cooperative: bool
) -> None:
    def _blocked() -> None:
        raise RuntimeError("previous reader is still alive")

    monkeypatch.setattr(gate_input, "ensure_stdin_available", _blocked)
    with pytest.raises(RuntimeError, match="previous reader is still alive"):
        await read_on_daemon_thread(
            lambda: pytest.fail("A blocked reader must not start"),
            cancel_event=threading.Event() if cooperative else None,
        )


@pytest.mark.skipif(sys.platform == "win32", reason="Uses the POSIX pipe reader")
@pytest.mark.parametrize("feedback", [None, "single", "multiline"])
async def test_complete_terminal_answer_claims_before_delayed_loop_delivery(
    monkeypatch: pytest.MonkeyPatch, feedback: str | None
) -> None:
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(stream, "isatty", lambda: feedback == "multiline")
    output = io.StringIO()
    handler = HumanGateHandler(console=make_console(file=output))
    engine = object.__new__(WorkflowEngine)
    engine.gate_handler = handler
    now = [100.0]
    resolver = GateResolver(prompt_id="presentation", deadline=110.0, clock=lambda: now[0])
    prompt = GatePrompt(
        name="review",
        prompt="Choose",
        choices=[
            GateChoice(
                value="answer",
                label="Answer",
                prompt_for="feedback" if feedback else None,
                multiline=feedback == "multiline",
            )
        ],
        prompt_id="presentation",
        cooperative_input=True,
    )
    loop = asyncio.get_running_loop()
    notify = loop.call_soon_threadsafe
    held: list[tuple[Callable[..., Any], tuple[Any, ...], Any]] = []
    notifications = 0
    delivery_held = threading.Event()

    def _delay_final_delivery(callback: Callable[..., Any], *args: Any, context: Any = None) -> Any:
        nonlocal notifications
        if getattr(callback, "__name__", "") == "_settle":
            notifications += 1
            if notifications == (2 if feedback else 1):
                held.append((callback, args, context))
                delivery_held.set()
                return None
        return notify(callback, *args, context=context)

    monkeypatch.setattr(loop, "call_soon_threadsafe", _delay_final_delivery)
    task = asyncio.create_task(WorkflowEngine._terminal_gate_arm(engine, prompt, resolver))
    try:
        os.write(write_fd, b"1\n")
        if feedback:
            await _until(lambda: "Please provide feedback:" in output.getvalue())
            assert resolver.winner is None
            os.write(
                write_fd, b"first line\nsecond line\n.\n" if feedback == "multiline" else b"text\n"
            )
        await _until(delivery_held.is_set)
        assert not task.done()
        winner = resolver.winner
        assert winner is not None
        assert winner.channel == "terminal"
        assert winner.accepted_at == 100.0
        assert winner.additional_input == (
            {"feedback": "first line\nsecond line"}
            if feedback == "multiline"
            else {"feedback": "text"}
            if feedback
            else {}
        )
        now[0] = 111.0
        assert not resolver.claim_timeout()
        assert not resolver.claim(
            GateSubmission(channel="web", value="other", prompt_id="presentation")
        ).accepted
        for callback, args, context in held:
            notify(callback, *args, context=context)
        await asyncio.wait_for(task, 5)
        assert resolver.winner is winner
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        os.close(write_fd)
        stream.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Uses the POSIX pipe reader")
@pytest.mark.parametrize("answer", ["", " \t"])
async def test_invalid_required_feedback_does_not_claim_before_delayed_delivery(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stream)
    output = io.StringIO()
    handler = HumanGateHandler(console=make_console(file=output))
    engine = object.__new__(WorkflowEngine)
    engine.gate_handler = handler
    now = [100.0]
    resolver = GateResolver(prompt_id="presentation", deadline=110.0, clock=lambda: now[0])

    def _required(response: GateResponse) -> str | None:
        if not response.additional_input.get("answer", "").strip():
            return "This question is required; please provide an answer."
        return None

    prompt = GatePrompt(
        name="questions",
        prompt="Required question",
        choices=[GateChoice(value="__free_text__", label="Write your own", prompt_for="answer")],
        prompt_id="presentation",
        cooperative_input=True,
        validate_response=_required,
    )
    loop = asyncio.get_running_loop()
    notify = loop.call_soon_threadsafe
    held: list[tuple[Callable[..., Any], tuple[Any, ...], Any]] = []
    notifications = 0
    delivery_held = threading.Event()

    def _delay_feedback(callback: Callable[..., Any], *args: Any, context: Any = None) -> Any:
        nonlocal notifications
        if getattr(callback, "__name__", "") == "_settle":
            notifications += 1
            if notifications == 2:
                held.append((callback, args, context))
                delivery_held.set()
                return None
        return notify(callback, *args, context=context)

    monkeypatch.setattr(loop, "call_soon_threadsafe", _delay_feedback)
    task = asyncio.create_task(WorkflowEngine._terminal_gate_arm(engine, prompt, resolver))
    try:
        os.write(write_fd, b"1\n")
        await _until(lambda: "Please provide answer:" in output.getvalue())
        os.write(write_fd, f"{answer}\n".encode())
        await _until(delivery_held.is_set)
        assert resolver.winner is None
        now[0] = 111.0
        assert resolver.claim_timeout()
        for callback, args, context in held:
            notify(callback, *args, context=context)
        await _until(lambda: "This question is required" in output.getvalue())
        assert resolver.winner is not None
        assert resolver.winner.channel == "timeout"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        os.close(write_fd)
        stream.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Uses the POSIX pipe reader")
async def test_invalid_selection_and_incomplete_feedback_do_not_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stream)
    output = io.StringIO()
    handler = HumanGateHandler(console=make_console(file=output))
    engine = object.__new__(WorkflowEngine)
    engine.gate_handler = handler
    now = [100.0]
    resolver = GateResolver(prompt_id="presentation", deadline=110.0, clock=lambda: now[0])
    prompt = GatePrompt(
        name="review",
        prompt="Choose",
        choices=[GateChoice(value="answer", label="Answer", prompt_for="feedback")],
        prompt_id="presentation",
        cooperative_input=True,
    )
    task = asyncio.create_task(WorkflowEngine._terminal_gate_arm(engine, prompt, resolver))
    try:
        os.write(write_fd, b"invalid\n")
        await _until(lambda: "Please select one of the available options" in output.getvalue())
        assert resolver.winner is None
        os.write(write_fd, b"1\n")
        await _until(lambda: "Please provide feedback:" in output.getvalue())
        os.write(write_fd, b"unfinished feedback")
        assert resolver.winner is None
        now[0] = 111.0
        assert resolver.claim_timeout()
        os.write(write_fd, b"\n")
        await asyncio.wait_for(task, 5)
        assert resolver.winner is not None
        assert resolver.winner.channel == "timeout"
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        os.close(write_fd)
        stream.close()


def _question_engine(output: io.StringIO, *, timed: bool) -> WorkflowEngine:
    agent = QuestionsStepDef(
        name="ask",
        questions=[
            QuestionDef(
                id="q1",
                text="Required?",
                required=True,
                default="fallback" if timed else None,
                multiline=False,
            )
        ],
        allow_back=False,
        allow_skip=True,
        allow_skip_all=True,
        allow_abort=False,
        routes=[RouteDef(to="$end")],
    )
    if timed:
        agent = QuestionsStepDef.model_validate(
            {**agent.model_dump(), "timeout": {"after": "10s", "choose": "recommended"}}
        )
    config = WorkflowConfig(
        workflow=WorkflowDef(name="required-question", entry_point="ask"),
        agents=[agent],
        output={"answer": "{{ ask.output.answers.q1 }}"},
    )
    engine = WorkflowEngine(config, CopilotProvider(mock_handler=lambda *args: {}))
    engine.gate_handler.console = make_console(file=output)
    engine._gate_poll_interval = 0.001
    return engine


@pytest.mark.skipif(sys.platform == "win32", reason="Uses the POSIX pipe reader")
@pytest.mark.parametrize("answer", ["", " \t", "valid"])
async def test_question_engine_validates_before_delayed_reader_delivery(
    monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stream)
    output = io.StringIO()
    engine = _question_engine(output, timed=True)
    now = [100.0]
    engine._gate_clock = lambda: now[0]
    loop = asyncio.get_running_loop()
    notify = loop.call_soon_threadsafe
    held: list[tuple[Callable[..., Any], tuple[Any, ...], Any]] = []
    notifications = 0
    delivery_held = threading.Event()

    def _delay_feedback(callback: Callable[..., Any], *args: Any, context: Any = None) -> Any:
        nonlocal notifications
        if getattr(callback, "__name__", "") == "_settle":
            notifications += 1
            if notifications == 2:
                held.append((callback, args, context))
                delivery_held.set()
                return None
        return notify(callback, *args, context=context)

    monkeypatch.setattr(loop, "call_soon_threadsafe", _delay_feedback)
    task = asyncio.create_task(engine.run({}))
    try:
        os.write(write_fd, b"1\n")
        await _until(lambda: "Please provide answer:" in output.getvalue())
        prepared = engine._prepared_gate
        assert prepared is not None
        os.write(write_fd, f"{answer}\n".encode())
        await _until(delivery_held.is_set)
        winner = prepared.resolver.winner
        if answer.strip():
            assert winner is not None
            assert winner.additional_input == {"answer": "valid"}
            assert winner.channel == "terminal"
        else:
            assert winner is None
        now[0] = 111.0
        result = await asyncio.wait_for(task, 5)
        assert result == {"answer": "valid" if answer.strip() else "fallback"}
        assert engine.context.agent_outputs["ask"]["resolved_by"] == (
            "human" if answer.strip() else "timeout"
        )
        for callback, args, context in held:
            notify(callback, *args, context=context)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        os.close(write_fd)
        stream.close()


@pytest.mark.skipif(sys.platform == "win32", reason="Uses the POSIX pipe reader")
@pytest.mark.parametrize("selection", [b"2\n", b"3\n"])
async def test_question_engine_does_not_claim_required_skip_navigation(
    monkeypatch: pytest.MonkeyPatch, selection: bytes
) -> None:
    read_fd, write_fd = os.pipe()
    stream = os.fdopen(read_fd, encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", stream)
    monkeypatch.setattr(stream, "isatty", lambda: True)
    output = io.StringIO()
    engine = _question_engine(output, timed=False)
    engine._web_dashboard = MagicMock()
    task = asyncio.create_task(engine.run({}))
    try:
        os.write(write_fd, selection)
        await _until(lambda: "cannot be skipped." in output.getvalue())
        prepared = engine._prepared_gate
        assert prepared is not None
        assert prepared.resolver.winner is None
        os.write(write_fd, b"1\n")
        await _until(lambda: "Please provide answer:" in output.getvalue())
        os.write(write_fd, b"valid\n")
        assert await asyncio.wait_for(task, 5) == {"answer": "valid"}
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        os.close(write_fd)
        stream.close()
