"""Registered secrets stay out of decision diagnostics."""

import logging

import pytest
from copilot import JsonRpcError

from conductor import redaction
from conductor.engine.workflow import WorkflowEngine
from conductor.events import WorkflowEventEmitter
from conductor.providers.copilot_decisions import decision_failure, outcome_from_rpc_error
from conductor.redaction import REDACTED_MARKER, RunRedactor
from tests.test_engine.test_decision_workflow import TRIAGE, DecisionFake, _collect, _config
from tests.test_providers.test_copilot_decisions import FakeTransport, _provider, _request


@pytest.mark.parametrize("structured", [False, True])
async def test_rpc_diagnostics_scrub_before_truncation_and_events(
    structured: bool, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "boundary-secret\nwith  whitespace-and-a-long-suffix"
    diagnostic = "x" * 280 + secret
    redactor = RunRedactor()
    redactor.register([secret])
    token = redaction.set_current(redactor)
    try:
        caplog.set_level(logging.INFO, logger="conductor.engine.workflow")
        error = JsonRpcError(
            -32000,
            diagnostic,
            {"kind": "invalidRequest", "violations": [{"path": "", "rule": diagnostic}]}
            if structured
            else None,
        )
        outcome = outcome_from_rpc_error(_request(), error)
        emitter = WorkflowEventEmitter()
        emitter.set_redactor(redactor)
        events = _collect(emitter)
        engine = WorkflowEngine(
            _config(TRIAGE),
            DecisionFake(lambda _request: outcome),
            event_emitter=emitter,
            redactor=redactor,
        )
        await engine.run({"ticket": secret})
        completed = next(event for event in events if event.type == "agent_completed")
        diagnostic_logs = [
            record.getMessage()
            for record in caplog.records
            if "Decision step 'triage'" in record.getMessage()
        ]
        assert len(diagnostic_logs) == 1
        for text in (outcome.error, str(completed.data), diagnostic_logs[0]):
            assert "boundary-secret" not in (text or "")
            assert "with  whitespace" not in (text or "")
        assert REDACTED_MARKER in (outcome.error or "")
        assert engine.context.agent_outputs["triage"]["error"] == outcome.error
    finally:
        redaction.reset_current(token)


async def test_direct_diagnostic_logs_are_scrubbed(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "registered-log-secret"
    redactor = RunRedactor()
    redactor.register([secret])
    token = redaction.set_current(redactor)
    try:
        caplog.set_level(logging.DEBUG)
        transport = FakeTransport()
        transport.handlers["models.list"] = lambda _p: RuntimeError(secret)
        provider, _ = _provider(transport)
        await provider.ask_decisions(_request(context=secret))
        assert transport.params("decisions.ask")[0]["context"]["text"] == secret
        outcome = decision_failure(_request(), "unavailable", secret)

        def fail(_request):
            redactor.register([secret])
            return outcome

        engine = WorkflowEngine(_config(TRIAGE), DecisionFake(fail), redactor=redactor)
        await engine.run({"ticket": secret})
        records = [
            record.getMessage()
            for record in caplog.records
            if record.name in {"conductor.providers.copilot", "conductor.engine.workflow"}
            and (
                "decision-model discovery failed" in record.getMessage()
                or "Decision step 'triage'" in record.getMessage()
            )
        ]
        assert len(records) == 2
        assert all(secret not in text and REDACTED_MARKER in text for text in records)
        assert outcome.error is not None and secret in outcome.error
    finally:
        redaction.reset_current(token)
