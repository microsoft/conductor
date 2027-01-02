# Apple Foundation Models (experimental)

`apple` runs short text tasks on the Mac's built-in language model. It uses
`SystemLanguageModel.default` through a local Swift helper. There is no model
server, API key, cloud fallback or choice of model variant. macOS manages the
model assets. Availability, context size and results can change with an OS update.

## Install and check readiness

Use **Apple Silicon** with **macOS 27 or later** and a native arm64 Python
environment. Enable Apple Intelligence in System Settings and wait for the
model assets to download.

[Install Conductor](../../README.md#quick-install-recommended), then install
Apple's Command Line Tools if needed (`xcode-select --install`). Check that
the selected macOS SDK is **27 or later**. You don't need full Xcode, an
Apple Developer account or a source checkout.

```bash
xcrun --sdk macosx --show-sdk-version
conductor-apple-build
conductor doctor --provider apple --check
```

`conductor-apple-build` compiles the Swift sources shipped with your installed
CLI. Run it once per environment and again after upgrading. For a development
checkout use `uv run conductor-apple-build` and `uv run conductor ...`.
Neither the installer nor a workflow compiles or downloads an executable.

The live check probes readiness without generating text or contacting MCP
servers. To try inference, save [apple-classifier.yaml](../../examples/apple-classifier.yaml)
in your current directory and run:

```bash
conductor validate apple-classifier.yaml
conductor run apple-classifier.yaml --input message="Export crashes when I open a file."
```

`conductor doctor --provider apple` checks file presence only. Use `--models`
to see the model, variant and context window. `validate` works on other
platforms too; it cannot prove readiness, discover tool schemas or guarantee
that a rendered prompt fits.

### Repair, upgrade or roll back

If the helper is missing, stale or damaged, rerun `conductor-apple-build` in
the environment that owns `conductor`. For a `uv tool` installation, you can
run `"$(uv tool dir)/conductor-cli/bin/conductor-apple-build"` directly.
If the SDK is too old, update Command Line Tools through Software Update.
A failed build leaves an existing working helper in place. Other providers
don't need a helper or compiler.

To roll back, replace `vX.Y.Z` with the desired release tag:

```bash
curl -sSfL https://aka.ms/conductor/install.sh | sh -s -- --release vX.Y.Z
conductor-apple-build
conductor doctor --provider apple --check
```

The helper lives under `<sys.prefix>/libexec/conductor-apple/<version>/local/`.
The provider never searches `PATH` or the workflow directory. It checks the
local build receipt against the packaged sources and executable, then checks
the protocol and CLI version before sending workflow data. This detects stale
or changed files, not publisher identity. Use a trusted installation and
build on the target Mac rather than copying a binary from another machine.

## Choose the model and data boundary

```yaml
workflow:
  runtime:
    provider: apple
    default_model: system   # optional
    max_tokens: 256         # answer reserve, not the context size
```

The structured provider form accepts **only** `name: apple`. Omit the model
or use `system`. If switching an agent from a cloud default, set both
`provider: apple` and `model: system` on it. Do not set a workflow-wide
reasoning effort or another provider's model controls for Apple agents.

- [Local classifier](../../examples/apple-classifier.yaml): no tools or
  downstream provider. Two booleans determine a queue in a `set` step. Both
  true or both false go to review. A valid response can still be wrong.
- [Mixed workflow](../../examples/apple-mixed.yaml): the Copilot prompt
  interpolates only one of three allowed labels, not the original message.
  This **is** a cloud call. Review any extra instructions, logs and telemetry
  before handling private data.
- [Clock tool](../../examples/apple-mcp.yaml): a separately installed stdio
  server runs a command on the host. `working_dir` is not a sandbox.

Only **inference** is on-device. Server commands, remote MCP endpoints,
authentication discovery, scripts, downstream agents and telemetry can use
the network. Tool arguments and results can carry user data. Run records,
checkpoints, traces and spill files can retain it. For disconnected use,
provision the assets first, omit MCP servers and remote steps, and check your
exporters and surrounding workflow. No per-token API charge is attributed to
`apple` by default; this says nothing about the cost of other calls.

## Tools and replay

If you start a workflow with `--provider apple`, ordinary checkpoints remember
that default even when the YAML names a cloud provider. Omit `--provider` on
resume or specify `apple` again. Start a new run to change the default.
This does not override a provider explicitly selected on an individual agent.

Conductor connects to declared [MCP tools](../mcp-tools.md#apple-provider)
over stdio, Streamable HTTP or SSE. There are no built-in tools, plugins,
resources or MCP prompts. Filter by original tool name on the server and
declare `server__tool` at the top level before narrowing an agent to that
tool. An omitted agent list inherits the workflow list or, without a list,
all server-authorized tools. An explicit agent `tools: []` makes **no**
provider MCP connection. The workflow can still resolve server credentials
before that agent runs. An unavailable selected server, missing grant or
unsupported tool schema fails the execution rather than silently dropping a tool.

Sub-workflows share the root provider's runtime settings and server
connections. Omit `runtime.mcp_servers` in the child or repeat the root
declarations exactly. To narrow access, set the child's top-level `tools`
list or an agent's `tools` list. Use `tools: []` **on the agent** to opt out.

When tools are available, omit `validator` or set **`validator.max_retries: 0`**
alongside the criteria. This grades without rerunning the agent. The grader
has no tools and is not an authorization check. Output repair also disables
tools. Transient inference retries can occur only before dispatch; an error
after dispatch does not prove that the operation failed on the server.

If you stop a step that may have called an Apple agent's tools, guidance
queued before the pause is not permission to repeat the step. Check what the
server did before choosing **Resume** or submitting new guidance.

Treat recovery as **at least once**. Each Apple attempt starts a fresh
session. Replaying an interrupted `parallel` or `for_each` group can repeat
even completed work. To refuse replay from a **failure checkpoint**, set
[`restart: {mode: fail}`](../workflow-syntax.md#restart-policy-restart) on
the executable step, including a named parallel member or the inline
`for_each.agent`, or set `workflow.defaults.restart`. Neither group accepts
`restart:` directly. If any member's effective mode is `fail`, Conductor
refuses to resume the whole group from that failure checkpoint.

This policy does not prevent a live **Resume**, guidance during a pause,
recovery from a periodic checkpoint, a workflow loop or another model tool
call from repeating an action. Use a stable server-side idempotency key per
operation and reconcile uncertain outcomes with the server before retrying.

## Output, context and scheduling

Use plain text or a small `output` object with typed fields. Prefer booleans,
string enums and bounded arrays with typed items. Nested objects need named
properties. Optional fields can be omitted; they are not nullable. Avoid
unions, nullable types, open-ended maps and recursive schemas. Native guidance
does not enforce every constraint (for example string length). Conductor
validates the final object and can request bounded corrections. Tool schemas
must be representable without dropping constraints; original argument schemas
are checked again on the host.

The model's live window must fit instructions, eager skills, prompt, schemas,
tool definitions, history, results, framing, an answer reserve (default 512
tokens) and a 128-token margin. The provider fails on overflow instead of
silently cutting the prompt or compacting it. Limit the tool catalog and
`runtime.tool_output.max_chars`, page large results, or split records into
short `for_each` inputs and combine small labels in a `set` step. A tool
result can exceed the remaining window **after** a side effect, even when
the configured truncation and spill policy was applied.

One Apple execution runs at a time per provider instance. Concurrent callers
queue; other providers can progress independently. `max_session_seconds`
includes queueing, calls and repairs. `max_agent_iterations` bounds tool
rounds (default 50), not individual calls. Set small limits for predictable
work. `$continue` starts a new generation without retaining native sessions.
No dialog, persistent sessions, partial-output streaming, remote execution
realms or retained managed workspaces are supported. Declared skills are
injected eagerly; skill discovery is not supported.

See the [hardware evaluation runbook](apple-evaluation.md) for the synthetic
test set and verification status. Do not assume unattended or locked-screen
operation from a successful interactive run.
