# Configuration Documentation

This document describes the runtime configuration options available in Conductor workflows.

## Runtime Configuration

The `runtime` section of your workflow defines provider settings and global defaults.

### Basic Structure

```yaml
workflow:
  runtime:
    provider: copilot  # or 'openai', 'claude', 'claude-agent-sdk', 'hermes', 'apple'
                       # also aca, cursor, antigravity
    default_model: gpt-5.2
    temperature: 0.7
    max_tokens: 4096
    default_reasoning_effort: medium  # low | medium | high | xhigh | max (optional)
    default_context_tier: default  # default | long_context (optional, Copilot only)
    default_fusion_tier: high  # standard | high | max (optional, Copilot only)
    # default_auto_tier: efficiency  # Auto routing preference (optional, Copilot only)
    idle_timeout_seconds: 90  # Copilot only (optional)
    max_idle_recovery_attempts: 5  # Copilot only (optional)
    # Provider-specific settings...
```

The `default_reasoning_effort` field sets a workflow-wide default for model
reasoning / extended-thinking effort that every provider-backed agent inherits
unless it declares its own `reasoning.effort` override. See
[Reasoning Effort](#reasoning-effort) for the per-provider translation and
constraints.

The `default_context_tier` field sets a workflow-wide default for the model's
context-window tier that every provider-backed agent inherits unless it
declares its own `context_tier` override. See [Context Tier](#context-tier)
for details. This is a Copilot-only capability.

The `default_fusion_tier` and `default_auto_tier` fields set a workflow-wide
Copilot routing preference for agents whose model is `fusion` or `auto`. See
[Copilot Fusion and Auto Routing](#copilot-fusion-and-auto-routing).

The `idle_timeout_seconds` and `max_idle_recovery_attempts` fields tune the
Copilot provider's idle watchdog: when a session stops emitting SDK events
for `idle_timeout_seconds` (default 90s), Conductor sends a "please continue"
recovery prompt, up to `max_idle_recovery_attempts` times (default 5) before
failing the session. A tool call that is still executing suppresses the
watchdog — most tools emit nothing while running, so a stale idle clock
during a long-running tool call usually means the tool is still running, not
that the session is stuck. Suppression is bounded by `max_session_seconds`
(default 1800s), which is still enforced while a tool is in flight and is the
only limit that can end a genuinely hung tool call. Raise it alongside
`idle_timeout_seconds` if your workflow has tool calls that legitimately run
longer than 30 minutes. Both `idle_timeout_seconds` and
`max_idle_recovery_attempts` are Copilot-only; other providers ignore them.

### OpenTelemetry Tracing

Conductor tracing is opt-in. Install the optional telemetry dependencies and
configure an OTLP collector through standard OpenTelemetry environment
variables:

```bash
uv sync --extra telemetry
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4317
export OTEL_SERVICE_NAME=research-workflow
```

Each enabled run emits provider-independent spans for workflow, group, agent,
step, and tool lifecycles. When native instrumentation is active, Conductor
can join provider spans to that tree. Docker agents require explicit runner
configuration; Docker Copilot uses tool-event fallback rather than native
Copilot export. See [Docker agent tracing](telemetry.md#docker-agent-tracing).

The exporter uses gRPC by default. Set `OTEL_EXPORTER_OTLP_PROTOCOL` to
`http/protobuf` or `http/json` when your collector expects OTLP/HTTP. Local
Copilot CLI tracing requires an HTTP-based protocol. The service name is
`OTEL_SERVICE_NAME` when set, otherwise `conductor`. `OTEL_SDK_DISABLED=true`
disables tracing for the process.

Conductor's own spans record execution metadata, not prompts or model
responses. Native spans for `copilot`, `claude`, and `openai` also exclude message content by default.
Prompt and response capture is disabled by default, but exception messages can contain input or
response values — treat traces as potentially sensitive even with content capture disabled.
Set `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` to `true`,
`SPAN_ONLY`, or `SPAN_AND_EVENT` only after confirming that the collector and
its retention policy are approved for prompt and response data. Docker runner
`docker.env` doesn't support this setting. For details on provider behavior,
see the [Copilot Provider telemetry documentation](telemetry.md#copilot-provider).

Tracing is best effort: a missing telemetry extra, exporter initialization
failure, or exporter shutdown failure logs a warning and never prevents the
workflow from running.

## Provider Selection

### Copilot Provider

Uses GitHub Copilot SDK for agent execution.

```yaml
workflow:
  runtime:
    provider: copilot
    default_model: gpt-5.2
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        tools: ["*"]
    idle_timeout_seconds: 90
    max_idle_recovery_attempts: 5
```

**Features**:
- Tool support (MCP servers)
- Streaming responses
- GitHub authentication

**Models**: `gpt-5.2`, `gpt-5.2-mini`, `o1-preview`

### Claude Provider

Uses Anthropic Claude SDK for agent execution.

```yaml
workflow:
  runtime:
    provider: claude
    default_model: claude-sonnet-4.5
    temperature: 0.7
    max_tokens: 4096
```

**Features**:
- 200K context window (all models)
- Pay-per-token pricing

**Models**: `claude-sonnet-4.5`, `claude-haiku-4.5`, `claude-opus-4.5`

**See**: [Claude Provider Documentation](providers/claude-provider.md)

### Apple Foundation Models (Experimental)

```yaml
workflow:
  runtime:
    provider: apple
    default_model: system
    max_tokens: 256
```

Requires native Apple Silicon, macOS 27+, Apple Intelligence and the
[matching verified helper](providers/apple.md#install-and-check-readiness).
Omit `default_model` or use `system`. On an Apple agent overriding a cloud
default, set `model: system` explicitly. Leave `default_reasoning_effort`
unset and apply reasoning only to other agents. Inference is local, but
[MCP servers](mcp-tools.md#apple-provider) and downstream providers can use
the network. See [examples and context limits](providers/apple.md).

### Hermes Provider (Experimental)

> **Experimental** — see [Experimental Providers](providers/experimental.md) for stability policy.

Uses the NousResearch hermes-agent library for agent execution. Supports any OpenRouter-style model identifier.

```yaml
workflow:
  runtime:
    provider: hermes
    default_model: anthropic/claude-sonnet-4
    max_agent_iterations: 25
    max_tokens: 4096
    temperature: 0.7
```

**Features**:
- Access to Anthropic, OpenAI, and OpenRouter models via one provider
- Built-in hermes tool ecosystem (no MCP config required)
- Custom endpoint routing via structured `provider:` config

**Models**: `anthropic/claude-sonnet-4`, `openai/gpt-4o`, any OpenRouter `provider/model` string

**See**: [Hermes Provider Documentation](providers/hermes.md)

### Custom Provider Routing (Ollama / vLLM / Azure OpenAI)

`runtime.provider` accepts either the bare string shorthand
(`provider: copilot`) **or** a structured object that configures a custom
model endpoint for every Copilot session. With the Copilot SDK 2.x, the
endpoint becomes one named BYOK connection (`inference.providers`, named
`conductor`) with Copilot API models disabled, and each session registers its
model on that connection (`inference.models`) and selects it as
`conductor/<model>`. The model name reaches the endpoint unchanged. This lets
workflows route the Copilot SDK at:

- Local OpenAI-compatible servers — Ollama, vLLM, LM Studio, llamafile
- Azure OpenAI deployments
- Anthropic-compatible proxies
- Any other OpenAI-compatible REST endpoint

```yaml
workflow:
  runtime:
    provider:
      name: copilot
      type: openai                          # openai | azure | anthropic
      wire_api: completions                 # completions | responses
      base_url: http://localhost:11434/v1
      api_key: ${OPENAI_API_KEY:-ollama}
    default_model: llama3.1                 # required for non-Copilot endpoints
```

Azure OpenAI variant:

```yaml
workflow:
  runtime:
    provider:
      name: copilot
      type: azure
      base_url: https://<your-resource>.openai.azure.com
      api_key: ${AZURE_OPENAI_API_KEY}
      azure:
        api_version: "2024-10-21"
    default_model: gpt-4o
```

#### Activation rule (opt-in)

Custom routing activates **only** when at least one non-`name` field is
set in YAML. Ambient `OPENAI_*` environment variables alone will NOT
divert default Copilot traffic — that would be too easy a way to break
a workflow based on unrelated shell state. A bare `provider: copilot`
always means default GitHub Copilot routing.

#### Environment-variable fallbacks

Once a structured object opts in, missing fields fall back to env vars
in this precedence:

| Field | Env-var chain |
|---|---|
| `base_url` | `COPILOT_PROVIDER_BASE_URL` → `OPENAI_BASE_URL` |
| `api_key` | `COPILOT_PROVIDER_API_KEY` *(only)* |
| `bearer_token` | `COPILOT_PROVIDER_BEARER_TOKEN` *(only)* |
| `type` | defaults to `"openai"` when `base_url` is set |

Ambient `OPENAI_API_KEY` is intentionally **not** consulted as an
implicit fallback — that would silently send an OpenAI dev credential
to whatever `base_url` points at, which is a real credential-leak risk.
Users who want OpenAI-environment-style behavior must opt in
explicitly via `api_key: ${OPENAI_API_KEY}` interpolation in YAML.

For `name: claude`, missing fields fall back to Anthropic environment variables:

| Field | Env-var fallback |
|---|---|
| `base_url` | `ANTHROPIC_BASE_URL` |
| `api_key` | `ANTHROPIC_API_KEY` |
| `auth_token` | `ANTHROPIC_AUTH_TOKEN` |

Unlike the Copilot chains above, the two credential rows are not independent.
The Anthropic SDK resolves them as a unit: set either one in YAML and it reads
neither env var. Only `base_url` falls back on its own.

#### Field compatibility by provider

`apple` rejects **every field in this table**. It accepts the shorthand
`provider: apple` or `provider: {name: apple}` only. MCP server headers and
environment variables belong under `runtime.mcp_servers`, not `provider`.

| Field | `copilot` | `claude` | `claude-agent-sdk` | `cursor` | `antigravity` |
|---|---|---|---|---|---|
| `base_url` | Supported | Supported | Rejected | Supported (requires explicit `api_key`) | Rejected |
| `api_key` | Supported | Supported | Rejected | Supported | Rejected |
| `auth_token` | Rejected | Supported | Rejected | Rejected | Rejected |
| `bearer_token` | Supported | Rejected | Rejected | Rejected | Rejected |
| `type` | Supported | Rejected | Rejected | Rejected | Rejected |
| `wire_api` | Supported | Rejected | Rejected | Rejected | Rejected |
| `headers` | Supported | Rejected | Rejected | Rejected | Rejected |
| `azure` | Supported | Rejected | Rejected | Rejected | Rejected |
| `runtime_url` | Supported | Rejected | Rejected | Rejected | Rejected |
| `runtime_token` | Supported | Rejected | Rejected | Rejected | Rejected |
| `model_limits` | Supported | Rejected | Rejected | Rejected | Rejected |
| `setting_sources` | Rejected | Rejected | Supported | Rejected | Rejected |
| `auth_mode` | Rejected | Rejected | Supported | Rejected | Rejected |
| `native_tools` | Rejected | Rejected | Supported | Rejected | Rejected |
| `cli_path` | Rejected | Rejected | Rejected | Supported | Supported |
| `cursor_mode` | Rejected | Rejected | Rejected | `agent` / `plan` / `ask` | Rejected |
| `cursor_force` | Rejected | Rejected | Rejected | Default `false`; auto-approves tool commands | Rejected |
| `cursor_sandbox` | Rejected | Rejected | Rejected | `enabled` / `disabled` | Rejected |
| `cursor_trust` | Rejected | Rejected | Rejected | Default `false`; trusts workspace; permits edits without `cursor_force`, not shell commands | Rejected |
| `cursor_approve_mcps` | Rejected | Rejected | Rejected | Default `false`; auto-approves ambient MCP servers | Rejected |
| `agy_mode` | Rejected | Rejected | Rejected | Rejected | Unset: CLI Default mode (not read-only); explicit `auto` / `accept-edits` / `plan` wins |
| `agy_sandbox` | Rejected | Rejected | Rejected | Rejected | Default `false`; terminal restrictions; does not stop edits/commands in Auto |
| `agy_skip_permissions` | Rejected | Rejected | Rejected | Rejected | Default `false`; `true` selects Auto when mode is unset and auto-approves tool requests; explicit `plan` wins |
| `agy_disable_slash_commands` | Rejected | Rejected | Rejected | Rejected | Default `true` |

Cursor and Antigravity permission flags are opt-in; headless approval requests
cannot be answered. Antigravity unset mode uses per-session `agentMode: ""`
(Default), overriding a saved Agent Mode but honoring saved permission grants.
In 1.6.7, an unset saved Agent Mode means Auto; Auto, `--sandbox` and
`toolPermission: request-review` allowed edits and commands without asking.
For read-only Antigravity use `agy_mode: plan` (read-only tools remain);
authored `tools: []` is refused. Without `max_session_seconds` there is no
time limit; unattended runs should set it. `working_dir` is not a sandbox.
See [Cursor](providers/cursor.md) and [Antigravity](providers/antigravity.md).

`native_tools` (`"none"` default / `"claude_code"`) selects which built-in
Claude Code tools a `claude-agent-sdk` agent receives when it omits `tools:`.
Under `none` it gets none — no filesystem, shell, web or editing; under
`claude_code` it gets the full preset with permissions approved automatically,
and `working_dir` is not a sandbox. Like the two fields above it is rejected on
every other provider name. See
[Native Tools](workflow-syntax.md#native-tools-native_tools).

`setting_sources` (`user` / `project` / `local`) selects which Claude Code
settings tiers a session may load; it is empty by default and only the
`claude-agent-sdk` provider reads it, so it is rejected on every other provider
name rather than accepted and dropped. An enabled tier brings that tier's
hooks — see
[claude-agent-sdk: skills and ambient settings](providers/comparison.md#important-skills-and-ambient-settings).

`auth_mode` (`"auto"` default / `"subscription"` / `"api_key"`) selects which
credential the `claude` CLI child process uses; it is rejected on every other
provider name, the same way `setting_sources` is. `auto` leaves the inherited
environment unchanged. `subscription` blanks `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN` in the child environment;
`api_key` requires a non-blank `ANTHROPIC_API_KEY` and blanks the other two.
**Both explicit modes refuse an inherited non-blank `CLAUDE_CODE_USE_BEDROCK` /
`_VERTEX` / `_FOUNDRY` cloud-backend selector**, naming the variable (never its
value); use `auto` to keep an inherited backend selection. Conductor's own
process environment is never modified. **Both explicit
modes refuse a non-empty `setting_sources`**: a settings file's `env` block is
applied by the CLI after Conductor configures the child environment, and the
SDK has no override known to outrank it. Remove `setting_sources` or use
`auto`. Every mode requires the `claude` CLI to be installed, `auto` with an
API key included.

`auth_mode` selects a credential, not an endpoint. It does not enable custom
routing and does not change the compatibility table above:

- Conductor's YAML routing fields (`base_url`, `api_key`, `auth_token`, and the
  rest) remain rejected for `claude-agent-sdk`, whatever `auth_mode` is set.
- `auth_mode` remains rejected on `copilot` and `claude`, the providers that
  support those routing fields.

This is separate from the endpoint configuration the `claude` CLI reads from
its own environment: an inherited `ANTHROPIC_BASE_URL` reaches the CLI child
process in every mode, because no `auth_mode` sets or clears it. That is the
CLI's own behaviour, not a Conductor routing field. See
[Authentication Mode](workflow-syntax.md#authentication-mode-auth_mode) for the
full contract, including the readiness check and what `conductor doctor`
reports.

#### Secrets

`api_key` and `bearer_token` are stored as Pydantic `SecretStr` — they
redact in `model_dump`, dashboard payloads, event logs, and
checkpoints. Prefer `${VAR}` env interpolation for the values in YAML
so the literal secret never lands in `workflow_started` events:

```yaml
api_key: ${OPENAI_API_KEY}           # good — interpolated at load time
api_key: sk-aaaaaaaaaaaaaaaa         # avoid — literal in yaml_source
```

If both `api_key` and `bearer_token` resolve (from any combination of
YAML and env), both are forwarded; the Copilot SDK silently prefers
`bearer_token`, and conductor logs a warning so the precedence is
visible.

#### Validator rules

`ProviderSettings` is frozen after construction. The schema rejects
the following misconfigurations at config load time so they cannot
silently produce a no-op SDK call:

- Structured provider config for other provider names is not yet implemented.
- Unsupported structured provider fields for the selected provider name.
  For `name: claude`, only `base_url`, `api_key`, and `auth_token` are supported
  (fields `type`, `wire_api`, `headers`, `azure`, `bearer_token`, `runtime_url`, and `runtime_token` remain Copilot-only and are rejected for `claude`).
- `type: azure` without an `azure: { api_version: ... }` block
  (and the reverse: `azure` block without `type: azure`).
- Anchorless routing fields: `wire_api`, `type`, `headers`,
  `azure` or `model_limits` cannot stand alone — at least one of `base_url`,
  `api_key`, `bearer_token` must also be set in YAML.
- Empty `headers: {}`, empty `api_key: ""`, empty `bearer_token: ""`,
  empty `azure: { api_version: null }`, empty `model_limits: {}`.
- `model_limits` entries that are incomplete, not strict positive integers,
  carry unknown fields, use a blank model ID, or whose prompt plus output
  budget exceeds the context window (see
  [BYOK model budgets](#byok-model-budgets-model_limits)).

When custom routing activates but every resolved field ends up empty
(for example, the workflow expects `COPILOT_PROVIDER_*` env vars and
none are set), the resolver raises `ProviderError` with a clear
message rather than silently routing back to default Copilot.

#### CLI override

`--provider <name>` (and `-p`) replaces the entire `ProviderSettings`
with the bare-string default for that name. When YAML had structured
fields, conductor logs a notice telling the user the custom routing
was dropped:

```
Provider override: claude
Provider override discards structured runtime.provider settings (base_url/type/etc.) from YAML; using SDK defaults.
```

#### Custom routing and dialog mode

The resolved provider config is attached to **every** Copilot
`create_session` call this provider makes — including the dialog-mode
turns used by `agent.dialog` evaluators. All sessions hit the same
endpoint, so you can mix custom-routed agents with dialog mode without
worrying about per-call drift.

#### BYOK model budgets (`model_limits`)

A BYOK model that is not in the Copilot catalog gets the runtime's default
budgets: a 128,000-token prompt limit, with history compaction as the session
approaches it. A model with a larger context window needs its budgets declared
so the runtime neither compacts early nor overflows a smaller window.
`model_limits` declares them per model, keyed by the exact model ID the
session selects:

```yaml
workflow:
  runtime:
    default_model: my-org/large-model
    provider:
      name: copilot
      base_url: http://localhost:8000/v1
      api_key: ${LOCAL_LLM_KEY}
      model_limits:
        my-org/large-model:
          max_context_window_tokens: 1048576
          max_prompt_tokens: 917504
          max_output_tokens: 131072
        small-grader:
          max_context_window_tokens: 64000
          max_prompt_tokens: 48000
          max_output_tokens: 16000

agents:
  - name: writer
    prompt: "..."
    validator:
      criteria: "..."
      model: small-grader
```

Rules:

- **Copilot only, with custom routing.** `model_limits` needs `base_url`,
  `api_key` or `bearer_token` set in YAML. It is rejected for every other
  provider, both at load time and when a provider is created.
- **Complete profiles.** Each entry sets all three of
  `max_context_window_tokens`, `max_prompt_tokens` and `max_output_tokens`, as
  strict positive integers (no booleans, floats or numeric strings), and
  `max_prompt_tokens + max_output_tokens` must not exceed
  `max_context_window_tokens`. The runtime would otherwise silently cap the
  prompt budget at the context window minus the output budget.
- **Exact model IDs.** Keys match the session model exactly, including
  slashes and case. Budget selection and maximum-token metadata hooks use no
  alias, `-latest` or catalog matching. Reasoning and pricing can still consult
  the catalog.
- **Exhaustive when set.** Every model a Copilot session selects must have an
  entry: agent models, the `runtime.default_model` they inherit (or, without
  one, the provider's built-in fallback `gpt-4o`), validator
  `model:` overrides (graders), dialog turns, `for_each` inline agents, and
  agents in sub-workflows. Sub-workflows share the root workflow's provider,
  so they use the root's `model_limits` and `default_model`; a sub-workflow's
  own `model_limits` is ignored (validation and child construction warn).
  A missing entry is a configuration error, raised before a session for that
  model starts and before a validator or dialog evaluation could fail open: it never
  becomes a passed validation or a skipped dialog. `conductor validate`
  reports literal selections; templated models are checked once rendered.
  Extra entries are allowed.
- **Omission keeps today's behavior.** Without `model_limits`, sessions
  register no budgets and the runtime defaults apply.
- **Every session sends them.** The runtime does not persist budgets across
  `resume_session`, so Conductor sends the selected profile on every create,
  checkpoint resume, dialog turn and interrupted-session continuation.
- **Local and external runtimes only.** Docker and ACA agent profiles refuse
  `model_limits` (statically when placement is known, and before credentials
  are resolved at run time), because the remote runner does not receive model
  budgets. Local sessions and an external runtime (`runtime_url`) support it.
- Where available, the context bar and compaction metadata use the configured
  `max_prompt_tokens` and `max_output_tokens` for a listed model; an unlisted
  model reports no limit rather than a catalog value for an unrelated model
  of the same name. Managed-local realms do not currently expose context-window
  metadata to the context bar.

`model_limits` is not `runtime.max_tokens`. `runtime.max_tokens` is a
workflow-wide output setting for providers that enforce it; `model_limits`
describes each BYOK model's budgets to the Copilot runtime, which uses the
prompt budget for compaction and the output budget on the wire.

**Output budget caveat.** The output budget is sent to the endpoint. Copilot
CLI 1.0.114 sends `max_output_tokens` as `max_tokens` on Chat Completions
(`wire_api: completions`) and as `max_output_tokens` on the Responses API
(`wire_api: responses`). Some reasoning models (for example OpenAI GPT-5 and
the o-series) reject `max_tokens` on Chat Completions with a 400 error and
require `max_completion_tokens`; consider `wire_api: responses` where the
endpoint supports it. Other CLI
versions may differ, and forwarding a value does not prove the endpoint
enforces it as a hard generation cap.

#### Example workflow

[`examples/copilot-local-llm.yaml`](../examples/copilot-local-llm.yaml)
demonstrates the full pattern with both Ollama (active) and Azure
OpenAI (commented variant).

### Connecting to an Existing Copilot Runtime

By default the Copilot provider spawns its own nested `copilot` runtime
process (one per provider instance) to run agents. Instead, you can point
Conductor at an **already-running** Copilot runtime that was started in
server mode by some other process. Conductor then connects to that runtime
and reuses the authenticated runtime process for every agent. Each agent
still gets its own SDK session, and no nested `copilot` process is spawned.

This is the recommended way to run Conductor inside an external
orchestrator that already owns an authenticated Copilot process. For
example, an orchestrator can launch one authenticated
`copilot --headless` process and hand Conductor a connection handle, so all of
Conductor's agents/models are just new sessions on that shared server.
Authentication is handled once, at the server — Conductor never needs the
runtime's GitHub credentials. The optional runtime connection token only
authenticates access to the server socket.

#### YAML

```yaml
workflow:
  runtime:
    provider:
      name: copilot
      runtime_url: localhost:3000          # "port", "host:port", or "http://host:port"
      runtime_token: ${COPILOT_RUNTIME_TOKEN}   # optional shared secret
    default_model: gpt-4o
```

- `runtime_url` — where the running runtime is listening. Accepts `"port"`,
  `"host:port"`, `"[ipv6]:port"`, or `"http://host:port"`. The scheme is
  parsing syntax only: the SDK opens a raw TCP connection and does not provide
  TLS, so `https://` is rejected.
- `runtime_token` — the shared secret the runtime was started with, if
  any. Stored as a `SecretStr` (redacted in events/checkpoints/dashboard);
  prefer `${VAR}` interpolation. Requires `runtime_url`.
- The runtime must speak Copilot SDK protocol 4, which Copilot CLI 1.0.113 and
  later do. An older runtime fails at connect with a non-retryable
  "incompatible" error rather than running any agent.

#### Environment variables (zero-YAML)

The connection also activates from environment variables alone, so an
orchestrator can enable it without editing the workflow YAML:

| Field | Env var |
|---|---|
| `runtime_url` | `COPILOT_PROVIDER_RUNTIME_URL` |
| `runtime_token` | `COPILOT_PROVIDER_RUNTIME_TOKEN` |

The YAML value takes precedence; the environment variable is used as a
fallback when the YAML field is unset. These variables are namespaced under `COPILOT_PROVIDER_*` on
purpose: unlike ambient `OPENAI_*` variables, they can safely activate the
connection because they are specific to this feature.

```bash
# Orchestrator side, conceptually:
export COPILOT_CONNECTION_TOKEN=<connection-token>
copilot --headless --port 3000 &          # one authenticated runtime
export COPILOT_PROVIDER_RUNTIME_URL=localhost:3000
export COPILOT_PROVIDER_RUNTIME_TOKEN="$COPILOT_CONNECTION_TOKEN"
conductor run review.yaml                 # connects; spawns no nested runtime
```

#### Rules and notes

- `runtime_url` may be combined with custom model-provider routing. The runtime
  URL selects the CLI transport; `base_url` / `api_key` / related fields are
  forwarded on each SDK session to select the model endpoint.
- `runtime_token` requires `runtime_url` (a token with nowhere to connect
  is a misconfiguration) and, like the other secrets, may not be empty.
- The connection token authenticates the socket but does not encrypt it. Keep
  the default loopback binding where possible. Remote runtimes require
  `copilot --headless --host ...` plus a trusted private network, firewall, or
  TLS tunnel.
- The external runtime executes against its own host environment. If it runs in
  another container or machine, make the Conductor workspace available at the
  same working-directory path.
- Closing the provider does **not** terminate the external runtime — the
  SDK only shuts down runtimes it spawned itself, so the orchestrator-owned
  server keeps running. The orchestrator is also responsible for runtime
  health checks and restarts: a **lost connection** to an external runtime
  (a `BrokenPipeError` or `ConnectionResetError` at the SDK boundary) fails
  the affected agent immediately (`is_retryable=false`) and is never
  retried or respawned by Conductor. This differs from the default spawned
  runtime, which Conductor restarts automatically after a detected crash
  (a dead child process, or a `BrokenPipeError`/`ConnectionResetError` at
  the SDK boundary) and retries against, up to a fixed cap of 2 consecutive
  restarts without an intervening successful call (not configurable via
  YAML or an environment variable). Note this covers a *lost* connection
  only; a *failed initial connect* to an external runtime (e.g. it is not
  reachable at all) is not classified by this mechanism and surfaces as a
  generic SDK error instead.
- Runtime-spawn-only options (custom CLI path, injected env, etc.) do not
  apply when connecting to an existing runtime.
- A workflow that routes to `$continue` cannot use an external runtime
  (YAML or environment variables): Conductor cannot reset sessions it does not
  own between generations, so the run is refused before any step executes. See
  [Continue-as-New](workflow-syntax.md#continue-as-new).

#### Example workflow

[`examples/copilot-existing-runtime.yaml`](../examples/copilot-existing-runtime.yaml)
demonstrates connecting to an already-running Copilot runtime.

## Common Configuration Options

These options work with both providers:

### Model Selection

Set the default model for all agents:

```yaml
workflow:
  runtime:
    default_model: gpt-5.2  # or claude-sonnet-4.5
```

Override per agent:

```yaml
agents:
  - name: fast_agent
    model: claude-haiku-4.5  # Override default
    prompt: "Quick task..."
```

### Temperature

Controls randomness (0.0 = deterministic, 1.0 = creative):

```yaml
workflow:
  runtime:
    temperature: 0.7  # Balanced
```

**Ranges**:
- **Copilot (OpenAI)**: 0.0 - 2.0
- **Claude**: 0.0 - 1.0 (enforced by SDK)
- **Apple**: 0.0 - 1.0. Even a low temperature does not guarantee a correct classification.

**Guidelines**:
- `0.0 - 0.3`: Factual, deterministic (data extraction, classification)
- `0.4 - 0.7`: Balanced (general Q&A, analysis)
- `0.8 - 1.0`: Creative (brainstorming, content generation)

## Claude-Specific Configuration

### Max Tokens

Maximum OUTPUT tokens per response:

```yaml
workflow:
  runtime:
    max_tokens: 4096  # Optional: defaults to 16384 when unset
```

**Limits**:
- Haiku: 4096 max
- Sonnet/Opus: Conductor defaults `max_tokens` to 16384 when unset and does not clamp the configured value to the model's advertised cap — a value above the model limit is rejected by the API. The provider-advertised `ModelInfo.max_tokens` is used only to size the compaction output reserve.

**Note**: This is output tokens, not context window (200K separate limit)

## Reasoning Effort

Conductor exposes a single, unified `reasoning.effort` knob that controls how
much "thinking" budget the underlying model uses, and translates it to each
provider's native API. Allowed values: `low`, `medium`, `high`, `xhigh`, `max`.

Set a workflow-wide default and/or override per agent:

```yaml
workflow:
  runtime:
    provider: copilot
    default_model: gpt-5.2
    default_reasoning_effort: medium    # workflow-wide default

agents:
  - name: explainer
    # No reasoning block — inherits `medium` from the runtime default.
    prompt: "Explain {{ workflow.input.topic }}"

  - name: architect
    reasoning:
      effort: high                      # per-agent override wins
    prompt: "Design a system for {{ workflow.input.topic }}"
```

Per-agent overrides always win over the workflow-wide default. The
`reasoning.effort` field is **only** valid on standard `agent`-type agents; it
is rejected on `script`, `human_gate`, `workflow`, `wait`, and `terminate`
agents (none of which call a model).

### Per-provider translation

- **Copilot** — Forwards the chosen effort as `reasoning_effort` to
  `CopilotClient.create_session`. The value is validated against the model's
  advertised `supported_reasoning_efforts` capability metadata; a
  `ValidationError` is raised at startup if the model does not support the
  requested effort. Validation is skipped in mock mode or when capability
  metadata is unavailable.
- **Claude** — Enables Anthropic's extended thinking via
  `messages.create(thinking={"type": "enabled", "budget_tokens": N})` with the
  following effort → budget mapping:

  | Effort   | Budget tokens |
  |----------|---------------|
  | `low`    | 2 048         |
  | `medium` | 8 192         |
  | `high`   | 16 384        |
  | `xhigh`  | 32 768        |
  | `max`    | 59 904        |

  The `max` budget is pinned to `64000 - 4096`, which is the largest budget that still leaves the default answer headroom under the 64000-token cap (at `max`, `max_tokens` lands exactly on the cap).

  Extended thinking is only valid on thinking-capable models, including `claude-3-7-*`, `claude-opus-4*`, `claude-sonnet-4*`, and `claude-haiku-4*` formats. A `ValidationError` is raised otherwise. The provider also auto-coerces `temperature` to `1.0` (required by the Anthropic API for extended thinking, logged at INFO) and bumps `max_tokens` to at least `budget + 4096`, capped at `64000` (logged at INFO when clamped). For `low` and `medium` efforts, because the budget plus headroom is below 16384, the default `max_tokens` of 16384 is sent.

  `claude-opus-4-7`, `claude-opus-4-8` and the Claude 5 models (`claude-opus-5*`, `claude-sonnet-5*`, `claude-haiku-5*`, `claude-fable-5*`, `claude-mythos-5*`) reject `budget_tokens`. For them the effort is sent verbatim as `output_config.effort`; Opus 4.7 and 4.8 also get `thinking={"type": "adaptive"}`, while Claude 5 models use adaptive thinking by default. The budget in the table is not sent to these models and only sizes `max_tokens` as described above. No `temperature` is sent with reasoning on these models.

- **Claude Agent SDK** — Forwards the chosen effort verbatim as
  `ClaudeAgentOptions.effort`, which the SDK passes to the `claude` CLI as
  `--effort <level>`. The SDK's own `EffortLevel` is the same five literals as
  Conductor's, so there is no mapping table. The CLI never rejects a level a
  model cannot use: it drops effort on models without it and runs an
  unsupported `xhigh` or `max` at `high`. The provider therefore refuses those
  combinations for explicit model ids before the session starts:

  | Model | Unsupported levels |
  |---|---|
  | Claude 3.x, `claude-opus-4-0`, `claude-opus-4-1`, `claude-sonnet-4-0`, `claude-sonnet-4-5`, `claude-haiku-4-5` | all |
  | `claude-opus-4-5` | `xhigh`, `max` |
  | `claude-opus-4-6`, `claude-sonnet-4-6` (the provider default) | `xhigh` |

  Model aliases such as `sonnet` or `opus` are resolved by the CLI and are not
  checked. When effort is set, the provider also pins
  `CLAUDE_CODE_EFFORT_LEVEL` to the same level in the child environment and in
  `--settings`, because the CLI ranks that variable above `--effort`; only a
  managed (policy) settings file can still override it. When neither
  `reasoning.effort` nor `runtime.default_reasoning_effort` is set, nothing is
  sent or pinned and the CLI's own default (including an inherited
  `CLAUDE_CODE_EFFORT_LEVEL`) applies.

Reasoning / thinking content emitted by the model is surfaced via
`agent_reasoning` events and rendered in the dashboard, JSONL logs, and
`-vv` console output for all three providers.

## Context Tier

Some models expose a larger context window (e.g. a 1M-token tier) selected via
a separate session parameter rather than the model name. Conductor surfaces
this as a unified `context_tier` knob. Allowed values: `default`,
`long_context`.

Use `long_context` for heavy-reasoning agents that ingest large evidence
(multi-MB logs, many candidate source files) and would otherwise truncate at
the default (~200K) tier.

`context_tier` composes independently with `reasoning.effort` — they map to two
separate `create_session` kwargs, so an agent may set both.

Set a workflow-wide default and/or override per agent:

```yaml
workflow:
  runtime:
    provider: copilot
    default_context_tier: default       # workflow-wide default

agents:
  - name: triage
    # No context_tier — inherits `default` from the runtime default.
    prompt: "Triage {{ workflow.input.topic }}"

  - name: analyze
    context_tier: long_context          # per-agent override wins
    reasoning:
      effort: high                      # composes with context_tier
    prompt: "Deeply analyze {{ workflow.input.topic }}"
```

Per-agent overrides always win over the workflow-wide default. The
`context_tier` field is **only** valid on standard `agent`-type agents; it is
rejected on `script`, `human_gate`, and `workflow` agents (none of which call a
model).

### Per-provider translation

- **Copilot** — Forwards the chosen tier as `context_tier` to
  `CopilotClient.create_session`. No static capability validation is performed;
  the SDK accepts or rejects the value at session creation.
- **Other providers** — The value is ignored; there is no equivalent knob.

## Copilot Fusion and Auto Routing

Instead of naming one model, a Copilot agent can let the Copilot runtime route
its calls:

- **Copilot Fusion** (`model: fusion`) runs a turn across several models and
  combines their work. `fusion_tier` picks its tier: `standard`, `high` or
  `max`. Fusion is **experimental**.
- **Auto** (`model: auto`) lets the runtime pick a model per call. `auto_tier`
  picks a routing preference such as `efficiency` or `intelligence`. Auto tier
  identifiers are extensible: Conductor only rejects a blank value, and the
  runtime validates whether a tier is available to you.

Model names are case-insensitive. Routing tiers are independent of
`reasoning.effort`, which tunes how hard a model thinks rather than which
models the runtime uses, so an agent may set both.

```yaml
workflow:
  runtime:
    provider: copilot
    default_model: fusion
    default_fusion_tier: high        # applies to agents whose model is `fusion`

agents:
  - name: draft
    # Inherits model `fusion` and `default_fusion_tier: high`.
    prompt: "Draft {{ workflow.input.topic }}"

  - name: review
    model: auto
    auto_tier: efficiency            # replaces the workflow default for this agent
    prompt: "Review the draft"

  - name: deep
    model: fusion
    fusion_tier: "{{ workflow.input.tier }}"   # templates render at run time
    prompt: "Go deep"
```

### Precedence

- `fusion_tier` and `auto_tier` are mutually exclusive, as are
  `runtime.default_fusion_tier` and `runtime.default_auto_tier`.
- An agent that sets either field replaces the workflow default as a unit:
  `fusion_tier` on an agent cancels `runtime.default_auto_tier` for it, and
  vice versa.
- A workflow default applies only to a compatible routed model on Copilot:
  `default_fusion_tier` to agents whose model is `fusion`, and
  `default_auto_tier` to agents whose model is `auto`. Other agents, and agents
  on other providers, are unaffected. `conductor validate` warns when no agent
  can receive a default.
- An explicit agent preference must suit the agent's effective model (its own
  `model:` or `runtime.default_model`): `fusion_tier` needs `fusion` (or
  `auto`), and `auto_tier` needs `auto`. An incompatible combination is a
  `conductor validate` error and is refused again by `conductor run` and
  `conductor resume` after templates render.
- Dialog turns and output-validator graders are auxiliary sessions: they take
  only the workflow defaults, under the same model rule, never an agent's own
  tier.

### Omission, resume and reproducibility

When an agent sets neither field and no matching workflow default applies,
Conductor sends no tier. A new session then uses the runtime's default routing,
which may depend on your user or administrator settings, and a resumed session
keeps the tier the runtime persisted with it. An explicit tier fixes the
requested routing preference, not the runtime's model choices or results.
It is resent on resume and on interrupted-session continuation, so it
overrides the persisted value with the same preference.

The deprecated HydraFusion identifiers (`model: hydrafusion`,
`model: hydrafusion-max`, and the `auto_tier` values `balance`, `hydrafusion`
and `hydrafusion-max`) still work: Conductor forwards them unchanged. Prefer
`model: fusion` with `fusion_tier`.

### Requirements and restrictions

- The Copilot provider (directly, or in a Docker or ACA execution profile) with
  Copilot's own routing. BYOK custom routing (`runtime.provider.base_url` /
  `type`) cannot route Fusion or Auto, so a configured tier with BYOK is an
  error. `runtime_url` only connects to an existing Copilot runtime and is
  allowed.
- Fusion availability depends on your account, its policies and the Copilot
  runtime version. Conductor forwards the tier; the runtime decides. A refused
  tier fails the agent with the runtime's error and is never silently replaced
  by another tier or dropped. When the runtime reports a degraded Fusion turn
  or a routing fallback, Conductor logs a warning.
- Docker and ACA runner images must advertise the `copilot_model_routing`
  feature. An older image is refused before dispatch with a rebuild
  instruction; agents without a tier still run on it.

### Cost reporting

A Fusion turn combines several models, so its aggregate tokens have no single
model's price. Conductor records them under the selector you configured (for
example `fusion`) with an unknown cost, rather than pricing them at the last
constituent model's rate. Add a `cost.pricing` entry for that name if you want
an estimate. Plain Auto reports the concrete model when every call in the turn
used the same model, and the selector name when calls used different models.
Because these costs are unknown, a `budget_usd` limit does not count them.

## Decision Steps

[`type: decision` steps](workflow-syntax.md#decision-steps) ask a Copilot
decision model typed questions through the Copilot runtime's sessionless
decisions API. They always run on the workflow's **root** provider:

- The effective root provider must be `copilot`. That includes a
  `conductor run --provider` override, and sub-workflows always use the root
  workflow's provider, whatever their own `runtime.provider` says. A workflow
  whose root is another provider is ineligible. `conductor validate` checks
  recursively through referenced sub-workflows against the root runtime.
  At run time, each engine checks its own decision steps before that engine
  dispatches steps in `run`/`resume`, and again per decision invocation; this
  is not a recursive preflight of every child before the root starts. Child
  eligibility errors may therefore occur after parent steps incur costs or
  side effects.
- Agents keep their own `provider:` overrides. A common pattern routes an
  `ok: false` decision to a fallback agent on another provider:

  ```yaml
  workflow:
    runtime:
      provider: copilot          # decisions run here
  agents:
    - name: triage
      type: decision
      # ...
      routes:
        - to: fallback
          when: "{{ not output.ok }}"
        - to: $end
    - name: fallback
      provider: claude           # any provider works for agents
      model: claude-sonnet-4.5
      prompt: "Classify: {{ workflow.input.ticket }}"
  ```

- **Custom BYOK routing is refused.** Decision requests are sessionless and
  cannot use the per-session endpoint configured by `runtime.provider`
  `base_url`, `api_key`, `bearer_token`, `model_limits` and the other custom
  routing fields, so the context would otherwise reach Copilot's own backend.
  The check happens before any context is sent. Connecting to an existing
  runtime with `runtime_url` is supported.
- The decision model is chosen by `model:` on the step, or by the runtime's
  default decision model. `runtime.default_model` (a chat model) is never used.
- `timeout_ms` is the runtime-side `decisions.ask` deadline, not an end-to-end
  step deadline. Preparation, provider acquisition, runtime startup and model
  discovery are excluded; the local RPC wait allows an additional 2 seconds
  of transport grace. Workflow limits and cancellation still stop the run,
  rather than becoming decision fallback outputs.
- The decisions API is experimental. When the runtime reports it disabled, the
  step returns `ok: false` with `error_kind: notEnabled`; enable the runtime's
  `DECISIONS_API` feature flag yourself, since Conductor never changes flags on
  a runtime. A runtime that does not implement the API at all returns
  `error_kind: unsupported` instead. A decision-model catalog missing from
  `models.list` is not treated as proof that the flag is off: Conductor still
  asks and reports what the runtime answers.
- The same GitHub credential Conductor forwards in memory for agent sessions is
  forwarded to decision discovery and requests.

### Decision model pricing

Decision models publish no prices, so reported decision usage is counted in
token totals but shown as unpriced, and a `budget_usd` limit does not count
it. Add a `cost.pricing` entry keyed by the decision model id the runtime
reports (the step output's `model`) to estimate its cost:

```yaml
workflow:
  cost:
    pricing:
      my-decision-model: {input_per_mtok: 0.10, output_per_mtok: 0.40}
```

## MCP Servers

Configure [Model Context Protocol (MCP)](https://modelcontextprotocol.io/) servers for tool access. Both the Copilot and Claude providers support MCP tools.

```yaml
workflow:
  runtime:
    provider: copilot
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        tools: ["*"]  # All tools, or ["search", "scrape"]
      
      context7:
        command: npx
        args: ["-y", "@upstash/context7-mcp@latest"]
        tools: ["*"]
```

> **Provider note:** The Claude provider supports `stdio` servers only. HTTP and SSE servers are Copilot-only.

For full details on server types, tool filtering, environment variables, and OAuth authentication, see the [MCP Tools guide](mcp-tools.md).

## Context Configuration

Control how context flows between agents:

```yaml
workflow:
  context:
    mode: accumulate  # or 'last_only', 'explicit'
    max_tokens: 4000
    trim_strategy: drop_oldest  # or 'truncate', 'summarize'
```

### Context Modes

**accumulate** (default):
- All prior agent outputs available
- Good for synthesis workflows
- Can grow large quickly

**last_only**:
- Only previous agent's output
- Good for linear workflows
- Minimal token usage

**explicit**:
- Only declared inputs available
- Good for complex workflows
- Maximum control, minimal tokens

Example:

```yaml
workflow:
  context:
    mode: explicit

agents:
  - name: agent2
    input:
      - workflow.input.question  # Explicit declaration
      - agent1.output.summary
```

## Limits

Safety limits prevent runaway execution:

```yaml
workflow:
  limits:
    max_iterations: 10  # Default: 10, max: 500
    timeout_seconds: 600  # Default: None (unlimited)
    budget_usd: 5.00      # Default: None (no budget tracking)
    budget_mode: audit    # Default: audit. Options: audit, enforce
    max_generations: 100  # Default: None (unlimited). Only for $continue runs
```

**max_iterations**:
- Prevents infinite loops
- Counts agent executions in routing cycles
- Applies per generation in a [continue-as-new](workflow-syntax.md#continue-as-new)
  run; routing to `$continue` is not an iteration

**max_generations**:
- Optional lifetime ceiling (`>= 1`) on generations of a run that routes to
  `$continue`, counting the first generation
- Attempting to continue beyond it fails with `MaxGenerationsError`: no new
  failure checkpoint is written, and the run's continuation and periodic
  checkpoints are deleted. Older failure checkpoints remain selectable
- Ignored by workflows that never route to `$continue`

**timeout_seconds**:
- Total workflow timeout
- Includes all agent executions
- Spans every generation of a continue-as-new run within one process; a
  resumed run gets a fresh timeout window

**budget_usd** and **budget_mode**:
- Tracks cumulative cost and acts when the budget is exceeded
- `budget_usd` limits the estimated cost computed from token counts at API
  rates. For subscription and mixed runs that estimate is a deterministic proxy
  for token consumption; it is not a limit on, or a measurement of,
  subscription quota, plan usage, or money
- `audit` mode (default): emits a `budget_exceeded` event and logs a warning,
  but the workflow continues — use this to discover cost profiles
- `enforce` mode: emits a `budget_exceeded` event, saves a checkpoint,
  and stops the workflow with a `BudgetExceededError`. Resuming with
  `conductor resume` starts a fresh budget window (cumulative spend resets
  to $0), so raising the budget first is optional
- A workflow that routes to `$continue` restores cumulative spend from the
  selected checkpoint on resume; spending after that snapshot is not recovered.
  Resuming an enforced budget-stop checkpoint needs a higher `budget_usd`. Use `enforce` for a
  hard lifetime stop; `audit` only warns
- Sub-workflow spend is merged into the parent budget, so a parent-level
  budget accounts for delegated `type: workflow` cost
- Executions without pricing do not count toward the budget. The first check
  that finds one logs a warning, once per run. It names the models only if some
  priced cost was already recorded; otherwise it gives the token count
- To count those executions, add `workflow.cost.pricing` in the workflow that
  runs the model. For a sub-workflow that is the child: the parent merges costs
  the child has already computed. An entry sets one rate for every execution of
  that model in the workflow
- When `budget_usd` is not set, no budget tracking occurs

**Recommended graduation path**:

1. Run workflows without a budget to see costs in the summary
2. Add `budget_usd` in `audit` mode to track overshoots without breaking workflows
3. Switch to `enforce` mode once you know your cost profile

## Complete Examples

### Claude Configuration

```yaml
workflow:
  name: claude-example
  runtime:
    provider: claude
    default_model: claude-sonnet-4.5
    temperature: 0.7
    max_tokens: 4096

  context:
    mode: explicit

  limits:
    max_iterations: 15
    timeout_seconds: 600

agents:
  - name: classifier
    model: claude-haiku-4.5  # Fast model override
    input: [workflow.input.text]
    prompt: "Classify: {{ workflow.input.text }}"

  - name: analyzer
    model: claude-sonnet-4.5  # Use default
    input: [workflow.input.text, classifier.output]
    prompt: "Analyze based on classification..."
```

### Copilot Configuration

```yaml
workflow:
  name: copilot-example
  runtime:
    provider: copilot
    default_model: gpt-5.2
    temperature: 0.7
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        tools: ["*"]
  
  context:
    mode: accumulate
    max_tokens: 8000
  
  limits:
    max_iterations: 10
    timeout_seconds: 300

agents:
  - name: researcher
    tools: [web_search]
    prompt: "Research {{ topic }}"
  
  - name: synthesizer
    tools: []  # No tools needed
    prompt: "Synthesize findings..."
```

## Environment Variables

### Claude Provider

```bash
export ANTHROPIC_API_KEY=sk-ant-...
```

### Copilot Provider

```bash
# Configured via GitHub authentication
# No environment variable needed
```

### Logging

```bash
export CONDUCTOR_LOG_LEVEL=DEBUG  # INFO, DEBUG, WARNING, ERROR
```

### OpenTelemetry

Set `OTEL_EXPORTER_OTLP_ENDPOINT` to enable host tracing; the OpenTelemetry SDK
configures itself using standard environment variables. For detailed setup
instructions, export protocols, and privacy policies, see the
[OpenTelemetry Tracing guide](telemetry.md).

| Variable | Purpose |
|----------|---------|
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP collector endpoint; setting it enables tracing. |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | Export protocol: `grpc` (default), `http/protobuf`, or `http/json` (supported by Copilot CLI). |
| `OTEL_SERVICE_NAME` | Service name reported to the collector; defaults to `conductor`. |
| `OTEL_RESOURCE_ATTRIBUTES` | Key-value pairs for resource attributes (e.g. `deployment.environment=testing`). |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Enables native-span content capture only for `true`, `SPAN_ONLY`, or `SPAN_AND_EVENT`. |
| `OTEL_SDK_DISABLED` | Set to `true` to disable tracing for the process. |

## Best Practices

### Model Selection

1. **Default to balanced models**: `claude-sonnet-4.5` or `gpt-5.2`
2. **Use fast models for simple tasks**: `claude-haiku-4.5` for classification
3. **Reserve premium models**: `claude-opus-4.5` or `o1-preview` for complex reasoning

### Temperature

1. **Low (0.0-0.3)**: Data extraction, classification, deterministic tasks
2. **Medium (0.4-0.7)**: General Q&A, balanced workflows
3. **High (0.8-1.0)**: Creative writing, brainstorming, diverse outputs

### Context Management

1. **Use `explicit` mode** for multi-agent workflows (reduce token costs)
2. **Use `accumulate`** for synthesis workflows (need full history)
3. **Use `last_only`** for linear pipelines (minimal overhead)

### Cost Optimization (Claude)

1. **Limit `max_tokens`** to minimum needed
2. **Use Haiku** for high-volume simple tasks
3. **Use `context: mode: explicit`** to reduce input tokens

### Safety

1. **Set conservative limits** initially (`max_iterations: 10`)
2. **Use timeout** to prevent long-running workflows
3. **Set a cost budget** — start with `budget_usd` in `audit` mode to learn your cost profile, then switch to `enforce`
4. **Test with dry-run** before production

## Troubleshooting

### "max_tokens is required" (Claude)

Always set `max_tokens`:

```yaml
runtime:
  max_tokens: 16384
```

### "temperature must be between 0.0 and 1.0" (Claude)

Claude enforces stricter range than OpenAI:

```yaml
runtime:
  temperature: 1.0  # Max for Claude (OpenAI allows 2.0)
```

### "model not found"

Check model name spelling:

```yaml
# Good
default_model: claude-sonnet-4.5

# Bad
default_model: claude-3.5-sonnet  # Wrong: dot instead of dash
```

### MCP servers not working (Claude)

The Claude provider only supports `stdio` MCP servers. If you are using `http` or `sse` servers, switch to the Copilot provider or use a stdio-based server instead. See the [MCP Tools guide](mcp-tools.md) for provider-specific details.

## Execution Environments

Execution environment documents define the execution backends available for a workflow. They map logical profile names (such as `shell` or `isolated`) to concrete runner backends.

### Locations and Discovery

Conductor resolves environment documents from four sources:

1. **CLI Path:** An explicit filesystem path passed to `--environment` (for example, `--environment ./custom-env.yaml`).
2. **Project Level:** Files named `.conductor/environments/<name>.yaml` located in the workflow file's directory or any ancestor up to the repository root (`.git` marker). Closer ancestors take precedence over further ones.
3. **User Level:** Files named `$CONDUCTOR_HOME/environments/<name>.yaml` (defaults to `~/.conductor/environments/<name>.yaml`).
4. **Built-in Fallback:** The default built-in environment (`local/default`), which routes all execution profiles to the local subprocess backend.

### Precedence and Whole-Document Shadowing

Resolution order follows a strict hierarchy:

```
CLI Path > Project-Level Document > User-Level Document > Built-in Default
```

Resolution uses **whole-document shadowing**. There is no merging or property inheritance across tiers. When a project-level `prod.yaml` exists, it completely replaces any user-level `prod.yaml`. Any profile key present only in the user document is discarded rather than merged.

This rule keeps execution deterministic. Partial merges introduce hidden machine-dependent state. Whole-document shadowing guarantees that every run resolves against exactly one file on disk with a single SHA-256 digest.

### Document Schema

Environment documents are written in YAML:

```yaml
# Optional: default profile for steps that do not specify one
default: shell

# Required: mapping of profile names to backend configurations
profiles:
  shell:
    backend: local
    inherit_control_environment: true
  isolated:
    backend: local
    inherit_control_environment: false
  containerized:
    backend: docker
    docker:
      image: alpine:3.20

# Optional: secret bindings mapping logical names to credential sources
secrets:
  api_token:
    source:
      env: PROD_API_TOKEN
    allow: [script, mcp]
```

| Field | Type | Description |
|-------|------|-------------|
| `default` | string (optional) | Profile assigned to executable steps without an explicit `execution.profile`. When set, it must match one of the keys in `profiles`. |
| `profiles` | mapping (required) | Non-empty dictionary of profile names. Each profile specifies a `backend` name from available runners (such as `local`) and an optional `inherit_control_environment` flag. |
| `secrets` | mapping (optional) | Dictionary of logical secret names mapped to source definitions and consumer access rules. |

#### Profile Settings

Each profile under `profiles` supports:

- `backend` (required): The runner backend implementing this profile (`local`, `docker`, or `aca`).
- `inherit_control_environment` (optional, boolean): Controls environment inheritance for script subprocesses and for direct MCP servers on Docker profiles. When omitted (`None`), the local subprocess runner defaults to effective `true`, while the Docker container payload defaults to effective `false`. Setting `inherit_control_environment: true` on a Docker profile triggers a validation warning because it copies the full host environment into container metadata visible to daemon administrators. Docker agent runners never inherit the host control environment through this flag. For local profiles, this flag applies only to script steps; local agent runtimes and direct MCP consumers use provider/SDK-specific environment inheritance and explicit overrides instead.
- `docker` (optional, object): Configuration options required when `backend: docker` is selected. Rejected when `backend` is not `docker`.
- `aca` (optional, object): Configuration options required when `backend: aca` is selected. Rejected when `backend` is not `aca`.

#### Retained local workspaces

An ordinary `backend: local` profile can participate in a retained workspace.
Opt in on the root workflow with `workflow.workspace.mode: shared` and
`workflow.workspace.persistence: durable` or `on-failure`; there is no
separate local profile flag. Only actual local script, agent, and direct MCP
consumers participate. A profile that no step uses, or a technical local
lease in a Docker-only run, doesn't create a retained local tree.

The local and Docker realms have separate filesystems. Their context JSON
outputs still pass between steps, but their file changes aren't synchronized.
Local script steps continue to honor the profile's
`inherit_control_environment` setting. Local agent runtimes and direct MCP
consumers do not consume this flag; their environment follows the provider's
or SDK's own inheritance and explicit overrides.
Retained local execution isn't filesystem isolation: subprocesses still have
the access granted by the host. See the
[workspace lifecycle](workflow-syntax.md#workspace-lifecycle) and
[local retained workspace design](design/local-retained-workspace.md).

#### Docker Profile Configuration (`docker`)

When a profile uses `backend: docker`, the `docker` block configures the container execution parameters:

```yaml
profiles:
  # Minimal frictionless configuration
  build:
    backend: docker
    docker:
      image: node:20

  # Agent realm configuration
  agent_runner:
    backend: docker
    docker:
      image: alpine:3.20
      runner_image: conductor-agent-runner:otel

  # Fully hardened configuration
  secure_runner:
    backend: docker
    docker:
      image: alpine@sha256:d9e853e87e55526f6b2917df91a2115c36dd7c696a35be12163d44e6e2a4b6bc
      platform: linux/amd64
      network: none
      user: "65532:65532"
      init: true
      read_only: true
      cap_drop_all: true
      no_new_privileges: true
      tmpfs: "512m"
      resources:
        cpu: 2.0
        memory: "1g"
        pids: 256
```

| Field | Type | Default | Validation Bounds and Description |
|-------|------|---------|-----------------------------------|
| `image` | string (required) | (none) | Container image reference (tag or digest) for script steps and direct MCP servers. Must be a non-empty string without whitespace. |
| `runner_image` | string (optional) | `None` | OCI reference of the agent-realm runtime image (an image with Conductor installed). When set, the profile becomes agent-capable. Script and direct MCP steps keep using `image`. |
| `platform` | string (optional) | `None` | Target platform: `linux/amd64` or `linux/arm64`. When omitted, the platform is auto-resolved by Docker. |
| `network` | string (optional) | `None` | Container network mode: `none`, `bridge`, or `host`. `None` keeps the daemon default. `host` triggers a validation warning. |
| `user` | string (optional) | `None` | Container user in Docker syntax `<name\|uid>[:<group\|gid>]`. When omitted, uses the image `USER`. |
| `init` | boolean (optional) | `false` | When `true`, enables Docker's init process (`docker --init`) to reap zombie subprocesses. |
| `read_only` | boolean (optional) | `false` | When `true`, mounts the container root filesystem as read-only. Setting `read_only: true` without `tmpfs` triggers a validation warning. |
| `cap_drop_all` | boolean (optional) | `false` | When `true`, drops all Linux capabilities (`--cap-drop=ALL`). |
| `no_new_privileges` | boolean (optional) | `false` | When `true`, disables privilege escalation (`--security-opt=no-new-privileges`). |
| `tmpfs` | boolean or string (optional) | `false` | Tmpfs mount at `/tmp`. `false` disables tmpfs, `true` mounts standard tmpfs, or a size string like `"512m"` or `"1g"`. |
| `resources` | object (optional) | `{}` | Resource ceilings for the container (see below). |
| `env` | mapping of strings to strings (optional) | `None` | Explicit non-secret environment literals for script, direct MCP, and agent runner containers. Values must be single-line strings without NUL; an empty string clears an image value. |
| `extra_hosts` | mapping of strings to strings (optional) | `None` | Container hostname mappings to IP addresses or `host-gateway`. |

Build the example `conductor-agent-runner:otel` image from an available
published ref containing the tracing implementation; see the
[runner image instructions](providers/aca.md#building--extending-the-runner-image).
The Dockerfile's default pinned ref doesn't contain it.

`docker.env` values are intentionally stored in the run manifest and
checkpoints and affect their digests. They aren't secret bindings and must not
contain credentials. Use [scoped secret delivery](workflow-syntax.md#secret-bindings)
for supported consumers. Conductor rejects collisions with applicable secret
delivery names and reserved runner settings. Endpoint literals must not
contain URL userinfo, a query, or a fragment.

For script and direct MCP containers, environment precedence is image,
optional host inheritance, `docker.env`, then the step or server values and
scoped secret deliveries. Agent runners never inherit the host environment
through this profile. They start with telemetry-neutral settings and use only
explicit runner settings; host `OTEL_*` variables aren't forwarded
automatically. Runner-specific OTEL restrictions, an endpoint example, and
fallback behavior are in [Docker agent tracing](telemetry.md#docker-agent-tracing).

##### Docker Resources (`resources`)

The `resources` mapping configures resource constraints on the container:

| Field | Type | Default | Bounds and Description |
|-------|------|---------|------------------------|
| `cpu` | float (optional) | `None` | CPU limit in cores. Bounded between `0.1` and `64.0` cores (e.g. `0.5`, `2.0`). |
| `memory` | string (optional) | `None` | Memory limit formatted as `<number>[m\|g]`. Bounded between `16m` and `64g` (e.g. `"512m"`, `"2g"`). |
| `pids` | integer (optional) | `None` | Process limit. Bounded between `16` and `65536`. |

When omitted, resource constraints are not set on the container and it shares host resources unconstrained. On shared CI environments, setting resource bounds is recommended.

##### Direct MCP servers

A direct `type: mcp` step can select a Docker profile through its
`execution.profile`, the workflow default, or the environment default.
Conductor starts the configured stdio server command in `docker.image` with
the profile options above and the run's shared Docker workspace. The image
must contain that command. `runner_image` isn't needed for a direct MCP
step. HTTP and SSE servers aren't supported by direct MCP steps.

The container payload includes the server's resolved `env` entries and
server-scoped `scope: mcp` secret deliveries. Direct MCP steps don't accept
step-level `execution.secrets`; declare `delivery.env` under the server's
`runtime.mcp_servers.<name>.secrets` instead. With
`inherit_control_environment: true`, the host environment is included before
`docker.env` and the server entries are applied. With the default `false`,
it isn't included in the payload. On Windows, explicit entries replace
inherited entries with the same name ignoring case.

Conductor writes the payload to a temporary env-file, mode `0600` on POSIX,
and passes its path to `docker create`. The file is removed before the server starts. This delivery doesn't add the payload to the
Docker CLI environment or command-line arguments. The CLI still receives the operator's
ambient environment, including Docker and SSH configuration, proxy and
credential-helper settings, and secret source variables already present
there. Container environment values are visible to authorized Docker daemon
administrators. See [MCP steps](workflow-syntax.md#mcp-steps) for pooling,
working directories, timeouts, and failure handling.

#### ACA Profile Configuration (`aca`)

When a profile uses `backend: aca`, the `aca` block configures connection and session settings for Azure Container Apps dynamic sessions:

```yaml
profiles:
  azure_sandbox:
    backend: aca
    aca:
      pool_endpoint: https://my-session-pool.eastus.dynamicsessions.io
      api_version: "2025-07-01"
      identifier_scope: agent
      egress: enabled
      lifecycle: timed
      auth: azure_default
```

| Field | Type | Default | Validation Bounds and Description |
|-------|------|---------|-----------------------------------|
| `pool_endpoint` | string (required) | (none) | ACA dynamic-sessions pool management endpoint. Must be an `https://` URL with a hostname and no query string or fragment. |
| `api_version` | string (optional) | `None` | ACA management API version. |
| `identifier_scope` | string (optional) | `"agent"` | Granularity for sequential session reuse: `workflow`, `agent`, `item`, or `none`. |
| `egress` | string (optional) | `None` | Advisory pool egress mode: `enabled` or `disabled`. |
| `lifecycle` | string (optional) | `None` | Advisory session lifecycle policy: `timed` or `on_container_exit`. |
| `auth` | string (optional) | `"azure_default"` | Session Executor authentication strategy. |

##### Identifier Scope Semantics (`identifier_scope`)

The `identifier_scope` field controls how Conductor reuses dynamic session sandboxes across sequential agent steps:

* `agent` (default): Reuses the session across repeated invocations of the same agent step.
* `workflow`: Shares a single sandbox across all agent steps within the workflow run.
* `item`: Allocates a distinct sandbox for each item in a for-each loop.
* `none`: Disables session reuse entirely, provisioning a fresh sandbox for each agent call.

Concurrent branches always allocate separate sessions regardless of this setting. Conductor derives distinct session identifiers for parallel tasks to prevent concurrent executions from writing over each other's workspace files.

#### Secret Bindings

The `secrets` section maps logical secret names to concrete credential sources:

```yaml
secrets:
  api_token:
    source:
      env: PRODUCTION_API_KEY
    allow: [script, mcp]

  database_url:
    source:
      env: DB_CONNECTION_STRING
    # allow omitted: permitted for all consumer classes

  revoked_key:
    source:
      env: STALE_KEY
    allow: [] # fail-closed: permitted for no consumer classes
```

- **Name**: The dictionary key is the logical secret identifier matching `[A-Za-z0-9_.-]+`.
- **Source (`source`)**: Defines where the secret value is read from. In v1, `source.env` is the supported source kind, pointing to a host environment variable name (`[A-Za-z_][A-Za-z0-9_]*`).
- **Access Policy (`allow`)**: Restricts which workflow consumer classes can resolve the secret:
  - `None` (omitted): Allowed for all consumer classes (`script`, `mcp`).
  - `[]` (empty list): Explicitly fail-closed. Denied for all consumers.
  - `["script"]` / `["mcp"]`: Restricted to the specified consumer classes. Validation fails if an unlisted consumer attempts to reference the secret.

### Plain YAML Loading (No Variable Expansion)

Environment documents are loaded as plain data without `${VAR}` environment variable expansion or `!file` tags. Variable expansion is intentionally omitted so environment documents remain hermetic. Expanding ambient environment variables would cause the same file to resolve differently on different machines without an audit trail.

### Environment Variable Policy

Conductor deliberately does not provide a `CONDUCTOR_ENVIRONMENT` environment variable. Ambient environment variables can silently divert workflow execution across different shells. To select a specific environment, pass `--environment <name|PATH>` explicitly on the command line.

### Command Support

In this release, `--environment` is supported on:
- `conductor run`
- `conductor resume`
- `conductor validate`

The Fleet Manager TUI and `conductor mcp serve` do not expose `--environment` flags in this release.

## Machine-Wide Settings (`~/.conductor/config.toml`)

Unlike everything above — which lives in a workflow's own YAML — some
settings are cross-cutting and apply to every `conductor` invocation on the
machine, regardless of which workflow is running. These live in a separate
TOML file, alongside the existing `~/.conductor/registries.toml`.

### Location

```
~/.conductor/config.toml
```

Respects the `CONDUCTOR_HOME` environment variable the same way
`registries.toml` does: when set, the file is read from
`$CONDUCTOR_HOME/config.toml` instead. A missing file is normal — every
setting defaults cleanly, and `conductor run` is entirely unaffected by its
absence.

**Read-only in v1.** There is no `conductor config set` and no in-process
writer — the file is hand-edited. A malformed file only breaks an explicit
command that reads it (like `conductor fleet prune` with no `--keep-last`
override); it never breaks `conductor run` or `conductor resume`, which
swallow a settings load failure and simply skip the feature the setting
configures.

### `[fleet.retention]`

Controls the Fleet Manager's opportunistic event-log retention sweep —
bounding the otherwise-unbounded `$TMPDIR/conductor/` directory of JSONL
event logs (one per run) that accumulates over time.

```toml
[fleet.retention]
enabled = true
keep_last = 200
```

| Key | Default | Description |
|-----|---------|--------------|
| `enabled` | `true` | Whether `conductor run` / `conductor resume` opportunistically prune old event logs at startup. |
| `keep_last` | `200` | Number of most-recent runs to retain **per bucket**: each `conductor service` monitor keeps its own newest `keep_last` passes, and ordinary runs keep their own newest `keep_last` (so storage is about `(monitors + 1) × keep_last` runs plus live ones). A value of `0` or negative is treated as "prune nothing," not "delete everything" — mirroring the same `keep_last` semantics used by periodic checkpoint rotation (see [Periodic Checkpoints](workflow-syntax.md#periodic-checkpoints)). |

Retention never deletes:

- The `checkpoints/` subdirectory (also under `$TMPDIR/conductor/`) or
  anything inside it.
- Anything belonging to a currently-running (or currently resuming)
  workflow's run id, whatever its age.
- Part of a retained run: a run's event logs (a resumed run can have
  several), its `.bg.stderr.log` / `.bg.stdout.log` companions and its
  terminal record count once and are always kept or removed together.

`keep_last` also bounds a run's **terminal record** — the small JSON
tombstone at `~/.conductor/runs/terminal/<run_id>.json` that lets a
completed run's outcome still be looked up by `run_id` after its process
has exited (see [Fleet Manager: Terminal records](fleet.md#terminal-records)).
A terminal record is pruned or kept in the same sweep pass as its event
log, matched by `run_id`, so the two never drift apart — a record can't
outlive the log it points at. A terminal record whose event log has
already disappeared spends from its bucket's same allowance (not a separate
one), newest-first by when its run actually ended. A run's bucket is its
service monitor, read from the terminal record's service snapshot or the
first root `workflow_started` event of its log, never from `service.yaml`;
see [Fleet Manager: Service monitors](fleet.md#service-monitors).

> **Consequence:** pruning an event log makes that run's history
> unavailable to `conductor replay` — `replay` reads the JSONL event log
> directly, so once it is deleted there is nothing left to replay. Set
> `keep_last` generously if you rely on `replay` for older runs.

`enabled = false` disables the automatic startup sweep (it defaults to
`true`). `conductor fleet prune` (see the [CLI reference](cli-reference.md#conductor-fleet-prune))
is the explicit manual entry point and always works regardless of this
setting — pass `--keep-last` to override the configured value for a single
invocation, or `--dry-run` to preview what would be deleted without
actually deleting anything.

## Service Configuration (`$CONDUCTOR_HOME/service.yaml`)

`conductor service` (background monitors) reads its own YAML file,
`$CONDUCTOR_HOME/service.yaml` (`~/.conductor/service.yaml` by default). It
is not part of `config.toml` and does not extend the `[fleet.retention]`
schema: it declares which workflows to keep running (or to run on a
duration or cron schedule), with what inputs, working directory, restart
policy and, for scheduled monitors, overlap, missed-occurrence, gate and
timeout policies. `conductor service install` creates an
empty one if none exists. The supervisor keeps its state, lock and logs
under `$CONDUCTOR_HOME/service/`.

Because a service manager starts the supervisor with a minimal environment,
the Conductor home is recorded in the registration as an absolute path and
the supervisor sets `CONDUCTOR_HOME` from it; runs it launches inherit it,
so their records land where the supervisor looks. A monitor cannot override
`CONDUCTOR_HOME` in its `env:` block.

See [Conductor Service](service.md) for the full reference, including
[scheduled monitors](service.md#scheduled-monitors).

## Bundle Cache Directory (`~/.conductor/cache/bundles/`)

When building content-addressed run bundles (`conductor bundle build`), Conductor stores the resulting package in a local cache directory:

```
~/.conductor/cache/bundles/
```

If `CONDUCTOR_HOME` is set, the cache path defaults to `$CONDUCTOR_HOME/cache/bundles/` instead.

### Structure

Each bundle is stored under a filesystem-safe encoding of its full content
digest. The manifest keeps `sha256:<hex>`, while the directory name replaces
the colon with a hyphen for Windows compatibility:

```
$CONDUCTOR_HOME/cache/bundles/
  sha256-<hex>/
    bundle.json       # Manifest sentinel certifying the staged tree
    bundle.tar.gz     # Deterministic gzip archive of the bundle
    tree/             # Staged file hierarchy under normalized POSIX paths
```

### Retention and Lifecycle

In v1, bundle cache storage grows without automated garbage collection. Stored bundles remain in the cache until removed manually or cleared by CI teardown steps. Rebuilding a workflow whose file closure has not changed reuses the existing bundle directory immediately without re-staging files.

## See Also

- [Fleet Manager](fleet.md)
- [Conductor Service](service.md)
- [MCP Tools](mcp-tools.md)
- [Claude Provider Documentation](providers/claude-provider.md)
- [Provider Comparison](providers/comparison.md)
- [Migration Guide](providers/migration.md)
- [Workflow Syntax](workflow-syntax.md)
