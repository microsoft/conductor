# On-device Foundation Models helper

For provider use, [build the installed helper](../../docs/providers/apple.md#install-and-check-readiness).
The Swift sources live in `src/conductor/providers/_apple/swift/`.
For development on an arm64 Mac with the macOS 27 SDK, from the repository root:

```sh
version=$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml)
native/conductor-apple/build.sh "$version" native/conductor-apple/.build/conductor-apple
native/conductor-apple/test.sh
CONDUCTOR_APPLE_REAL=1 native/conductor-apple/test.sh
```

The first command builds a development executable, not a distribution artifact.
The default tests build the real binary but run a separately linked fake model
against [shared v1 frames](../../tests/fixtures/apple/frames.json). The last
command additionally requires Apple Intelligence and locally available assets.
It runs a direct SDK accounting probe and sends synthetic requests to the real
helper with an empty environment. Python supplies all tool answers. Neither
test requires a server, credentials or a network connection.

## Gate N: observed synthetic transcript

macOS 27.3.1 (26C91), arm64, SDK 27.3, Swift 6.4.4, AFM 3 Core Advanced,
8,192-token window. These are observations, not constants. Replay the exact
requests in `Tests/wire.py` using the opt-in command above. Callback order,
cache hits, model responses and token counts may vary.

| Request | Observation |
| --- | --- |
| Guided fixture, ask for the common color of items 2 and 3 | Native count 163. Two `lookup` callbacks in round 1, both outstanding before either reply. |
| Reply `violet` to both | `{"answer":"violet"}`. Input 347 including 222 cached, output 50, last-call input null. |
| Same session, ask to use `lookup` again with tools disabled | No callback. Input count and observed input both 287, output 13. |
| New text session, count in words, `max_tokens: 1` | `one`. SDK output usage 2: the response cap limits content, not aggregate usage. |
| Oversized prompt reserve or `orange ` repeated once per window token as a result | `context_overflow`; no further dispatch. |
| Two round-1 replies, each ` blue` repeated 4,128 times | Each reply succeeded paired with a short `blue` in the other slot. Together they returned exactly one `context_overflow`, no further call, then a fresh text request succeeded on the same process. |
| Item 2 directs a second lookup of item 8 | Limit 1: `iteration_limit` before the second callback. Limit 2: round 2 allowed, final `violet`. |
| Cancel during generation or with a callback pending | One `cancelled` error, no further callbacks, next handshake successful. |

`Tests/Probe.swift` independently checked native accounting. The initial
transcript measured 171 tokens (schema alone 48, tools alone 95); the first
model call consumed 132 input and 37 output. Appending both proposed outputs
to the full transcript measured 235, equal to the final call's input. Final
usage was 235 input (234 cached) and 13 output, versus session totals of 367
input (234 cached) and 50 output. A tool-disabled follow-up added 259 input
and 13 output. The helper reports per-generation session deltas. It counts
the complete proposed transcript, not the sum of overlapping measurements,
and reserves the host's margin and answer budget again before each callback
and before returning each result to the model.

The deterministic counterpart uses the same `BatchResults` projection with a
one-token-per-byte counter. With a 692-token window and 192 tokens reserved,
both 52 + 400 + 4 controls fit. The joint 52 + 400 + 400 case fails even
without the reserve. The host checks the next request ID and drains stdout
at EOF to catch a late callback or duplicate terminal frame.
