"""Reader shutdown errors must escape terminal arbitration."""

import asyncio

import pytest

from conductor.config.schema import GateOption, HumanGateStepDef, WorkflowConfig, WorkflowDef
from conductor.engine.workflow import WorkflowEngine
from conductor.providers.copilot import CopilotProvider


async def test_reader_cleanup_failure_is_not_discarded(monkeypatch) -> None:
    config = WorkflowConfig(
        workflow=WorkflowDef(name="cleanup", entry_point="review"),
        agents=[
            HumanGateStepDef(
                name="review",
                prompt="Approve?",
                options=[GateOption(label="Approve", value="approve", route="$end")],
                timeout={"after": "1s", "choose": "approve"},
            )
        ],
    )
    engine = WorkflowEngine(config, CopilotProvider(mock_handler=lambda *a: {}))
    clock = [1_700_000_000.0]
    engine._gate_clock = lambda: clock[0]
    engine._gate_poll_interval = 0.001

    async def _reader(prompt, resolver) -> None:
        clock[0] += 2
        try:
            await asyncio.Event().wait()
        finally:
            raise RuntimeError("Terminal reader failed to stop")

    monkeypatch.setattr(engine, "_terminal_gate_arm", _reader)
    with pytest.raises(Exception, match="Terminal reader failed to stop"):
        await engine.run({})
