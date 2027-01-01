# Antigravity CLI Provider (`antigravity`, experimental)

The `antigravity` provider runs Conductor agents through the Antigravity CLI
(`agy`) in headless NDJSON streaming mode
(`agy --input-format stream-json --output-format stream-json -p ""`).

## Prerequisites

- Install the Antigravity CLI so `agy` is on `PATH`, or set
  `runtime.provider.cli_path` / `AGY_CLI_PATH`.
- Sign in to Antigravity so `agy models` succeeds.

## Configuration

```yaml
workflow:
  name: antigravity-example
  entry_point: coder
  runtime:
    provider:
      name: antigravity
      # Optional Antigravity CLI settings:
      # cli_path: /path/to/agy
      # agy_mode: auto                    # auto | accept-edits | plan
      # agy_sandbox: false                # pass --sandbox
      # agy_skip_permissions: false       # opt in to --dangerously-skip-permissions
      # agy_disable_slash_commands: true  # pass --disable-slash-commands (default true)
    default_model: gemini-4-neon-high
```

`agy_skip_permissions: true` passes `--dangerously-skip-permissions`: it
auto-approves all tool permission requests without prompting. It defaults to
false; opt in only for trusted workflows. A headless approval prompt is
refused. Without `max_session_seconds`, runs have no time limit; unattended
runs should set it to bound their duration. Configured `agy_mode: plan`
suppresses this permission flag; read-only tools remain available. `working_dir` is the process
cwd, **not a sandbox**. `agy_sandbox: true` opts in to Antigravity's terminal
restrictions; use a separate isolation boundary when stronger guarantees are
required. `--no-server` selects an embedded server rather than starting or
attaching to a shared server that outlives the client.

Reported costs are Gemini API list-price estimates, not Antigravity plan usage
or invoice amounts. Fast variants without a published exact rate remain unpriced.

## Capabilities & Known Gaps

- **Supported**: native `--json-schema` structured output (with in-session
  `--conversation` recovery fallback), native `--effort` across all five levels
  (`low`, `medium`, `high`, `xhigh`, `max`), streaming text and tool events,
  usage tracking + per-call `last_call_input_tokens`, `working_dir`, `interrupt`
  (`SIGINT` with partial output), `max_session_seconds` (`--print-timeout` +
  host deadline), `checkpoint_resume` (`--conversation`), `session_key` continuity,
  in-memory continuation, `generation_reset`, skills (eager injection), model
  enumeration (`agy models`), and dialog turns (`--mode plan`).
- **Known gaps (upstream CLI constraints)**:
  - `mcp_tools: false` — `agy mcp add` mutates global user configuration and
    `agy` has no per-invocation `--mcp-config` / `--strict-mcp-config` flag for
    workflow MCP isolation.
  - `workflow_tools_passthrough: false` — no per-agent tool allowlist flag. Authored
    `tools: []` is refused because `--mode plan` still retains read-only tools;
    omit `tools:` for default tools or select `agy_mode: plan` explicitly.
  - `agent_reasoning_events: false` — `agy` reports `thinking_tokens` in usage
    but does not emit thinking text deltas in print-mode `stream-json`.
  - Default model reporting — `agy` `stream-json` `init` and `result` events do
    not include the resolved model ID; set `model:` / `default_model:` explicitly
    for cost attribution.
  - `temperature` and `max_tokens` are refused (no CLI flags).
  - `system_prompt` is prepended as a `<system>` block in stdin (no `--system-prompt` flag).
  - `plugins: false` and `managed_local_workspace: false`.
