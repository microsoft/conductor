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
      # agy_mode: plan                    # optional; auto | accept-edits | plan
      # agy_sandbox: false                # pass --sandbox
      # agy_skip_permissions: false       # opt in to --dangerously-skip-permissions
      # agy_disable_slash_commands: true  # pass --disable-slash-commands (default true)
    default_model: gemini-4-neon-high
```

With `agy_mode` unset and `agy_skip_permissions` not true, Conductor passes
`--settings '{"agentMode":""}'`: the CLI uses its **Default** Agent Mode for
that session only, regardless of the user's saved Agent Mode. It does not save
the setting. The user's saved permission grants still apply; Default is **not**
read-only. In `agy` 1.6.7, an unset saved Agent Mode means Auto, including in
headless runs: Auto edited a workspace file and ran a shell command without
asking. Explicit `--mode auto` and `--sandbox` did the same; the latter is
not a permission boundary. `toolPermission: request-review` also did not
prevent either action in Auto. Use `agy_mode: plan` for read-only use (it still
retains read-only tools); explicit `plan` suppresses `agy_skip_permissions`.
Explicit `agy_mode: auto` or `accept-edits` opts in to edits and commands.

`agy_skip_permissions: true` opts in to `--dangerously-skip-permissions` for
trusted workflows. With mode unset it also selects `--mode auto` so the flag
works even if the user saved Plan. An explicit `plan` still wins. Headless
permission requests cannot be answered; when a tool is auto-denied and no
output is produced, Conductor reports the denied permission and exits with a
non-retryable error (even if `agy` exits 0). If the model recovers and answers,
the answer is kept. An older CLI that rejects `--settings` or `agentMode` fails
clearly instead of falling back to Auto.

Without `max_session_seconds`, runs have no time limit; unattended runs should
set it. `working_dir` is the process cwd, **not a sandbox**. `agy_sandbox: true`
only opts in to Antigravity's terminal restrictions; use a separate isolation
boundary when stronger guarantees are required. `--no-server` selects an embedded
server rather than starting or attaching to a shared server that outlives the client.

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
    omit `tools:` and set `agy_mode: plan` explicitly for read-only use.
  - `agent_reasoning_events: false` — `agy` reports `thinking_tokens` in usage
    but does not emit thinking text deltas in print-mode `stream-json`.
  - Default model reporting — `agy` `stream-json` `init` and `result` events do
    not include the resolved model ID; set `model:` / `default_model:` explicitly
    for cost attribution.
  - `temperature` and `max_tokens` are refused (no CLI flags).
  - `system_prompt` is prepended as a `<system>` block in stdin (no `--system-prompt` flag).
  - `plugins: false` and `managed_local_workspace: false`.
