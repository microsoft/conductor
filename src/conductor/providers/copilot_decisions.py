"""Typed seam between ``type: decision`` steps and the Copilot decisions RPC.

The Copilot runtime answers boolean, choice and score questions about one
shared context through the sessionless ``decisions.ask`` RPC, and advertises
callable decision models (with their request limits) in the ``decisionModels``
catalog of ``models.list``. This module converts a rendered decision step into
the SDK's typed request, checks it against the advertised limits, validates the
typed result, and normalizes every operational failure into a routable
:class:`DecisionOutcome`. It performs no I/O; :class:`CopilotProvider` owns the
client lifecycle and the RPC calls.

SDK types are imported lazily so importing this module (the engine does, for
the provider protocol) does not load the generated RPC bindings.
"""

from __future__ import annotations

import json
import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Literal, Protocol, runtime_checkable

from conductor import redaction
from conductor.providers.base import AgentOutput

if TYPE_CHECKING:
    from copilot.rpc import (
        DecisionAnswer,
        DecisionModelInfo,
        DecisionModelLimits,
        DecisionsAskRequest,
        DecisionsAskResult,
        DecisionUsage,
    )

DecisionKind = Literal["boolean", "choice", "score"]
ContextKind = Literal["text", "json"]

# Stable ``error_kind`` values. The camelCase ones mirror the SDK's
# ``DecisionErrorKind`` so authors can branch on the runtime's own vocabulary;
# ``refused`` and ``unsupported`` are Conductor-local.
ERROR_REFUSED = "refused"
"""At least one question was refused; every returned answer is still present."""

ERROR_UNSUPPORTED = "unsupported"
"""The connected runtime does not implement the decisions RPC."""

ERROR_NOT_ENABLED = "notEnabled"
ERROR_INVALID_REQUEST = "invalidRequest"
ERROR_NO_MODEL = "noModel"
ERROR_TIMEOUT = "timeout"
ERROR_TOO_LARGE = "tooLarge"
ERROR_UNAVAILABLE = "unavailable"
ERROR_UPSTREAM_PROTOCOL = "upstreamProtocol"

DECISION_ERROR_KINDS = frozenset(
    {
        ERROR_REFUSED,
        ERROR_UNSUPPORTED,
        ERROR_INVALID_REQUEST,
        ERROR_NOT_ENABLED,
        ERROR_NO_MODEL,
        "overloaded",
        "rateLimited",
        ERROR_TIMEOUT,
        ERROR_TOO_LARGE,
        "unauthenticated",
        ERROR_UNAVAILABLE,
        ERROR_UPSTREAM_PROTOCOL,
    }
)
"""Every ``error_kind`` a decision step can report."""

DECISION_PURPOSE = "conductor.workflow.decision"
"""Static telemetry identifier sent as ``purpose``; never sent to the model."""

_JSONRPC_METHOD_NOT_FOUND = -32601
_PROBABILITY_SUM_TOLERANCE = 1e-3
_MAX_DIAGNOSTIC_CHARS = 300

_ERROR_MESSAGES: dict[str, str] = {
    ERROR_NOT_ENABLED: (
        "The Copilot runtime's decisions API is disabled. Enable the DECISIONS_API "
        "experimental feature flag for the runtime; Conductor does not change runtime flags."
    ),
    ERROR_UNSUPPORTED: (
        "The connected Copilot runtime does not implement the decisions API "
        "(decisions.ask). Update the Copilot CLI or route to a fallback step."
    ),
    ERROR_NO_MODEL: (
        "No usable Copilot decision model: the model is unknown, not entitled for this "
        "account, or rejected by the backend."
    ),
    ERROR_INVALID_REQUEST: "The decision request breaks a decision-model rule or limit.",
    ERROR_TOO_LARGE: "The decision request is over a decision-model size limit.",
    "overloaded": "Too many decision requests are already running on this connection.",
    "rateLimited": "The decision backend is rate limiting this account.",
    ERROR_TIMEOUT: "The decision request did not finish before its deadline.",
    "unauthenticated": "No Copilot account is available, or the backend rejected its credential.",
    ERROR_UNAVAILABLE: "The decision backend could not be reached or failed.",
    ERROR_UPSTREAM_PROTOCOL: "The decision backend answered with something that breaks the "
    "answer rules.",
}


