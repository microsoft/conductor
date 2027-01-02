# Conductor Schema Reference

Complete reference for all YAML configuration options. Derived from the Pydantic models in `src/conductor/config/schema.py`.

## Top-Level Structure

```yaml
workflow: WorkflowDef              # Required: workflow configuration
tools: [string]                    # Optional: workflow-level tool names (ignored by claude-agent-sdk — uses CLI config)
agents: [AgentDef]                 # Required: agent definitions
parallel: [ParallelGroup]         # Optional: static parallel groups
for_each: [ForEachDef]            # Optional: dynamic parallel groups
output: {field: template}         # Optional: final output templates
```

## Workflow Schema

```yaml
workflow:
  # Required fields
  name: string                      # Unique workflow identifier
  entry_point: string               # Name of first agent, parallel group, or for-each group

  # Optional fields
  description: string               # Human-readable description
  version: string                   # Semantic version (e.g., "1.0.0")

  # Runtime configuration
  runtime:
    provider: string | object       # "copilot" (default), "claude", "claude-agent-sdk", "hermes", "openai", "apple" (system model only)
                                    # "aca", "cursor", or "antigravity"
                                    # — or a ProviderSettings object (see below)
    default_model: string           # Default model for all agents
    temperature: float              # 0.0-1.0, controls randomness (optional, copilot/claude/hermes)
    max_tokens: integer             # Max OUTPUT tokens per response, 1-200000 (optional, copilot/claude/hermes)
    timeout: float                  # Per-request timeout in seconds (optional, default: 600, copilot/claude only)
    max_agent_iterations: integer   # Max tool-use roundtrips per agent (1-500, optional)
    max_session_seconds: float      # Wall-clock timeout per agent session in seconds (optional)
    idle_timeout_seconds: float     # Seconds without SDK events before session is idle (optional, Copilot only, default 90)
    max_idle_recovery_attempts: integer # "please continue" prompts before failing idle session (optional, Copilot only, default 5)
    default_reasoning_effort: string # Workflow-wide reasoning/thinking effort: low, medium, high, xhigh, max (optional)
    default_fusion_tier: string     # Copilot Fusion tier for agents on model `fusion`: standard, high, max (optional, Copilot only)
    default_auto_tier: string       # Copilot Auto routing preference for agents on model `auto` (optional, Copilot only;
                                    # mutually exclusive with default_fusion_tier)
    skills: [string]                # Skills enabled for every provider-backed agent (default: [])
                                    # Each entry is a built-in NAME or a filesystem PATH.
                                    #   name:  "conductor" (the only registered built-in)
                                    #   path:  starts with . or ~, or contains / or \
                                    #          -> a skill dir (holds SKILL.md), or a root of them
                                    #             which expands to every immediate child holding one
                                    # Relative paths resolve against the workflow FILE's directory.
                                    # Every resolved SKILL.md must declare `name` and `description`
                                    # in valid YAML frontmatter (use `description: |` if it contains
                                    # a colon followed by a space) -- both CLIs skip
                                    # an unparseable skill silently.
                                    # Copilot loads natively via `skill_directories`;
                                    # claude-agent-sdk loads natively via its plugin surface, so a
                                    #   path skill OUTSIDE a Claude Code plugin is rejected there;
                                    # Claude and hermes eagerly inject SKILL.md + references/*.md.
    plugins:                        # Whole plugins enabled for every provider-backed agent (default: [])
      - string                      #   String shorthand: everything the plugin ships
      - name: string                #   Installed plugin NAME, or a PATH (same syntactic rule as skills)
        skills: boolean             #   Load its skills/            (default: true)
        agents: boolean             #   Register its subagents      (default: true)
        mcp: boolean                #   Start its MCP servers       (default: true)
                                    # A plugin ships skills, agents/*.agent.md subagents, and MCP
                                    #   servers; enabling it brings all three because they are
                                    #   written to work together.
                                    # Names resolve under ~/.copilot/installed-plugins/*/ and
                                    #   ~/.claude/plugins/*/; uninstalled or ambiguous is an error.
                                    # copilot and claude-agent-sdk only. On claude-agent-sdk,
                                    #   `agents: false` with `skills: true` is refused (its skill
                                    #   surface is the plugin root, which carries subagents too).
                                    # hooks/ and commands/ are never loaded (validate warns).
                                    # Never discovered — a plugin loads only when a workflow names it.
    skill_injection:                # Bounds EAGERLY injected skill content (claude, hermes only).
      warn_bytes: integer           # Warn above this many bytes (default: 65536; null disables)
      max_bytes: integer            # Fail above this many bytes (default: 131072; null disables)
    skill_discovery:                # Pick up skills already installed on the machine (OFF by default)
      sources: [string]             # personal | project (default: [] = disabled)
                                    #   personal -> ~/.copilot/skills, ~/.claude/skills
                                    #   project  -> .github/skills and .claude/skills, from the
                                    #               workflow file's dir up to the repo root (or that
                                    #               dir alone when not inside a repository)
                                    # Conductor scans the union of both CLIs' locations itself, so
                                    #   every agent sees the same set whatever provider it uses.
                                    # Scanned in a fixed order (project, then personal) whatever
                                    #   order they are written in.
                                    # No `plugins` source: taking a plugin's skills/ and leaving
                                    #   its agents/ and MCP behind is what runtime.plugins fixes.
                                    # Discovered skills join runtime.skills, so an agent's own
                                    #   `skills:` (including []) overrides them too.
                                    # A skill named in `skills:` beats a discovered one of the same
                                    #   name; the discovered copy is skipped, with a warning unless
                                    #   both resolve to the same directory.
                                    # REJECTED on claude/hermes -- they inject every body into every
                                    #   prompt and a discovered set cannot be bounded.
      exclude: [string]             # Skill names to drop from the discovered set (default: [])
    mcp_servers:                    # MCP server configurations
      <server_name>:
        type: string                # "stdio" (default), "http", or "sse"
        command: string             # Command to run (required for stdio)
        args: [string]              # Command arguments (stdio only)
        url: string                 # Server URL (required for http/sse)
        headers: {string: string}   # HTTP headers (http/sse only)
        timeout: integer            # Timeout in milliseconds (optional)
        tools: [string]             # Tool whitelist, ["*"] for all (default: ["*"])
        env: {string: string}       # Environment variables (stdio only)

  # Input parameters
  input:
    <param_name>:
      type: string                  # "string", "number", "boolean", "array", "object"
      required: boolean             # Default: true
      default: any                  # Default value (must match declared type)
      description: string           # Parameter description

  # Context management
  context:
    mode: string                    # "accumulate" (default), "last_only", "explicit"
    max_tokens: integer             # Maximum context tokens (optional)
    trim_strategy: string           # "truncate", "drop_oldest", "summarize"

  # Safety limits
  limits:
    max_iterations: integer         # Max agent executions (default: 10, range: 1-500)
    timeout_seconds: integer        # Total workflow timeout in seconds (optional, no default)

  # Cost tracking
  cost:
    show_per_agent: boolean         # Show cost per agent in verbose output (default: true)
    show_summary: boolean           # Show cost summary at end (default: true)
    pricing:                        # Custom pricing overrides
      <model_name>:
        input_per_mtok: float       # Cost per million input tokens (USD)
        output_per_mtok: float      # Cost per million output tokens (USD)
        cache_read_per_mtok: float  # Cost per million cache read tokens (default: 0.0)
        cache_write_per_mtok: float # Cost per million cache write tokens (default: 0.0)


  # Arbitrary metadata for downstream tooling (dashboards, work-item trackers)
  # Surfaced verbatim in the workflow_started event.
  metadata: {string: any}           # Optional. Merged with --metadata / -m CLI flags (CLI wins).

  # Workspace context prepended to every agent prompt
  # Each entry is either a !file include or an inline string.
  # For workflows distributed via registry, prefer the --workspace-instructions
  # CLI flag for runtime auto-discovery.
  instructions:
    - !file ../AGENTS.md
    - "Always respond in English."
```

