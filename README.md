# Conductor

A CLI tool for defining and running multi-agent workflows with the GitHub Copilot SDK and Anthropic Claude.

[![CI](https://github.com/microsoft/conductor/actions/workflows/ci.yml/badge.svg)](https://github.com/microsoft/conductor/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/python-3.12+-blue.svg)](https://www.python.org/downloads/)

## Why Conductor?

Conductor makes multi-agent workflows — code review pipelines, research-then-synthesize flows, plan-then-implement loops — **repeatable, deterministic, and version-controlled**. You define your agents, their prompts, and the routing between them in a single YAML file:

- **Repeatable** — Same inputs follow the same path through the same agents.
- **Deterministic** — Routing uses Jinja2 templates and expression evaluation. First matching condition wins. No LLM in the orchestration loop, no tokens spent deciding what runs next.
- **Source-controlled** — Plain YAML files. Diff workflows in pull requests, version them with your code, run them the same way locally and in CI.

## Features

- **YAML-based workflows** - Define multi-agent workflows in readable YAML
- **Multiple providers** - GitHub Copilot, OpenAI and Anthropic Claude, plus experimental Apple Foundation Models, Claude Agent SDK, NousResearch Hermes and Azure Container Apps sandboxed execution; Cursor CLI and Antigravity CLI are also experimental, with seamless switching
- **Parallel execution** - Run agents concurrently (static groups or dynamic for-each)
- **Sub-workflow composition** - Reusable sub-workflows with templated `input_mapping`, usable inside `for_each` groups for dynamic fan-out
- **Script steps** - Run shell commands and route on exit code or parsed JSON stdout
- **Set steps** - Bind one or more Jinja2-evaluated values into the context (no LLM, no subprocess) for derived flags, computed defaults, and constants reused by many later prompts
- **MCP steps** - Call MCP server tools directly without an LLM (deterministic execution, zero prompt tokens, and structured envelope routing)
- **Terminate steps** - Explicit terminal step with `status` (`success`/`failed`) and structured `reason` — distinguishable from the default `$end` path in CLI exit codes, dashboard state, and event logs
- **Dialog mode** - Agents can pause for multi-turn conversation when uncertain
- **Reasoning effort** - Unified `reasoning.effort` (low/medium/high/xhigh/max) per agent or workflow-wide, translated to each provider's native API
- **Copilot Fusion and Auto routing** - `model: fusion` with `fusion_tier` (standard/high/max) or `model: auto` with `auto_tier`, per agent or workflow-wide; see [configuration](docs/configuration.md#copilot-fusion-and-auto-routing)
- **Workspace instructions** - Auto-discover and inject `AGENTS.md` / `CLAUDE.md` / `.github/copilot-instructions.md` into every agent's prompt
- **Conditional routing** - Route between agents based on output conditions
- **Human-in-the-loop** - Pause for human decisions with Markdown-rendered prompts and clickable file links
- **Safety limits** - Max iterations and timeout enforcement
- **[Web dashboard](#web-dashboard)** - Real-time workflow visualization with interactive DAG graph, breadcrumb navigation into sub-workflows, live streaming, and in-browser human gates
- **[Fleet Manager](#fleet-manager-tui)** - An interactive TUI over every running `conductor` process (foreground, `--web`, or `--web-bg`): live status, tokens and cost, gate alerts you can answer, step-level drill-down, and launching new runs — plus non-interactive `conductor stop` / `conductor fleet list`
- **[Background monitors](#background-monitors)** - `conductor service` keeps monitor workflows running under a per-user supervisor (launchd, systemd user unit, or Task Scheduler), restarting them with backoff and adopting them across restarts
- **Validation** - Catches stale template references, missing inputs, and undeclared dependencies before runtime
- **OpenTelemetry tracing**: Export detailed workflow execution traces to OTLP collectors, such as Jaeger or Tempo, with native Pydantic AI and Copilot CLI span correlation.

## Installation

### Quick Install (Recommended)

**macOS / Linux:**
```bash
curl -sSfL https://aka.ms/conductor/install.sh | sh
```

**Windows (PowerShell):**
```powershell
irm https://aka.ms/conductor/install.ps1 | iex
```

On Windows on ARM64, install with an x64 Python instead; see [Windows ARM64](#windows-arm64).

The installer checks for [uv](https://docs.astral.sh/uv/) (installs it if missing), fetches the latest release with pinned dependencies, and verifies integrity via SHA-256 checksum.

### Updating

`conductor update` checks for a newer release and tells you the one-line command to upgrade. Upgrades happen via the install script — the same script you used to install — because in-process self-upgrade is unreliable on Windows (the running Python interpreter sits inside the venv that needs replacing).

```bash
conductor update
```

To upgrade, run the install script in a **new shell** (not from inside a running `conductor` process):

**macOS / Linux:**
```bash
curl -sSfL https://aka.ms/conductor/install.sh | sh
```

**Windows (PowerShell):**
```powershell
irm https://aka.ms/conductor/install.ps1 | iex
```

Or skip the copy-paste with `--apply`:

```bash
conductor update --apply
```

`--apply` launches the install script automatically — on Windows it opens in a new console window so you can watch progress; on macOS/Linux it replaces the current process. Either way, the running `conductor` exits before the installer touches the venv, so file locks release cleanly.

**Optional extras survive the upgrade.** `uv tool install --force` replaces the tool's entire requirement set, so an upgrade that named no extras used to silently uninstall `[tui]`, `[aca]` or `[service]`. Both install scripts now read the existing install's uv receipt and carry those extras forward, and `conductor update` tells you which ones it found. To add one during an upgrade, or to drop back to a bare install:

```bash
curl -sSfL https://aka.ms/conductor/install.sh | sh -s -- --extras tui
curl -sSfL https://aka.ms/conductor/install.sh | sh -s -- --no-preserve-extras
```

```powershell
$env:CONDUCTOR_INSTALL_EXTRAS = 'tui'; irm https://aka.ms/conductor/install.ps1 | iex
```

The install script handles file-lock safety (process detection, stale-file cleanup, and on Windows a rename-fallback when the venv directory can't be removed), retries with backoff, and verifies the installed version after install. If your shell ever gets into a bad state from a failed update, re-running the install script is always the right next step.

**[`conductor service`](#background-monitors) is handled for you.** Before replacing anything, the install script finds the per-user registration (launchd, systemd user unit or Task Scheduler task), stops and persistently disables it, upgrades, then re-registers it with the new environment. A previously enabled registration is restarted, even if inactive; one disabled with `conductor service stop` stays disabled (its registration is refreshed without starting it). If the upgrade fails, the saved registration is restored after confirmed shutdown and supervision resumes only if it was previously enabled and its environment still works. Recovery snapshots are retained when recovery is incomplete, not simply when supervision is not resumed. The registration must belong to the Conductor home being upgraded: for a custom home, run the installer with the same `CONDUCTOR_HOME` (`--force` does not bypass this check). On Windows, `conductor update --apply` runs the installer asynchronously in a new window: the command returning does not mean the upgrade (or the service refresh) has finished. Stopping supervision leaves monitor runs alive, but the installer's process check may stop them: only surviving runs are adopted; terminated runs restart according to policy. See [docs/service.md](docs/service.md#upgrading-conductor).

Conductor periodically checks GitHub for newer releases (cached for 24 hours under `~/.conductor/update-check.json`) and prints a one-line hint when one is available. To silence the hint permanently — for example when you manage upgrades through a package manager or company-mirrored install — set `CONDUCTOR_NO_UPDATE_CHECK=1` in your shell environment. The check is also skipped automatically for non-TTY invocations, `--silent` mode, the `update` subcommand, and `--help` / `--version`.

### Manual Install

```bash
# Install from GitHub
uv tool install git+https://github.com/microsoft/conductor.git

# Run the CLI
conductor run workflow.yaml

# Or run directly without installing
uvx --from git+https://github.com/microsoft/conductor.git conductor run workflow.yaml

# Install a specific branch, tag, or commit
uv tool install git+https://github.com/microsoft/conductor.git@branch-name
uv tool install git+https://github.com/microsoft/conductor.git@v1.0.0
uv tool install git+https://github.com/microsoft/conductor.git@abc1234
```

### Using pipx

```bash
pipx install git+https://github.com/microsoft/conductor.git
conductor run workflow.yaml

# Install a specific branch or tag
pipx install git+https://github.com/microsoft/conductor.git@branch-name
```

### Using pip

```bash
pip install git+https://github.com/microsoft/conductor.git
conductor run workflow.yaml

# Install a specific tag or commit
pip install git+https://github.com/microsoft/conductor.git@v1.0.0
```

### Installing behind a proxy or private package index

Conductor's dependencies are resolved from the public Python package index
(`pypi.org` / `files.pythonhosted.org`). Some networks — corporate or otherwise
managed devices in particular — block direct access to public package
registries and require every package to come from an internal mirror or proxy.

Conductor ships **no default mirror** and never redirects your packages on its
own. Point your package manager at whichever index your organization provides
and the normal install commands work unchanged.

**uv** (used by the install scripts, `uv tool install`, and `conductor update`):

```bash
# macOS / Linux
export UV_DEFAULT_INDEX="internal=https://<your-index-host>/simple/"
curl -sSfL https://aka.ms/conductor/install.sh | sh
```

```powershell
# Windows -- for this shell only
$env:UV_DEFAULT_INDEX = "internal=https://<your-index-host>/simple/"
irm https://aka.ms/conductor/install.ps1 | iex

# Windows -- persist for future shells (then open a new terminal)
setx UV_DEFAULT_INDEX "internal=https://<your-index-host>/simple/"
```

The `internal=` prefix names the index. The name is optional for a plain
public mirror, but it is what credential environment variables key off — so
naming it up front saves reconfiguring later.

Persist the setting in your shell profile (or with `setx`) so later upgrades
and `conductor update --apply` inherit it. uv also reads a config file if you
prefer that to an environment variable — `~/.config/uv/uv.toml` on macOS/Linux,
`%APPDATA%\uv\uv.toml` on Windows:

```toml
[[index]]
name = "internal"
url = "https://<your-index-host>/simple/"
default = true
```

**pipx / pip** (only if you install via the `pipx` or `pip` sections above):

```bash
pip config set global.index-url https://<your-index-host>/simple/
```

> **uv does not read pip's configuration.** Setting `pip config set
> global.index-url` alone has no effect on the install scripts, `uv tool
> install`, or `conductor update` — those need `UV_DEFAULT_INDEX` (or
> `uv.toml`). Configure both if you use both toolchains.

If pip already works through the required mirror, you can bridge its configured
URL into uv without copying or printing credentials:

```bash
# macOS / Linux
pip_index="$(pip config get global.index-url 2>/dev/null || true)"
if [ -n "$pip_index" ]; then
    export UV_DEFAULT_INDEX="internal=${pip_index}"
    curl -sSfL https://aka.ms/conductor/install.sh | sh
else
    printf '%s\n' 'No pip global.index-url; use the approved mirror URL above.'
fi
```

```powershell
# Windows
$pipIndex = pip config get global.index-url 2>$null
if ($pipIndex) {
    $env:UV_DEFAULT_INDEX = "internal=$pipIndex"
    irm https://aka.ms/conductor/install.ps1 | iex
} else {
    Write-Host "No pip global.index-url; use the approved mirror URL above."
}
```

If the index requires credentials, uv accepts them inline in the URL or via
`UV_INDEX_INTERNAL_USERNAME` / `UV_INDEX_INTERNAL_PASSWORD` — where `INTERNAL`
is the index name from the `internal=` prefix (or the `name` key) above,
upper-cased. See
[uv's index documentation](https://docs.astral.sh/uv/concepts/indexes/#providing-credentials-directly).

When an install fails because the index is unreachable, the install scripts say
so explicitly and skip their retry backoff — retrying cannot fix a blocked
index. Two related cases are reported separately rather than being blamed on
the index:

- **A blocked `github.com`.** The installer fetches Conductor itself from git,
  and uv words that failure the same way it words an index failure. No index
  setting fixes it, so the scripts say so and point at github.com instead.
- **A transient connection blip.** These still get the full retry schedule,
  since unlike a policy block they can genuinely heal.

If the error mentions a certificate, your network is inspecting TLS — trust
your organization's root CA via `SSL_CERT_FILE`, or set `UV_SYSTEM_CERTS=1` to
use the system trust store. For uv versions older than 0.11, use the legacy
`UV_NATIVE_TLS=1` setting. If the error mentions a proxy (`407`), set
`HTTPS_PROXY` / `NO_PROXY` as well as the index URL. Do not work around the
block by disabling security tooling; ask your IT or platform team for the
approved index endpoint.

### Windows ARM64

Conductor does not install natively on Windows on ARM64 yet. Install it with
an x64 Python instead, which Windows 11 runs under emulation.

Some of Conductor's dependencies publish no Windows ARM64 wheels, so with an
ARM64 Python uv has to compile them from source, which needs a Rust toolchain
and native build tools. Release 0.1.52 failed this way on `tiktoken`
(`error: can't find Rust compiler`), pulled in through
`pydantic-ai-slim[openai]`. Conductor never used it, and later releases no
longer depend on it. `cryptography` remains a blocker: `mcp` needs it (through
`pyjwt[crypto]`), and the ACA/MSAL dependency chain keeps it below version 51,
whose locked release has no Windows ARM64 wheel. Installing Rust alone is not a
complete toolchain fix.

Select an x64 Python with uv's own `UV_PYTHON` setting, then run the installer:

```powershell
$env:UV_PYTHON = 'cpython-3.12-windows-x86_64-none'
irm https://aka.ms/conductor/install.ps1 | iex
```

uv downloads that x64 CPython if it is not already installed. To use an x64
Python you already have, give its absolute path, quoted:

```powershell
$env:UV_PYTHON = 'C:\Program Files\Python312\python.exe'
irm https://aka.ms/conductor/install.ps1 | iex
```

- `UV_PYTHON` selects the interpreter uv installs Conductor with, not whichever
  `python` happens to be on `PATH`.
- `$env:UV_PYTHON` lasts for the current shell only. Set it again for later
  upgrades, or persist it with `setx UV_PYTHON "cpython-3.12-windows-x86_64-none"`
  and open a new terminal. `conductor update --apply` passes it on to the
  installer it launches.
- Setting it does not migrate an existing install. If the installer reports
  that Conductor is already up to date, it has changed nothing, and the
  installed environment keeps the architecture it was built with.

When an install on an ARM64 machine fails while building one of these packages,
the Windows installer prints the uv output followed by these steps. It never
changes your Python selection on its own.

### Use the Conductor skill in Claude Code or Copilot CLI

This repo doubles as a single-plugin marketplace that ships the `conductor`
skill from `plugins/conductor/skills/conductor/`. The skill teaches the
assistant the workflow YAML schema, CLI commands, and execution model.

**Claude Code:**

```text
/plugin marketplace add microsoft/conductor
/plugin install conductor@conductor
```

**GitHub Copilot CLI** (`gh skill` requires GitHub CLI 2.91+, public preview):

```bash
gh skill install microsoft/conductor conductor
```

The plugin ships only markdown — no executables, hooks, or MCP servers — so
trust verification is straightforward.

## Quick Start

### 1. Create a workflow file

```yaml
# my-workflow.yaml
workflow:
  name: simple-qa
  description: A simple question-answering workflow
  entry_point: answerer

agents:
  - name: answerer
    model: gpt-5.5
    prompt: |
      Answer the following question:
      {{ workflow.input.question }}
    output:
      answer:
        type: string
    routes:
      - to: $end

output:
  answer: "{{ answerer.output.answer }}"
```

### 2. Run the workflow

```bash
conductor run my-workflow.yaml --input question="What is Python?"
```

### 3. View the output

```json
{
  "answer": "Python is a high-level, interpreted programming language..."
}
```

## Web Dashboard

Conductor includes a built-in real-time web dashboard that lets you visualize and interact with your workflows as they run. Launch it with `--web`:

```bash
conductor run workflow.yaml --web --input question="What is Python?"
```

![Web Dashboard](docs/img/web-dashboard.png)

**Key features:**

- **Interactive DAG graph** — Zoomable, draggable workflow graph with animated edges showing execution flow and conditional routing
- **Live agent streaming** — Watch agent reasoning, tool calls, and outputs stream in real-time as each step executes
- **Resizable layout** — Resizable panels for pending decisions, the graph, agent detail, and a tabbed output pane (Log, Activity, Output)
- **In-browser human gates** — Respond to human-in-the-loop decision points directly in the dashboard, no terminal needed
- **Pending decisions** — An auto-opening side panel lists waiting `human_gate` and `questions` steps at every sub-workflow depth; select one to expand and center it in the root graph
- **Per-node detail** — Click any node to see its prompt, metadata (model, tokens, cost), activity stream, and output
- **Mid-run guidance** — Send a correction to a running workflow — via the dashboard's **Guide** button or `conductor guide --text "..."` — without stopping it first. Works with both `--web` and `--web-bg`.
- **Background mode** — Run with `--web-bg` to start the dashboard in the background, print the URL, and exit. Use `conductor stop` to shut it down later and `conductor status` to list what's running.

```bash
# Run in background — prints dashboard URL and exits
conductor run workflow.yaml --web-bg --input topic="AI in healthcare"

# Send mid-run guidance to a running background workflow
conductor guide --text "Prefer Python 3.12 examples"

# Stop a background workflow
conductor stop
```

## Fleet Manager (TUI)

The dashboard shows you one run in depth. The **Fleet Manager** shows you *every* run at once — and it's where you go when something needs you. Launch it with `conductor fleet`:

```bash
# One-time: the TUI ships as an optional extra.
curl -sSfL https://aka.ms/conductor/install.sh | sh -s -- --extras tui
conductor fleet
```

> The install command depends on how you installed Conductor. Running `conductor fleet`
> without the extra prints the one that works on your machine — pinned to the version
> you are running and carrying any extras you already have, because `uv tool install
> --force` replaces the tool's whole requirement set. `conductor update` carries them
> forward for the same reason.

![Fleet Manager](docs/img/fleet-manager.png)

> **TUI = breadth. Dashboard = depth.**
>
> The TUI answers *"what's happening across my fleet, and what needs me?"* The dashboard answers *"what exactly is this one run doing?"* They compose — press `w` on any run to open its dashboard in a browser.

**Key features:**

- **Every run is discoverable** — Foreground, `--web`, and `--web-bg` runs all appear. Previously only `--web-bg` runs were visible to `conductor stop`; a plain `conductor run` had to be hunted down and killed by hand.
- **Live fleet table** — Each run's status, current step, elapsed time, tokens, cost, and a token-burn sparkline, polled continuously and sorted by recency
- **Gates that find you** — A run blocked on a human gate is badged in the table and fires a terminal bell, so a waiting workflow doesn't sit unnoticed. Press `g` to answer it without leaving the TUI.
- **Drill down** — `enter` opens a run's per-agent breakdown, then `enter` again on any step shows what it actually did: its input, output, and activity stream
- **Launch new runs** — `n` builds a form from a workflow's declared `input:` block and starts it in the background, so the TUI both watches and starts work
- **Browse and re-run** — Providers and model diagnostics (`p`), registries and their workflows (`r`), and History (`h`) for finished runs, which hands off to `conductor replay`
- **Kill safely** — `k` stops the selected run, `K` the whole fleet. Both confirm first, and a foreground run is named explicitly, since stopping one discards in-flight progress unless periodic checkpoints are enabled.

```bash
# Not interactive? These need no extra dependency:
conductor fleet list           # table of every live run
conductor stop                 # stop the only running workflow, or list them
conductor fleet prune          # bound the event logs in $TMPDIR/conductor
```

See [docs/fleet.md](docs/fleet.md) for every screen, key binding, the status vocabulary, and retention settings.

## Background Monitors

Run monitor workflows in the background with `conductor service`. Declare them in `~/.conductor/service.yaml`:

```yaml
monitors:
  pr-monitor:                       # long-lived: one run, kept alive
    workflow: ./workflows/pr-monitor.yaml
    cwd: ~/src/my-repo
    inputs:
      repo: owner/name
  nightly-triage:                   # scheduled: one fresh pass per occurrence
    workflow: triage@team
    schedule: "0 2 * * *"           # or a duration such as 15m
    pass_timeout: 1h
```

```bash
conductor service install    # register and start the per-user supervisor
conductor service status     # supervisor heartbeat and every monitor's run
conductor service trigger nightly-triage   # run one scheduled pass now
conductor service pause pr-monitor         # launch nothing new; its run keeps going
conductor service resume pr-monitor        # launch again (owed work and backoff kept)
conductor service stop       # stop supervising; runs keep going
```

A long-lived monitor gets exactly one `--web-bg` run, restarted with capped backoff when it ends and adopted (not duplicated) when the supervisor restarts. A scheduled monitor gets a fresh single-pass run at each occurrence of its duration or cron schedule: failed passes retry with backoff, an occurrence that arrives while a pass is still running is skipped or queued, missed occurrences run once, and human gates fail the pass by default instead of waiting unattended. `trigger`, `pause` and `resume` act on one monitor through the running supervisor without editing `service.yaml`. `conductor fleet` groups a monitor's passes into one row. Scheduled monitors need the optional `service` extra (`--extras service` with the install scripts). See [docs/service.md](docs/service.md) for the configuration reference, scheduling, restart policies, and platform notes.

## Providers

Conductor supports multiple AI providers. Choose based on your needs:

| Feature | Copilot | OpenAI | Claude | Claude Agent SDK | Hermes | ACA | Apple |
|---------|---------|--------|--------|------------------|--------|-----|-------|
| **Tier** | Stable | Stable | Stable | Experimental | Experimental | Experimental | Experimental |
| **Pricing** | Subscription | Pay-per-token | Pay-per-token | Subscription | Pay-per-token (via hermes) | Subscription + ACA compute | No model API charge |
| **Context Window** | Per-model | Per-model | Per-model | Per-model | Per-model | Per-model (inner Copilot) | Reported by macOS |
| **Tool Support (MCP)** | Yes | Yes (stdio) | Yes (stdio) | Yes (built-in) | No (hermes internal tools) | Yes (always forwarded, not allowlisted) | Yes (stdio, HTTP, SSE) |
| **Streaming** | Yes | Yes | Yes | Yes | No | Yes | No |
| **Best For** | Heavy usage, tools | OpenAI ecosystem, pay-per-use | Large context, pay-per-use | Full Claude Code toolset | Multi-provider model access | Untrusted/isolation-sensitive agents | Short on-device tasks |

### Using Apple Foundation Models (Experimental)

On Apple Silicon with macOS 27+ and Apple Intelligence ready, use
`workflow.runtime.provider: apple`. The system model runs on-device with no
cloud fallback. MCP tools and other agents can still send data elsewhere.
See [setup and repair](docs/providers/apple.md) and the
[tool-free classifier](examples/apple-classifier.yaml).

```bash
conductor doctor --provider apple --check
conductor run examples/apple-classifier.yaml --input message="Export crashes."
```

The experimental [Cursor CLI](docs/providers/cursor.md) and
[Antigravity CLI](docs/providers/antigravity.md) providers also stream agent and
tool events. They have no per-agent allowlists or workflow MCP injection, and
authored `tools: []` is refused because their read-only modes retain tools.
Permission escalation is opt-in; `working_dir` is not a sandbox.

### Using Copilot

```yaml
workflow:
  runtime:
    provider: copilot
    default_model: gpt-5.5
```

Copilot is the default provider — `runtime.provider` can be omitted entirely. Requires an active GitHub Copilot subscription and the GitHub CLI authenticated (`gh auth login`). The Copilot SDK downloads a matching Copilot CLI on first use; if you point `COPILOT_CLI_PATH` at your own CLI instead, it must be Copilot CLI 1.0.113 or later.

### Using OpenAI

```yaml
workflow:
  runtime:
    provider: openai
    default_model: gpt-5.6-terra
```

Set your API key: `export OPENAI_API_KEY=sk-...`

### Using Claude

```yaml
workflow:
  runtime:
    provider: claude
    default_model: claude-sonnet-5
```

Set your API key: `export ANTHROPIC_API_KEY=sk-ant-...`

### Using Claude Agent SDK (Experimental)

```yaml
workflow:
  runtime:
    provider: claude-agent-sdk
    default_model: claude-sonnet-5
```

Requires the `claude` CLI to be installed and authenticated. Install the SDK: `uv add 'claude-agent-sdk>=0.2.140'`

> **Note:** `runtime.mcp_servers` is supported — servers are translated into the SDK's own MCP config and attach alongside the built-in `claude_code` preset (a narrowing per-server `tools:` filter is refused, since the SDK cannot enforce one). Per-agent tool allowlists are not bridged: a workflow-level `tools:` block is rejected at `conductor validate` for any agent that omits `tools:` (it would otherwise inherit a list the CLI can't map). Omit `tools:` to grant the full `claude_code` preset; an agent's `tools: []` disables the built-in tools, though declared MCP servers still attach.

### Using Hermes (Experimental)

```yaml
workflow:
  runtime:
    provider: hermes
    default_model: anthropic/claude-sonnet-5
```

Install the library: `pip install hermes-agent`

### Using ACA (Experimental)

```yaml
workflow:
  runtime:
    provider:
      name: aca
      pool_endpoint: "https://my-agent-pool.example.westus2.azurecontainerapps.io"
      inner_provider: copilot
    default_model: gpt-5.6-terra
```

The `aca` provider delegates an agent's entire agentic loop, tools, and MCP calls to a remote **Azure Container Apps dynamic-sessions sandbox** instead of running it on the host — useful for untrusted or isolation-sensitive agents (e.g. running arbitrary generated code). Unlike the other providers, `aca` requires the structured `provider:` form with a `pool_endpoint` pointing at an operator-provisioned ACA session pool (`scripts/aca/provision-pool.sh`) and `azure-identity` for authentication. Resolves its inner Copilot credential automatically via `COPILOT_PROVIDER_BASE_URL` → `COPILOT_GITHUB_TOKEN`/`GH_TOKEN`/`GITHUB_TOKEN` → `gh auth token`, so a `gh`-authenticated operator needs no ACA-specific setup. See [`examples/aca-coding-agent.yaml`](examples/aca-coding-agent.yaml) for a full end-to-end example.

**See also:** [OpenAI Documentation](docs/providers/openai.md) | [Claude Documentation](docs/providers/claude-provider.md) | [Hermes Documentation](docs/providers/hermes.md) | [ACA Documentation](docs/providers/aca.md) | [Provider Comparison](docs/providers/comparison.md) | [Migration Guide](docs/providers/migration.md)

### Using a Local / Custom LLM Endpoint (Ollama, vLLM, Azure OpenAI, ...)

`runtime.provider` also accepts a structured object that routes the
Copilot SDK at any OpenAI-compatible / Azure / Anthropic-shaped endpoint.
Useful for local inference (Ollama, vLLM, LM Studio) and managed
deployments (Azure OpenAI):

```yaml
workflow:
  runtime:
    provider:
      name: copilot
      type: openai                          # openai | azure | anthropic
      wire_api: completions                 # completions | responses
      base_url: http://localhost:11434/v1
      api_key: ${OPENAI_API_KEY:-ollama}
    default_model: llama3.1                 # match your endpoint's model name
```

The structured form is opt-in: a bare `provider: copilot` keeps the
default GitHub Copilot routing. See
[`examples/copilot-local-llm.yaml`](examples/copilot-local-llm.yaml) for
the full example (including an Azure OpenAI variant) and
[Configuration Guide → Custom Provider Routing](docs/configuration.md#custom-provider-routing-ollama--vllm--azure-openai)
for environment-variable fallbacks, security notes, and validator rules.

## CLI Reference

### `conductor run`

Execute a workflow from a YAML file.

```bash
conductor run <workflow.yaml> [OPTIONS]
```

| Option | Description |
|--------|-------------|
| `-i, --input NAME=VALUE` | Workflow input (repeatable) |
| `-m, --metadata KEY=VALUE` | Workflow metadata (repeatable; surfaced in `workflow_started`) |
| `--workspace-instructions` | Auto-discover `AGENTS.md` / `CLAUDE.md` / `.github/copilot-instructions.md` and prepend to every agent prompt |
| `--instructions PATH` | Explicit instructions file (repeatable) |
| `-p, --provider PROVIDER` | Override provider |
| `--dry-run` | Preview execution plan |
| `--skip-gates` | Auto-select at human gates |
| `--web` | Start real-time web dashboard |
| `--web-bg` | Run in background, print dashboard URL, exit |
| `--web-port PORT` | Port for web dashboard (0 = auto) |
| `-l, --log-file PATH` | Write logs to file |

Output verbosity is controlled by **root-level options**, which must appear
*before* the subcommand:

```bash
conductor --quiet run workflow.yaml    # -q: minimal output (agent lifecycle and routing only)
conductor --silent run workflow.yaml   # -s: no progress output (JSON result only)
```

### `conductor validate`

Validate a workflow file without executing.

```bash
conductor validate <workflow.yaml>
```

### `conductor fleet`

Discover and manage every running `conductor` process — foreground,
`--web`, or `--web-bg`. See [Fleet Manager](#fleet-manager-tui) above for
the interactive TUI; these need no extra dependency:

```bash
conductor stop                # stop the only running workflow, or list them
conductor fleet list          # non-interactive table of every live run
conductor fleet               # interactive TUI (requires the `tui` extra)
```

See [docs/fleet.md](docs/fleet.md) for the TUI's screens, key bindings, and
status vocabulary.

**Full CLI documentation:** [docs/cli-reference.md](docs/cli-reference.md)

## Workflow Registries

Conductor supports named workflow registries — GitHub repos or local directories
containing shared workflows. Configure a registry once, then run workflows by
short name.

### Quick start

```bash
# Add a registry
conductor registry add official myorg/conductor-workflows --default

# List available workflows
conductor registry list official

# Run a workflow from the registry
conductor run qa-bot                       # latest from default registry
conductor run 'qa-bot@official#v1.2.3'     # specific tag (quote the #)
conductor run 'qa-bot@official#main'       # branch HEAD (re-resolved on fetch)
```

See [docs/design/registry.md](docs/design/registry.md) for the full design.

## Examples

See the [`examples/`](./examples/) directory for complete workflows:

| Example | Description |
|---------|-------------|
| [simple-qa.yaml](./examples/simple-qa.yaml) | Basic single-agent Q&A |
| [for-each-simple.yaml](./examples/for-each-simple.yaml) | Dynamic parallel processing |
| [parallel-research.yaml](./examples/parallel-research.yaml) | Static parallel execution |
| [design-review.yaml](./examples/design-review.yaml) | Human gate with loop pattern |
| [script-step.yaml](./examples/script-step.yaml) | Script step with exit_code routing |
| [set-step.yaml](./examples/set-step.yaml) | Set step deriving named values + boolean-routed branching |
| [mcp-step.yaml](./examples/mcp-step.yaml) | Direct MCP tool execution with structured routing and error handling |
| [wait-step.yaml](./examples/wait-step.yaml) | Wait step + script for a polling loop-back pattern |
| [wait-smoke.yaml](./examples/wait-smoke.yaml) | Minimal wait-only smoke test (no provider required) |
| [terminate.yaml](./examples/terminate.yaml) | Explicit `type: terminate` with success and failure paths |

**More examples and running instructions:** [examples/README.md](./examples/README.md)

## Documentation

| Document | Description |
|----------|-------------|
| [Workflow Syntax](./docs/workflow-syntax.md) | Complete YAML schema reference |
| [CLI Reference](./docs/cli-reference.md) | Full command-line documentation |
| [Fleet Manager](./docs/fleet.md) | `conductor fleet` TUI: screens, key bindings, gate resolvability, retention |
| [Conductor Service](./docs/service.md) | `conductor service`: keep monitor workflows running in the background |
| [Parallel Execution](./docs/parallel-execution.md) | Static parallel groups |
| [Dynamic Parallel](./docs/dynamic-parallel.md) | For-each groups and array processing |
| [OpenAI Provider](./docs/providers/openai.md) | OpenAI setup and configuration |
| [Apple Provider](./docs/providers/apple.md) | On-device model, MCP permissions and limits |
| [Claude Provider](./docs/providers/claude-provider.md) | Claude setup and configuration |
| [Hermes Provider](./docs/providers/hermes.md) | Hermes setup and configuration |
| [ACA Provider](./docs/providers/aca.md) | Azure Container Apps sandboxed execution setup and configuration |
| [Provider Comparison](./docs/providers/comparison.md) | Copilot vs Claude vs Hermes decision guide |

## Development

Contributor guides covering each subsystem's invariants, change checklists, and
regression tests live in [docs/development/](docs/development/README.md).

### Prerequisites

- Python 3.12+
- [uv](https://github.com/astral-sh/uv) for dependency management

### Setup

```bash
git clone https://github.com/microsoft/conductor.git
cd conductor
make dev
```

### Windows

On Windows, use `uv` directly instead of `make`:

```powershell
uv sync --all-extras    # instead of make dev
uv run pytest -n 4 --dist loadfile -m "not real_api and not install_scripts and not performance"
uv run pytest -n 0 -m "not real_api and not install_scripts and not performance"  # serial debugging
uv run ruff check .     # instead of make lint
uv run ruff format .    # instead of make format
```

**Copilot CLI path:** Windows `subprocess` cannot resolve `.bat`/`.ps1` wrappers by name alone. If you see `[WinError 2] The system cannot find the file specified` when running workflows, set the full path to the Copilot CLI:

```powershell
# Find your copilot CLI
Get-Command copilot* | Format-Table Name, Source

# Set the path (use the .cmd variant from npm)
$env:COPILOT_CLI_PATH = "C:\Users\<you>\AppData\Roaming\npm\copilot.cmd"
```

### Common Commands

```bash
make test             # Run tests in parallel (4 workers by default)
make test-cov         # Run tests in parallel with coverage
PYTEST_WORKERS=0 make test  # Run tests serially for debugging
make lint             # Check linting
make format           # Auto-fix and format code
make typecheck        # Type check
make check            # Run all checks (lint + typecheck)
make validate-examples  # Validate all example workflows
```

### Code Style

- [Ruff](https://github.com/astral-sh/ruff) for linting and formatting
- [ty](https://github.com/astral-sh/ty) for type checking
- Google-style docstrings

## Contributing

This project welcomes contributions and suggestions.  Most contributions require you to agree to a
Contributor License Agreement (CLA) declaring that you have the right to, and actually do, grant us
the rights to use your contribution. For details, visit [Contributor License Agreements](https://cla.opensource.microsoft.com).

When you submit a pull request, a CLA bot will automatically determine whether you need to provide
a CLA and decorate the PR appropriately (e.g., status check, comment). Simply follow the instructions
provided by the bot. You will only need to do this once across all repos using our CLA.

This project has adopted the [Microsoft Open Source Code of Conduct](https://opensource.microsoft.com/codeofconduct/).
For more information see the [Code of Conduct FAQ](https://opensource.microsoft.com/codeofconduct/faq/) or
contact [opencode@microsoft.com](mailto:opencode@microsoft.com) with any additional questions or comments.

To submit a pull request, follow these steps:

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Make your changes
4. Add a changelog fragment in `changelog.d/` if your change is user-facing (see below)
5. Run tests and checks (`make test && make check`)
6. Commit your changes (`git commit -m 'Add amazing feature'`)
7. Push to the branch (`git push origin feature/amazing-feature`)
8. Open a Pull Request

<a id="changelog"></a>
### Changelog fragments

Every pull request with user-facing changes must include a changelog fragment under `changelog.d/`. Never edit `CHANGELOG.md` directly in a pull request. Maintainers can apply the `changelog-not-required` label to exempt trivial, internal, or bootstrap changes from both the fragment requirement and the `CHANGELOG.md` edit prohibition (any fragments present are still validated).

Name your fragment `<issue>.<category>.md` (e.g. `392.added.md`) or `+<slug>.<category>.md` (e.g. `+my-feature.added.md`), where category is one of `added`, `fixed`, `changed`, or `removed`. See [`changelog.d/README.md`](changelog.d/README.md) for the full fragment contract and examples.

## Trademarks

This project may contain trademarks or logos for projects, products, or services. Authorized use of Microsoft
trademarks or logos is subject to and must follow
[Microsoft's Trademark & Brand Guidelines](https://www.microsoft.com/legal/intellectualproperty/trademarks/usage/general).
Use of Microsoft trademarks or logos in modified versions of this project must not cause confusion or imply Microsoft sponsorship.
Any use of third-party trademarks or logos are subject to those third-party's policies.


## License

MIT License - see [LICENSE](./LICENSE) for details.
