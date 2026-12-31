# Apple hardware evaluation

Use this runbook to evaluate a specific Mac and Conductor build. A valid
object is not necessarily a correct classification. A successful tool-free
run does not test MCP, and a developer build does not verify distribution.

## Evidence and limits

| Check | Evidence |
|---|---|
| Workflow examples | Offline validation and fake-provider runs cover the four flag combinations, category-only cloud prompt and clock allowlist/opt-out. |
| Evaluation harness | Synthetic inference with controlled stdio, loopback HTTP and SSE peers exercises the test harness, not the native model. |
| Native development probe | On one Apple Silicon Mac (macOS 27.3.1, SDK 27.3, Swift 6.4.4), the native probe reported AFM 3 Core Advanced and an 8,192-token window. It exercised two pending callbacks in one round, a guided answer, tool-disabled repair, cancellation and rejection of oversized results and excess rounds. This is not a default window or a transport test. |
| Release install, repair, rollback and disconnected first run | Unverified until tested with the signed release on a clean Mac without developer tools. |
| Development helper with Python supervisor | One provisional run passed all 12 cases, including guided callbacks and cancellation on stdio, HTTP and SSE. At 1/2/4/8 callers the short queue tests completed about 3.6–3.8 requests/second. There were no generation failures, one incorrect flag pair and no misroutes in that pass. An earlier pass had a misroute. The local build was injected for testing, not installed from a signed release. |
| Noninteractive, locked screen, `launchd` | Unverified. Do not rely on unattended monitoring based on an interactive result. |

## Prepare for everyday evaluation

Use these steps for a development or installed build, not as evidence for
[release gate R](#release-gate-r-offline-first-use).

1. Use a dedicated account and synthetic inputs. Record hardware and memory,
   OS build, locale, power mode, CLI version and whether the helper is a
   signed release or a development build. Don't record credentials, prompts,
   responses, headers, run logs or tool payloads.
2. Follow [installation and readiness](apple.md#install-and-check-readiness).
   Run `conductor doctor --provider apple --models` and record the reported
   variant and window. Disabled Apple Intelligence or unfinished assets are
   readiness failures, not classification errors.

## Release gate R: offline first use

Follow the [Apple distribution checklist](../release-checklist.md#apple-distribution-gate-r)
for each exact candidate, including tag builds and reruns. An online
readiness check can cache a successful assessment and invalidate the test.

1. Provision the matching CLI wheel, dependencies, classifier example and
   Apple Intelligence assets on a clean native Apple Silicon Mac running
   macOS 27+ without developer tools. Stage the intact candidate ZIP and
   adjacent checksum. Use a fresh snapshot with no cached candidate ticket.
2. **Disconnect external networking before installing, verifying or probing
   the candidate.** Stay offline. Run the checklist's manual helper installer
   in the matching CLI environment, then `conductor doctor --provider apple --check`.
   Record Gatekeeper and first-launch results.
3. Run the no-MCP classifier with
   `conductor run examples/apple-classifier.yaml --input message="Export crashes."`.
   Record the result. Repeat with unrelated model environment settings pointing
   to an inert endpoint. Verify separately that a missing helper fails explicitly
   instead of using a cloud model.

Test the release installer, same-tag repair, upgrade and rollback separately.
Do not reuse a previously verified installation as offline first-use evidence.

## Run the synthetic evaluation

Use a prepared test environment with the locked development dependencies
and the verified helper installed **in that environment**. Run serially
from the repository root. Both the `real_api` marker selection and
`CONDUCTOR_APPLE_REAL=1` are required. Neither command installs anything.

```bash
# No MCP. Run with external networking disabled and assets already present.
CONDUCTOR_APPLE_REAL=1 python -m pytest -s -q -m real_api \
  tests/test_integration/test_apple_real.py -k local

# Separate live tool tests. Allow loopback; no external service is needed.
CONDUCTOR_APPLE_REAL=1 python -m pytest -s -q -m real_api \
  tests/test_integration/test_apple_real.py -k native_callback
```

The first command exercises a bug report, feature request, mixed intent,
non-ticket, conflicting instructions, negation and a longer synthetic
message. It repeats the first case to compare first-call and subsequent
latency. These are not independent samples. Run after a fresh boot and
again warm; the test cannot force a cold OS model cache. Record:

- `device` and `case` JSON lines: version, OS, variant, window, latency and
  token counts. A missing isolated last-call input is not zero.
- `quality`: generation/validation failures, wrong flag pairs and false
  routes. Both flags equal means review, so a wrong pair need not change
  the route. Incorrect predictions are counted, not treated as protocol
  failures. A separate case exercises nested constraints and over-window
  rejection followed by a fresh successful request.
- `queue`: 1, 2, 4 and 8 submitted callers sharing **one** provider. Report
  successful requests/second, time to acquire the lease (including helper
  readiness), end-to-end latency and failures. Record system memory use and
  Activity Monitor memory pressure during each batch. The child RSS high-water
  mark is process-wide for reaped children, not a measurement of model memory.
  Do not increase active model concurrency based on these results.

For each transport the second command uses a controlled `fixture__lookup`
tool. It checks a real server receipt, a guided answer, usage and balanced
events. A separate request stalls after receipt so cancellation happens
while a callback is pending. Record cancellation latency, teardown failures
and any surviving test processes. Loopback does not verify production OAuth,
network latency or a particular external server.

Test authorization **independently** of the model's willingness to call a
tool. The following tests use controlled grants and callbacks; no hardware
opt-in is needed:

```bash
python -m pytest -q tests/test_providers/test_apple_tools.py \
  tests/test_providers/test_apple_dispatch.py
```

For native development, `native/conductor-apple/test.sh` exercises the fake
model. On a provisioned development Mac,
`CONDUCTOR_APPLE_REAL=1 native/conductor-apple/test.sh` additionally runs the
native probe. Do not run it concurrently with the provider evaluation.

## Unattended checks

Run the same short classifier separately from a terminal, with stdin closed,
through an isolated user `launchd` job with absolute paths, and while the
screen is locked. Check actual start and finish times to distinguish a
locked-screen completion from work deferred until unlock. For each mode
record readiness, attempted/completed counts, queue time, cancellation,
cleanup, pressure and failure class. Remove the test job afterwards. Mark
unavailable modes **unverified** rather than extrapolating from other runs.