## Agent Schema

```yaml
agents:
  - # Required fields
    name: string                    # Unique agent identifier

    # Optional fields
    type: string                    # "agent" (default), "human_gate", "script", "workflow", "wait", "terminate", or "mcp"
    description: string             # What this agent does
    model: string                   # Override default_model
    provider: string                # Per-agent provider override (same names as runtime.provider)

    # Input specification (for explicit context mode)
    input:
      - string                      # Reference paths, e.g., "workflow.input.question"
                                    # Nested projection: "agent.output.field.subfield"
                                    # Use "?" suffix for optional: "other_agent.output?"

    # Prompt templates
    system_prompt: string           # System message (always included, optional)
    prompt: string                  # Jinja2 template for agent instructions

    # Output schema
    output:
      <field_name>:
        type: string                # "string", "number", "boolean", "array", "object"
        description: string         # Field description
        enum: [a, b]                # Allowed values (string/number/boolean only)
        pattern: string             # Regex, string type only (Python re.search)
        minimum: number             # Inclusive lower bound, number type only
        maximum: number             # Inclusive upper bound, number type only
        minLength: int              # Inclusive min length, string type only
        maxLength: int              # Inclusive max length, string type only
        minItems: int               # Inclusive min count, array type only
        maxItems: int               # Inclusive max count, array type only
        nullable: bool              # Allow null (default false)
        required: bool              # Default true; false only inside properties
        items:                      # For array types: schema of items
          type: string
        properties:                 # For object types: schema of properties
          <prop_name>:
            type: string
            description: string

    # Routing rules (evaluated in order, first match wins)
    routes:
      - to: string                  # Target: agent name, parallel group, for-each group, "$end", or "self"
        when: string                # Optional Jinja2 condition
        output: {string: string}    # Optional output transformation templates

    # Agent-level tools
    tools:                          # null = all workflow tools, [] = none, [list] = subset
      - string                      # Hermes: non-empty lists rejected (use hermes_toolsets in ProviderSettings)

    # Agent-level limits (override workflow runtime defaults)
    max_agent_iterations: integer   # Max tool-use roundtrips for this agent (1-500, optional)
    max_session_seconds: float      # Soft wall-clock timeout per session (checked between iterations)
    session_key: string             # Optional. Executions sharing this key continue ONE provider
                                    # session. Static label, never rendered. claude-agent-sdk only.
    timeout_seconds: float          # Hard wall-clock timeout (>=1.0); engine wraps in asyncio.wait_for().
                                    # Effective limit = min(timeout_seconds, remaining_workflow_timeout).
                                    # Raises AgentTimeoutError; non-retryable.
                                    # Forbidden on script (use 'timeout' instead), human_gate, workflow, wait.

    # Per-agent reasoning effort (overrides runtime.default_reasoning_effort)
    # Not allowed for script, human_gate, workflow, or wait agent types.
    reasoning:
      effort: string                # low, medium, high, xhigh, or max

    # Copilot routing tiers (optional, Copilot only, type: agent only; mutually exclusive).
    # Either one replaces runtime.default_fusion_tier / default_auto_tier for this agent.
    fusion_tier: string             # standard, high, max, or a {{ }} template; needs model `fusion` (or `auto`)
    auto_tier: string               # Auto routing preference identifier or template; needs model `auto`

    # Skills (optional, only on provider-backed agents)
    # Tri-state via list presence:
    #   - omit:           inherit runtime.skills
    #   - skills: []      explicit opt-out (no skills for this agent)
    #   - skills: [a, b]  explicit set, replaces the workflow default
    skills: [string]                # Built-in names and/or paths (see runtime.skills above)
                                    # e.g. [conductor, ./team-skills/acme-widgets]

    # Plugins (optional, only on provider-backed agents)
    # Same tri-state as skills: omit inherits runtime.plugins, [] opts out,
    # a list replaces the workflow default. See runtime.plugins above.
    plugins:
      - string                      # e.g. [prs] or [{name: ado, mcp: false}]

    # Per-agent retry policy (optional, not allowed for script, human_gate, workflow, or wait agents)
    retry:
      max_attempts: integer         # Max attempts including first (1-10, default: 1 = no retry)
      backoff: string               # "exponential" (default) or "fixed"
      delay_seconds: float          # Base delay in seconds (0-300, default: 2.0)
      retry_on:                     # Error categories to retry (default: ["provider_error", "timeout"])
        - string                    # "provider_error" (API 500s, rate limits) or "timeout" (provider request timeout)
                                    # Applied by copilot/claude/openai and apple (before tool dispatch); hermes and claude-agent-sdk make one attempt.
                                    # cursor and antigravity also make a single execution attempt.

    # Route a classified terminal failure to a handler (optional, sequential `agent` steps only;
    # not on parallel members or for-each inline agents). Routed kinds: provider_error, timeout,
    # parse_error, schema_error. Config errors, timeout_seconds/workflow deadlines, watchdogs and
    # cancellation stay fatal. The handler reads `<agent>.error.kind` / `<agent>.error.message`;
    # a failed agent has no `<agent>.output`.
    on_failure:
      to: string                    # Step, parallel group, for-each group, or $end ($continue not allowed)

    # Conditional dialog mode (optional, only on provider-backed agents)
    dialog:
      trigger_prompt: string        # Criteria evaluated against agent output by an LLM gate
      conversation_prompt: string   # Optional: instructions for the agent holding the conversation

    # Semantic output validation with retry-once (optional, provider-backed agents only)
    validator:
      criteria: string              # Required: rubric the output is graded against
      model: string                 # Optional: validator model (defaults to the agent's model)
      max_retries: integer          # Re-runs on failure: 0 or 1 (default 1; hard-capped at 1)

    # Sub-workflow fields (type: workflow)
    workflow: string                # Path to sub-workflow YAML (relative to parent), required
    input_mapping:                  # Optional Jinja2 expressions per sub-workflow input parameter
      <param_name>: string          # e.g. "{{ task_manager.output.current_issue_id }}"
    max_depth: integer              # Optional per-agent recursion cap (1-10).
                                    # Bounded additionally by global MAX_SUBWORKFLOW_DEPTH = 10.

    # Script-only fields (type: script)
    command: string                 # Command to execute (Jinja2 templated)
    args: [string]                  # Command arguments (each Jinja2 templated)
    env: {string: string}           # Extra environment variables
    working_dir: string             # Working directory (Jinja2 templated)
    timeout: integer                # Per-script timeout in seconds

    # Set-only fields (type: set) — exactly one of value: / values: required
    value: string                   # Single Jinja2 expression (typed result)
    values:                         # Multi-binding: each key gets its own typed result
      <key>: string
    output_type: string             # auto|string|number|integer|boolean|list|dict
                                    # (single value: only; per-key typing on values: not supported)

    # Terminate-only fields (type: terminate)
    status: string                  # Required: "success" or "failed"
    reason: string                  # Required: Jinja2-templated termination reason
    output_template:                # Optional: replaces workflow-level output: for this path
      <key>: string                 # Each value Jinja2-templated, then JSON-coerced
                                    # ("true" -> True, "42" -> 42, JSON literals parsed)

    # MCP-only fields (type: mcp)
    server: string                  # Server name from runtime.mcp_servers (literal string, required)
    tool: string                    # Tool name on the MCP server (literal string, required)
    arguments: {string: any}        # Tool arguments (Jinja2-templated recursively)
    timeout: integer                # Per-call timeout in seconds
```