@dataclass(frozen=True)
class DecisionQuestionSpec:
    """One rendered question, in request order."""

    name: str
    kind: DecisionKind
    instructions: str
    when_true: str | None = None
    when_false: str | None = None
    options: tuple[tuple[str, str], ...] = ()
    """Ordered ``(value, description)`` pairs for a choice question."""

    levels: tuple[tuple[str, str], ...] = ()
    """Ordered ``(label, description)`` pairs for a score question, lowest first."""


@dataclass(frozen=True)
class PreparedDecision:
    """A fully rendered decision request, ready for the provider."""

    step_name: str
    context_kind: ContextKind
    context: Any
    """Plain text for ``text``; a JSON object or array of objects for ``json``."""

    questions: tuple[DecisionQuestionSpec, ...]
    model: str | None
    """Explicit decision model id, or ``None`` for the runtime's default decision model."""

    timeout_ms: int


@dataclass
class DecisionOutcome:
    """Normalized result of one decision request, successful or not."""

    ok: bool
    error_kind: str | None
    model: str | None
    answers: dict[str, dict[str, Any]] = field(default_factory=dict)
    usage: dict[str, int | None] | None = None
    error: str | None = None
    upstream_model: str | None = None
    latency_ms: int | None = None

    def to_output(self) -> dict[str, Any]:
        """Return the JSON-safe step output stored in the workflow context."""
        output: dict[str, Any] = {
            "ok": self.ok,
            "error_kind": self.error_kind,
            "model": self.model,
            "usage": dict(self.usage) if self.usage is not None else None,
        }
        if not self.ok:
            output["error"] = self.error
        output.update(self.answers)
        return output

    def to_agent_output(self) -> AgentOutput:
        """Map reported usage onto Conductor's accounting fields.

        Cached and cache-write tokens are subsets of input tokens; reasoning
        tokens are already included in output tokens, so neither is added.
        """
        usage = self.usage or {}
        input_tokens = usage.get("input_tokens")
        output_tokens = usage.get("output_tokens")
        total = (
            input_tokens + output_tokens
            if isinstance(input_tokens, int) and isinstance(output_tokens, int)
            else None
        )
        return AgentOutput(
            content=self.to_output(),
            raw_response=None,
            tokens_used=total,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_read_tokens=usage.get("cached_input_tokens"),
            cache_write_tokens=usage.get("cache_write_tokens"),
            model=self.model,
        )


@runtime_checkable
class DecisionProvider(Protocol):
    """A provider that can answer ``type: decision`` steps."""

    def decision_refusal(self) -> str | None:
        """Return why this provider cannot run decisions, without I/O."""
        ...

    async def ask_decisions(self, request: PreparedDecision) -> DecisionOutcome:
        """Answer one decision request; operational failures become outcomes."""
        ...


def decision_failure(
    request: PreparedDecision,
    kind: str,
    detail: str | None = None,
    *,
    model: str | None = None,
    usage: dict[str, int | None] | None = None,
    answers: dict[str, dict[str, Any]] | None = None,
) -> DecisionOutcome:
    """Build a routable failure outcome with a safe diagnostic message.

    Args:
        request: The request that failed.
        kind: Stable ``error_kind``.
        detail: Extra diagnostic text appended to the kind's message.
        model: Model identity to report; defaults to the requested model.
        usage: Reported usage, when the backend charged for the request.
        answers: Answers the backend returned, preserved verbatim.

    Returns:
        An ``ok: false`` outcome.
    """
    base = _ERROR_MESSAGES.get(kind, f"The decision request failed ({kind}).")
    message = base if not detail else f"{base} {detail}"
    return DecisionOutcome(
        ok=False,
        error_kind=kind,
        model=model if model is not None else request.model,
        answers=dict(answers or {}),
        usage=usage,
        error=f"Decision step '{request.step_name}': {message}",
    )


def _truncate(text: str) -> str:
    if (redactor := redaction.current()) is not None:
        text = redactor.scrub(text)
    text = " ".join(text.split())
    if len(text) <= _MAX_DIAGNOSTIC_CHARS:
        return text
    return text[: _MAX_DIAGNOSTIC_CHARS - 3] + "..."


