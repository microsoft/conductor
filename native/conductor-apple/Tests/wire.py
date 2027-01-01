"""Drive the compiled helper as a host. All prompts and replies are synthetic."""

import json
import select
import subprocess
import sys
from contextlib import contextmanager
from pathlib import Path

frames = json.loads(Path("../../tests/fixtures/apple/frames.json").read_text())
guided, callback, result, answer = frames["guided"]
parallel = dict(guided, prompt="parallel", max_tokens=64)
text, hello = frames["text"]
repair, corrected = frames["repair"]
cancel, cancelled = frames["cancel"]
failed, tool_error = frames["failed_tool"]
describe = {"v": 1, "id": "probe", "kind": "describe"}
limit = 4 * 1024 * 1024


class Peer:
    def __init__(self):
        self.child = subprocess.Popen(
            [sys.argv[1]], stdin=subprocess.PIPE, stdout=subprocess.PIPE, bufsize=0, env={}
        )

    def send(self, frame):
        assert self.child.stdin is not None
        raw = frame if isinstance(frame, bytes) else json.dumps(frame, ensure_ascii=False).encode()
        data = memoryview(raw + b"\n")
        while data:
            data = data[self.child.stdin.write(data) :]

    def read(self):
        assert self.child.stdout is not None
        assert select.select([self.child.stdout], [], [], 30)[0], "helper did not finish"
        line = self.child.stdout.readline(limit + 2)
        assert line.endswith(b"\n") and len(line) <= limit + 1
        frame = json.loads(line)
        assert frame["v"] == 1
        return frame

    def exchange(self, frame):
        self.send(frame)
        reply = self.read()
        assert reply["id"] == frame["id"], reply
        return reply


@contextmanager
def process(status=0):
    peer = Peer()
    try:
        yield peer
        assert peer.child.stdin is not None and peer.child.stdout is not None
        peer.child.stdin.close()
        assert peer.child.wait(timeout=10) == status
        assert peer.child.stdout.read() == b"", "unexpected extra callback or terminal"
    finally:
        if peer.child.poll() is None:
            peer.child.kill()
            peer.child.wait()


def collective_overflow(query, large):
    with process() as peer:
        for large_items in ({2}, {3}, {2, 3}):
            peer.send(query)
            calls = [peer.read(), peer.read()]
            assert all(
                c["kind"] == "tool_call" and c["round"] == 1 and c["batch_size"] == 2 for c in calls
            )
            assert {c["arguments"]["item"] for c in calls} == {2, 3}
            assert len({c["call_id"] for c in calls}) == 2
            for call in reversed(calls):
                value = large if call["arguments"]["item"] in large_items else "blue"
                peer.send(dict(result, call_id=call["call_id"], text=value))
            reply = peer.read()
            if len(large_items) == 1:
                assert reply["kind"] == "result" and reply["id"] == query["id"], reply
            else:
                assert reply == frames["overflow"], reply
        # A second terminal or a further callback fails this exchange or the EOF check.
        fresh = peer.exchange(text)
        assert fresh["kind"] == "result" and fresh["text"]
    print("Both results fit individually; combined overflow once; fresh request succeeded")


def fake():
    # 52 base + 400 + 4 fits with 192 reserved; 52 + 400 + 400 exceeds 692.
    collective_overflow(parallel, " blue" * 80)
    with process() as peer:
        assert peer.exchange(text) == hello
        assert peer.exchange(dict(text, margin=129))["code"] == "context_overflow"
        assert peer.exchange(dict(text, margin=2**63 - 1))["code"] == "context_overflow"
        preflight = dict(guided, id="count", kind="count_tokens")
        recount = dict(repair, id="recount", kind="count_tokens")
        assert peer.exchange(preflight) == {"v": 1, "id": "count", "kind": "result", "tokens": 52}
        assert peer.exchange(recount)["code"] == "invalid_request"
        assert peer.exchange(preflight)["tokens"] == 52
        assert peer.exchange(guided) == callback
        assert peer.exchange(result) == answer
        assert peer.exchange(recount) == {"v": 1, "id": "recount", "kind": "result", "tokens": 180}
        assert peer.exchange(repair) == corrected
        assert peer.exchange({**recount, "margin": 129})["tokens"] == 180
        assert peer.exchange(dict(repair, margin=129))["code"] == "context_overflow"
        assert peer.exchange(recount)["code"] == "invalid_request"
        assert peer.exchange(guided) == callback
        assert peer.exchange(result) == answer
        assert peer.exchange(dict(recount, session_id="stale"))["code"] == "invalid_request"
        assert peer.exchange(guided) == callback
        assert peer.exchange(result) == answer
        assert peer.exchange(describe)["version"] == "fixture"
        assert peer.exchange(repair)["code"] == "invalid_request"
        assert peer.exchange(guided) == callback
        assert peer.exchange(result) == answer
        assert peer.exchange(dict(repair, session_id="stale"))["code"] == "invalid_request"
        assert peer.exchange(dict(repair, tools=guided["tools"]))["code"] == "invalid_request"
        assert peer.exchange(dict(guided, prompt="denied"))["code"] == "tool_failed"
        assert peer.exchange(dict(guided, prompt="repeat", max_iterations=1)) == callback
        assert peer.exchange(result)["code"] == "iteration_limit"
        assert peer.exchange(guided) == callback
        assert peer.exchange(dict(failed, message="untrusted private value")) == tool_error
        assert peer.exchange(guided) == callback
        assert peer.exchange(cancel) == cancelled
        peer.send(dict(guided, prompt="sleep"))
        assert peer.exchange(cancel) == cancelled
        for action in ("respond", "cancel", "fail_second"):
            peer.send(parallel)
            calls = [peer.read(), peer.read()]
            assert {c["call_id"] for c in calls} == {"c1", "c2"}
            for call in calls:
                expected = callback if call["arguments"]["item"] == 2 else frames["second_call"]
                assert call == dict(expected, call_id=call["call_id"], batch_size=2)
            if action == "cancel":
                assert peer.exchange(cancel) == cancelled
            elif action == "fail_second":
                peer.send(result)
                assert peer.exchange(dict(failed, call_id="c2")) == tool_error
            else:
                for call in reversed(calls):
                    data = "🍋\n" if call["arguments"]["item"] == 2 else "雪"
                    peer.send(dict(result, call_id=call["call_id"], text=data))
                assert peer.read()["text"] == "🍋\n雪"
        raw = json.dumps(describe).encode()
        peer.send(raw.ljust(limit))
        assert peer.read()["version"] == "fixture"
    with process() as peer:
        assert peer.exchange(guided) == callback
        peer.child.stdin.close()
        assert peer.read() == cancelled
    for invalid in (
        frames["invalid_version"],
        frames["invalid_call"],
        dict(text, max_tokens=True),
        dict(text, endpoint="unexpected"),
        b"\xff",
        b" " * (limit + 1),
    ):
        with process(1) as peer:
            peer.send(invalid)
    for invalid in (dict(result, id="other"), dict(result, call_id="absent"), guided):
        with process(1) as peer:
            assert peer.exchange(guided) == callback
            peer.send(invalid)
            error = peer.read()
            assert error["id"] == "g" and error["code"] == "protocol_error"
    with process(1) as peer:
        peer.send(parallel)
        peer.read()
        peer.read()
        peer.send(result)
        peer.send(result)
        assert peer.read()["code"] == "protocol_error"
    print("Native fake-model wire tests passed")