**Script agent restrictions:** Cannot have `prompt`, `provider`, `model`, `tools`, `output`, `system_prompt`, `options`, `retry`, `reasoning`, `dialog`, `validator`, `max_session_seconds`, `max_agent_iterations`, `session_key`, `timeout_seconds` (use `timeout`), `input_mapping`, or `max_depth`. Output is always `{stdout, stderr, exit_code}`. If `stdout` is valid JSON, its top-level keys are auto-merged into the output dict.

**Set agent restrictions:** Cannot have `prompt`, `provider`, `model`, `tools`, `system_prompt`, `options`, `command`, `args`, `env`, `working_dir`, `timeout`, `workflow`, `input_mapping`, `max_depth`, `retry`, `dialog`, `validator`, `reasoning`, `timeout_seconds`, `max_session_seconds`, `max_agent_iterations`, or `session_key`. Requires exactly one of `value:` or `values:`. `output_type:` is forbidden with `values:` (per-key typing not yet supported). `output:` schema validation is permitted only when the rendered output is a dict (always for `values:`, sometimes for `value:`); a scalar with a declared schema raises `ValidationError`. Set agents are allowed inside `parallel` groups and as `for_each` inline agents, and count toward `limits.max_iterations` like any other step.

**MCP agent restrictions (`type: mcp`):** Cannot have `prompt`, `system_prompt`, `provider`, `model`, `tools`, `reasoning`, `context_tier`, `skills`, `plugins`, `validator`, `dialog`, `sandbox`, `session_key`, `max_agent_iterations`, `max_session_seconds`, `output_mode`, `retry`, `timeout_seconds` (use `timeout`), `command`, `args`, `env`, `working_dir`, `settings_dir`, `options`, `workflow`, `input_mapping`, `max_depth`, `value`, `values`, or `output_type`. Requires `server` and `tool`. Output is `{content, structured, is_error}` with top-level `structured` keys merged on top. Logical tool errors set `is_error: true` and complete normally, allowing `when: "{{ output.is_error }}"` routing. Stdio servers only. Calls to the same server serialize on a slot lock.

**Workflow agent restrictions (`type: workflow`):** Cannot have `prompt`, `model`, `provider`, `tools`, `system_prompt`, `command`, `options`, `retry`, `reasoning`, `dialog`, `validator`, `max_session_seconds`, `max_agent_iterations`, `session_key`, or `timeout_seconds`. Requires `workflow:` path. Supports `input_mapping` and `max_depth`. Allowed inside `for_each` groups for dynamic fan-out.

