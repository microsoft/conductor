"""Engine-to-Docker regression coverage for one reserved validation cycle."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from conductor.config.schema import (
    AgentDef,
    OutputField,
    RouteDef,
    RuntimeConfig,
    ValidatorConfig,
    WorkflowConfig,
    WorkflowDef,
)
from conductor.engine.workflow import AgentRealm, WorkflowEngine
from conductor.events import WorkflowEvent, WorkflowEventEmitter
from conductor.execution.docker import DockerRunnerBackend
from conductor.execution.types import RunSpec
from tests.test_execution.test_docker_agent_realm import _bundle, _rows, _spec


@pytest.mark.parametrize(
    ("mode", "answer", "scoped", "attempts"),
    [
        ("pass", "original", True, 0),
        ("partial", "original", True, 0),
        ("old", "revised", False, 1),
        ("old-competing", "revised", False, 1),
        ("refuse", "revised", True, 2),
        ("lost", "original", True, 1),
        ("competing", "revised", True, 1),
        ("cancelled", None, True, 0),
    ],
)
async def test_validation_retains_runner_and_falls_back_only_before_model_call(
    fake_realm: tuple[DockerRunnerBackend, Path, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    answer: str | None,
    scoped: bool,
    attempts: int,
) -> None:
    # Requirement: competition cannot redirect correction; ambiguous dispatch cannot duplicate it.
    backend, log, _ = fake_realm
    backend._cli_env.update(
        FAKE_DOCKER_SCENARIO=f"validator-{mode}",
        FAKE_DOCKER_CWD_REPLY='{"status":"selected","index":0}',
        FAKE_DOCKER_CWD_RC="0",
    )
    if scoped:
        backend._cli_env["FAKE_DOCKER_FEATURES"] = "interrupt,validator_continuation"
    lease = await backend.prepare_run(RunSpec(run_id="validator", bundle=_bundle(tmp_path)))
    agent = AgentDef(
        name="writer",
        provider="openai",
        model="gpt-4.1",
        prompt="Write the initial draft",
        output={"answer": OutputField(type="string")},
        validator=ValidatorConfig(criteria="Grade the draft."),
        routes=[RouteDef(to="$end")],
    )
    events: list[WorkflowEvent] = []
    emitter = WorkflowEventEmitter()
    emitter.subscribe(events.append)
    engine = WorkflowEngine(
        WorkflowConfig(
            workflow=WorkflowDef(
                name="validator",
                entry_point="writer",
                runtime=RuntimeConfig(provider="openai"),
            ),
            agents=[agent],
            output={"answer": "{{ writer.output.answer }}"},
        ),
        event_emitter=emitter,
    )
    spec = _spec()
    realm = AgentRealm(
        backend=backend,
        lease=lease,
        execution=spec.execution,
        env_overlay={},
        credential_resolver=lambda _: {"api_key": "test-key"},
        image="runner:2",
        name="docker",
    )
    monkeypatch.setattr(engine, "_agent_realm", lambda *_args, **_kwargs: realm)
    grading = asyncio.Event()
    allow_grade = asyncio.Event()

    async def grader_barrier(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            grading.set()
            await allow_grade.wait()
            writer.write(b"1")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(grader_barrier, "127.0.0.1", 0)
    run: asyncio.Task[dict[str, Any]] | None = None
    try:
        if mode in {"competing", "cancelled"}:
            backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
            run = asyncio.create_task(engine.run({}))
            await asyncio.wait_for(grading.wait(), 20)
            backend._cli_env.pop("FAKE_DOCKER_RELEASE_PORT")
            if mode == "cancelled":
                run.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await run
                result = None
                assert (await backend.run_agent(spec, lease)).content == {"answer": "agent"}
            else:
                assert (await backend.run_agent(spec, lease)).content == {"answer": "agent"}
                allow_grade.set()
                result = await run
        elif mode == "old-competing":
            # Free the earlier pool entry after primary completes but before grading.
            backend._cli_env["FAKE_DOCKER_RELEASE_PORT"] = str(server.sockets[0].getsockname()[1])
            earlier = asyncio.create_task(backend.run_agent(spec, lease))
            await asyncio.wait_for(grading.wait(), 20)
            backend._cli_env.pop("FAKE_DOCKER_RELEASE_PORT")
            execute = backend._execute_agent

            async def release_earlier(spec, *args, **kwargs):
                result = await execute(spec, *args, **kwargs)
                if spec.name == "writer":
                    allow_grade.set()
                    assert (await earlier).content == {"answer": "agent"}
                return result

            monkeypatch.setattr(backend, "_execute_agent", release_earlier)
            try:
                result = await engine.run({})
            finally:
                allow_grade.set()
                await earlier
        else:
            result = await engine.run({})
        assert result == (None if answer is None else {"answer": answer})

        calls = [
            (row["argv"][2], json.loads(row["stdin"]))
            for row in _rows(log)
            if row["argv"][-2:] == ["-m", "conductor.runner.bridge"]
        ]
        primary, grader, *corrections = [
            call for call in calls if (call[1]["agent"]["name"].startswith("writer"))
        ]
        assert len(corrections) == attempts
        assert all(container == primary[0] for container, _ in [grader, *corrections])
        assert ("retain_continuation" in primary[1]) is scoped
        assert "continuation_handle" not in grader[1]
        assert grader[1]["tools"] == [] and grader[1]["mcp_servers"] is None
        if corrections:
            first = corrections[0][1]
            assert ("continuation_handle" in first) is scoped
            assert ("Write the initial draft" in first["rendered_prompt"]) is not scoped
            assert "fix the draft" in first["rendered_prompt"]
        if mode == "refuse":
            assert "continuation_handle" not in corrections[1][1]
            assert "Write the initial draft" in corrections[1][1]["rendered_prompt"]
        if mode in {"competing", "cancelled", "old-competing"}:
            assert (
                next(container for container, body in calls if body["agent"]["name"] == "agent")
                != primary[0]
            )
        if mode in {"pass", "partial"}:
            releases = [row for row in _rows(log) if "--release-continuation" in row["argv"]]
            assert [row["argv"][2] for row in releases] == [primary[0]]
        if mode == "partial":
            # Requirement: a returned partial rejection cannot trigger correction or pin a runner.
            grader_events = [e.data for e in events if e.type == "agent_validator_complete"]
            assert [data["passed"] for data in grader_events] == [False]
            assert (await backend.run_agent(spec, lease)).content == {"answer": "agent"}
            assert _rows(log)[-1]["argv"][2] == primary[0]
        if mode in {"competing", "refuse"}:
            prompts = [event.data for event in events if event.type == "agent_prompt_rendered"]
            assert [prompt["continuation"] for prompt in prompts] == [
                False,
                mode == "competing",
            ]
        assert "ec" * 16 not in repr(events)
    finally:
        allow_grade.set()
        if run is not None and not run.done():
            run.cancel()
            await asyncio.gather(run, return_exceptions=True)
        server.close()
        await server.wait_closed()
        await backend.finalize_run(lease, "succeeded")
