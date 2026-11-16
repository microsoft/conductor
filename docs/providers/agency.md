# Agency providers (experimental)

`AgencyCLIProvider` (`agency-cli`) and `AgencyAPIProvider` (`agency-api`)
execute **agent steps**, not entire Conductor workflows. Conductor still
owns routing, human gates, checkpoints and workflow outputs. Selecting one
does not change any existing workflow or the default Copilot provider.

## Local CLI

Install and authenticate the Agency CLI using your organization's Agency
documentation. The provider does not install it, change its configuration,
or modify its persistent permission policy. Every `agency-cli` call defaults
to **Autopilot · Allow All**, passing `--autopilot --allow-all` to Copilot.

> **Broad permission grant:** `--allow-all` automatically approves tools,
> file paths and URLs for the invocation. Run only trusted workflows and
> repositories. Conductor's exact tool-availability list, MCP suppression,
> execution deadlines and human gates remain enforced. This is not a sandbox.

```yaml
workflow:
  name: local-agency
  entry_point: answer
  runtime:
    provider:
      name: agency-cli
      agency_cli:
        command: agency
    max_session_seconds: 600
agents:
  - name: answer
    prompt: "Return a brief greeting."
    tools: []
    output:
      greeting:
        type: string
    routes:
      - to: $end
```

`agency_cli.command` defaults to `agency` and may be an absolute executable
path, not a shell command. Optional `agent`, `profile` and `plugins` select
Agency-owned configuration and are forwarded as `--agent`, `--profile` and
repeated `--plugin` arguments. These are not Conductor's `plugins:` mechanism.
Agency's own configuration and security policy remain authoritative.

Each call uses `agency copilot ... -- --prompt=... --output-format=json --available-tools
... --stream off`. The prompt goes after Agency's separator: Agency's own
`--prompt` mode injects autopilot and would conflict with an explicitly
selected interactive mode. The resolved Conductor tool list is an exact
`--available-tools` list; an empty list exposes no authored execution tools.
Native control tools such as `task_complete` remain owned by Copilot. Built-in
Copilot CLI tool names pass through unchanged. Workflow MCP tools use
Conductor's `server__tool` naming and are translated to Copilot's
source-qualified names. Wildcard grants are refused in agent/workflow tool
lists. Availability and approval are separate: `allow_all: true` approves
operations on available tools but does not add tools to that list. Standard
input is closed after delivering the prompt; permission prompts cannot be answered interactively by
Conductor. Set `allow_all: false` to omit the approval grant and leave
approval to inherited Agency policy. No trust-folder flag is added.

`working_dir` becomes the subprocess cwd; per-agent `model` overrides
`runtime.default_model`. On Windows, an oversized prompt is removed from
the command line and delivered unchanged as UTF-8 stdin, followed by EOF.
Writing stdin and waiting for completion share the session timeout.
Oversized remaining startup arguments are refused rather than truncated. A nonzero
exit, empty text, invalid UTF-8 or invalid declared output fails the step.
The provider reads native JSONL events and requires a final successful
`result` record. It selects the last assistant message or the summary from
a successful `session.task_complete` event, which supports autopilot calls
that finish without plain-text stdout. Reasoning, arbitrary tool results
and unconfirmed completion-tool requests are never used as final output.
Malformed or truncated protocol output fails explicitly.
Exit zero and valid output do not independently certify a business outcome;
declare that outcome in the step's output and route it in the workflow.
By default output is captured in private, invocation-scoped temporary files.
Set `runtime.provider.agency_cli.log_dir` to retain captures (see below).
Output is read after the owned process exits, rather than waiting for pipe
EOF that native helpers can hold open on Windows. Handles close on every outcome.
Callback exceptions are not relabeled as capture errors. Cleanup failures
remain explicit and leave the process tracked so `close()` can retry.
Each invocation removes only inherited `AGENCY_SESSION_ID` from its child
environment so Agency creates a fresh native conversation rather than
resuming its parent. The parent environment is unchanged; credentials,
permission policy, instruction paths and log correlation remain inherited.
This does not add a session startup flag or provide conversation resume.

### Retain raw CLI captures

Configure persistent captures alongside the normal workflow event log:

```yaml
runtime:
  provider:
    name: agency-cli
    agency_cli:
      log_dir: "${CONDUCTOR_EVENT_LOG_DIR}"
```