**Terminate agent restrictions (`type: terminate`):** Requires `status` (`success` | `failed`) and a non-empty `reason`. Cannot have `routes`, `tools`, `output`, `prompt`, `model`, `provider`, `system_prompt`, `command`, `args`, `env`, `working_dir`, `timeout`, `timeout_seconds`, `max_session_seconds`, `max_agent_iterations`, `session_key`, `max_depth`, `retry`, `dialog`, `validator`, `reasoning`, `workflow`, `input_mapping`, or `options`. Cannot be used as a parallel-group member or as a `for_each` inline agent — route to a terminate step from those groups' `routes:` instead. Reaching a terminate step ends the workflow immediately (no routes evaluated after) and produces a distinguishable event payload: `workflow_completed` (for `success`) or `workflow_failed` (for `failed`) with `termination_reason`, `terminated_by`, `is_explicit: true`, and `status`. `status: failed` raises `WorkflowTerminated` (an `ExecutionError` subclass), gives the CLI a non-zero exit code, and is intentionally NOT resumable (no on-failure checkpoint saved). Inside a sub-workflow, a `status: failed` terminate is downgraded at the parent boundary to `SubworkflowTerminatedError` (also an `ExecutionError`), preserving the child's rendered `terminated_output`/`terminated_reason`/`terminated_by` as attributes on the wrapper.

**Reasoning effort:** `reasoning.effort` (and `runtime.default_reasoning_effort`) accepts `low`, `medium`, `high`, `xhigh`, or `max`. Per-agent value overrides the runtime default. Each provider translates the unified value to its native API:

- **Copilot**: forwards `reasoning_effort` to the session. Validated against the model's advertised `supported_reasoning_efforts` (when available); raises `ValidationError` for unsupported combinations.
- **Claude**: enables extended thinking via `thinking={"type":"enabled","budget_tokens":N}` with mapping low=2048, medium=8192, high=16384, xhigh=32768, max=59904. Auto-coerces `temperature=1.0` (Anthropic API requirement) and bumps `max_tokens` to fit `budget+4096` (capped at 64000). Only valid on thinking-capable models (Claude 3.7+, Opus/Sonnet/Haiku 4.x); raises `ValidationError` otherwise.
- **Hermes**: forwarded to hermes-agent via `reasoning_config={"effort": value}`. Support depends on the underlying model and hermes version. `max` is **not** offered on Hermes; the provider re-checks the resolved effort against its capability tuple at execute time in addition to the static `conductor validate` cross-check, so `max` is rejected both statically and at runtime on this provider.

All three providers surface reasoning content via `agent_reasoning` events visible in the dashboard, JSONL logs, and console at `-vv`.

**Copilot routing tiers:** `model: fusion` with `fusion_tier` (`standard`/`high`/`max`) selects experimental Copilot Fusion; `model: auto` with `auto_tier` selects an Auto routing preference (extensible identifiers, validated by the runtime). Defaults apply only to agents on the matching model; an incompatible model, a non-Copilot provider, or BYOK `base_url` routing is a validation error and is refused at run time. Only when neither an agent preference nor a matching workflow default applies does Conductor send no tier, leaving runtime defaults and persisted resume tiers in effect. An explicit tier fixes the requested routing preference, not model choices or results. Fusion usage is reported under the selector label with unknown cost unless `cost.pricing` names it. Routing tiers are independent of `reasoning.effort`.

Forbidden on agent types: `script`, `human_gate`, `workflow`, `wait`.

**Validator (semantic output validation):** `validator.criteria` (required) is graded by a second LLM call after the agent completes, returning `{passed, issues}`. On `passed: false` and `max_retries > 0` (default 1, hard-capped at 1; `0` = report-only), the agent re-runs once with a `## Validation feedback` section appended to its prompt; the second output is final (no second validation loop). `validator.model` defaults to the agent's model. Distinct from `retry:` (transient failures, same prompt) and `output:` (shape/type). Provider-backed `agent` steps only (forbidden on `script`, `human_gate`, `workflow`, `wait`, `set`, `terminate`); works in the main loop, parallel groups, and for-each loops. Fail-open: validator errors / unparseable responses are treated as a pass with a logged warning. Validator (and any discarded first attempt) token cost is recorded as a separate `<agent> (validator)` usage row. Emits `agent_validator_start`, `agent_validator_complete`, and `agent_validation_failed` events.

## Script Agent Schema

Script agents run shell commands instead of LLM prompts:

```yaml
agents:
  - name: string
    type: script                    # Required
    description: string             # Optional
    command: string                 # Required: command to run (Jinja2 templated)
    args: [string]                  # Optional: arguments (each Jinja2 templated)
    env: {string: string}           # Optional: extra environment variables
    working_dir: string             # Optional: working directory (Jinja2 templated)
    timeout: integer                # Optional: timeout in seconds
    input: [string]                 # Optional: context dependencies
    routes:                         # Required: routing rules
      - to: string
        when: string                # Can use exit_code (simpleeval syntax)
```

### Script Output

Script agents always produce:

```jinja2
{{ script_name.output.stdout }}     # Captured standard output
{{ script_name.output.stderr }}     # Captured standard error
{{ script_name.output.exit_code }}  # Process exit code (0 = success)
```

## Wait Agent Schema

Wait agents pause workflow execution for a parsed duration via in-process `asyncio.sleep`. Cross-platform — no shell `sleep` dependency. Use for rate-limit cooldowns, polling intervals, and external-system catch-up.

```yaml
agents:
  - name: string
    type: wait                      # Required
    description: string             # Optional
    duration: string | number       # Required: see "Duration format" below
    reason: string                  # Optional: human-readable reason (shown in dashboard)
    input: [string]                 # Optional: context dependencies
    routes:                         # Required: routing rules
      - to: string
        when: string                # May reference waited_seconds
```

### Duration Format

`duration` accepts:

- A plain `int` or `float` (interpreted as seconds): `duration: 60`, `duration: 1.5`
- A string with a unit suffix — `ms`, `s`, `m`, `h`: `"500ms"`, `"60s"`, `"2.5m"`, `"1h"`
- A Jinja2 template rendering to one of the above: `"{{ workflow.input.interval }}s"`
  (templates defer literal validation to runtime)

