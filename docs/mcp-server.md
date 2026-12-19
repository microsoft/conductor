# MCP Server

`conductor mcp serve` exposes your registered Conductor workflows as
[Model Context Protocol (MCP)](https://modelcontextprotocol.io/) tools, so
any MCP-compatible host — Claude Code, VS Code, Cursor, or your own agent —
can discover and invoke them directly, with a typed input schema derived
from each workflow's own `input:` block.

> **This page is about Conductor *being* an MCP server.** For the mirror
> image — Conductor workflows *calling* MCP tools via `runtime.mcp_servers`
> — see [MCP Tools](mcp-tools.md).

## Quick Start

If you already have a registry configured, there is no workflow editing
required (G1):

```bash
# One-time: register a source of workflows, if you haven't already
conductor registry add official myorg/conductor-workflows --default

# Start the server
conductor mcp serve
```

Every workflow in every configured registry is exposed as a tool by
default. Point your MCP host at the command above (see
[Host Configuration](#host-configuration) below) and its `tools/list`
request will return one tool per workflow, named after the workflow's own
(slugified) name — no `conductor_` prefix, no registry-qualified name,
unless two registries publish a workflow with the same name (see
[Naming and collisions](#naming-and-collisions)).

## Host Configuration

`conductor mcp serve` uses the MCP Python SDK v2 and speaks **stdio only**
([Limits](#limits), DD9). Hosts using the previous SDK can still connect
over stdio; the SDK upgrade doesn't require a new host configuration.
Configure your host to run the command as a subprocess.

### Claude Code

```json
{
  "mcpServers": {
    "conductor": {
      "command": "conductor",
      "args": ["mcp", "serve"]
    }
  }
}
```

Add this to `.mcp.json` in your project root, or register it globally with
`claude mcp add`.

### VS Code

Add to `.vscode/mcp.json` (or your user MCP settings):

```json
{
  "servers": {
    "conductor": {
      "type": "stdio",
      "command": "conductor",
      "args": ["mcp", "serve"]
    }
  }
}
```

### Cursor

Add to `.cursor/mcp.json`:

```json
{
  "mcpServers": {
    "conductor": {
      "command": "conductor",
      "args": ["mcp", "serve"]
    }
  }
}
```

Any of these can narrow or widen what gets exposed by adding flags to
`args`, e.g. `["mcp", "serve", "--registry", "official", "--allow", "release-*"]`.
See [`conductor mcp serve`](cli-reference.md#conductor-mcp-serve) in the
CLI reference for every flag.

## The Exposure Ladder

Whether a given workflow becomes a tool is decided by a four-rung ladder,
evaluated in this order — each rung outranks the ones below it (DD4):

1. **`--deny <glob>`** (repeatable) — the highest-precedence rung. A match
   excludes a workflow unconditionally, even one an `--allow` pattern also
   matches.
2. **`--allow <glob>`** (repeatable) — a non-empty `--allow` list switches
   the server into allow-list mode: only matching workflows are
   candidates, and a match overrides a workflow's own `mcp.expose: false`.
3. **The workflow's own `mcp.expose`** (see [The `mcp:` Block](#the-mcp-block)
   below) — `false` opts a specific workflow out.
4. **Default: exposed.** A workflow with no `mcp:` block, and not matched
   by `--deny`/`--allow`, is exposed. This is deliberate (DD4): opt-in
   exposure would expose **zero** tools from any existing registry, since
   no workflow anywhere carries an `mcp:` block yet.

`--registry <glob>` (repeatable) sits one level above this ladder — it
narrows which *registries* are even considered before the ladder runs.
`--workflow-dir <path>` (repeatable) adds workflows from a local directory
alongside, or instead of, any registry.

At every server start, configured GitHub registries check the current default
branch and pin the catalogue to its commit SHA. Content already cached at that
SHA is reused; if default-ref resolution fails, the server falls back to the
last recorded SHA (subject to cache source validation) and logs a warning
naming the resolution error, so an authentication failure or rate limit is
visible rather than silently serving an older catalogue. Time spent on this
check does not count against the startup schema-resolution budget. A running
catalogue stays frozen at its startup SHA and tool list: restart the server to
adopt registry changes. `conductor doctor mcp` uses an offline, cache-only
snapshot, not the online default-ref check performed by server startup.

The startup summary the server prints to stderr (see
[Startup Summary](#startup-summary)) names every workflow it *does*
expose, its source registry, and its pinned identity — a workflow
silently gaining exposure because a registry gained one is only silent
if nothing says otherwise, and this is the channel that says otherwise.
It does not enumerate workflows the ladder excluded (via `--deny`, a
non-matching `--allow`, or `mcp.expose: false`); those are simply absent
from the published tool list.

## The `mcp:` Block

A workflow opts into non-default MCP behavior with a `mcp:` block under
`workflow:`. Every field defaults to the value that keeps an existing
workflow (with no block at all) exposed exactly as before — nothing here
is required:

```yaml
workflow:
  name: review-pr
  description: Reviews a pull request across correctness, tests, and security.
  mcp:
    expose: true # candidate for exposure (the default)
    mode: async # async (default) | sync | auto -- a default, not a mandate
    read_only: false
    destructive: true
    estimated_minutes: 8
```

| Field | Default | Meaning |
|---|---|---|
| `expose` | `true` | Whether this workflow is a candidate for exposure at all (rung 3 of the ladder above). |
| `mode` | `async` | The invocation mode a caller's omitted `_wait_seconds` resolves to. `sync` resolves to the server's `--max-wait-seconds` ceiling rather than an unbounded wait; `async`/`auto` return immediately. This is a **default a caller can still override** per call, not a mandate. |
| `read_only` | `false` | Surfaced as the generated tool's `readOnlyHint` annotation. |
| `destructive` | `false` | Surfaced as the generated tool's `destructiveHint` annotation. |
| `estimated_minutes` | unset | A client-side hint for how long a run typically takes; must be positive when set. |

`WorkflowDef` forbids unknown keys, so a typo (`expse: false`) is a schema
error `conductor validate` reports, not a silently-ignored value (FR11).
See `examples/mcp-serve.yaml` for a complete, runnable example.

## Toolsets

The server groups its tools into named toolsets, decided once at startup
from `--toolsets` and never re-evaluated per connection or per request
(DD3):

| Toolset | Default | Contents |
|---|---|---|
| `workflows` | **on** | One generated tool per exposed workflow (or, above `--max-direct-tools`, the two-tool discovery pair — see [Discovery Mode](#discovery-mode)). |
| `runs` | **on** | `conductor_run_status`, `conductor_await_run`, `conductor_cancel_run`, `conductor_list_runs` — see [The Run Lifecycle](#the-run-lifecycle). |
| `introspect` | off | `conductor_run_events`, `conductor_node_detail`, `conductor_plan_tree` — event-level and per-step detail for a run. |
| `diagnose` | off | `conductor_doctor`, `conductor_validate_workflow`, `conductor_run_logs` — environment health, pre-flight validation, and links to a run's raw logs. |

`introspect` and `diagnose` add **zero** tools to the default footprint —
enable them explicitly with
`--toolsets workflows --toolsets runs --toolsets introspect --toolsets diagnose`
(the option is repeatable, one toolset name per occurrence) when you need
failure diagnosis from the same MCP connection that started the run.

### Querying a long-lived run's events

`conductor_run_events(run_id, event_types?, limit=200, generation?)` streams
the run's event log in one pass and keeps at most `limit` events in memory,
so querying a run with a very large log is safe. Events are returned oldest
first and `total` still counts every match.

A workflow that routes to `$continue` keeps running as new generations of
the same `run_id`, all appended to the same event log. Each event carries
`data.generation`; an event without one counts as generation 1. Pass
`generation` to select one:

- a positive integer returns only that generation's events;
- `"latest"` returns events since the most recent root `workflow_started`
  or `run_continued`, even when resuming an older checkpoint rolls the
  generation back; without root markers, it uses the highest observed generation;
- omitting it returns every generation, oldest first.

A response read from a log reports `latest_generation`; a selected response also reports
the `generation` it returned. An event withheld for size keeps its
`data.generation`. `conductor_run_status` includes `generation` when available
from live or event-log data; terminal-record responses omit it.
`conductor_list_runs` includes it only for live entries when available.
Detailed current-step, gate, token and cost fields belong to
`conductor_run_status`, not the list: live step and gate fields describe the
current generation, while totals cover the whole run. `conductor_plan_tree` describes a
`$continue` route as `{"to": "$continue", "when": ..., "continues_as_new": true,
"restarts_at": <entry point>, "carries": [<input names>]}`.

## Discovery Mode

Above `--max-direct-tools` (default 25) exposed workflows, the server
serves a fixed **two-tool discovery pair** instead of one tool per
workflow, so a large registry degrades predictably rather than silently
overflowing a host's tool-count limit (FR9, G7):

- **`conductor_find_workflow(query)`** — searches the exposed catalogue by
  name/description and returns matching workflow identities.
- **`conductor_run_workflow(name, inputs, ...)`** — invokes a workflow
  found via `conductor_find_workflow` by name. No tool anywhere accepts a
  filesystem path, URL, or registry source as a parameter (NFR3) — only a
  name already present in the frozen catalogue.

Whether the server is in direct or discovery mode is decided once at
startup from the exposed count, never re-decided later, and is named in
the startup summary.

## The Run Lifecycle

Invoking a workflow tool (in either direct or discovery mode) **never**
executes the workflow inside the server process. It always forks a
detached `conductor run ... --web` child, the same launch path
`conductor run --web-bg` uses. **The run is detached in every mode** — the
only thing that ever varies is whether the *tool call* waits for it before
returning (G3, G4):

- **`_wait_seconds`** — every generated workflow tool accepts this reserved
  parameter, and the intended answer is to **leave it unset**. Omitted, the
  call returns a run handle within seconds while the workflow keeps going,
  so the caller can report the run back and move on. `> 0` blocks up to
  that many seconds for a terminal state, capped by the server's
  `--max-wait-seconds` ceiling regardless of the value requested; `0` is an
  explicit return-immediately. Omitted, a workflow declaring
  `mcp.mode: sync` is the one case that still blocks. Reaching a human gate
  ends a bounded wait early — see [Limits](#limits).

  Setting `_wait_seconds` does **not** make the workflow "run properly" —
  it only holds the caller's turn open. A model that reaches for it on a
  long workflow will block for the full ceiling and find the run still
  going afterwards. If you want the guarantee rather than the convention,
  start the server with **`--max-wait-seconds 0`**: the ceiling applies to
  every blocking path, so no invocation can block at all, whatever a caller
  requests or a workflow declares.

- Immediately, at a gate, on failure, or when a bounded wait's deadline is
  reached, the result is a **handle**. It always includes the run's
  `run_id`, the dashboard **`url`** (G4) and the **`port`** it bound, the
  pinned workflow identity, and an **`observe`** block of commands for
  watching the run from a terminal (`conductor fleet`, `conductor status`,
  `conductor stop --port <port>`). See
  [the result shapes](#no-outputschema-dd5) below for what a *completed*
  run returns instead.
- **`conductor_run_status(run_id)`** — status, current step, and (at a
  gate) the gate's prompt, options, and the dashboard approval URL.
  Works for a live run, a run parked at a gate, and a run whose process
  has already exited. The payload includes `billing` — the provenance of the
  reported `total_cost_usd` (`null` when no execution stated a billing source;
  otherwise `{"state": ..., "breakdown": {...}}`). It is engine-based for
  `source: "terminal"` and Fleet-scanner-based for `"live"` and `"event_log"`
  (the same totals the Fleet Manager shows), so do not compare it across
  sources. Cost figures are estimates from token counts at API rates, not
  invoices.
- **`conductor_await_run(run_id, wait_seconds=60)`** — blocks, bounded by
  `--max-wait-seconds`, returning on a terminal status **or** on reaching a
  gate; its timeout text names the approval URL as the next action.
- **`conductor_cancel_run(run_id, force=false)`** — stops a run through the
  same graceful-then-force ladder `conductor stop` uses, so a checkpoint is
  written when the graceful rung succeeds. Reports an already-terminal run
  as a distinct, non-error outcome.
- **`conductor_list_runs(status?, workflow?, limit=20)`** — over live and
  completed runs alike; `status="at-gate"` is the query that surfaces every
  parked run.

After a successful helper handoff, the run is protected from ordinary
live-descendant traversal during server teardown. POSIX adopts the orphaned
workflow; Windows does not reparent it, but the helper is no longer live.
An ancestor Linux subreaper can adopt it within the host's tree, and host-wide
containment such as cgroups or Windows jobs can still reach it. Stop runs
explicitly with `conductor_cancel_run` or `conductor stop`.

If the helper fails, times out, or its communication fails, the server reports
an unconfirmed launch with the attempted `run_id`, port and recovery instructions;
it does not retry. Interruption of the launcher itself (including cancellation)
preserves the interruption and emits recovery diagnostics instead. Records and
capture logs may appear later: an absent status entry does not prove a workflow
stopped or that `conductor stop` can yet find it.

After a handoff timeout, communication failure or interruption, the server
attempts bounded helper cleanup. On Windows it attempts to kill the helper's
whole remaining process tree, potentially terminating a workflow without a
checkpoint or terminal record. On POSIX it targets only the helper, not a
workflow it already spawned. An invalid result from an already-exited helper
does not trigger this cleanup. `cleanup UNRESOLVED` or
`process tree kill UNRESOLVED` identifies an observed cleanup failure; its
absence does not prove every descendant terminated, even if `taskkill` succeeded.
Treat every unconfirmed launch as potentially running, including when status
has no record.

Unconfirmed launches reserve a `--max-concurrent-runs` slot even without a run
record. A later terminal record or a run record with a confirmed dead process
releases the reservation; missing records alone never do. If a reservation
cannot be resolved automatically, inspect the capture logs and processes and
verify that the attempted workflow has terminated, then restart the MCP server
to clear its in-process reservations. Do not restart merely to bypass the cap
while a workflow's outcome remains unknown.

A `run_id` is answerable through this lifecycle **before, during, at a
gate, and after** the run — including once the launching process has long
since exited, via the terminal run record every run writes on completion
(see [`conductor status` / `conductor fleet list`](cli-reference.md#conductor-status)
and [R1's scope change](#r1-completed-runs-are-now-visible-by-default) below).

`--max-concurrent-runs` (default `0`, unbounded) bounds how many runs
*this server process* has launched and still has live; over the cap, a
launch is **rejected** with a message pointing at
`conductor_list_runs`/`conductor_cancel_run`, never queued. Restarting the
server resets the count — the server owns no execution state of its own,
so there is nothing else for it to remember.

## Launch Directory

Every launched workflow's detached child runs with a working directory —
the same `system.cwd` an ordinary `conductor run` reports. By default
that directory is the working directory of a **native Copilot host
process** found in this server's own ancestry (see below) — not wherever
`conductor mcp serve` happens to have been installed. Concretely: if a
Copilot CLI/IDE process launches this server, a launched workflow now
runs in the repository you're actually working in, rather than the
plugin's own install directory. Only Copilot's own native process is
detected this way; other hosts (Claude Code, VS Code, Cursor — see
[Host Configuration](#host-configuration)) launching this server without
a Copilot ancestor in its process tree fall back to the server's own
startup cwd unless you pass `--launch-dir` explicitly.

Resolution, decided once at server startup and never re-evaluated per
call:

1. **`--launch-dir <path>`**, if given — bypasses detection entirely.
2. **The nearest ancestor process identified as the Copilot host's own
   cwd** — the server walks its own process ancestry (through any
   intervening launch wrappers) looking for a `copilot` /
   `copilot.exe` process, and uses its working directory.
3. **This server's own startup cwd**, unchanged from prior behavior, when
   no Copilot host can be identified (e.g. running `conductor mcp serve`
   directly from a terminal — the ordinary case for local testing).

This is an **immutable startup snapshot**, not a live value: the directory
is captured once, when `ServeOptions` is constructed, and every workflow
launched for the rest of that server process's life uses it, however long
the process runs or however many times the host's own directory changes
afterward. Restarting the server takes a fresh snapshot. If you need an
exact historical directory, or a directory specific to one session rather
than "whatever the host's cwd is right now", pass `--launch-dir`
explicitly rather than relying on the default.

Detection is **best-effort process inspection, not a security boundary or
a standardized part of the MCP protocol**. It only ever walks this
process's own ancestor chain (never enumerates unrelated processes), and
it can fail to identify a host for reasons outside Conductor's control —
an unrecognized launch wrapper, process reparenting, restrictive OS
permissions, or a future Copilot packaging change. When detection cannot
identify a host cleanly, the server falls back to its own startup cwd,
the same as before this feature existed; a warning is logged only when the
walk was actually *interrupted* (e.g. a permission error partway through)
rather than simply finding no match, since the latter is the ordinary
case. If a host process *is* identified but its working directory cannot
be read, the server fails at startup with an actionable message rather
than silently launching workflows from its own plugin directory.

`--workflow-dir` is unrelated to all of this: it only controls which local
directory's workflow **files** the catalogue discovers at startup. It has
no bearing on the directory a launched workflow's child process actually
runs in.

Example — overriding the default explicitly:

```json
{
  "mcpServers": {
    "conductor": {
      "command": "conductor",
      "args": ["mcp", "serve", "--launch-dir", "/home/user/my-repo"]
    }
  }
}
```

## Startup Summary

Stdout is the JSON-RPC transport (DD9); nothing may write to it but
protocol bytes. So the server's one channel for operator-facing
information is **stderr** — the startup summary (FR10), printed once per
process start and also written through the standard `logging` module at
warning level for anomalies, so a host's own MCP log aggregation captures
them too:

```
conductor mcp serve: exposing 12 workflow(s) in direct mode (--max-direct-tools=25).
Toolsets enabled: runs, workflows.
Launch directory: /home/user/my-repo.
  review_pr <- official/review-pr (pin: a1b2c3d4e5f6)
  summarize_topic <- official/summarize-topic (pin: 9f8e7d6c5b4a)
  ...
```

It names, in order: the exposed count and direct-vs-discovery mode; the
enabled toolsets; the effective launch directory (see
[Launch Directory](#launch-directory) above); every
published tool with its source registry and pinned identity; every
workflow exposed with a degraded schema and why (see
[the schema resolution ladder](#no-outputschema-dd5) note below);
and every tool-name collision it qualified, naming both registries. This
is the only place a stdio server has to say "here is what I did" — use
[`conductor doctor`](cli-reference.md#conductor-doctor) to see the same
information without attaching a host at all.

## Naming and Collisions

Tool names are **bare** — the slugified workflow name, with no
`conductor_` prefix — unless two configured registries publish a workflow
with the same name, in which case **both** are qualified with their
registry (never just the loser), or `--tool-prefix` is set, which prefixes
every generated workflow tool name (DD10). The static run-lifecycle,
introspect, and diagnose tools always carry their `conductor_` prefix,
since there is nothing to disambiguate.

## Limits

The following are **deliberate boundaries**, not gaps to be worked around:

### No `outputSchema` (DD5)

`WorkflowDef.output` is a `dict[str, str]` of untyped Jinja2 templates, so
an honest `outputSchema` cannot currently be published — no invocation
result declares one (spec-legal, and what most MCP servers do), which
means a calling model learns the result shape by reading a result rather
than by contract. Three distinct shapes exist:

- **Immediate, at-gate, failed, or timed-out** — a handle: `structuredContent`
  carries `run_id`, `status`, the dashboard `url`, and the run's pinned
  workflow identity (plus a `gate`/`error` block where relevant).
- **Inline completion** (the rendered `output:` dict serialized to 50 KB
  or less) — `structuredContent` is the `output:` dict itself, with no
  wrapping envelope, plus a human-readable text fallback.
- **Spilled completion** (serialized `output:` over 50 KB) — the output is
  written to a file and `structuredContent` is `{run_id, status, note}`
  plus a `resource_link` to the file; the output is never embedded inline.

Deriving an `outputSchema` from referenced agents' typed `OutputField`s is
a tracked follow-up, not part of this release.

### A gate always parks (DD11)

The server **never** passes `--skip-gates` to a launched run. A run that
reaches a human gate reports `status: "at-gate"` with the gate's prompt,
options, and a dashboard approval URL, and **stays there** until a human
resolves it via the dashboard, `conductor gate respond`, or the Fleet TUI
— indefinitely if nobody is watching, unless the workflow's author
configured a [gate timeout](workflow-syntax.md#gate-timeouts), in which case
the engine applies the author's declared fallback at the deadline. This is intentional: a gate is a
control the workflow's author deliberately placed in the path, and the
caller being a model rather than a person is the strongest argument for
keeping it, not for removing it. `conductor_await_run` returns as soon as
it reaches the gate rather than burning its budget waiting for one to
resolve itself, and `conductor_list_runs(status="at-gate")` enumerates
every parked run so none of them are silently forgotten. The server itself
owns no timer and no reaper.

For a timed gate, `conductor_run_status` adds `deadline` (Unix seconds), a
freshly computed, never-negative `remaining_seconds`, the gate's `prompt_id`
and its declared `timeout` fallback to the `gate` block. The status still
comes from the run's events: `remaining_seconds: 0` with `status: "at-gate"`
means a recorded resolution is pending; a human answer may already have won
before the deadline, so zero remaining time does not establish a timeout.
To let a caller choose the timeout, author it as an ordinary workflow input, for example
`timeout: {after: "{{ workflow.input.gate_timeout }}", choose: reject}` with
`gate_timeout` declared `default: ""` (empty disables it); the caller passes
it like any other input. This never skips the gate: until the deadline a
human can still answer it.

### Log tools return links, never contents (DD12)

`conductor_run_logs` (the `diagnose` toolset) returns `resource_link`
content blocks pointing at a run's `.bg.stderr.log`, `.bg.stdout.log`, and
`.events.jsonl`, plus bounded metadata (`size`, `modified_at`, `exists`)
and the terminal record's error type/message — **never file contents**,
regardless of size. Conductor has no redaction layer today, and these
files (including `runtime.tool_output` spill files) may contain secrets;
returning only paths routes the read through the consent boundary the
user already configured for their host's own file tools, rather than
Conductor becoming an unredacted exfiltration surface. A host with no
file-reading tool simply cannot follow the link — better than the
alternative of a globbed temp directory, but still a real limitation.

### Tool payloads are withheld by default (R4)

`conductor_run_events` (the `introspect` toolset) reduces each tool call's
`arguments` and `result` to `{name, status, byte_size}` by default —
`byte_size` is computed from the original serialized payload, so a caller
learns the size of what it is not being shown. Pass `--introspect-full`
at server startup to restore the original arguments and results. This
does **not** affect `conductor_node_detail`, which returns a run's prompt
and output in full regardless — that toolset's activity lines never
carried tool payloads to begin with.

### stdio only (DD9)

No Streamable HTTP transport or OAuth. stdio is what every current
MCP host already spawns, needs no auth story beyond process ownership,
and has no observed tool-call timeout. `web/auth.py`'s existing token-file
model is the intended reuse point when HTTP transport lands.

### R1: completed runs are now visible by default

Every `conductor mcp serve` invocation launches a real `conductor run`
under the hood, and that run now writes a **terminal record** on exit —
which means `conductor status`, `conductor fleet list`, and the Fleet
TUI's History screen all gained a completed-runs section as a side effect
of this feature shipping, not something opt-in to this server. See the
[CHANGELOG](../CHANGELOG.md) and
[`conductor status`](cli-reference.md#conductor-status) /
[`conductor fleet list`](cli-reference.md#conductor-fleet-list) for the
full scope-change description and the `--live` flag that restores the
pre-change behavior.

## See Also

- [MCP Tools](mcp-tools.md) — the mirror image: Conductor workflows
  *calling* MCP tools via `runtime.mcp_servers`.
- [`conductor mcp serve`](cli-reference.md#conductor-mcp-serve) — full CLI
  flag reference.
- [Fleet Manager](fleet.md) — `conductor fleet`, terminal records, and
  retention, which every MCP-launched run participates in identically to
  a CLI-launched one.
- [Workflow Syntax Reference](workflow-syntax.md) — the full schema,
  including the `mcp:` block.
- [`conductor doctor`](cli-reference.md#conductor-doctor) — inspect what a
  server *would* expose without attaching a host.
