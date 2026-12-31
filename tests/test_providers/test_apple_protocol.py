"""Conformance and negative cases for the Python half of the shared Apple protocol."""

import json
from pathlib import Path
from typing import Any

import pytest

from conductor.providers._apple.protocol import MAX_FRAME_BYTES, AppleError, decode, encode

FRAMES = json.loads((Path(__file__).parents[1] / "fixtures/apple/frames.json").read_text())


def _line(frame: dict[str, Any]) -> bytes:
    return json.dumps(frame).encode() + b"\n"


@pytest.mark.parametrize("case", ["text", "guided", "repair", "cancel", "failed_tool"])
def test_shared_frames(case: str) -> None:
    for frame in FRAMES[case]:
        if frame["kind"] in ("result", "error", "tool_call"):
            result = decode(_line(frame), frame["id"], "generate")
            if frame["kind"] == "error":
                assert result["code"] == frame["code"]
                assert result["message"] != frame["message"]
            else:
                assert result == frame
        else:
            fields = {k: v for k, v in frame.items() if k not in ("id", "kind", "v")}
            assert json.loads(encode(frame["kind"], frame["id"], fields)) == frame
    assert decode(_line(FRAMES["second_call"]), "g", "generate") == FRAMES["second_call"]


@pytest.mark.parametrize(
    "line",
    [
        _line(FRAMES["invalid_version"]),
        _line(FRAMES["invalid_call"]),
        _line(FRAMES["text"][1]),  # stale request
        _line({**FRAMES["guided"][1], "round": True}),
        _line({**FRAMES["guided"][1], "batch_size": True}),
        _line({**FRAMES["guided"][1], "batch_size": 0}),
        _line({**FRAMES["guided"][1], "batch_size": 33}),
        _line({k: v for k, v in FRAMES["guided"][1].items() if k != "batch_size"}),
        _line({**FRAMES["guided"][1], "v": True}),
        _line({**FRAMES["guided"][1], "arguments": {"x": float("inf")}}),
        _line({**FRAMES["guided"][1], "arguments": {"x": "\ud800"}}),
        _line({**FRAMES["guided"][-1], "usage": {}}),
        _line({**FRAMES["refusal"], "code": "sensitive"}),
        _line(FRAMES["refusal"]).rstrip(),
        b'{"v":1,"id":"g","kind":"error","code":"timeout","code":"refusal","message":""}\n',
        b'{"v":1,"id":"g","kind":"result","text":"\xff"}\n',
        b"[]\n",
    ],
)
def test_invalid_frames_are_safe(line: bytes) -> None:
    with pytest.raises(AppleError) as caught:
        decode(line, "g", "generate")
    assert not caught.value.is_retryable
    assert "sensitive" not in str(caught.value)


def test_exact_limit_is_bytes_not_codepoints_or_newline() -> None:
    fields = {"call_id": "1", "text": "🌊\n"}
    size = len(encode("tool_result", "a", fields)) - 1
    fields["text"] += "x" * (MAX_FRAME_BYTES - size)
    assert len(encode("tool_result", "a", fields)) == MAX_FRAME_BYTES + 1
    fields["text"] += "x"
    with pytest.raises(AppleError, match="4 MiB"):
        encode("tool_result", "a", fields)


def test_only_generation_fields_and_public_tool_definitions_go_on_wire() -> None:
    request = FRAMES["guided"][0]
    params = {k: v for k, v in request.items() if k not in ("id", "kind", "v")}
    assert json.loads(encode("count_tokens", "g", params)) == {**request, "kind": "count_tokens"}
    for extra in (
        {"id": "overwrite"},
        {"repair": True},
        {"tools": [{**params["tools"][0], "headers": {"Authorization": "sensitive"}}]},
    ):
        with pytest.raises(AppleError) as caught:
            encode("generate", "g", params | extra)
        assert "sensitive" not in str(caught.value)


def test_unavailable_reason_does_not_trust_diagnostic_text() -> None:
    frame = {
        "v": 1,
        "kind": "result",
        "id": "d",
        "version": "1",
        "os": "27",
        "available": False,
        "reason": "sensitive",
    }
    assert decode(_line(frame), "d", "describe")["reason"] == "unknown"
    invalid = {**frame, "os": "os\nsecret", "variant": "token=secret"}
    assert "secret" not in str(decode(_line(invalid), "d", "describe"))
    with pytest.raises(AppleError):
        decode(_line({**frame, "available": True, "reason": None}), "d", "describe")