The resolved duration must be **> 0 and ≤ 24h** (`86400s`). Booleans are rejected.

### Wait Output

Wait agents produce a single, strict field:

```jinja2
{{ wait_name.output.waited_seconds }}  # Actual seconds slept (may be < requested on interrupt)
```

### Wait Restrictions

Forbidden fields: `prompt`, `model`, `provider`, `tools`, `system_prompt`, `options`, `command`, `args`, `env`, `working_dir`, `timeout`, `workflow`, `input_mapping`, `max_depth`, `max_session_seconds`, `max_agent_iterations`, `session_key`, `retry`, `dialog`, `validator`, `reasoning`, `timeout_seconds`, `output`. Wait steps cannot be used inside `parallel` or `for_each` groups.

`Esc` / `Ctrl+G` cancels in-progress waits. Workflow-level `limits.timeout_seconds` also cancels them.
## Set Agent Schema

Set agents evaluate Jinja2 expressions and bind typed values into the workflow context — no LLM call, no subprocess:

```yaml
agents:
  # Single binding form — output is the typed scalar / list / dict.
  - name: string
    type: set                       # Required
    description: string             # Optional
    value: string                   # Required (when not using values:): Jinja2 expression
    output_type: string             # Optional: auto|string|number|integer|boolean|list|dict
    input: [string]                 # Optional: context dependencies
    routes:                         # Optional: routing rules
      - to: string

  # Multi-binding form — output is a dict, each key gets its own typed result.
  - name: string
    type: set
    values:                         # Required (when not using value:): named bindings
      <key>: string                 # Jinja2 expression per key
    input: [string]
    routes:
      - to: string
        when: string                # e.g. "{{ output.<key> }}" (Jinja2) or "<key>" (simpleeval)
```

Exactly one of `value:` or `values:` must be present. `output_type:` only applies to single `value:`.

### Set Output

```jinja2
# Single value:
{{ step.output }}                  # The typed scalar / list / dict directly

# Multi values:
{{ step.output.is_breaking }}      # Each declared key
{{ step.output.target_branch }}
```

### Type Detection (auto)

Default (`output_type` unset or `auto`) uses safe YAML loading (equivalent to `yaml.safe_load`):

- Booleans, numbers, lists, dicts → native Python types
- Parse failures and pure-comment renders → raw string
- Empty / whitespace-only renders → `""` (not `None`)
- `datetime` / `date` / `time` (e.g. from `"2024-01-02"`) → ISO 8601 string (keeps checkpoints JSON-safe)
- Any other non-JSON-safe Python value → `ExecutionError`

### Routing on Set Output

Routes attached to a set step evaluate against the bound value directly:

```yaml
# Dict-shaped output → access fields via Jinja2 or simpleeval flattening.
routes:
  - to: hot_path
    when: "{{ output.is_breaking }}"     # Jinja2
  - to: hot_path
    when: "is_breaking"                  # simpleeval (flattened)

# Scalar output → use {{ output }}.
routes:
  - to: hot_path
    when: "{{ output }}"
```

### Set Step Composition

- Allowed inside `parallel` groups (each member publishes to context). Templates cannot reference sibling group members — the validator catches this at config time.
- Allowed as the inline agent of a `for_each` group (one bound value per item).
- Each invocation emits `set_started` / `set_completed` / `set_failed` events with `output_type`, `output_keys`, and a 512-char-truncated `value_repr`.

## MCP Agent Schema

MCP agents directly call tools on configured MCP servers without an LLM:

```yaml
agents:
  - name: string
    type: mcp                       # Required
    description: string             # Optional
    server: string                  # Required: server name in runtime.mcp_servers (literal string)
    tool: string                    # Required: tool name on the MCP server (literal string)
    arguments:                      # Optional: tool arguments dict (Jinja2-rendered recursively)
      <param_name>: any
    timeout: integer                # Optional: per-call timeout in seconds
    input: [string]                 # Optional: context dependencies for explicit context mode
    output:                         # Optional: output schema for result validation
      <field_name>:
        type: string
    routes:                         # Optional: routing rules
      - to: string
        when: string
```

### MCP Output

MCP steps produce an envelope containing `content`, `structured`, and `is_error`. When `structured` is a dictionary, its top-level keys are merged directly into the output dictionary:

```jinja2
{{ step.output.content }}           # List of content blocks
{{ step.output.structured }}        # Raw structured dictionary (or null)
{{ step.output.is_error }}          # Boolean flag indicating logical tool error
{{ step.output.custom_field }}      # Directly accessible merged structured field
```

Envelope keys (`content`, `structured`, `is_error`) take precedence over colliding structured keys. The output contract also reserves `outputs` and `errors` because unbound contexts identify groups by these keys. Engine-bound contexts use configured group names. Colliding structured keys stay reachable under `output.structured.<key>`.

### Routing on MCP Output

Logical tool errors set `output.is_error = True` and complete the step normally, enabling conditional error routing:

```yaml
routes:
  - to: handle_error
    when: "{{ output.is_error }}"
  - to: process_success
```

### MCP Step Composition and Concurrency

- Allowed inside `parallel` groups. Calls to the same MCP server serialize via a slot lock; calls to different servers run concurrently.
- Allowed as the inline agent of `for_each` groups.
- `runtime.tool_output` bounds summed text characters across `content` blocks. `structured` data is never truncated.
- Stdio servers only.
- Events (`mcp_started`, `mcp_completed`, `mcp_failed`) exclude argument values and result data; error messages in events are redacted, and full exception details land only in the run's private `*.mcp-diagnostics.log` file (next to the `*.events.jsonl` log), which the redacted message names.

## File Includes (`!file` and `!yamlfile` Tags)

Include external file content anywhere in YAML:

```yaml
agents:
  - name: analyzer
    system_prompt: !file prompts/system.md        # Always included as string
    prompt: !file prompts/analyze.md              # Always included as string
    output: !yamlfile schemas/analyzer-output.yaml # Parsed as a YAML data structure
```

