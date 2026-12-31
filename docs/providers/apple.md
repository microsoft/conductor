# Apple Foundation Models (experimental)

`apple` runs short text tasks on the Mac's built-in language model. It uses
`SystemLanguageModel.default` through a local Swift helper. There is no model
server, API key, cloud fallback or choice of model variant. macOS manages the
model assets. Availability, context size and results can change with an OS update.

## Install and check readiness

Use a **native arm64** environment on Apple Silicon with **macOS 27 or later**.
Enable Apple Intelligence in System Settings and let the model assets finish
downloading. On a supported Mac, the [release installer](../../README.md#quick-install-recommended)
installs a matching signed, notarized helper. No Xcode, compiler or extra Python
SDK is required for that installation.

```bash
conductor doctor --provider apple
conductor doctor --provider apple --check
conductor doctor --provider apple --models
conductor validate examples/apple-classifier.yaml
conductor run examples/apple-classifier.yaml --input message="Export crashes when I open a file."
```

The first command checks local installation state. The live check probes
readiness, not a completion or an MCP server. Check the reported model,
variant and window before sizing a workflow. `validate` works on other
platforms too; it cannot prove readiness, discover tool schemas or guarantee
that a rendered prompt fits.

### Repair, upgrade or roll back

If helper installation fails, the installer warns and the base CLI remains
usable. An unsupported platform, wrong version, invalid signature or missing
helper blocks Apple inference, not other providers. Check `conductor --version`
and rerun the installer for the **exact release tag**, even for a same-version
repair. Use the desired earlier tag for rollback. Replace `vX.Y.Z` below,
including any prerelease suffix.

```bash
curl -sSfL https://aka.ms/conductor/install.sh | sh -s -- --release vX.Y.Z
conductor doctor --provider apple --check
```

For a **wheel, standalone uv tool or source install**, download
`conductor-apple-darwin-arm64.zip` and its adjacent
`conductor-apple-darwin-arm64.zip.sha256` from the
[matching release](https://github.com/microsoft/conductor/releases). Run the
following with the Python interpreter **in that Conductor environment** (for
`uv tool`, use `"$(uv tool dir)/conductor-cli/bin/python"`):

```bash
python -I -m conductor.providers._apple.installation conductor-apple-darwin-arm64.zip vX.Y.Z
```

This verifies the checksum, bundle, version, architecture, signing identity
and Gatekeeper assessment before activation. The executable stays inside
`<sys.prefix>/libexec/conductor-apple/<normalized-version>/ConductorApple.app/Contents/MacOS/conductor-apple`.
Do not unpack just the binary, move it onto `PATH` or disable Gatekeeper.
The provider does not search the workflow directory, compile or fetch a helper
on demand. Without a matching verified artifact, the normal provider cannot run.

For native development only, build into an isolated checkout using a macOS 27
SDK: `native/conductor-apple/build.sh VERSION OUTPUT_PATH`. Use the installed
`conductor-cli` package version. A local build is for native tests, not a
replacement for the release bundle.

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