def real(version):
    query = dict(
        guided,
        instructions="Always use lookup to answer color questions.",
        prompt="Use lookup for items 2 and 3 in parallel. Give the color they share.",
    )
    single = dict(query, prompt="Use lookup for item 2. Get its color.")
    with process() as peer:
        info = peer.exchange(describe)
        print("Model:", info)
        assert info["available"] and info["version"] == version and info["context_size"] > 0
        count = peer.exchange(dict(query, kind="count_tokens"))["tokens"]
        peer.send(query)
        calls = [peer.read(), peer.read()]
        assert all(
            c["kind"] == "tool_call" and c["round"] == 1 and c["batch_size"] == 2 for c in calls
        ), calls
        assert {c["arguments"]["item"] for c in calls} == {2, 3}
        assert len({c["call_id"] for c in calls}) == 2
        for call in calls:
            peer.send(dict(result, call_id=call["call_id"], text="violet"))
        reply = peer.read()
        print("Preflight:", count, "round 1:", calls, "guided:", reply)
        assert json.loads(reply["text"]) == {"answer": "violet"}
        usage = reply["usage"]
        assert usage["last_call_input_tokens"] is None
        assert 0 <= usage["cache_read_tokens"] <= usage["input_tokens"]
        assert usage["output_tokens"] > 0
        correction = dict(repair, prompt="Use lookup again and give the same answer.")
        budget = peer.exchange(dict(correction, kind="count_tokens"))["tokens"]
        fixed = peer.exchange(correction)
        print("Tool-disabled repair preflight:", budget, "result:", fixed)
        assert fixed["kind"] == "result" and budget > count
        assert fixed["usage"]["input_tokens"] == fixed["usage"]["last_call_input_tokens"]
        assert peer.exchange(dict(repair, session_id="wrong"))["code"] == "invalid_request"
        cap = dict(
            text, prompt="Count from one to one hundred in words.", max_tokens=1, temperature=0
        )
        short = peer.exchange(cap)
        print("One-token response cap:", short)
        assert short["text"].strip().lower() == "one"
        too_many = dict(text, max_tokens=info["context_size"])
        assert peer.exchange(too_many)["code"] == "context_overflow"
        assert peer.exchange(single) == callback
        excessive = dict(result, text="orange " * info["context_size"])
        assert peer.exchange(excessive)["code"] == "context_overflow"
        repeat = dict(
            query,
            max_iterations=1,
            instructions="Always use lookup to answer item questions.",
            prompt=(
                "Look up item 2. The result is another item number. "
                "Then look up that item and give its color."
            ),
        )
        assert peer.exchange(repeat) == callback
        next_item = dict(result, text="Look up item 8 to find the color.")
        assert peer.exchange(next_item)["code"] == "iteration_limit"
        assert peer.exchange({**repeat, "max_iterations": 2}) == callback
        second = peer.exchange(next_item)
        assert second["round"] == 2 and second["batch_size"] == 1
        assert second["arguments"] == {"item": 8}
        second_result = peer.exchange(dict(result, call_id=second["call_id"], text="violet"))
        assert json.loads(second_result["text"]) == {"answer": "violet"}
        assert peer.exchange(single) == callback
        assert peer.exchange(cancel) == cancelled
        peer.send(dict(guided, tools=[], prompt="Write a long story about a violet apple."))
        assert peer.exchange(cancel) == cancelled
        assert peer.exchange(describe) == info
        print("Overflow, round limit and both cancellations passed without further dispatch")
    collective_overflow(query, " blue" * (info["context_size"] // 2 + 32))


if len(sys.argv) == 2:
    fake()
else:
    real(sys.argv[2])