- Paths resolve **relative to the YAML file's directory**
- `!file` always includes the file verbatim as a string, whatever it contains
- `!yamlfile` parses the file as YAML and includes it as a data structure; it raises `ConfigurationError` on malformed YAML rather than falling back to a string
- Supports **recursive includes** for `!yamlfile` (an included YAML file can use `!file`/`!yamlfile`); `!file` never parses, so it cannot recurse
- Circular `!yamlfile` references are detected and raise `ConfigurationError`

## Human Gate Schema

Human gates use a **list-based** options format:

```yaml
agents:
  - name: string
    type: human_gate
    prompt: string                  # Jinja2 template shown to user

    options:                        # List of choices (required for human_gate)
      - label: string               # Display text for the option
        value: string               # Value stored when selected
        route: string               # Agent to route to when selected
        prompt_for: string          # Optional: field name to collect text input from user

    timeout:                        # Optional: fall back when nobody answers in time
      after: string                 # "30m", "90s", 90, or a template; "" or 0 disables
      choose: string                # Option value selected on timeout
      additional_input:             # Required iff that option has prompt_for: {field: text}
        <field>: string

    output:                         # Captured automatically (do not declare in YAML)
      selected:                     # The chosen option's `value`
        type: string
      additional_input:             # Dict of values collected from `prompt_for` fields.
        type: dict                  # Always present; `{}` when no `prompt_for` is set
                                    # or when the selected option has no `prompt_for`.
                                    # Access fields via templates as:
                                    #   {{ <gate>.output.additional_input.<field> }}
                                    # In `context: explicit` mode, `input:` declarations
                                    # support `<gate>.output.additional_input` (the whole
                                    # dict) but not the dotted shorthand
                                    # `<gate>.output.additional_input.<field>` — declare
                                    # the parent and traverse in Jinja2.
      resolved_by:                  # Only when a timeout was active: "timeout" or "human"
        type: string
```

A `questions` step accepts `timeout: {after, choose: recommended | skip_all}`;
`recommended` needs an explicit `default` on every unanswered question. Only a
fully submitted answer before the deadline counts; there is no snooze.
`--skip-gates` ignores timeouts.

**Human gate restrictions:** Requires `options` and `prompt`. Cannot have `input_mapping`, `dialog`, `validator`, `sandbox`, `max_depth`, `reasoning`, `context_tier`, `skills`, `plugins`, `timeout_seconds`, `session_key`, `working_dir`, `output_mode`, `value`, `values`, or `output_type`.

## Parallel Group Schema

Static parallel groups execute a fixed list of agents concurrently:

```yaml
parallel:
  - name: string                    # Unique group identifier
    description: string             # Optional description
    agents:                         # At least 2 agent names required
      - string
    failure_mode: string            # "fail_fast" (default), "continue_on_error", "all_or_nothing"
    routes:                         # Routes after group completes
      - to: string
        when: string
```

### Accessing Parallel Outputs

```jinja2
{{ group_name.outputs.agent_name.field }}      # Successful agent output
{{ group_name.errors.agent_name.message }}      # Error details (continue_on_error)
```

## For-Each (Dynamic Parallel) Schema

For-each groups spawn N agent instances at runtime from an array:

```yaml
for_each:
  - name: string                    # Unique group identifier
    type: for_each                  # Required discriminator
    description: string             # Optional description
    source: string                  # Array reference (e.g., "finder.output.items")
                                    # Must be dotted path with at least 3 parts
    as: string                      # Loop variable name (must be valid identifier)
                                    # Reserved: workflow, context, output, _index, _key
    max_concurrent: integer         # Concurrent limit per batch (default: 10, range: 1-100)
    failure_mode: string            # "fail_fast" (default), "continue_on_error", "collect_errors", "all_or_nothing"
    key_by: string                  # Optional: path to extract key for dict-based outputs

    agent:                          # Inline agent definition (template for each item)
      name: string
      model: string
      prompt: string                # Has access to {{ <as_var> }}, {{ _index }}, {{ _key }}
      output:
        <field>: {type: string}

    routes:
      - to: string
        when: string
```

### Loop Variables

| Variable | Description |
|----------|-------------|
| `{{ <as_var> }}` | Current item from the source array |
| `{{ _index }}` | Zero-based index of current item |
| `{{ _key }}` | Extracted key value (only when `key_by` is set) |

### Accessing For-Each Outputs

```jinja2
# Without key_by (array access)
{{ group_name.outputs[0].field }}
{{ group_name.outputs | length }}
{% for result in group_name.outputs %}...{% endfor %}

# With key_by (dict access)
{{ group_name.outputs["key_value"].field }}

# Errors
{{ group_name.errors }}                        # Dict of failed items
{{ group_name.errors | length }}
```

## Output Schema

```yaml
output:
  <field_name>: string              # Jinja2 template referencing agent outputs
                                    # e.g., "{{ agent_name.output.field }}"
```

## Type System

### Supported Types

| Type | Description | Example Values |
|------|-------------|----------------|
| `string` | Text | `"hello"`, `"multi\nline"` |
| `number` | Integer or float | `42`, `3.14` |
| `boolean` | True/false | `true`, `false` |
| `array` | List of items | `["a", "b", "c"]` |
| `object` | Key-value pairs | `{"key": "value"}` |

### Array Type Definition

```yaml
output:
  items:
    type: array
    description: One to three items
    minItems: 1
    maxItems: 3
    items:
      type: string
```

### Object Type Definition

```yaml
output:
  result:
    type: object
    description: Structured result
    properties:
      name:
        type: string
        description: Item name
      count:
        type: number
        description: Item count
```

### Field Constraints

Optional keywords that turn a declared type into an enforced contract. They are
advertised to the model in the generated schema and validated after the response
comes back, so a violation drives the provider's output-recovery retry.
Constraints apply recursively inside object properties and array items.

