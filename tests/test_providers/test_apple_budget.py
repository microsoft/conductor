"""Apple admission uses native request totals, not estimated string lengths."""

import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from conductor.config.schema import AgentDef, OutputField
from conductor.exceptions import ProviderError
from conductor.providers._apple.budget import DEFAULT_MAX_TOKENS, MARGIN, check_budget
from conductor.providers.apple import AppleProvider


@pytest.mark.parametrize(
    ("tokens", "window", "reserve"),
    [(384, 1024, DEFAULT_MAX_TOKENS), (7808, 8192, 256), (31616, 32768, 1024)],
)
def test_exact_fit_and_one_over(tokens: int, window: int, reserve: int) -> None:
    check_budget(tokens, window, reserve)
    with pytest.raises(ProviderError) as error:
        check_budget(tokens + 1, window, reserve)
    assert not error.value.is_retryable
    assert error.value.failure_kind is None
    assert error.value.suggestion
    for count in (tokens + 1, reserve, MARGIN, window + 1, window):
        assert str(count) in str(error.value)


async def test_provider_measures_full_request_and_refuses_oversize_repair() -> None:
    frames = json.loads((Path(__file__).parents[1] / "fixtures/apple/frames.json").read_bytes())
    first, _, _, result = frames["guided"]
    agent = AgentDef(
        name="lookup",
        system_prompt="Workspace instructions",
        output={"answer": OutputField(type="string", maxLength=4)},
    )
    prompt = "Injected skill\nFind item 紫"
    tools = [{**first["tools"][0], "name": f"lookup_{i}"} for i in range(12)]
    provider = AppleProvider()
    peer = MagicMock(description={"available": True, "context_size": 2048})
    # The first payload fits exactly. The second count includes all prior
    # history and the correction for the invalid "blue book" answer.
    peer.request = AsyncMock(side_effect=[{"tokens": 1408}, result, {"tokens": 1409}])
    with (
        patch.object(provider._client, "lease") as lease,
        patch.object(provider._tools, "catalog") as catalog,
    ):
        lease.return_value.__aenter__.return_value = peer
        catalog.return_value = MagicMock(definitions=tools)
        with pytest.raises(ProviderError, match="1409") as overflow:
            await provider.execute(agent, {}, prompt)
    count, generate, recount = peer.request.await_args_list
    assert count.args[0] == recount.args[0] == "count_tokens"
    assert generate.args == ("generate", count.args[1])
    params = count.args[1]
    assert params["prompt"] == prompt and params["instructions"] == agent.system_prompt
    assert params["tools"] == tools and params["schema"] == first["schema"]
    assert params["margin"] == first["margin"]
    assert recount.args[1]["repair"] and not recount.args[1]["tools"]
    assert recount.args[1]["session_id"] == params["session_id"]
    assert "blue book" not in str(overflow.value) and "紫" not in str(overflow.value)


@pytest.mark.parametrize(
    ("tokens", "window", "reserve"),
    [(-1, 8192, 512), (False, 8192, 512), (0, 0, 512), (2, 8192, 0), (0, 8192, True)],
)
def test_invalid_native_counts_never_use_a_fallback(tokens: int, window: int, reserve: int) -> None:
    with pytest.raises(ProviderError) as error:
        check_budget(tokens, window, reserve)
    assert not error.value.is_retryable
