# CLI Reference

Complete command-line reference for Conductor.

## Table of Contents

- [Root-Level Options](#root-level-options)
- [`conductor run`](#conductor-run)
- [`conductor resume`](#conductor-resume)
- [`conductor status`](#conductor-status)
- [`conductor stop`](#conductor-stop)
- [`conductor fleet`](#conductor-fleet)
- [`conductor fleet list`](#conductor-fleet-list)
- [`conductor fleet prune`](#conductor-fleet-prune)
- [`conductor service`](#conductor-service)
- [`conductor gate respond`](#conductor-gate-respond)
- [`conductor guide`](#conductor-guide)
- [`conductor checkpoint list`](#conductor-checkpoint-list)
- [`conductor validate`](#conductor-validate)
- [`conductor bundle build`](#conductor-bundle-build)
- [`conductor bundle push`](#conductor-bundle-push)
- [`conductor bundle pull`](#conductor-bundle-pull)
- [`conductor provider setup`](#conductor-provider-setup)
- [`conductor doctor`](#conductor-doctor)
- [`conductor registry`](#conductor-registry)
- [`conductor mcp serve`](#conductor-mcp-serve)
- [Deprecated command aliases](#deprecated-command-aliases)

## Root-Level Options

The following root-level options **must appear before the
subcommand name**:

```bash
conductor [ROOT OPTIONS] <command> [ARGS] [OPTIONS]
```

| Option | Short | Description |
|--------|-------|-------------|
| `--quiet` | `-q` | Minimal output (agent lifecycle and routing only) |
| `--silent` | `-s` | No progress output (JSON result only) |
| `--version` | `-v` | Show version and exit |

`--quiet` and `--silent` are mutually exclusive. They control workflow
progress output (`run` / `resume`); other commands may not be affected.

```bash
# Correct: root-level option before the subcommand
conductor --quiet run workflow.yaml

# Incorrect: rejected with "No such option: --quiet"
conductor run workflow.yaml --quiet
```

## `conductor run`

Execute a workflow from a YAML file, a Git/path workflow registry reference,
or a published OCI bundle.

```bash
conductor run <WORKFLOW> [OPTIONS]
```

For an OCI source, see [Running workflows from OCI bundles](#running-workflows-from-oci-bundles).

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--input NAME=VALUE` | `-i` | Workflow input (repeatable) |
| `--input.NAME=VALUE` | | Alternative input syntax |
| `--metadata KEY=VALUE` | `-m` | Workflow metadata (repeatable). Merged on top of YAML `metadata:` and surfaced in the `workflow_started` event. |
| `--workspace-instructions` | | Auto-discover convention files (`AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, and `.github/instructions/**/*.instructions.md`) by walking from CWD up to the git root. Concatenated and prepended to every agent's prompt. See [Workspace Instructions](#workspace-instructions) below for details on the `.github/instructions/` directory convention. |
| `--instructions PATH` | | Explicit path to an instructions file (repeatable). Combines with auto-discovered files when both flags are used. |
| `--provider PROVIDER` | `-p` | Override provider (copilot, claude, claude-agent-sdk, hermes) |
| `--environment <name\|PATH>` | | Execution environment: a name resolved via `.conductor/environments/` (project then user level) or a path to an environment document. |
| `--dry-run` | | Show execution plan without running |
| `--skip-gates` | | Auto-select first option at human gates |
| `--gates <wait\|skip\|fail>` | | How human decision points (gates, questions, dialogs, the iteration-limit prompt) are handled: `wait` for a human (default), `skip` to take each default (same as `--skip-gates`), or `fail` to fail the run with the rendered prompt. Cannot be combined with `--skip-gates` unless it is `skip`. |
| `--exit-on-completion` | | Exit as soon as the workflow ends instead of keeping its dashboard open, even with a browser connected. The terminal record is written immediately. |
| `--log-file <auto\|PATH>` | `-l` | Write full debug output to a file |
| `--web` | | Start a real-time web dashboard |
| `--web-bg` | | Run in background, print dashboard URL, exit |
| `--web-port PORT` | | Port for web dashboard (0 = auto-select) |
| `--no-interactive` | | Disable Esc-to-interrupt capability |

Both `--gates` and `--exit-on-completion` are forwarded to the background
child by `--web-bg`. With `--gates fail` (or `skip`) the `--web-bg` launch
does not print the "resolve gates in the dashboard" hint, since no gate will
wait. Under `--gates fail` the failure is never absorbed by a dialog's
fail-open handling or by a `continue_on_error` group. Scheduled
[`conductor service`](service.md#scheduled-monitors) passes use `--gates
fail` by default and always `--exit-on-completion`.

> **Note:** Output verbosity (`--quiet`/`-q`, `--silent`/`-s`) is controlled by
> [root-level options](#root-level-options), which must appear *before* the
> `run` subcommand: `conductor --quiet run workflow.yaml`.

### Retained local example

From the repository root, validate and run the deterministic two-script
example:

```bash
uv run conductor validate examples/local-retained-workspace.yaml
uv run conductor run examples/local-retained-workspace.yaml --no-interactive --skip-gates
```

It reads a declared asset and writes `generated.txt` in the copied tree. With
`durable` persistence, the tree remains after successful runtime release.
Source files and the cached bundle aren't updated. The retained tree lives
under `$CONDUCTOR_HOME/workspaces/<run_id>/local/`, or under
`~/.conductor/workspaces/<run_id>/local/` when `CONDUCTOR_HOME` is unset.
The internal marker and layout aren't a public storage API. See
[local retained workspaces](design/local-retained-workspace.md).

### Examples

#### Basic Execution

```bash
# Run with a single input
conductor run workflow.yaml --input question="What is AI?"

# Run with multiple inputs
conductor run workflow.yaml -i question="Hello" -i context="Greeting"

# Alternative input syntax
conductor run workflow.yaml --input.question="What is AI?"
```

#### Provider Override

```bash
# Override the workflow's default provider
conductor run workflow.yaml --provider claude

# Use Copilot instead of Claude
conductor run workflow.yaml -p copilot
```

#### Dry Run and Debugging

```bash
# Preview execution plan without running
conductor run workflow.yaml --dry-run

# Quiet output (agent lifecycle only) — note: --quiet is a root-level option
# and must come before the run subcommand
conductor --quiet run workflow.yaml --input question="Test"

# Write full debug log to a file
conductor run workflow.yaml --log-file debug.log
```

#### Web Dashboard

```bash
# Start dashboard in foreground (keeps running after workflow completes)
conductor run workflow.yaml --web --input question="Test"

# Start dashboard on a specific port
conductor run workflow.yaml --web --web-port 8080 --input question="Test"

# Background mode: prints URL and exits immediately
conductor run workflow.yaml --web-bg --input question="Test"
# Dashboard auto-shuts down after workflow completes and clients disconnect
```

The `--web` flag starts a real-time browser dashboard showing:
- DAG visualization of the workflow graph with live node state updates
- Agent detail panel with rendered prompt, reasoning, tool calls, and output
- Streaming activity as agents execute (reasoning chunks, tool invocations)
- A pending-decisions panel for every waiting `human_gate` and `questions` step,
  including decisions inside deeply nested sub-workflows. Selecting a row
  expands its ancestor containers, selects the graph node, and centers it
  without leaving the root workflow.
  When parallel sub-workflows wait at the same time, only the most recent
  prompt can be answered from the dashboard or `conductor gate respond`.

The `--web-bg` flag is a convenience shortcut: it forks a background process running the workflow with the dashboard, prints the URL, and exits the CLI immediately. The background process shuts down automatically after the workflow completes and all browser clients disconnect.

`--web` and `--web-bg` are mutually exclusive.

**Security:** the dashboard is origin/host-restricted and token-protected by
default (issue #397). Requests must present a `Host` header naming the bound
machine (loopback aliases or the configured bind host); a present `Origin`
header must match too, though most non-browser clients (curl, `httpx`,
`conductor gate respond`) send none and are unaffected. Mutating routes
(`/api/stop`, `/api/kill`, `/api/resume`, `/api/gate-respond`,
`/api/guidance`) and the `/ws` WebSocket handshake additionally require a
bearer token — see [Authentication](#conductor-gate-respond) under
`conductor gate respond` for the token precedence order and discovery. Set
`CONDUCTOR_WEB_ALLOW_ORIGINS` (comma-separated full origins) to admit an
extra development origin, e.g. Vite's `http://localhost:5173`, without
disabling the check for anything else.

**Readiness contract** (issues #410, #435, #444) — the launcher confirms the
workflow actually started before it prints a URL and exits 0, rather than
trusting a bare TCP connection. This happens in three stages:

1. **Port reachability** — the launcher waits (up to 15s) for the child's
   dashboard port to accept connections, checking the child's exit status on
   every iteration. If the child dies before the port opens, the launcher
   exits 1 immediately (typically well under a second) with the exit code
   and a bounded tail of the child's captured stderr log — e.g. a
   `ConfigurationError` from a workflow that fails to even parse. A clean
   (exit code 0) sub-second run is not treated as a failure.
2. **Run-record confirmation** — the child writes its own fleet run record
   once it starts executing (there is no parent-side PID file); the launcher
   polls for it and accepts it once its `mode`/`port` match this launch and
   either its `pid` matches the spawned process or the record is fresh
   (written after this launch started) — the latter arm matters on a
   trampoline `sys.executable` (e.g. a `uv tool install` on Windows), where
   the spawned process and the one that actually runs the workflow have
   different pids. If the record never appears within 15s but the child is
   still alive and its dashboard still reachable, this degrades to a warning
   rather than a failure (issue #435) — only a dead or unreachable child is
   fatal here.
3. **Workflow start** — once the run record is confirmed, the launcher polls
   `GET /api/info` (the same identity endpoint `conductor stop` uses) for up
   to 30s, waiting for it to report the workflow has actually started (not
   just that the dashboard's HTTP server is up). If the child dies during
   this wait, the launcher removes the child's run record and exits 1 with
   the exit code and stderr tail. If a *different* process already holds
   the requested port, the launcher terminates the child and exits 1 naming
   the conflicting PID and suggesting `--web-port` — but only when this
   launch's own identity was itself confirmed in stage 2; otherwise a
   mismatch is not treated as proof of a conflict and the wait simply
   continues, since there'd be no trustworthy basis for concluding the port
   is genuinely held by someone else.

If the 30s workflow-start wait elapses with the child still alive and
listening, that is **not** treated as a failure: the URL is still printed
and the CLI still exits 0, since the workflow may simply be slow to start
(plugin fetch, MCP server startup, provider connection). In that case a
note is printed alongside the URL suggesting the dashboard or stderr log be
checked. Tune the wait (or disable it entirely) via
`CONDUCTOR_WEB_BG_START_TIMEOUT` (seconds; default `30`; `0` disables the
stage-three probe, restoring the pre-#410 behavior of trusting the port alone).

**`--web-bg` and `human_gate`** — background runs support human gates through
the dashboard. When the workflow reaches a `human_gate`, the detached process
waits for a response from the web dashboard (the gate modal) or the
`conductor gate respond` CLI, rather than trying to prompt on the (absent)
stdin. At launch, when the workflow contains a `human_gate` (and `--skip-gates`
is not set), Conductor prints a notice with the dashboard URL and the
`conductor gate respond` command so a parked run doesn't look stuck:

- Resolve each gate from the dashboard's decision modal, or
- Run `conductor gate respond --port <port> --choice <value>` (optionally
  `--agent <name>`, `--prompt-id <id>` and `--input "<text>"`), or
- Pass `--skip-gates` to auto-select the first option at every gate.

The dashboard header shows the number of pending decisions while a decision is
open. The panel opens automatically for the first decision on the page; after
you close it, it stays closed until you reopen it with that header button. The
same panel follows the scrubbed position in replay mode. Replay decisions
are read-only and show recorded deadlines instead of live countdowns. Opening
a decision from the panel returns to the graph without discarding any unsent
dialog message.

The same behavior applies to `conductor resume --web-bg`.

**Nested runs get their own identity** (issue #671) — the launcher hands the
background process its run id, port, and captured log paths through
environment variables, and the background process removes them from its
environment as soon as it starts. A `conductor run` started from inside the
workflow (by an agent's shell tool or a `type: script` step) therefore gets a
fresh run id, event log, and run record, and never overwrites the background
run's. The same applies to `conductor resume --web-bg`.

Background workflows can be stopped with `conductor stop` (see below) or via the stop button in the web dashboard.

##### Debugging background launches

When a `conductor run --web-bg` (or `resume --web-bg`) child dies before its
dashboard becomes reachable, or crashes mid-run, check these in order:

1. **The captured stderr log.** Its path is printed with the dashboard URL,
   included (with a bounded tail of its contents) in every launch-failure
   message, recorded as `system.bg_stderr_log` in the run's
   `workflow_started` event, and shown in the dashboard. Python's
   `faulthandler` is enabled at import time, so a native crash also leaves a
   stack trace here (issue #116).
2. **The matching events log.** It is in the same `$TMPDIR/conductor/`
   directory, named `conductor-<name>-<ts>-<run_id>.events.jsonl`; the
   `.bg.stderr.log` and `.bg.stdout.log` files share the same timestamp and
   run id, so the three sort together.
3. **A silent crash.** Search the events log for `workflow_failed`. Its
   `is_base_exception` flag shows whether the failure escaped normal
   `Exception` handling, for example a library calling `SystemExit`.
4. **"The workflow has not reported starting yet."** This is a note, not a
   failure: the child is alive and listening but had not emitted
   `workflow_started` before `CONDUCTOR_WEB_BG_START_TIMEOUT` elapsed. Check
   the dashboard or stderr log for slow startup (plugin fetch, MCP server
   startup, provider connection), or raise the timeout (`0` disables the
   wait).
5. **`UnicodeEncodeError` in the stderr log.** Background Python children run
   with `PYTHONUTF8=1` to avoid Windows locale-code-page failures when printing
   non-ASCII text (issue #674). An explicit `PYTHONIOENCODING`
   in your environment still overrides the stdio encoding.
6. **"Could not confirm the background launch ..."** from `conductor mcp
   serve`. After a timeout, communication failure or interruption, the server
   attempts bounded helper cleanup: on Windows it attempts to kill the
   helper's remaining process tree, including any workflow it started; on
   POSIX it targets only the helper. An invalid result from an already-exited
   helper does not trigger this cleanup. `cleanup UNRESOLVED` or
   `process tree kill UNRESOLVED` identifies an observed cleanup failure;
   its absence does not prove that every process terminated. Treat every
   unconfirmed launch as potentially running, even if `conductor status`
   has no record. Check status and capture logs, and stop the run explicitly
   (see the [MCP run lifecycle](mcp-server.md#the-run-lifecycle)).
7. **"could not confirm termination of PID(s) ..."** instead of "The
   background process was terminated." (issue #447). The launcher's
   process-tree kill could not confirm that every known process exited,
   usually because of a permission error. The survivor is not silently
   abandoned: find and stop it with `conductor status` or
   `conductor stop --port <port>`.

#### Automation Mode

```bash
# Skip human gates (auto-select first option)
conductor run workflow.yaml --skip-gates

# CI/CD pattern: silent console + full file log
# (--silent is a root-level option and must come before the run subcommand)
conductor --silent run workflow.yaml --log-file auto --skip-gates --input question="Automated test"
```

#### Metadata and Instructions

```bash
# Inject runtime metadata (visible in the workflow_started event)
conductor run twig-sdlc.yaml --metadata work_item_id=1814 --metadata env=staging

# Auto-discover and inject convention instruction files (see "Workspace Instructions" below)
conductor run workflow.yaml --workspace-instructions

# Combine auto-discovery with an explicit extra file
conductor run workflow.yaml --workspace-instructions --instructions ./style-guide.md
```

##### Workspace Instructions

When `--workspace-instructions` is set, conductor walks from the current
working directory up to the git root and discovers four conventions, in this
order:

| Convention | Type | Discovery |
|---|---|---|
| `AGENTS.md` | File | Closest-to-CWD wins |
| `.github/copilot-instructions.md` | File | Closest-to-CWD wins |
| `CLAUDE.md` | File | Closest-to-CWD wins |
| `.github/instructions/**/*.instructions.md` | Directory (recursive) | Closest-to-CWD wins per relative path within the directory |

The directory convention follows GitHub Copilot's documented format
([GitHub docs](https://docs.github.com/en/copilot/customizing-copilot/about-customizing-github-copilot-chat-responses),
[VS Code docs](https://code.visualstudio.com/docs/copilot/customization/custom-instructions)):

- Files must use the double `*.instructions.md` extension.
- A YAML frontmatter block with `applyTo` controls activation:

  ```markdown
  ---
  description: 'Coding conventions for the API layer'
  applyTo: '**'
  ---
  Use four-space indentation.
  ```

- `applyTo: "**"` → always loaded (Copilot's "always applied").
- `applyTo: "<other glob>"` → loaded when the glob's literal path prefix
  overlaps the launch directory in either direction, resolved relative to the
  directory that owns that `.github/instructions/` tree. Conductor has no
  per-file activation, so this is deliberately conservative: from the
  repository root every scoped file overlaps and is loaded, while a launch
  from `docs/` loads `applyTo: "docs/**"` but not `applyTo: "src/**"`. A glob
  whose first segment is a wildcard (`**/*.py`) overlaps every directory.
  Separate multiple globs with `,` or `;`.
- `applyTo` absent, or not a string → **skipped** (manual-attach only).

Run with `--print-loaded-instructions` to list each discovered file and why it
was included. To include any other file, use the explicit
`--instructions PATH` flag.

Conductor reads every discovered file as raw text: it does not expand
Markdown links or `@path` imports, so a file that `CLAUDE.md` imports with
`@AGENTS.md` is included only because `AGENTS.md` is itself discovered. The
assembled instructions are persisted in checkpoints, so `conductor resume`
reuses the instructions of the original run even if the files have changed.

#### Complex Inputs

```bash
# JSON array input
conductor run workflow.yaml --input items='["item1", "item2", "item3"]'

# JSON object input
conductor run workflow.yaml --input config='{"key": "value", "count": 5}'

# Multi-line input (use quotes)
conductor run workflow.yaml --input text="Line 1
Line 2
Line 3"
```

## `conductor resume`

Resume a failed or interrupted workflow run from a saved checkpoint.

```bash
conductor resume WORKFLOW [--run-id ID] [OPTIONS]
conductor resume --from <CHECKPOINT_PATH> [OPTIONS]
```

`conductor resume workflow.yaml` selects the newest checkpoint for that
workflow across all runs. If two workers use the same workflow, pass
`--run-id ID` to select the newest checkpoint for just one run. The ID
must match exactly, including case. If nothing matches, the command fails
instead of resuming another run. This also applies to `--web-bg`.

Use [`checkpoint list --json`](#conductor-checkpoint-list) to look up IDs
and paths. To resume a specific file, pass `--from` instead of `--run-id`.

Checkpoint v2 records the ordinary Local working-directory base, so resuming
from a different directory does not change that base. Existing v1 checkpoints
do not record it: `resume` refuses them without deleting them or falling back
to an older checkpoint. To continue from v1, use the previous Conductor
version that created the checkpoint, or start a new run with `conductor run`.

For an OCI run, use `conductor resume --from <CHECKPOINT_PATH>` to select the
exact checkpoint. A positional OCI reference alone selects the latest matching
checkpoint; when combined with `--from`, it must match the selector or pin
recorded in that checkpoint. Resume (including `--web-bg`) verifies the recorded
pin and, for a composition, the exact recorded snapshot and its artifacts in
the local store. It does not refresh tags, fetch missing bundles, or switch to
the latest ready snapshot. For a standalone bundle with a missing receipt,
pull the exact manifest reference from the diagnostic, then retry the same
checkpoint. For a composition, the recorded snapshot and all its pinned
artifacts must be available locally; a new pull that selects different child
versions cannot replace them.

For an OCI resume, Conductor restores the original `--provider` override.
You can omit `--provider`; if you supply it, the value must match the
recorded override. If the original run had no override, don't pass
`--provider`, even to repeat the provider selected in the YAML. To change
the provider, start a fresh run with `conductor run`.

OCI resume also checks the environment name and digest, even without
retained workspace persistence. Without `--environment`, Conductor opens
the recorded environment document, or uses the built-in environment if none
was recorded. You can point `--environment` to an equivalent document
elsewhere, provided its resolved name and digest match the checkpoint. For a
path, the environment name is the filename without its extension. To change
the environment configuration, start a fresh run with `conductor run`.

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--from PATH` | | Explicit path to a checkpoint JSON file to resume from |
| `--run-id ID` | | Restrict checkpoint selection to this run of `WORKFLOW`. Cannot be combined with `--from`. |
| `--provider PROVIDER` | `-p` | Override provider (copilot, claude, claude-agent-sdk, hermes) |
| `--metadata KEY=VALUE` | `-m` | Workflow metadata (repeatable). Merged on top of checkpoint metadata. |
| `--environment <name\|PATH>` | | Execution environment: a name resolved via `.conductor/environments/` (project then user level) or a path to an environment document. |
| `--guidance TEXT` | | Mid-run guidance to apply to the restored context before execution resumes (repeatable) |
| `--skip-gates` | | Auto-select first option at human gates |
| `--gates <wait\|skip\|fail>` | | Gate policy for the resumed run, as for `conductor run` |
| `--exit-on-completion` | | Exit as soon as the workflow ends, as for `conductor run` |
| `--log-file <auto\|PATH>` | `-l` | Write full debug output to a file |
| `--web` | | Start a real-time web dashboard |
| `--web-bg` | | Run in background, print dashboard URL, exit |
| `--web-port PORT` | | Port for web dashboard (0 = auto-select) |
| `--no-interactive` | | Disable Esc-to-interrupt capability |

### Provider Sessions on Resume

Resuming restores every saved workflow input and step output. Provider
conversations are reused much more narrowly:

- Only an agent call that was still running when the run stopped (for
  example, stopped mid-agent, or killed while its turn was in flight) can
  continue its previous Copilot or Hermes conversation, and only once.
  Copilot tracks the session before sending the turn; Hermes can recover only
  history it has captured, so an interruption before any history is captured
  starts fresh. Every later Copilot or Hermes call, including a loop back to
  an agent with the same name, starts a new session with that agent's own
  model and settings.
- For Copilot, if the agent's working directory, model, reasoning effort or
  context tier changed since the checkpoint, the interrupted call also starts
  a new session, with a warning. Hermes instead replays captured history with
  the agent's current model and reasoning effort, without requiring the saved
  settings to match.
- In a parallel or for-each group, each unfinished member or item can use
  automatic Copilot or Hermes recovery for its own session, subject to the
  conditions above. Members that had already finished run again with new
  Copilot or Hermes sessions.
- A sub-workflow (`type: workflow`) restarts from its entry point, so its
  agents start new Copilot or Hermes sessions rather than using automatic
  recovery.
- Checkpoints written by older Conductor versions recorded sessions by agent
  name only. Those cannot be matched to a specific call, so `resume` prints one
  warning and starts those agents with new sessions. Their saved outputs are
  kept.
- Authored `session_key` continuity (`claude-agent-sdk`) is separate and is
  restored as before, including for sub-workflows.

Stopping at a human gate saves no automatic Copilot or Hermes recovery
session: every agent call before the gate had finished. Explicit Claude
`session_key` continuity remains available after the gate.

### Execution Environment on Resume

When resuming with `--environment`, Conductor resolves execution profiles
against the specified environment document or file path. For non-OCI runs,
always supply the matching `--environment` when resuming workflows that use
non-default environments or containerized backends.

Resuming also validates capability cross-checks. For `durable` or `on-failure`,
participating backends must support retained workspaces. The local and Docker
backends support retention; local agents have additional provider and runtime
ownership requirements described in the
[local retained workspace design](design/local-retained-workspace.md).

### Resume Digest-Gate

When resuming a workflow configured with retained workspace persistence,
Conductor checks the checkpoint against the current configuration before
attaching the retained workspace:

1. **Workflow Digest**: Compares the root workflow digest against recorded `resume_contract.workflow_digest`.
2. **Environment Identity**: Compares the environment name and digest against `resume_contract.environment_name` and `resume_contract.environment_digest`.
3. **Manifest Semantic Digest**: Compares the compiled manifest semantic digest against recorded `resume_contract.manifest_digest` (computed by `manifest_semantic_digest()` in `src/conductor/engine/run_manifest.py`).
4. **Bundle Digest**: When `bundle_digest` is present in `resume_contract`, compares it against the current bundle hash. If the checkpoint recorded a null bundle digest, a currently computed non-null bundle is not rejected.
5. **Workspace Policy**: Confirms that `workspace.policy` matches the active persistence policy.

#### Failure Modes and Remedies

* **Checkpoint Predates Lifecycle**: If a checkpoint was created by an older version of Conductor (lacking the `resume_contract` lifecycle block) while the current workflow defines retained workspace persistence (`durable` or `on-failure`), resume is refused.
  * *Remedy*: Run a fresh execution with `conductor run` instead of resuming from the older checkpoint.
* **Digest Mismatch**: If workflow definitions, environment settings, or manifest configuration changed since the checkpoint was written, or if a non-null recorded bundle digest differs from the current bundle, resume fails closed. Conductor reports the exact mismatch (such as `manifest_digest` or `bundle_digest`), displaying the recorded digest versus the current digest.
  * *Remedy*: Restore the matching git commit or environment configuration, or start a fresh execution with `conductor run`.
* **Missing or unconfirmed local workspace**: A missing identity or tree, an
  identity mismatch, or an active or uncertain runtime marker prevents
  attachment. Conductor doesn't recreate or restage that workspace. A
  checkpoint alone isn't proof that its former consumers stopped; don't
  override the marker to force a resume.

### Interrupted Step and Attempt Tracking

For workflows with retained workspace persistence (`durable` or `on-failure`), a
failure checkpoint records `interrupted_step` in the checkpoint file when a
current step is known. The corresponding `checkpoint_saved` event includes
`interrupted_step` under the same conditions. Periodic checkpoints and
workflows without retained workspace persistence omit it.

* **`name`**: The current step at failure; it may not have dispatched a command yet.
* **`status`**: Set to `"unknown"`, because side effects of interrupted
  external actions cannot be established from the checkpoint.
* **`attempt_id`**: The in-flight attempt identifier, or `null` if no attempt was active for that step.

For a **failure checkpoint** without `interrupted_step`, resume uses
`current_agent` as a heuristic rather than proof of an in-flight attempt.
The [restart policy](workflow-syntax.md#restart-policy-restart) defaults to
`mode: rerun`, which repeats the step or the entire interrupted group.
`mode: fail` on the step or any member refuses that failure-checkpoint
resume. It does not prevent live Resume or guidance, periodic checkpoint
recovery or another tool call from repeating work. Use idempotency keys
and reconcile external state before retrying.

### Resuming a Continue-as-New Run

For a workflow that routes to [`$continue`](workflow-syntax.md#continue-as-new),
resume restores the checkpoint's generation (it does not start a new one), its
current inputs (including carries), and the separately preserved original,
default-applied inputs used as the base for future carries. Usage and budget
state come only from the selected checkpoint; spending after that snapshot is
not recovered. A `continuation` checkpoint starts its
generation at `workflow.entry_point`. The resumed run keeps the checkpoint's run
id even when the original event log is missing (a replacement log is created
under the same id), and the dashboard replays only the checkpoint's generation
up to the checkpoint time. Recovery uses the latest successfully written
checkpoint unless `--from` selects another; external side effects after that
snapshot may repeat (at-least-once). Resource resets already performed during
an interrupted continuation boundary are not rolled back.

Attempting to continue beyond `limits.max_generations` fails without a new
failure checkpoint and deletes the run's continuation and periodic checkpoints.
Older failure checkpoints remain selectable; successful resume deletes the
selected checkpoint too, even if it is a failure checkpoint.

### Examples

```bash
# Resume latest checkpoint for a workflow
conductor resume workflow.yaml

# Resume only the latest checkpoint belonging to this run
conductor resume workflow.yaml --run-id abc123

# Resume with a specific execution environment
conductor resume workflow.yaml --environment demo

# Resume from an explicit checkpoint file
conductor resume --from ~/.conductor/checkpoints/workflow-20260922-120000.json

# Resume with mid-run guidance
conductor resume workflow.yaml --guidance "Use Python 3.12 syntax"
```

### Direct engine callers

The `WorkflowEngine` constructor accepts `config`, an optional `provider` or
`registry`, and a file-backed `workflow_path` for bundle collection. Call
`await engine.run(inputs)` for a fresh run.

For retained resume, construct the engine with
`run_context=RunContext(run_id=checkpoint.run_id)`, the file-backed
`workflow_path`, and an `execution_environment` whose name and digest match
the checkpoint's resume contract. `resume()` does not adopt the checkpoint's
run ID. Set these constructor arguments before restoring the context and
limits. With the config, checkpoint, workflow path, matching resolved
environment, and provider registry already loaded, use this sequence inside
the caller's async code:

```python
from conductor.engine.context import WorkflowContext
from conductor.engine.limits import LimitEnforcer
from conductor.engine.workflow import RunContext, WorkflowEngine

engine = WorkflowEngine(
    config,
    registry=registry,
    workflow_path=workflow_path,
    execution_environment=execution_environment,
    run_context=RunContext(run_id=checkpoint.run_id),
)
engine.set_context(WorkflowContext.from_dict(checkpoint.context))
engine.set_limits(
    LimitEnforcer.from_dict(
        checkpoint.limits,
        timeout_seconds=config.workflow.limits.timeout_seconds,
        budget_usd=config.workflow.limits.budget_usd,
        budget_mode=config.workflow.limits.budget_mode,
    )
)
engine.restore_accounting(checkpoint.accounting)
await engine.resume(checkpoint.current_agent, checkpoint=checkpoint)
```

The timeout and budget arguments to `LimitEnforcer.from_dict()` are required
and come from the current workflow configuration.

`engine.restore_accounting()` restores the cumulative usage and budget state of
a [continue-as-new](workflow-syntax.md#continue-as-new) checkpoint, and is a
no-op for checkpoints without an `accounting` block. Call it before seeding any
dashboard or executing; `resume(..., checkpoint=checkpoint)` restores it
itself when the caller has not already done so.

The root engine coordinates targeted release before finalizing its
lease. An injected provider is not globally closed by that release; its caller
owns the provider's eventual `close()`.

A caller that directly owns backend resources must preserve the original
backend-issued `WorkspaceLease`, not reconstruct it from a checkpoint's
serializable `WorkspaceIdentity`. The targeted hooks
`await provider.release_workspace(workspace_root)` and
`await registry.release_workspace(workspace_root)` don't replace the native
process and owner barrier. `LocalRunnerBackend.confirm_workspace_released(lease)`
accepts that existing proof. Its `finalize_run(lease, outcome, *, retain=False)`
also uses the original lease. See
the [ownership and shutdown contract](design/local-retained-workspace.md#ownership-and-shutdown)
before using these lower-level methods.

The direct caller owns its event loop. The engine doesn't cancel unrelated
tasks or close that loop. After unconfirmed cleanup the engine returns within
its managed deadline on a responsive loop, but uncertain Python owners may
remain. The synchronous CLI owns its loop and, on quarantine, uses one
additional 30-second episode for tasks, async generators, and the default
executor together. Neither path guarantees a hard process exit if Python or C
code blocks the loop, or if threads or interpreter shutdown hooks remain.

## `conductor status`

List background workflows launched with `--web-bg`, without stopping any of
them — plus a handful of recently-completed runs (their terminal status,
when they ended, duration, tokens/cost, and error type for a failure).

```bash
conductor status [OPTIONS]
```

### Options

| Option | Description |
|--------|-------------|
| `--json` | Emit machine-readable output instead of a table |
| `--live` | List only currently-running workflows (the pre-completed-runs scope) |

### Why This Exists

`conductor stop` with no arguments also lists running workflows — but it *stops* one when exactly one is running, so the natural "what's running?" reflex is destructive precisely when there is a single run to lose. `conductor status` never terminates anything.

It is also read-only on disk: unlike `stop`, it never removes a run record, so a run stays discoverable even if its liveness cannot be confirmed at that moment. That read-only guarantee extends to the completed-runs section below: listing a recently-completed run never removes its terminal record either.

The dashboard URL is included because there is otherwise no supported way to recover it once the launching terminal is gone. The table renders `Started` to minute precision in UTC, and the dashboard URL wraps onto a second line rather than being cropped on a narrow terminal. `--json` reports the exact recorded `started_at` value regardless.

> **Contract change:** this command used to mean "runs alive right now."
> It now also lists recently-completed runs in a second section below the
> live one. Pass `--live` to restore the exact previous scope (no
> completed-runs section, and `--json`'s payload has no `completed` key at
> all — see below).

### `--json` Payload

```json
{
  "running": [
    {
      "pid": 12345,
      "port": 8080,
      "workflow": "my-workflow.yaml",
      "run_id": "a1b2c3d4",
      "started_at": "2026-03-03T12:00:00+00:00",
      "stderr_log": "/tmp/conductor/conductor-my-workflow-20260303-120000-a1b2c3d4.bg.stderr.log",
      "stdout_log": "/tmp/conductor/conductor-my-workflow-20260303-120000-a1b2c3d4.bg.stdout.log",
      "url": "http://127.0.0.1:8080"
    }
  ],
  "completed": [
    {
      "run_id": "b2c3d4e5",
      "workflow": "/tmp/other-workflow.yaml",
      "status": "completed",
      "started_at": "2026-03-03T12:00:00+00:00",
      "ended_at": "2026-03-03T12:05:00+00:00",
      "duration_seconds": 300.0,
      "total_tokens": 1234,
      "total_cost_usd": 0.05,
      "billing": {"state": "subscription", "breakdown": {"subscription": 2}},
      "error_type": null,
      "error_message": null,
      "event_log": "/tmp/conductor/conductor-other-workflow-20260303-120000-b2c3d4e5.events.jsonl"
    }
  ]
}
```

`billing` describes the executions behind `total_cost_usd`: `state` is one of
`metered_api`, `subscription`, `unknown` or `mixed`, and `breakdown` counts
executions per source (`subscription`, `metered_api`, `unknown`, and `unstated`
for a provider that reports nothing). It is `null` when no execution stated a
billing source (older records, providers that report nothing). In the table
view the cost cell carries the label, for example `~$0.05 (API-equivalent
estimate)`; a cost is an estimate from token counts, not an invoice.

`run_id` is the join key to the run's events JSONL
(`conductor-<name>-<ts>-<run_id>.events.jsonl` under `$TMPDIR/conductor/`);
`stderr_log`/`stdout_log` are the paths to the child's captured console
output (see [Debugging background launches](#debugging-background-launches)).
All three are `null` — never `""` — for a PID file written before this field
existed. A resumed run whose checkpoint carried no usable run id still gets
a freshly-minted `run_id` (and matching log paths), not `null`.

The `running` array is **unchanged** from before this command listed
completed runs — a script reading `payload["running"]` is unaffected by the
addition of `completed`, which is purely additive. Each `completed` entry's
`status` is `"completed"` or `"failed"` (the same vocabulary `conductor
fleet list` and the Fleet Manager TUI's History screen use); `error_type`/
`error_message` are `null` on success. Passing `--live` emits
`{"running": [...]}` only, with no `completed` key at all — byte-identical
to this command's payload before completed runs were added.

### Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Listed successfully, including when nothing is running |

### Examples

```bash
# What is running right now, plus recently-completed runs
conductor status

# Machine-readable, for scripts
conductor status --json

# Only what's running right now (the pre-completed-runs scope)
conductor status --live
```

## `conductor stop`

Stop running workflow processes — foreground, foreground+web, or background
(`--web-bg`). Discovers every run via its Fleet Manager run record
(`~/.conductor/runs/`, keyed by run ID), not just `--web-bg` processes.

```bash
conductor stop [OPTIONS]
```

### Options

| Option | Description |
|--------|-------------|
| `--port PORT` | Stop the workflow whose dashboard is on this specific port |
| `--run-id RUN_ID` | Stop the workflow with this run ID (the only selector that can target a foreground run, which has no dashboard port) |
| `--all` | Stop all *other* running conductor workflows (see Self-Exclusion) |
| `--allow-self` | Include the run this command is executing inside (refused by default) |
| `--yes`, `-y` | Skip the confirmation prompt when stopping a foreground run |
| `--force` | Proceed when the run's identity cannot be confirmed (see [Identity and `--force`](#identity-and---force)) |
| `--json` | Emit a machine-readable result per workflow on stdout instead of prose |

With no options, `conductor stop` lists running workflows. If exactly one is found, it stops automatically. If multiple are running, it prints the list and asks you to specify `--run-id`, `--port`, or `--all`. That listing shares its rendering with `conductor status`, so `Started` is shown at the same minute precision in UTC.

### Exit Codes

| Code | Meaning |
|------|---------|
| `0` | Every targeted workflow is confirmed stopped, or was already gone — including a self-only refusal (see Self-Exclusion) |
| `1` | `--port`/`--run-id` matched no running workflow, the target was ambiguous, or the selector matched only your own run |
| `2` | At least one workflow survived, or could not be confirmed stopped |

Exit `2` is deliberately not a synonym for failure to signal — it means Conductor could not *prove* the process is gone. A run that ignored every rung and a run whose liveness could not be probed both land here, because both leave you with something you should look at by hand.

Listing without stopping anything (the ambiguous case) is exit `1`, not `0`: it is a failure to act, and must not report success to a script.

### Foreground confirmation

Stopping a **foreground** run (no dashboard, or a dashboard started without
`--web-bg`) requires confirmation, because — unlike a `--web-bg` process,
where the dashboard's Stop/Kill controls checkpoint before terminating — a
plain `SIGTERM` discards in-flight progress unless
[periodic checkpoints](workflow-syntax.md#periodic-checkpoints) are enabled
for that run. The prompt names every foreground run in scope and reports,
per run, whether a periodic checkpoint was actually found for it. `--all`
over a mixed fleet prompts **once**, naming all the foreground runs it would
stop; a background-only fleet is never prompted.

Use `--yes`/`-y` to skip the prompt (e.g. in scripts or CI). If stdin is not
a terminal and `--yes` was not passed, `conductor stop` refuses to
proceed — printing the runs it would have stopped and exiting non-zero —
rather than silently defaulting to "yes".

A pre-upgrade, legacy port-keyed `.pid` record (written by versions of
Conductor before the Fleet Manager run-record system) is always treated as
a background run and never triggers this prompt.

### How It Works

Every `conductor run` (and `resume`) writes a run record to
`~/.conductor/runs/<run_id>.json` describing its mode (`fg`, `fg-web`, or
`bg`), PID, workflow path, and (for a run with a dashboard) port. Records are
written atomically, so a concurrent `stop` can never read a half-written one,
and they are removed automatically when a workflow completes normally.

`stop` reads these records, escalates until the target is confirmed gone (a
graceful cancel via the dashboard, which lets the run checkpoint, then a
platform signal, then forceful termination), and only removes a run record
once its process is confirmed dead — so a workflow that survives stays
discoverable instead of becoming an untracked orphan. On Windows there is no
`SIGKILL` equivalent, so a still-running process is reported as such rather
than declared stopped.

A handful of pre-upgrade port-keyed `.pid` files may still exist under the
same directory; they are read and cleaned up the same way, so a background
run started before upgrading stays stoppable.

> **Windows note:** `CTRL_BREAK_EVENT` is delivered via
> `GenerateConsoleCtrlEvent`, which only reaches process groups attached to
> the *sending* process's own console. A `conductor stop` invoked from a
> different console window cannot reach a foreground `conductor run` (or a
> `--web-bg` child, which is spawned in its own detached process group) in
> another console.

The escalation ladder, confirming each rung before moving to the next:

1. **Ask the dashboard to cancel** (`POST /api/kill`) — the graceful rung, which lets the run write a checkpoint so you can `conductor resume` later.
2. **Send a platform signal** — `SIGTERM` on POSIX, `CTRL_BREAK_EVENT` on Windows.
3. **Force-terminate** — `SIGKILL` / `TerminateProcess`.

### Identity and `--force`

Between a run record being written and `stop` reading it, the OS may have recycled that PID onto an unrelated process. Every PID-directed rung is therefore gated on the dashboard confirming its own PID first. Three outcomes:

| Identity | Meaning | Behavior |
|----------|---------|----------|
| **confirmed** | The dashboard reports the PID we recorded | Proceed |
| **unconfirmed** | The dashboard could not be reached, or is too old to report a PID | Refuse, unless `--force` |
| **mismatched** | The dashboard reports a *different* PID | Refuse — `--force` does **not** override this |

`--force` overrides *uncertainty* only. A positive mismatch means the PID demonstrably belongs to something else, so signalling it would be signalling a stranger; no flag lifts that.

`--force` has one further effect. If a run's liveness cannot be probed at all, its entry would otherwise be permanent — bare `stop` stays ambiguous and `stop --all` exits `2` forever, which wedges CI teardown ([#166](https://github.com/microsoft/conductor/issues/166)). `--force` clears such an entry, printing a warning: if that process is still alive it is now untracked and must be stopped by hand. This is deliberately narrow, and does not fire for a mismatch or for a process demonstrably still alive.

The web dashboard also exposes these run-time controls:

- **Stop** (`POST /api/stop`) interrupts the current agent and pauses it, then
  offers **Resume** (re-run the agent) or **Kill**. If clicked during the brief
  startup window before the engine is ready, the Stop is queued and honored as
  soon as the engine binds its interrupt event (rather than hard-cancelling).
  This and **Kill** always preserve progress.
- **Kill** (`POST /api/kill`) stops the workflow entirely. A best-effort
  checkpoint is written so you can `conductor resume` later, and the dashboard
  shows a **"Workflow Stopped"** banner with the checkpoint path (or a clear
  explanation if no checkpoint could be saved).
- **Guide** sends mid-run guidance text (`POST /api/guidance`) to the running
  workflow — applied at the next step boundary, or immediately if an agent is
  currently paused (in which case it resumes with the guidance applied).
  Unlike Stop/Kill, this does not pause or terminate anything — it corrects
  the run's course without interrupting it. See
  [`conductor guide`](#conductor-guide) below for the CLI equivalent.

### Self-Exclusion

`conductor stop` never targets the run it is executing inside by default — an
agent smoke-testing this command must not terminate its own workflow (issue
#399). This matters because nothing about a PID-file entry says "this is the
workflow driving you" — an agent's `bash` tool, and any `conductor stop` it
spawns, sits inside that very run's process tree, so a naive `stop` treats it
as fair game just like any other run.

The caller's own run is identified by three signals, tried in order (first
match wins):

1. **`CONDUCTOR_RUN_ID` / `CONDUCTOR_SELF_RUN_ID`** — selects nonempty
   `CONDUCTOR_RUN_ID` first, otherwise `CONDUCTOR_SELF_RUN_ID`, and compares
   only that value with the record's `run_id` (case-insensitively, since a
   manually-exported env var could differ in case from the minted lowercase
   id). `CONDUCTOR_SELF_RUN_ID`
   is exported by *every* run, foreground or background, into its own
   environment and inherited by its descendants, including a spawned
   `conductor stop`. This is the normal signal, and it is what lets a
   foreground run — which has no port for signal 2 and no `/proc` for
   signal 3 on Windows or macOS — recognise itself. `CONDUCTOR_RUN_ID` is
   honoured for compatibility with legacy or explicitly supplied environments: a
   `--web-bg` child receives it from the launcher but removes it at startup,
   so its descendants don't inherit it.
2. **`CONDUCTOR_WEB_BG=1` + `CONDUCTOR_WEB_PORT`** matching the entry's port —
   a compatibility signal used only for records written before `run_id`
   existed (empty `run_id`), in legacy or explicitly supplied environments.
   Like `CONDUCTOR_RUN_ID`, these are removed by the background process at startup.
3. **Process ancestry** — a `/proc/<pid>/status` `PPid:` walk plus a session-id
   check, so any descendant of the background process (however it was
   re-parented) still resolves to it.

Effects:

- `conductor stop` (no flags) and `conductor stop --all` never stop your own
  run; `--all` means "stop all *other* runs." If only your own run is alive,
  both print a refusal and exit `0` (nothing was requested by name and
  nothing failed).
- `conductor stop --port <your own port>` is refused and exits `1`, naming
  `--allow-self` as the remedy — here a specific target was named and
  declined.
- `conductor stop --allow-self [...]` restores the pre-#399 targeting exactly
  (same processes, same counts), but now prints a yellow warning when the run
  being stopped is your own.

**Windows caveat**: process ancestry (signal 3) is POSIX-only. On Windows,
self-identification relies on the env vars — normally `CONDUCTOR_SELF_RUN_ID`,
with nonempty `CONDUCTOR_RUN_ID` taking precedence and
`CONDUCTOR_WEB_BG`+`CONDUCTOR_WEB_PORT` supporting records without an id in
legacy or explicitly supplied environments — so an agent whose tool runner strips
`CONDUCTOR_*` env vars before spawning its shell is still exposed.

See [`conductor status`](#conductor-status) for a non-destructive way to see
the full list of running workflows, including your own.

### Examples

```bash
# Stop the only running workflow
conductor stop

# Stop a specific workflow by dashboard port
conductor stop --port 8080

# Stop a specific workflow by run ID (works even with no dashboard)
conductor stop --run-id a1b2c3d4

# Stop all other running workflows, confirming once if any are foreground
conductor stop --all

# Include the run this command is executing inside
conductor stop --allow-self --port 8080

# Stop all running workflows non-interactively (e.g. in a script)
conductor stop --all --yes
```

## `conductor fleet`

Monitor and manage the fleet of running Conductor workflows. With no
subcommand, launches the interactive Textual TUI — see
[`docs/fleet.md`](fleet.md) for the full guide to its screens, key
bindings, and status vocabulary.

```bash
conductor fleet
```

The TUI requires the `tui` extra. The install command depends on how
Conductor itself was installed, so the bare invocation prints the one that
works on your machine rather than guessing:

| How you installed | Command |
| --- | --- |
| The install script | `uv tool install --force 'conductor-cli[tui] @ git+https://github.com/microsoft/conductor.git@v<version>'` |
| A source checkout (`uv sync`) | `uv sync --extra tui` |
| Anything else — a wheel, `pip`/`pipx` from git, a system package | `pip install 'conductor-cli[tui]'` (with the git URL appended when there is one) |

`conductor-cli` is not on PyPI, so the `pip` form resolves only where pip
can already see an installed `conductor-cli` — never inside the uv tool venv
the install script creates. Without the extra, the bare invocation prints the
resolved command and exits non-zero rather than raising an `ImportError`
traceback:

```bash
$ conductor fleet
Error: the interactive fleet manager requires the 'tui' extra.
Install with: uv tool install --force 'conductor-cli[tui] @ git+https://github.com/microsoft/conductor.git@v<version>'
```

The suggested command pins the running version and includes any extras
already installed, since `uv tool install --force` replaces the tool's
entire requirement set. `conductor update` and the install scripts preserve
them for the same reason — see
[Updating](../README.md#updating).

`conductor fleet list` and `conductor fleet prune` (below) need nothing
beyond a normal Conductor install — only the bare, no-subcommand
invocation needs `textual`.

### Examples

```bash
# Launch the interactive TUI
conductor fleet
```

## `conductor fleet list`

List every live Conductor run — foreground, foreground+web, or
`--web-bg` — plus recently-completed ones, as a non-interactive Rich table.
Discovers live runs the same way `conductor stop` does, via the Fleet
Manager run record (`~/.conductor/runs/`), so foreground runs show up here
too, not just `--web-bg` ones. This is core functionality with no optional
dependency — unlike the interactive `conductor fleet` TUI above, which
requires the `tui` extra.

```bash
conductor fleet list [OPTIONS]
```

### Options

| Option | Description |
|--------|-------------|
| `--live` | List only currently-running workflows (the pre-completed-runs scope) |
| `--all-passes` | List every retained pass of every `conductor service` monitor individually |
| `--monitor NAME` | List only this service monitor's passes, one row per pass |

Runs launched by a [`conductor service`](service.md) monitor are grouped by
default into one row per monitor, showing its newest pass's status and how
many passes are listed; ordinary runs are never grouped. With `--all-passes`
or `--monitor`, the table gains `Monitor` and `Due` columns (the scheduled
occurrence a pass ran for, marked `(missed)` for a recovery pass). Listing
never modifies or prunes a record.

Each row shows the workflow name, mode (`fg`, `fg-web`, or `bg` for a live
run, `—` for a completed one), status, PID, dashboard port (`—` for a
foreground run with no dashboard, or a completed one), and start time. A
live row's status is the coarse `running` (a live run can still be blocked
at a human gate; use the TUI or `--web` for the finer-grained status); a
completed row carries its real terminal status, `completed` or `failed`.
The completed set is bounded by `[fleet.retention].keep_last`, applied to
each service monitor and to ordinary runs separately (see
[`~/.conductor/config.toml`](configuration.md#machine-wide-settings-conductorconfigtoml)).
When there is nothing to show, it prints a dim "No runs found." line and
exits `0` — an empty fleet is a normal state, not an error.

> **Contract change:** this command used to mean "runs alive right now." It
> now also lists recently-completed runs. Pass `--live` to restore the
> exact previous scope.

### Examples

```bash
# List every live run, plus recently-completed ones
conductor fleet list

# Only what's running right now (the pre-completed-runs scope)
conductor fleet list --live

# Every pass of one scheduled monitor
conductor fleet list --monitor nightly-triage
```

## `conductor fleet prune`

Prune old event logs under `$TMPDIR/conductor/`, keeping only the
most-recent `keep_last` runs of each bucket: every `conductor service`
monitor keeps its own `keep_last` passes and ordinary runs keep their own
`keep_last`, so a busy monitor never prunes ordinary runs (see
[`~/.conductor/config.toml`](configuration.md#machine-wide-settings-conductorconfigtoml)'s
`[fleet.retention]` table). This is the explicit manual entry point for
retention and always works — regardless of whether the opportunistic
startup sweep is enabled via `[fleet.retention].enabled`.

```bash
conductor fleet prune [OPTIONS]
```

### Options

| Option | Description |
|--------|-------------|
| `--keep-last N` | Number of most-recent runs to retain per service monitor and for ordinary runs, overriding `[fleet.retention].keep_last` from the settings file for this invocation only |
| `--dry-run` | List what would be pruned without deleting anything |

Never deletes the `checkpoints/` subdirectory or anything belonging to a
live (or currently-resuming) run. A run's event logs (a resumed run can have
several), `.bg.stderr.log` / `.bg.stdout.log` companions and terminal record
count as one run and are kept or pruned together; a terminal record whose
event log is already gone spends from the same bucket's allowance.

> **Warning:** pruning an event log makes that run's history unavailable to
> `conductor replay` — `replay` reads the JSONL event log
> directly, so once it's deleted there is nothing left to replay.

With no `--keep-last`, the configured value from
`~/.conductor/config.toml` is used (`200` if the file doesn't set one). A
malformed settings file is reported as an error and exits non-zero in this
case; passing `--keep-last` explicitly bypasses the settings file entirely,
so a broken `config.toml` never blocks a manual override.

### Examples

```bash
# Prune using the configured (or default) keep_last
conductor fleet prune

# Preview what would be pruned without deleting anything
conductor fleet prune --dry-run

# Override keep_last for this invocation only
conductor fleet prune --keep-last 50
```

## `conductor service`

Keep monitor workflows running in the background under a per-user
supervisor (launchd on macOS, a systemd user unit on Linux, a Task Scheduler
logon task on Windows). Monitors are declared in
`$CONDUCTOR_HOME/service.yaml`. A long-lived monitor gets exactly one
`--web-bg` run, which is restarted with capped exponential backoff when it
ends; a monitor with a `schedule` instead gets a fresh single-pass run at each
occurrence of its duration or cron schedule. The configuration reference,
scheduling, restart and backoff semantics, path rules and platform notes are
in [`docs/service.md`](service.md).

Scheduled monitors need the optional `service` extra (`croniter`, `tzlocal`);
long-lived monitors do not. Without it, `validate` and `install` refuse a
configuration with a `schedule` and print the install command for this
installation, in the same form as `conductor fleet`'s `tui` hint (for example
`uv tool install --force 'conductor-cli[tui,service] @ git+https://github.com/microsoft/conductor.git@v<version>'`,
`uv sync --inexact --extra service`, or
`/path/to/conductor/python -m pip install 'conductor-cli[service]'`), and a
running supervisor reports each such monitor as an `error`. See
[The `service` extra](service.md#the-service-extra).
Manual forced tool installation must include all existing extras and retain
the recorded source. Pip commands must use Conductor's interpreter and,
for URL installs, the recorded source in the requirement; the detected hint
includes these safeguards.

```bash
conductor service COMMAND [OPTIONS]
```

| Command | Description |
|---------|-------------|
| `install [--force]` | Create `service.yaml` if it is missing (never overwritten), validate it, register the supervisor and start it. `--force` replaces a registration that supervises a different Conductor home. |
| `status [--json]` | Read-only view of the service manager, the supervisor heartbeat, configuration errors, and each monitor's run, uptime, dashboard, failures, backoff and pending launches. A scheduled monitor's status is `idle`, `running`, `queued`, `backoff`, `pending`, `degraded` or `stop-unconfirmed`, with its next occurrence, last success, last outcome and error, skipped occurrences and pass timeout (`--json`: the monitor's `scheduled` object and `health`). A paused monitor shows `paused` (its live run, if any, is still listed) and its held pass or backoff; `--json` adds `paused`, `paused_at` and `retry_at` to every monitor, and `paused`, `paused_at` and `queued.manual` to `scheduled`. Never prunes records. |
| `validate [PATH]` | Check a service configuration offline; nothing is launched or fetched. |
| `trigger NAME [--json]` | Run one pass of a scheduled monitor now, through the running supervisor, without changing its cadence; bypasses restart backoff once. While a pass runs, `overlap: skip` refuses it and `overlap: queue` queues one follow-up. |
| `pause NAME [--json]` | Stop launching the monitor until resumed (persists across restarts). Its run keeps going, its `pass_timeout` still applies, and its owed pass and backoff deadline are kept; occurrences while paused are discarded. |
| `resume NAME [--json]` | Let a paused monitor launch again. Does not start a pass by itself: an owed pass runs once its backoff has elapsed (immediately if it elapsed while paused), except a queued manual pass keeps its one-time backoff bypass. With nothing owed, wait for the next occurrence. |
| `stop` | Stop and persistently disable the supervisor. Monitor runs keep running. |
| `start` | Re-enable and start the supervisor. |
| `uninstall [--stop-runs] [--force]` | Remove the registration. `--stop-runs` waits for the supervisor to exit, then stops every run the service launched. Configuration, state and logs are kept. |
| `run [--once]` | Run the supervisor in the foreground; `--once` reconciles once (honoring pauses) and exits. |

Runs launched by the service are ordinary background runs: they appear in
`conductor status` and the Fleet TUI and carry the metadata
`conductor_service=true`, `conductor_service_monitor` and
`conductor_service_spec`; a scheduled pass also carries
`conductor_service_due_at` and `conductor_service_missed`. Stopping a
long-lived monitor's run with `conductor stop` normally causes a restart;
pause the monitor first (`conductor service pause NAME`), disable it, or stop
the service to keep it stopped.

`trigger`, `pause` and `resume` need a running supervisor for the same
`CONDUCTOR_HOME`; they never edit `service.yaml` or the state file
themselves. They exit `0` for a launched or queued pass and for a stored (or
already in effect) pause or resume, and `1` when the request was refused, the
launch failed, or its outcome is unknown. `--json` prints one object with
`ok`, `action`, `monitor`, `request_id`, `outcome`, `run_id`, `code`,
`message` and `executed` (an outcome classification, not a mutation indicator:
`false` for refusal, `null` when unknown, `true` otherwise). A refused manual
pass is not executable, but ordinary reconciliation may still have side effects.
A request not taken within 30 seconds is reported as `admission_timeout` and
not executed only after confirmed withdrawal; failed withdrawal leaves the
outcome uncertain and may be `indeterminate`. One taken but unanswered within
180 seconds is `indeterminate`. A timeout does not cancel a claimed request:
it may have executed or may still execute. Current status alone never establishes
retry safety. The full rules
(queueing, backoff, held work, timeouts and error codes) are in
[Pausing, resuming and triggering](service.md#pausing-resuming-and-triggering).

`status` is a reporting command, not a health probe: it exits `0` when it
produces a report, even if the service is unhealthy. Automation should inspect
`--json` fields such as `manager`, `supervisor`, `config_error`,
`discovery_error`, `problems`, `unknown_runs` and per-monitor status/errors.

`run` exits `0` on success, `1` when a `--once` pass could not read its
evidence, `2` for an invalid configuration and `3` when another supervisor
holds the lock for the same Conductor home. A successful `--once` means the
reconciliation pass completed, not that every monitor is running or ready.
The other commands exit `1` on command errors.

Edits reload between passes; a slow launch or stop can delay reloads and
heartbeats. A stale heartbeat can mean a stopped, stalled or busy supervisor.

The install scripts (and `conductor update --apply`) stop the registered
service before upgrading and re-register it with the new environment
afterwards: a previously enabled registration is restarted even if inactive,
while one disabled through `conductor service stop` is refreshed with
`install --no-start` and stays disabled. A failed upgrade restores the
saved registration after confirmed shutdown; snapshots are retained when
recovery is incomplete. Run the installer with the service's `CONDUCTOR_HOME`;
a registration for another home is refused, even with `--force`. On Windows,
`update --apply` finishes asynchronously in its own window. Upgrades that
bypass the installers need `conductor service stop`, the upgrade, then
`conductor service install`. Stopping the service leaves runs alive, but the
installer may terminate them. Only surviving runs are adopted; terminated runs
restart according to policy. See [docs/service.md](service.md#upgrading-conductor).

### Examples

```bash
conductor service install
conductor service install --no-start
conductor service status
conductor service validate ~/.conductor/service.yaml
conductor service trigger nightly-report
conductor service pause pr-watcher --json
conductor service resume pr-watcher
conductor service stop
conductor service uninstall --stop-runs
```

## `conductor gate respond`

Resolve a parked `human_gate` step from the command line without opening a browser. Sends a gate response to a running workflow's web dashboard via HTTP — useful for SSH sessions or headless environments where the dashboard UI is unreachable.

```bash
conductor gate respond [OPTIONS]
```

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--port PORT` | `-p` | Dashboard port of the running workflow (**required**) |
| `--choice VALUE` | `-c` | Selected gate option value (**required**) |
| `--agent NAME` | `-a` | Gate agent name (auto-discovered via `/api/gate-status` when omitted) |
| `--input TEXT` | | Additional free-text input for the gate response |
| `--prompt-id ID` | | Exact gate presentation to answer when multiple gates are open |
| `--token SECRET` | | Auth token (also reads from `CONDUCTOR_GATE_TOKEN` env var) |

### Authentication

Every request requires a valid token (issue #397): a per-run token is minted
automatically for every dashboard, so the protected configuration is the
default rather than something you must opt into. Requests without a
matching token are rejected with HTTP 403. The token is resolved in this
order:

1. `--token SECRET`
2. the `CONDUCTOR_GATE_TOKEN` environment variable
3. the per-run token file at `~/.conductor/runs/dashboard-<port>.token`
   (written with mode `0600` on POSIX by the dashboard on startup, removed
   on shutdown; on Windows the mode bits are not honoured, so the file's
   protection comes from the inherited ACL of its parent directory
   (`%USERPROFILE%\.conductor\runs` by default) rather than per-owner
   permission bits), auto-discovered by port so most invocations need
   neither flag nor env var

The first source found wins; a later source in the list is never consulted
once an earlier one supplies a value.

### Auto-Discovery

The command queries `GET /api/gate-status` before sending a response. With one
open gate, the existing auto-discovery behavior is unchanged. With several
open gates:

- `--prompt-id` selects exactly that presentation; `--agent` must match it if
  supplied.
- Otherwise `--agent` may select a gate only when exactly one open gate has
  that name.
- If no gate matches, the command reports that specifically; if several
  match, it reports an ambiguous selection. Either case sends nothing, exits
  1, and lists each open gate's sub-workflow path, agent name, and `prompt_id`.

The selected `prompt_id` is sent with the response. A `questions` step (or a
gate reached again through a loop-back) may present several prompts under one
name, and concurrent sub-workflows may expose several at once, so the token
prevents an answer from landing on a different prompt. If the run has moved
on, the response is refused rather than applied to a later prompt.

An older server without the `gates` array remains supported: the command uses
the legacy top-level gate fields as a single open gate. If status discovery
fails, the command exits 1 with the original error and retry guidance and
does not send a response.

### Gate timeouts

A gate whose author configured a [timeout](workflow-syntax.md#gate-timeouts)
reports its deadline: `gate respond` prints the remaining time, and
`/api/gate-status` returns `deadline` (Unix seconds), a freshly computed
`remaining_seconds` and the declared `timeout` fallback.

- Only a **complete** response received before the deadline counts: the
  choice together with any `--input` its option asks for. A timed choice that
  needs text but has no `--input` is rejected (HTTP 422).
- A response arriving at or after the deadline, for a prompt that has already
  been answered, or for a prompt that is no longer open is refused (HTTP 409)
  and the command exits 1 with the reason. Nothing is applied.
- There is no snooze or extend action: the deadline cannot be moved.
- `conductor resume` keeps the original deadline when the checkpoint was taken
  while the gate waited, and applies the fallback immediately if it has
  passed. See [workflow syntax](workflow-syntax.md#gate-timeouts).

### Examples

```bash
# Resolve the only waiting gate (agent auto-discovered)
conductor gate respond --port 8080 --choice approve

# Resolve a specific named gate
conductor gate respond -p 8080 -c reject --agent review-gate

# Resolve an exact presentation among concurrent gates
conductor gate respond -p 8080 -c approve --prompt-id review-gate:abc123

# Pass additional free-text input
conductor gate respond -p 8080 -c approve --input "Looks good, ship it"

# Provide auth token via flag
conductor gate respond -p 8080 -c approve --token my-secret

# Provide auth token via environment variable
CONDUCTOR_GATE_TOKEN=my-secret conductor gate respond -p 8080 -c approve
```

> **Deprecated alias:** `conductor gate-respond` still works but prints a
> deprecation warning and will be removed in a future release. Use
> `conductor gate respond` instead.

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Gate resolved successfully |
| 1 | Connection error, auth failure, validation error, no gate waiting, or the response was refused (already answered, stale prompt, or past the gate's deadline) |

## `conductor guide`

Send mid-run guidance text to a workflow running with `--web` or `--web-bg`,
without stopping it first. Useful for correcting course from an SSH session
or any headless environment where the dashboard UI is unreachable.

The guidance is applied at the next step boundary (before the next agent,
parallel group, for-each group, script, set, or wait step), or immediately if
an agent is currently paused (a dashboard **Stop**, or an Esc/Ctrl+G TTY
interrupt) — in which case the agent resumes with the guidance applied.

In a [continue-as-new](workflow-syntax.md#continue-as-new) run, applied
guidance lasts only for the current generation. Guidance submitted but not yet
applied when the run continues is applied at the next generation's first step
boundary. Put durable instructions in `workflow.instructions` or carried inputs.

```bash
conductor guide [OPTIONS]
```

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--text TEXT` | `-t` | Guidance text to send to the running workflow (**required**) |
| `--port PORT` | `-p` | Dashboard port of the running workflow (auto-discovered via `~/.conductor/runs/` if omitted) |
| `--token SECRET` | | Auth token (also reads from `CONDUCTOR_GATE_TOKEN` env var) |

### Auto-Discovery

When `--port` is omitted, `conductor guide` scans `~/.conductor/runs/` for
running background workflows (the same read-only mechanism `conductor
status` uses). If exactly one is running, its port is used automatically. If
none are running, or more than one is, the command prints the list and exits
with code 1.

### Authentication

Same token precedence and auto-discovery as `conductor gate respond`: `--token` >
`CONDUCTOR_GATE_TOKEN` > the per-run token file in `~/.conductor/runs/`.

### Examples

```bash
# Auto-discover the running workflow's port
conductor guide --text "Prefer Python 3.12 examples"

# Target a specific dashboard port
conductor guide --port 8080 --text "Skip the benchmark step"

# Provide auth token via flag or environment variable
conductor guide --text "Use the staging endpoint" --token my-secret
CONDUCTOR_GATE_TOKEN=my-secret conductor guide --text "Use the staging endpoint"
```

### Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Guidance accepted |
| 1 | Connection error, auth failure, validation error, no workflow running, or the workflow has already completed |

## `conductor checkpoint list`

List saved workflow checkpoints (failure, periodic, and continuation), newest first. Each row shows the workflow name, timestamp, trigger, the agent that was running (or about to run), the error type for failure checkpoints, and the checkpoint file path. For a [continue-as-new](workflow-syntax.md#continue-as-new) run past its first generation, the Trigger column includes the generation, for example `continuation (gen 3)` or `failure (gen 3)`.

```bash
conductor checkpoint list [WORKFLOW] [--run-id ID] [--json]
```

### Arguments

| Argument | Description |
|----------|-------------|
| `WORKFLOW` | Optional workflow YAML path; filters the list to that workflow only |

### Options

`--run-id ID` filters by exact, case-sensitive run ID, with or without a
workflow path. Checkpoints without an ID never match this filter.

`--json` writes an array to stdout, newest first, or `[]` if nothing matches.
Each entry includes `workflow` (absolute path or pinned OCI reference),
`run_id` (`null` if absent), `created_at`, `trigger`, `generation`,
`current_agent`, `error_type`, and `file_path`. Use `file_path` with
`resume --from` to select that exact checkpoint. A listing can include
legacy v1 checkpoints that `resume` cannot execute.

### Examples

```bash
# List all checkpoints across every workflow
conductor checkpoint list

# List checkpoints for a single workflow
conductor checkpoint list workflow.yaml

# Read checkpoint metadata for one run without parsing the table
conductor checkpoint list workflow.yaml --run-id abc123 --json
```

Resume a failed run from its latest checkpoint with `conductor resume`. Pass
`--guidance "correction text"` (repeatable) to apply mid-run guidance to the
restored context before the resumed agent runs — see
[Mid-run guidance](#conductor-guide) above.

> **Deprecated alias:** `conductor checkpoints` still works but prints a
> deprecation warning and will be removed in a future release. Use
> `conductor checkpoint list` instead.

## `conductor validate`

Validate a workflow without executing it. Checks YAML syntax, schema compliance, cross-references (agent names, routes, parallel groups), Jinja2 template references, and execution profile references.

```bash
conductor validate <WORKFLOW> [OPTIONS]
```

For OCI sources, `validate` only verifies locally recorded content; it never
fetches the OCI source. See [OCI selector behavior](#running-workflows-from-oci-bundles)
for how to prime the cache for a tag or pin.

### Options

| Option | Description |
|--------|-------------|
| `--environment <name\|PATH>` | Execution environment: a name resolved via `.conductor/environments/` (project then user level) or a path to an environment document. |

### Examples

```bash
# Validate a single workflow
conductor validate my-workflow.yaml

# Validate against an explicit execution environment and print the resolution table
conductor validate my-workflow.yaml --environment demo

# Validate with an explicit environment file path
conductor validate my-workflow.yaml --environment ./custom-env.yaml

# Validate with full path
conductor validate ./workflows/production/main.yaml

# Validate all examples (using shell expansion)
for f in examples/*.yaml; do conductor validate "$f"; done
```

### Execution Profile Validation Levels

When validating workflow profile references, Conductor applies a three-level check:

| Mode | Workflow Profile Refs | Behavior |
|------|-----------------------|----------|
| **Bare validate** (`conductor validate workflow.yaml`) | None present | **Lazy gate:** No environment discovery or I/O is performed. Validation proceeds silently. |
| **Bare validate** (`conductor validate workflow.yaml`) | One or more present | Discovers available environment documents (`.conductor/environments/` project walk and user level).<br>• If refs resolve in all discovered environments: silence.<br>• If refs resolve in some but not all: warning naming environments where the profile is missing.<br>• If refs do not resolve in any discovered environment: validation error.<br>• If no environments are found: warning to run `conductor validate --environment <name>` for the full cross-check.<br>• If a discovered file is malformed: warning naming the file and treating it as not resolving. |
| **Explicit validate** (`conductor validate workflow.yaml --environment <name\|PATH>`) | Any | Skips ambient discovery. Loads the specified environment document (fatal error if unreadable or invalid), compiles the full run manifest, and prints the **Execution Resolution** report (environment name, source, path, default profile, step-to-profile-to-backend table, and audit classification). |

### Secret Reference Validation Levels

When validating workflow secret references (`execution.secrets` or MCP server `secrets`), Conductor applies a similar multi-level check:

| Mode | Workflow Secret Refs | Behavior |
|------|----------------------|----------|
| **Bare validate** (`conductor validate workflow.yaml`) | None present | **Lazy gate:** No environment discovery or secret validation is performed. Validation proceeds silently. |
| **Bare validate** (`conductor validate workflow.yaml`) | One or more present | Performs structural checks (scope placement, delivery transport, delivery name collisions). Discovers available environment documents.<br>• If refs resolve in all discovered environments: silence.<br>• If refs resolve in some but not all: warning naming environments where the secret is missing.<br>• If refs do not resolve in any discovered environment: validation error.<br>• If no authored environments are found: warning to run `conductor validate --environment <name>`. (The built-in `local/default` environment never counts as authored). |
| **Explicit validate** (`conductor validate workflow.yaml --environment <name\|PATH>`) | Any | Loads the specified environment document, compiles the full run manifest with secret uses, validates `allow` policies against consumers (errors if consumer scope is not permitted), and warns if any declared source variable is unset on the local machine. When secret references are present, prints the **Secret Bindings** report (bindings table with names, source kinds, allow lists, and consumers table with consumer step, ref, scope, and delivery). |

### Validation Checks

**Errors** (validation fails):
- YAML syntax errors
- Schema compliance (required fields, types)
- Agent name references in routes
- Parallel group agent references
- For-each source references
- Circular dependency detection
- Input/output schema validation
- **Stale agent references in templates** — `{{ old_agent.output.field }}` where `old_agent` doesn't exist
- **Missing workflow input references** — `{{ workflow.input.x }}` where `x` isn't declared in `input:`
- Stale references checked across `prompt`, `system_prompt`, `command`, `args`, `working_dir`, `input_mapping`, parallel-group inputs, and workflow `output:` templates
- **Invalid secret scopes or positions** — using `scope: agent` (reserved), using non-script scope on script steps, or non-MCP scope on MCP servers
- **Invalid secret delivery transports** — header delivery on script steps or stdio MCP servers
- **Secret delivery name collisions** — colliding literal and secret environment variables or HTTP headers within the same consumer
- **Secret allow list violations** — consumer scope disallowed by the binding's `allow` policy under `--environment`
- **Non-script step resolving to Docker backend** — assigning a Docker execution profile to an LLM agent, MCP step, or sub-workflow step (reserved until step 7)
- **Invalid `$continue` routes** — `$continue` in a parallel-member, for-each inline agent, human gate, or `abort_route` position; `with:` on a non-`$continue` route or `output:` on a `$continue` route; a carried name that is not a declared input; a carry template referencing an unknown step or undeclared input
- **Unsupported continue-as-new scope** — a sub-workflow that routes to `$continue`, or a continuing workflow (or its sub-workflows) using `workflow.workspace`, a Docker/ACA placement, or the `aca` provider. `conductor run` enforces the same scope at run time

**Warnings** (validation passes with notes):
- **Undeclared dependencies in explicit mode** — agent prompt references `{{ a.output.val }}` but doesn't declare `a.output` in its `input:` list
- **Unset secret sources** — secret binding source environment variable is unset on the current validation machine when running with `--environment`
- **Ambiguous or missing ambient secret bindings** — secret references not present in all discovered environment documents during bare validation
- **Mixed script backends** — environment resolves script steps to both local and Docker backends
- **Incompatible Docker user staging** — environment uses multiple Docker profiles with different explicit user settings on a shared volume
- **Inherited environment on Docker profile** — Docker profile sets `inherit_control_environment: true`
- **Read-only Docker profile without tmpfs** — Docker profile sets `read_only: true` with `tmpfs: false`
- **Host network mode on Docker profile** — Docker profile sets `network: host`

### Docker Profile Report Section

When validating against an environment document that defines profiles using `backend: docker`, `conductor validate --environment <name|PATH>` prints a dedicated **Docker Profile** detail section for each configured Docker profile:

* **Image reference**: The configured container image tag or digest.
* **Platform, Network, User**: Displays the configured string or `Docker default` when omitted.
* **Hardening and Init flags**: Displays `true` or `false` for `Init`, `Read-only`, `Cap-drop-all`, and `No-new-privileges`.
* **Tmpfs mount**: Displays `false`, `true`, or the configured size string (such as `512m` or `1g`).
* **Resource bounds**: Displays the configured limits for `CPU`, `Memory`, and `PIDs`, or `—` when unset.
* **Informational digest recommendation**: When the image is specified by tag without a `@sha256:` digest, prints an informational note recommending digest pinning for reproducible CI runs.

Validation runs completely offline and never contacts the Docker daemon, network, or image registries.

### Bundle Closure Report

When `--environment` is passed, `conductor validate` computes the workflow's complete offline file closure and prints the **Bundle Closure** report.

* **Complete Closure:** If all dependencies are available locally, validation prints the `bundle_digest`, total uncompressed file size, an entry count breakdown by origin kind (`workflow`, `include`, `jinja_include`, `subworkflow`, `subworkflow_registry`, `skill`, `plugin`, `asset`), authorized roots, and git repository dirty status.
* **Incomplete Closure (Offline Plugin Misses):** `conductor validate` never uses the network. If a remote plugin source declared in `runtime.plugin_sources` is not cached locally under `$CONDUCTOR_HOME/cache/plugins/`, validation succeeds with an `incomplete` status note, reports missing cache identities, and omits the digest.
* **Bundle Validation Errors:** Local file defects fail validation with exit code 1. These include dynamic Jinja includes (`BundleDynamicTemplateError`), root escapes (`BundleRootEscapeError`, `BundleSymlinkEscapeError`), resource limit violations (`BundleCapsError`), missing declared roots, or circular dependencies.

## `conductor bundle build`

Build an immutable, content-addressed run bundle for a workflow.

Collects the complete statically knowable file closure of the workflow, including external file references (`!file`, `!yamlfile`), Jinja2 template partials, local and registry sub-workflows, skills, plugins, and declared assets. Publishes the resulting tree and deterministic archive to the content-addressed store at `$CONDUCTOR_HOME/cache/bundles/sha256-<hex>/`. The report and manifest retain the canonical `sha256:<hex>` digest spelling; only the directory name uses a hyphen for Windows portability.

```bash
conductor bundle build <workflow.yaml | registry-ref> [OPTIONS]
```

### Arguments

| Argument | Description |
|----------|-------------|
| `workflow` | Path to a local workflow YAML file or a workflow registry reference (`name`, `name@registry`, `name@registry#ref`). |

### Options

| Option | Description |
|--------|-------------|
| `--environment <name\|PATH>` | Execution environment: a name resolved via `.conductor/environments/` (project then user level) or a path to an environment document. Defaults to the built-in local environment. |

### Exit Codes

* `0`: Bundle built successfully (or existing cached bundle reused) and content published to the store.
* `1`: Build failed due to schema errors, dynamic includes, root escapes, missing dependencies, or exceeded limits.

### Examples

```bash
# Build a bundle for a local workflow file
conductor bundle build workflow.yaml

# Build with a specific execution environment
conductor bundle build workflow.yaml --environment demo

# Build directly from a workflow registry reference
conductor bundle build 'qa-bot@official#v1.2.3'
```

### Store Layout

Bundles are stored under `$CONDUCTOR_HOME/cache/bundles/sha256-<hex>/`:

* `bundle.json`: The serialized `BundleManifest` (readiness sentinel, written last).
* `bundle.tar.gz`: The reproducible gzip archive containing all files and `.bundle/manifest.json`.
* `tree/`: The staged directory hierarchy with POSIX-normalized paths (`tree/main/`, `tree/roots/`, etc.).

### CI Priming

`conductor bundle build` serves as the CI priming step for workflow dependencies. Unlike `conductor validate` (which runs offline), `conductor bundle build` fetches and caches any remote plugin sources declared in `runtime.plugin_sources`. After running `conductor bundle build` during a CI preparation stage, subsequent workflow runs and validations can execute in isolated, offline environments.

## `conductor bundle push`

Build and verify a run bundle from a workflow file or a Git/path workflow
registry reference, then publish it to an OCI registry tag.

```bash
conductor bundle push workflow.yaml --to oci://registry.example.com/team/workflow:v1
conductor bundle push workflow.yaml --to oci://registry.example.com/team/workflow:v1 --auth basic
conductor bundle push --help
```

Use `--environment NAME_OR_PATH` to select an execution environment document;
the default is the built-in local environment. Push refuses incomplete bundles.
**Review the collected file closure before pushing:** the upload includes its
contents (such as includes, templates, skills, plugins, and declared assets).
Conductor does not scan the closure for secrets.

Before uploading, push validates the new artifact and ensures that its bundle
is present and verified in the local content-addressed store (CAS). If the
existing CAS entry for that bundle is corrupt, push refuses to repair or replace
it and leaves the destination registry untouched.

The `OCI manifest:` line prints a complete, copyable immutable reference of
the form `oci://HOST/REPO@sha256:<64 lowercase hex digits>`. The `Bundle digest:`
line is a separate digest for the bundle contents. `Entrypoint:` is the
bundle-relative path to the root workflow.

For OCI composition, use a literal `oci://HOST/REPO:TAG` or
`oci://HOST/REPO@sha256:…` in `workflow:` on a `type: workflow` step, including
an inline `for_each` step. This also works inside packaged file children.
Push records each direct OCI reference exactly as authored; it does not
resolve its tag, contact its registry, read the child's YAML, or collect the
child's files. Publish each referenced workflow as a separate OCI artifact.
Variables in `workflow:` cannot select the child. Pushing an artifact still
requires the environment needed to load that artifact's own workflow files.

## `conductor bundle pull`

Verify an OCI run bundle and import it into the local content-addressed store
(CAS). For a composed workflow, online pull follows the declared OCI edges
recursively, resolves child tags, and verifies or imports each selected
artifact. Neither online nor offline pull loads workflow YAML, needs workflow
environment variables, or runs the workflow.

```bash
conductor bundle pull oci://registry.example.com/team/workflow:v1
conductor bundle pull oci://registry.example.com/team/workflow:v1 --auth basic
conductor bundle pull oci://registry.example.com/team/workflow:v1 --offline
conductor bundle pull --help
```

For a pinned pull, replace the tag reference with the full reference copied
from `OCI manifest:`. Push accepts only a tag; pull accepts a tag or a
`sha256` digest. Both require an explicit registry host, repository and selector.
Tags are case-sensitive. Docker shorthand, embedded credentials, query strings
and fragments are not supported.

Push and pull print the immutable root OCI manifest reference, root bundle
digest and entrypoint. For a composition, pull also prints
`Composition snapshot:`. Online pull prints `Store:` last, with the path to
the verified root bundle. The bundle is stored under
`$CONDUCTOR_HOME/cache/bundles/sha256-<bundle hex>` (default home: `~/.conductor`).

`--offline` verifies locally recorded receipts and CAS contents without loading
ORAS, looking up credentials, making HTTP requests, or checking for updates.
For a composition, it checks the ready snapshot and its entire reachable
graph for the same selector (tag or pin) used to prepare it. For a bundle
without OCI children, the ordinary local receipt or tag mapping suffices.
Offline verification trusts the local metadata as part of
`CONDUCTOR_HOME`; it is not a signature check or a replay of wire verification.
An online failure does not fall back to stale local data, and OCI pull does not
repair a corrupt existing CAS entry.

After a verified push or online pull, Conductor records a local receipt for the
immutable OCI manifest reference. For a tag, it then updates a separate local
pointer to that receipt. If the transfer succeeds but the immutable receipt
cannot be written, the command exits with an error and prints the exact pinned
reference and recovery command. Fix local receipt storage, then run the
printed `conductor bundle pull` command online (without `--offline`) to record
the receipt. You do not need to push again. If only the tag pointer update
fails for a standalone bundle, the new immutable reference already works with
`--offline`, but the tag still uses its previous local mapping, if any.
For a composition, a successful pull saves the immutable snapshot and
publishes readiness for the requested selector only. If that final ready
write fails, any previous ready record remains in place, even if the ordinary
root tag pointer was already updated.

### Running workflows from OCI bundles

Pass an OCI reference as the workflow argument to `run` (including `--dry-run`
and `--web-bg`), `show`, or `validate`. Existing file paths and Git/path
workflow registry references work as before.

```bash
conductor show oci://registry.example.com/team/workflow:v1
conductor run oci://registry.example.com/team/workflow:v1 --dry-run
```

`show` prints the selected root manifest pin in `Source:` and, for a
composition, its snapshot ID. `OCI manifest:` identifies the immutable root
artifact; `Bundle digest:` identifies its files in the local store. Neither
identifies which child tags were selected. The composition snapshot records
the root pin and the exact resolutions of the child selectors. Its digest
identifies that snapshot, not an OCI workflow selector.

- A fresh `run`, `run --dry-run`, or `show` resolves a root tag online, with
  no fallback to a stale root. With a root pin, these commands use a verified
  local receipt or fetch the root on a cold miss. Damaged local data is not a
  cache miss.
- An actual `run` acquires the child graph if it has no ready composition for
  the requested selector and selected root manifest. This includes a cold
  pinned run and a tag run after the root tag moves. Otherwise, `run` reuses
  the ready snapshot without refreshing its child tags. To refresh children,
  run `conductor bundle pull` online with the **same root selector**, then run
  that selector again. Pulling a tag does not make its pin ready, or vice versa.
- `show` and `run --dry-run` do not acquire OCI children. For a composed root
  they require its ready graph. A successful dry run is not a substitute for
  `validate`.
- `validate` does not fetch OCI artifacts or refresh tags. For compositions,
  it verifies the ready snapshot for the same selector before loading the
  workflows. A ready composition takes precedence over an ordinary tag pointer;
  missing or damaged graph data does not fall back to another selection. If
  the selector is not ready, pull it online first. Standalone bundles still
  validate using their local receipt or tag mapping.
- `run --web-bg` resolves the graph in the launcher. Its worker and
  [checkpoint resume](#conductor-resume) reopen the recorded root pin and exact
  snapshot locally; they never substitute a newer selection.

`run` uses the default OCI authentication flow. For a Basic-only registry,
pull the exact root pin with `bundle pull <pin> --auth basic`, then run with
that pin. If you only know the tag, pull it with `--auth basic` to obtain the
pin first. For a composition, pulling only the tag is not sufficient.

Conductor opens the bundle's verified entrypoint. A default local OCI run uses
a separate writable copy for execution, not the content-addressed store.
This is not a sandbox: run only workflows you trust. Local OCI resolution
does not make the run offline; providers, MCP servers, container images, or
external workflow references can still require access.

Inside an OCI workflow, packaged file dependencies must resolve to verified
targets. Explicit Git/path workflow registry children (for example,
`lint@owner/repo#main`, `lint@team#main`, or `lint@`) still resolve through the
existing registry mechanism, not from an archive copy. An unqualified child
without a verifiable file target is ambiguous: use a relative file path such
as `./lint.yaml`, or qualify the registry reference with `@`. For Jinja
file includes, use static relative targets that preserve their lookup paths
when packaged.

An explicit Git/path registry reference selects an external child, but doesn't
map its files into the OCI workspace. Conductor rejects such a child with
Docker file consumers or retained-local file consumers. When those placements are
required, package the child as a verified file dependency and reference it by
a relative path, or run the external workflow separately.

OCI children use their own verified artifact files. In a staged composition,
the default working directory and relative `working_dir` paths (including `.`)
for agents, scripts and direct stdio MCP steps use the shared root run base.
`{{ workflow.dir }}` is the directory of the current workflow YAML, and
`{{ workflow.file }}` is that YAML file. These refer to the current source,
not the shared working directory. Packaged files, settings directories, skills
and plugins remain bound to their source artifact. `validate` also rejects
literal `settings_dir` paths that cross that boundary. These source rules do
not isolate the writable workspace from other steps in the same composition.
Workflow loading and execution use the consumer's environment; pulling a
composition does not run that loading step.

Native skill directories on Docker, including skills supplied by plugins,
require the agent to be the first Docker consumer of a fresh volume. The volume
cannot be reattached, and no earlier Docker step may have been dispatched.
The packaged workflow closure must not configure concurrent work: a parallel
group with more than one agent or a `for_each` group with `max_concurrent`
above 1 prevents native directory delivery, even if that group is not reached.
If these conditions don't hold, use a verified local projection instead. This
restriction applies to native skill directories, not the separate eager
injection of model-neutral skill content into prompts.

Older OCI v1 bundles still pull without migration. Running one requires
enough information to verify its dependency targets; Conductor does not guess
missing targets from similarly named files or the operator's installation.
If a target cannot be verified, follow the diagnostic: use an explicit
portable path or registry reference where appropriate, and republish from
source. Clients predating OCI dependency bindings may reject bundles that
contain them.

### OCI authentication, trust and limits

Online push and pull start with HTTPS and certificate verification. For a
private CA, configure a trusted CA bundle for Requests with `REQUESTS_CA_BUNDLE`.
The default `--auth token` uses the registry token flow; use `--auth basic` for
a Basic-only registry. ORAS 0.2.44 reads `~/.docker/config.json`, not
`DOCKER_CONFIG`: inline `auths`, per-registry `credHelpers`, and `credsStore`
are supported, with helper binaries found on `PATH`. The Basic backend also
accepts `ORAS_USER` and `ORAS_PASS` together.

ORAS handles credential selection and forwarding, token and storage endpoints,
redirects, and its built-in request retries. During composition acquisition,
Conductor only resolves or fetches graph-declared child refs online on the
explicitly requested root's canonical authority (host and port), using the
root acquisition's auth mode. A child pin on another authority needs a
verified local receipt and CAS; a child tag there also needs a local readiness
record for that exact registry, repository, and tag. An online
`conductor bundle pull <tag-ref>` creates or refreshes that record. A prior
cold `conductor run <tag-ref>` that acquired a composition with that exact tag
as its root can already have created it, so no additional pull is needed if
the local data is intact. Running a standalone leaf does not create readiness;
pull its exact tag instead. Crossing to a cached child does not change the root
authority for its descendants. This restricts graph-selected registry refs,
not the token or storage endpoints or redirects ORAS uses for allowed requests.
Conductor does not retry uploads independently. Conductor sanitizes
the registry exceptions it translates into CLI errors. ORAS can still emit its
own diagnostics, including registry-supplied messages or credential-helper
output; treat those logs as potentially sensitive.

OCI v1 limits the OCI manifest to 4 MiB, the config and the bundle manifest
inside the archive to 64 MiB each, and the compressed layer and decoded tar to 640 MiB
each. A bundle may contain up to 10,000 declared entries, 512 MiB of regular
file payload, and 50,000 nodes including implicit directories. Logical paths
and symlink targets are limited to 1,024 UTF-8 bytes. On every platform,
path components reject Windows device names (even with extensions, such as
`NUL.txt` or `COM1.yaml`), ASCII control characters U+0000 through U+001F,
and the characters `<>:"\|?*`. Components may not end in a dot or a space
(for example, `config.` or `config `). Paths that collide under Unicode
case folding are rejected, including implicit parent directories: for example,
`tree/Assets/a.txt` and `tree/assets/b.txt` collide even though the file names
differ. A symlink to an empty directory not represented in the archive is not
supported.

Conductor applies download limits to the final manifest, config and layer
responses returned by ORAS, counting bytes as it reads rather than trusting
`Content-Length`. On pull, the manifest and config are buffered within their
limits and the layer is streamed to disk. On push, ORAS 0.2.44 reads each blob
into memory for upload, including the compressed layer. These are not
process-wide memory limits and do not bound token, error or redirect
responses handled internally by ORAS.

## `conductor provider setup`

Set up a provider in the current Conductor environment. Only `apple` supports
this command. It compiles and installs the Swift helper for the experimental
[Apple provider](providers/apple.md). Requires Apple Silicon, macOS 27+ and
Command Line Tools with the macOS 27+ SDK. Full Xcode is not required.

```bash
conductor provider setup apple
conductor doctor --provider apple --check
```

Run the build again after upgrading Conductor or to repair a damaged helper.
The build checks the helper's version and protocol before replacing an existing
installation. The separate `doctor` check verifies Apple Intelligence readiness.

## `conductor doctor`

Report provider and environment diagnostics — a safe, read-only health check
for your Conductor setup. Answers "is my setup healthy?" without running a
workflow: which providers are installed, their stability tier, which
credential environment variables are detected, plus Conductor version /
update status and configured registries.

```bash
conductor doctor [SECTION] [OPTIONS]
```

`SECTION` (optional positional) limits output to one of `providers`,
`registries`, or `env`. When omitted, all three sections are shown.

**Offline by default** — no providers are instantiated and no credentials are
required. The only default network access is the GitHub-releases update check
in the `env` section (cache-first, short timeout, silent, and skipped when
`CONDUCTOR_NO_UPDATE_CHECK` is set).

### Options

| Option | Short | Description |
|--------|-------|-------------|
| `--check` | | Instantiate each provider and test its connection via `validate_connection()` (performs network I/O). |
| `--models` | | List each provider's available models (implies `--check`). |
| `--provider NAME` | `-p` | Scope the providers section to a single provider. |
| `--json` | | Emit machine-readable JSON instead of Rich tables (for CI). |

### Sections

- **env** — Conductor version, Python version, OS/platform, and update
  availability.
- **providers** — for each known provider (`copilot`, `claude`,
  `claude-agent-sdk`, `hermes`, `openai`): whether the SDK is installed,
  the capability tier (`stable` / `experimental`), which credential environment
  variables are **present** (presence only — values are never printed), and
  — with `--check` / `--models` — connection status and a model count.
- **registries** — configured workflow registries and which is the default
  (see [`conductor registry`](#conductor-registry)).

### Per-model capabilities (`--models`)

Beyond a model count in the Providers table, `--models` renders a separate
**Models** detail table per provider with each model's reasoning-effort
support and context-window limits:

| Column | Description |
|--------|--------------|
| Model | The model identifier. |
| Reasoning efforts | `reasoning.effort` levels the model accepts (e.g. `low, medium, high, xhigh`), `none` when the model definitively supports none (e.g. a non-thinking Claude model), or `n/a` when the provider can't determine support. |
| Default | The model's default reasoning-effort level, or `—` when unknown/not applicable. |
| Prompt / Output / Context | Maximum prompt (input), output (completion), and total context-window tokens, or `—` when the provider doesn't expose that limit. |
| Input $/Mtok / Output $/Mtok | Resolved per-million-token input/output rate (USD), or `—` when unpriced; a displayed `0.00` means a genuinely free rate reported by the provider, never "unknown". |
| Pricing | Where the rate came from (see #386): `provider` (live rate from the provider's `get_model_pricing` hook), `table` (llm-prices when the `pricing` extra is installed, else the static `DEFAULT_PRICING` fallback), `none` (unpriced — the run's cost summary will show `~$X (N unpriced)`), or `error` when pricing resolution itself failed. |

Coverage varies by provider — every field degrades independently to `n/a` /
`—` rather than failing the command:

- **Copilot** reports reasoning-effort levels + default, and prompt/context
  token limits, from the SDK's per-model metadata (`Output` is frequently
  `—` — the live API does not currently populate it for most models). It is
  also currently the only provider that implements the `get_model_pricing`
  hook, so `Pricing` shows `provider` for models the SDK prices live; other
  providers legitimately show `table` or `none`.
- **Claude** derives reasoning-effort support from a static heuristic
  (Claude 3.7+ / 4.x models support all five levels; older models support
  none) and reports only `Prompt` (via the Anthropic API's
  `max_input_tokens`) — `Output` and `Context` are always `—` and `Default`
  is always `—` (Anthropic has no per-model default-effort concept).
- **`claude-agent-sdk`** and **`hermes`** don't implement model
  enumeration (`list_models`) at all, so `--models` shows `n/a` for them in
  the Providers table and they get **no** Models detail table — there is
  nothing to detail.

In `--json`, each provider's `models` field is a list of objects (not plain
id strings):

```json
{
  "id": "gpt-5.5",
  "supported_reasoning_efforts": ["low", "medium", "high", "xhigh"],
  "default_reasoning_effort": "medium",
  "max_prompt_tokens": 128000,
  "max_output_tokens": 64000,
  "max_context_window_tokens": 192000,
  "input_per_mtok": 2.00,
  "output_per_mtok": 8.00,
  "pricing_source": "table"
}
```

### Credential detection

Only the **presence** of credential environment variables is reported —
values are never read or printed. Detected variables per provider:

| Provider | Environment variables | Requirement |
|----------|-----------------------|-------------|
| `copilot` | `GITHUB_TOKEN`, `GH_TOKEN`, `COPILOT_PROVIDER_API_KEY`, `COPILOT_PROVIDER_BEARER_TOKEN`, `COPILOT_PROVIDER_RUNTIME_TOKEN` | optional overrides — authenticates via the GitHub/Copilot CLI login on disk |
| `claude` | `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN` | required (direct Anthropic API) |
| `claude-agent-sdk` | `ANTHROPIC_API_KEY` | optional — authenticates via `claude login`; the key is used or ignored according to `runtime.provider.auth_mode` |
| `hermes` | *(none — endpoint / API key are passed explicitly)* | — |
| `openai` | `OPENAI_API_KEY` | required (direct OpenAI API) |

For **`copilot`** and **`claude-agent-sdk`**, these env vars are *optional
overrides*: both providers authenticate primarily via an on-disk CLI login
(the GitHub/Copilot CLI and `claude login`, respectively), so an all-absent
credentials cell for them is expected — **not** a misconfiguration. Each
absent optional variable renders as a neutral `○` (with a short note in the
**Notes** column) rather than the red `✗` used for a genuinely missing
*required* credential. The offline view only ever reports env-var
*presence*, never validity, for **any** provider — run a live connection
probe with `--check` to confirm a provider is actually ready.

`--check` builds each provider with its **default configuration** and does not
read any workflow. For `claude-agent-sdk` that means `auth_mode: auto`, so the
connection cell describes the default credential path, not the `auth_mode` a
particular workflow sets; a `Scope:` line (and a `scope` key in `--json`
output) says so. The same cell shows Conductor's inferred mode on a
`Conductor:` line and the CLI-reported `authMethod` / `apiProvider` /
`apiKeySource` / `subscriptionType` on an `SDK:` line; `apiProvider` names the
API backend, not how the CLI authenticated. See
[Authentication Mode](workflow-syntax.md#authentication-mode-auth_mode).

### Exit codes

- `0` — success (the default for offline runs; missing credentials for an
  *optional* provider never fail the command).
- `1` — an invalid `SECTION`/`--provider` was given, **or** `--check` was set
  and the **scoped** provider failed to connect. The scoped provider is the
  one named by `--provider`, or `copilot` (the default) when `--provider` is
  omitted.

### Examples

```bash
# Full offline report (all sections)
conductor doctor

# Just the providers section
conductor doctor providers

# Actually test provider connections (network)
conductor doctor --check

# List available models for a single provider
conductor doctor --models --provider claude

# Machine-readable output for CI
conductor doctor --json
```

## `conductor registry`

Manage workflow registries — named sources (GitHub repos or local directories) for shared workflows.

```bash
conductor registry <subcommand> [OPTIONS]
```

### Subcommands

| Subcommand | Description |
|------------|-------------|
| `list [NAME]` | List configured registries, or list workflows in a specific registry. For GitHub registries, the per-registry listing also prints a "Latest tags:" footer with up to 5 newest tags. |
| `add <NAME> <SOURCE>` | Add a new registry (GitHub `owner/repo` or local path) |
| `remove <NAME>` | Remove a registry |
| `set-default <NAME>` | Set the default registry |
| `update [NAME]` | Re-fetch and parse the upstream index for one or all registries without persisting it, advancing cached ref pointers, or removing cached workflows. For GitHub registries, resolves the default branch through the GitHub API and fetches a commit-SHA raw URL to avoid stale mutable-ref responses. See [Updating registries](#updating-registries). |
| `show <NAME>` | Show details for a single configured registry: type, source, default status, and (for GitHub registries) a "Latest tags:" footer listing up to 5 newest tags discovered on the registry repo. Use `list <NAME>` to inspect the workflows it contains. |

### Options

| Option | Description |
|--------|-------------|
| `--default` | Mark as the default registry (with `add`) |

### Examples

```bash
# Add a GitHub-hosted registry and set it as default
conductor registry add official myorg/conductor-workflows --default

# Add a local directory registry
conductor registry add local ./my-workflows

# List all configured registries
conductor registry list

# List workflows in a specific registry
conductor registry list official

# Show registry details
conductor registry show official

# Set a different default
conductor registry set-default local

# Validate upstream registry indexes (cached workflows are kept)
conductor registry update

# Remove a registry
conductor registry remove local
```

### Updating registries

`conductor registry update` re-fetches and parses upstream indexes, reporting
validation errors without persisting the indexes or advancing cached ref pointers.
It does not prime offline resolution or delete cached workflows.
Each fetched workflow is cached as an immutable snapshot of the
commit it resolved to, together with its scripts, prompts, sibling
workflows, and the metadata used to fetch further siblings later. Runs that
are already executing keep using their snapshot,
so a script referenced through `{{ workflow.dir }}` is still there on the
next poll after an update.

To resume with the original snapshot, use `conductor resume --from <checkpoint.json>`
without a workflow argument, or explicitly pin the original snapshot path or commit.
A floating registry workflow argument is resolved again, even with `--from`, and
its resulting path takes precedence over the checkpoint's path.

You do not need to run `update` to pick up new commits: whenever a
registry reference is fetched with network access (for example by
`conductor run` or `conductor validate`), a branch or `latest` reference is
resolved to the commit it currently points at, and that commit is cached
alongside older snapshots. Cache-only resolution keeps using the commit
recorded by the most recent online resolution.

`update` also removes `.tmp-*` staging directories left behind when a fetch
was interrupted. It only touches staging directories that no running fetch
is using and never removes cached snapshots, so cache usage grows with each
new commit you run; delete `$CONDUCTOR_HOME/cache/registries/` (default
`~/.conductor/cache/registries/`) manually to reclaim space once no workflow
run needs it.

### Running Workflows from a Registry

Once a registry is configured, `conductor run` accepts short workflow names
of the form `<workflow>[@<registry>][#<ref>]`. `@` selects the registry;
`#` selects a git ref (tag, branch, or commit SHA). Quote the reference in
shell commands so `#` isn't treated as a comment.

```bash
# Run from default registry (default-branch HEAD)
conductor run qa-bot

# Run from a specific registry (latest)
conductor run qa-bot@official

# Pin a specific tag
conductor run 'qa-bot@official#v1.2.3'

# Pin the default-branch HEAD or any other branch
conductor run 'qa-bot@official#main'

# Pin a specific commit SHA
conductor run 'qa-bot@official#a1b2c3d'

# Pin a tag in the default registry (empty registry segment)
conductor run 'qa-bot@#v1.2.3'
```

Path-type registries do not support `#<ref>` and will reject any reference
that includes one.

#### Nested workflow assets

A registry-fetched workflow acquires every regular file beneath its
containing directory, recursively — not just files directly next to the
workflow YAML. For example, given this repository layout:

```
workflows/
  issue-triage.yaml
  prompts/
    issue-triage.md
  scripts/
    label.py
```

`workflows/issue-triage.yaml` can reference its nested prompt directly:

```yaml
agents:
  - name: triage
    prompt: !file prompts/issue-triage.md
```

and a `type: script` step can locate a nested script the same way it
would locally, using the existing `{{ workflow.dir }}` convention:

```yaml
  - name: label
    type: script
    command: "python {{ workflow.dir }}/scripts/label.py"
```

Recursion does not change the process's current working directory —
scripts still run from wherever `conductor` was invoked, and
`{{ workflow.dir }}` is what points at the cached workflow's own
directory. Only files *beneath* the workflow's containing directory are
acquired; a parent directory's assets are never automatically included. A
root-level workflow's containing directory is the whole repository, so it
acquires every file in it — give a workflow its own directory to keep
fetches scoped. A failure acquiring any regular file in that subtree,
including one the workflow does not itself reference, blocks the fetch
entirely rather than proceeding with a partial cache.

#### Declared requirements

Code or data shared between workflows (for example a Python package that
several workflows' scripts import) must live either in the workflow's own
directory or in the directory of a workflow it declares in the registry
index under `requires`:

```yaml
# index.yaml at the registry root
workflows:
  issue-triage:
    description: Triage a new issue
    path: workflows/issue-triage/workflow.yaml
    requires: [shared-lib]
  shared-lib:
    description: Helpers imported by several workflows
    path: lib/shared/workflow.yaml
```

```
workflows/issue-triage/
  workflow.yaml
  scripts/label.py
lib/shared/
  workflow.yaml
  sharedpkg/__init__.py
```

Fetching `issue-triage` also fetches every regular file beneath
`lib/shared/`, preserving the repository-relative layout, so a script can
reach the shared code at `{{ workflow.dir }}/../../lib/shared`.
`requires` controls acquisition only: it neither configures Python imports
nor includes files in a run bundle. For Docker or retained local execution,
declare the directories in `workflow.bundle.assets`:

```yaml
workflow:
  bundle:
    assets:
      - scripts
      - ../../lib/shared
```

See [Run Bundles](workflow-syntax.md#run-bundles) for asset selection and
authorized roots. Requirements:

- name workflows in the **same index**, not `name@registry` or
  `owner/repo` references;
- are resolved transitively (cycles and duplicates are fine), and every
  member is fetched at the **same commit SHA** as the requested workflow;
- are validated before anything downloads: a name missing from the index
  fails with an error naming both the declaring workflow and the missing
  requirement, and an unsafe path fails the same way;
- are only downloaded — a required workflow is never executed;
- follow the same all-or-nothing rule: if any member fails to download,
  the requested workflow is not marked as cached.

After the whole index passes schema validation, missing requirements or
unsafe paths in unrelated entries do not affect the selected closure's
fetch. Path registries read the source directory directly, so requirements
need no special handling there.
A required workflow at the repository root still brings the whole
repository along.

The cache records each workflow's resolved requirements in its readiness
marker. A later run that finds a requirement's directory missing — or a
cache entry written by a Conductor version before `requires` existed —
re-fetches the closure once at the original SHA. `conductor run` and
`conductor resume` on a cached workflow path, background resumes, and
relative sub-workflows that already exist in the cache all perform this
check first, using the source and SHA recorded in the cache's own metadata
rather than the current registry configuration or branch. Valid
`source.json` metadata is required even when all cached workflow files are
intact; if `source.json` is missing or invalid, verification fails rather
than guessing the source or revision. A missing or unreadable cached index
may also require network access to load the index at the recorded SHA,
even when the files are intact. With network access disabled, an incomplete
or unverifiable snapshot fails with an error instead of being refilled.
Run the workflow again by its registry reference if its source metadata
cannot be recovered.

See [design/registry.md](./design/registry.md) for the full design.

## `conductor mcp serve`

Start an [MCP](https://modelcontextprotocol.io/) server over stdio,
exposing every workflow in every configured registry as a callable tool.
See [`docs/mcp-server.md`](mcp-server.md) for the full guide — host
configuration snippets, the exposure ladder, toolsets, the `mcp:` block,
and the run lifecycle. This section is the flag reference.

```bash
conductor mcp serve [OPTIONS]
```

The tool list is fixed at startup and never varies across calls or
connections. Nothing but JSON-RPC reaches stdout — the server's one
operator-facing channel is **stderr**, where it prints a startup summary
(exposed count, direct-vs-discovery mode, every tool's source registry
and pinned identity, every degraded schema, and every name collision it
qualified) and logs anomalies at warning level, since a stdio server has
no console of its own and hosts surface stderr in their own MCP logs.

### Options

| Option | Default | Description |
|--------|---------|-------------|
| `--registry` | every configured registry | Glob pattern selecting which configured registries to expose (repeatable). |
| `--allow` | none | Glob pattern for the allow-list rung of the exposure ladder (repeatable). A match overrides a workflow's own `mcp.expose: false`. |
| `--deny` | none | Glob pattern for the deny rung of the exposure ladder (repeatable) — the highest-precedence rung; a match excludes a workflow unconditionally. |
| `--workflow-dir` | none | Local directory whose workflow files are exposed in addition to (or instead of) any registry (repeatable, non-recursive). |
| `--toolsets` | `workflows`, `runs` | Toolset names to enable: `workflows`, `runs`, `introspect`, `diagnose` (repeatable). `introspect`/`diagnose` add zero tools unless named explicitly. |
| `--max-direct-tools` | `25` | Above this many exposed workflows, serve the two-tool discovery pair instead of one tool per workflow. |
| `--max-wait-seconds` | `300` | Hard ceiling, in seconds, on how long a blocking tool call (`_wait_seconds`, or `conductor_await_run`) may wait for a terminal run state. |
| `--tool-prefix` | none | Optional prefix prepended to every generated workflow tool name. |
| `--max-concurrent-runs` | `0` (unbounded) | Bound how many runs launched by *this server process* may be live at once. Over the cap, a launch is rejected with an instructive message, never queued. Restarting the server resets the count. |
| `--introspect-full` | `False` | Restore full tool-call arguments and results on `conductor_run_events` instead of the default `{name, status, byte_size}` reduction. Has no effect unless the `introspect` toolset is also enabled. |
| `--launch-dir` | detected (see below) | Directory a launched workflow's detached child process runs in — its execution context, distinct from `--workflow-dir`'s catalogue discovery. A relative path resolves against the server's own invocation directory, the same as any other CLI path argument. |

`--launch-dir`'s default, when omitted, is resolved once at startup and
never re-evaluated afterward: the nearest ancestor process identified as
the Copilot host's own working directory, falling back to this server's
own startup cwd when no host can be identified. See
[Launch Directory](mcp-server.md#launch-directory) in the MCP Server guide
for the full precedence, the Copilot-plugin motivation, and detection's
limitations. An invalid `--launch-dir` (missing, not a directory, or
unreadable) fails the server at startup, before the catalogue is built or
stdio is opened.

### Environment

The server itself reads no MCP-specific environment variables — there is
no environment-variable equivalent to `--launch-dir`. It inherits
the **full process environment** it was started with (provider
credentials such as `ANTHROPIC_API_KEY`/`GITHUB_TOKEN`, `CONDUCTOR_HOME`,
`CONDUCTOR_LOG_LEVEL`, etc.) and passes that same environment through to
every workflow it launches — exactly as `conductor run --web-bg` already
does, since every invocation forks a detached `conductor run` child. Set
credentials in the environment your MCP host spawns `conductor mcp serve`
in, the same way you would for any other `conductor run`.

### Examples

```bash
# Expose every workflow in every configured registry
conductor mcp serve

# Narrow to one registry, then further to a naming convention
conductor mcp serve --registry official --allow 'release-*'

# Expose a local directory of workflows instead of (or alongside) a registry
conductor mcp serve --workflow-dir ./workflows --max-direct-tools 10

# Enable failure-diagnosis tools, and see full tool call payloads in them
conductor mcp serve --toolsets workflows --toolsets runs --toolsets introspect --toolsets diagnose --introspect-full

# Prefix generated tool names and bound concurrent launches
conductor mcp serve --tool-prefix conductor_ --max-concurrent-runs 5

# Override the detected execution directory explicitly
conductor mcp serve --launch-dir /home/user/my-repo
```

## Deprecated command aliases

The command surface groups related subcommands under nouns (`checkpoint`,
`gate`, `registry`). Two older flat commands are retained as **deprecated
aliases** so existing scripts keep working. Each still runs, but prints a
one-line deprecation warning to stderr and forwards to its replacement. They
are hidden from `--help` and are slated for removal in a future release.

| Deprecated alias | Use instead |
|------------------|-------------|
| `conductor checkpoints [WORKFLOW]` | `conductor checkpoint list [WORKFLOW]` |
| `conductor gate-respond [OPTIONS]` | `conductor gate respond [OPTIONS]` |

## Environment Variables

| Variable | Description |
|----------|-------------|
| `ANTHROPIC_API_KEY` | API key for Claude provider |
| `GITHUB_TOKEN` | Token for Copilot provider (if not using GitHub CLI auth) |
| `CONDUCTOR_LOG_LEVEL` | Logging level: DEBUG, INFO, WARNING, ERROR |
| `CONDUCTOR_GATE_TOKEN` | Overrides the dashboard's per-run minted auth token. Checked by `POST /api/stop`, `/api/kill`, `/api/resume`, `/api/gate-respond`, and `/api/guidance`, and by the `/ws` WebSocket handshake; also read by `conductor gate respond` and `conductor guide` |
| `CONDUCTOR_WEB_ALLOW_ORIGINS` | Comma-separated list of additional origins (`scheme://host:port`) the dashboard's `OriginHostGuard` accepts, on top of the loopback aliases and configured bind host. Dev-server escape hatch (e.g. Vite's `http://localhost:5173`); nothing else is disabled by setting it |
| `CONDUCTOR_HOME` | Overrides `~/.conductor/` as the location of run records, the registry config, and `config.toml` |
| `CONDUCTOR_FLEET_NO_ANIM` | Set to any non-empty value to disable Fleet Manager TUI animation (spinners, splash) and set Textual's own `animation_level` to `none`. Wins over `CONDUCTOR_FLEET_ANIM` and over remote-session detection if both apply. Useful over slow SSH links (which are *not* auto-detected), in recorded terminals, and where movement is distracting. RDP sessions are detected automatically and disable animation by default even without this variable set |
| `CONDUCTOR_FLEET_ANIM` | Set to any non-empty value to force Fleet Manager TUI animation back on over a detected RDP session. Has no effect when `CONDUCTOR_FLEET_NO_ANIM` is also set |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | OTLP collector endpoint; setting it enables tracing |
| `OTEL_EXPORTER_OTLP_PROTOCOL` | Export protocol: `grpc` (default), `http/protobuf`, or `http/json`. Copilot CLI tracing requires `http/protobuf` or `http/json`. |
| `OTEL_SERVICE_NAME` | Service name reported to the collector; defaults to `conductor` |
| `OTEL_RESOURCE_ATTRIBUTES` | Key-value pairs for resource attributes (e.g. `deployment.environment=testing`) |
| `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT` | Enables native-span content capture (Pydantic AI and Copilot CLI) when set to `true`, `SPAN_ONLY`, or `SPAN_AND_EVENT` |
| `OTEL_SDK_DISABLED` | Set to `true` to disable all tracing for the process |

## Exit Codes

| Code | Meaning |
|------|---------|
| 0 | Success |
| 1 | Workflow execution error |
| 2 | Validation error |
| 3 | Configuration error |
| 130 | User interrupt (Ctrl+C) |

## See Also

- [Fleet Manager](./fleet.md) - The `conductor fleet` TUI: screens, key bindings, gate resolvability, retention
- [MCP Server](./mcp-server.md) - Exposing workflows as MCP tools via `conductor mcp serve`
- [Workflow Syntax Reference](./workflow-syntax.md) - Complete YAML syntax
- [Examples](../examples/) - Example workflows
- [Providers](./providers/) - Provider-specific documentation
