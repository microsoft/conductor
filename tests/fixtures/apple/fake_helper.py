"""Deterministic stdin/stdout peer for Apple provider and engine tests."""

import json
import os
import signal
import sys
import time
from importlib.metadata import version
from pathlib import Path
from typing import Any

MODE = sys.argv[1] if len(sys.argv) > 1 else "normal"


def write(frame: dict[str, Any]) -> None:
    data = json.dumps(frame, ensure_ascii=False).encode() + b"\n"
    if MODE == "fragment":
        sys.stderr.buffer.write(b"private diagnostic" * 65536)
        for byte in data:
            sys.stdout.buffer.write(bytes([byte]))
            sys.stdout.buffer.flush()
    else:
        sys.stdout.buffer.write(data)
        sys.stdout.buffer.flush()


def serve() -> None:
    if MODE == "ignore":
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    for line in sys.stdin.buffer:
        request = json.loads(line)
        header = {"v": 1, "id": request["id"]}
        result = {**header, "kind": "result"}
        kind = request["kind"]
        if kind == "describe":
            if MODE == "startup_exit":
                return
            if MODE == "startup_stall":
                Path("started").touch()
                continue
            write(
                {
                    **result,
                    "v": 2 if MODE == "wrong_protocol" else 1,
                    "version": "wrong" if MODE == "wrong_build" else version("conductor-cli"),
                    "available": MODE != "unavailable",
                    "reason": "modelNotReady" if MODE == "unavailable" else None,
                    "variant": "synthetic",
                    "os": "macOS 27.0",
                    "context_size": 8192,
                }
            )
            continue
        if MODE in {"wrong_build", "wrong_protocol"}:
            Path("unexpected_request").touch()
        if kind == "count_tokens":
            write({**result, "tokens": len(request["prompt"]) + len(request["instructions"]) + 10})
            continue
        if kind in {"cancel", "tool_error"}:
            if MODE == "startup_stall":
                Path(kind).write_text(line.decode())
            code = "cancelled" if kind == "cancel" else "tool_failed"
            write({**header, "kind": "error", "code": code, "message": "private diagnostic"})
            continue
        if MODE in {"duplicate_timeout", "duplicate_rate_limited"}:
            with Path("generations").open("a") as log:
                print(request["id"], file=log)
            code = MODE.removeprefix("duplicate_")
            error = {**header, "kind": "error", "code": code, "message": "busy"}
            sys.stdout.buffer.write((json.dumps(error).encode() + b"\n") * 2)
            sys.stdout.buffer.flush()
            continue
        if MODE == "exit":
            return
        if MODE == "ignore":
            Path("started").touch()
            time.sleep(60)
        if MODE == "malformed":
            sys.stdout.buffer.write(b"private diagnostic\n")
            return
        if MODE == "oversize":
            sys.stdout.buffer.write(b"x" * (9 * 1024 * 1024) + b"\n")
            return
        if MODE == "refusal":
            write({**header, "kind": "error", "code": "refusal", "message": request["prompt"]})
            continue
        if MODE == "rate_before_tool":
            write({**header, "kind": "error", "code": "rate_limited", "message": "busy"})
            continue
        text = request["prompt"]
        if MODE == "cwd":
            text = json.dumps([os.getcwd(), os.getenv("SYNTHETIC_SECRET"), sys.argv])
        usage = {
            "input_tokens": 52,
            "output_tokens": 3,
            "cache_read_tokens": 0,
            "last_call_input_tokens": 52,
        }
        result.update(
            text='{"answer":"ok"}' if request["schema"] is not None else text, usage=usage
        )
        if request["tools"]:
            batch = MODE in {"parallel", "incomplete_batch", "duplicate_call"}
            callback = {
                **header,
                "kind": "tool_call",
                "round": 1,
                "batch_size": 2 if batch else 1,
                "call_id": "first",
                "name": request["tools"][0]["name"],
                "arguments": {},
            }
            write(callback)
            if MODE == "callback_exit":
                while not Path("callback_started").is_file():
                    time.sleep(0.01)
                return
            if MODE == "duplicate_call":
                write(callback)
            if MODE == "parallel":
                write({**callback, "call_id": "second"})
            if MODE == "early_result":
                write(result)
            for call in ["first", "second"] if MODE == "parallel" else ["first"]:
                reply = json.loads(sys.stdin.buffer.readline())
                if reply["kind"] in {"cancel", "tool_error"}:
                    if MODE == "record_abort":
                        Path(reply["kind"]).write_text(json.dumps(reply))
                    return
                assert reply["id"] == request["id"] and reply["call_id"] == call
                assert reply["kind"] == "tool_result"
            if MODE == "lost_reply":
                return
            if MODE == "rate_after_tool":
                write({**header, "kind": "error", "code": "rate_limited", "message": "busy"})
                continue
        if MODE == "duplicate_result":
            sys.stdout.buffer.write((json.dumps(result).encode() + b"\n") * 2)
            sys.stdout.buffer.flush()
        else:
            write(result)


if __name__ == "__main__":
    serve()
