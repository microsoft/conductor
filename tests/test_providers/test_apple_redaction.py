"""Apple output diagnostics must not expose escaped or partially rendered secrets."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

from conductor import redaction
from conductor.config.schema import AgentDef, OutputField, RetryPolicy
from conductor.exceptions import ValidationError
from conductor.providers._apple.client import AppleClient
from conductor.providers.apple import AppleProvider

_SECRET = 'private-prefix"\\\n雪' + "x" * 220
_USAGE = {
    "input_tokens": 10,
    "output_tokens": 5,
    "cache_read_tokens": 0,
    "last_call_input_tokens": 10,
}


@pytest.fixture
def request_helper(tmp_path: Path) -> Iterator[AsyncMock]:
    scrubber = redaction.RunRedactor()
    scrubber.register([_SECRET])
    token = redaction.set_current(scrubber)
    try:
        with patch.object(AppleClient, "lease") as lease:
            request = AsyncMock()
            lease.return_value.__aenter__.return_value = SimpleNamespace(
                description={"available": True, "context_size": 4096},
                request=request,
                cwd=str(tmp_path),
            )
            yield request
    finally:
        redaction.reset_current(token)


async def test_structured_message_scrubs_decoded_values_only_for_events(
    request_helper: AsyncMock,
) -> None:
    content = {"answer": ["ok", _SECRET]}
    raw = json.dumps(content)
    request_helper.side_effect = [{"tokens": 10}, {"text": raw, "usage": _USAGE}]
    agent = AgentDef(
        name="work", output={"answer": OutputField(type="array", items=OutputField(type="string"))}
    )
    events = Mock()
    output = await AppleProvider().execute(agent, {}, "go", event_callback=events)
    assert output.content == content and output.raw_response == raw
    message = events.call_args_list[-1]
    assert message.args[0] == "agent_message"
    assert json.loads(message.args[1]["content"]) == {"answer": ["ok", redaction.REDACTED_MARKER]}


@pytest.mark.parametrize("malformed", [True, False])
async def test_recovery_diagnostics_do_not_expose_rejected_response(
    request_helper: AsyncMock, malformed: bool
) -> None:
    raw = json.dumps({"answer": _SECRET})
    if malformed:
        raw = raw[:-1]
    request_helper.side_effect = [
        {"tokens": 10},
        {"text": raw, "usage": _USAGE},
        {"tokens": 10},
        {"text": '{"answer":"ok"}', "usage": _USAGE},
    ]
    agent = AgentDef(name="work", output={"answer": OutputField(type="string", maxLength=20)})
    events = Mock()
    output = await AppleProvider().execute(agent, {}, "go", event_callback=events)
    assert output.content == {"answer": "ok"}
    assert raw in request_helper.await_args_list[-1].args[1]["prompt"]
    assert "private-prefix" not in repr(events.call_args_list)
    recovery = next(c.args[1] for c in events.call_args_list if c.args[0] == "agent_parse_recovery")
    assert recovery["reason"] == ("syntax" if malformed else "schema")
    if not malformed:
        assert redaction.REDACTED_MARKER in recovery["error"]


@pytest.mark.parametrize(
    ("answer", "field", "reason"),
    [
        (_SECRET, OutputField(type="string", maxLength=20), "maxLength"),
        (_SECRET, OutputField(type="string", enum=["ok"]), "one of"),
        ({_SECRET: "ok"}, OutputField(type="string"), "object with keys"),
    ],
)
async def test_exhausted_schema_error_scrubs_before_repr_and_truncation(
    request_helper: AsyncMock, answer: object, field: OutputField, reason: str
) -> None:
    raw = json.dumps({"answer": answer})
    request_helper.side_effect = [{"tokens": 10}, {"text": raw, "usage": _USAGE}]
    agent = AgentDef(name="work", output={"answer": field})
    provider = AppleProvider(retry_config=RetryPolicy(max_parse_recovery_attempts=0))
    with pytest.raises(ValidationError, match=reason) as caught:
        await provider.execute(agent, {}, "go")
    assert caught.value.failure_kind == "schema_error"
    assert redaction.REDACTED_MARKER in str(caught.value)
    assert "private-prefix" not in str(caught.value)