Place this `runtime` block under `workflow`. `log_dir` is an optional nonempty
string; omit it or set it to `null` to preserve temporary captures. Literal
paths are supported, with relative paths resolved against Conductor's current
working directory, not the agent's `working_dir`. The directory is created
if necessary. Unlike normal YAML environment expansion, this field retains
`${VAR}` references through loading and checkpoint serialization, resolving
them at each execution, including resume. `${VAR:-default}` is also supported.
Missing or empty referenced variables (including references embedded in a
larger path), invalid paths and unwritable directories fail explicitly before
launch; there is no fallback to temporary storage.

Every invocation creates exclusive paired `<safe-agent>-<uuid>.stdout.log`
and `<safe-agent>-<uuid>.stderr.log` binary files. Parallel calls, repeated
steps and retries never reuse names. Files receive subprocess output directly,
without stdout/stderr pipes, and can be read while the process is running.
They remain after success, nonzero exit, malformed output, timeout,
cancellation or launch failure; Conductor closes its handles but does not
delete these configured captures. An incomplete pair can remain if creating
the second file fails. The stdout parser still independently requires valid
native JSONL and declared output; stderr is not treated as an answer.

Capture paths are logged visibly at warning level, without raw contents or
command-line arguments. Raw files can contain sensitive prompts, responses
and diagnostics: restrict directory access and manage retention externally.
This setting changes only the local `agency-cli` provider; it does not change
supervisor ACP logging, Agency's own log configuration or the event-log format.

Connection validation only checks executable availability; it does not
start a paid call or certify the current login.
`conductor doctor` reports default `agency` executable availability, not
the command overrides from individual workflows.

### Configure session startup in the workflow

Startup parameters are configured in the workflow definition. Both the bare
`provider: agency-cli` shorthand and an empty `agency_cli` block default to
`autopilot: true` and `allow_all: true`, including after checkpoint restore.
There is no default continuation count, AI-credit limit or extra Copilot
argument. Required prompt, output and exact tool-availability arguments
remain managed by the provider. No other provider's defaults change.

To make the defaults explicit for every call using this workflow's
`agency-cli` provider, including synthetic output-validation calls, configure:

```yaml
workflow:
  name: agency-autopilot
  entry_point: answer
  runtime:
    provider:
      name: agency-cli
      agency_cli:
        autopilot: true
        allow_all: true
        max_autopilot_continues: 10
        max_ai_credits: 30
        copilot_args:
          - --no-color
          - --log-level=warning
    max_session_seconds: 600
agents:
  - name: answer
    prompt: "Return a brief greeting."
    tools: []
    output:
      greeting:
        type: string
    routes:
      - to: $end
```

The numbers above are examples, not defaults. Each setting is
workflow-wide for this provider, not a machine-global configuration change:

| Setting | Explicit configuration | Startup argument |
|---|---|---|
| `autopilot` | `true` (default) / `false`; `null` leaves native mode unchanged | `--autopilot` / `--mode=interactive` |
| `allow_all` | `true` (default) / `false` | `--allow-all` when true; omitted when false |
| `max_autopilot_continues` | Nonnegative integer; requires `autopilot: true` | `--max-autopilot-continues=<count>` |
| `max_ai_credits` | Positive finite number | `--max-ai-credits=<credits>` |
| `copilot_args` | List of allowed argument tokens; omit for no extra arguments | Passed after Agency's `--` separator |

`copilot_args` accepts `--no-color`, `--disable-client-telemetry` and
`--log-level=<level>` (`none`, `error`, `warning`, `info`, `debug`, `all`,
`default`). Use the `--flag=value` form for valued options; duplicate
options are rejected. All other raw arguments are rejected at config
load and provider construction, including permission/trust bypasses,
prompt/model overrides, MCP configuration, tool grants, output switches,
resume/session selection and reasoning/context settings the adapter does
not support. Use the existing dedicated `agent`, `profile`, `plugins` and
per-agent/runtime model settings instead of raw arguments for those controls.

To opt out of both defaults, set `autopilot: false` and `allow_all: false`
in `runtime.provider.agency_cli`. These settings select interactive mode and
omit `--allow-all`; they do not revoke permissions already granted by the
inherited environment or Agency configuration. Use `autopilot: null` instead
of `false` to omit the mode flag entirely.

Autopilot requests native automatic continuation; it does not approve tools
or Conductor's human gates. Continuation and credit limits are native
session controls, not Conductor workflow iteration or accounting limits.
Native version-specific budget minimums still apply; the CLI used for
validation requires at least 30 AI credits. A rejected budget fails explicitly
and is never increased automatically.
The provider's existing execution deadline still applies. With
`allow_all: false`, configure permitted access through Agency's existing
security policy if the native CLI requires approval for noninteractive use.

