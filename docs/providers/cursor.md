# Cursor CLI Provider (`cursor`, experimental)

The `cursor` provider runs Conductor agents through the Cursor Agent CLI
(`agent` / `cursor-agent`) in headless NDJSON streaming mode
(`agent -p --output-format stream-json --stream-partial-output`).

## Prerequisites

- Install the Cursor Agent CLI so `cursor-agent` (preferred) or `agent` is on `PATH`, or
  set `runtime.provider.cli_path` / `CURSOR_CLI_PATH`.
- Authenticate via `agent login`, or set `CURSOR_API_KEY` / `CURSOR_AUTH_TOKEN`
  (or `runtime.provider.api_key` using `${ENV_VAR}` interpolation — Conductor
  passes the key to the subprocess via environment variables, never in argv).

## Configuration

```yaml
workflow:
  name: cursor-example
  entry_point: coder
  runtime:
    provider:
      name: cursor
      # Optional Cursor CLI settings:
      # cli_path: /path/to/agent
      # api_key: ${CURSOR_API_KEY}
      # base_url: https://api2.cursor.sh
      # cursor_mode: agent          # agent (default) | plan | ask
      # cursor_force: false         # opt in to --force (default false)
      # cursor_sandbox: disabled    # enabled | disabled
      # cursor_trust: false         # opt in to --trust (default false)
      # cursor_approve_mcps: false  # pass --approve-mcps (default false)
    default_model: auto
```

`cursor_force: true` passes `--force`: it auto-approves CLI tool commands unless
explicitly denied. `cursor_trust: true` passes `--trust`: it trusts the workspace
without prompting; it is **not** a tool-approval flag. In live tests an untrusted
folder was refused, but `--trust` **without** `--force` allowed a file edit and
blocked a shell command. `--trust --mode ask` blocked both. `cursor_force` is
not required for file edits; use `ask` or `plan` for read-only use.
`cursor_approve_mcps: true` auto-approves all ambient MCP servers.
All three default to false; enable only for trusted workflows. A headless
approval prompt is refused. Without `max_session_seconds`, runs have no
time limit; unattended runs should set it to bound their duration. Configured
`cursor_mode: ask` or `plan` suppresses these permission flags; read-only tools
remain available. `working_dir` is the process cwd and CLI workspace, **not a sandbox**;
use `cursor_sandbox: enabled` for Cursor's own sandbox, or a separate isolation
boundary when that is required. A custom `base_url` requires an explicit
`api_key`; ambient `CURSOR_API_KEY` / `CURSOR_AUTH_TOKEN` are not sent to it.

Reported costs are API list-price estimates, not Cursor plan usage or invoice
amounts. Fast variants without a published exact rate remain unpriced.

## Capabilities & Known Gaps

- **Supported**: streaming text, reasoning (`thinking`) events, tool call start/complete
  events, cache-inclusive token accounting + per-call `last_call_input_tokens`,
  `working_dir` (`--workspace` + subprocess cwd), `interrupt` (`SIGINT` with partial
  output), `max_session_seconds`, `checkpoint_resume` (`--resume`), `session_key`
  continuity, in-memory continuation, `generation_reset`, skills (eager injection),
  and dialog turns (`--mode ask`).
- **Known gaps (upstream CLI constraints)**:
  - `mcp_tools: false` — Cursor CLI only loads MCP servers from `.cursor/mcp.json`
    and `~/.cursor/mcp.json`; it has no `--mcp-config` or `--strict-mcp-config`
    flag for per-session workflow MCP injection or isolation.
  - `workflow_tools_passthrough: false` — no per-agent tool allowlist flag. Authored
    `tools: []` is refused because `--mode ask` still retains read-only tools; omit
    `tools:` for default tools or use `cursor_mode: ask`/`plan` explicitly.
  - `reasoning_effort: null` — no standalone `--effort` flag (parameterized models
    accept bracket syntax directly in `model:`, e.g. `'claude-opus-4-8[effort=high]'`).
  - `structured_output: prompt_injection` — no `--json-schema` flag; enforced via
    prompt injection plus in-session `--resume` parse recovery.
  - `temperature` and `max_tokens` are refused (no CLI flags).
  - `system_prompt` is prepended as a `<system>` block in stdin (no `--system-prompt` flag).
  - `plugins: false` and `managed_local_workspace: false`.
