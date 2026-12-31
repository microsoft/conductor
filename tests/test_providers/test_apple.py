"""Apple provider lifecycle, generation and replay boundaries without Apple hardware."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest

from conductor.config.schema import AgentDef, OutputField, RetryPolicy
from conductor.engine.pricing import ModelPricing, get_pricing
from conductor.exceptions import ProviderError, ValidationError, suppress_failure_routing
from conductor.providers._apple.client import AppleClient
from conductor.providers._apple.protocol import AppleError
from conductor.providers.apple import AppleProvider

_FIXTURES = Path(__file__).parents[1] / "fixtures" / "apple"
_FRAMES = json.loads((_FIXTURES / "frames.json").read_text(encoding="utf-8"))


@pytest.fixture
def lease(tmp_path: Path) -> Iterator[MagicMock]:
    with patch.object(AppleClient, "lease") as mock:
        mock.return_value.__aenter__.return_value = SimpleNamespace(
            cwd=str(tmp_path),
            description={"available": True, "context_size": 4096},
            request=AsyncMock(),
        )
        yield mock


async def test_probe_and_execute_with_child(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    provider = AppleProvider(mcp_servers={"never": {"command": "must-not-start"}})
    provider._client = AppleClient(command=[sys.executable, str(_FIXTURES / "fake_helper.py")])
    try:
        with patch.object(provider._tools, "_connect") as connect:
            assert await provider.validate_connection()
            description = provider.model_description
            assert description and description["variant"] == "synthetic"
            assert await provider.list_models() == ["system"]
            info = await provider.get_model_capabilities("system")
            assert info and info.max_context_window_tokens == 8192
            assert await provider.get_max_prompt_tokens("system") == 8192
            assert await provider.get_max_output_tokens("system") is None
            for agent, suppressed in [
                (AgentDef(name="raw", output_mode="raw", tools=[]), False),
                (AgentDef(name="grader"), True),
            ]:
                output = await provider.execute(
                    agent, {}, '{"not":"structured"}', suppress_mcp_servers=suppressed
                )
                assert output.content == {"result": '{"not":"structured"}'}
                assert output.raw_response == '{"not":"structured"}'
                assert output.model == "system" and output.billing_mode is None
                assert output.continuation_state is None and not output.partial
                assert output.tokens_used == 55
                await provider.reset_for_generation()
                assert provider.model_description is None
            connect.assert_not_awaited()
    finally:
        await provider.close()


async def test_unavailable_is_actionable_without_discovery(lease: MagicMock) -> None:
    provider = AppleProvider(mcp_servers={"never": {"command": "must-not-start"}})
    peer = lease.return_value.__aenter__.return_value
    peer.description.update(available=False, reason="appleIntelligenceNotEnabled")
    with patch.object(provider._tools, "catalog") as catalog:
        assert not await provider.validate_connection()
        assert "Enable Apple Intelligence" in (provider.connection_error_hint or "")
        assert await provider.list_models() is None
        with pytest.raises(ProviderError, match="Enable Apple Intelligence"):
            await provider.execute(AgentDef(name="work"), {}, "hello")
        catalog.assert_not_called()
        peer.request.assert_not_called()
    lease.side_effect = OSError("private diagnostic")
    assert not await provider.validate_connection()
    assert "private diagnostic" not in (provider.connection_error_hint or "")
    assert await provider.get_model_capabilities("system") is None


async def test_override_model_selection_and_pricing_are_local(lease: MagicMock) -> None:
    provider = AppleProvider(model="cloud-model")
    provider.validate_model("system")
    with pytest.raises(ProviderError, match="system"):
        await provider.execute(AgentDef(name="inherited"), {}, "never sent")
    with pytest.raises(ValidationError, match="temperature"):
        AppleProvider(temperature=1.1)
    assert await provider.get_model_capabilities("cloud-model") is None
    assert await provider.get_model_pricing("cloud-model") is None
    assert provider.pricing_host() is None
    rates = await provider.get_model_pricing("system")
    assert rates is not None and rates == ModelPricing(0, 0)
    override = ModelPricing(1, 2)
    assert (
        get_pricing("system", {"system": override}, provider_pricing={"system": rates}) == override
    )
    lease.assert_not_called()
    peer = lease.return_value.__aenter__.return_value
    peer.request.side_effect = [{"tokens": 12}, _FRAMES["text"][-1]]
    output = await provider.execute(AgentDef(name="override", model="system"), {}, "local")
    assert output.model == "system"


async def test_tool_free_repair_uses_same_session_and_adds_usage(
    lease: MagicMock, tmp_path: Path
) -> None:
    provider = AppleProvider(
        mcp_servers={"db": {"command": "synthetic"}},
        max_agent_iterations=5,
        max_tokens=100,
        temperature=0.0,
    )
    agent = AgentDef(
        name="lookup",
        system_prompt="Use lookup",
        working_dir=str(tmp_path),
        max_agent_iterations=2,
        output={"answer": OutputField(type="string", maxLength=5)},
    )
    invocation = SimpleNamespace(
        definitions=_FRAMES["guided"][0]["tools"],
        dispatched=False,
        dispatch=AsyncMock(return_value="blue\nbook"),
        revoke=Mock(),
    )
    peer = lease.return_value.__aenter__.return_value
    events: list[tuple[str, dict[str, Any]]] = []

    def record(name: str, data: dict[str, Any]) -> None:
        events.append((name, data))

    async def request(kind: str, params: dict[str, Any], on_tool: Any = None) -> dict[str, Any]:
        if kind == "count_tokens":
            assert on_tool is None
            return {"tokens": 300}
        if params["repair"]:
            invocation.revoke.assert_called_once()
            assert on_tool is None and not params["tools"]
            assert "Schema Error" in params["prompt"]
            return _FRAMES["repair"][-1]
        assert await on_tool(_FRAMES["guided"][1]) == "blue\nbook"
        invocation.dispatched = True
        return _FRAMES["guided"][-1]

    peer.request.side_effect = request
    with patch.object(provider._tools, "catalog", return_value=invocation) as catalog:
        output = await provider.execute(agent, {}, "Find item 2", tools=[], event_callback=record)
        catalog.assert_awaited_once_with(str(tmp_path), None, 2, record, "lookup")
    lease.assert_called_once_with(str(tmp_path))
    invocation.dispatch.assert_awaited_once()
    count, initial, recount, repair = peer.request.await_args_list
    assert count.args == ("count_tokens", initial.args[1])
    assert recount.args == ("count_tokens", repair.args[1])
    params = initial.args[1]
    assert params["session_id"] == repair.args[1]["session_id"]
    assert params["instructions"] == "Use lookup" and params["prompt"] == "Find item 2"
    assert params["temperature"] == 0.0 and params["max_tokens"] == 100
    assert params["max_iterations"] == 2 and params["tools"] == invocation.definitions
    assert [data["turn"] for name, data in events if name == "agent_turn_start"] == [
        1,
        "awaiting_model",
        2,
        "awaiting_model",
        3,
        "awaiting_model",
    ]
    assert [d["reason"] for name, d in events if name == "agent_parse_recovery"] == ["schema"]
    assert output.content == {"answer": "blue"}
    assert output.input_tokens == 490 and output.output_tokens == 41
    assert output.cache_read_tokens == 201 and output.tokens_used == 531
    assert output.last_call_input_tokens == 180


async def test_repair_over_budget_stops_before_generation(lease: MagicMock) -> None:
    provider = AppleProvider()
    agent = AgentDef(name="parse", output={"answer": OutputField(type="string")})
    peer = lease.return_value.__aenter__.return_value
    peer.request.side_effect = [{"tokens": 12}, _FRAMES["text"][-1], {"tokens": 4096}]
    with pytest.raises(ProviderError, match="context window exceeded") as caught:
        await provider.execute(agent, {}, "prompt")
    assert caught.value.failure_kind is None
    assert peer.request.await_count == 3
    assert "Parse Error" in peer.request.await_args.args[1]["prompt"]


async def test_scalar_normalization_and_unknown_last_call(lease: MagicMock) -> None:
    provider = AppleProvider()
    peer = lease.return_value.__aenter__.return_value
    peer.request.side_effect = [
        {"tokens": 10},
        {**_FRAMES["guided"][-1], "text": '{"answer":{"value":"blue"}}'},
    ]
    agent = AgentDef(name="work", output={"answer": OutputField(type="string")})
    output = await provider.execute(agent, {}, "prompt")
    assert output.content == {"answer": "blue"}
    assert output.input_tokens == 310 and output.last_call_input_tokens is None


async def test_invalid_number_cannot_satisfy_a_numeric_field(lease: MagicMock) -> None:
    provider = AppleProvider(retry_config=RetryPolicy(max_parse_recovery_attempts=0))
    peer = lease.return_value.__aenter__.return_value
    peer.request.side_effect = [
        {"tokens": 10},
        {**_FRAMES["guided"][-1], "text": '{"answer":NaN}'},
    ]
    agent = AgentDef(name="work", output={"answer": OutputField(type="number")})
    with pytest.raises(ProviderError) as caught:
        await provider.execute(agent, {}, "prompt")
    assert caught.value.failure_kind == "parse_error"
    assert peer.request.await_count == 2


@pytest.mark.parametrize("code", ["timeout", "rate_limited"])
async def test_duplicate_transient_terminal_never_retries_or_routes(
    tmp_path: Path, code: str
) -> None:
    provider = AppleProvider(retry_config=RetryPolicy(max_attempts=3, delay_seconds=0))
    provider._client = AppleClient(
        command=[sys.executable, str(_FIXTURES / "fake_helper.py"), f"duplicate_{code}"]
    )
    agent = AgentDef(name="work", working_dir=str(tmp_path))
    try:
        with pytest.raises(AppleError) as caught:
            await provider.execute(agent, {}, "prompt")
        assert caught.value.code == "protocol"
        assert not caught.value.is_retryable and caught.value.failure_kind is None
        assert len((tmp_path / "generations").read_text().splitlines()) == 1
    finally:
        await provider.close()


@pytest.mark.parametrize("fail_second", [True, False])
async def test_serialized_callbacks_start_next_turn_only_after_entire_batch_succeeds(
    tmp_path: Path, fail_second: bool
) -> None:
    provider = AppleProvider(mcp_servers={"db": {"command": "synthetic"}})
    provider._client = AppleClient(
        command=[sys.executable, str(_FIXTURES / "fake_helper.py"), "parallel"]
    )
    agent = AgentDef(name="work", working_dir=str(tmp_path))
    events: list[str | int] = []
    error = ProviderError("second callback failed", is_retryable=False)

    def record(name: str, data: dict[str, Any]) -> None:
        if name == "agent_turn_start":
            events.append(data["turn"])

    async def dispatch(frame: dict[str, Any]) -> str:
        events.append(frame["call_id"])
        if frame["call_id"] == "second" and fail_second:
            raise error
        return "ok"

    invocation = SimpleNamespace(
        definitions=_FRAMES["guided"][0]["tools"], dispatched=True, dispatch=dispatch, revoke=Mock()
    )
    try:
        with patch.object(provider._tools, "catalog", return_value=invocation):
            if fail_second:
                with pytest.raises(ProviderError) as caught:
                    await provider.execute(agent, {}, "prompt", event_callback=record)
                assert caught.value is error
            else:
                await provider.execute(agent, {}, "prompt", event_callback=record)
        expected = [1, "awaiting_model", "first", "second"]
        assert events == (expected if fail_second else [*expected, 2, "awaiting_model"])
    finally:
        await provider.close()


async def test_missing_callback_is_a_bounded_protocol_failure(lease: MagicMock) -> None:
    provider = AppleProvider(timeout=0.05, mcp_servers={"db": {"command": "synthetic"}})
    peer = lease.return_value.__aenter__.return_value
    invocation = SimpleNamespace(
        definitions=_FRAMES["guided"][0]["tools"],
        dispatched=True,
        dispatch=AsyncMock(return_value="ok"),
        revoke=Mock(),
    )

    async def request(kind: str, params: dict[str, Any], on_tool: Any = None) -> dict[str, Any]:
        if kind == "count_tokens":
            return {"tokens": 1}
        await on_tool({**_FRAMES["guided"][1], "batch_size": 2})
        await asyncio.Event().wait()
        pytest.fail("missing callback did not time out")

    peer.request.side_effect = request
    with (
        patch.object(provider._tools, "catalog", return_value=invocation),
        pytest.raises(AppleError) as caught,
    ):
        await asyncio.wait_for(provider.execute(AgentDef(name="work"), {}, "prompt"), timeout=3)
    assert caught.value.code == "protocol" and caught.value.failure_kind is None
    invocation.dispatch.assert_awaited_once()


@pytest.mark.parametrize("uncertain", [True, False])
async def test_transient_retry_requires_confirmed_cleanup(
    lease: MagicMock, uncertain: bool
) -> None:
    provider = AppleProvider()
    agent = AgentDef(name="work", retry=RetryPolicy(max_attempts=2, delay_seconds=0))
    peer = lease.return_value.__aenter__.return_value
    peer.request.side_effect = [
        {"tokens": 1},
        AppleError("rate_limited"),
        {"tokens": 1},
        _FRAMES["text"][-1],
    ]
    if uncertain:
        lease.return_value.__aexit__.side_effect = lambda _, exc, tb: suppress_failure_routing(exc)
        with pytest.raises(ProviderError) as caught:
            await provider.execute(agent, {}, "prompt")
        assert caught.value.failure_kind is None
        assert lease.call_count == 1
    else:
        result = await provider.execute(agent, {}, "prompt")
        assert result.content == {"result": "Hello"}
        assert lease.call_count == 2
        ids = {call.args[1]["session_id"] for call in peer.request.await_args_list}
        assert len(ids) == 2


async def test_never_retry_after_dispatch(lease: MagicMock) -> None:
    provider = AppleProvider(mcp_servers={"db": {"command": "synthetic"}})
    agent = AgentDef(name="work", retry=RetryPolicy(max_attempts=3, delay_seconds=0))
    peer = lease.return_value.__aenter__.return_value
    invocation = SimpleNamespace(
        definitions=_FRAMES["guided"][0]["tools"], dispatched=False, revoke=Mock()
    )

    async def dispatch(frame: dict[str, Any]) -> str:
        invocation.dispatched = True
        return "mutation confirmed"

    async def request(kind: str, params: dict[str, Any], on_tool: Any = None) -> dict[str, Any]:
        if kind == "count_tokens":
            return {"tokens": 2}
        await on_tool(_FRAMES["guided"][1])
        raise AppleError("timeout")

    invocation.dispatch = AsyncMock(side_effect=dispatch)
    peer.request.side_effect = request
    with (
        patch.object(provider._tools, "catalog", return_value=invocation),
        pytest.raises(ProviderError) as caught,
    ):
        await provider.execute(agent, {}, "prompt")
    assert caught.value.failure_kind == "timeout" and not caught.value.is_retryable
    invocation.dispatch.assert_awaited_once()
    invocation.revoke.assert_called_once()
    lease.assert_called_once()


async def test_interrupt_cannot_hide_unconfirmed_teardown(lease: MagicMock) -> None:
    provider = AppleProvider(mcp_servers={"db": {"command": "synthetic"}})
    signal = asyncio.Event()
    peer = lease.return_value.__aenter__.return_value

    async def blocked(*args: Any, **kwargs: Any) -> None:
        signal.set()
        await asyncio.Event().wait()

    peer.request.side_effect = blocked
    lease.return_value.__aexit__.side_effect = AppleError("shutdown")
    with (
        patch.object(provider._tools, "catalog", return_value=Mock(definitions=[])),
        pytest.raises(ProviderError, match="shutdown") as caught,
    ):
        await asyncio.wait_for(
            provider.execute(AgentDef(name="work"), {}, "go", interrupt_signal=signal), timeout=3
        )
    assert caught.value.failure_kind is None
    lease.assert_called_once()


async def test_external_cancellation_is_not_an_interactive_pause(lease: MagicMock) -> None:
    provider = AppleProvider(mcp_servers={"db": {"command": "synthetic"}})
    entered = asyncio.Event()
    signal = asyncio.Event()

    async def blocked() -> None:
        entered.set()
        await asyncio.Event().wait()

    lease.return_value.__aenter__.side_effect = blocked
    task = asyncio.create_task(
        provider.execute(AgentDef(name="work"), {}, "go", interrupt_signal=signal)
    )
    await asyncio.wait_for(entered.wait(), timeout=3)
    signal.set()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


@pytest.mark.parametrize("stage", ["queue", "count", "generate", "repair"])
async def test_deadline_cancels_work_at_its_own_boundary(lease: MagicMock, stage: str) -> None:
    session_deadline = stage in ("queue", "repair")
    provider = AppleProvider(
        timeout=10 if session_deadline else 0.02,
        max_session_seconds=0.02 if session_deadline else 10,
    )
    agent = AgentDef(name="work", output={"answer": OutputField(type="string")})
    peer = lease.return_value.__aenter__.return_value
    blocked = asyncio.Event()
    if stage == "queue":
        lease.return_value.__aenter__.side_effect = blocked.wait

    async def request(kind: str, params: dict[str, Any], on_tool: Any = None) -> dict[str, Any]:
        if kind == "count_tokens" and stage != "count":
            return {"tokens": 10}
        if stage == "repair" and not params["repair"]:
            return _FRAMES["text"][-1]
        await blocked.wait()
        pytest.fail("deadline did not cancel blocked generation")

    peer.request.side_effect = request
    with pytest.raises(ProviderError) as caught:
        await provider.execute(agent, {}, "prompt")
    assert caught.value.failure_kind == ("timeout" if stage == "generate" else None)
    assert ("max_session_seconds" in str(caught.value)) == session_deadline
    if stage != "queue":
        lease.return_value.__aexit__.assert_awaited_once()