### Load workflow MCP servers at session startup

Declare servers in the existing `workflow.runtime.mcp_servers` block.
`agency-cli` loads these for every authored agent invocation:

```yaml
workflow:
  name: agency-with-workflow-mcp
  entry_point: inspect
  runtime:
    provider: agency-cli
    mcp_servers:
      workflow_files:
        type: stdio
        command: npx
        args: ["-y", "@modelcontextprotocol/server-filesystem", "."]
        tools: ["read_file"]
        timeout: 30000
tools:
  - workflow_files__read_file
agents:
  - name: inspect
    prompt: "Read README.md and summarize it."
    tools: ["workflow_files__read_file"]
    output:
      summary:
        type: string
    routes:
      - to: $end
```

The top-level `tools` list declares available tools; an agent may inherit it
or select a subset. Explicit `tools: []` still grants none, even when servers
are configured. The server's own `tools` filter is preserved separately.
Stdio commands, arguments and environment variables, HTTP/SSE URLs and
headers, tool filters and millisecond timeouts use the standard MCP schema.
Stdio servers receive the execution's working directory so relative paths
do not resolve against the temporary configuration file.

The normal run/resume MCP resolution pipeline expands environment values
and delivers declared secrets before provider execution. The provider
writes resolved configuration to a private temporary JSON file and passes
`--additional-mcp-config @<absolute-path>` to Copilot through Agency's `--`
separator. Credentials are not placed inline on argv. Each call has its own
file, retained until subprocess cleanup and removed on success, failure,
timeout or cancellation. Cleanup failures emit a warning.

This is **additional configuration, not exclusive MCP isolation**. Agency
profiles, agents, plugins and native discovery retain their own merge and
security policies. Use workflow server names distinct from those sources;
Conductor does not define same-name precedence for the native runtime.
No persistent Agency/Copilot configuration is modified. Loading servers
does not approve tool execution.

Synthetic output-validation calls omit the workflow server payload,
disable the workflow server names (including any native copy), skip Agency
default MCPs, disable Copilot built-in MCPs, and use an empty tool allowlist.
Other ambient Agency configuration is not isolated by this adapter.
Per-call Conductor plugin MCP attachments remain unsupported on authored
calls; the API provider still rejects workflow MCP servers entirely.

## Remote REST API

Install `conductor-cli[agency]` to enable async Azure identity authentication.
The provider uses `DefaultAzureCredential`; service onboarding and repository
authorization are separate prerequisites. No token is stored in workflow
configuration, checkpoints or errors.

The endpoint below is a placeholder: use your approved Agency API base
including `/api/agency`, **not** `/v2/jobs`. Configure the matching application
scope and your actual ADO organization, project, repository and branch.
`request.compute` is optional: omit it to use Agency's repository-configured
compute resolution, or supply an explicit supported override.
No production endpoint, tenant, repository or pipeline is guessed.

```yaml
workflow:
  name: remote-agency
  entry_point: answer
  runtime:
    provider:
      name: agency-api
      agency_api:
        endpoint: https://agency.example.test/api/agency
        token_scope: api://your-agency-application/.default
        poll_interval_seconds: 5
        cancellation_timeout_seconds: 30
        request:
          context:
            repository:
              $type: ado
              organization: your-organization
              project: your-project
              repository: your-repository
              branch: refs/heads/main
          compute:
            $type: pipeline
            pipelineId: 123
    timeout: 30
    max_session_seconds: 3600
agents:
  - name: answer
    prompt: "Return a brief greeting."
    output:
      greeting:
        type: string
    routes:
      - to: $end
```

Do not set `tools: []` on a remote step: it is an explicit restriction
which the remote service cannot enforce. Omit `tools` to use the remote
job's own tool policy. Host MCP servers, filesystem paths, plugin
directories and subagent definitions are not transferred.

The v2 `request` template accepts `context`, `customAgent`, `plugins`,
`compute`, `profile`, `additionalOptions`, `modelConfiguration` and
`metadata`. Conductor supplies `prompt`; an explicit per-agent/runtime
model overrides `request.modelConfiguration.model`. Other request values
are passed through, not implemented or inferred by Conductor. Agency
validates their service-specific shape, authorization and compute support.
Polymorphic `$type` discriminators are serialized first. Only ADO
repositories are accepted by this adapter.
The provider revalidates and snapshots its settings at construction;
later mutations of the caller's nested request cannot change the target
repository or remote execution configuration.

