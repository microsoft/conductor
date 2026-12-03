"""Copilot decision-model seam (issue #682).

Drives :meth:`CopilotProvider.ask_decisions` through the SDK's real typed RPC
layer (``ServerRpc`` with its generated request/result dataclasses) over a
fake JSON-RPC transport, so the exact wire payloads are asserted without a
Copilot process.
"""

from __future__ import annotations

import asyncio
import copy
from collections.abc import Callable
from typing import Any

import pytest
from copilot import JsonRpcError
from copilot.rpc import ServerRpc

from conductor.config.schema import ProviderSettings
from conductor.exceptions import ProviderError
from conductor.providers.copilot import CopilotProvider
from conductor.providers.copilot_decisions import (
    DecisionOutcome,
    DecisionProvider,
    DecisionQuestionSpec,
    PreparedDecision,
)

LIMITS = {
    "maxJsonDepth": 3,
    "maxLevels": 4,
    "maxOptions": 3,
    "maxQuestions": 3,
    "maxRequestBytes": 2_000,
    "minLevels": 2,
    "minOptions": 2,
    "contextPlusQuestionTokens": 10,
}
CATALOG = [
    {
        "id": "dm-small",
        "isDefault": True,
        "limits": LIMITS,
        "name": "Small decisions",
        "supportsRefusals": True,
    },
    {
        "id": "dm-large",
        "isDefault": False,
        "limits": {**LIMITS, "maxQuestions": 10, "maxRequestBytes": 100_000},
        "name": "Large decisions",
        "supportsRefusals": True,
    },
]
USAGE = {"inputTokens": 120, "outputTokens": 3, "cachedInputTokens": 100, "reasoningTokens": 2}

BOOL = DecisionQuestionSpec(name="urgent", kind="boolean", instructions="Is it urgent?")
CHOICE = DecisionQuestionSpec(
    name="team",
    kind="choice",
    instructions="Which team?",
    options=(("web", "Frontend"), ("api", "Backend")),
)
SCORE = DecisionQuestionSpec(
    name="risk",
    kind="score",
    instructions="Risk?",
    levels=(("Low", "Minor"), ("Mid", "Some"), ("High", "Severe")),
)


def _request(**overrides: Any) -> PreparedDecision:
    values: dict[str, Any] = {
        "step_name": "triage",
        "context_kind": "text",
        "context": "Checkout fails for every user",
        "questions": (BOOL,),
        "model": None,
        "timeout_ms": 1500,
    }
    values.update(overrides)
    return PreparedDecision(**values)


def _answers(*answers: dict[str, Any], usage: dict[str, Any] | None = USAGE) -> dict[str, Any]:
    result: dict[str, Any] = {"answers": list(answers), "latencyMs": 42, "model": "dm-small"}
    if usage is not None:
        result["usage"] = usage
    return result


BOOL_ANSWER = {"kind": "boolean", "name": "urgent", "probability": 0.91}
CHOICE_ANSWER = {
    "kind": "choice",
    "name": "team",
    "value": "api",
    "confidence": 0.5,
    "tied": False,
    "vendorConfidence": 0.7,
    "probabilities": [{"value": "web", "probability": 0.25}, {"value": "api", "probability": 0.75}],
}
SCORE_ANSWER = {
    "kind": "score",
    "name": "risk",
    "level": "High",
    "score": 1.6,
    "probabilities": [
        {"label": "Low", "probability": 0.1},
        {"label": "Mid", "probability": 0.2},
        {"label": "High", "probability": 0.7},
    ],
}


Handler = Callable[[dict[str, Any]], Any]


