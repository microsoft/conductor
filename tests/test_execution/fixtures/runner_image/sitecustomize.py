"""Test-only model provider installed in a real runner container."""

import asyncio
import os
import subprocess
import sys
from contextlib import suppress
from pathlib import Path
from uuid import uuid4

from pydantic import model_validator

from conductor.aca_runner import server
from conductor.exceptions import ProviderError
from conductor.mcp.manager import MCPManager
from conductor.providers._pydantic_ai.retry import RetryConfig, execute_with_retry
from conductor.providers.base import AgentOutput
from conductor.telemetry.guards import current_tracer_provider

_MCP_PEER = """
from mcp.server import MCPServer

peer = MCPServer("runner-probe")

@peer.tool()
def probe() -> str:
    return "received"

peer.run(transport="stdio")
"""


class PreTraceRequest(server.RunnerAgentRequest):
    @model_validator(mode="before")
    @classmethod
    def reject_carrier(cls, payload):
        if "trace_context" in payload:
            raise ValueError("unexpected trace_context in pre-trace v2 request")
        return payload


if os.environ.get("CONDUCTOR_FIXTURE_PRE_TRACE_V2") == "true":
    server.RunnerAgentRequest = PreTraceRequest
    server.RUNNER_TRACE_CONTEXT_FEATURE = "fixture_pre_trace_v2"


class FixtureProvider:
    supports_continuation = True

    def __init__(self, **_settings):
        pass

    async def execute(self, agent, context, prompt, **kwargs):
        if os.environ.get("CONDUCTOR_FIXTURE_TRACE") != "true":
            return await self._execute(agent, context, prompt, **kwargs)

        callback = kwargs["event_callback"]
        if prompt == "trace:legacy":
            assert current_tracer_provider() is None
            event = {"tool_name": "legacy", "tool_call_id": "legacy-call"}
            callback("agent_tool_start", event)
            callback("agent_tool_complete", event)
            return AgentOutput(content={"answer": "legacy"}, raw_response=None)

        if agent.name.startswith("validator_probe"):
            phase = (
                "grade"
                if "passed" in agent.output
                else "correction"
                if kwargs.get("continuation_state")
                else "draft"
            )
        else:
            phase = prompt.split(": ", 1)[-1] if prompt.startswith("overlap: ") else prompt[6:]

        provider = current_tracer_provider()
        assert provider is not None, f"no negotiated SDK provider for {phase}"
        tracer = provider.get_tracer("conductor.docker.fixture")
        with tracer.start_as_current_span(
            f"fixture invocation {phase}",
            attributes={
                "fixture.runner": os.environ["HOSTNAME"],
                "fixture.invocation": uuid4().hex,
            },
        ):
            attempt = 0

            async def run_attempt():
                nonlocal attempt
                attempt += 1
                with tracer.start_as_current_span(f"chat {phase} attempt {attempt}"):
                    if phase == "retry" and attempt == 1:
                        raise ProviderError("fixture transient failure", is_retryable=True)
                if phase != "grade":
                    native = phase != "failed-tool"
                    event = {
                        "tool_name": phase,
                        "tool_call_id": f"{phase}-call",
                        "native_otel_spans_active": native,
                    }
                    callback("agent_tool_start", event)
                    if native:
                        with tracer.start_as_current_span(f"execute_tool {phase}"):
                            if phase == "correction":
                                # Exercise the SDK's global tracer on a reused runner.
                                manager = MCPManager()
                                try:
                                    await manager.connect_server(
                                        "srv", sys.executable, ["-I", "-c", _MCP_PEER]
                                    )
                                    assert await manager.call_tool("srv__probe", {}) == "received"
                                finally:
                                    await manager.close(strict=True)
                            callback("agent_tool_complete", event)
                    else:
                        callback("agent_tool_complete", {**event, "success": False})
                return await self._execute(agent, context, prompt, **kwargs)

            if phase == "retry":
                return await execute_with_retry(
                    run_attempt,
                    retry_config=RetryConfig(max_attempts=2, base_delay=0, jitter=0),
                    event_callback=callback,
                    agent_name=agent.name,
                )
            return await run_attempt()

    async def _execute(self, agent, context, prompt, **kwargs):
        callback = kwargs["event_callback"]
        callback("agent_message", {"content": "fixture-event"})
        if agent.name.startswith("validator_probe"):
            if "passed" in agent.output:
                assert kwargs.get("continuation_state") is None
                assert agent.tools == [] and kwargs["suppress_mcp_servers"]
                passed = agent.name.startswith("validator_probe_pass")
                return AgentOutput(
                    content={"passed": passed, "issues": [] if passed else ["fix the draft"]},
                    raw_response=None,
                )
            if state := kwargs.get("continuation_state"):
                assert state == ("primary draft",)
                assert "fix the draft" in prompt and "write the draft" not in prompt
                return AgentOutput(content={"answer": "corrected in realm"}, raw_response=None)
            return AgentOutput(
                content={"answer": "primary draft"},
                raw_response=None,
                continuation_state=("primary draft",),
            )
        if prompt == "read-cwd-marker":
            marker = subprocess.check_output(
                [sys.executable, "-I", "-S", "-c", "print(open('marker').read(), end='')"],
                cwd=agent.working_dir,
                text=True,
            )
            return AgentOutput(content={"answer": marker}, raw_response=None)
        if prompt.startswith("read-workspace: "):
            marker = subprocess.check_output(
                [
                    sys.executable,
                    "-I",
                    "-S",
                    "-c",
                    "from pathlib import Path; print(Path('result.txt').read_text(), end='')",
                ],
                cwd=agent.working_dir,
                text=True,
                timeout=10,
            )
            source = Path(prompt.removeprefix("read-workspace: ")).read_text(encoding="utf-8")
            return AgentOutput(content={"answer": marker, "source": source}, raw_response=None)
        if prompt.startswith("overlap:"):
            # A FIFO on the shared volume requires both runner processes to arrive.
            def meet_other_runner():
                fifo = Path("/workspace/main/overlap.fifo")
                with suppress(FileExistsError):
                    os.mkfifo(fifo)
                if prompt == "overlap: a":
                    with fifo.open("rb", buffering=0) as reader:
                        assert reader.read(1) == b"x"
                else:
                    with fifo.open("wb", buffering=0) as writer:
                        writer.write(b"x")

            await asyncio.wait_for(asyncio.to_thread(meet_other_runner), 15)
            return AgentOutput(content={"answer": "overlapped"}, raw_response=None)
        if prompt.startswith("interrupt:"):
            signal = kwargs["interrupt_signal"]
            await asyncio.wait_for(signal.wait(), 15)
            return AgentOutput(content={"answer": "interrupted"}, raw_response=None, partial=True)
        skill_paths = kwargs.get("skill_directories") or []
        skill = (Path(skill_paths[0]) / "SKILL.md").read_text() if skill_paths else ""
        artifact = Path("/workspace/main/artifact.txt")
        value = artifact.read_text().strip() if artifact.exists() else ""
        return AgentOutput(content={"answer": f"{value}|{skill.strip()}"}, raw_response=None)

    async def close(self):
        pass


server.CopilotProvider = FixtureProvider
server.OpenAIProvider = FixtureProvider
server.ClaudeProvider = FixtureProvider