| Keyword | Applies to | Meaning |
|---------|-----------|---------|
| `enum` | `string`, `number`, `boolean` | Allowed values. Cannot contain null — use `nullable: true`. |
| `pattern` | `string` | Regex, Python `re.search` semantics on every provider. Unanchored unless you write `^`/`$`. Bounded to 1 second, so a backtracking pattern fails validation instead of hanging the run. |
| `minimum` / `maximum` | `number` | Inclusive numeric bounds. |
| `minLength` / `maxLength` | `string` | Inclusive length bounds. |
| `minItems` / `maxItems` | `array` | Inclusive integer counts from 0 to `2^64 - 1` on 64-bit Python (`2^32 - 1` on 32-bit Python). Either bound works without `items`. |
| `nullable` | any | Permit null. Default `false`. |
| `required` | object properties | Default `true`. Rejected on a root-level output field — valid only inside `properties`. |

Illegal combinations fail at load time: `pattern` on a number, an `enum` member
that does not match the declared type, `minLength` above `maxLength`,
`minItems` above `maxItems`, a regex
that does not compile. Unknown keys are rejected too, so a misspelled
`minlength` fails validation rather than silently leaving the field
unconstrained.

**Referencing optional and nullable fields in templates.** Templates render with
`StrictUndefined`, so referencing an omitted `required: false` property raises a
template error, and a `nullable` field that came back null renders the string
`None`. Guard both:

```yaml
output:
  notes: "{{ agent.output.notes if agent.output.notes is not none else '' }}"
  comments: "{{ agent.output.details.comments if agent.output.details.comments is defined else '' }}"
```

## Template Syntax

### Variable Access

```jinja2
{{ workflow.input.param_name }}    # Workflow input
{{ workflow.name }}                 # Workflow name
{{ workflow.description }}          # Workflow description
{{ workflow.dir }}                  # Directory containing the workflow YAML (all context modes)
{{ workflow.file }}                 # Absolute path to the workflow YAML
{{ agent_name.output.field }}       # Agent output field
{{ output.field }}                  # Current agent output (in routes)
```

### Conditionals

```jinja2
{% if condition %}
  content
{% elif other_condition %}
  other content
{% else %}
  fallback content
{% endif %}
```

### Checking for Defined Variables

```jinja2
{% if agent_name is defined and agent_name.output %}
  {{ agent_name.output.field }}
{% endif %}
```

### Loops

```jinja2
{% for item in agent_name.output.items %}
  - {{ item }}
{% endfor %}
```

### Filters

```jinja2
{{ value | upper }}                 # Uppercase
{{ value | lower }}                 # Lowercase
{{ value | default("fallback") }}   # Default value
{{ value | length }}                # Length
{{ value | join(", ") }}            # Join array
{{ value | json }}                  # JSON serialize
{{ value | fromjson }}              # Parse a JSON string into native data
```

## Route Conditions

### Comparison Operators

```yaml
when: "{{ output.score >= 90 }}"      # Greater than or equal
when: "{{ output.score < 50 }}"       # Less than
when: "{{ output.status == 'done' }}" # Equality
when: "{{ output.status != 'error' }}"# Inequality
```

### Logical Operators

```yaml
when: "{{ output.score >= 90 and output.approved }}"
when: "{{ output.retry or output.force }}"
when: "{{ not output.failed }}"
```

### String Operations

```yaml
when: "{{ 'error' in output.message }}"
when: "{{ output.status.startswith('success') }}"
```

### simpleeval Syntax (legacy)

```yaml
when: "status == 'success'"          # Without Jinja2 braces
when: "score > 5 and valid"
```

## MCP Server Examples

### Stdio Server

```yaml
runtime:
  mcp_servers:
    web-search:
      command: sh
      args: ["-c", "MODE=stdio DEFAULT_SEARCH_ENGINE=bing exec npx -y open-websearch@latest"]
      tools: ["*"]
```

### HTTP Server

```yaml
runtime:
  mcp_servers:
    remote-api:
      type: http
      url: https://mcp.server.example.com/
      headers:
        Authorization: "Bearer ${API_TOKEN}"
      tools: ["*"]
```

### SSE Server

```yaml
runtime:
  mcp_servers:
    streaming:
      type: sse
      url: https://sse.server.example.com/
      tools: ["*"]
```

### With Environment Variables

```yaml
runtime:
  mcp_servers:
    custom:
      command: node
      args: ["./server.js"]
      env:
        API_KEY: "${API_KEY}"
        DEBUG: "true"
      tools: ["*"]
```

### Selective Tool Access

```yaml
runtime:
  mcp_servers:
    web-search:
      command: npx
      args: ["-y", "open-websearch@latest"]
      tools: ["search", "fetch"]   # Only these tools (not ["*"])
```

## Custom Provider Routing (Ollama / vLLM / Azure OpenAI)

`runtime.provider` accepts either the bare string shorthand
(`provider: copilot`) or a structured `ProviderSettings` object that
routes the Copilot SDK at OpenAI-compatible / Azure / Anthropic
endpoints (Ollama, vLLM, LM Studio, Azure OpenAI, etc.).

### Schema

```yaml
runtime:
  provider:
    name: string                  # "copilot" (default), "openai", "claude", "claude-agent-sdk", "hermes", "apple" (name only), "cursor", "antigravity"
    type: string                  # "openai" | "azure" | "anthropic" (Copilot-only)
    wire_api: string              # "completions" | "responses" (Copilot-only)
    base_url: string              # Endpoint base URL (copilot + hermes)
    api_key: string               # SecretStr; redacted in dumps. (copilot + hermes)
    bearer_token: string          # SecretStr; takes precedence over api_key. (Copilot-only)
    headers: {string: string}     # Extra HTTP headers (Copilot-only)
    azure:                        # Azure-specific options (requires type: azure)
      api_version: string         # e.g. "2024-10-21"
    runtime_url: string           # Existing Copilot headless runtime (Copilot-only)
    runtime_token: string         # SecretStr; requires runtime_url (Copilot-only)
    hermes_home: string           # Path to Hermes home directory/profile (Hermes-only)
    hermes_toolsets: [string]     # Hermes toolset names to enable (Hermes-only; null=all, []=none)
    agy_mode: string              # Antigravity: auto | accept-edits | plan; unset = CLI Default (not read-only)
    agy_skip_permissions: boolean # Antigravity: true selects Auto when mode unset; explicit plan wins
    agy_sandbox: boolean          # Antigravity: terminal restrictions only; did not stop edits/commands in Auto (1.6.7)
    cursor_trust: boolean         # Cursor: trusted workspace; allows file edits without force, not shell commands
    cursor_force: boolean         # Cursor: auto-approves shell commands unless explicitly denied
    cursor_mode: string           # Cursor: agent | plan | ask; ask/plan are read-only
```