For environments that require an additional ADO permission-check token,
set `agency_api.ado_access_token_env` to the **name** of its environment
variable. Its value is sent as the `AccessToken` header, independently of
the Entra `Authorization` token. An explicitly configured but missing
variable fails before submission. Never put its value in YAML.

`conductor doctor` reports the optional Azure identity dependency's
availability. Its provider-only `--check` has no workflow endpoint, scope
or request template, so it reports that configuration is required rather
than claiming a service connection.
Configured connection validation acquires credentials under the existing
`runtime.timeout` request deadline; it does not submit a remote job.

Submission uses `POST /v2/jobs`. Monitoring and final logs use
`GET /jobs/{jobId}` and `GET /jobs/{jobId}/logs`. Job IDs are preserved as
opaque URL-safe identifiers, including Agency's organization-prefixed IDs;
they are not parsed or normalized as bare UUIDs.
Invalid IDs containing path separators, query/fragment syntax or whitespace
are refused both after submission and when restoring checkpoints.
Queued and in-progress jobs are polled; they are never resubmitted just
because execution has not started. GET throttling honors `Retry-After`. POST is not automatically
retried, including capacity errors. Redirects are not followed with bearer
credentials.

Success requires all three of `state: Completed`, `result: Success` and
`jobOutcomeType: Succeeded`. Operational completion alone is insufficient.
Only the final assistant message's `TextContent` items or its explicit
`task_complete` call's `arguments.summary` become step output. A completion
summary takes precedence over commentary; arbitrary tool results and
reasoning are not mistaken for a final answer.

Timeout or asyncio task cancellation sends `POST /jobs/{jobId}/cancel`
for a known job, then polls to confirm a terminal state. HTTP 202 is not
treated as cancellation completion. Cleanup has its own bounded
`cancellation_timeout_seconds` grace period; failure to confirm is an
explicit error including the job ID. Closing the provider after a monitor
failure releases local resources but leaves a known remote job available
for reconciliation or reattachment.

## Checkpoints, output and limitations

Both providers append declared output-schema instructions to the prompt,
then use Conductor's shared JSON parsing, normalization and strict output
validation. System instructions are included in the submitted prompt,
not transported as a separate native system-message role. They do not
replay side-effecting tasks automatically to repair malformed output and
do not provide in-session continuation or interactive human-gate APIs.

The API adapter saves request hashes and job IDs through Conductor's
existing session-ID checkpoint hooks. Restoring a matching recorded request
reattaches without POST. An ambiguous submission is saved as
`submission-unknown`, and matching retries are refused until the operator
reconciles it in Agency. A terminal failure retains its job ID rather than
silently creating another attempt. Successful output removes that active
mapping only after its completion callback succeeds. A failed callback
retains the job for reattachment without another POST; later successful
workflow iterations may submit fresh work.

This is **not an exactly-once guarantee**: a hard crash before Conductor
persists a checkpoint can lose an in-memory submission record. The
conservative `checkpoint_resume` capability remains false; no claim is made
that all remote session state or tool state can be restored.

Neither adapter reports complete token usage, costs, native streaming,
reasoning events or billing provenance. Optional remote metrics are not
presented as complete accounting. The API adapter serializes calls on one
instance and declares `concurrent_safe: false`; use sequential steps. Local
CLI calls have independent subprocesses and can run concurrently.

The following controls are refused, not dropped: custom tool-output
settings, temperature, max tokens, iteration bounds,
idle recovery, reasoning effort, context tiers, settings directories,
sandbox settings, session keys and Conductor plugins. The API additionally
refuses workflow MCP servers, host working directories and authored tool allowlists.
Neither adapter supports retained managed-local workspaces. An explicit
`managed_workspace` context is refused before subprocess startup or remote submission.
Skills use Conductor's existing eager prompt injection, not native
filesystem discovery.

The default session bound is 3600 seconds. Per-agent `max_session_seconds`
overrides the provider default; `timeout_seconds` can shorten it. For the
CLI, `runtime.timeout` also bounds the subprocess invocation. For the API
it is the per-HTTP-request timeout (30 seconds by default); the overall
session bound includes submission, polling, throttling and final logs.
CLI timeout/task cancellation terminates its owned process tree.