def build_ask_request(
    request: PreparedDecision, *, github_token: str | None = None
) -> DecisionsAskRequest:
    """Convert a rendered decision into the SDK's typed ``decisions.ask`` request.

    An omitted model is sent as absent so the runtime picks its default
    decision model; the chat default model is never substituted.
    """
    from copilot.rpc import (
        DecisionContext,
        DecisionContextKind,
        DecisionLevel,
        DecisionOption,
        DecisionQuestion,
        DecisionQuestionKind,
        DecisionsAskRequest,
    )

    if request.context_kind == "text":
        context = DecisionContext(kind=DecisionContextKind.TEXT, text=request.context)
    else:
        context = DecisionContext(kind=DecisionContextKind.JSON, value=request.context)
    questions = [
        DecisionQuestion(
            instructions=question.instructions,
            kind=DecisionQuestionKind(question.kind),
            name=question.name,
            when_true=question.when_true,
            when_false=question.when_false,
            options=(
                [DecisionOption(description=desc, value=value) for value, desc in question.options]
                if question.kind == "choice"
                else None
            ),
            levels=(
                [DecisionLevel(description=desc, label=label) for label, desc in question.levels]
                if question.kind == "score"
                else None
            ),
        )
        for question in request.questions
    ]
    return DecisionsAskRequest(
        context=context,
        questions=questions,
        git_hub_token=github_token,
        model=request.model,
        purpose=DECISION_PURPOSE,
        timeout_ms=request.timeout_ms,
    )


def select_model_info(
    catalog: Sequence[DecisionModelInfo], model: str | None
) -> DecisionModelInfo | None:
    """Pick the catalog entry whose limits apply to this request.

    An explicit model matches by exact id. An omitted model uses the entry the
    runtime marks ``is_default``; this only selects validation metadata, the
    runtime still chooses the model.
    """
    if model is not None:
        return next((info for info in catalog if info.id == model), None)
    return next((info for info in catalog if info.is_default), None)


def _json_depth(value: Any) -> int:
    """Nesting depth of JSON containers; a top-level object or array is depth 1."""
    if isinstance(value, dict):
        return 1 + max((_json_depth(item) for item in value.values()), default=0)
    if isinstance(value, list):
        return 1 + max((_json_depth(item) for item in value), default=0)
    return 0


def request_size_bytes(ask_request: DecisionsAskRequest) -> int:
    """UTF-8 size of the serialized request, excluding any forwarded credential."""
    payload = {key: value for key, value in ask_request.to_dict().items() if key != "gitHubToken"}
    return len(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))


def limit_violations(
    request: PreparedDecision,
    ask_request: DecisionsAskRequest,
    limits: DecisionModelLimits,
) -> tuple[str, list[str]] | None:
    """Check a request against a decision model's advertised limits.

    Token budgets are tokenizer-dependent and stay authoritative at the
    runtime; only structural limits and the serialized size are checked here.

    Returns:
        ``(error_kind, violations)`` when a limit is broken, else ``None``.
        ``tooLarge`` wins when the only violations are size limits.
    """
    violations: list[str] = []
    if len(request.questions) > limits.max_questions:
        violations.append(
            f"questions: {len(request.questions)} questions exceeds maxQuestions "
            f"{limits.max_questions}"
        )
    for question in request.questions:
        if question.kind == "choice":
            count = len(question.options)
            if not limits.min_options <= count <= limits.max_options:
                violations.append(
                    f"questions.{question.name}.options: {count} options is outside "
                    f"{limits.min_options}-{limits.max_options}"
                )
        elif question.kind == "score":
            count = len(question.levels)
            if not limits.min_levels <= count <= limits.max_levels:
                violations.append(
                    f"questions.{question.name}.levels: {count} levels is outside "
                    f"{limits.min_levels}-{limits.max_levels}"
                )
    if request.context_kind == "json":
        depth = _json_depth(request.context)
        if depth > limits.max_json_depth:
            violations.append(
                f"context: JSON depth {depth} exceeds maxJsonDepth {limits.max_json_depth}"
            )
    size_violation: str | None = None
    size = request_size_bytes(ask_request)
    if size > limits.max_request_bytes:
        size_violation = f"request: {size} bytes exceeds maxRequestBytes {limits.max_request_bytes}"
    if violations:
        if size_violation is not None:
            violations.append(size_violation)
        return ERROR_INVALID_REQUEST, violations
    if size_violation is not None:
        return ERROR_TOO_LARGE, [size_violation]
    return None


