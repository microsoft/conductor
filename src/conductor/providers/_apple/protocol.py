"""Strict, bounded v1 Apple helper frames. Neither peer's diagnostics are wire-safe."""

from __future__ import annotations

import json
import math
import re
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, StringConstraints

from conductor.exceptions import ProviderError

VERSION = 1
MAX_FRAME_BYTES = 4 * 1024 * 1024

_HOST_ERRORS = {
    "protocol": "Invalid or unexpected Apple helper frame.",
    "version_mismatch": "Apple helper version mismatch. Run conductor provider apple setup again.",
    "transport": "Apple helper disconnected before completing the request.",
    "startup": "Apple helper could not start. Check the installation and working directory.",
    "closed": "Apple helper client is closed.",
    "shutdown": "Apple helper shutdown could not be confirmed. Stop the run before retrying.",
    "too_large": "Apple helper frame exceeds 4 MiB. Reduce the input or tool output.",
}
_NATIVE_ERRORS = {
    "context_overflow": "Apple model context exceeded. Reduce the prompt, tools or response limit.",
    "refusal": "Apple model refused the request.",
    "timeout": "Apple model request timed out.",
    "cancelled": "Apple model request cancelled.",
    "tool_failed": "Apple model tool call failed.",
    "rate_limited": "Apple model rate limit reached.",
    "iteration_limit": "Apple model tool round limit reached.",
    "unavailable": "Apple Intelligence is unavailable. Check device settings and model downloads.",
    "invalid_request": "Apple model rejected the generation parameters.",
    "invalid_schema": "Apple model does not support the requested schema.",
    "protocol_error": "Invalid Apple helper protocol exchange.",
    "generation_failed": "Apple on-device generation failed.",
    "unsupported_language_or_locale": "Apple model does not support this language or locale.",
    "assets_unavailable": "Apple model assets are unavailable. Check model downloads.",
}
_REASONS = {"deviceNotEligible", "appleIntelligenceNotEnabled", "modelNotReady", "unknown"}


class AppleError(ProviderError):
    """Keep the machine code separate from the trusted, user-facing diagnostic."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(
            _HOST_ERRORS.get(code) or _NATIVE_ERRORS.get(code, "Apple model request failed."),
            provider_name="apple",
            is_retryable=False,
        )


_Name = Annotated[str, StringConstraints(min_length=1)]


class _Fields(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class _Tool(_Fields):
    name: _Name
    description: str
    parameters: dict[str, Any]


class _Generation(_Fields):
    session_id: _Name
    repair: bool
    instructions: str
    prompt: str
    output_schema: dict[str, Any] | None = Field(alias="schema")
    tools: list[_Tool]
    temperature: float | None = Field(ge=0, le=1)
    max_tokens: PositiveInt
    max_iterations: PositiveInt
    margin: PositiveInt


class _Description(_Fields):
    version: _Name
    available: bool
    reason: str | None
    variant: str | None = None
    os: str
    context_size: NonNegativeInt | None = None


class _Count(_Fields):
    tokens: NonNegativeInt


class _Usage(_Fields):
    input_tokens: NonNegativeInt
    output_tokens: NonNegativeInt
    cache_read_tokens: NonNegativeInt
    last_call_input_tokens: NonNegativeInt | None


class _Result(_Fields):
    text: str
    usage: _Usage


class _Call(_Fields):
    call_id: _Name
    name: _Name
    arguments: dict[str, Any]
    round: PositiveInt
    batch_size: PositiveInt = Field(le=32)


class _Error(_Fields):
    code: _Name
    message: str


class _ToolError(_Error):
    call_id: _Name


class _ToolResult(_Fields):
    call_id: _Name
    text: str


_HOST = {
    "describe": _Fields,
    "count_tokens": _Generation,
    "generate": _Generation,
    "tool_result": _ToolResult,
    "tool_error": _ToolError,
    "cancel": _Fields,
}
_RESULT = {"describe": _Description, "count_tokens": _Count, "generate": _Result}


def encode(kind: str, request_id: str, fields: dict[str, Any]) -> bytes:
    """Validate the host allowlist before flattening, including tool descriptors."""
    try:
        checked = _HOST[kind].model_validate(fields)
        if isinstance(checked, _Generation):
            names = {tool.name for tool in checked.tools}
            if len(names) != len(checked.tools) or (checked.repair and checked.tools):
                raise ValueError
        if not isinstance(request_id, str) or not request_id:
            raise ValueError
        frame = {"v": VERSION, "id": request_id, "kind": kind, **fields}
        data = json.dumps(
            frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    except (ValueError, TypeError, KeyError, RecursionError):
        raise AppleError("protocol") from None
    if len(data) > MAX_FRAME_BYTES:
        raise AppleError("too_large")
    return data + b"\n"


def _unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj = dict(pairs)
    if len(pairs) != len(obj):
        raise ValueError
    return obj


def _finite(value: str) -> float:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def decode(line: bytes, request_id: str, request_kind: str) -> dict[str, Any]:
    """Decode one complete helper frame without exposing invalid bytes in errors."""
    if len(line) > MAX_FRAME_BYTES + 1:
        raise AppleError("too_large")
    try:
        if not line.endswith(b"\n"):
            raise ValueError
        frame = json.loads(
            line.decode(), object_pairs_hook=_unique, parse_constant=_finite, parse_float=_finite
        )
        if b"\\u" in line:
            # json.loads accepts unpaired surrogates in escapes, including nested arguments.
            json.dumps(frame, ensure_ascii=False).encode()
        if not isinstance(frame, dict) or not request_id or frame.get("id") != request_id:
            raise ValueError
        if type(frame.get("v")) is not int or frame["v"] != VERSION:
            raise AppleError("version_mismatch")
        kind = frame["kind"]
        fields = {k: v for k, v in frame.items() if k not in ("v", "id", "kind")}
        if kind == "result":
            checked = _RESULT[request_kind].model_validate(fields)
            if isinstance(checked, _Description):
                if checked.available:
                    if not checked.variant or not checked.context_size or checked.reason:
                        raise ValueError
                elif checked.reason not in _REASONS:
                    frame["reason"] = "unknown"
                frame.setdefault("context_size", None)
                frame.setdefault("variant", None)
                for key in ("variant", "os"):
                    label = frame[key]
                    if label and not re.fullmatch(r"[\w .()+-]{1,100}", label):
                        frame[key] = "unknown"
            if isinstance(checked, _Result):
                usage = checked.usage
                largest = max(usage.cache_read_tokens, usage.last_call_input_tokens or 0)
                if largest > usage.input_tokens:
                    raise ValueError
        elif kind == "error":
            error = _Error.model_validate(fields)
            frame["message"] = _NATIVE_ERRORS[error.code]
        elif kind == "tool_call" and request_kind == "generate":
            _Call.model_validate(fields)
        else:
            raise ValueError
    except (ValueError, TypeError, KeyError, RecursionError):
        raise AppleError("protocol") from None
    return frame