Antigravity's Default Agent Mode is applied for the session only (`agentMode:
""`), overriding a saved Agent Mode but honoring saved permission grants. For
read-only use omit `tools: []` and set `agy_mode: plan`; read-only tools remain.

### Local OpenAI-compatible endpoint (Ollama)

```yaml
runtime:
  provider:
    name: copilot
    type: openai
    wire_api: completions
    base_url: http://localhost:11434/v1
    api_key: ${OPENAI_API_KEY:-ollama}
  default_model: llama3.1
```

### Azure OpenAI

```yaml
runtime:
  provider:
    name: copilot
    type: azure
    base_url: https://<resource>.openai.azure.com
    api_key: ${AZURE_OPENAI_API_KEY}
    azure:
      api_version: "2024-10-21"
  default_model: gpt-4o
```

### Activation and env-var fallbacks

Custom routing activates **only** when YAML sets at least one
non-`name` field. Ambient env vars alone never divert default
routing. Once activated, missing fields fall back from env:

| Field | Env-var chain |
|---|---|
| `base_url` | `COPILOT_PROVIDER_BASE_URL` → `OPENAI_BASE_URL` |
| `api_key` | `COPILOT_PROVIDER_API_KEY` *(only)* |
| `bearer_token` | `COPILOT_PROVIDER_BEARER_TOKEN` *(only)* |

Ambient `OPENAI_API_KEY` is **not** an implicit fallback (would leak
OpenAI credentials to arbitrary `base_url`); use the
`${OPENAI_API_KEY}` YAML interpolation for explicit opt-in.

### Validator rules

The schema rejects these misconfigurations at config-load time:

- `name == "claude"` (or other non-copilot/hermes) with any non-`name` field set (`base_url`/`api_key` are supported for `copilot` and `hermes`; structured config for other providers is not yet implemented)
- `type: azure` without `azure: { api_version: ... }` (or vice versa)
- Anchorless fields: `wire_api`, `type`, `headers`, `azure` alone
  without `base_url` / `api_key` / `bearer_token`
- Empty containers / `SecretStr`: `headers: {}`, `api_key: ""`,
  `bearer_token: ""`, `azure: { api_version: null }`

When custom routing activates but every resolved field ends up empty,
the Copilot provider raises `ProviderError` rather than silently
falling back to default routing.

### Existing Copilot runtime

Set `runtime_url` to connect to an existing `copilot --headless` process
instead of spawning one. `runtime_token` must match the server's
`COPILOT_CONNECTION_TOKEN` when socket authentication is enabled. YAML values
fall back to `COPILOT_PROVIDER_RUNTIME_URL` and
`COPILOT_PROVIDER_RUNTIME_TOKEN`.

Runtime transport and model-provider routing are independent, so
`runtime_url` can be combined with `base_url`, `api_key`, `type`, and related
fields. The runtime URL selects the CLI process; routing fields configure each
model session. The transport is raw TCP, even when the URL includes an HTTP(S)
scheme.

## Validation Rules

### Workflow Validation

- `name` must be present and non-empty
- `entry_point` must reference a valid agent, parallel group, or for-each group
- All referenced agents/groups must be defined
- Input parameter names must be valid identifiers
- Unknown fields on `WorkflowConfig`, `AgentDef`, `ParallelGroup`, and `ForEachDef` are **rejected** (not silently dropped)
- Warning when `OTEL_EXPORTER_OTLP_ENDPOINT` is set but the `telemetry` extra is not installed

### Agent Validation

- `name` must be unique within workflow
- `routes` required for type `agent` (not for `human_gate`)
- All route targets must be valid agent names, group names, `$end`, or `self`
- `when` conditions must be valid Jinja2 expressions
- `human_gate` agents require `options` and `prompt`
- `wait` agents require `duration`; literal values must be `> 0` and `≤ 86400s` (24h)

### Parallel Group Validation

- Must contain at least 2 agents
- All referenced agents must exist
- Route targets must be valid
- `script`, `workflow`, and `wait` steps cannot be used inside parallel groups
- Two members cannot declare the same `session_key` (concurrent executions cannot share a session)

### For-Each Validation

- `source` must be dotted path with at least 3 parts (e.g., `agent.output.field`)
- `as` must be a valid Python identifier, not a reserved name
- `max_concurrent` must be 1-100
- Nested for-each groups are not allowed
- `script` and `wait` steps cannot be used as inline agents in for-each groups
- The inline agent cannot declare a `session_key` when `max_concurrent > 1`

### Routing Validation

- At least one route must be reachable (not all conditional)
- Circular routes are allowed but require `max_iterations`
- All agents must be reachable from `entry_point`
- All paths must eventually reach `$end`

## Error Messages

| Error | Cause | Solution |
|-------|-------|----------|
| `Missing entry_point` | No `entry_point` in workflow | Add `entry_point: agent_name` |
| `Unknown agent: X` | Route targets non-existent agent/group | Check names match |
| `Unreachable agent: X` | Agent not reachable from entry | Add route to agent or remove |
| `No terminal route` | No path reaches `$end` | Add `$end` route |
| `Invalid condition` | Malformed `when` clause | Check Jinja2 syntax |
| `Parallel needs 2+ agents` | Parallel group has < 2 agents | Add more agents |
| `Invalid source format` | For-each source path invalid | Use `agent.output.field` format |
| `Reserved loop variable` | `as` uses reserved name | Choose different variable name |