def usage_dict(usage: DecisionUsage | None) -> dict[str, int | None] | None:
    """Preserve every reported usage field under snake_case keys."""
    if usage is None:
        return None
    reported = {
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "cached_input_tokens": usage.cached_input_tokens,
        "cache_write_tokens": usage.cache_write_tokens,
        "reasoning_tokens": usage.reasoning_tokens,
    }
    for name, value in reported.items():
        if value is not None and (
            isinstance(value, bool) or not isinstance(value, int) or value < 0
        ):
            raise _ProtocolViolation(f"usage {name} is not a nonnegative integer")
    return reported


class _ProtocolViolation(ValueError):
    """A decision answer that breaks the answer rules."""


def _probability(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise _ProtocolViolation(f"{label} is missing or not a number")
    number = float(value)
    if not math.isfinite(number) or not 0.0 <= number <= 1.0:
        raise _ProtocolViolation(f"{label} is outside 0-1")
    return number


def _distribution(entries: Any, expected: Sequence[str], key: str, label: str) -> dict[str, float]:
    if not isinstance(entries, list) or len(entries) != len(expected):
        raise _ProtocolViolation(f"{label} probabilities do not cover every {key} once")
    result: dict[str, float] = {}
    for entry, name in zip(entries, expected, strict=True):
        actual = getattr(entry, key, None)
        if actual != name:
            raise _ProtocolViolation(f"{label} probabilities are not in request order")
        result[name] = _probability(getattr(entry, "probability", None), f"{label} {key}")
    if abs(sum(result.values()) - 1.0) > _PROBABILITY_SUM_TOLERANCE:
        raise _ProtocolViolation(f"{label} probabilities do not sum to 1")
    return result


def _convert_answer(question: DecisionQuestionSpec, answer: DecisionAnswer) -> dict[str, Any]:
    """Validate one answer and return its output form, without repairing it."""
    label = f"answer '{question.name}'"
    kind = getattr(answer.kind, "value", answer.kind)
    if kind == "refused":
        return {"kind": "refused"}
    if kind != question.kind:
        raise _ProtocolViolation(f"{label} has kind {kind!r}, expected {question.kind!r}")
    converted: dict[str, Any] = {"kind": kind}
    if kind == "boolean":
        converted["probability"] = _probability(answer.probability, f"{label} probability")
    elif kind == "choice":
        values = [value for value, _ in question.options]
        if answer.value not in values:
            raise _ProtocolViolation(f"{label} picked an option that was not offered")
        converted["value"] = answer.value
        probabilities = _distribution(answer.probabilities, values, "value", label)
        converted["probabilities"] = probabilities
        winner = max(probabilities, key=probabilities.__getitem__)
        if answer.value != winner:
            raise _ProtocolViolation(f"{label} did not pick the first most probable option")
        maximum = probabilities[winner]
        if answer.confidence is not None:
            confidence = _probability(answer.confidence, f"{label} confidence")
            expected_confidence = (maximum - 1 / len(values)) / (1 - 1 / len(values))
            if not math.isclose(
                confidence, expected_confidence, abs_tol=_PROBABILITY_SUM_TOLERANCE
            ):
                raise _ProtocolViolation(f"{label} confidence does not match its probabilities")
            converted["confidence"] = confidence
        if answer.tied is not None:
            tied = sum(value == maximum for value in probabilities.values()) > 1
            if not isinstance(answer.tied, bool) or answer.tied != tied:
                raise _ProtocolViolation(f"{label} tied does not match its probabilities")
            converted["tied"] = answer.tied
    else:
        labels = [level for level, _ in question.levels]
        if answer.level not in labels:
            raise _ProtocolViolation(f"{label} picked a level that was not offered")
        score = answer.score
        if isinstance(score, bool) or not isinstance(score, int | float):
            raise _ProtocolViolation(f"{label} score is missing or not a number")
        if not math.isfinite(score) or not 0.0 <= float(score) <= len(labels) - 1:
            raise _ProtocolViolation(f"{label} score is outside the level range")
        converted["level"] = answer.level
        converted["score"] = float(score)
        probabilities = _distribution(answer.probabilities, labels, "label", label)
        converted["probabilities"] = probabilities
        if answer.level != max(probabilities, key=probabilities.__getitem__):
            raise _ProtocolViolation(f"{label} did not pick the first most probable level")
        expected_score = sum(index * probabilities[level] for index, level in enumerate(labels))
        if not math.isclose(score, expected_score, abs_tol=_PROBABILITY_SUM_TOLERANCE):
            raise _ProtocolViolation(f"{label} score does not match its probabilities")
    if answer.vendor_confidence is not None:
        confidence = answer.vendor_confidence
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, int | float)
            or not math.isfinite(confidence)
        ):
            raise _ProtocolViolation(f"{label} vendor confidence is not a finite number")
        converted["vendor_confidence"] = confidence
    return converted


