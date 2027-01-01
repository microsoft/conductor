# Cursor CLI Provider (`cursor`, experimental)

The `cursor` provider runs Conductor agents through the Cursor Agent CLI
(`agent` / `cursor-agent`) in headless NDJSON streaming mode
(`agent -p --output-format stream-json --stream-partial-output`).

## Prerequisites

- Install the Cursor Agent CLI so `agent` (or `cursor-agent`) is on `PATH`, or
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
      # cursor_force: true          # pass --force (default true)
      # cursor_sandbox: disabled    # enabled | disabled
      # cursor_trust: true          # pass --trust (default true)
      # cursor_approve_mcps: false  # pass --approve-mcps (default false)
    default_model: auto
```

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
  - `workflow_tools_passthrough: false` — no per-agent tool allowlist flag (`tools: []`
    falls back to read-only `--mode ask`, which still retains read-only tools).
  - `reasoning_effort: null` — no standalone `--effort` flag (parameterized models
    accept bracket syntax directly in `model:`, e.g. `'claude-opus-4-8[effort=high]'`).
  - `structured_output: prompt_injection` — no `--json-schema` flag; enforced via
    prompt injection plus in-session `--resume` parse recovery.
  - `temperature` and `max_tokens` are refused (no CLI flags).
  - `system_prompt` is prepended as a `<system>` block in stdin (no `--system-prompt` flag).
  - `plugins: false` and `managed_local_workspace: false`.
