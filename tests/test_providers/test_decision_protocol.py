from __future__ import annotations

import copy
from dataclasses import replace
from typing import Any, cast

import pytest

from tests.test_providers.test_copilot_decisions import (
    BOOL,
    BOOL_ANSWER,
    CHOICE,
    CHOICE_ANSWER,
    SCORE,
    SCORE_ANSWER,
    USAGE,
    FakeTransport,
    _answers,
    _provider,
    _request,
)


@pytest.mark.parametrize(
    "counter",
    ["inputTokens", "outputTokens", "cachedInputTokens", "cacheWriteTokens", "reasoningTokens"],
)
@pytest.mark.parametrize("value", [-1, 0.5, True])
async def test_invalid_usage_is_protocol_failure_without_accounting(
    counter: str, value: Any
) -> None:
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(
        BOOL_ANSWER, usage={**USAGE, counter: value}
    )
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request())

    assert outcome.error_kind == "upstreamProtocol"
    assert outcome.answers == {}
    assert outcome.usage is None
    accounting = outcome.to_agent_output()
    assert accounting.input_tokens is None
    assert accounting.output_tokens is None
    assert accounting.cache_read_tokens is None
    assert accounting.cache_write_tokens is None
    assert accounting.tokens_used is None


@pytest.mark.parametrize(
    "patch",
    [
        {"value": "web"},
        {"confidence": 0.75},
        {"tied": True},
    ],
)
async def test_choice_rejects_inconsistent_derived_fields(patch: dict[str, Any]) -> None:
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers({**CHOICE_ANSWER, **patch})
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request(questions=(CHOICE,)))

    assert outcome.error_kind == "upstreamProtocol"
    assert outcome.answers == {}
    assert outcome.usage is not None


@pytest.mark.parametrize("patch", [{"level": "Mid"}, {"score": 1.5}])
async def test_score_rejects_inconsistent_derived_fields(patch: dict[str, Any]) -> None:
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers({**SCORE_ANSWER, **patch})
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request(questions=(SCORE,)))

    assert outcome.error_kind == "upstreamProtocol"
    assert outcome.answers == {}


@pytest.mark.parametrize(("confidence", "valid"), [(0.4, True), (0.6, False), (0.3, False)])
async def test_choice_confidence_uses_option_count(confidence: float, valid: bool) -> None:
    question = replace(CHOICE, options=(*CHOICE.options, ("other", "Other")))
    answer = {
        **CHOICE_ANSWER,
        "confidence": confidence,
        "probabilities": [
            {"value": "web", "probability": 0.1},
            {"value": "api", "probability": 0.6},
            {"value": "other", "probability": 0.3},
        ],
    }
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(answer)
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request(questions=(question,)))

    assert outcome.ok is valid
    assert outcome.error_kind == (None if valid else "upstreamProtocol")


async def test_refusal_does_not_preserve_invalid_usage() -> None:
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(
        {"kind": "refused", "name": BOOL.name}, usage={**USAGE, "reasoningTokens": -1}
    )
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request())

    assert outcome.error_kind == "upstreamProtocol"
    assert outcome.usage is None
    assert outcome.answers == {}


@pytest.mark.parametrize("kind", ["choice", "score"])
@pytest.mark.parametrize("pick_first", [True, False])
async def test_equal_maxima_use_request_order(kind: str, pick_first: bool) -> None:
    question = CHOICE if kind == "choice" else SCORE
    answer: dict[str, Any] = copy.deepcopy(CHOICE_ANSWER if kind == "choice" else SCORE_ANSWER)
    if kind == "choice":
        answer.update(value="web" if pick_first else "api", confidence=0.0, tied=True)
        probabilities = [0.5, 0.5]
    else:
        answer.update(level="Low" if pick_first else "High", score=1.0)
        probabilities = [0.4, 0.2, 0.4]
    entries = cast(list[dict[str, Any]], answer["probabilities"])
    for entry, probability in zip(entries, probabilities, strict=True):
        entry["probability"] = probability
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(answer)
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request(questions=(question,)))

    assert outcome.ok is pick_first
    assert outcome.error_kind == (None if pick_first else "upstreamProtocol")


@pytest.mark.parametrize("include_optional", [True, False])
async def test_derived_values_accept_roundoff_and_optional_choice_metadata(
    include_optional: bool,
) -> None:
    choice = copy.deepcopy(CHOICE_ANSWER)
    if include_optional:
        choice["confidence"] = 0.50000001
    else:
        choice.pop("confidence")
        choice.pop("tied")
    score = {**SCORE_ANSWER, "score": 1.60000001}
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(choice, score)
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request(questions=(CHOICE, SCORE)))

    assert outcome.ok
    assert outcome.answers["risk"]["score"] == score["score"]
    assert ("confidence" in outcome.answers["team"]) is include_optional
    assert ("tied" in outcome.answers["team"]) is include_optional


@pytest.mark.parametrize("value", [float("nan"), float("inf"), -float("inf"), True, "high"])
async def test_vendor_confidence_must_be_finite_numeric(value: Any) -> None:
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(
        {**BOOL_ANSWER, "vendorConfidence": value}
    )
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request())

    assert outcome.error_kind == "upstreamProtocol"
    assert outcome.answers == {}


@pytest.mark.parametrize("value", [-10.0, 75.0])
async def test_vendor_confidence_has_no_assumed_scale(value: float) -> None:
    transport = FakeTransport()
    transport.handlers["decisions.ask"] = lambda _: _answers(
        {**BOOL_ANSWER, "vendorConfidence": value},
        usage=dict.fromkeys((*USAGE, "cacheWriteTokens"), 0),
    )
    provider, _ = _provider(transport)

    outcome = await provider.ask_decisions(_request(questions=(BOOL,)))

    assert outcome.ok
    assert outcome.answers["urgent"]["vendor_confidence"] == value
    assert outcome.to_agent_output().tokens_used == 0