def outcome_from_result(request: PreparedDecision, result: DecisionsAskResult) -> DecisionOutcome:
    """Validate a typed result and apply the all-or-nothing refusal rule.

    Any refused question makes the whole step ``ok: false`` with
    ``error_kind: refused``; every returned answer and the reported usage are
    preserved. Malformed answers become ``upstreamProtocol`` with no answers.
    """
    usage = None
    model = result.model if isinstance(result.model, str) and result.model else request.model
    answers: dict[str, dict[str, Any]] = {}
    try:
        usage = usage_dict(result.usage)
        if len(result.answers) != len(request.questions):
            raise _ProtocolViolation(
                f"{len(result.answers)} answers were returned for "
                f"{len(request.questions)} questions"
            )
        for question, answer in zip(request.questions, result.answers, strict=True):
            if answer.name != question.name:
                raise _ProtocolViolation(
                    f"answer {answer.name!r} does not match question {question.name!r} "
                    "in request order"
                )
            answers[question.name] = _convert_answer(question, answer)
    except _ProtocolViolation as violation:
        return decision_failure(
            request, ERROR_UPSTREAM_PROTOCOL, str(violation), model=model, usage=usage
        )
    refused = [name for name, answer in answers.items() if answer["kind"] == "refused"]
    if refused:
        outcome = decision_failure(
            request,
            ERROR_REFUSED,
            f"Refused question(s): {', '.join(refused)}.",
            model=model,
            usage=usage,
            answers=answers,
        )
        outcome.error = (
            f"Decision step '{request.step_name}': the decision model refused "
            f"{len(refused)} of {len(answers)} question(s): {', '.join(refused)}."
        )
    else:
        outcome = DecisionOutcome(
            ok=True, error_kind=None, model=model, answers=answers, usage=usage
        )
    outcome.upstream_model = result.upstream_model
    outcome.latency_ms = result.latency_ms
    return outcome


def outcome_from_rpc_error(request: PreparedDecision, error: Any) -> DecisionOutcome:
    """Map a JSON-RPC error from a ``decisions.*`` method to a stable outcome.

    ``error.data`` is parsed as the SDK's ``DecisionErrorData``. A missing or
    unrecognized payload falls back to ``unsupported`` for an unknown method,
    and ``unavailable`` otherwise; a disabled flag is reported only when the
    runtime says so.
    """
    from copilot.rpc import DecisionErrorData

    data = getattr(error, "data", None)
    parsed = None
    if isinstance(data, dict):
        try:
            parsed = DecisionErrorData.from_dict(data)
        except Exception:  # noqa: BLE001 - malformed diagnostics are not authoritative
            parsed = None
    if parsed is None:
        code = getattr(error, "code", None)
        kind = ERROR_UNSUPPORTED if code == _JSONRPC_METHOD_NOT_FOUND else ERROR_UNAVAILABLE
        message = getattr(error, "message", None)
        detail = f"Runtime error: {_truncate(str(message))}" if message else None
        return decision_failure(request, kind, detail)
    kind = str(getattr(parsed.kind, "value", parsed.kind))
    details: list[str] = []
    for violation in parsed.violations or []:
        text = f"{violation.path}: {violation.rule}"
        if violation.actual is not None or violation.limit is not None:
            text += f" (actual {violation.actual}, limit {violation.limit})"
        details.append(text)
    if parsed.retry_after_ms is not None:
        details.append(f"Retry after {parsed.retry_after_ms} ms.")
    if parsed.status_code is not None:
        details.append(f"Backend status {parsed.status_code}.")
    return decision_failure(request, kind, _truncate("; ".join(details)) if details else None)