class FakeTransport:
    """Stands in for the SDK's ``JsonRpcClient``; records every request."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], float | None]] = []
        self.handlers: dict[str, Handler] = {
            "models.list": lambda _params: {"models": [], "decisionModels": copy.deepcopy(CATALOG)},
            "decisions.ask": lambda _params: _answers(BOOL_ANSWER),
        }

    async def request(
        self, method: str, params: dict[str, Any] | None = None, timeout: float | None = None
    ) -> Any:
        self.calls.append((method, copy.deepcopy(params or {}), timeout))
        result = self.handlers[method](params or {})
        if asyncio.iscoroutine(result):
            result = await result
        if isinstance(result, BaseException):
            raise result
        return result

    def methods(self) -> list[str]:
        return [method for method, _params, _timeout in self.calls]

    def params(self, method: str) -> list[dict[str, Any]]:
        return [params for name, params, _timeout in self.calls if name == method]


class FakeClient:
    """A started SDK client exposing only the typed server RPC surface."""

    def __init__(self, transport: FakeTransport) -> None:
        self.rpc = ServerRpc(transport)
        self.sessions_created = 0
        self.stopped = 0

    async def create_session(self, **_kwargs: Any) -> Any:  # pragma: no cover - must not run
        self.sessions_created += 1
        raise AssertionError("decision steps must not create a session")

    async def list_models(self) -> Any:  # pragma: no cover - must not run
        raise AssertionError("decision discovery must use rpc.models.list")

    async def stop(self) -> None:
        self.stopped += 1


def _provider(transport: FakeTransport, **kwargs: Any) -> tuple[CopilotProvider, FakeClient]:
    provider = CopilotProvider(**kwargs)
    client = FakeClient(transport)
    provider._client = client
    provider._owned_legacy_client = client
    provider._started = True
    provider._warned_missing_runtime_handle = True
    return provider, client


@pytest.fixture
def transport() -> FakeTransport:
    return FakeTransport()


class TestRequestShape:
    async def test_exact_public_rpc_calls_and_default_model_omitted(
        self, transport: FakeTransport
    ) -> None:
        provider, client = _provider(transport, model="gpt-5-chat-default")
        assert isinstance(provider, DecisionProvider)

        outcome = await provider.ask_decisions(_request(questions=(BOOL, CHOICE, SCORE)))

        assert transport.methods() == ["models.list", "decisions.ask"]
        assert transport.params("models.list") == [{}]
        (ask,) = transport.params("decisions.ask")
        assert ask == {
            "context": {"kind": "text", "text": "Checkout fails for every user"},
            "questions": [
                {"instructions": "Is it urgent?", "kind": "boolean", "name": "urgent"},
                {
                    "instructions": "Which team?",
                    "kind": "choice",
                    "name": "team",
                    "options": [
                        {"description": "Frontend", "value": "web"},
                        {"description": "Backend", "value": "api"},
                    ],
                },
                {
                    "instructions": "Risk?",
                    "kind": "score",
                    "name": "risk",
                    "levels": [
                        {"description": "Minor", "label": "Low"},
                        {"description": "Some", "label": "Mid"},
                        {"description": "Severe", "label": "High"},
                    ],
                },
            ],
            "purpose": "conductor.workflow.decision",
            "timeoutMs": 1500,
        }
        assert "model" not in ask
        assert client.sessions_created == 0
        # The engine-facing outcome is what the RPC returned (only one answer
        # here, so it is a protocol failure for three questions).
        assert outcome.error_kind == "upstreamProtocol"

    async def test_json_context_and_boolean_descriptions(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        question = DecisionQuestionSpec(
            name="urgent",
            kind="boolean",
            instructions="Urgent?",
            when_true="Outage",
            when_false="Cosmetic",
        )
        await provider.ask_decisions(
            _request(context_kind="json", context=[{"id": 1}], questions=(question,))
        )
        (ask,) = transport.params("decisions.ask")
        assert ask["context"] == {"kind": "json", "value": [{"id": 1}]}
        assert ask["questions"][0]["whenTrue"] == "Outage"
        assert ask["questions"][0]["whenFalse"] == "Cosmetic"

    async def test_explicit_model_forwarded(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        await provider.ask_decisions(_request(model="dm-large"))
        assert transport.params("decisions.ask")[0]["model"] == "dm-large"

    async def test_credential_forwarded_to_both_calls(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport, github_token="gho_secret")
        await provider.ask_decisions(_request())
        assert transport.params("models.list") == [{"gitHubToken": "gho_secret"}]
        assert transport.params("decisions.ask")[0]["gitHubToken"] == "gho_secret"

    async def test_credential_not_forwarded_to_external_runtime(
        self, transport: FakeTransport
    ) -> None:
        settings = ProviderSettings(name="copilot", runtime_url="localhost:4321")
        provider, _ = _provider(transport, github_token="gho_secret", provider_settings=settings)
        await provider.ask_decisions(_request())
        assert transport.params("models.list") == [{}]
        assert "gitHubToken" not in transport.params("decisions.ask")[0]

    async def test_byok_rejected_before_any_io(self, transport: FakeTransport) -> None:
        settings = ProviderSettings(name="copilot", base_url="http://localhost:11434/v1")
        provider, _ = _provider(transport, provider_settings=settings)
        assert provider.decision_refusal() is not None
        with pytest.raises(ProviderError, match="BYOK"):
            await provider.ask_decisions(_request())
        assert transport.calls == []

    async def test_deadline_sent_and_bounded_locally(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        await provider.ask_decisions(_request(timeout_ms=750))
        ask_call = next(call for call in transport.calls if call[0] == "decisions.ask")
        assert ask_call[1]["timeoutMs"] == 750
        assert ask_call[2] == pytest.approx(0.75 + 2.0)


class TestResults:
    async def test_all_kinds_answered(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers(
            BOOL_ANSWER, CHOICE_ANSWER, SCORE_ANSWER
        )
        provider, _ = _provider(transport)
        provider._consecutive_runtime_restarts = 1

        outcome = await provider.ask_decisions(_request(questions=(BOOL, CHOICE, SCORE)))

        assert outcome.ok is True and outcome.error_kind is None
        assert outcome.model == "dm-small"
        assert outcome.answers == {
            "urgent": {"kind": "boolean", "probability": 0.91},
            "team": {
                "kind": "choice",
                "value": "api",
                "probabilities": {"web": 0.25, "api": 0.75},
                "confidence": 0.5,
                "tied": False,
                "vendor_confidence": 0.7,
            },
            "risk": {
                "kind": "score",
                "level": "High",
                "score": 1.6,
                "probabilities": {"Low": 0.1, "Mid": 0.2, "High": 0.7},
            },
        }
        assert outcome.usage == {
            "input_tokens": 120,
            "output_tokens": 3,
            "cached_input_tokens": 100,
            "cache_write_tokens": None,
            "reasoning_tokens": 2,
        }
        output = outcome.to_output()
        assert list(output)[:4] == ["ok", "error_kind", "model", "usage"]
        assert "error" not in output
        assert provider._consecutive_runtime_restarts == 0

    async def test_partial_refusal_fails_whole_step_but_keeps_answers(
        self, transport: FakeTransport
    ) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers(
            BOOL_ANSWER, {"kind": "refused", "name": "team"}
        )
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request(questions=(BOOL, CHOICE)))

        assert outcome.ok is False and outcome.error_kind == "refused"
        assert outcome.answers["urgent"] == {"kind": "boolean", "probability": 0.91}
        assert outcome.answers["team"] == {"kind": "refused"}
        assert outcome.usage is not None and outcome.usage["input_tokens"] == 120
        assert "team" in (outcome.error or "")
        assert outcome.model == "dm-small"

    async def test_all_refused(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers(
            {"kind": "refused", "name": "urgent"}
        )
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "refused"
        assert outcome.answers == {"urgent": {"kind": "refused"}}

    async def test_usage_optional(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers(BOOL_ANSWER, usage=None)
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.ok is True
        assert outcome.usage is None
        assert outcome.to_output()["usage"] is None
        accounting = outcome.to_agent_output()
        assert accounting.input_tokens is None and accounting.tokens_used is None

    async def test_accounting_maps_subsets_without_double_counting(
        self, transport: FakeTransport
    ) -> None:
        provider, _ = _provider(transport)
        accounting = (await provider.ask_decisions(_request())).to_agent_output()
        assert accounting.input_tokens == 120
        assert accounting.output_tokens == 3
        assert accounting.cache_read_tokens == 100
        assert accounting.tokens_used == 123
        assert accounting.model == "dm-small"

    @pytest.mark.parametrize(
        ("answers", "detail"),
        [
            ([], "0 answers"),
            ([{**BOOL_ANSWER, "name": "other"}], "does not match"),
            ([{**BOOL_ANSWER, "probability": 1.5}], "outside 0-1"),
            ([{"kind": "boolean", "name": "urgent"}], "missing"),
            ([{**CHOICE_ANSWER, "name": "urgent"}], "kind"),
        ],
        ids=["missing-answer", "wrong-name", "probability-range", "no-probability", "wrong-kind"],
    )
    async def test_malformed_boolean_answers(
        self, transport: FakeTransport, answers: list[dict[str, Any]], detail: str
    ) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers(*answers)
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "upstreamProtocol"
        assert detail in (outcome.error or "")
        assert outcome.answers == {}
        assert outcome.usage is not None

    @pytest.mark.parametrize(
        "answer",
        [
            {**CHOICE_ANSWER, "value": "db"},
            {**CHOICE_ANSWER, "probabilities": CHOICE_ANSWER["probabilities"][::-1]},
            {
                **CHOICE_ANSWER,
                "probabilities": [
                    {"value": "web", "probability": 0.5},
                    {"value": "api", "probability": 0.75},
                ],
            },
        ],
        ids=["unknown-option", "reordered", "does-not-sum"],
    )
    async def test_malformed_choice_not_repaired(
        self, transport: FakeTransport, answer: dict[str, Any]
    ) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers(answer)
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request(questions=(CHOICE,)))
        assert outcome.error_kind == "upstreamProtocol"

    async def test_score_out_of_range(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: _answers({**SCORE_ANSWER, "score": 2.5})
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request(questions=(SCORE,)))
        assert outcome.error_kind == "upstreamProtocol"

    async def test_unparseable_result(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: {"answers": "nope"}
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "upstreamProtocol"
        assert outcome.usage is None


class TestErrors:
    @pytest.mark.parametrize(
        ("data", "kind", "text"),
        [
            ({"kind": "notEnabled"}, "notEnabled", "DECISIONS_API"),
            ({"kind": "rateLimited", "retryAfterMs": 900}, "rateLimited", "900 ms"),
            (
                {
                    "kind": "invalidRequest",
                    "violations": [
                        {
                            "path": "questions[0].options",
                            "rule": "minOptions",
                            "actual": 1,
                            "limit": 2,
                        }
                    ],
                },
                "invalidRequest",
                "minOptions",
            ),
            ({"kind": "tooLarge", "statusCode": 413}, "tooLarge", "413"),
            ({"kind": "noModel"}, "noModel", "decision model"),
            ({"kind": "unauthenticated"}, "unauthenticated", "credential"),
            ({"kind": "timeout"}, "timeout", "deadline"),
            ({"kind": "overloaded"}, "overloaded", "connection"),
            ({"kind": "unavailable"}, "unavailable", "reached"),
            ({"kind": "upstreamProtocol"}, "upstreamProtocol", "answer rules"),
        ],
    )
    async def test_typed_error_kinds(
        self, transport: FakeTransport, data: dict[str, Any], kind: str, text: str
    ) -> None:
        transport.handlers["decisions.ask"] = lambda _p: JsonRpcError(-32000, "failed", data)
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.ok is False
        assert outcome.error_kind == kind
        assert text in (outcome.error or "")
        assert outcome.usage is None
        assert outcome.answers == {}
        assert outcome.to_output()["error"] == outcome.error

    async def test_unknown_method_is_unsupported(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: JsonRpcError(-32601, "Method not found")
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unsupported"
        assert "DECISIONS_API" not in (outcome.error or "")

    async def test_unrecognized_error_payload_is_unavailable(
        self, transport: FakeTransport
    ) -> None:
        transport.handlers["decisions.ask"] = lambda _p: JsonRpcError(
            -32000, "boom", {"kind": "somethingNew"}
        )
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unavailable"

    async def test_transport_failure_is_unavailable(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: ConnectionResetError("pipe")
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unavailable"

    async def test_local_timeout_is_routable(self, transport: FakeTransport) -> None:
        transport.handlers["decisions.ask"] = lambda _p: TimeoutError()
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "timeout"

    async def test_cancellation_propagates(self, transport: FakeTransport) -> None:
        started = asyncio.Event()

        async def hang(_params: dict[str, Any]) -> Any:
            started.set()
            await asyncio.sleep(3600)

        transport.handlers["decisions.ask"] = hang
        provider, _ = _provider(transport)
        task = asyncio.ensure_future(provider.ask_decisions(_request()))
        await started.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    async def test_outer_timeout_is_not_a_decision_timeout(self, transport: FakeTransport) -> None:
        async def hang(_params: dict[str, Any]) -> Any:
            await asyncio.sleep(3600)

        transport.handlers["decisions.ask"] = hang
        provider, _ = _provider(transport)
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.05):
                await provider.ask_decisions(_request(timeout_ms=30_000))

    async def test_startup_failure_is_unavailable(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)

        async def fail() -> None:
            raise ProviderError("copilot CLI not found")

        provider._ensure_client_started = fail  # type: ignore[method-assign]
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unavailable"
        assert "copilot CLI not found" in (outcome.error or "")
        assert transport.calls == []

    async def test_mock_handler_mode_is_unavailable(self, transport: FakeTransport) -> None:
        provider = CopilotProvider(mock_handler=lambda *_a: {})
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unavailable"


class TestCatalogLimits:
    async def test_default_model_is_not_first_catalog_entry(self, transport: FakeTransport) -> None:
        catalog = copy.deepcopy(CATALOG)
        catalog[0]["isDefault"] = False
        catalog[1]["isDefault"] = True
        transport.handlers["models.list"] = lambda _p: {"models": [], "decisionModels": catalog}
        questions = tuple(
            DecisionQuestionSpec(name=f"q{i}", kind="boolean", instructions="?") for i in range(4)
        )
        transport.handlers["decisions.ask"] = lambda _p: _answers(
            *({"kind": "boolean", "name": f"q{i}", "probability": 0.5} for i in range(4))
        )
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request(questions=questions))
        assert outcome.ok is True
        assert len(transport.params("decisions.ask")) == 1
        assert "model" not in transport.params("decisions.ask")[0]

    async def test_too_many_questions_not_sent(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        questions = tuple(
            DecisionQuestionSpec(name=f"q{i}", kind="boolean", instructions="?") for i in range(4)
        )
        outcome = await provider.ask_decisions(_request(questions=questions))
        assert outcome.error_kind == "invalidRequest"
        assert "maxQuestions" in (outcome.error or "")
        assert transport.methods() == ["models.list"]

    async def test_explicit_model_uses_its_own_limits(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        questions = tuple(
            DecisionQuestionSpec(name=f"q{i}", kind="boolean", instructions="?") for i in range(4)
        )
        transport.handlers["decisions.ask"] = lambda _p: _answers(
            *({"kind": "boolean", "name": f"q{i}", "probability": 0.5} for i in range(4))
        )
        outcome = await provider.ask_decisions(_request(questions=questions, model="dm-large"))
        assert outcome.ok is True

    async def test_option_and_level_counts(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        wide = DecisionQuestionSpec(
            name="team",
            kind="choice",
            instructions="?",
            options=tuple((f"o{i}", "d") for i in range(4)),
        )
        tall = DecisionQuestionSpec(
            name="risk",
            kind="score",
            instructions="?",
            levels=tuple((f"L{i}", "d") for i in range(5)),
        )
        outcome = await provider.ask_decisions(_request(questions=(wide, tall)))
        assert outcome.error_kind == "invalidRequest"
        assert "questions.team.options" in (outcome.error or "")
        assert "questions.risk.levels" in (outcome.error or "")

    async def test_json_depth(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(
            _request(context_kind="json", context={"a": {"b": {"c": {"d": 1}}}})
        )
        assert outcome.error_kind == "invalidRequest"
        assert "maxJsonDepth" in (outcome.error or "")

    async def test_request_bytes_too_large(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport, github_token="x" * 5_000)
        outcome = await provider.ask_decisions(_request(context="ü" * 1_500))
        assert outcome.error_kind == "tooLarge"
        assert "maxRequestBytes" in (outcome.error or "")
        assert "decisions.ask" not in transport.methods()

    async def test_long_credential_is_not_counted_in_request_size(
        self, transport: FakeTransport
    ) -> None:
        provider, _ = _provider(transport, github_token="x" * 5_000)
        outcome = await provider.ask_decisions(_request())
        assert outcome.ok is True
        assert len(transport.params("decisions.ask")) == 1
        assert transport.params("decisions.ask")[0]["gitHubToken"] == "x" * 5_000

    async def test_token_budget_left_to_runtime(self, transport: FakeTransport) -> None:
        # contextPlusQuestionTokens is 10, far below this context; the
        # tokenizer-dependent budget is the runtime's to enforce.
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request(context="word " * 200))
        assert outcome.ok is True

    async def test_unknown_explicit_model_not_sent(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request(model="dm-missing"))
        assert outcome.error_kind == "noModel"
        assert outcome.model == "dm-missing"
        assert "decisions.ask" not in transport.methods()

    async def test_empty_catalog_is_no_model_and_not_cached(self, transport: FakeTransport) -> None:
        transport.handlers["models.list"] = lambda _p: {"models": [], "decisionModels": []}
        provider, _ = _provider(transport)
        assert (await provider.ask_decisions(_request())).error_kind == "noModel"
        assert (await provider.ask_decisions(_request())).error_kind == "noModel"
        assert transport.methods().count("models.list") == 2

    async def test_absent_catalog_defers_to_runtime(self, transport: FakeTransport) -> None:
        transport.handlers["models.list"] = lambda _p: {"models": []}
        transport.handlers["decisions.ask"] = lambda _p: JsonRpcError(
            -32000, "disabled", {"kind": "notEnabled"}
        )
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "notEnabled"
        await provider.ask_decisions(_request())
        assert transport.methods() == [
            "models.list",
            "decisions.ask",
            "models.list",
            "decisions.ask",
        ]

    async def test_discovery_failure_defers_to_runtime(self, transport: FakeTransport) -> None:
        transport.handlers["models.list"] = lambda _p: JsonRpcError(-32000, "nope")
        provider, _ = _provider(transport)
        outcome = await provider.ask_decisions(_request())
        assert outcome.ok is True


class TestDiscoveryLifecycle:
    async def test_concurrent_requests_share_one_discovery(self, transport: FakeTransport) -> None:
        release = asyncio.Event()

        async def slow_list(_params: dict[str, Any]) -> Any:
            await release.wait()
            return {"models": [], "decisionModels": copy.deepcopy(CATALOG)}

        transport.handlers["models.list"] = slow_list
        provider, client = _provider(transport)
        tasks = [asyncio.ensure_future(provider.ask_decisions(_request())) for _ in range(5)]
        await asyncio.sleep(0)
        release.set()
        outcomes: list[DecisionOutcome] = await asyncio.gather(*tasks)

        assert all(outcome.ok for outcome in outcomes)
        assert transport.methods().count("models.list") == 1
        assert transport.methods().count("decisions.ask") == 5
        assert client.sessions_created == 0

    async def test_cached_catalog_reused(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        await provider.ask_decisions(_request())
        await provider.ask_decisions(_request())
        assert transport.methods().count("models.list") == 1

    async def test_close_invalidates(self, transport: FakeTransport) -> None:
        provider, client = _provider(transport)
        await provider.ask_decisions(_request())
        await provider.close()
        assert provider._decision_catalog is None
        assert client.stopped == 1

    async def test_generation_reset_invalidates(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        await provider.ask_decisions(_request())
        assert provider._decision_catalog is not None
        await provider.reset_for_generation()
        assert provider._decision_catalog is None

    async def test_replaced_client_rediscovers(self, transport: FakeTransport) -> None:
        provider, _ = _provider(transport)
        await provider.ask_decisions(_request())
        replacement = FakeClient(transport)
        provider._client = replacement
        provider._owned_legacy_client = replacement
        await provider.ask_decisions(_request())
        assert transport.methods().count("models.list") == 2


class TestStartupBounds:
    async def test_startup_timeout_raised_by_startup_is_routable(
        self, transport: FakeTransport
    ) -> None:
        provider, _ = _provider(transport)

        async def fail() -> None:
            raise TimeoutError("spawn handshake")

        provider._ensure_client_started = fail  # type: ignore[method-assign]
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unavailable"
        assert "spawn handshake" in (outcome.error or "")

    async def test_startup_bound_expiry_is_routable(
        self, transport: FakeTransport, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import conductor.providers.copilot as copilot_module

        monkeypatch.setattr(copilot_module, "_DECISION_STARTUP_TIMEOUT_SECONDS", 0.01)
        provider, _ = _provider(transport)

        async def hang() -> None:
            await asyncio.sleep(3600)

        provider._ensure_client_started = hang  # type: ignore[method-assign]
        outcome = await provider.ask_decisions(_request())
        assert outcome.error_kind == "unavailable"
        assert "did not start" in (outcome.error or "")
        assert transport.calls == []
