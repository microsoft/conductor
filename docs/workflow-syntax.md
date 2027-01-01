# Workflow Syntax Reference

This document provides a comprehensive reference for the Conductor workflow YAML syntax.

## Table of Contents

- [Workflow Configuration](#workflow-configuration)
- [Agents](#agents)
- [Parallel Groups](#parallel-groups)
- [Routes](#routes)
- [Continue-as-New](#continue-as-new)
- [Inputs and Outputs](#inputs-and-outputs)
- [Limits and Safety](#limits-and-safety)
- [Tools](#tools)
- [Skills](#skills)
- [Plugins](#plugins)
- [Execution Profiles](#execution-profiles)
- [Secret Bindings](#secret-bindings)
- [Context Compaction](#context-compaction)
- [External File References](#external-file-references)
- [Run Bundles](#run-bundles)
- [Workspace Lifecycle](#workspace-lifecycle)

## Workflow Configuration

The top-level `workflow` section defines metadata and behavior for the entire workflow.

```yaml
workflow:
  name: string                      # Required: Unique workflow identifier
  description: string               # Optional: Human-readable description
  entry_point: string               # Required: Name of first agent to execute

  metadata:                         # Optional: free-form key/value metadata
    tracker: ado                    # surfaced in the workflow_started event
    project_url: https://...        # CLI --metadata / -m can add or override

  instructions:                     # Optional: instruction text prepended to
                                    # every agent prompt. Entries are literal
                                    # text; load a file's contents with !file
                                    # (path relative to this workflow file).
    - !file ./docs/conventions.md
    - "Always respond in English."

  workspace:                        # Optional: workspace retention lifecycle
    mode: shared                    # shared (default) | isolated (reserved)
    persistence: ephemeral          # ephemeral (default) | durable | on-failure

  defaults:                         # Optional: workflow-wide step defaults
    restart:
      mode: rerun                   # rerun (default) | fail | reuse (reserved)

  limits:
    max_iterations: 10              # Default: 10, max: 500 (per generation)
    timeout_seconds: 600            # Optional: Maximum wall-clock time (seconds)
    budget_usd: 5.00                # Optional: Cost cap in USD (no tracking when unset)
    budget_mode: audit              # audit (default) | enforce
    max_generations: 100            # Optional: lifetime ceiling for $continue runs
                                    # (counts the first generation; unset = unlimited)

  context_mode: accumulate          # accumulate | snapshot | minimal (default: accumulate)

  runtime:
    provider: copilot               # copilot | claude | hermes | claude-agent-sdk
                                      # Structured object form (e.g. custom routing,
                                      # or the experimental `aca` sandbox provider)
                                      # is also accepted — see docs/configuration.md
                                      # and docs/providers/aca.md.
    default_model: gpt-5.2
    temperature: 0.7
    max_tokens: 4096
    default_reasoning_effort: medium  # Optional: low | medium | high | xhigh | max
                                      # Workflow-wide default for reasoning /
                                      # extended-thinking effort. Inherited by
                                      # every provider-backed agent unless it
                                      # declares its own `reasoning.effort`.
                                      # See docs/configuration.md#reasoning-effort.

    checkpoint:                       # Optional: periodic checkpoints (off by default)
      every_agent: true               # Save after each step boundary (governs alone when true)
      every_seconds: 300              # Throttle: save at most this often (used only when every_agent is false)
      keep_last: 5                    # Retain this many periodic checkpoints per run

    default_context_tier: default     # Optional: default | long_context (Copilot only)
                                      # Workflow-wide default for the model's
                                      # context-window tier. Inherited by every
                                      # provider-backed agent unless it declares
                                      # its own `context_tier`.
                                      # See docs/configuration.md#context-tier.

    default_fusion_tier: high         # Optional: standard | high | max (Copilot only)
                                      # Applies to agents whose model is `fusion`
                                      # and that set neither fusion_tier nor
                                      # auto_tier. Mutually exclusive with
                                      # default_auto_tier.
    default_auto_tier: efficiency     # Optional: Auto routing preference (Copilot only)
                                      # Applies to agents whose model is `auto`.
                                      # See docs/configuration.md#copilot-fusion-and-auto-routing.

    idle_timeout_seconds: 90          # Optional: seconds without SDK events before a
                                      # Copilot session is treated as idle (Copilot only).
                                      # Default: 90. Suppressed entirely while a tool
                                      # call is in flight.
    max_idle_recovery_attempts: 5     # Optional: "please continue" prompts sent before
                                      # failing an idle Copilot session (Copilot only).
                                      # Default: 5. 0 means fail on first genuine idle.

    working_dir: "/path/to/cwd"       # Optional: default for this workflow's agents,
                                      # scripts, and direct stdio MCP.
                                      # Relative paths resolve from the run's base.
                                      # Use "{{ workflow.dir }}/target-repo" for a
                                      # directory next to this workflow YAML.
```

**Workflow metadata** is included verbatim in the `workflow_started` event and lets downstream consumers (dashboards, queue runners, observability tools) adapt without parsing the YAML. CLI `--metadata key=value` flags merge on top of YAML metadata (CLI wins on conflicts).

**Instructions** are loaded once and prepended to every agent's rendered prompt. They are inherited by sub-workflows and persisted in checkpoints so resume continues to use the same instructions. Each YAML `instructions:` entry is literal text; use a [`!file` include](#text-includes-file) to load a file's contents (a plain path string is sent as the path text itself). For files chosen at run time, pass `--instructions PATH` on the CLI, or pass `--workspace-instructions` to auto-discover `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, and `.github/instructions/**/*.instructions.md` by walking from CWD up to the git root. Scoped `.github/instructions/` files are included when their `applyTo` glob overlaps the launch directory — see the [Workspace Instructions section in the CLI reference](cli-reference.md#workspace-instructions) for the exact rules.

### Context Modes

- **`accumulate`** (default): Agents see all previous agent outputs
- **`snapshot`**: Agents see only the context at workflow start
- **`minimal`**: Agents see only their direct dependencies

## Agents

Agents are defined in the `agents` list. Each agent represents a unit of work.

```yaml
agents:
  - name: string                    # Required: Unique agent identifier
    description: string             # Optional: Purpose description
    type: agent                     # agent | human_gate | questions | script | workflow | wait | terminate (default: agent)
    model: string                   # Optional: Model identifier (e.g., 'claude-sonnet-4.5')

    prompt: |                       # Required for type=agent: Agent instructions
      Multi-line prompt with Jinja2 templates
      {{ workflow.input.field }}
      {{ previous_agent.output.field }}

    input:                          # Optional: Explicit input declarations
      field_name:
        from: "{{ expression }}"
        type: string                # string | number | boolean | array | object
        required: true

    output:                         # Optional: Output schema for validation
      field_name:
        type: string                # string | number | boolean | array | object
        description: "Field purpose"
        enum: ["a", "b"]             # Optional: Allowed scalar values (string/number/boolean)
        pattern: "^[a-z]+$"          # Optional: Regex pattern (string type only)
        minimum: 0                   # Optional: Inclusive minimum (number type only)
        maximum: 100                 # Optional: Inclusive maximum (number type only)
        minLength: 1                 # Optional: Minimum string length (string type only)
        maxLength: 50                # Optional: Maximum string length (string type only)
        nullable: true               # Optional: Allow null value (default: false)
        required: false              # Optional: Only inside object properties (default: true)

    output_mode: raw                # Optional: raw | envelope (default: inferred)
                                    # raw: skip JSON extraction, wrap response
                                    #   as {"result": "<text>"}. Cannot be
                                    #   combined with output:.
                                    # envelope: explicit opt-in to structured
                                    #   output pipeline (same as default when
                                    #   output: is declared).

    tools:                          # Optional: Agent-specific tools
      - tool_name

    reasoning:                      # Optional: per-agent reasoning override
      effort: high                  # low | medium | high | xhigh | max
                                    # Overrides runtime.default_reasoning_effort.
                                    # Only valid on type=agent (rejected on
                                    # script, human_gate, questions, workflow).
                                    # See docs/configuration.md#reasoning-effort.

    retry:                          # Optional: per-agent retry policy
      max_attempts: 3               # 1-10 (default 1 = no retry)
      backoff: exponential          # exponential | fixed
      delay_seconds: 2              # base delay before first retry
      retry_on:                     # error categories that trigger retry
        - provider_error
        - timeout
      max_parse_recovery_attempts: 3  # 0-10; omit for provider default

    on_failure:                     # Optional: route a classified failure
      to: fallback_agent            #   to a handler (step, group or $end);
                                    #   sequential agents only. See
                                    #   "Failure Routing (on_failure)" below.

    context_tier: long_context      # Optional: per-agent context-tier override
                                    # default | long_context (Copilot only)
                                    # Overrides runtime.default_context_tier.
                                    # Composes with reasoning. Only valid on
                                    # type=agent (rejected on script,
                                    # human_gate, questions, workflow).
                                    # See docs/configuration.md#context-tier.

    fusion_tier: high               # Optional: Copilot Fusion tier (Copilot only)
                                    # standard | high | max, or a {{ }} template.
                                    # Requires model `fusion` (or `auto`).
    auto_tier: efficiency           # Optional: Copilot Auto routing preference
                                    # Requires model `auto`. Mutually exclusive
                                    # with fusion_tier; either one replaces the
                                    # runtime routing default for this agent.
                                    # Only valid on type=agent.
                                    # See "Copilot Routing Tiers" below.

    routes:                         # Optional: Routing logic
      - to: next_agent              # Agent name or $end
        when: "{{ condition }}"     # Optional: Route condition
```

If a sequential LLM agent's `prompt`, `system_prompt` or `model` template fails
to render during primary execution (for example, `{{ workflow.input.payload.summary }}` when
`payload` has no `summary` key), no provider call is made. The run emits
`agent_failed` for that agent and then `workflow_failed`, and both events keep
the full template diagnostic, including its suggestion. Parallel members emit
`parallel_agent_failed` instead, and for-each items emit `for_each_item_failed`;
their group's `failure_mode` determines whether the workflow fails or continues.
Errors in routes or the workflow `output` that occur after an agent completes
are reported only as `workflow_failed`, and cancelling a run does not produce
`agent_failed`.

### Copilot Routing Tiers

`fusion_tier` and `auto_tier` ask the Copilot runtime to route an agent's
calls instead of using one named model. They are Copilot-only, only valid on
`type: agent`, and mutually exclusive.

```yaml
agents:
  - name: draft
    model: fusion
    fusion_tier: high                 # standard | high | max
    prompt: "Draft {{ workflow.input.topic }}"

  - name: review
    model: auto
    auto_tier: "{{ workflow.input.route | default('efficiency') }}"
    prompt: "Review the draft"
```

- **Templates** render with the agent's context when it runs. A Fusion tier
  must render to `standard`, `high` or `max`; an Auto tier must render to a
  nonblank identifier. Either rule failing stops the agent before any model
  call.
- **Defaults**: an agent without either field inherits
  `runtime.default_fusion_tier` when its model is `fusion`, or
  `runtime.default_auto_tier` when its model is `auto`. Setting either field
  replaces the default entirely.
- **Omission and resume**: with neither field nor a matching default, nothing is
  sent. New sessions use the runtime's default routing, and resumed sessions
  keep the tier the runtime stored with them. A configured tier is resent on
  resume. An explicit tier fixes the requested routing preference, not model
  choices or results.
- **Auxiliary sessions**: dialog turns and `validator:` graders take only the
  workflow defaults (when their model matches), never the agent's own tier.
- **Cost**: Fusion tokens are reported under the configured selector (for
  example `fusion`) with an unknown cost unless `cost.pricing` names it. They
  are never priced at the rate of the last model that ran.

See [Copilot Fusion and Auto Routing](configuration.md#copilot-fusion-and-auto-routing)
for requirements, BYOK restrictions and runtime support.

### Retry Policy

Per-agent retry controls how an agent retries on transient failures. The `retry:` block is optional; when omitted the provider's own default applies (`copilot`, `claude` and `openai` make up to 3 attempts). When a `retry:` block is present, its `max_attempts` defaults to `1` (no retry).

`max_attempts` and `retry_on` are applied only by providers whose execution path runs a Conductor retry loop: `copilot`, `claude` and `openai`. `hermes` and `claude-agent-sdk` make a single attempt per agent execution and do not apply `max_attempts` (their in-session structured-output recovery, `max_parse_recovery_attempts`, still applies to Hermes). Use [`on_failure`](#failure-routing-on_failure) to handle their terminal failures.

The `timeout` category means a provider **request** timed out. It is not the agent's `timeout_seconds` deadline: when `timeout_seconds` expires the whole agent execution is cancelled and fails with an agent timeout, which is never retried.

```yaml
agents:
  - name: analyzer
    prompt: "Analyze the input"
    output:
      summary:
        type: string
    retry:
      max_attempts: 3
      backoff: exponential
      delay_seconds: 2
      retry_on:
        - provider_error
        - timeout
      max_parse_recovery_attempts: 0   # disable parse recovery for this agent
```

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `max_attempts` | `1-10` | `1` | Total attempts including the first. `1` = no retry. |
| `backoff` | `exponential \| fixed` | `exponential` | Backoff strategy between retries. |
| `delay_seconds` | `0.0-300.0` | `2.0` | Base delay in seconds before the first retry. See below for how it interacts with the internal backoff cap. |
| `retry_on` | list | `[provider_error, timeout]` | Error categories that trigger a retry. |
| `max_parse_recovery_attempts` | `0-10` | Provider default | In-session recovery attempts before giving up. See below. |

`delay_seconds` also raises the provider's internal 30s backoff cap when set above 30, rather than being clamped down to it: the effective cap is `max(30, delay_seconds)`. It does **not** change the cap when set below 30 — with the default `delay_seconds: 2.0` and `backoff: exponential`, the wait sequence is `2, 4, 8, 16, 30, 30` seconds, well beyond `delay_seconds` itself. Setting `delay_seconds: 60` raises the cap to 60s, so waits grow up to ~60s before the default `jitter` of `0.25` (applied after the cap) adds up to another 25%. Note that once `delay_seconds` reaches or exceeds 30s, the base delay and the cap become equal, so `backoff: exponential` degenerates into a fixed wait on every attempt.

For HTTP 429 responses from the `openai` and `claude` providers, a valid numeric
`Retry-After` header (or `retry_after` in the response body) is a minimum wait.
An allowed retry waits for the longer of that minimum and the local backoff.
There is no fixed time limit on this wait. Set `timeout_seconds` on the agent
or `workflow.limits.timeout_seconds` to bound the total runtime, including
the wait. A timeout ends the wait, while an interrupt delivered to the agent
pauses the step without sending another request. If you stop instead of
resuming, a file-backed workflow saves a checkpoint at the interrupted step.
A delay too large for the timer is reported
as a rate limit without retrying. If no structured delay is available,
Conductor uses local backoff; it does not infer delays from error messages.
The `copilot` provider uses local backoff and reports the HTTP status and error
codes when its SDK supplies them.

#### `max_parse_recovery_attempts`

When an agent declares `output:` (structured JSON), the provider checks the model's response two ways: it parses the JSON, then validates the parsed fields against the declared schema. If either check fails, a correction prompt is sent in the same session asking the model to fix its response. This field controls how many correction prompts to send.

Both failure kinds are covered:

- **Syntax failures** — the response isn't valid JSON at all.
- **Schema-shape failures** — the response is valid JSON but a field has the wrong type, such as returning an object where `type: string` was declared.

Before validating, providers apply one conservative normalization: if a scalar field (`string`, `number`, `boolean`) receives an object holding exactly one value of the expected type under either the field's own name or a generic `value`/`result` key, that value is unwrapped and a warning is logged. Two or more matching candidates count as ambiguous, and a wrapper with any other key shape is left alone — both are re-prompted rather than guessed at, so an object like `{"error": "I could not complete the task"}` never becomes the answer.

A response that parses as JSON but isn't an object at all (a bare `42` or an array) is re-prompted as a shape failure rather than failing the run. Providers word it differently: Hermes rewrites a non-object into `{"result": ...}` before validating, so it surfaces as a missing declared field instead.

- **Omit** (default): Use the provider default (Copilot=5, Claude=2, Hermes=3).
- **`0`**: Disable recovery entirely — fail immediately.
- **`1-10`**: Custom limit.

This is useful when you know an agent's output is simple and a single attempt should suffice, or when you want to fail fast instead of burning tokens on recovery loops.

When the budget runs out, a schema-shape failure raises the specific validation error naming the offending field and its expected type, while a syntax failure raises a provider error. Each recovery attempt emits an `agent_parse_recovery` event, visible in the dashboard activity stream and the structured event log.

### Failure Routing (`on_failure`)

By default an agent that still fails after its provider's retries and recovery are exhausted fails the workflow. A sequential agent can instead hand a terminal failure to a handler:

```yaml
agents:
  - name: analyzer
    model: gpt-5.2
    prompt: "Analyze {{ workflow.input.topic }}"
    output:
      summary: {type: string}
    on_failure:
      to: fallback_analyzer          # a step, parallel group, for-each group or $end
    routes:
      - to: report

  - name: fallback_analyzer
    model: claude-haiku-4.5
    prompt: |
      The primary analysis failed ({{ analyzer.error.kind }}: {{ analyzer.error.message }}).
      Produce a shorter analysis of {{ workflow.input.topic }}.
    output:
      summary: {type: string}
    routes:
      - to: report
```

`on_failure` takes exactly one field, `to`. It has no `when`, `output` or retry settings; the handler's own `routes:` decide what happens next. `routes:` stay success-only: they are never evaluated for a failed agent, so a failure can't be mistaken for an output.

**What is routed.** Only failures the provider or executor explicitly classifies:

| `error.kind` | Meaning |
|---|---|
| `provider_error` | The model provider/API reported a terminal error (an error response, rate limit or server error after retries, or a connection failure reported by the SDK). |
| `timeout` | A provider request timed out (an SDK request timeout or HTTP 408). |
| `parse_error` | The final model response could not be parsed as the declared structured output, including when parse recovery is disabled or exhausted. |
| `schema_error` | The final model response parsed but did not match the declared `output:` schema. |

**What stays fatal.** Everything else fails the workflow exactly as before, even with `on_failure` declared: configuration and validation errors (template errors, unknown tools, an unsupported model, credentials refused locally), the agent's `timeout_seconds` deadline, the workflow timeout and budget, session watchdogs (`max_session_seconds`, stuck sessions, `max_agent_iterations`), iteration limits, cancellation, user stops, and any failure whose teardown could not be confirmed (a session or runtime that may still be running). Unrecognized SDK errors are never routed, and a message that merely mentions "timeout" is not treated as one. A `validator:` verdict is not a failure: the validator still fails open, and a failed grading never routes.

**The error in context.** The handler reads `<agent>.error.kind` and `<agent>.error.message` (bounded to about 2,000 characters and redacted like checkpoint values). A failed agent has **no** output: `<agent>.output` is undefined after a failure, and a stale output from an earlier visit is removed. A later success clears the error again.

- `accumulate`: the failed agent appears as `{error: {kind, message}}`.
- `last_only`: when the failed agent is the previous step, it appears as `{error: {...}}`, never as an empty output.
- `explicit`: declare `analyzer.error`, `analyzer.error.kind` or `analyzer.error.message` in `input:` (append `?` when the handler can also be reached without a failure). For agents that do **not** declare `on_failure`, `x.error` keeps its existing meaning, shorthand for the output field `x.output.error`; `x.output.error` always refers to the output field.

When a step can be reached both after a success and after a failure, guard the references, for example `{% if analyzer is defined and analyzer.error is defined %}`. The root check is necessary with optional explicit inputs such as `input: [analyzer.error?]`: after a success, `analyzer` itself can be absent from the handler's context.

**Events and limits.** The failed agent emits one `agent_failed` event with `handled: true`, `error_kind` and `on_failure`. This selects a handler subject to timeout, budget and interruption safeguards; it does not guarantee dispatch. If those limit checks pass, a `route_taken` event with `on_failure: true` follows. No `agent_completed` or usage is invented for the failed agent, and a handled failure alone does not mark the workflow failed. The failure counts as one execution toward `limits.max_iterations`, so a handler that loops back to the failed agent is still bounded. A pause requested while the failed call was running is handled before the handler's provider call.

**Resume.** A handled failure does not write a checkpoint by itself. Only a checkpoint successfully saved at the handler boundary preserves that cursor and the source's error, so resuming that checkpoint runs the handler without re-running the failed agent. Periodic checkpointing is optional and may be time-throttled, so that boundary can be skipped. Otherwise recovery uses the last available checkpoint and may re-run the failed agent; resume requires a checkpoint to exist. Recovery is at-least-once. Older Conductor versions can load such checkpoints but cannot resume handlers that depend on `<agent>.error`.

**Where it is allowed.** Only on sequential `type: agent` steps, including agents inside a sub-workflow (which handle their own failures; a parent cannot catch a child's failure). It is rejected on parallel group members, for-each inline agents, `type: workflow` call sites, other step types and groups. `to` may name a step, a parallel group, a for-each group or `$end` (which builds the workflow `output:` as usual); `$continue` is not allowed — route to a handler whose routes continue the run. Remote runners (Docker, ACA) route a failure only when the runner reports its classification in a terminal error frame and completion is confirmed: Docker confirms clean runner shutdown, while ACA confirms invocation/stream completion, not shutdown of its persistent runner. Older runners never trigger routing.

### Field Constraints

Output field definitions support optional validation constraints to enforce value boundaries and formatting rules.

| Field | Applicable Type | Description | Semantics |
|-------|-----------------|-------------|-----------|
| `enum` | `string`, `number`, `boolean` | List of allowed scalar values | Uses exact value comparison. Cannot contain `null` (use `nullable: true` instead). |
| `pattern` | `string` | Regular expression pattern | Python `re.search` matching (unanchored by default; use `^` and `$` to anchor). Evaluated consistently on all providers. Matching is time-bounded (1 second); a pathological pattern fails validation instead of hanging the run. |
| `minimum` | `number` | Inclusive minimum numeric bound | Value must be greater than or equal to `minimum`. |
| `maximum` | `number` | Inclusive maximum numeric bound | Value must be less than or equal to `maximum`. |
| `minLength` | `string` | Inclusive minimum string length | String length must be greater than or equal to `minLength`. |
| `maxLength` | `string` | Inclusive maximum string length | String length must be less than or equal to `maxLength`. |
| `minItems` | `array` | Minimum item count | The array must contain at least this many items. |
| `maxItems` | `array` | Maximum item count | The array must contain at most this many items. |
| `required` | Any (object property only) | Whether the object property must be present | Default: `true`. **Must be `true` for root-level fields**; setting `required: false` at the root level is rejected by `conductor validate`. |
| `nullable` | Any | Whether `null` is an acceptable value | Default: `false`. When `true`, renders as `type: [T, "null"]` in JSON Schema. |

#### JSON Schema and Validation Semantics

- **Inclusive Bounds**: `minimum`, `maximum`, `minLength`, and `maxLength` represent inclusive bounds.
- **Array Length**: Set either `minItems` or `maxItems`, or both, to non-negative
  integers. Each bound must fit in a native unsigned integer (`usize`):
  at most 18,446,744,073,709,551,615 on 64-bit Python or 4,294,967,295 on
  32-bit Python. Omit a bound instead of setting it to `null`. Equal bounds
  require an exact count. `minItems` cannot exceed `maxItems`.
  Bounds apply to the array where you declare them, even without
  an `items` schema. A nullable array can still be `null`; a `null` element
  counts as one item. Conductor rejects an out-of-range array rather than
  truncating it. Providers that support output recovery can ask the model to
  correct the result.
- **Regex Pattern Matching**: `pattern` uses Python `re.search` semantics across all providers (including Claude). It matches anywhere in the target string unless explicitly anchored with `^` and `$`. Matching runs on a `re`-compatible engine with a 1-second wall-clock deadline per check: model output is untrusted input, so a pattern with catastrophic backtracking raises a validation error (which drives the provider's output-recovery loop) instead of stalling the workflow.
- **Nullable Fields**: Setting `nullable: true` renders the JSON Schema type as `type: [T, "null"]`, allowing the field to hold `null` or a value matching `type`.
- **Optional Object Properties**: The `required: false` constraint is permitted **only inside nested object properties** (e.g. `properties.details.required: false`). All root-level output fields must be required, so setting `required: false` on a root-level agent output field will be rejected during workflow validation (`conductor validate`).

#### Field Constraints Example

```yaml
agents:
  - name: evaluator
    prompt: "Evaluate the artifact and return structured metrics."
    output:
      status:
        type: string
        enum: ["passed", "failed", "pending"]
        description: "Execution status"
      score:
        type: number
        minimum: 0
        maximum: 100
        description: "Evaluation score between 0 and 100"
      code:
        type: string
        pattern: "^ERR-[0-9]{3}$"
        minLength: 7
        maxLength: 7
        description: "Error code in format ERR-123"
      sources:
        type: array
        maxItems: 3
        items:
          type: string
        description: "Up to three sources supporting the evaluation"
      notes:
        type: string
        nullable: true
        description: "Optional notes or null when absent"
      metadata:
        type: object
        description: "Additional execution metadata"
        properties:
          reviewer:
            type: string
            description: "Reviewer identifier"
          comments:
            type: string
            required: false
            description: "Optional comments property inside object"
```
### Choosing whether to declare `output:`

Declaring `output:` does two things at once: it asks the model to return JSON matching the schema, and it parses the response as structured JSON. For some agents that's what you want. For others it produces parse-recovery loops and burns tokens.

**Declare `output:`** when the agent emits small, strictly-structured JSON whose individual fields will be referenced downstream:

```yaml
agents:
  - name: classifier
    prompt: "Classify the input. Return {category, confidence}."
    output:
      category:
        type: string
      confidence:
        type: number
  - name: router
    prompt: |
      Category was {{ classifier.output.category }}.
      Confidence was {{ classifier.output.confidence }}.
```

**Omit `output:`** when the agent emits prose, Markdown, or large/nested JSON. Without a schema, conductor stores the full raw response as a single string under `.output.result`, and downstream agents read it directly:

```yaml
agents:
  - name: synthesizer
    prompt: |
      Produce a comprehensive Markdown report of the findings.
      The report may contain code blocks, tables, and quoted examples.
    # No output: declared — response is captured verbatim.
  - name: reviewer
    prompt: |
      Review the following report:

      {{ synthesizer.output.result }}
```

Why this matters: when an `output:` schema is declared, the model is asked to wrap its response in JSON. Large or prose-heavy responses tend to come back inside Markdown code fences, and any triple-backticks in the content can confuse the JSON-extraction step. Omitting `output:` for these agents avoids that whole class of failure and lets the model write naturally.

### `output_mode`

The `output_mode` field gives you explicit control over how the provider handles the agent's response. It accepts two values:

| `output_mode` | `output:` declared? | Behavior |
|---|---|---|
| *(not set)* | yes | Default structured-output pipeline: schema injected, JSON parsed and validated |
| *(not set)* | no | Raw response captured as `{"result": "<text>"}` |
| `raw` | no | Same as above, but makes intent explicit — useful for agents that must *never* attempt JSON extraction |
| `raw` | yes | **ValidationError** — these options are incompatible |
| `envelope` | yes | Same as the default structured pipeline (explicit opt-in) |
| `envelope` | no | Raw response captured as `{"result": "<text>"}` |

**Use `output_mode: raw`** when an agent produces large Markdown reports, code, or free-form prose. This bypasses JSON extraction entirely — no schema instructions are injected, no parse-recovery loop runs, and the model's full response is available as `{{ agent.output.result }}`:

```yaml
agents:
  - name: report_writer
    output_mode: raw
    prompt: |
      Write a detailed analysis report. Include code examples,
      tables, and any formatting you need.
    # No output: block — output_mode: raw is incompatible with output:
  - name: reviewer
    prompt: |
      Review the following report:

      {{ report_writer.output.result }}
```

**Use `output_mode: envelope`** when you want to make the structured-output intent explicit (equivalent to the default when `output:` is declared):

```yaml
agents:
  - name: classifier
    output_mode: envelope
    prompt: "Classify the input."
    output:
      category:
        type: string
      confidence:
        type: number
```

`output_mode` is only valid on provider-backed agents (the default type). It cannot be set on `script`, `human_gate`, `questions`, or `workflow` agents.

### Working Directory

Provider-backed agents that support `working_dir`, script steps, and direct
stdio MCP steps use a working directory independently of the YAML location:

```yaml
agents:
  - name: repository_analyst
    working_dir: "./my-project-repo"     # Optional: working directory (Jinja2 template)
    prompt: |
      Examine the repository files and list any issues.
```

#### Precedence and Path Resolution

1. **Agents and scripts:** Step `working_dir`, then the current workflow's
   `workflow.runtime.working_dir`, then the run's base directory.
2. **Direct stdio MCP (`type: mcp`):** The current workflow's
   `workflow.runtime.working_dir`, then the run's base. No step override.
3. **Templates:** Conductor renders only the selected value; an empty result
   is an error. For example, `working_dir: "{{ find_repo.output.path }}"` can
   use a previous step's output.

An omitted value uses the base. Relative paths, including `.` and `./`,
resolve from the same base:

| Execution filesystem | Base |
|---|---|
| Ordinary Local | Directory captured when the root run starts |
| Retained Local or standalone OCI running locally | Root bundle directory in the writable projection |
| Docker | Root bundle directory under `/workspace`, typically `/workspace/main` |
| Kubernetes | Root bundle directory under `/workspace`, typically `/workspace/main` |

An OCI bundle root of `.` means the projection root itself. Child workflows,
including children invoked through `for_each`, share the base in their
execution filesystem, not the previous step's directory or their parent's
runtime setting. A permitted external ordinary Local child of an ephemeral
OCI run uses the captured host base.

To keep YAML-relative behavior, set `working_dir: "{{ workflow.dir }}"` or
`working_dir: "{{ workflow.dir }}/target-repo"` (under `workflow.runtime`
for direct MCP). Set `working_dir: "."` on a script to select the base even
when its workflow sets a runtime default. On ordinary Local, agents and
direct MCP expand `~` in this field; scripts do not.

`workflow.dir` and `workflow.file` refer to the current workflow's own YAML.
For managed execution they point to the staged copy when rendering working
directories and execution fields such as agent prompts, script commands,
arguments and stdin, and direct MCP arguments. Source lookup, includes,
`settings_dir`, and selected skill and plugin dependencies are unchanged.

For Docker-backed agents, Docker checks the mapped directory in the live
workspace rather than on the host. An agent can therefore use a directory
created by an earlier Docker script step, even when that directory is absent
from the host and the original bundle. See
[Docker agent working directories](#docker-agent-working-directories).

#### Key Restrictions and Exclusions

- **Rejected Step Types:** The `working_dir` field is strictly rejected on `wait`, `set`, `terminate`, `human_gate`, `questions`, and `workflow` (sub-workflow) step types. Defining `working_dir` on these steps raises a `ValidationError` at load time.
- **Provider support:** An explicit agent or runtime directory requires an
  agent provider that supports it. ACA uses its separate `sandbox.working_dir`.
- **Ordinary Local dialogs:** The primary agent, including its call after a
  dialog, uses the resolved directory. Separate evaluator and dialog turns
  do not use this rule.

> ⚠️ **Warning: Working directory is NOT a sandbox**
> Setting `working_dir` doesn't restrict the model's filesystem access. The model can still read and write files outside this directory if it uses absolute paths or parent directory traversals (e.g., `../`). Avoid relying on this configuration to sandbox untrusted model execution.
> With `claude-agent-sdk`, file tools and MCP Roots follow the effective cwd.
> If project settings are already enabled, project instructions, settings and
> hooks also follow that directory. Check which checkout is selected after
> migrating; cwd selection does not enable a settings tier. The existing
> concurrency guard for a shared `(session_key, cwd)` still applies.

### Target-Repository Skills (`settings_dir`)

`settings_dir` names a second directory whose `.claude/skills` the agent may
use, and whose tree the model's built-in file tools may read **when the agent
has them** (`native_tools: claude_code`). It carries the *skills* third of a
Claude Code `project` settings tier and nothing else of it — the table below is
exact about which — and the filesystem half, where it applies, does not depend
on any tier being enabled. It applies only to `claude-agent-sdk` agents.
Setting it against any other provider is an **error**, reported by `conductor
validate` and again at run time — not a silently dropped field. The skills half
additionally requires `runtime.provider.setting_sources` to enable the `project`
tier. The filesystem half requires built-in file tools: under the default
`native_tools: none`, or an agent's own `tools: []`, there are none for the
grant to widen — see [Native Tools](#native-tools-native_tools).

```yaml
workflow:
  runtime:
    provider:
      name: claude-agent-sdk
      setting_sources: [project]

agents:
  - name: judge
    settings_dir: "{{ setup_worktree.output.worktree_path }}"
    prompt: Review the change against this repository's conventions.
```

#### Why it is separate from `working_dir`

An agent's cwd does two unrelated jobs, and on this provider they conflict.
The `claude` CLI supports the MCP Roots protocol and advertises exactly one
root — its cwd. A filesystem MCP server therefore **discards the directories
in its own argv** and permits cwd alone; `--add-dir` takes no part in that
negotiation, so it cannot widen what a server allows. cwd is simultaneously
the directory the `project` settings tier resolves against.

So pointing `working_dir` at a target repository to pick up that repository's
skills also narrows the agent's only MCP root onto it, and any sibling path
the step still has to read — an artifacts directory, a second checkout — is
denied. Widening cwd back loses the repository's conventions.

`settings_dir` splits the two. Skills are discovered from cwd **and** from
`settings_dir`, so cwd can stay wide enough to contain everything the agent
must read:

```yaml
agents:
  - name: judge
    # No working_dir: cwd stays the launch directory, which contains both the
    # worktree and the artifacts this judge reads through the filesystem MCP.
    settings_dir: "{{ setup_worktree.output.worktree_path }}"
```

#### What it does and does not carry

Measured against the CLI:

| Named via `settings_dir` | Granted? |
|---|---|
| **Filesystem access for the model's built-in tools** (`Read`, `Edit`, `Bash`, …) | **yes, whenever the agent has built-in file tools** (`native_tools: claude_code`, `tools:` omitted) — independent of any settings tier; none under `native_tools: none` or `tools: []`. See below |
| `.claude/skills` | **yes** — listed and invocable |
| `CLAUDE.md` | no |
| `.claude/rules/*.md` | no |
| `.claude/settings.json` `env` | no |
| `.claude/settings.json` `hooks` | no — measured, see below |
| `.claude/agents` | no |

> ⚠️ **The filesystem grant does not depend on `setting_sources`.** This field
> maps to the SDK's `add_dirs`, whose own contract is *"additional directories
> Claude can access beyond the current working directory"* — so naming a
> directory here widens the model's built-in file tools to that tree whether or
> not any settings tier is enabled. Measured against `claude` CLI 2.1.263 at
> `permission_mode: "default"` with `setting_sources` unset: a read outside
> cwd is refused without `settings_dir` and succeeds with it. (Later CLI
> builds no longer accept that mode by name; Conductor never passes it
> explicitly, so the reproduction needs the version above.) Under
> `native_tools: claude_code`, an agent that omits `tools:` runs under
> `bypassPermissions`, where reads already succeed everywhere, so the grant
> only becomes observable once permissions are in play. Under the default
> `native_tools: none` the agent has no built-in file tools for the grant to
> widen at all — see [Native Tools](#native-tools-native_tools).
>
> Skill discovery is the *reason* to set this field; whenever the agent has
> built-in file tools, the filesystem grant is its unavoidable companion. Point
> it at a directory the agent is entitled to read.
>
> `conductor validate` warns when `settings_dir` is set without the `project`
> tier enabled, and so does the run itself. The warning names what the
> directory still does for that agent: under `native_tools: claude_code` it
> remains a grant to the built-in file tools — the one effect the author did
> not ask for — while under `native_tools: none` or an explicit `tools: []` it
> has no effect at all, since there is no built-in file tool to use it.

Note this grant is for the model's **built-in** tools only. It does not widen
what a filesystem MCP server permits — that stays cwd alone, which is the
whole reason this field exists.

**The `hooks` row is a measured negative.** A `PreToolUse` hook that appends
to a file (an observable side effect, not a log line) runs when `working_dir`
is the repository and the `project` tier is enabled, and does **not** run when
the same repository is reached only through `settings_dir` — with or without a
tier enabled. The control firing is what makes the negative meaningful.

Setting aside the filesystem grant, this field is the *skills portion* of a
project tier, not a cwd-independent way to load one. It cuts favourably in one direction —
a target repository's skills arrive without its hooks also running — but it
does not compose with `working_dir` into "everything, anywhere":

> An agent that needs a target repository's **rules or instructions** as well
> as a cwd wide enough for its MCP servers cannot get both from these fields.
> One directory cannot be narrow and wide at once. `settings_dir` recovers the
> skills; anything else is a caller-side trade — keep `working_dir` on the
> repository and arrange for every path the agent reads to sit beneath it.

#### Resolution and restrictions

- Resolved using the source context — Jinja2-rendered, `~`-expanded,
  relative paths resolved against the workflow file's directory, normalized
  with `os.path.normpath`, and existence-checked before any provider call.
- Per-agent only. There is no `runtime.settings_dir`, because the repository
  whose conventions apply is what varies between steps.
- Rejected on `wait`, `set`, `terminate`, `script`, `human_gate`, `questions`
  and `workflow` step types — none has an LLM session to apply a settings tier
  to, and accepting it silently would suggest conventions had been loaded when
  none had.

> ⚠️ A settings tier brings everything that tier defines. Enable
> `setting_sources` and point `settings_dir` only at repositories trusted to
> the same degree as the workflow itself.

### Session Continuity (`session_key`)

By default each agent execution starts a fresh provider session, so an agent
that runs twice re-reads everything it read the first time. The optional
per-agent `session_key` opts into continuity: every execution tagged with the
same key continues **one** underlying session. Only the `claude-agent-sdk`
provider supports it today.

```yaml
agents:
  - name: investigate
    session_key: investigation     # loop-backs continue this session
    prompt: Investigate the failing build...
    routes:
      - to: verify

  - name: verify
    type: script
    command: ./verify.sh
    routes:
      - to: investigate            # second pass keeps the earlier context
        when: "{{ verify.output.exit_code != 0 }}"
      - to: summarize

  - name: summarize
    session_key: investigation     # different agent, same session
    prompt: Summarise what you found.
```

- **A static label, never rendered.** Unlike `working_dir` or `model`,
  `session_key` is not a Jinja2 template. A `{{ ... }}` value is rejected at
  validation, rather than becoming one literal key shared by every execution.
  Whitespace is stripped and the result must be non-empty. The provider maps
  the label to the real session id internally, so no session id passes through
  the workflow context. Two agents share a session by writing the same string.
- **The prompt is still rendered and sent every time.** The session only means
  the model *additionally* has the prior conversation, so it sees
  `[earlier turns] + [freshly rendered prompt]`. Omit `session_key` where an
  agent is meant to re-evaluate from scratch.
- **Scoped to one working directory.** The `claude` CLI stores transcripts per
  directory, so Conductor tracks sessions by `(session_key, working
  directory)`. Two agents sharing a key under different `working_dir` values
  get two independent sessions. Keep `working_dir` stable across executions
  meant to continue each other.
- **Survives `conductor resume`.** The session map is written to the checkpoint
  and restored on resume. The engine merges every active provider's map, and
  `claude-agent-sdk` namespaces its own entries (`claude-agent-sdk:["<key>",
  "<cwd>"]`) and ignores entries that are not its own.
- **Degrades, never fails the run.** `--resume` for a session the CLI cannot
  find makes it abort *before running the agent*. The provider therefore
  resumes only after it confirms the transcript is on disk. If a recorded
  session has since disappeared — the CLI prunes transcripts on its own
  schedule — the provider logs a warning and starts fresh. Having nothing
  recorded for a key is normal and is not logged: that is the first execution
  under it, or one under a different `working_dir`.
- **Rejected step types:** `script`, `human_gate`, `questions`, `workflow`,
  `wait`, `set`, and `terminate` — none have a provider session to continue.
  `session_key` is also rejected against a provider that does not declare the
  `session_continuity` capability, rather than being dropped at runtime.
- **Concurrent executions cannot share a key.** `conductor validate` rejects two
  members of one parallel group with the same key, and a for-each agent with a
  `session_key` and `max_concurrent > 1`. The second execution would resume a
  session the first still has open, leaving two `claude` processes appending to
  one transcript. Give them distinct keys, drop the key, or set
  `max_concurrent: 1`.

See [`examples/claude-agent-sdk-session-key.yaml`](../examples/claude-agent-sdk-session-key.yaml).

### Authentication Mode (`auth_mode`)

The optional `runtime.provider.auth_mode` field (`"auto"` default,
`"subscription"`, `"api_key"`) **selects which credential the `claude` CLI
child process uses**. Only the `claude-agent-sdk` provider reads it. It selects
a credential, not an endpoint.

```yaml
workflow:
  runtime:
    provider:
      name: claude-agent-sdk
      auth_mode: subscription   # auto | subscription | api_key
```

| Mode | `setting_sources` | Child environment | Readiness check |
|---|---|---|---|
| `auto` | Allowed | Inherited unchanged, including any `CLAUDE_CODE_USE_BEDROCK` / `_VERTEX` / `_FOUNDRY` backend selector; the CLI applies its own credential precedence. | Requires the CLI (located without running it) even when `ANTHROPIC_API_KEY` is set. With the key, ready without running `claude auth status`; otherwise runs `claude auth status --json`. |
| `subscription` | Refused | Blanks `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, and `CLAUDE_CODE_OAUTH_TOKEN`. **Refuses** an inherited non-blank cloud-backend selector (see below). | Refuses a cloud selector, then requires the CLI, then runs `claude auth status --json`. |
| `api_key` | Refused | Requires a non-blank `ANTHROPIC_API_KEY`; blanks `ANTHROPIC_AUTH_TOKEN` and `CLAUDE_CODE_OAUTH_TOKEN`. **Refuses** an inherited non-blank cloud-backend selector (see below). | Refuses a cloud selector, then requires the CLI (located without running it) and the key. Never runs `claude auth status`. |

`auto` is the default, so existing workflows behave as before. Its outcome
depends on each machine's environment and Claude Code login; choose an
explicit mode when the credential must not vary.

**One environment for the check and the run.** At the start of each agent
execution Conductor captures the environment, working directory, settings
tiers, and CLI path once. The readiness check and the agent session both use
that capture: the check runs in the same environment and directory, and the
session receives the complete resulting environment through
`ClaudeAgentOptions.env`, plus the same CLI path. The check also loads exactly
the settings tiers the session loads — the check is run as
`claude --setting-sources=<tiers> auth status --json`, with
`--setting-sources=` when there are none, so a credential in an ambient
settings file the session does not load cannot make the check pass. An agent
with `skills: []` loads no tiers, and its check loads none either. Conductor never modifies its
own process environment. One SDK limitation remains: the SDK layers
`ClaudeAgentOptions.env` over its own copy of the process environment, so a
variable that first appears in Conductor's process *after* the capture can
still reach the child. The variables an explicit mode blanks are always sent
explicitly, so this cannot bring them back.

**Explicit modes refuse inherited cloud-backend selectors.** A non-blank
`CLAUDE_CODE_USE_BEDROCK`, `CLAUDE_CODE_USE_VERTEX`, or
`CLAUDE_CODE_USE_FOUNDRY` would route the session to that cloud backend
instead of the credential the mode selects. Conductor does not support that
combination, so `subscription` and `api_key` fail readiness before the check
runs or any session starts. The error names the variable (never its value)
and suggests unsetting it or using `auth_mode: auto`, which keeps the inherited
backend selection. In both explicit modes the child environment also receives
these three variables as empty strings, so one set in Conductor's process
after the capture cannot reach the CLI.

**Explicit modes refuse `setting_sources`.** A Claude Code settings file can
carry an `env` block, which the CLI applies after Conductor has configured the
child environment. It could supply a credential or backend selector that
overrides the explicit mode, and the SDK offers no per-call override that is
known to take precedence over it. `subscription` and `api_key` therefore reject
a non-empty `runtime.provider.setting_sources`, both at `conductor validate`
and when an agent runs — including an agent whose `skills: []` means it would
not load them; the error suggests removing `setting_sources` or using
`auth_mode: auto`, which keeps settings tiers available.

The readiness check confirms that a credential path is usable before each
agent runs. On its own it is not evidence of which account a model call was
billed to. Billing source is derived separately, per execution, from the child
environment, the settings tiers and the probe, and defaults to `unknown` when
it cannot be proven; see [Cost labels and billing source](#cost-labels-and-billing-source).

`conductor doctor --check` reports the check's result as two groups: a
`Conductor:` line with Conductor's own `requested_mode` / `inferred_mode`, and
an `SDK:` line with fields copied from the CLI's status output (`authMethod`,
`apiProvider`, `apiKeySource`, `subscriptionType`), each only when the CLI
reported it. `apiProvider` names the API backend, not how the CLI
authenticated. With `auth_mode: auto` and `ANTHROPIC_API_KEY` set, the `SDK:`
fields are all empty, because that path does not run `claude auth status`;
Doctor's default configuration is `auto`, so this is what Doctor shows
whenever the key is set. Doctor does not read workflows: it always checks the provider's
**default configuration** (`auth_mode: auto`), and says so on a `Scope:` line,
so its output does not describe a workflow that sets another `auth_mode`.

```text
$ conductor doctor providers --check
claude-agent-sdk   installed   ✓ connected
                                Conductor: requested_mode=auto, inferred_mode=subscription
                                SDK: authMethod=claude.ai, subscriptionType=max
                                auto: the effective credential follows the SDK/CLI's inherited-environment precedence — ...
                                Scope: default provider configuration; a workflow's runtime.provider.auth_mode is not inspected
```

A non-`auto` `auth_mode` is preserved in checkpoint serialization so the
explicit choice is restored on `conductor resume`.

See the [Authentication](providers/experimental.md#authentication-claude-agent-sdk)
section of the experimental-providers guide and the
[configuration guide](configuration.md#field-compatibility-by-provider) for
field compatibility across providers.

#### Cost labels and billing source

A cost figure in Conductor is always an **estimate** computed from token counts
and a price table. Each `claude-agent-sdk` execution records where its usage was
billed, and every figure whose billing source requires clarification receives
the matching label. Metered-API executions and providers that do not report a
billing source keep today's unlabelled presentation.

| Billing source | Label |
|---|---|
| none reported, or `metered_api` | *(no label; unchanged)* |
| `subscription` | `API-equivalent estimate` |
| `unknown` (reported, but not proven) | `billing source unknown` |
| several sources in one total | `mixed billing` (the console summary adds the breakdown, for example `mixed billing: 2 subscription, 1 metered API`) |

`API-equivalent estimate` means the tokens were priced at API rates; it is not
an invoice or an additional charge. A total's label follows the specific
classes it combines, never a majority or dominant mode: executions that are
all the same single class (all `subscription`, or all `metered_api`) keep that
class's label; a `subscription` or `metered_api` execution combined with
providers that report nothing reads `mixed billing`; `unknown` combined only
with providers that report nothing reads `billing source unknown`, not
`mixed`; and a total where nothing reported a billing source carries no label
at all. Table cells in the Fleet Manager use the compact forms `est.`,
`src?` and `mixed`; see [Status vocabulary](fleet.md#status-vocabulary) in
the Fleet guide for exactly where each is expanded. The label appears in
the console usage summary, per-execution progress lines, budget messages,
`conductor status`, the web dashboard, the Fleet Runs, Run Detail and History
screens, and as `billing_mode` on agent completion events and `billing` in
`conductor status --json` and MCP run-status payloads.

Subscription detection relies on CLI-reported `apiProvider` /
`subscriptionType` evidence. A prior readiness-plus-inference run observed a
first-party subscription login and subscription billing provenance; that
observation is provisional until it is revalidated, and fake-key behavior,
auto-mode or API-key precedence, fallback, wider compatibility and broader
environment coverage remain unvalidated. Missing or different evidence degrades
safely to `unknown`.

### Native Tools (`native_tools`)

`runtime.provider.native_tools` selects which **built-in** Claude Code tools a
`claude-agent-sdk` agent receives when it omits `tools:`. It is valid only for
`claude-agent-sdk`; every other provider rejects it.

```yaml
runtime:
  provider:
    name: claude-agent-sdk
    native_tools: claude_code   # or: none (the default)
```

| Value | Meaning |
|---|---|
| `none` (default) | No built-in tools: no filesystem read/write, no shell, no web, no editing. Unapproved tool calls are denied rather than prompted for. |
| `claude_code` | The full Claude Code preset, with permissions **approved automatically**. |

The bare `provider: claude-agent-sdk` shorthand, an omitted `native_tools`, and
YAML `native_tools: null` / `~` all mean `none`.

How it combines with an agent's `tools:`:

| Agent `tools:` | `native_tools` | Built-in tools | Permissions |
|---|---|---|---|
| omitted | `none` | none — except `Skill` when the agent has skills | unapproved calls denied |
| omitted | `claude_code` | full `claude_code` preset | all approved automatically |
| `[]` | either | none — except `Skill` when the agent has skills | unapproved calls denied |
| non-empty list | either | refused — workflow tool names are not Claude tool IDs | — |

`native_tools` is **not** a tool allowlist: it only decides what an omitted
`tools:` means. An explicit `tools: []` always wins, so `claude_code` cannot
reopen tools an agent turned off.

> ⚠️ **`claude_code` is a broad grant.** It gives the agent filesystem
> read/write, shell execution, web access and editing with no interactive
> approval. `working_dir` only decides where relative paths resolve — it is
> **not a sandbox**. Enable it only for workflows trusted with the machine
> they run on. The experimental-provider banner prints a one-line warning to
> this effect, once per run (suppressed by `--silent` like the banner itself).

**MCP servers.** `runtime.mcp_servers` work under both values. Under `none`,
each declared server — from `runtime.mcp_servers` or from a plugin — is
pre-approved by exactly one rule, `mcp__<server>__*`, and nothing broader, so an
agent can be MCP-only with no built-in tools at all (see
[`examples/claude-agent-sdk-mcp.yaml`](../examples/claude-agent-sdk-mcp.yaml)).
Two limitations follow:

- Server names must use only letters, digits, `-` and single `_` characters,
  and must not start or end with `_`. The name is embedded in a
  `__`-delimited, comma-joined permission rule, so any other name is refused
  (at `conductor validate` and at run time) rather than rewritten. A `.` is
  rejected for a second reason: the CLI rewrites every character outside
  `[A-Za-z0-9_-]` to `_` when it builds tool names, so a server configured as
  `fs.tools-2` exposes `mcp__fs_tools-2__…` and a `mcp__fs.tools-2__*` rule
  would never match — leaving every one of its calls denied.
- An MCP tool that requires interactive user approval may be denied, since a
  workflow run has nobody to answer a prompt.

Declaring `tools: []` on an agent that would get MCP servers — from
`runtime.mcp_servers` or its plugins — is refused at `conductor validate` and
again at run time, before any server config is written: the servers would still
attach while the agent claims to have no tools. For an MCP-only agent, omit
`tools:`.

**Plugin subagents.** A plugin that ships subagents needs a dispatch tool,
which only `claude_code` provides. Under `none` — or with an explicit
`tools: []` — the subagents would be registered but unreachable, so the
combination is refused at `conductor validate` and again before the run starts.
The remedies are:

- set `native_tools: claude_code`; or
- disable the plugin's subagents with `agents: false` — **and**, if that
  plugin's skills are enabled, `skills: false` as well. Reaching a plugin's
  skills on this provider means registering its root, which exposes its
  subagents again, so `agents: false` on its own is refused while the skills
  are on (see [Plugins](#plugins)); or
- run the agent on `copilot`.

Subagents never enable the preset implicitly.

**Migrating.** Before this setting existed, omitting `tools:` granted the full
preset implicitly. A workflow that relied on that — an agent that reads files,
runs commands or edits code — must now opt in:

```yaml
# Before: filesystem/shell/web tools were granted implicitly.
runtime:
  provider: claude-agent-sdk

# After: the same tools, requested explicitly.
runtime:
  provider:
    name: claude-agent-sdk
    native_tools: claude_code
```

Without the opt-in such a workflow still validates, but its agents run with no
built-in tools and will report that they could not read or change anything.
Checkpoints and configurations written before the field existed also resolve
to `none` on `conductor resume`.

### Sandbox Configuration (ACA)

The optional per-agent `sandbox:` block overrides settings for the
experimental `aca` (Azure Container Apps) sandbox provider — the one
provider that *does* isolate an agent's execution off the host, running it
inside an Azure Container Apps dynamic-sessions custom-container pool
instead. See [`docs/providers/aca.md`](./providers/aca.md) for the full
provider documentation, architecture, and workflow-level
`runtime.provider: {name: aca, ...}` configuration.

```yaml
workflow:
  runtime:
    provider:
      name: aca
      pool_endpoint: "https://my-agent-pool.<region>.azurecontainerapps.io"
      api_version: "2025-07-01"
      inner_provider: copilot
      identifier_scope: agent       # workflow | agent | item | none (default: agent)
      egress: enabled               # enabled | disabled (advisory; pool governs). The
                                     # inner Copilot call always needs outbound network
                                     # access, so this is effectively always `enabled`.
      lifecycle: timed              # timed | on_container_exit (advisory)
      auth: azure_default           # only supported strategy

agents:
  - name: implement
    sandbox:                        # Optional: aca-only per-agent overrides
      identifier_scope: item        # overrides runtime.provider.identifier_scope
      working_dir: /workspace       # container-relative — NOT a host path
```

| Field | Type | Description |
|-------|------|-------------|
| `identifier_scope` | `workflow \| agent \| item \| none` | Overrides the workflow-wide `identifier_scope` for this agent's session identifier. `None` (default) inherits the workflow setting. |
| `working_dir` | `string` | Working directory **inside the sandbox session filesystem**. Unlike the generic `agent.working_dir` resolved from the run's base in its execution filesystem, this is interpreted container-relative — a path inside the remote ACA session, never resolved against the host. Defaults to the runner's own working directory when unset. **The directory must already exist when the session starts** (e.g. baked into the runner image, or a parent directory an earlier turn in the same reused session created) — a path that doesn't exist yet is a runtime error, not a silent fallback. See [`examples/aca-coding-agent.yaml`](../examples/aca-coding-agent.yaml) for the pattern of pointing `working_dir` at an image-provisioned parent directory and having the agent itself create a subdirectory (e.g. `git clone` into it) on first run. |


`sandbox:` is only meaningful when the agent's effective provider is
`aca` — the fields validate structurally regardless of provider (so
`conductor validate` still checks types), but are otherwise ignored by
every other provider.

### Human Gates

Human gates pause workflow execution for user input:

```yaml
agents:
  - name: approval_gate
    type: human_gate
    description: "Approve the proposed changes"

    options:                        # Required: List of choices
      - name: approve
        description: "Approve and proceed"
      - name: revise
        description: "Request revisions"
      - name: reject
        description: "Reject the proposal"

    routes:
      - to: implementer
        when: "{{ approval_gate.choice == 'approve' }}"
      - to: reviser
        when: "{{ approval_gate.choice == 'revise' }}"
      - to: $end
        when: "{{ approval_gate.choice == 'reject' }}"
```

#### Markdown in Gate Prompts

Gate prompts support full **Markdown formatting**. In the terminal, prompts are rendered with Rich Markdown (headings, bold, lists, code blocks). In the web dashboard, prompts render as styled HTML with interactive features:

- **Headings, bold, lists, code blocks** — all standard Markdown syntax is rendered
- **Tables** — GitHub Flavored Markdown (GFM) pipe tables are supported
- **File links** — relative file paths in the prompt (e.g., `./src/plan.md`) are auto-detected and rendered as clickable links that open in VS Code
- **URLs** — bare `http://` and `https://` URLs are auto-linked

```yaml
agents:
  - name: review_gate
    type: human_gate
    description: "Review the generated plan"
    prompt: |
      ## Review Required

      The planner produced the following artifacts:

      | File | Purpose |
      |------|---------|
      | ./output/plan.md | Implementation plan |
      | ./output/timeline.md | Delivery timeline |

      Please review the files above and choose how to proceed.
      See also: https://wiki.example.com/review-guidelines

    options:
      - name: approve
        description: "Looks good — proceed"
      - name: revise
        description: "Needs changes"
```

The auto-linkify processor is Markdown-aware: it skips fenced code blocks, inline code spans, and existing markdown links. File paths are validated against the workflow root directory (path traversal is blocked).

#### Collecting text with `prompt_for`

An option may collect free text after it is selected:

```yaml
    options:
      - label: "Request revisions"
        value: revise
        route: reviser
        prompt_for: feedback     # field name; stored under additional_input
        multiline: true          # optional, default false
```

The collected text is available as
`{{ approval_gate.output.additional_input.feedback }}`.

`multiline` is opt-in so existing gates keep single-line behavior. When
enabled, the terminal reads until a line containing only `.` (or EOF —
Ctrl-D, Ctrl-Z then Enter on Windows) and the dashboard renders a textarea
where Enter inserts a newline and Ctrl/Cmd+Enter submits. Without a TTY the
single-line path is used regardless, since multi-line editing is meaningless
on a pipe.

For asking a *set* of questions rather than collecting one blob of text, see
[Questions](#questions).

#### Gate timeouts

A gate waits indefinitely unless its author opts in, per gate, to a fallback
that applies when nobody answers in time:

```yaml
  - name: review
    type: human_gate
    prompt: "Approve the release?"
    options:
      - label: Approve
        value: approve
        route: ship
      - label: Request changes
        value: changes
        route: $end
        prompt_for: feedback
    timeout:
      after: "{{ workflow.input.gate_timeout }}"   # or a literal: 90, "30m", "2h"
      choose: changes                              # an option value
      additional_input:                            # required when that option has prompt_for
        feedback: "No reviewer responded before the deadline."
```

- `after` accepts the same syntax as a [wait step](#wait-steps) duration:
  seconds (`90`, `1.5`) or a number with `ms`, `s`, `m` or `h`. It may be a
  template. **An empty value or `0` disables the timeout**, so declaring an
  optional workflow input with `default: ""` keeps the gate attended unless the
  caller passes a duration.
- `choose` must name one of the gate's option values. When that option has
  `prompt_for`, `additional_input` must supply exactly that field; templates in
  it are rendered when the gate opens. Option order and labels are never used
  as a fallback.
- `after` and the fallback text are rendered **when the gate opens**. A
  malformed, negative or non-finite rendered value fails the step before
  anyone is asked; it never turns into an unbounded wait.
- The deadline is an absolute wall-clock time fixed when the gate opens. It is
  shown in the terminal, in the dashboard (as a countdown) and by
  `conductor gate respond`, `/api/gate-status` and the MCP
  `conductor_run_status` tool.
- **Only a fully submitted answer counts.** Selecting an option, opening the
  feedback editor, typing, navigating or reconnecting does not extend the
  deadline, and there is no snooze. A response arriving at or after the
  deadline is refused (the dashboard shows why; `gate respond` exits 1).
- When the timeout decides, the run emits `gate_timed_out`, the usual
  `gate_resolved` carries `resolved_by: timeout`, and the step output records
  it:

  ```yaml
  # {{ review.output }} after a timeout
  selected: changes
  additional_input: {feedback: "No reviewer responded before the deadline."}
  resolved_by: timeout        # "human" when someone answered in time
  ```

  `resolved_by` is present only when a timeout was active for that gate.
- `--skip-gates` takes priority: it selects the first option immediately
  (also in `--web-bg`) without rendering or waiting on a timeout.

**Resume.** A checkpoint taken while a timed gate waits (for example the one a
dashboard Stop/Kill writes) records the activation, so `conductor resume`
reopens the gate with its **original** deadline; if it has already passed, the
fallback applies at once. An answer accepted before a stop but not yet
committed is kept and wins on resume. A checkpoint taken before the gate
opened does not contain its deadline, so resuming from it starts a new
activation with a new deadline. A gate inside a sub-workflow is never restored
through its parent's checkpoint: re-running a `type: workflow` step re-runs the
child, whose gate opens a new activation. A checkpoint whose recorded
activation is malformed or no longer matches the workflow is refused.
Recovery preserves a human gate's fallback option and rendered
`additional_input` text; templates are not re-rendered for that activation.
A questions activation preserves its fallback policy, while unresolved
questions use their currently resolved defaults on resume. A fresh activation
renders durations and fallback text again against its current context.

Timeouts apply only to `human_gate` and [`questions`](#questions) steps. The
max-iterations prompt, [dialog mode](#dialog-mode) and the Esc/Ctrl+G interrupt
prompt always wait. `limits.timeout_seconds` keeps its own meaning and is still
enforced as before.

See [`examples/human-gate-timeout.yaml`](../examples/human-gate-timeout.yaml).

### Questions

A `questions` step asks a human a **set** of questions inside one workflow step,
holding the cursor and the answers internally.

That "one step" property is the whole point. The obvious alternative — a
`human_gate` that loops back through a `set` step accumulating a transcript —
cannot support going back, because a workflow step cannot be un-executed and a
concatenated transcript has no addressable per-question answer to overwrite. It
also costs 2 iterations per question against `limits.max_iterations`, where a
`questions` node costs 1 for the whole set.

**Use a gate when the choice changes where the workflow goes; use `questions`
when you just need the answers recorded.** `human_gate` *routes* on the
selection, `questions` *records* it.

```yaml
agents:
  - name: ask_questions
    type: questions

    # Exactly one of `source:` or `questions:`.
    source: architect.output.open_questions   # dotted path, same as for_each
    # questions:
    #   - text: "Server-side or client-side?"
    #     choices: ["Server-side", "Client-side"]
    #   - id: rollout                          # stable answer key
    #     text: "How should this roll out?"
    #     hint: "Think about the migration window."
    #     required: true
    #     default: "Behind a flag"
    #     multiline: true
    #     allow_free_text: true

    prompt: |                                 # Optional intro, shown once
      Unanswered questions become silent assumptions.

    allow_back: true          # revise the previous answer (default: true)
    allow_skip: true          # skip one question (default: true)
    allow_skip_all: true      # skip everything remaining (default: true)
    allow_abort: false        # abandon the node (default: false)
    # abort_route: rescue     # where to go on abort; requires allow_abort: true

    routes:
      - to: finalize
```

#### Question fields

| Field | Default | Meaning |
|-------|---------|---------|
| `id` | `q1`..`qN` | Answer key. Set it explicitly so inserting a question upstream doesn't renumber the keys below it. |
| `text` | required | The question. Jinja2-rendered. |
| `hint` | — | Clarifying text shown beneath the question. |
| `choices` | — | Suggested answers, offered as selectable options. |
| `allow_free_text` | `true` | Offer "write your own" alongside `choices`. |
| `default` | — | Recorded when the question is skipped. Counts as answered. |
| `required` | `false` | Blocks *submission*, never navigation — a user is never trapped on one question. Skip and skip-all are both refused while a required question is unanswered. A question with a `default` is always skippable, since the default answers it. |
| `multiline` | `true` | Whether the free-text path accepts multi-line input. Inert when `allow_free_text: false`. |

#### Resolving questions from an agent

`source:` uses the same dotted-path convention as `for_each`. Entries may be
plain strings **or** objects:

```yaml
open_questions: ["Why?", "When?"]                            # each becomes a question
open_questions: [{question: "Why?", choices: ["A", "B"]}]    # with candidate answers
```

Question text from `source:` is used **verbatim**, not rendered as a template —
`Should this use {{ user.id }}?` is an ordinary question for a developer tool,
and rendering it would abort the step. Inline `questions:` are author-written
and validated at `conductor validate` time, so they keep full Jinja2 support.

Because plain strings work, an agent already emitting `open_questions` as an
`array of string` needs no changes; adding `choices` later is a
backward-compatible upgrade that turns "answer this" into "pick one, or write
your own" — a far lower-effort interaction.

#### Output

Stored under the node name:

| Field | Type | Meaning |
|-------|------|---------|
| `answers` | `dict` | `{question_id: answer}`, skipped questions omitted. |
| `items` | `list` | `{id, question, answer, source, skipped}` in presentation order. `source` is `choice` / `free_text` / `default` / `skipped`. An item created by a [timeout](#questions-timeouts) also has `timed_out: true`. |
| `transcript` | `string` | Pre-formatted `Q1. ...\nA: ...` block for prompts. |
| `answered_count` / `skipped_count` | `int` | Counts. |
| `answered_any` | `bool` | Cheap check for "did the human engage at all". |
| `outcome` | `string` | `completed` / `skipped_remaining` / `aborted`. A mid-node checkpoint additionally carries `in_progress`. |
| `timed_out` / `resolved_by` | `bool` / `string` | Only when a [timeout](#questions-timeouts) was active: whether it finished the step, and `timeout` or `human`. |

`answers` being a keyed dict rather than an appended string is what makes going
back work: revisiting question 3 overwrites `answers.q3`.

```yaml
routes:
  - to: finalize
    when: "{{ ask_questions.output.answered_any }}"
  - to: $end
```

#### Navigation

Questions are presented one at a time. After the last one, a closing review
lists every answer and offers **Finish** or **Back** — without it, answering
the final question would end the node instantly and Back would be unusable
exactly where it is most wanted. The review is skipped when `allow_back: false`.

#### Partial answers survive a checkpoint

Answers are committed to the workflow context after each response, so a
checkpoint taken mid-node already carries them and `conductor resume` continues
at the first unanswered question. Answers whose questions no longer exist (the
workflow was edited between the checkpoint and the resume) are dropped rather
than resurrected.

#### Questions timeouts

A `questions` step can also opt in to a fallback. **One deadline covers the
whole step**, including Back, rejected answers and the closing review; it is
fixed when the step opens.

```yaml
    timeout:
      after: 15m                # same syntax and rules as a gate's `after`
      choose: recommended       # or: skip_all
```

- Answers and explicit skips already given are kept. The fallback applies
  only to questions with no committed answer, and the records it creates are
  marked `timed_out: true`; the output gets `resolved_by: timeout`.
- `recommended` records each unresolved question's explicit `default`. Every
  unresolved question must declare one: a choice's position or a label such
  as "(Recommended)" never counts. `outcome` is `completed`.
- `skip_all` skips unresolved questions with the usual skip rules (a
  question's `default` is recorded; a `required` question without a `default`
  cannot be skipped). `outcome` is `skipped_remaining` when unresolved
  questions remain.
- The fallback is checked **before anyone waits**, after partial progress has
  been restored on resume, and again whenever Back reopens an answered
  question. If it could not settle every unresolved question the step fails
  instead of waiting. `conductor validate` reports the same problem for
  inline questions with a literal `after` (a warning when `after` is
  templated); `source:` questions are checked at run time.
- Expiring at the closing review finishes with `outcome: completed` and
  `resolved_by: timeout`, including for `skip_all`, with all answers unchanged.
- `answered_any`/`answered_count` keep their meaning (defaults count as
  answered), so check `resolved_by` or `items[].timed_out` when a human's
  engagement matters.

Resume, `--skip-gates`, the deadline display and the "only a submitted answer
counts" rule are as for [gate timeouts](#gate-timeouts).

#### `--skip-gates`

`--skip-gates` **never selects a suggested answer.** Those come from the
upstream agent, so recording one would feed invented input back as though a
human had provided it. Questions with a `default` take that default; the rest
are skipped, and `outcome` is `skipped_remaining`.

#### Restrictions

- Cannot be used inside parallel or for-each groups (concurrent prompts would
  compete for one terminal and one dashboard prompt slot, the same reason gates
  are refused). Route to a `questions` step from the group's `routes:` instead.
- Cannot set `options`, `model`, `provider`, `tools`, `output`, `dialog`,
  `validator`, `reasoning`, `skills`, `plugins`, `context_tier`, `fusion_tier`,
  `auto_tier`, `input_mapping`, `sandbox`, `max_depth`, `timeout_seconds`, `session_key`,
  `output_mode`, or `working_dir` — no provider is invoked. Note `timeout_seconds` in particular:
  a human's time is bounded only by an opt-in [`timeout:`](#questions-timeouts) fallback.
- `abort_route` requires `allow_abort: true`.

See [`examples/questions.yaml`](../examples/questions.yaml).

### Script Steps

Script steps run shell commands as workflow steps, capturing stdout, stderr, and exit code. Use them to integrate shell scripts, run tests, or invoke external tools without an AI agent.

```yaml
agents:
  - name: run_tests
    type: script
    description: "Run the test suite"           # Optional
    command: pytest                             # Required: command to execute (Jinja2 template)
    args:                                       # Optional: list of arguments (each Jinja2 template)
      - "{{ workflow.input.test_path }}"
      - "--verbose"
    env:                                        # Optional: environment variables for subprocess
      CI: "true"
      PYTHONPATH: "/app/src"
    working_dir: "/app"                         # Optional: working directory (Jinja2 template)
    timeout: 120                                # Optional: per-step timeout in seconds
    stdin: "{{ planner.output | tojson }}"      # Optional: payload piped to the child's stdin (Jinja2 template)
    routes:
      - to: analyzer
        when: "exit_code == 0"
      - to: error_handler
```

**Output structure** — script step output is always available in context as:

| Field | Type | Description |
|-------|------|-------------|
| `stdout` | string | Captured standard output |
| `stderr` | string | Captured standard error |
| `exit_code` | integer | Process exit code (0 = success) |

**JSON stdout auto-parsing** — if `stdout` is valid JSON _and_ the parsed value is an object, its fields are merged into the agent's output dict alongside `stdout`/`stderr`/`exit_code`. This lets you route on parsed fields directly instead of opaque exit codes:

```yaml
# Script writes to stdout: {"route": "planning", "issue_count": 3}
agents:
  - name: detector
    type: script
    command: pwsh
    args: ["-File", "{{ workflow.dir }}/scripts/detect.ps1"]
    routes:
      - to: planner
        when: "route == 'planning'"          # parsed field
      - to: scaler
        when: "issue_count > 100"            # parsed field
      - to: $end
```

JSON arrays and scalars are ignored (only objects merge). Non-JSON stdout is unchanged. Parsed fields shadow `stdout`/`stderr`/`exit_code` if a script outputs those as JSON keys.

**Declared output schema (strict mode)** — script steps can also declare an `output:` schema using the same syntax as LLM agents. When declared, conductor enforces a strict contract: stdout must be a single JSON object, the JSON gets merged onto the `{stdout, stderr, exit_code}` baseline, and the **merged dict** is validated against the schema. If any check fails the workflow aborts with a `ValidationError`:

```yaml
agents:
  - name: detector
    type: script
    command: pwsh
    args: ["-File", "{{ workflow.dir }}/scripts/detect.ps1"]
    output:
      route:
        type: string
        description: Which phase to enter next
      issue_count:
        type: number
    routes:
      - to: planner
        when: "route == 'planning'"
      - to: scaler
        when: "issue_count > 100"
      - to: $end
```

Strict-mode semantics:

- **stdout must be a single JSON object.** Non-JSON, empty stdout, JSON arrays, JSON scalars, and JSON followed by additional text (e.g. log lines) all fail validation with the underlying JSON parser error surfaced for diagnostics. Reserve stdout for the JSON payload and write logs to `stderr`.
- **Missing or wrong-typed fields fail validation.** Extra fields beyond the schema are kept in the output dict (the validator only enforces declared fields — the same loose-extras policy that LLM-agent structured outputs use).
- **Validation runs on the merged dict, not the raw JSON.** The `stdout`/`stderr`/`exit_code` built-ins are always present in the dict, with parsed JSON keys overlaid on top. Declaring `exit_code: { type: number }` asserts the built-in matches; if the script emits a shadowing JSON key (e.g. `{"exit_code": "ok"}`), the schema validates the shadowed value.
- **Failure semantics.** On schema-validation failure, the engine emits `script_failed` (not `script_completed`) and aborts the workflow. The failure event carries the captured stdout, stderr, and exit_code so dashboards and logs can show what the script actually wrote.
- **`output: {}` opts into strict mode with zero required fields** — useful when you want the JSON-object enforcement without listing fields yet.

Note: this is **structural** parity with LLM agents — the script must emit clean JSON to stdout. The JSON-recovery heuristics LLM agents use (extracting JSON from code fences, wrapping non-object payloads) intentionally do not apply to scripts, which are deterministic.

Omit `output:` to keep the lenient auto-merge behavior described above.

Access in downstream agents:

```yaml
prompt: |
  The test run produced:
  {{ run_tests.output.stdout }}
  Exit code: {{ run_tests.output.exit_code }}
```

**Routing on exit code** — a completed script step does not imply a zero exit
code. A non-zero exit remains a routable result, but its stdout may be empty or
may not contain the JSON fields a later route expects. Guard field access:

```yaml
routes:
  - to: failure_handler
    when: "{{ output.exit_code != 0 }}"
  - to: success_handler
    when: "{{ output.ok }}"           # reached only after a zero exit
  - to: fallback_handler
```

For fields that are optional even on success, use `output.ok is defined` or
`output.ok | default(false)`. With strict template evaluation, a missing field
raises a route error rather than falling through to the next route. Parsed JSON
keys can shadow `exit_code`, `stdout`, and `stderr` in route output; completion
diagnostics still report the actual process exit and captured stderr. A Python
interpreter returning non-zero because its script file does not exist is a
completed process; a command executable that cannot be spawned instead raises
`ExecutionError` before routing.

**Restrictions** — script steps cannot have `prompt`, `model`, `provider`, `tools`, `system_prompt`, `options`, or `validator`. Script steps also cannot be used inside `parallel` groups or `for_each` groups.

**Environment variable note** — values in `env` are passed as-is to the subprocess (they are not rendered as Jinja2 templates). Use `${VAR}` syntax in the workflow YAML loader if you need environment variable substitution in env values.

**Passing payloads via stdin** — set `stdin:` to pipe a rendered payload to the script's standard input instead of (or in addition to) command-line `args`. This is the cross-platform way to hand large or structured data to a script: command-line arguments are subject to OS length limits (notably Windows, where the total command line is capped at ~32 KB), but stdin is not. Reach for `stdin:` whenever a script consumes an upstream agent's structured output.

```yaml
agents:
  - name: analyze
    type: script
    command: python3
    args: ["scripts/analyze.py"]
    stdin: "{{ evaluator.output.evaluations | tojson }}"   # JSON payload via the tojson filter
    routes:
      - to: $end
```

- **`stdin:` is a Jinja2 string template**, rendered against the workflow context and written to the child as UTF-8.
  - For JSON, use the built-in `tojson` filter: `stdin: "{{ data | tojson }}"`. Plain `{{ data }}` renders a Python `repr` (single-quoted), which is **not** valid JSON.
  - For arbitrary text — a diff, CSV, or a prompt — use it directly: `stdin: "{{ patch }}"`.
  - The script reads it like any stdin source: `data = json.load(sys.stdin)` (Python), or pipe into `jq` / `cat` (shell).
- **Omitting `stdin`** keeps the legacy behavior — the child inherits the parent's stdin.
- **An explicit empty string** (`stdin: ""`) still pipes, sending the child immediate EOF (distinct from omitting it).
- **`stdin` and `args` are orthogonal.** When both are set, `args` are passed on the command line *and* `stdin` is piped — there is no precedence conflict. Keep flags in `args` and put the bulky/structured payload in `stdin`.

This replaces the older pattern of writing large structured arguments to a temp file and passing `--something-file <path>`; the engine pipes the payload directly, so there is no temp file to manage or clean up.

### Wait Steps

Wait steps pause workflow execution for a parsed duration via in-process `asyncio.sleep`. Use them for rate-limit cooldowns, polling intervals, and external-system catch-up — cross-platform, no shell `sleep` dependency.

```yaml
agents:
  - name: cooldown
    type: wait
    description: "Cool down between API bursts"     # Optional
    duration: 60s                                   # Required: see "Duration format" below
    reason: "Avoiding rate limit"                   # Optional: shown in dashboard
    routes:
      - to: next_step
```

**Duration format** — `duration` accepts:

- A plain `int` or `float` (seconds): `duration: 60`, `duration: 1.5`.
- A string with a unit suffix: `ms` (milliseconds), `s` (seconds), `m` (minutes), `h` (hours). Examples: `"500ms"`, `"60s"`, `"2.5m"`, `"1h"`.
- A Jinja2 template that renders to one of the above. Templated durations defer literal validation to runtime:

  ```yaml
  duration: "{{ workflow.input.poll_interval_seconds }}s"
  ```

The resolved duration must be **greater than 0 and no more than 24 hours** (`86400s`). Longer pauses should reconsider `workflow.limits.timeout_seconds` first.

**Output structure** — wait step output is strict — only `waited_seconds` is exposed:

| Field | Type | Description |
|-------|------|-------------|
| `waited_seconds` | `number` | Wall-clock seconds actually slept (may be less than requested on interrupt) |

Access in templates: `{{ cooldown.output.waited_seconds }}`.

**Polling pattern** — wait composes with routing loop-backs to build polling workflows without writing any Python:

```yaml
agents:
  - name: check_status
    type: script
    command: ./poll-status.sh
    routes:
      - to: process_result
        when: "status == 'ready'"
      - to: wait_then_retry

  - name: wait_then_retry
    type: wait
    duration: "{{ workflow.input.poll_interval_seconds }}s"
    routes:
      - to: check_status                           # loop back

  - name: process_result
    # ...
```

**Cancellation** — `Esc` / `Ctrl+G` cancels an in-progress wait immediately (the engine races the sleep against the interrupt event). The workflow-level `limits.timeout_seconds` also cancels in-flight waits via the standard timeout path.

**Iteration counting** — wait steps count toward `workflow.limits.max_iterations` (each pause is one step). They are not subject to `max_agent_iterations`, which counts per-LLM-agent tool iterations.

**Restrictions** — wait steps cannot have `prompt`, `model`, `provider`, `tools`, `system_prompt`, `options`, `command`, `args`, `env`, `working_dir`, `timeout`, `workflow`, `input_mapping`, `max_depth`, `max_session_seconds`, `max_agent_iterations`, `session_key`, `retry`, `dialog`, `reasoning`, `validator`, `timeout_seconds`, or `output`. Wait steps also cannot be used inside `parallel` groups or `for_each` groups.

See [`examples/wait-step.yaml`](../examples/wait-step.yaml) for a complete polling workflow.
### Set Steps

Set steps evaluate one or more Jinja2 expressions and bind the typed results into the workflow context. No LLM call, no subprocess, no I/O — they're pure context transformations. Use them to combine inputs, derive flags from prior outputs, compute defaults, or normalise a value once for many downstream prompts to share.

```yaml
agents:
  # Single binding — output is the typed scalar / list / dict.
  - name: compute_slug
    type: set
    value: "{{ workflow.input.org }}/{{ workflow.input.repo }}"
    # accessible as: compute_slug.output  (a string)
    routes:
      - to: derive_flags

  # Multi-binding — output is a dict, accessible as step.output.<key>.
  - name: derive_flags
    type: set
    values:
      is_breaking: "{{ research.output.severity in ['high', 'critical'] }}"
      target_branch: "{{ workflow.input.branch or 'main' }}"
      effective_model: "{{ workflow.input.model or 'claude-sonnet-4-5' }}"
    routes:
      - to: breaking_path
        when: "{{ output.is_breaking }}"
      - to: safe_path
```

Exactly one of `value:` or `values:` must be present.

**Type detection** — by default, the rendered string is parsed with safe YAML (equivalent to `yaml.safe_load`); booleans, numbers, lists, and dicts are returned as native types. Parse failures and pure-comment renders fall back to the raw string. Empty / whitespace-only renders become `""`, not `None`. `yaml.safe_load` produces `datetime`/`date`/`time` objects from strings like `"2024-01-02"`; these are converted to their ISO 8601 string form so checkpoint round-trips and dashboard payloads stay JSON-safe. Any other non-JSON-safe Python value raises `ExecutionError`.

**Explicit `output_type:`** (single `value:` only) forces a specific coercion:

| Value | Behaviour |
|-------|-----------|
| `auto` (default) | YAML safe-load with the rules above |
| `string` | Keep the raw rendered string verbatim |
| `number` | Try `int` then `float`; raise on failure |
| `integer` | `int`; raise on failure |
| `boolean` | Case-insensitive `true`/`false`/`1`/`0`/`yes`/`no`/`y`/`n`/`on`/`off` |
| `list` | Parse via YAML; assert the result is a list |
| `dict` | Parse via YAML; assert the result is a dict |

Per-key typing on multi `values:` is not supported.

**Multi-binding ordering** — every binding in a single `values:` step renders against the *original* pre-step context. Later bindings cannot reference earlier ones in the same step. If you need ordered dependencies, chain multiple set steps:

```yaml
- name: step_a
  type: set
  value: "{{ workflow.input.x | upper }}"
- name: step_b
  type: set
  value: "{{ step_a.output }}-suffix"
```

**Routing on set output** — routes attached to a set step evaluate against the bound value directly. Dict outputs expose `{{ output.<key> }}` (Jinja2) and bare `<key>` (simpleeval); scalar / list outputs expose only `{{ output }}`:

```yaml
# Multi-values step — route on a derived dict field.
- name: derive_flags
  type: set
  values:
    is_breaking: "{{ severity == 'high' }}"
  routes:
    - to: breaking_path
      when: "{{ output.is_breaking }}"
    - to: safe_path

# Single-value step — route on the scalar itself.
- name: flag
  type: set
  value: "{{ workflow.input.severity == 'high' }}"
  routes:
    - to: hi
      when: "{{ output }}"
    - to: lo
```

**Optional output schema** — set steps support the same `output:` schema as LLM and script agents, but only when the rendered value is a dict (which is always the case for multi `values:`, and may be the case for single `value:`). If a single-`value:` step declares `output:` but produces a scalar / list, the engine raises a friendly `ValidationError` pointing to `values:` as the intended shape.

**Composition** — set steps are allowed inside `parallel` groups (each member publishes its bound value to context) and as the inline agent of a `for_each` group (one bound value per item). Inside a parallel group, set templates cannot reference sibling group members (the validator catches this at config time, since the engine renders against a pre-group snapshot).

**Restrictions** — set agents cannot have `prompt`, `model`, `provider`, `tools`, `system_prompt`, `command`, `args`, `env`, `working_dir`, `timeout`, `workflow`, `options`, `input_mapping`, `max_depth`, `retry`, `dialog`, `reasoning`, `validator`, `timeout_seconds`, `max_session_seconds`, `max_agent_iterations`, or `session_key`. They count toward `limits.max_iterations` like any other step.

**Events** — set steps emit `set_started` / `set_completed` / `set_failed` (mirroring the script-step lifecycle) in all three positions: linear main loop, parallel group member, and for-each iteration. The `set_completed` payload carries `output_type`, `output_keys` (sorted, empty for scalars), and `value_repr` (a JSON-safe preview, truncated at 512 chars).

### Decision Steps

Decision steps ask a Copilot **decision model** typed questions about one shared context and store calibrated answers you can route on. They are sessionless: no agent session, system prompt, tools, skills, workflow instructions or conversation history are involved, and nothing is parsed out of generated text. The model sees only the rendered context and questions.

```yaml
agents:
  - name: triage
    type: decision
    context: |
      Title: {{ workflow.input.title }}
      Body: {{ workflow.input.body }}
    questions:
      urgent:
        kind: boolean
        instructions: Does this ticket describe a production outage?
        when_true: Users cannot complete a core task right now.
        when_false: Cosmetic issues, questions and feature requests.
      area:
        kind: choice
        instructions: Which team owns this ticket?
        options:
          billing: Payments, invoices and refunds.
          auth: Sign-in, sessions and accounts.
          other: Anything else.
      severity:
        kind: score
        instructions: How severe is the user impact?
        levels:
          - {label: Low, description: Minor inconvenience.}
          - {label: Medium, description: A feature is degraded.}
          - {label: High, description: A core flow is broken.}
    routes:
      - to: page_oncall
        when: "{{ output.ok and output.urgent.probability >= 0.8 }}"
      - to: classify_with_agent        # fallback for any ok: false outcome
        when: "{{ not output.ok }}"
      - to: queue
```

Decision steps require the root workflow's provider to be Copilot (see [Configuration: decision steps](configuration.md#decision-steps)).

**Fields**

| Field | Required | Description |
|-------|----------|-------------|
| `context` | Yes | Shared context every question sees. A string is a Jinja2 template sent as text; a literal object or array of objects is sent as JSON (see below). |
| `questions` | Yes | Ordered mapping of question name to question. Names are identifiers of at most 64 characters. |
| `model` | No | Decision model id (may be a template). Omitted means the runtime's **default decision model** — never `runtime.default_model`, which names a chat model. |
| `timeout_ms` | No | Runtime-side `decisions.ask` deadline, an integer from `250` to `30000` (default `5000`). Excludes preparation, provider acquisition, runtime startup and model discovery; the local RPC wait adds 2 seconds of transport grace. |
| `input`, `routes`, `description` | No | As for other steps. |

Agent-only fields (`prompt`, `provider`, `tools`, `output`, `skills`, `execution`, ...) are rejected. Decision steps are engine-local and have no `execution:` profile.

**Question kinds**

| `kind` | Extra fields | Answer fields |
|--------|--------------|---------------|
| `boolean` | Optional `when_true` / `when_false` descriptions | `probability` — probability that the answer is yes |
| `choice` | `options`: ordered mapping of option value to description (values are 1-64 letters, digits or `._:/@-`) | `value` (most probable option; on a tie, the first listed), `probabilities` (option value → probability, in request order); `confidence` and `tied` only when reported |
| `score` | `levels`: ordered list of `{label, description}`, lowest first | `level` (most probable level; on a tie, the lower), `score` (expected zero-based level position), `probabilities` (label → probability) |

Every answer carries `kind`. `instructions`, `when_true`, `when_false` and every description are Jinja2 templates; option values and level labels are never rendered. Each choice and score needs at least two options or levels; per-model maxima come from the runtime's decision-model catalog and are checked before the request is sent. When reported, a choice `confidence` measures how peaked the distribution is, `(p_max - 1/n) / (1 - 1/n)` — it is **not** the probability that the answer is correct. Conductor does not derive `confidence` or `tied` from probabilities. Guard both optional fields with `is defined` and provide a fallback route:

```yaml
routes:
  - to: billing_queue
    when: >-
      {{ output.ok
         and output.area.confidence is defined
         and output.area.tied is defined
         and not output.area.tied
         and output.area.confidence >= 0.8
         and output.area.value == 'billing' }}
  - to: classify_with_agent
```

Some backends add a diagnostic `vendor_confidence`.

**Output**

```yaml
ok: true                 # false on any failure or refusal
error_kind: null         # stable failure category when ok is false
error: "..."             # present only when ok is false; a safe diagnostic message
model: dm-1              # the model that answered (authoritative), else the requested model
usage:                   # null when the backend reports none
  input_tokens: 412      # includes cached and cache-write tokens
  output_tokens: 3       # includes reasoning tokens
  cached_input_tokens: 256
  cache_write_tokens: null
  reasoning_tokens: null
urgent: {kind: boolean, probability: 0.93}
area: {kind: choice, value: billing, probabilities: {billing: 0.81, auth: 0.12, other: 0.07}, confidence: 0.72, tied: false}
severity: {kind: score, level: High, score: 1.74, probabilities: {Low: 0.05, Medium: 0.16, High: 0.79}}
```

`ok`, `error_kind`, `error`, `model`, `usage`, `outputs` and `errors` are reserved and cannot name a question. Answers are stored exactly as returned: Conductor validates their names, kinds and probability shapes but never repairs or renormalizes them, and never invents an answer or probability.

**Refusals and failures route; they do not fail the workflow.** If the model refuses **any** question, the whole step is `ok: false` with `error_kind: refused`; every returned answer (including the `{kind: refused}` markers) and the reported usage are kept. Operational failures are also ordinary outputs with `ok: false`:

| `error_kind` | Meaning |
|--------------|---------|
| `refused` | At least one question was refused. |
| `notEnabled` | The runtime reports the decisions API disabled. Enable the runtime's `DECISIONS_API` experimental feature flag; Conductor never changes runtime flags. |
| `unsupported` | The connected runtime does not implement the decisions API (update the Copilot CLI). |
| `noModel` | No usable decision model (unknown id, not entitled, or none advertised for the account). |
| `invalidRequest` / `tooLarge` | The request breaks a model limit (question, option or level counts, JSON depth, request size). `error` lists the violations. |
| `timeout` | The runtime-side decision deadline or the local RPC wait (`timeout_ms` plus 2 seconds) expired. |
| `rateLimited` / `overloaded` / `unauthenticated` / `unavailable` | Backend or connection problems, including a runtime that failed to start. |
| `upstreamProtocol` | The backend returned answers that break the answer rules. |

Route on `output.ok` (or `error_kind`) to a fallback, for example an ordinary agent that can use any provider. Authoring errors — a template that fails to render, a context that renders to an invalid shape, or a non-Copilot/BYOK root — fail the step. Workflow limits and cancellation still stop the run as usual, rather than routing to a decision fallback; in particular, `limits.timeout_seconds` never becomes a routable `timeout`.

**Context serialization**

- A string `context` is rendered and sent as **text**, verbatim. If the whole rendered text is a JSON object or a non-empty JSON array of objects, it is sent as **JSON** instead; use the `tojson` filter to build one from structured values: `context: "{{ ticket | tojson }}"`. Any other text — including other JSON values such as `[1, 2]` — stays text.
- A literal object, or array of objects, is sent as JSON. Its string leaves are rendered; a leaf that is a template rendering to a JSON object or array (`"{{ labels | tojson }}"`) becomes that container, and every other leaf keeps its rendered text (`"007"` stays a string).
- The decisions API accepts only an object or an array of objects as JSON context; a literal context of any other shape is rejected when the workflow loads.

**Batching** — use a [`for_each`](#dynamic-parallel-for-each-groups) group with a decision step as its inline agent. Each item sends one request with that item's context and every question; `max_concurrent`, ordering, `key_by` and the `outputs`/`errors` group shape work as for other inline steps. An item whose result is `ok: false` is an ordinary item output, not a group error, so `failure_mode` only reacts to authoring errors.

```yaml
for_each:
  - name: classify_all
    type: for_each
    source: fetch.output.tickets
    as: ticket
    max_concurrent: 5
    key_by: id
    agent:
      name: classify
      type: decision
      context: "{{ ticket | tojson }}"
      questions:
        spam: {kind: boolean, instructions: Is this ticket spam?}
    routes:
      - to: $end
```

**Composition** — decision steps can be parallel-group members (their templates cannot reference sibling members) and for-each inline agents. In `explicit` context mode, `workflow.input` is always available; prior step outputs must be declared in `input:`.

**Events and usage** — decision steps reuse the agent lifecycle events (`agent_started` / `agent_completed`, `parallel_agent_started` / `parallel_agent_completed`, `for_each_item_completed`) with `agent_type: decision`, plus `ok` and `error_kind`. An `ok: false` result completes the step normally. Reported usage is recorded once per request (including refused responses). Decision models publish no prices, so their cost is unpriced unless a [`cost.pricing`](#model-pricing--cost-reporting) entry names the decision model id; a step whose backend reports no usage records none and shows no cost.

### MCP Steps

MCP steps call a tool on a configured MCP server directly without invoking an LLM. There is no model call, no prompt tokens are spent, and execution is deterministic. Use them to fetch files, query databases, invoke APIs, or perform external tool operations where the exact tool and arguments are known in advance.

```yaml
agents:
  - name: read_spec
    type: mcp
    server: filesystem                      # Server name in runtime.mcp_servers (required, literal)
    tool: read_file                         # Tool name on the MCP server (required, literal)
    arguments:                              # Tool arguments (optional, Jinja2-rendered)
      path: "docs/spec.md"
    timeout: 30                             # Per-call timeout in seconds (optional)
    routes:
      - to: handle_error
        when: "{{ output.is_error }}"
      - to: analyze_spec
```

**Fields:**

| Field | Type | Description |
|-------|------|-------------|
| `server` | `string` | **Required.** MCP server name declared in `workflow.runtime.mcp_servers`. Literal string only; templates are rejected. |
| `tool` | `string` | **Required.** Tool name as exposed by the server. Literal string only; templates are rejected. |
| `arguments` | `mapping` | Optional tool arguments dict. Recursively Jinja2-rendered against workflow context. |
| `timeout` | `integer` | Optional per-call timeout in seconds. Raises `ExecutionError` if exceeded. |
| `execution` | `mapping` | Optional execution profile override. The workflow or environment default applies when omitted. |
| `output` | `mapping` | Optional output schema for validating the merged result envelope. |
| `routes` | `list` | Optional route list evaluated against the merged result envelope. |
| `input` | `list` | Optional input reference declarations used in explicit context mode. |

**Argument rendering and type coercion:**

Dicts and lists inside `arguments` are walked recursively. String leaves are Jinja2-rendered against the workflow context, and each *fully rendered string* is then parsed as YAML (the `set` step's `auto` rule) — whatever the rendered text parses as becomes the argument value:

- Whole-string scalars: `"105"` -> `int`, `"true"` -> `bool`, `"null"` -> `None`.
- Collections: `"[1, 2]"` -> `list`, `"key: value"` -> `dict`.
- Embedded templates are parsed the same way — `"1{{ x }}"` with `x=2` renders `"12"` and becomes the integer `12`, and `"label: {{ x }}"` becomes a mapping. Only renders whose text parses as a plain string (e.g. `"pre-{{ x }}"` -> `"pre-2"`, multi-word prose) stay strings.
- Empty or whitespace-only renders become `""`; a render that parses as `null` through anything but an explicit null marker (`null`, `~`) keeps its raw string form.
- Native YAML scalars (integers, floats, booleans, `None`) pass through without change.

If an argument's exact type matters, keep the rendered text unambiguous (e.g. quote it in a way that cannot parse as another type, or build the value in a `set` step where you can assert `output_type`).

**Result envelope and merge rule:**

An MCP tool execution produces a result envelope with three base keys:

```json
{
  "content": [
    {"type": "text", "text": "..."}
  ],
  "structured": {"record_id": 42, "status": "ok"},
  "is_error": false
}
```

Content blocks keep their workflow field names, including `mimeType` and
`meta`. The MCP Python SDK v2 ignores unknown protocol fields. Servers should
put custom block metadata in `_meta` (available as `content[i].meta`) or
return application data in `structuredContent`.

When the tool returns structured content (a dictionary under `structured`), its top-level keys are merged directly into the agent's output dictionary alongside the envelope. Downstream templates and route conditions can access these fields directly:

```jinja2
{{ read_spec.output.content }}         # Content blocks list
{{ read_spec.output.structured }}      # Raw structured dict (or null)
{{ read_spec.output.is_error }}        # Boolean error flag
{{ read_spec.output.record_id }}       # Merged structured field
```

Many widely used MCP servers return data **only** as a JSON string in
`content[0].text` and never populate `structuredContent` (`structured` stays
`null`). Use the `fromjson` filter — the inverse of `json` — to parse that
text into native data for downstream arguments and route conditions:

```jinja2
{{ (get_mr.output.content[0].text | fromjson).labels | tojson }}    # Parse, then re-serialize for an arguments value
```

When the parsed value feeds an `arguments` mapping, keep it JSON: a bare
`{{ ... }}` interpolation stringifies the collection with Python `repr`
(single quotes, `None` instead of `null`, escaped newlines) before the YAML
coercion pass, corrupting values, while `tojson` emits valid JSON that the
coercion pass parses back into the same native value. In route conditions,
test the collection itself rather than interpolating it — an empty list
renders as the truthy string `"[]"`:

```jinja2
{{ (get_mr.output.content[0].text | fromjson).labels | length > 0 }}    # Route condition: fire only when labels exist
```

`fromjson` raises a `TemplateError` explaining whether the value was not a
string or did not hold valid JSON.

The envelope reserves `content`, `structured`, and `is_error`. The output contract also reserves `outputs` and `errors` because unbound contexts use these keys to identify groups. Engine-bound contexts use configured group names. If the structured dictionary contains colliding keys, the envelope wins, the colliding keys are omitted from the merge with a debug-level log message, and they stay reachable under `output.structured.<key>`.

**`is_error` semantics and routing:**

When an MCP tool reports a logical tool failure (`isError: true` in the MCP protocol), the step sets `output.is_error = True` and completes normally. The workflow engine does not treat this as a workflow crash, allowing you to handle tool failures via routing:

```yaml
routes:
  - to: handle_tool_error
    when: "{{ output.is_error }}"
  - to: process_success
```

In contrast, transport failures, unknown server names, unlisted tools, server launch failures, call timeouts, and output schema validation mismatches raise exceptions and fail the step.

**Server transport:**

MCP steps currently support `stdio` servers only. Configuring an `http` or `sse` server for an MCP step is rejected during validation and runtime with an explicit error: `type: mcp supports stdio servers only (http/sse support is not implemented yet)`.

**Docker placement and workspace:**

Select a Docker profile with the same precedence as other executable steps:
the step's `execution.profile`, then `workflow.defaults.execution.profile`,
then the environment document's `default`. The server command and arguments
run in the profile's `docker.image`, using its container options. The image
must contain the declared server command. Direct MCP steps don't require
`docker.runner_image`; that setting is for Docker agent steps.

For example, add an explicit profile to the `read_spec` step above:

```yaml
agents:
  - name: read_spec
    type: mcp
    server: filesystem
    tool: read_file
    execution:
      profile: containerized
```

Declare `filesystem` under `runtime.mcp_servers` and define `containerized`
as a Docker profile in the selected environment document.

The server shares the run's Docker workspace volume with other Docker steps.
Its rendered `runtime.working_dir` uses the Docker script mapping: an omitted
value uses the root bundle directory, a relative path maps beneath that
directory, and a POSIX absolute path stays absolute inside the container.
Relative paths can't escape a non-OCI bundle root; standalone OCI paths must
stay within the verified tree. This mapping can refer to a
directory made by an earlier Docker step; Conductor doesn't check it on the
host or fall back to a host-local server. Local and Docker workspace files
aren't synchronized. See [Docker profile configuration](configuration.md#docker-profile-configuration-docker)
and [workspace lifecycle](#workspace-lifecycle).

**Concurrency and slot serialization:**

Within a `WorkflowEngine` instance, calls to the same server name are
serialized, including calls with different profiles or working directories.
Calls to different servers can run in parallel. Each child workflow engine has
its own server locks and connection pool, independent of its parent and other
children. An engine reuses a connection when its pool key matches. For
ordinary local execution the key includes the server and resolved working
directory; a retained local workspace also contributes its identity. For
Docker, the key includes the server, profile and resolved execution options,
workspace lease and incarnation, and mapped container working directory.
For-each item identity and resolved server environment values aren't separate
key components. A different rendered working directory still changes the key.

Each `WorkflowEngine` instance has a soft pool threshold of 16 entries. At the
threshold, it closes the oldest idle entry for the current server first, or an
idle entry for another server if available. If all entries are busy, the pool
can grow beyond 16 rather than blocking or failing the call. A Docker tool
transport failure invalidates that connection without retrying the call.
A later explicit call can create a new connection.

**Timeouts:**

The step-level `timeout` field sets a per-call timeout in seconds for the MCP tool invocation. It starts after the slot wait and connection, and is independent of the overall `workflow.limits.timeout_seconds`, which bounds the entire workflow execution. A timeout alone doesn't invalidate a pooled Docker connection.

**Composition:**

- **Parallel groups:** MCP steps can run inside `parallel` groups. Within one engine, invocations targeting distinct server names can run concurrently; invocations targeting the same server name serialize on that engine's server slot lock.
- **For-each groups:** MCP steps can serve as the inline agent of a `for_each` group.
- **Working directory:** The server process uses the current workflow's
  rendered `runtime.working_dir`, or the run's base if unset. Step-level
  `working_dir` is not allowed on MCP steps.

**Validation rules:**

- **Static validation (`conductor validate`):** Validates workflows offline without connecting to servers. Checks that the referenced server is declared in `runtime.mcp_servers`, has `type: stdio`, allows the tool in its `tools:` filter (a `"*"` member means unrestricted), that every Jinja template in `arguments` parses, and that no template references a sibling member of the same parallel group.
- **Runtime validation (`conductor run`):** Repeats the *target* checks at execution time — the server is declared, the transport is stdio, the tool is allowlisted, and (only possible live) the tool actually exists on the connected server. Runtime does **not** repeat the offline-only diagnostics: template syntax checking and same-parallel-group reference analysis run exclusively under `conductor validate`, so skipping validation forfeits those two guarantees.

**Limits and truncation policy:**

`runtime.tool_output` bounds the total text length across all text blocks in `content`. When text output exceeds `max_chars`, blocks are truncated in order. Truncated blocks receive `"truncated": true` and a `"spill_path"` pointing to the full spilled output file when spilling is enabled. The `structured` dictionary represents structured application data and is never truncated.

**Events, errors, and secrets policy:**

MCP steps emit three lifecycle events:
- `mcp_started`: contains `agent_name`, `iteration`, `server`, `tool`, and `argument_keys` (sorted list of key names only).
- `mcp_completed`: contains `agent_name`, `elapsed`, `server`, `tool`, `is_error`, `result_bytes`, `truncated`, and optional `spill_path` (only ever a Conductor-generated spill file path — server-supplied `truncated`/`spill_path` block fields are stripped at ingestion and never forwarded; on a resumed run the synthetic replay does not republish markers stored in a checkpoint at all, since a checkpoint written before the stripping existed can carry server-supplied ones).
- `mcp_failed`: contains `agent_name`, `elapsed`, `server`, `tool`, `error_type`, and a `message` that is either authored and value-free (unknown server, non-stdio transport, disallowed/missing tool, a timeout with its duration) or a generic redacted pointer (see below).

**Argument values and result payloads are never included in MCP step event payloads** — this guarantee covers exactly the tool arguments and the tool result bodies, nothing else. Two things stay visible *by design*, so plan around them:

- `for_each` item identifiers: the `key_by` value of each item is copied onto that item's `mcp_*` events as `item_key`. Do not use a sensitive value as `key_by` (e.g. a token that is also a tool argument) — it will appear in event streams and the dashboard.
- Anything you *explicitly* surface: writing an MCP result into the workflow's final `output:` publishes it in `workflow_completed`, and referencing it in a later step's `prompt`/`arguments` sends it onward. The redaction governs automatic event metadata, not data you route yourself.

When a call fails with anything but an authored value-free error, Conductor
tries to write a private per-run `*.mcp-diagnostics.log` next to the
`*.events.jsonl` log. The `mcp_failed` event and raised error point to it if
the write succeeds; otherwise a warning reports the failure. For local
direct MCP, the diagnostic can contain the raw exception and traceback,
including secrets. It isn't deleted automatically and needs the same
temporary-file care as `runtime.tool_output` spill files.

For Docker direct MCP, server stderr is suppressed, SDK transport
diagnostics are sanitized, and the private failure diagnostic records
metadata rather than the exception text or traceback. The raised error and
failure events remain value-free. This doesn't mean arbitrary successful
tool results are redacted: treat results, workflow outputs, and spill files
according to their contents.

**Cancellation and interrupt semantics:**

MCP steps do not support automatic retries (`retry:` is forbidden). A dashboard **Stop** (or Esc in the terminal) during a main-loop MCP step cancels the in-flight call — across the slot wait, the lazy connect, and the call itself — and enters the usual pause flow (`agent_paused`, then Resume/Kill). A cancelled call is never replayed transparently: its external side effects are unknown, so the step is re-entered from the top only on an *explicit* resume decision — a dashboard **Resume**/guidance, or the terminal interrupt menu. If the pause resolves without anyone making that decision (every browser client disconnects mid-pause, or the dashboard has no connected clients at all), the run stops as a resumable failure flagged `stopped_by_user` with a checkpoint, and `conductor resume` becomes the explicit re-execution boundary — unlike LLM agents, which auto-resume on disconnect because re-running one only costs tokens. **Kill** unwinds the workflow. Within parallel and for-each groups, MCP members behave like LLM members: a Stop reaches them through the group's cancellation/drain, not through a mid-call interrupt signal. When a run is cancelled or the workflow-level `limits.timeout_seconds` fires, the engine stops waiting for the call. Any external side effects already performed by the MCP server process are not rolled back, providing at-least-once execution semantics on workflow resume.

**Restrictions:**

MCP steps cannot have `prompt`, `system_prompt`, `provider`, `model`, `tools`, `reasoning`, `context_tier`, `fusion_tier`, `auto_tier`, `skills`, `plugins`, `validator`, `dialog`, `sandbox`, `session_key`, `max_agent_iterations`, `max_session_seconds`, `output_mode`, `retry`, `timeout_seconds` (use `timeout`), `command`, `args`, `env`, `working_dir`, `settings_dir`, `options`, `workflow`, `input_mapping`, `max_depth`, `value`, `values`, or `output_type`.

### Sub-Workflow Steps

Sub-workflow steps reference external workflow YAML files, enabling composable and reusable workflow building blocks. The sub-workflow runs as a black box — its internal agents are not visible to the parent.

```yaml
agents:
  - name: deep_research
    type: workflow
    workflow: ./research-pipeline.yaml   # Required: path to sub-workflow YAML
    input:                               # Optional: explicit input declarations
      - workflow.input.topic
    input_mapping:                       # Optional: per-call inputs to the sub-workflow
      topic: "{{ workflow.input.topic }}"
      depth: "{{ research_planner.output.depth }}"
    max_depth: 3                         # Optional: per-agent recursion cap
                                         #   (additionally bounded by global
                                         #   MAX_SUBWORKFLOW_DEPTH = 10)
    output:                              # Optional: output schema for validation
      findings:
        type: string
    routes:
      - to: synthesizer
```

**Key semantics:**

- The `workflow` field can be:
  - A local file path: `./research-pipeline.yaml` (resolved relative to the parent)
  - A configured registry reference: `qa-bot@team#v1.2.3` (see [Workflow Registry](design/registry.md))
  - An ad-hoc GitHub reference: `analysis@myorg/team-a#main` (owner/repo fetched directly from GitHub)
- Sub-workflow inherits the parent's provider configuration
- Sub-workflow output is stored in context and accessible via `{{ agent_name.output.field }}`
- Recursive composition is supported (sub-workflows can reference other sub-workflows) with a global depth limit of `MAX_SUBWORKFLOW_DEPTH = 10`
- Self-referential sub-workflows (a workflow referencing itself) are allowed; depth is bounded by the global cap and the optional per-agent `max_depth` field
- `input_mapping` keys are sub-workflow input names; each value is a Jinja2 expression evaluated against the parent's context. When `input_mapping` is omitted, the parent's `workflow.input.*` is forwarded to the sub-workflow as before

**Access sub-workflow output in downstream agents:**

```yaml
prompt: |
  The research findings were:
  {{ deep_research.output.findings }}
```

**Workflow reference types** — the `workflow` field supports three forms:

```yaml
agents:
  # Local file path (relative to parent workflow)
  - name: local_pipeline
    type: workflow
    workflow: ./shared/research-pipeline.yaml

  # Configured registry reference
  - name: registry_pipeline
    type: workflow
    workflow: qa-bot@team#v1.2.3

  # Ad-hoc GitHub reference (no registry setup required)
  - name: adhoc_pipeline
    type: workflow
    workflow: analysis@myorg/team-a#main
    input_mapping:
      data: "{{ workflow.input.raw_data }}"
```

The ad-hoc form (`workflow@owner/repo[#ref]`) allows cross-team workflow
composition without pre-configuring registries. See
[Ad-hoc References](design/registry.md#ad-hoc-references) in the registry design
doc for details on caching, authentication, and ref resolution.

**Sub-workflows in `for_each` groups** — `type: workflow` agents can be used inside `for_each` groups to fan out one sub-workflow run per item in the source array. Each iteration receives its own `input_mapping` evaluated against the loop variable, and emits its own `subworkflow_started` / `subworkflow_completed` events:

```yaml
parallel:
  - name: plan_issues
    for_each:
      source: epic_planner.output.issues
      as: issue
    max_concurrent: 1
    agent:
      type: workflow
      workflow: ./plan-and-review.yaml
      input_mapping:
        work_item_id: "{{ issue.id }}"
        title: "{{ issue.title }}"
```

**Restrictions** — workflow steps cannot have `prompt`, `model`, `provider`, `tools`, `system_prompt`, `command`, `options`, or `validator`. A sub-workflow cannot route to `$continue`; only the root workflow can [continue as new](#continue-as-new).

### Terminate Steps

Terminate steps end the workflow with an explicit `status` (`success` or `failed`) and a structured `reason`. Reaching a terminate step ends execution immediately — no routes are evaluated after — and produces a CLI exit code, dashboard state, and event payload that downstream tooling can distinguish from a generic crash.

```yaml
agents:
  - name: precheck
    type: script
    command: bash
    args: ["-c", "echo '{\"action\":\"abort\",\"reason\":\"unsafe input\"}'"]
    output:
      action:  { type: string }
      reason:  { type: string }
    routes:
      - when: "action == 'abort'"
        to: abort_unsafe
      - when: "action == 'noop'"
        to: noop_exit
      - to: main_pipeline

  # Soft success — workflow ends cleanly, exit 0, dashboard ✅.
  - name: noop_exit
    type: terminate
    status: success
    reason: "Document already up to date; no edits needed."

  # Hard failure with reason — workflow ends, exit 1, dashboard ❌.
  - name: abort_unsafe
    type: terminate
    status: failed
    reason: "{{ precheck.output.reason }}"
    output_template:                  # optional; replaces workflow.output
      aborted: "true"                 # rendered then JSON-coerced to True
      stage: precheck
      reason: "{{ precheck.output.reason }}"
```

**Behaviour**

| `status` | CLI exit code | Dashboard | Event | Resumable? |
|----------|---------------|-----------|-------|------------|
| `success` | `0` | ✅ | `workflow_completed { termination_reason, terminated_by, is_explicit: true, status: "success" }` | n/a (clean exit) |
| `failed`  | `1` | ❌ | `workflow_failed { error_type: "WorkflowTerminated", termination_reason, terminated_by, is_explicit: true, status: "failed", output }` | **No** — explicit terminations skip the on-failure checkpoint |

**Final output** — when `output_template:` is set, it *replaces* the workflow-level `output:` mapping for this termination path. Each rendered value is passed through the same JSON-coercion helper used elsewhere in the engine, so `"true"` becomes `True`, `"42"` becomes `42`, and JSON literals are parsed. When `output_template:` is omitted, the workflow-level `output:` is rendered as on any other terminal path.

**Restrictions** — terminate steps cannot have `routes`, `tools`, `output`, `prompt`, `model`, `provider`, `system_prompt`, `command`, `args`, `env`, `working_dir`, `timeout`, `timeout_seconds`, `max_session_seconds`, `max_agent_iterations`, `session_key`, `max_depth`, `retry`, `dialog`, `reasoning`, `validator`, `workflow`, `input_mapping`, or `options`. They cannot appear as members of a parallel group or as a `for_each` inline agent — route to them from those groups' `routes:` instead.

**Sub-workflow boundary** — a `status: failed` terminate inside a sub-workflow is downgraded to a `SubworkflowTerminatedError` (subclass of `ExecutionError`) at the parent boundary so the parent treats it as a normal sub-workflow failure (its own `workflow_failed` does NOT inherit `is_explicit: true`). The child's rendered output, reason, and terminate step name are preserved on the wrapper as `terminated_output`, `terminated_reason`, and `terminated_by` for debugging surfaces. A `status: success` terminate inside a sub-workflow returns its rendered output cleanly and the parent continues with its next routes.

See [`examples/terminate.yaml`](../examples/terminate.yaml) for a complete worked example with all three paths.

### Dialog Mode

Dialog mode allows agents to conditionally pause after execution and enter a free-form conversation with the user. An LLM evaluator examines the agent's output against user-defined criteria and decides whether to initiate a dialog.

```yaml
agents:
  - name: researcher
    prompt: "Research the given topic thoroughly"
    dialog:
      trigger_prompt: |
        Enter dialog if the agent expresses uncertainty about
        the user's intent, encounters ambiguous requirements,
        or needs clarification before proceeding.
      conversation_prompt: |
        Ask one question at a time and offer a recommended answer with each.
        Let the user decide when the conversation is over.
    routes:
      - to: writer
```

When triggered, the user is presented with a choice:
1. **Discuss** — engage in a multi-turn conversation with the agent
2. **Do your best and continue** — skip the dialog and let the agent proceed

After the conversation, the agent re-executes with the dialog transcript as additional context, producing a refined output.

**Configuration:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `dialog.trigger_prompt` | string | Yes | Criteria for the LLM evaluator to decide when dialog is needed. Read by the evaluator only; the agent holding the conversation never sees it |
| `dialog.conversation_prompt` | string | No | Instructions for the agent while it holds the conversation. Appended to the built-in dialog system prompt and stated to take precedence over its rules where they conflict |

**Behavior notes:**
- Dialog is supported on regular `agent` type only (not `human_gate`, `questions`, `script`, `workflow`, or `wait`)
- The agent may end its message with a `[READY_TO_CONTINUE]` marker when it believes it has enough information. The marker is withheld when the message reads as asking or announcing a question — a `?` outside a URL, or a phrase such as "next question", "question 2 of 3", "let me ask", "one more question" — so "ready for the next question when you are" keeps the dialog open. This is a heuristic biased towards keeping the dialog open; a closing message it holds open is ended with a dismiss keyword. When honoured, the prompt names the agent and says what each reply does: `yes` (or `y`) ends the dialog and lets the agent continue, a dismiss keyword ends it as a dismissal, an empty reply asks again, and anything else is sent to the agent as the next turn. That prompt reads a single line, so `done` there needs only Enter, not `/send`
- A reply that is exactly one of the dismiss keywords — `done`, `continue`, `go ahead`, `proceed`, `that's all`, `thats all`, `resume`, `exit`, `/done`, `/continue` — ends the dialog; the opening banner lists them. Anything longer is sent to the agent, so `continue with the repo question` is a turn
- `dialog_completed` carries `agent_question_outstanding: true` when the dialog closed while the agent's last message still asked or announced a question; in terminal mode the terminal prints a line saying so; the dashboard does not yet surface the flag
- In an interactive terminal, a reply may span multiple lines — paste or type freely and submit the turn with `/send` on its own line. A dismiss keyword ends the dialog the same way, so `done` needs `/send` after it there; off a tty every line is already a turn, so it does not. Ctrl-D at the start of a line (Ctrl-Z then Enter on Windows) also submits whatever lines have been entered so far, or dismisses the dialog when none have — so abandoning a part-written reply that way sends the lines already entered; press it on an empty prompt to leave without sending. An empty or whitespace-only submission is skipped rather than sent. Off a tty (a pipe or CI) replies are read one line at a time and `/send` does not apply, though a blank line is skipped rather than sent as an empty turn. The web dashboard is unaffected — its chat box takes a separate path that has always delivered each message whole, multi-line included
- In web dashboard mode, the dialog temporarily replaces the graph area with a chat interface
- When `--skip-gates` is set (e.g., CI/automation), dialogs are automatically skipped
- The evaluator prompt should describe *when* to trigger dialog, not *what* to ask — the evaluator generates the opening question from the agent's output context
- After dialog, the agent sees the full conversation transcript and produces updated output

### Validator

A `validator:` block runs a **second LLM call** after a provider-backed agent completes, grading its output against a user-defined rubric. If validation fails, the agent is re-run **once** with the validator's feedback appended. This is distinct from `retry:` (transient failures, same prompt) and the `output:` schema (shape/type, not content quality) — it catches output that is structurally valid but semantically wrong, incomplete, or off-rubric.

```yaml
agents:
  - name: code_reviewer
    model: claude-sonnet-4-5
    prompt: "Review the diff for bugs.\n{{ workflow.input.diff }}"
    output:
      summary: { type: string }
      issues:  { type: array }
    validator:
      model: claude-sonnet-4-5   # optional; defaults to the agent's model
      criteria: |
        Verify the review identifies all null-safety issues, every suggestion
        is actionable, and no function names are fabricated.
      max_retries: 1
```

**Mechanics:**
1. The primary agent runs and produces output.
2. The validator runs a second LLM call that receives the agent's rendered prompt, its output, and the `criteria`, and must answer `{ "passed": bool, "issues": [str, ...] }`.
3. If `passed` is true, the output flows downstream unchanged.
4. If `passed` is false and `max_retries > 0`, the agent re-runs once with a `## Validation feedback` section (the issues) appended to its prompt. The second output is taken as final — there is no second validation loop. On the `claude`, `openai`, and `hermes` providers this correction continues the completed agent conversation, preserving prior model and tool messages while sending only the validation feedback as the next user turn. Other providers keep their existing re-run behavior.

   The continuation trade-off: the re-run carries the entire first conversation, including every tool exchange, so an agent that already burned most of its context window on the first attempt can overflow on the retry where a rebuilt prompt would have fit. When the re-run itself fails, the original output is kept and the failure is reported on the `agent_validation_failed` event (with the error) and in the console log.

**Configuration:**

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `validator.criteria` | string | Yes | The rubric the output is graded against. Describe what a *good* output looks like (the checks to perform). |
| `validator.model` | string | No | Model for the validator call. Defaults to the primary agent's model. |
| `validator.max_retries` | int | No | Re-runs on failure. Default `1`, **hard-capped at 1**. `0` = validate-and-report without re-running. |

**Behavior notes:**
- Supported on provider-backed `agent` steps only (not `human_gate`, `questions`, `script`, `workflow`, `wait`, `set`, or `terminate`). Works in the main loop, parallel groups, and for-each loops.
- The validator uses the primary agent's provider; only `model` is overridable.
- **Fail-open:** if the validator call errors or returns unparseable output, it is treated as a pass (with a logged warning) so a flaky grader never blocks the workflow.
- The validator sees only the agent's prompt + output + criteria, not other agents' outputs — keeping validation focused and cheap.
- Validator (and any discarded first attempt) token cost is reported as a separate `<agent> (validator)` row in the usage summary.
- Emits `agent_validator_start`, `agent_validator_complete`, and `agent_validation_failed` events, surfaced in the web dashboard and `--verbose` console output.

## Parallel Groups

Parallel groups execute multiple agents concurrently for improved performance.

### Static Parallel Groups

Execute a fixed list of agents in parallel:

```yaml
parallel:
  - name: string                    # Required: Group identifier
    description: string             # Optional: Purpose description

    agents:                         # Required: Agents to run in parallel
      - agent_name_1
      - agent_name_2
      - agent_name_3

    failure_mode: fail_fast         # Required: Error handling strategy
                                    # Options: fail_fast | continue_on_error | all_or_nothing

    routes:                         # Optional: Routes after parallel execution
      - to: next_agent
        when: "{{ condition }}"
```

### Dynamic Parallel (For-Each) Groups

Execute an agent template for each item in an array determined at runtime:

```yaml
for_each:
  - name: string                    # Required: Group identifier
    type: for_each                  # Required: Marks this as for-each group
    description: string             # Optional: Purpose description

    source: string                  # Required: Reference to array in context
                                    # Example: "finder.output.items"

    as: string                      # Required: Loop variable name
                                    # Available in templates as {{ <var> }}
                                    # Reserved names: workflow, context, output, _index, _key

    agent:                          # Required: Inline agent definition
      model: string                 # Optional: Model override
      prompt: |                     # Required: Template with {{ <var> }}
        Process {{ item }}
        Index: {{ _index }}         # Zero-based item index
        {% if _key is defined %}
        Key: {{ _key }}             # Extracted key (if key_by specified)
        {% endif %}
      output:                       # Optional: Output schema
        result: { type: string }

    max_concurrent: 10              # Optional: Concurrent execution limit
                                    # Default: 10

    failure_mode: fail_fast         # Optional: Error handling strategy
                                    # Default: fail_fast

    key_by: string                  # Optional: Path for dict-based outputs
                                    # Example: "item.id" → outputs["123"]

    routes:                         # Optional: Routes after execution
      - to: next_agent
```

**Loop Variables:**

For-each agents have access to special loop variables in addition to the custom loop variable defined by `as`:

- `{{ <var_name> }}` - Current item from array (e.g., `{{ kpi }}`, `{{ item }}`)
- `{{ _index }}` - Zero-based index of current item (0, 1, 2, ...)
- `{{ _key }}` - Extracted key value (only if `key_by` is specified)

**Reserved Variable Names:**

The following names cannot be used for the `as` parameter:
- `workflow` - Reserved for workflow inputs
- `context` - Reserved for execution metadata
- `output` - Reserved for agent outputs
- `_index` - Reserved for item index
- `_key` - Reserved for extracted key

### Failure Modes

- **`fail_fast`** (recommended): Stop immediately on first agent failure
- **`continue_on_error`**: Run all agents; proceed if at least one succeeds
- **[`collect_errors`](dynamic-parallel.md#collect_errors)** (`for_each` only): Proceed even if every item has a recoverable failure. Template, configuration and unclassified provider errors remain fatal. `key_by` must produce unique keys.
- **`all_or_nothing`**: Run all agents; fail if any agent fails

### Accessing Parallel Outputs

Downstream agents can access parallel group outputs using Jinja2 templates:

#### Static Parallel Groups

```yaml
agents:
  - name: summarizer
    prompt: |
      Summarize the research findings:

      Web research: {{ parallel_researchers.outputs.web_researcher.summary }}
      Academic research: {{ parallel_researchers.outputs.academic_researcher.summary }}
      News research: {{ parallel_researchers.outputs.news_researcher.summary }}
```

Structure:
- `{{ group_name.outputs.agent_name.field }}` - Access successful agent output
- `{{ group_name.errors.agent_name.message }}` - Access error details (if `continue_on_error` mode)

#### For-Each Groups

```yaml
agents:
  - name: aggregator
    prompt: |
      Process these results:

      # Index-based access (when key_by not specified)
      First result: {{ processors.outputs[0].result }}
      Second result: {{ processors.outputs[1].result }}

      # Key-based access (when key_by is specified)
      KPI-123 result: {{ analyzers.outputs["KPI-123"].analysis }}

      # Iterate over all outputs
      {% for result in processors.outputs %}
      - {{ result | json }}
      {% endfor %}

      # Access loop metadata
      Total processed: {{ processors.outputs | length }}

      # Check for errors
      {% if processors.errors %}
      Failed items: {{ processors.errors | length }}
      {% endif %}
```

Structure:
- **Without `key_by`**: `{{ group_name.outputs[index].field }}` - Array access
- **With `key_by`**: `{{ group_name.outputs["key"].field }}` - Dict access
- `{{ group_name.errors }}` - Dict of failed items available downstream with `continue_on_error` or `collect_errors`

## Routes

Routes define workflow control flow. Routes are evaluated in order, and the first matching route is taken.

### Basic Route

```yaml
routes:
  - to: next_agent                  # Agent name or $end
```

### Conditional Route

```yaml
routes:
  - to: approver
    when: "{{ quality_score >= 8 }}"
  - to: reviser
    when: "{{ quality_score < 8 }}"
  - to: $end                        # Default fallback
```

### Route Expressions

Routes support Jinja2 templates and simpleeval expressions:

```yaml
# Jinja2 syntax (recommended)
when: "{{ agent.output.status == 'success' }}"
when: "{{ agent.output.score > 5 and agent.output.valid }}"

# simpleeval syntax (legacy)
when: "status == 'success'"
when: "score > 5 and valid"
```

A Jinja2 condition is tested as rendered text. It does not match when the text is
`false` or `no` (in any case), `0`, `0.0`, `-0.0`, empty, or `None` (a null value). An empty
list or object renders as `[]` or `{}`, which matches, so test its `length` instead.

### Special Destinations

Routes are evaluated only after an agent succeeds. To handle an agent's failure, see
[Failure Routing (`on_failure`)](#failure-routing-on_failure).

- `$end` - Terminate workflow successfully
- `$continue` - Start a new generation of the same run at `workflow.entry_point`
  (see [Continue-as-New](#continue-as-new))
- Agent names must match an existing agent or parallel group name
- `$end` and `$continue` are reserved and cannot be used as step or group names

## Continue-as-New

A workflow that loops back forever (a poller, a queue drainer, a babysitter)
eventually hits `limits.max_iterations`, and its context, conversations and
history grow with every pass. Route to `$continue` instead to start a new
**generation** of the same run: the run id, event log and dashboard stay the
same, while outputs, iteration counters and conversations start fresh. Values
the next generation needs are carried explicitly with `with:` and arrive as
workflow inputs.

```yaml
workflow:
  name: poller
  entry_point: fetch
  input:
    cursor:
      type: string
      default: "0000"
  limits:
    max_iterations: 3        # per generation
    max_generations: 10      # optional lifetime ceiling (counts the first)

agents:
  - name: fetch
    type: set
    values:
      batch: "{{ workflow.generation }}"
    routes:
      - to: pause

  - name: pause
    type: wait
    duration: 30s
    routes:
      - to: $continue
        when: "{{ workflow.generation < 5 }}"
        with:
          cursor: "{{ '%04d' | format(workflow.input.cursor | int + 1) }}"
      - to: $end
```

See `examples/continue-as-new.yaml` for a runnable version.

### Route Rules

- The new generation always starts at `workflow.entry_point`.
- `with:` is allowed only on `$continue` routes, and a `$continue` route cannot
  declare `output:`. Carried input names must be identifiers.
- `$continue` is allowed on the routes of ordinary routable steps (`agent`,
  `script`, `set`, `wait`, `mcp`, `questions`, `workflow`) and on parallel and
  for-each **group** routes.
- It is rejected in parallel-member routes, for-each inline agent routes, human
  gate `routes` and option `route`, and a questions step's `abort_route`. Route
  to a step (or from the group) whose routes continue instead.

### Carried Inputs (`with:`)

- `with:` maps input names to templates, or to native YAML structures whose
  string leaves are templates. Values are rendered against the completed
  generation when the route is selected; routes are first-match, so an
  unselected route's carries are never rendered.
- The next generation's inputs are a fresh copy of the run's **original**
  inputs (defaults applied) overlaid with the selected route's carries. A value
  carried into one generation does not persist into the next unless it is
  carried again.
- When `workflow.input` is declared, every carried name must be a declared input
  and the rendered value must match its type. A carry into a `type: string`
  input keeps its rendered text verbatim (`"007"` stays `"007"`); other types
  are YAML-parsed with the [set step](#set-steps) `auto` rule and then
  type-checked. Without an `input:` block every carry uses the `auto` rule.
- `{{ workflow.generation }}` (starting at 1) is available in every context
  mode.

### What Resets and What Persists

| Resets each generation | Persists across generations |
|---|---|
| Step outputs and context history | Run id, JSONL event log (`run_continued` markers separate generations) |
| Iteration counter and history; human max-iteration extensions (the configured `max_iterations` returns) | Dashboard, port and token |
| Provider conversations and sessions; MCP step servers are closed | Instructions preamble |
| Applied [mid-run guidance](cli-reference.md#conductor-guide) | Guidance submitted but not yet applied (applied at the next generation's first step boundary) |
| | Cumulative cost, token usage and budget-warning state |
| | The `timeout_seconds` deadline (within one process) |

Durable operator instructions belong in `workflow.instructions` or in carried
inputs, not in mid-run guidance.

### Limits Across Generations

- `max_iterations` (1-500) applies **per generation**. Continuing is a route,
  not an iteration.
- `max_generations` (optional, `>= 1`, counts the first generation) bounds the
  run. Attempting to continue beyond it is an intentional terminal failure:
  `workflow_failed` carries `generation` and `max_generations`, no new failure
  checkpoint is written, and the run's continuation and periodic checkpoints
  are deleted. Older failure checkpoints remain selectable.
- `budget_usd` is cumulative across generations; resume restores spending only
  from the selected checkpoint, not later spending. The default
  `budget_mode: audit` only warns; use `budget_mode: enforce` for a hard stop.
- `timeout_seconds` is cumulative across generations within one process; a
  resumed run still gets a fresh timeout window.

### Scope

Continue-as-new is supported only for the **root** workflow on ordinary local
execution. Both `conductor validate` and `conductor run` reject:

- `workflow.workspace` (retained workspaces)
- steps placed on Docker or ACA execution profiles, and the remote `aca` provider
- any sub-workflow that routes to `$continue`

At run time Conductor also refuses, before any step runs, providers that cannot
reset their sessions for a new generation, including Copilot attached to an
external runtime (`runtime_url` / `COPILOT_PROVIDER_RUNTIME_URL`). Finite local
sub-workflows are allowed: each must finish before the root continues, and the
children of a continuing root inherit the local-only restriction (checked before
the child dispatches).

### Checkpoints and Recovery

Before each new generation's entry point runs, a file-backed workflow writes a
mandatory **continuation checkpoint** (independent of `runtime.checkpoint`): a
clean boundary with no step in flight that points at the entry point. If it
cannot be saved the run stops before the entry point. Only the latest
continuation checkpoint per run is kept; on success, an explicit failed
terminate, or the generation ceiling, the run's continuation and periodic
checkpoints are deleted. This cleanup preserves older failure checkpoints;
successful resume also deletes the selected checkpoint, regardless of trigger.

`conductor resume` restores the checkpoint's generation (it does not increment
it), current inputs (including carries), separately preserved original
default-applied inputs, and the snapshot's cumulative usage and budget state,
and keeps the same run id. Spending after the selected snapshot is not recovered.
Resuming a continuation checkpoint starts that generation at its entry point.
Delivery is at-least-once: recovery uses the latest successfully written
checkpoint unless another is selected, so external side effects after it may
repeat. Resource resets already performed during a failed boundary are not
rolled back.

### Events and Output

- Each new generation emits `run_continued` (`generation`,
  `previous_generation`, `from_agent`, `entry_point`, `carried_inputs`,
  `max_generations`, `lifetime_iterations`, `elapsed`, `checkpoint_path`,
  `lifetime_usage`). `lifetime_usage` holds lifetime totals through the end of
  the previous generation; consumers replace, not add, their totals from it.
- Every event of a workflow that routes to `$continue` carries
  `data.generation`; workflows without `$continue` routes are unchanged.
  Treat a missing `generation` as 1.
- The console prints a `↻ Generation N` notice, and the usage summary notes that
  totals cover every generation while per-agent rows cover the current one.
- Telemetry: see [OpenTelemetry tracing](telemetry.md#continue-as-new-runs).

## Inputs and Outputs

### Workflow Inputs

Define expected inputs in the `input` section:

```yaml
input:
  question:
    type: string
    required: true
    description: "The question to answer"

  context:
    type: string
    required: false
    default: "No additional context provided"
```

Access in agents: `{{ workflow.input.question }}`

**Optional inputs without an explicit `default`** resolve to type-appropriate zero values rather than `None`, so templates render cleanly:

| Input `type` | Zero value |
|---|---|
| `string` | `""` |
| `number` | `0` |
| `boolean` | `false` |
| `array` | `[]` |
| `object` | `{}` |

This means `{{ workflow.input.optional_msg | default("fallback") }}` correctly renders `"fallback"` when `optional_msg` is omitted, instead of the literal string `"None"`.

### Workflow Metadata Variables

In addition to `workflow.input.*`, every agent has access to:

| Variable | Description |
|---|---|
| `workflow.name` | Workflow name from the YAML |
| `workflow.description` | Workflow description from the YAML |
| `workflow.dir` | Absolute path to the directory containing the workflow YAML |
| `workflow.file` | Absolute path to the workflow YAML file |
| `workflow.generation` | Current [continue-as-new](#continue-as-new) generation, starting at 1 |

These are available in **all** context modes (they're metadata, not inputs). `workflow.dir` is particularly useful for registry-hosted workflows that need to reference co-located scripts or assets without depending on the caller's working directory:

```yaml
agents:
  - name: detector
    type: script
    command: pwsh
    args:
      - "-File"
      - "{{ workflow.dir }}/scripts/detect-state.ps1"
```

### Workflow Outputs

Define the final workflow output:

```yaml
output:
  answer: "{{ answerer.output.answer }}"
  confidence: "{{ answerer.output.confidence }}"
  sources: "{{ researcher.output.sources }}"
```

### Agent Outputs

Define expected output schema for validation:

```yaml
agents:
  - name: analyzer
    output:
      score:
        type: number
        description: "Quality score 1-10"
      summary:
        type: string
        description: "Brief summary"
      recommendations:
        type: array
        description: "List of recommendations"
```

## Limits and Safety

Configure safety limits to prevent runaway workflows:

```yaml
workflow:
  limits:
    max_iterations: 50              # Maximum agent executions (1-500, default: 10)
    timeout_seconds: 1800           # Maximum wall-clock time in seconds (optional)
    budget_usd: 5.00                # Cumulative cost cap in USD (optional)
    budget_mode: audit              # audit | enforce (default: audit)
    max_generations: 100            # Lifetime generation ceiling for $continue (optional)
```

### Iteration Counting

- Each agent execution counts as 1 iteration
- Parallel agents count individually (3 parallel agents = 3 iterations)
- Loop-back patterns increment the counter on each iteration
- Script steps and wait steps each count as 1 iteration
- In a [continue-as-new](#continue-as-new) run the counter resets for each
  generation; routing to `$continue` is not itself an iteration. Use
  `max_generations` to bound the number of generations.

### Timeout Behavior

- Workflow terminates when `timeout_seconds` is exceeded
- Includes all agent execution time and overhead
- `None` (default) means no timeout
- The deadline spans every generation of a continue-as-new run within one
  process; a resumed run gets a fresh timeout window

### Cost Budget

- `budget_usd` caps cumulative LLM cost across the run. When unset (default), no
  budget tracking occurs. `budget_usd` limits the estimated cost computed from
  token counts at API rates. For subscription and mixed runs that estimate is a
  deterministic proxy for token consumption; it is not a limit on, or a
  measurement of, subscription quota, plan usage, or money.
- `budget_mode: audit` (default) emits a `budget_exceeded` event and logs a
  warning on first overshoot, but the workflow continues — use this to discover
  cost profiles before enforcing.
- `budget_mode: enforce` emits a `budget_exceeded` event, saves a checkpoint,
  and stops the workflow with `BudgetExceededError`. Resuming with
  `conductor resume <workflow.yaml>` starts a fresh budget window (cumulative
  spend resets to $0); raising `budget_usd` first is optional. Checkpoints of
  a workflow that routes to `$continue` are the exception: they carry the
  run's cumulative usage as of the selected snapshot; later spending is not
  recovered. Resuming an enforced budget-stop checkpoint needs a higher `budget_usd`.
- Sub-workflow (`type: workflow`) spend is merged into the parent's budget, so
  a parent-level budget accounts for cost incurred by delegated workflows.
- Recommended graduation path:
  1. Run without `budget_usd` to observe costs in the summary
  2. Add `budget_usd` in `audit` mode to track overshoots non-disruptively
  3. Switch to `enforce` once the cost profile is understood

See [configuration.md](configuration.md#limits) for the budget
configuration reference and notes on how budget tracking integrates with the
provider usage callbacks.

### Model Pricing & Cost Reporting

The end-of-run summary reports per-agent and total cost. Pricing for a model is
resolved in this order (first hit wins):

1. **Workflow `cost.pricing` override** — per-model rates you supply in the
   workflow file (highest precedence; treated as intent).
2. **Provider hook** — a provider that knows its own rates supplies them at
   runtime. The **Copilot** provider derives live pricing from the SDK's
   per-model billing metadata, so newly released models are priced without a
   table update. Providers whose SDK exposes no pricing (e.g. the Anthropic API)
   skip this step.
3. **Published price table**. With the `pricing` extra installed
   (`pip install 'conductor-cli[pricing]'`), rates come from the
   [llm-prices](https://github.com/Mattbusel/llm-prices) package, which is
   refreshed from the providers' pricing pages. A model is priced at the host
   that served it (OpenAI, Anthropic, or the host a custom `base_url` points
   at, such as OpenRouter or Groq). A gateway or unknown endpoint skips this
   step. Ids the host does not carry fall through to the built-in table.
4. **Built-in table** — a static `DEFAULT_PRICING` table of common models.
5. **Unavailable** — if none of the above match, the agent is **unpriced**.

**Unpriced agents are surfaced, not silently dropped.** When a run mixes priced
and unpriced agents, the total is shown as a partial (e.g. `Total: ~$0.4200
(2 agents unpriced: model-a, model-b)`) rather than a clean-looking number that
hides missing spend. The web dashboard shows the same `~$X (N unpriced)` marker.
When *no* model can be priced, the summary reads `Cost data unavailable`.

Run `conductor doctor --models` to see which models are priced and from
where — the Models detail table's `Pricing` column shows `provider` / `table`
/ `none` per model (see [`conductor doctor`](cli-reference.md#conductor-doctor)).

To price an unknown model yourself, add a `cost.pricing` override:

```yaml
workflow:
  cost:
    pricing:
      my-custom-model:
        input_per_mtok: 3.00      # USD per million input tokens
        output_per_mtok: 15.00    # USD per million output tokens
        cache_read_per_mtok: 0.30 # optional
        cache_write_per_mtok: 3.75 # optional
```

### Periodic Checkpoints

By default Conductor writes a checkpoint **only when a workflow fails** with an
exception. A long run that *stalls* (a provider hang, an MCP deadlock, a network
blip, a sub-agent that never returns) produces no recoverable state, so
`conductor resume` has nothing to resume.

Enable **periodic checkpoints** to make stalled or hard-killed runs resumable:

```yaml
workflow:
  runtime:
    checkpoint:
      every_seconds: 300    # Save at most once every 5 minutes (throttle)
      keep_last: 5          # Retain this many periodic checkpoints per run (1-100)
      # every_agent: true   # Alternative: save after EVERY step boundary
```

- **`every_agent`** (default `false`) — save at every step boundary (after each
  agent, parallel group, for-each group, gate, script, set, wait, or sub-workflow
  step). When `true` it governs on its own and `every_seconds` is ignored.
- **`every_seconds`** (default `null`) — a throttle: save at the first step
  boundary reached after this many seconds have elapsed since the last
  checkpoint. The first periodic checkpoint of a run fires at the first
  boundary; the interval only throttles subsequent saves.
- Set either trigger (or both — a save fires when **either** is met).
- **`keep_last`** (default `5`) — older periodic checkpoints for the run are
  rotated away after each save; **failure checkpoints are never rotated**.

How it works:

- Checkpoints are evaluated at **step boundaries**, where all prior step outputs
  are already committed. The checkpoint points at the step that was *about to
  run*, so `conductor resume` continues forward and re-runs only that step.
- There is no background timer. If a single step runs longer than
  `every_seconds`, the recovery point is the boundary checkpoint taken **before**
  that step started — which is exactly what you resume from after killing a
  stalled run.
- Periodic checkpoints are written by the **root** workflow only (sub-workflow
  state is re-run from scratch on resume) and are **deleted automatically when
  the run reaches a terminal, non-resumable outcome** (clean completion or an
  explicit `status: failed` terminate). On an unexpected failure they are kept
  alongside the on-failure checkpoint.
- If a periodic save itself fails (e.g. the disk fills), the run is not
  interrupted; the failure is surfaced via a `checkpoint_save_failed` event and
  a console warning so you know recovery may be unavailable.
- A workflow that routes to `$continue` also writes a mandatory
  `continuation` checkpoint at each generation boundary, whether or not
  periodic checkpoints are enabled. At the start of a new generation the first
  boundary is skipped for periodic saves, as at the start of a fresh run. See
  [Continue-as-New checkpoints](#checkpoints-and-recovery).

#### Checkpoint Events

Conductor emits structured lifecycle events whenever a checkpoint is written or fails to write:

- **`checkpoint_saved`**: Emitted when a failure or periodic checkpoint is written to disk.
  - `path`: String filesystem path to the saved checkpoint JSON file.
  - `agent_name`: Name of the step that was executing (failure checkpoint) or about to execute (periodic checkpoint).
  - `error_type`: String exception class name for failure checkpoints, or `null` for periodic checkpoints.
  - `trigger`: String trigger type, either `"failure"` or `"periodic"`.
  - `interrupted_step`: Optional dictionary included on failure checkpoints when a step was actively in flight. Contains:
    - `name`: Name of the interrupted step.
    - `status`: Always `"unknown"`, indicating that container side effects cannot be verified without inspection.
    - `attempt_id`: The execution attempt identifier if one was active, or `null`.

- **`checkpoint_save_failed`**: Emitted when a periodic checkpoint write fails. Execution continues without halting the workflow.

A `continuation` checkpoint does not emit `checkpoint_saved`; its path is
reported in the `run_continued` event's `checkpoint_path`. If it cannot be
written, the run stops before the next generation starts.

Recover a stalled run by killing the process (e.g. `conductor stop` for a
`--web-bg` run) and then:

```bash
conductor checkpoint list workflow.yaml   # list checkpoints (Trigger column shows periodic/failure/continuation)
conductor resume workflow.yaml          # resume from the latest checkpoint
```

See `examples/periodic-checkpoints.yaml` for a complete example.

### Tool Output Limits

To prevent large tool results from overloading the context window, Conductor supports limiting the character size of individual MCP tool responses:

```yaml
workflow:
  runtime:
    tool_output:
      enabled: true          # Default: true. Set false to disable output limiting.
      max_chars: 50000       # Default: 50000. Retained character count (minimum: 1000).
      spill_to_file: true    # Default: true. Write full raw output to a temp file.
      spill_dir: null        # Default: null. Custom spill directory (defaults to OS temp dir).
```

* **Per-Result Cap:** The `max_chars` limit is a **per-result** cap applied to each tool result independently, not a cumulative context window budget. Multiple truncated tool results, combined with prompt and conversation history, can still exceed the model's context window. Users should tune this via `max_chars` or `max_agent_iterations` if needed.
* **Spill files:** Spill files are written to the directory specified by `spill_dir` (resolving to `<tempfile.gettempdir()>/conductor/tool-output` if `null`). These files contain raw tool output (which may include secrets) and are not deleted by Conductor.
* **Provider Support:** The Copilot provider maps this limit directly to bytes in the native SDK's `large_output` configuration. For Claude, the provider handles truncation conductor-side. This option is ignored by `claude-agent-sdk` (managed via native CLI `MAX_MCP_OUTPUT_TOKENS`) and is not applicable to `hermes` (no MCP tools).

See `examples/tool-output-limits.yaml` for a complete example.

### OpenTelemetry Tracing

OpenTelemetry tracing is configured exclusively via environment variables. For setup instructions, configuration options, and details on unified traces, see the [OpenTelemetry Tracing guide](telemetry.md).

## Tools

Tools can be configured at workflow or agent level.

### Workflow-level Tools

Available to all agents:

```yaml
tools:
  - web_search
  - calculator
```

### Agent-level Tools

Override or extend workflow tools:

```yaml
agents:
  - name: researcher
    tools:
      - web_search
      - arxiv_search
```

What an agent gets depends on both levels:

| agent `tools:` | workflow `tools:` | the agent gets |
|---|---|---|
| `[]` | anything | no tools at all |
| `[web_search]` | must include `web_search` | exactly `web_search` |
| omitted | `[web_search, calculator]` | the workflow list |
| omitted | omitted or `[]` | the provider's default tools |

An agent that must not touch the filesystem, shell or network, such as a reviewer that
should reason only over its prompt, should declare `tools: []` explicitly rather than
omit the field. A provider that cannot honour a declared list refuses it at
`conductor validate` rather than ignoring it; see the provider's documentation.

**Note**: Tool implementation depends on your provider. See provider documentation for available tools.

### MCP Servers

Tools are typically provided by [MCP servers](mcp-tools.md) configured in the `workflow.runtime.mcp_servers` section. MCP tools are automatically made available to agents and can be filtered using the `tools` field above.

```yaml
workflow:
  runtime:
    mcp_servers:
      web-search:
        command: npx
        args: ["-y", "open-websearch@latest"]
        tools: ["*"]

agents:
  - name: researcher
    tools:
      - web-search__search    # Use specific MCP tool (server__tool format)
    prompt: "Research the topic"
```

For full MCP configuration details, see the [MCP Tools guide](mcp-tools.md).

## MCP Exposure (`workflow.mcp:`)

The `workflow.mcp:` block is unrelated to the `runtime.mcp_servers` section
above. That section configures MCP **servers** this workflow calls as a
*client*; this block configures how `conductor mcp serve` exposes *this
workflow itself* as an MCP **tool** to a connected host.

Every field is optional and defaults to exposing the workflow:

```yaml
workflow:
  name: review-pr
  mcp:
    expose: true # default true — a candidate for MCP tool exposure
    mode: async # async (default) | sync | auto
    read_only: false # this workflow has no side effects
    destructive: true # this workflow can destroy or irreversibly modify state
    estimated_minutes: 8 # client-side hint for typical run duration
```

| Field | Type | Default | Meaning |
|---|---|---|---|
| `expose` | boolean | `true` | Whether this workflow is a candidate for MCP tool exposure. `conductor mcp serve`'s `--allow`/`--deny` flags outrank this field, which in turn outranks the default. |
| `mode` | `async` \| `sync` \| `auto` | `async` | The invocation mode `conductor mcp serve` should use by default for this workflow. A hint, not a mandate — the caller's own `_wait_seconds` parameter can always override it per call. |
| `read_only` | boolean | `false` | Whether this workflow only reads state, with no side effects. Surfaced to the MCP host as a tool annotation. |
| `destructive` | boolean | `false` | Whether this workflow can destroy or irreversibly modify state. Surfaced to the MCP host as a tool annotation. |
| `estimated_minutes` | integer \| `null` | `null` | Estimated wall-clock runtime in minutes, for client-side hints. Must be positive when present. |

Because `workflow.mcp:` (like every other `WorkflowDef` field) rejects
unknown keys, a typo such as `expse: false` is a `conductor validate` error
rather than a silently ignored no-op — the reason this is a real schema
block instead of riding the untyped `workflow.metadata:` bag.

An absent `mcp:` block behaves identically to an explicit default one, so no
existing workflow needs editing. `conductor validate` always reports the
effective block and the tool name the workflow would publish (the slugified
`workflow.name` — lowercased, with every character outside `A-Za-z0-9_-.`
folded to `_`, and then `-` itself additionally folded to `_` to match
Conductor's snake_case convention, so `review-pr` publishes as `review_pr`),
so the generated name is inspectable without ever attaching
an MCP host. Two things fail validation regardless of whether `mcp:` is
declared, since every workflow is a candidate for exposure by default: a
`workflow.input` named `_wait_seconds` (it collides with the parameter the
tool generator reserves on every generated tool), and a `workflow.name` that
cannot slugify to a legal 1–128-character tool name.

See `examples/mcp-serve.yaml` for a complete example.

## Skills

A **skill** is a directory of reusable knowledge an agent can opt into: a
`SKILL.md` describing what the skill covers, plus an optional `references/`
tree of supporting docs. Conductor consumes the same format the GitHub
Copilot CLI and Anthropic Claude Code use, so a skill written for either
generally works here unchanged. Conductor adds two constraints neither CLI
enforces: the frontmatter must actually parse (that is the point of this —
see below), and on `claude-agent-sdk` the frontmatter `name` must match the
directory basename, since the skill is enabled by name.

### Enabling skills

Set a workflow-wide default and override it per agent:

```yaml
workflow:
  runtime:
    skills:
      - conductor                     # built-in, ships in the wheel
      - ./team-skills/acme-widgets    # versioned alongside the workflow
      - ~/scratch/skills              # a skills root — every skill directly inside

agents:
  - name: reviewer
    prompt: "Review this workflow."
    # inherits runtime.skills

  - name: summarizer
    prompt: "Summarize the review."
    skills: []                        # explicit opt-out — no skills

  - name: widget_expert
    prompt: "Check the widget conventions."
    skills: [./team-skills/acme-widgets]   # overrides the workflow default
```

The per-agent field is tri-state:

| Value | Meaning |
|---|---|
| omitted | inherit `runtime.skills` |
| `[]` | explicit opt-out — no skills, ignores the workflow default |
| `[...]` | explicit set — replaces the workflow default |

Skills apply only to provider-backed agents. They are rejected on `script`,
`wait`, `set`, `terminate`, `workflow`, `human_gate`, and `questions` steps.

### Names and paths

Each entry is either a **registered built-in name** or a **filesystem path**.
The distinction is syntactic — an entry is a path when it starts with `.` or
`~`, or contains `/` or `\`. Everything else must be a
built-in name, so a bare `conductor` can never be shadowed by a directory
that happens to share its name.

Conductor ships one built-in skill:

| Name | Contents |
|---|---|
| `conductor` | Conductor's YAML schema, execution model, authoring patterns, and CLI commands |

A path may point at either granularity:

* a **skill directory** — one containing `SKILL.md`
* a **skills root** — a directory of skill directories, which expands to
  every immediate child containing a `SKILL.md` (not recursive)

Relative skill paths resolve against the **workflow file's directory**,
independently of `working_dir`. This lets a team version a skill next to the
workflow that uses it, with no per-developer install step.

> **Trust:** a `SKILL.md` is injected into the agent's context, so treat
> skill paths as trusted input. Conductor applies no additional allowlist —
> the same workflow file can already declare `type: script` steps that run
> arbitrary shell, so a skill path grants strictly less.

### `SKILL.md` frontmatter

Every resolved skill must declare a `name` and a `description` in valid YAML
frontmatter:

```yaml
---
name: acme-widgets
description: |
  Internal ACME widget conventions. Triggers: widget, acme widget.
---
```

Use a block scalar (`description: |`) whenever the text contains a colon
followed by a space — without one the value is invalid YAML, and this is the
single most common mistake:

```yaml
# Wrong — 'Triggers:' makes this unparseable
description: Internal ACME widget conventions. Triggers: widget, acme widget.
```

Both the Copilot CLI and Claude Code **silently skip** a skill whose
frontmatter fails to parse — no warning, no error, the skill is simply
absent. Conductor parses it itself and fails loudly instead, both at
`conductor validate` and at run time.

### How skills reach the model

The contract is the same everywhere — *the agent has access to the named
skill* — but the mechanism and its cost differ:

| Provider | Mechanism | Cost |
|---|---|---|
| `copilot` | `skill_directories` on the SDK session | progressive — frontmatter only, body loaded on demand |
| `claude-agent-sdk` | owning plugin registered, skill enabled by `<plugin>:<skill>` | progressive |
| `claude` | eager injection into the rendered prompt | **full body on every call** |
| `hermes` | eager injection into the rendered prompt | **full body on every call** |
| `openai` | eager injection into the rendered prompt | **full body on every call** |
| `aca` | not supported (`skills=False`) — rejected by `conductor validate` and by the executor at run time | n/a |

Two consequences worth knowing:

* **`claude-agent-sdk` requires a plugin.** The SDK has no bare
  skill-directory option, so a skill must live inside a Claude Code plugin
  (a `.claude-plugin/plugin.json` with the skill under `<plugin>/skills/`).
  `conductor validate` reports a path skill that is not, rather than letting
  it fail mid-run. The same skill works on `copilot` untouched.
* **Eager injection is expensive.** The bundled `conductor` skill alone is
  ~132KB (~33K tokens), prepended to *every* call and every retry.

#### Loading a target repo's own skills (`claude-agent-sdk`)

A repository that ships `.claude/skills` but no plugin manifest is unreachable
through `skills:` on this provider. `runtime.provider.setting_sources` lets the
workflow load the Claude Code settings tiers instead, which is how the `claude`
CLI finds those skills natively:

```yaml
workflow:
  runtime:
    provider:
      name: claude-agent-sdk
      setting_sources: [project]   # user | project | local; empty by default
  agents:
    - name: reviewer
      working_dir: ./target-repo   # the tier resolves against this directory
      prompt: ...
```

`[project]` reads `<working_dir>/.claude/` — skills, `CLAUDE.md`, and
`.claude/rules/*.md` — with no plugin packaging. `user` also reads
`~/.claude/`, which makes the run depend on the operator's machine; prefer
`[project]`.

> **A tier brings its hooks.** `project` reads
> `<working_dir>/.claude/settings.json`, whose `hooks` run shell commands on
> tool events. Enable this only for repositories trusted as much as the
> workflow itself. The field is workflow-global while `working_dir` is per
> agent, so every agent on the provider loads the tiers against its own
> effective working directory, including any runtime default. An agent with
> an explicit `skills: []` opts out of the
> tiers entirely.

When the workflow names no skills of its own, enabling a tier also widens the
session's skill filter to whatever the tier discovered — otherwise the tier
would load the repo's skills and then hide every one of them. A declared
`skills:` / `plugins:` list still wins: discovery never widens it. See
[`examples/claude-agent-sdk-setting-sources.yaml`](../examples/claude-agent-sdk-setting-sources.yaml).

### Limiting eager injection

`runtime.skill_injection` bounds what eager-injection providers prepend. It
has no effect on providers with progressive disclosure.

```yaml
workflow:
  runtime:
    skill_injection:
      warn_bytes: 65536      # Default: 65536 (64KB). null disables the warning.
      max_bytes: 163840      # Default: 163840 (160KB). null disables the limit.
```

Exceeding `warn_bytes` logs a warning and reports it from `conductor
validate`; exceeding `max_bytes` fails the agent. Both are measured against
the exact string being prepended and report a per-skill breakdown, so the
offender is named. The defaults sit either side of the bundled `conductor`
skill: enabling it on `claude` warns rather than breaking, while
accumulating several large skills errors.

### Discovering installed skills

`runtime.skill_discovery` picks up skills already installed on the machine,
so a workflow can use a personal or team skill library without listing each
one. It is **off by default**.

```yaml
workflow:
  runtime:
    skill_discovery:
      sources: [personal, project]            # default: [] (disabled)
      exclude: [scratch-notes]                # optional, by skill name
```

Each source is a category of location. Conductor scans them itself and
unions both CLIs' conventions, rather than asking each provider to discover
its own:

| Source | Locations scanned |
|---|---|
| `personal` | `~/.copilot/skills`, `~/.claude/skills` |
| `project` | `.github/skills` and `.claude/skills`, in the workflow file's directory and each ancestor up to the repository root — or that directory alone when it is not inside a repository |

Conductor doing the scanning is the point rather than an implementation
detail. Discovery locations are provider-specific, so a flag that asked each
provider to find its own would give a `copilot` agent and a `claude-agent-sdk` agent
**different skill sets inside a single run**. Scanning centrally means every
agent sees the same set whatever provider it resolves to. It also keeps the
providers' own discovery switched off, which matters because Copilot's would
additionally auto-load MCP servers from any `.mcp.json` in the working
directory.

Discovered skills join the workflow-level default set, so the per-agent
tri-state is unchanged — an agent that declares its own `skills:` (including
`skills: []`) overrides discovery along with `runtime.skills`.

Ordering is fixed: `project`, then `personal`, regardless of the order
written in `sources`. Reordering the list therefore cannot change which of
two same-named skills wins.

There is no `plugins` source. Scanning a plugin's `skills/` took one of the
three things a plugin ships and left its subagents and MCP servers behind —
so a skill whose instructions dispatch to `prs:code-reviewer` loaded fine and
then could not. Name plugins in [`runtime.plugins`](#plugins) instead, which
brings the whole unit and reproduces on another machine.

#### Declared skills win

A skill named in `skills:` always beats a discovered one of the same name —
the discovered copy is skipped, with a warning unless both resolve to the same
directory, in which case there is nothing to report. This comes up immediately:
installing Conductor's own plugin puts a second `conductor` skill on the
machine, and `skills: [conductor]` must keep meaning the built-in one.

#### Discovered skills are held to a laxer standard

The author asked for the entries in `skills:`; they did not ask for whatever
happens to be installed. So the same problem is reported differently:

| Problem | Declared skill | Discovered skill |
|---|---|---|
| Broken `SKILL.md` frontmatter | error | warning, skipped |
| Name already taken | error | warning, skipped |
| Directory unreadable | error | warning, skipped |
| `claude-agent-sdk` cannot load it | error | warning, skipped |

The one exception is a provider with **no native skill surface at all**
(`claude`, `hermes`). Skipping there would drop the entire discovered set, so
that combination is an error either way — see below.

#### Provider support

Discovery is realistically a `copilot` feature today:

* **`copilot`** — fully supported.
* **`claude-agent-sdk`** — only loads a discovered skill that lives inside a
  Claude Code plugin, because the SDK has no bare skill-directory option.
  Most installed Copilot plugins are not Claude Code plugins, so expect a
  warning per skipped skill. Use `exclude` to silence the ones you know
  about.
* **`claude` / `hermes`** — **rejected by `conductor validate`.** These
  inject every skill body into every prompt, and a discovered set is
  unbounded and varies by machine, so there is no limit to tune that makes
  it work. Name the skills you want in `runtime.skills` instead, or run
  those agents on a provider with progressive disclosure.

#### Seeing what was found

`conductor validate` lists every discovered skill, the location it came
from, and the total size if it were eagerly injected:

```
Skill discovery (personal, project): 3 skill(s)
  • acme-widgets — /home/dev/.copilot/skills
  • release-notes — /home/dev/.copilot/skills
  • triage — /home/dev/work/repo/.github/skills
  Total if eagerly injected: 41,204 bytes (~10,301 tokens)
```

Worth running before committing a workflow that uses discovery. An ambient
set is the one part of a workflow that is not captured by the YAML, so the
same file can behave differently on a teammate's machine or in CI — listing
it is how that stays visible. If reproducibility matters more than
convenience, leave discovery off and name the skills explicitly.

See `examples/skills-self-improving-workflow.yaml` and
`examples/skills-discovery.yaml` for complete examples.

## Plugins

A skill is one file of instructions. A **plugin** is the unit people
actually install, and it ships up to three things Conductor can use:

```
<plugin>/
  .claude-plugin/plugin.json   or  .github/plugin/plugin.json
  skills/<skill>/SKILL.md      → instructions
  agents/<agent>.agent.md      → subagents the model can dispatch to
                                  (agents/<agent>.md for a Claude build — see Flavor below)
  .mcp.json                    → MCP servers
```

Enabling a plugin brings all three. That matters because they are written
to work together: a plugin's `SKILL.md` routinely tells the agent to hand
work to `prs:code-reviewer`, or to call an `ado` MCP tool. Loading only
the instructions produces an agent that reads them correctly and then
reaches for something that was never registered — and says nothing.

```yaml
workflow:
  runtime:
    plugins:
      - prs                    # everything the plugin ships
      - name: ado
        mcp: false             # skills and agents only
```

Per-agent `plugins:` works the same way and follows the same tri-state as
`skills:` — omitted inherits `runtime.plugins`, `[]` opts out, a list
overrides.

### Entry grammar

| Form | Resolution |
|---|---|
| `prs` | An installed plugin, looked up under `~/.copilot/installed-plugins/*/` and `~/.claude/plugins/*/`. An error if it is not installed, or if more than one marketplace ships that name |
| `prs@acme` | The `prs` plugin from marketplace `acme` — declared in `plugin_sources`, installed under that marketplace, or (for a `copilot`-flavored agent only) registered in `~/.copilot/settings.json`'s `extraKnownMarketplaces` |
| `./tools/my-plugin` | A path, resolved against the workflow file's directory |

Classification is syntactic — a path when the entry starts with `~` or `.`
or contains a separator, otherwise a name. So a same-named local directory
can never shadow an installed plugin, and resolution never depends on what
happens to exist. The path check runs first, so a directory called
`my@plugin` stays a path.

`prs@acme` is also the answer to the ambiguity error above: when two
marketplaces ship a `git` plugin, qualify it rather than falling back to a
path.

### Flavor: which build a plugin resolves to

A plugin can be **built for either CLI** — Claude Code writes
`.claude-plugin/plugin.json` with `agents/<agent>.md`; the Copilot CLI
writes `.github/plugin/plugin.json` with `agents/<agent>.agent.md`. The
two agent-file conventions are read off whichever manifest actually
matched, never assumed from where the plugin happens to live — a
Copilot-built plugin can sit inside a `~/.claude/plugins/` tree (a real
configuration: a marketplace directory the Claude CLI manages, holding a
build meant for Copilot), and it still resolves every subagent it ships
correctly on a `provider: copilot` agent.

Flavor only ever **breaks a tie**, never gates whether a plugin can be
read. Two situations actually have a tie to break:

* A marketplace that publishes **both builds** — a `.claude-plugin/marketplace.json`
  and a `.github/plugin/marketplace.json` in one repository, each pointing
  at its own build directory. `prs@acme` resolves to whichever build
  matches the requesting agent's provider.
* A bare name installed **once per CLI under the same marketplace
  directory name** — `prs` under both `~/.copilot/installed-plugins/acme/`
  and `~/.claude/plugins/acme/`. Two *different* marketplace names sharing
  a plugin name stay an ambiguity error regardless of flavor; that is a
  genuinely different plugin per marketplace, and picking one silently is
  exactly the per-machine drift this feature prevents.

Every other case is unaffected: a plugin that ships only one build
resolves that build for every agent, whichever provider runs it.

`conductor plugin list` prints the flavor it resolved each group of
agents against, alongside the usual component counts.

### Declaring where plugins come from

An entry like `prs` or `prs@acme` still resolves against machine state, so
a workflow shared with a teammate needs "first install these plugins" in a
README. `runtime.plugin_sources` removes that step:

```yaml
workflow:
  runtime:
    plugin_sources:
      acme: acme/agent-plugins#v1.4.0          # string shorthand
      beta:                                     # object form
        source: git@github.com:beta/plugins.git#3f2a1c9
        path: packages/plugins                  # subdir, if not at the root
      local-dev: ./vendor/plugins               # a local path is a valid source
    plugins:
      - prs@acme
      - name: ado@acme
        mcp: false
```

Two concerns, two keys: `plugin_sources` is acquisition, `plugins` is
activation. That split is not invented here — the Copilot CLI's own
settings separate `extraKnownMarketplaces` from `enabledPlugins`, for the
reason that eleven plugins commonly come from one repository. Inlining a
URL per entry would either clone it eleven times or silently pick one of
eleven refs.

The load-bearing property: **`prs@acme` means the same thing** whether
`acme` was declared here, installed via a CLI, or is a local directory. A
declared source registers its name into the same table the installed
marketplaces populate, and wins on a clash.

A `copilot`-flavored agent has one further fallback: a marketplace
registered in `~/.copilot/settings.json` (the Copilot CLI's own
`extraKnownMarketplaces`, whatever the `copilot` CLI already has you
pointed at) resolves too, when nothing declared or installed already
matches. This is deliberately the last thing consulted — it can only turn
a hard "no such marketplace" error into a resolution, never change an
answer a declared source or an installed root already gave — and it comes
with a printed advisory naming the standalone remedy: declaring the same
marketplace under `plugin_sources` so the workflow resolves identically on
a machine that never ran `copilot`'s own marketplace-add flow.

A source may be a **marketplace catalog** (a `marketplace.json` listing
many plugins) or a **single plugin** (a `plugin.json` at the root). Both
are detected automatically; a repository that is both needs a `plugin:`
key to say which, rather than having one picked for it. That key names
either the root plugin or any plugin the catalog lists — it also narrows
a pure catalog to a single entry.

#### Source grammar

The Copilot CLI's, so a source string you have already written works
unchanged:

| Form | Example |
|---|---|
| `owner/repo` | `acme/agent-plugins` |
| `owner/repo#ref` | `acme/agent-plugins#v1.4.0` |
| http/https/ssh URL | `https://gitlab.com/acme/p.git#main` |
| scp-style remote | `git@github.com:acme/p.git#3f2a1c9` |
| local path | `./vendor/plugins`, `~/src/plugins` |

Cloning shells out to `git`, so existing SSH keys, credential helpers and
host configuration apply, and self-hosted forges work.

#### Pinned and floating refs

There is no lockfile. The YAML is the lock:

| Ref | Behaviour |
|---|---|
| A full 40-character SHA | **Pinned** — fetched once, never re-checked |
| A tag, a branch, or no ref | **Floating** — re-resolved on every run; a moved ref is fetched |

Worth knowing before leaving a source unpinned: tags move, so a floating
source can gain a subagent or an MCP server between two runs of the same
file. An MCP server is a subprocess launched with your credentials. Pin a
SHA when that matters — it is a one-character edit — and read `conductor
plugin list` before committing.

#### Network behaviour

| Command | Behaviour |
|---|---|
| `conductor run` / `resume` | Acquires sources up front, in parallel, before the first agent |
| `conductor plugin fetch <workflow>` | Acquires them explicitly — the CI step |
| `conductor plugin list <workflow>` | Reads the cache; reports what a run would load |
| `conductor validate` | **Never** touches the network |

Checkouts are cached under `$CONDUCTOR_HOME/cache/plugins/` (default
`~/.conductor/cache/plugins/`), keyed by resolved commit, so different refs
coexist and a checkout is immutable once written.

When a floating ref cannot be re-checked — offline, VPN, expired
credentials — the cached checkout is used and you are told. A cold cache
with no network is an error naming `conductor plugin fetch`.

`conductor validate` reports an unfetched source as a *warning*, not an
error, and says which checks it had to skip. The workflow is not wrong;
the machine has simply not fetched yet, and `conductor run` heals it.

A source that is *itself* wrong — a path that does not exist, a `path:`
that escapes the checkout, a catalog that will not parse — is an **error**.
No amount of fetching fixes it. Sources are checked one at a time, so a
broken or unfetched source costs its own line rather than the report for
every healthy source beside it.

A source declared but never referenced is reported too — dead config that
survives a refactor and then pins a repository nobody reads.

If a declared source shadows a marketplace of the same name installed on
your machine, the declared one wins and you are told. The two can ship
different subagents, or a different MCP server, so a silent substitution
would change what your agents can do without saying so.

There is no `conductor plugin update`. A floating source updates itself and
a pinned one is meant not to.

#### Trust

Declaring a source is the consent. There is no prompt and no allowlist,
matching how a plugin path is already treated — the same YAML can run
arbitrary shell via `type: script`. But a git source goes a step further:
the code is not in your tree when you review the workflow, and enabling a
plugin can start an MCP server with your credentials. Pin a SHA, and use
`conductor plugin list` to see what a source actually brings.

### Components

| Key | Default | Effect when `false` |
|---|---|---|
| `skills` | `true` | The plugin's `skills/` is not loaded |
| `agents` | `true` | Its subagents are not registered |
| `mcp` | `true` | Its MCP servers are not started |

Every component defaults **on**, because defaulting one off would
reproduce the partial load the feature exists to fix.

`mcp: false` is worth knowing about, though: an MCP server is a subprocess
launched with your credentials — the `ado` plugin authenticates through
`az` at process start, before any tool is called. Conductor starts one
only because a workflow named the plugin.

`hooks/` and `commands/` are never loaded. `conductor validate` warns when
a plugin ships them, rather than leaving the difference from the CLI
invisible.

Names must not collide. Two plugins shipping a same-named skill, or an MCP
server name claimed by two plugins or by `runtime.mcp_servers`, is an error
— one of the two would be unreachable, and dropping it quietly is the
failure this feature exists to remove. Disable the component on one of them
to resolve it. A plugin skill that collides with one you named in `skills:`
is the exception: yours wins, and the plugin's copy is reported as shadowed.

### Provider support

| Provider | Plugins |
|---|---|
| `copilot` | Yes — each component registered individually |
| `claude-agent-sdk` | Yes, with one carve-out below |
| `claude`, `hermes`, `aca` | No — `conductor validate` rejects `plugins:` |

Conductor **deconstructs** a plugin rather than handing its root to the
SDK. Both native SDKs have a whole-plugin option, and both are
all-or-nothing: on Copilot, hiding an MCP tool from the model does not
stop its server from launching, so `mcp: false` would be a guarantee that
isn't one. Registering the root also puts the two providers in opposition
— plugin MCP is unavoidable on one and suppressed on the other.
Deconstructed, a plugin's MCP servers also pick up the same
`runtime.tool_output` limits, dashboard tool events, and credential and
`${VAR}` resolution as a server the workflow declared itself. They are not
`MCPServerDef`s, though, so there is no per-server `tools:` filter to
author — `mcp: false` is the control you have.

The carve-out: on `claude-agent-sdk`, the only way to reach a plugin's
skills is to register the plugin root, which also contributes every
subagent it ships and exposes its hooks. So `agents: false` cannot be
honoured there alongside `skills: true` for the same plugin, and the
combination is refused rather than silently granting more than the YAML
declared. The identical config works on `copilot`.

### Plugins are never discovered

There is no plugin equivalent of `skill_discovery`. A plugin loads because
a workflow named it, never because it happened to be installed — so a
missing plugin is a hard error at validate time rather than quietly less
capability.

Resolving `plugins: [prs]` does read the installed plugin roots, but that
is *resolution*, not discovery: the author wrote the name down, and
nothing enters the run unasked. Cloning a declared `plugin_sources` entry
is resolution too — a miss is a hard error, not silently less capability.
With sources declared, even the machine dependency of resolving an
installed name goes away.

### Seeing what a plugin brings

A plugin name says nothing about how much it carries, so `conductor
validate` prints it:

```
Plugin sources: 1 declared
  • acme — acme/agent-plugins#v1.4.0 @ 9c4e1f2a8b3d
Plugins: 2 enabled
  • prs — 3 skill(s), 7 agent(s), 0 MCP server(s) — /home/dev/.conductor/cache/plugins/github.com/acme/agent-plugins/9c4e1f2a8b3d/prs
    agents: prs:code-reviewer, prs:code-simplifier, prs:comment-analyzer, ...
  • ado — 0 skill(s), 1 agent(s), 0 MCP server(s) — /home/dev/.copilot/installed-plugins/team/ado
    disabled by this workflow: mcp
```

Worth reading before committing. It is also how a change in what a plugin
ships becomes visible on the next validate rather than at run time.
`conductor plugin list <workflow>` prints the same thing on demand, per
agent, without validating anything else.

See `examples/plugins.yaml` and `examples/plugin-sources.yaml` for complete
examples.

## Context Compaction

When a conversation with an agent grows too large, it can exceed the model's context window and cause the provider to reject requests. To prevent this, Conductor features an automatic, always-on client-side context compaction mechanism for `claude` and `openai` providers. When the history size crosses a computed trigger threshold, Conductor automatically condenses the context.

### Trigger Threshold and Targets

Compaction does not trigger at a fixed percentage of the context window. Instead, it uses a reserve-based formula to guarantee the model has enough room to output a complete answer and receive tool results.

The trigger threshold is calculated using the following formula:

$$\text{Trigger} = \text{Context Window} - \text{Output Limit} - \text{Effective Tool Buffer}$$

Here, the output limit (output_limit) is the minimum of:
*   The effective max_tokens actually sent to the API. This has the source `settings` if explicitly configured under `runtime.max_tokens`, or the source `default` (the unified 16384 default, including any adjustment after Claude thinking coercion).
*   The model output cap reported by the provider (with the source `provider-cap`).

The tool buffer is calculated using the configured tool output limit:

$$\text{Buffer} = 2 \times \lceil\text{max\_chars} / 4\rceil + 15,000$$

This buffer assumes a character-to-token ratio of 4 and reserves space for 2 worst-case tool results as a sizing heuristic. A workflow using more than two parallel calls per turn might exceed this budget, meaning this is a sizing heuristic, not a guarantee. The **effective** tool buffer is this value clamped to at most 25% of the resolved context window, so a pathological `tool_output.max_chars` cannot consume the entire window.

Compaction is **disabled** when the remaining trigger would fall below 4096 tokens (or the computed target would drop below 1 token) — arming a degenerate threshold would compact on every turn. A disabled plan is reported on the `agent_compaction_config` event via `enabled: false` and a `disabled_reason`; the remedy is lowering `runtime.max_tokens` or `tool_output.max_chars`.

The target ceiling to which compaction condenses the history is calculated as:

$$\text{Target} = \min(\lfloor\text{Context Window} \times 0.55\rfloor, \text{Trigger} - \text{Margin})$$

where the margin is a window-scaled 5% of the context window (minimum 1 token). This keeps the target strictly below the trigger, establishing a hysteresis gap so the agent does not trigger compaction again immediately on the next turn.

#### Worked Examples

Below is how these values resolve in practice for different configurations using the default tool buffer of 40,000 tokens (50,000 character limit):

*   **128k Window, default 16,384 Output Limit:**
    *   Trigger: 128,000 minus 16,384 minus min(40,000, 32,000), which equals 79,616 tokens (about 62% of the window)
    *   Target: min(70,400, 79,616 minus 6,400), which equals 70,400 tokens
*   **200k Window, default 16,384 Output Limit:**
    *   Trigger: 200,000 minus 16,384 minus min(40,000, 50,000), which equals 143,616 tokens (about 72% of the window)
    *   Target: min(110,000, 143,616 minus 10,000), which equals 110,000 tokens
*   **1M Window, default 16,384 Output Limit:**
    *   Trigger: 1,000,000 minus 16,384 minus min(40,000, 250,000), which equals 943,616 tokens (about 94% of the window)
    *   Target: min(550,000, 943,616 minus 50,000), which equals 550,000 tokens

#### Disabled-Compaction Visibility

When the reserve (output limit plus effective tool buffer) leaves no viable headroom below the window, compaction is disabled for the agent execution rather than armed with a degenerate threshold. The `agent_compaction_config` event then carries `enabled: false` and a `disabled_reason`, so the condition is visible per run instead of surfacing as a one-shot log warning. To resolve this, lower `runtime.max_tokens` or `tool_output.max_chars`.

#### Window Guard Against Token-Dense Content

The trigger is measured by the primary estimator: the provider's reported token usage for the history up to the most recent response, plus a ~4-characters-per-token heuristic for everything after it. That heuristic undercounts token-dense content — CJK and other non-Latin scripts, base64, hex, or minified data — by 2-4x, so a dense suffix can grow the real request past the known context window while the trigger estimate stays below the threshold.

A second, density-calibrated estimate guards the hard window. It matches the primary heuristic on ordinary prose, counts text with a substantial non-ASCII share at ~1 token per character, and whitespace-poor ASCII blobs at ~2 characters per token. When that estimate reaches the known window, compaction runs even if the trigger never fired, and the tier chain is driven against the density-calibrated measurement until the history fits the target. Because the two estimates agree on ordinary text, the guard never compacts a history that is merely large.

The start event reports which gate fired via `trigger_reason` (`"trigger"` or `"window_guard"`) and carries the density-calibrated value separately as `density_tokens`; `tokens_before` always stays the primary token estimate.

### Compaction Tiers

Conductor uses three sequential tiers to compress the history down to the target:

1.  **Clear Tool Results:** Keeps the most recent three tool call and return pairs, replacing older tool output payloads with simple truncation markers.
2.  **Summarize History:** Summarizes older messages using an internal model call. The model preserves the most recent 20 messages in their original form.
3.  **Sliding Window:** Discards the oldest messages. This is a deterministic final fallback that runs if summarization fails or doesn't reclaim enough tokens.

Conductor stops as soon as the estimated size reaches the target. When the
window guard fires, it accounts for text removed from the previous request
and measures new content separately. During a tool loop, if the recent messages
and original task alone already fill the target, Conductor can use the sliding
window without spending a request on a summary it would discard.
If a new summary is unavailable or too large, the sliding window keeps the
previous summary when it still fits alongside the original task and recent
messages.

The compacted history replaces the agent's working history. Subsequent tool
steps start from that history, including any retained summary, rather than
bringing back the original messages.

### Resolution Cascades

Conductor resolves the context window and output limit via these priority cascades:

#### Context Window Cascade
1.  Authoritative provider metadata (e.g., `models.list()` on Claude or vendor-advertised limits on OpenAI-compatible endpoints).
2.  The `genai-prices` registry, active only when using first-party base URLs.
3.  Conservative default fallback of 128,000 tokens.

#### Output Limit Cascade
1.  Effective `max_tokens` actually sent to the API (source is `settings` or `default`).
2.  The provider-reported per-model output cap (source is `provider-cap`).

### Customization and Overrides

You don't configure compaction inside the workflow YAML files, and no user-facing context window override exists. Tune the trigger by adjusting `runtime.max_tokens` or `runtime.tool_output.max_chars`.

#### Loop-back History Behavior

When a workflow runs the same agent multiple times using loop-back routing, the provider-level history does not accumulate across those iterations. Each agent execution starts a fresh model session. History only accumulates within a single execution step (for example, when an agent makes multiple tool calls in a single turn).

### Usage limits and Costs

Each model request used to write a summary counts against the agent's
`max_agent_iterations` budget, even if the summary turns out to be too large
to keep. When the remaining budget is too small to start a summary and leave
room for the pending request and another turn, Conductor uses the sliding window
instead. The same reserve applies to retries and additional chunks of a long
transcript. With exactly three requests left, Conductor allows one summary
request and does not retry an invalid summary. We recommend setting
`max_agent_iterations` to at least 5 when expecting heavy compaction.

All tokens consumed by summarizing compaction are added to the workflow's total usage and cost metrics.

### Observability and Events

If the primary context estimate fails, Conductor logs a warning, emits
`agent_compaction_skipped` with `reason: "estimate_unavailable"` and sends
that request unchanged. The provider may reject it if it exceeds the context
window. Conductor tries to measure the next request again. If only the
density estimate fails, the primary trigger still applies.

If a tier fails, Conductor reports it in `degraded_tiers` and uses the
remaining strategies where possible. An unexpected error in the strategy
selection itself disables compaction for the rest of that agent's execution
and leaves the history unchanged.

Conductor emits four event types to track compaction:
*   `agent_compaction_config`: Emitted once at the start of agent execution to log resolved window and limit values.
*   `agent_compaction_start`: Emitted when compaction begins. `trigger_reason` names the gate that fired (`"trigger"` or `"window_guard"`), and `density_tokens` carries the density-calibrated estimate alongside the primary-scale `tokens_before`.
*   `agent_compaction_complete`: Emitted when compaction completes, detailing token savings or errors. Degraded outcomes are named rather than hidden: `degraded_tiers` for recovered tier failures, `degraded_estimators` for lost measurements, `still_over_trigger` when the history remains above the trigger, and `still_over_window` when a window-guard compaction could not get back below the known window.
*   `agent_compaction_skipped`: Emitted when compaction did not run because the context size could not be measured at all.

### Dashboard Caveat

The web dashboard's context remaining bar estimates context size using only provider-supplied model limits. It might disagree with the actual compaction window, especially under proxy configurations. The bar is refreshed only when the agent step completes; a mid-execution compaction shows up in the activity log, not in the bar.

## Execution Profiles

Execution profiles decouple what an executable step needs from where it runs. Workflows declare logical profile names such as `shell` or `isolated`. An execution environment document then maps each logical profile name to a concrete runner backend (for example, the local subprocess runner).

### Workflow-Wide Defaults

Set a default execution profile for all executable steps in the workflow under `workflow.defaults.execution`:

```yaml
workflow:
  name: profiled-workflow
  entry_point: build

  defaults:
    execution:
      profile: shell

agents:
  - name: build
    type: script
    command: make
    args: ["build"]
    routes:
      - to: $end
```

### Step-Level Profile Selection

Override or specify an execution profile on any executable step using the `execution:` block:

```yaml
agents:
  - name: run_isolated
    type: script
    execution:
      profile: isolated
    command: pytest
    routes:
      - to: $end
```

The `execution.profile` field is supported on all executable step types:
- LLM agents (`type: agent` or default untagged steps)
- Script steps (`type: script`)
- Direct MCP tool steps (`type: mcp`)
- Sub-workflow steps (`type: workflow`)

Profile names must match `[A-Za-z0-9_.-]+` (letters, digits, underscores, dots, and hyphens).

### Precedence Chain

When resolving a step's execution profile, Conductor applies a three-tier precedence chain:

1. **Step-level override:** `step.execution.profile` (highest priority).
2. **Workflow default:** `workflow.defaults.execution.profile` when declared on the workflow.
3. **Environment document default:** `default` declared in the resolved environment document.

If none of these three tiers provides a profile, Conductor raises a validation error for that step.

### Docker Execution Profiles for Script Steps

When an execution profile resolves to `backend: docker`, script steps (`type: script`) execute inside short-lived containers against a run-scoped named volume:

```yaml
workflow:
  name: containerized-build
  entry_point: run_in_docker

  defaults:
    execution:
      profile: container_build

agents:
  - name: run_in_docker
    type: script
    command: make
    args: ["test"]
    working_dir: scripts
    routes:
      - to: $end
```

#### Working Directory Mapping (`working_dir`)

For script steps running on a Docker profile with a non-OCI bundle:

* **Omitted at both levels**: Defaults to the root bundle directory under `/workspace`.
* **Relative paths** (e.g. `scripts` or `build/out`): Resolved against that same directory (for example, `/workspace/main/scripts` for a bundle rooted at `main`).
* **POSIX absolute paths** (e.g. `/tmp` or `/app`): Passed verbatim to the container.
* **Rejected paths**: Windows drive paths (such as `C:\app`), paths containing backslashes (`scripts\test.sh`), empty path strings, and relative paths using `..` to escape the bundle root.

Standalone OCI also starts from the root bundle directory, but paths may
traverse within the verified tree and must not escape it.

#### Mixed-Backend Workflow Warnings

Workflows may combine `local` and `docker` script steps. For ordinary local
execution, validation and the runtime engine warn about the snapshot boundary.
For example, validation can report:

```
environment 'demo' mixes local and docker script backends: host_step (local), container_step (docker). Docker steps see the bundle snapshot collected before the run, not host filesystem mutations made by local steps.
```

For ordinary local execution, Docker steps see the pre-staged bundle, not host
filesystem changes made by local scripts. With retained local execution,
actual local and Docker file consumers instead use independent mutable
workspaces. Conductor emits one runtime warning when both realms dispatch file
consumers. Their files aren't synchronized, although context JSON outputs are
passed between steps unchanged. An unused profile isn't a consumer. See
[local retained workspaces](design/local-retained-workspace.md).

### Kubernetes Profiles for Script Steps

Save this workflow as `flow.yaml` next to the
[example environment document](configuration.md#kubernetes-profiles) `env.yaml`.
The `build` step runs in the .NET SDK image and `check` runs in the Python
image. Both profiles use the same [workspace](#workspace-lifecycle).

```yaml
workflow:
  name: kubernetes-build
  entry_point: build
agents:
  - name: build
    type: script
    command: dotnet
    args: ["--version"]
    execution: {profile: build}
    routes:
      - to: check
  - name: check
    type: script
    command: python
    args: ["--version"]
    execution: {profile: check}
    routes:
      - to: $end
```

From that directory, validate both profiles without reading kubeconfig or
contacting the cluster:

```sh
conductor validate flow.yaml --environment ./env.yaml
```

The `./` makes `env.yaml` a path. Without it, Conductor treats `env.yaml`
as an environment name, and names can't contain dots.

Only `type: script` steps can run on Kubernetes. A `type: workflow` call
must resolve to Local, but scripts inside the child can use Kubernetes.
The step image needs the command and its dependencies. Conductor doesn't
require a shell, Python, tar or Conductor in that image.

If neither the step nor its workflow specifies `working_dir`, the script
starts in the root bundle directory, even in a child workflow. Relative
paths resolve from that directory and can't escape it. To start beside
the current workflow's staged YAML, use `working_dir: "{{ workflow.dir }}"`.
Absolute paths must stay under `/workspace`. Windows drive paths and
backslashes are rejected.

### Execution Profiles on Agent Steps

Agent steps (`type: agent` or default untagged steps) can run inside remote execution realms when assigned to a profile with `backend: docker` (with `runner_image` configured) or `backend: aca`.

#### Backend and Step Type Capability Matrix

The following table summarizes step type support across execution backends:

| Step Type | `local` | `docker` | `aca` | `kubernetes` |
|---|---|---|---|---|
| `agent` | Supported | Supported (requires `runner_image`) | Supported | Rejected |
| `script` | Supported | Supported (uses `image`) | Rejected | Supported (uses `image`) |
| `mcp` | Supported | Supported (uses `image`) | Rejected | Rejected |
| `workflow` | Supported | Rejected | Rejected | Rejected |

Direct MCP steps accept local or Docker profiles. ACA and Kubernetes lack
the direct stdio capability and are rejected before dispatch. Sub-workflow steps
(`type: workflow`) require the local backend. Assigning a sub-workflow step
to a remote backend fails validation and manifest compilation:

```
Step '<name>' resolves to backend '<backend>', but this step requires the local backend.
```

Assigning an agent step to a Docker profile that omits `runner_image` fails validation with:

```
Agent step '<name>' resolves to Docker without docker.runner_image.
```

Remote agent profiles reject `dialog:` during validation and manifest compilation: dialog
evaluation and conversation do not yet have a runner protocol, so they cannot safely run
in the selected realm. Dialog remains available to local agents.

Remote Copilot also rejects `runtime.max_tokens` because its runner SDK cannot enforce
that limit. Remote OpenAI and Claude forward the configured `temperature` and
`max_tokens` to their in-realm providers. The host does not start a model-provider
session merely to resolve a remote agent's settings.

#### Docker Agent Working Directories

Omitted or `.` values select the root bundle directory under `/workspace`.
Relative agent `working_dir` values resolve against that base, even for
child workflows. Use `{{ workflow.dir }}` to select the current YAML's
container directory instead. When a host path matches overlapping declared
bundle source roots, Docker checks the mapped candidates in stable order, with
longer matching roots first. It skips missing paths, non-directories, and paths
that resolve successfully outside `/workspace`. The first usable candidate
wins; if none is usable, the agent fails with a not-found error. Permission and
other filesystem I/O errors stop the search instead of trying another candidate.

For a nonempty effective `working_dir` that maps successfully, Docker uses one
additional time-bounded runner `exec` to check all candidates before provider
dispatch. It repeats the check on each agent invocation, including resumed
runs, rather than caching a previous result. The probe also runs for the
implicit base; it does not run if mapping fails.

The check reflects the live workspace only at the time of the probe. It does
not create the directory or sandbox the agent, and it cannot prevent workspace
changes between the check and use.

#### Environment Inheritance (`inherit_control_environment`)

The `inherit_control_environment` setting behaves differently depending on the backend:

* **Local backend**: Defaults to effective `true` (subprocesses inherit the host `os.environ`).
* **Docker backend**: Defaults to effective `false` for the container payload. Script steps receive their declared `env` and secret deliveries; direct MCP servers receive their declared server `env` and server-scoped secret deliveries.
* **Validation warning**: Setting `inherit_control_environment: true` on a Docker profile triggers a validation warning because it copies the full host environment into script and direct MCP container metadata visible to Docker daemon administrators via `docker inspect`. It doesn't make an agent runner inherit that environment.

The Docker CLI itself keeps the operator's ambient environment independently
of this setting, including Docker, SSH, proxy, credential-helper context, and
any secret sources already present there. Conductor passes the container
payload through an environment file instead of adding it to the Docker CLI
environment or command-line arguments.

Docker profiles can also declare non-secret literal `docker.env` values and
`docker.extra_hosts` mappings for script, direct MCP, and agent runner
containers. These are execution settings, not secret bindings: their values
are recorded in manifests and checkpoints and affect their digests. Use
[scoped secret delivery](#secret-bindings) for supported consumers instead of
placing credentials in `docker.env`. Runner telemetry is disabled unless an
endpoint is explicitly configured, and host `OTEL_*` variables aren't
automatically forwarded. See [Docker agent tracing](telemetry.md#docker-agent-tracing)
for supported settings, provider fallback, and an example.

### Engine-Local Steps

Engine-local step types do not execute on a runner backend. They reject the `execution:` block with a schema error:
- Set steps (`type: set`)
- Wait steps (`type: wait`)
- Terminate steps (`type: terminate`)
- Human gates (`type: human_gate`)
- Questions steps (`type: questions`)
- Decision steps (`type: decision`)

### Execution Environment Documents

Execution profiles are resolved against environment documents defined in project or user configuration. See [Execution Environments](configuration.md#execution-environments) for details on document format, discovery rules, and resolution precedence.

## Secret Bindings

Secret bindings provide a secure, declarative way for workflow steps and MCP servers to request credentials without hardcoding secrets or relying on ambient environment variables.

Workflows declare logical secret references at the step or server level. An execution environment document (see [Execution Environments](configuration.md#execution-environments)) binds those logical names to credential sources and enforces consumer access rules.
The binding's optional `allow` list accepts `script`, `mcp`, and `agent`. For example,
`allow: [agent]` permits agent-scoped delivery while denying script and MCP consumers;
omitting `allow` permits all three, and `allow: []` denies all three.

### Use-Sites

#### 1. Executable Step Secrets (`execution.secrets`)

Script steps declare secret references in the `execution.secrets` list:

```yaml
agents:
  - name: deploy_package
    type: script
    execution:
      profile: shell
      secrets:
        - ref: deploy_token
          scope: script
          delivery:
            env: DEPLOY_API_TOKEN
    command: python
    args: ["scripts/deploy.py"]
    routes:
      - to: $end
```

#### 2. MCP Server Secrets (`runtime.mcp_servers.<name>.secrets`)

Workflow-declared MCP servers configure secrets under `secrets`:

```yaml
workflow:
  name: mcp-workflow
  entry_point: run_query
  runtime:
    mcp_servers:
      remote_api:
        type: http
        url: https://api.example.com/mcp
        secrets:
          - ref: service_token
            scope: mcp
            delivery:
              header: Authorization
```

### Secret Reference Fields

Each secret reference in `secrets:` contains:

| Field | Type | Description |
|-------|------|-------------|
| `ref` | string (required) | Logical secret name matching `[A-Za-z0-9_.-]+`. Must match a binding in the resolved environment document. |
| `scope` | string (required) | Target consumer scope: `script`, `mcp`, or remote-only `agent`. |
| `delivery` | object (required) | Delivery mechanism. Exactly one of `env` or `header` must be set. |

### Delivery Targets (`delivery`)

- **`env`**: Injects the secret value into an environment variable for the script subprocess or MCP server. Agent-scoped `delivery.env` reaches only the spawn environment of stdio MCP processes inside the remote realm per call (via `env_overlay`), never the model SDK environment. Must be a valid shell identifier (`[A-Za-z_][A-Za-z0-9_]*`).
- **`header`**: Injects the secret value as an HTTP request header. Header delivery applies only to HTTP/SSE MCP servers; it is rejected on script steps and stdio MCP servers. Header names must follow RFC 9110 token rules (`[!#$%&'*+\-.^_`|~0-9A-Za-z]+`). Prefer `delivery.header` for remote authentication.

MCP transport and delivery support is based on the effective providers of the agents that can consume the workflow's declared servers. Per-agent `provider:` overrides take precedence over the workflow default.

| Provider | stdio | HTTP/SSE | stdio env | remote header | remote env |
|---|---|---|---|---|---|
| Copilot | Yes | Yes | Yes | Yes | Yes |
| Claude | Yes | No (rejected before run) | Yes | n/a | n/a |
| OpenAI | Yes | No (rejected before run) | Yes | n/a | n/a |
| Claude Agent SDK | Yes | Yes | Yes | Yes | No (config shape accepts only url/headers) |
| Hermes | No MCP | No MCP | n/a | n/a | n/a |
| ACA | Forwarded to runner | Forwarded to runner | per inner-runner contract | per inner-runner contract | per inner-runner contract |

Remote servers used by an effective Claude or OpenAI consumer are rejected by both `conductor validate` and manifest compilation; they are never silently passed through. Direct `type: mcp` steps are a separate, provider-independent path and support stdio only, so they are not counted as provider MCP consumers.

### Scope and Validation Rules

1. **Scope Requirements**:
   - `scope: script` is required for script steps.
   - `scope: mcp` is used for MCP-server delivery outside agent realms.
   - `scope: agent` is allowed on agent steps using remote Docker or ACA profiles and on stdio MCP servers when all consuming agents use remote realms. It requires `delivery.env` and either a declared stdio MCP server or an enabled MCP plugin that may provide one (`tools: []` cannot consume either). Static validation does not fetch or inspect plugin contents; a plugin that supplies no stdio server leaves the runner to reject the undeliverable overlay. Without any possible consumer, explicit validation and manifest compilation fail before runner contact. The variable reaches the spawn environment of in-realm stdio MCP processes per call, not the model SDK environment. A local agent inherits the control environment and does not support scoped agent delivery. Requesting agent-scope delivery on a local profile fails with:
     ```
     Agent step '<name>': local agent runtime inherits the control environment; scoped delivery for local agents is not built, use a remote execution profile or mcp/script scope.
     ```
     Bare validation warns to rerun with `--environment` when placement cannot be checked.
   - **Reserved-Name Rule**: Agent-scoped delivery names cannot collide with model provider credentials. Using any of the reserved names (`base_url`, `api_key`, `bearer_token`, `github_token`, `GITHUB_TOKEN`, `GH_TOKEN`, `COPILOT_GITHUB_TOKEN`, `COPILOT_PROVIDER_API_KEY`, `COPILOT_PROVIDER_BEARER_TOKEN`, `OPENAI_API_KEY`, or `ANTHROPIC_API_KEY`, checked case-insensitively) fails validation with:
     ```
     Agent-scope delivery.env '<name>' is reserved for provider credentials; choose a different MCP process environment variable.
     ```
     Remote realms support `copilot`, `openai`, and `claude` as inner providers; other providers require a separate implementation.
2. **Delivery Collisions**:
   - Literal `env` and secret `env` delivery names within the same consumer must be unique.
   - Literal `headers` and secret `header` delivery names within the same consumer must be unique (case-insensitive).
   - Agent `env_overlay` must not overwrite literal or secret-bound environment variables on any receiving stdio MCP server. The same MCP credential variable name on separate servers is allowed when it does not collide with the overlay.
3. **Redaction**:
   - Registered secret values are automatically sanitized across event streams, checkpoints, terminal records, and CLI output displays.

### End-to-End Example

Given an environment document `.conductor/environments/prod.yaml`:

```yaml
default: shell
profiles:
  shell:
    backend: local

secrets:
  service_key:
    source:
      env: PROD_SERVICE_KEY
    allow: [script]
```

A workflow file consuming the secret:

```yaml
workflow:
  name: secrets-demo
  entry_point: query_service

agents:
  - name: query_service
    type: script
    execution:
      secrets:
        - ref: service_key
          scope: script
          delivery:
            env: API_KEY
    command: python
    args: ["-c", "import os; print('Key present:', bool(os.environ.get('API_KEY')) )"]
    routes:
      - to: $end
```

Run with:

```bash
PROD_SERVICE_KEY=secret-value conductor run workflow.yaml --environment prod
```

## External File References

**Breaking change:** as of this release, `!file` always returns a file's content verbatim as a
string. It no longer sniffs the content to decide whether to return structured data. If you were
relying on `!file` to load a YAML dict or list (an output schema, a tool list, a nested config
file), switch that reference to `!yamlfile`, which explicitly parses the file as YAML. A `!file`
include that only ever held plain text (a prompt, a system prompt, a description) needs no
change.

The `!file` and `!yamlfile` YAML tags let you reference external files from any YAML field value. The file content is transparently inlined during loading, keeping workflow files concise and enabling reuse of prompts, schemas, and configuration across workflows.

### Syntax

Use the `!file` tag followed by a file path:

```yaml
field_name: !file path/to/file
```

The tag can be used on any scalar YAML value — string fields, output schemas, tool lists, or any other field.

### Text Includes (`!file`)

`!file` reads the referenced file and always returns its content verbatim as a string. Use it for `prompt` and `system_prompt` files, and for any other field that expects text:

```yaml
agents:
  - name: reviewer
    model: gpt-4
    system_prompt: !file prompts/system.md
    prompt: !file prompts/review.md
    routes:
      - to: $end
```

`!file` does not parse nested `!file`/`!yamlfile` tags inside the included file; the content is returned exactly as read. Because `!file` never sniffs the file's structure, a prompt written in Markdown whose prose happens to parse as YAML (a line ending in `:` followed by a `- ` bulleted list, for example) still loads as a string, and its type can never silently depend on what the prose happens to contain.

### Structured Includes (`!yamlfile`)

`!yamlfile` reads the referenced file and parses it as YAML, returning a dict or list (or a scalar, if that's genuinely all the file contains). Use it for output schemas, tool lists, and any other field that expects structured configuration:

```yaml
agents:
  - name: analyzer
    model: gpt-4
    prompt: !file prompts/analyze.md
    output: !yamlfile schemas/analysis-output.yaml
    routes:
      - to: $end
```

If the referenced file is not valid YAML, `!yamlfile` raises a `ConfigurationError` naming the file and the parse error, rather than silently falling back to a string:

```
ConfigurationError: '/absolute/path/schemas/analysis-output.yaml' is not valid YAML: ...
  Suggestion: Use !file instead of !yamlfile if this file is meant to be loaded as plain text.
```

`!yamlfile` parses nested `!file`/`!yamlfile` tags inside the included file, each resolving relative to its own file's directory. It supports the same path resolution, environment variable resolution, and Jinja include search root as a `!file` tag.

### Path Resolution

File paths are resolved **relative to the directory containing the YAML file** that uses the `!file` tag, not relative to the current working directory.

```
project/
├── workflows/
│   └── review.yaml        # prompt: !file ../prompts/review.md
├── prompts/
│   └── review.md           # ← resolved relative to workflows/
└── schemas/
    └── output.yaml
```

When using `load_string()` programmatically:
- If `source_path` is provided, paths resolve relative to `source_path.parent`
- If `source_path` is not provided, paths resolve relative to the current working directory

### Usage Examples

#### Prompt from a Markdown File

Keep long prompts in separate Markdown files for easier editing:

```yaml
# workflow.yaml
agents:
  - name: reviewer
    model: gpt-4
    prompt: !file prompts/review-prompt.md
    routes:
      - to: $end
```

```markdown
# prompts/review-prompt.md
You are a code review expert.

Please analyze the following code and provide:
- A summary of what the code does
- Any bugs or issues found
- Suggestions for improvement
```

#### Structured Output Schema from YAML

Extract output schemas into reusable files:

```yaml
# workflow.yaml
agents:
  - name: analyzer
    model: gpt-4
    prompt: "Analyze the input data"
    output: !yamlfile schemas/analysis-output.yaml
    routes:
      - to: $end
```

```yaml
# schemas/analysis-output.yaml
summary:
  type: string
  description: A brief summary of the analysis
score:
  type: number
  description: A confidence score from 1 to 10
```

#### Tool List from External File

Share tool configurations across agents:

```yaml
# workflow.yaml
agents:
  - name: researcher
    model: gpt-4
    prompt: "Research the topic"
    tools: !yamlfile tools/research-tools.yaml
    routes:
      - to: $end
```

```yaml
# tools/research-tools.yaml
- web_search
- arxiv_search
- calculator
```

#### Nested Inclusion

A `!yamlfile` include can itself contain `!file`/`!yamlfile` tags. Each nested reference resolves relative to its own file's directory:

```yaml
# workflow.yaml
agents:
  - name: agent1
    model: gpt-4
    prompt: "Hello"
    output: !yamlfile schemas/nested.yaml
    routes:
      - to: $end
```

```yaml
# schemas/nested.yaml
summary:
  type: string
  description: !file ../descriptions/summary-desc.md
```

```markdown
# descriptions/summary-desc.md
A comprehensive summary of the analysis results.
```

### Jinja Includes in Prompt Files

When a prompt or system_prompt is loaded via `!file`, the directory of that file becomes the search root for Jinja template loading. This allows statements like `{% include "_shared.md" %}`, `{% import "_macros.md" as m %}`, and `{% extends "_base.md" %}` to resolve relative to the prompt file's directory rather than the workflow's directory or the current working directory.

Only `prompt`/`system_prompt` loaded via `!file` support this behavior. Other fields that use `!file`/`!yamlfile` (such as command, stdin, value, schemas, or tool lists) don't have include loader support. Inline prompts defined as plain strings don't support loader-dependent Jinja tags. If you attempt to use them inline, the system raises a template rendering error suggesting you switch to a file-backed prompt:

```
Template rendering failed: loader-dependent Jinja constructs ({% include %}, {% import %}, {% extends %}) require a file-backed prompt via prompt: !file ...
```

If an include file is missing, the error identifies the missing template name and the searched directory:

```
Template not found: '<name>'. Searched in: <dir>
```

Note: Prompts for `human_gate` steps loaded via `!file` also support these include features because they use the same shared renderer.

#### Environment Variables in Partials

Included, imported, and base template files go through the same environment variable resolution (`${VAR}` / `${VAR:-default}`) as the root prompt file, applied when Jinja loads each partial at render time. An unset **required** variable (no default) inside a partial fails the run with the standard configuration error:

```
ConfigurationError: Required environment variable 'X' is not set
  💡 Suggestion: Set the environment variable 'X' or provide a default value using the syntax: ${X:-default_value}
```

#### Missing Prompt Source File

The prompt file must still exist when the workflow runs — relative includes resolve against its directory. If the file was deleted or became inaccessible after the workflow was loaded, rendering fails immediately with an explicit error instead of silently treating the prompt as inline:

```
TemplateError: File-backed prompt source is no longer available: '<path>' (loaded via !file).
  💡 Suggestion: Restore the prompt file or fix the !file reference — relative Jinja includes/imports/extends resolve against that file's directory.
```

#### Example

A workflow using a file-backed prompt:

```yaml
# workflow.yaml
workflow:
  name: review-workflow
  description: A workflow that uses Jinja includes in its prompt
  entry_point: reviewer

agents:
  - name: reviewer
    model: gpt-4
    prompt: !file prompts/review.md.jinja
    routes:
      - to: $end
```

The prompt file referencing a partial file:

```markdown
# prompts/review.md.jinja
You are a code review assistant.

{% include "_checklist.md.jinja" %}

Please review the provided code according to the checklist.
```

The partial file:

```markdown
# prompts/_checklist.md.jinja
Check for:
1. Proper error handling
2. Clear variable names
```

During validation, `conductor validate` doesn't scan inside included files to check template references. It only verifies that the direct `!file` targets exist.

### Environment Variables

Environment variable references (`${VAR}` or `${VAR:-default}`) inside included files are resolved after inclusion, during the standard environment variable resolution pass. This means you can use env vars in external files just as you would inline:

```markdown
# prompts/greeting.md
Hello ${USER_NAME:-User}, welcome to the system.
```

### Error Handling

#### Missing Files

If a referenced file does not exist, a `ConfigurationError` is raised with the file path and a suggestion:

```
ConfigurationError: File not found: 'prompts/missing.md' (resolved to '/absolute/path/prompts/missing.md')
  💡 Suggestion: Check the file path is correct relative to the workflow file directory.
```

#### Circular References

`!file` never recurses into the files it reads, so it cannot form a cycle. If `!yamlfile` tags form a cycle (e.g., file A includes file B which includes file A), a `ConfigurationError` is raised:

```
ConfigurationError: Circular file reference detected: 'a.yaml'
  File inclusion chain: /path/main.yaml → /path/a.yaml → /path/b.yaml → /path/a.yaml
  💡 Suggestion: Remove the circular !file reference.
```

#### Encoding Errors

Only UTF-8 text files are supported. Non-UTF-8 files produce a `ConfigurationError` with encoding guidance.

### Limitations

- **UTF-8 only** — Only UTF-8 encoded text files are supported
- **No glob patterns** — Wildcards like `!file prompts/*.md` are not supported
- **No URLs** — Remote references like `!file https://...` are not supported
- **No conditional includes** — File references cannot be parameterized or conditional
- **No caching** — Each `!file` reference reads the file independently
- **Jinja includes search root**: Relative template includes (`{% include %}`, etc.) resolve only against the prompt file's own directory, with no fallback to the workflow directory or current working directory.

## Run Bundles

The `workflow.bundle` block declares static asset files and extra authorized filesystem roots for run bundle packaging.

A run bundle collects the statically knowable file closure needed by Docker or
retained local execution. It includes referenced files (`!file` and
`!yamlfile`), Jinja2 template partials, sub-workflows, selected skills and
plugins, and declared assets.

```yaml
workflow:
  name: deployment-pipeline
  entry_point: build

  bundle:
    assets:
      - "scripts/*.sh"
      - ".github/workflows/deploy.yml"
    additional_roots:
      - "../shared-configs"
```

### Schema Fields

| Field | Type | Default | Description |
|-------|------|---------|-------------|
| `assets` | `list[str]` | `[]` | Glob patterns or relative paths to files that should be packaged in the bundle. Anchored to the workflow directory. |
| `additional_roots` | `list[str]` | `[]` | Extra filesystem root directories authorized for file collection. |

### Asset Paths and Glob Semantics

* **Relative Paths Only:** Every entry in `assets` must be a relative path anchored to the directory containing the workflow file. Absolute paths (POSIX `/` or Windows drive paths) and paths starting with `~` are rejected with schema validation errors.
* **Hidden Files and Directories:** Asset patterns use glob expansion with `include_hidden=False`. Standard wildcards like `*` or `scripts/*` ignore hidden files and directories. To match hidden paths, specify the dot prefix explicitly, such as `.github/**`.

### Additional Roots

By default, file collection is strictly confined to the workflow file's directory and pre-authorized cache locations (registry cache, plugin checkouts, and installed skills).

If your workflow references external files or sub-workflows residing in parent or sibling directories (for example, `!file ../shared/prompt.md`), declare those directories in `additional_roots`. Entries in `additional_roots` may be relative paths or absolute paths.

An additional root authorizes collection from that location. It doesn't
include every file under the root; files must still be selected as
dependencies or assets.

### Bundle Errors and Remedies

When building a bundle or validating a closure, Conductor enforces static completeness and security boundaries:

#### Dynamic Jinja Includes

Jinja2 template includes inside file-backed prompt templates must resolve to static paths during collection. Dynamic expressions such as `{% include template_name %}` cannot be resolved statically and trigger `BundleDynamicTemplateError`.

* **Remedy:** Replace dynamic template variables with literal template path strings, or provide a static list of candidates:

```jinja2
{# Avoid dynamic template variables #}
{% include selected_prompt %}

{# Use literal includes or static candidate lists instead #}
{% include "prompts/fallback.md" %}
{% include ["prompts/custom.md", "prompts/default.md"] ignore missing %}
```

#### Root Escapes

If an included file, sub-workflow, or asset references a path outside the workflow directory and pre-authorized caches without authorization, collection fails with `BundleRootEscapeError` or `BundleSymlinkEscapeError`.

* **Remedy:** Declare the external directory in `workflow.bundle.additional_roots`:

```yaml
workflow:
  bundle:
    additional_roots:
      - "../shared-prompts"
```

### Runtime Execution Note

`conductor bundle build` and `conductor validate --environment` use this
block. `run` and `resume` also collect a bundle for Docker and for actual
retained local file consumers. Ordinary local execution without retained
persistence keeps its existing host-local behavior.

## Complete Example

```yaml
workflow:
  name: code-review
  description: Multi-stage code review with parallel validation
  entry_point: analyzer

  limits:
    max_iterations: 20
    timeout_seconds: 600

  context_mode: accumulate

input:
  code:
    type: string
    required: true
  language:
    type: string
    required: true

tools:
  - static_analyzer

agents:
  - name: analyzer
    model: claude-sonnet-4.5
    prompt: |
      Analyze this {{ workflow.input.language }} code for issues:
      {{ workflow.input.code }}
    output:
      issues:
        type: array
    routes:
      - to: parallel_validators

parallel:
  - name: parallel_validators
    agents:
      - security_check
      - performance_check
      - style_check
    failure_mode: continue_on_error
    routes:
      - to: summarizer

agents:
  - name: security_check
    prompt: "Check for security vulnerabilities: {{ analyzer.output.issues }}"
    output:
      security_issues:
        type: array

  - name: performance_check
    prompt: "Check for performance issues: {{ analyzer.output.issues }}"
    output:
      performance_issues:
        type: array

  - name: style_check
    prompt: "Check for style violations: {{ analyzer.output.issues }}"
    output:
      style_issues:
        type: array

  - name: summarizer
    prompt: |
      Summarize findings:
      Security: {{ parallel_validators.outputs.security_check.security_issues }}
      Performance: {{ parallel_validators.outputs.performance_check.performance_issues }}
      Style: {{ parallel_validators.outputs.style_check.style_issues }}
    output:
      summary:
        type: string
    routes:
      - to: $end

output:
  summary: "{{ summarizer.output.summary }}"
  all_issues: "{{ analyzer.output.issues }}"
```

## Workspace Lifecycle

Workflows can retain workspace files across steps and resumptions with the
local, Docker or Kubernetes backend. Retained local execution uses a mutable copy of the
selected run bundle, not the source files or the bundle cache.

### Configuration (`workflow.workspace`)

Declare the `workspace:` block under the top-level `workflow:` section:

```yaml
workflow:
  name: containerized-ci
  workspace:
    mode: shared           # shared (default) | isolated (reserved)
    persistence: on-failure # ephemeral (default) | durable | on-failure
```

#### Fields and Defaults

* **`mode`** (default `shared`): Steps share one workspace per backend realm.
  Local, Docker and Kubernetes don't share a filesystem. `isolated` is reserved.
* **`persistence`** (default `ephemeral`): Defines retention when the workflow concludes:
  * `ephemeral`: Retained local execution is disabled. Local steps keep their
    existing host-local behavior; Docker and Kubernetes clean up ephemeral workspaces.
  * `durable`: The workspace is retained after the run finishes, whether it succeeds, fails, or is cancelled.
  * `on-failure`: The workspace is retained if the workflow fails or is cancelled. If the workflow completes cleanly (including intentional exits via `type: terminate` with `status: success` or `status: failed`), the workspace is removed.

Kubernetes scripts in the root workflow and its children share one persistent
volume claim (PVC) per run. `ReadWriteOnce` places script Pods on the same
node as the workspace Pod. `ReadWriteMany` doesn't impose that restriction.
On resume, Conductor checks the retained claim's identity and ownership
and verifies the staged workspace before running scripts. If ownership is
uncertain, it refuses to proceed. Unconfirmed cleanup can leave resources
in the cluster. Deleting a PVC doesn't guarantee physical data deletion.
See the [operator guide](design/kubernetes-backend.md) for recovery steps.

Local retention requires an actual local script, agent, or direct MCP file
consumer. The copied tree is shared by participating local steps, but it isn't
a sandbox and changes aren't copied back to the source. Removal or reuse also
requires confirmed runtime release; uncertain cleanup leaves the tree in
place. See [local retained workspaces](design/local-retained-workspace.md)
for paths, provider requirements, cleanup, and resume restrictions. The
[example](../examples/local-retained-workspace.yaml) demonstrates two script
steps using the same copied tree.

For Docker direct MCP, retention applies to workspace files rather than
preserving reusable server connections. Conductor attempts to close the
server owners before finalizing the lease; an unconfirmed owner may still
be running.
The client closes before its container is removed by ID. A resumed run opens a
new connection on the retained volume; it does not resume a server process or
coordinate independent controllers using the same Docker workspace.
See the [Docker backend recovery guidance](design/docker-backend.md#orphaned-resource-cleanup).

#### Sub-workflow Inheritance

Workspace persistence is a run-global policy. Root workflows set the policy, and all sub-workflows automatically inherit it. If a sub-workflow declares its own `workspace:` block, Conductor rejects the workflow at validation time with a schema error. Sub-workflows cannot override the root retention policy.

### Restart Policy (`restart:`)

When resuming a workflow that failed mid-step, Conductor uses the `restart:`
policy to decide how to handle the recorded interrupted step. Its status is
unknown, so rerunning it can repeat side effects. A checkpoint without
`interrupted_step` uses `current_agent` as a heuristic, not proof that the
step was running.

#### Configuration Positions

Configure restart policy globally under `workflow.defaults.restart`, or override it on individual step definitions:

```yaml
# Global default
workflow:
  name: deploy-pipeline
  defaults:
    restart:
      mode: rerun

# Per-step override
agents:
  - name: publish_release
    type: script
    restart:
      mode: fail
    command: ./scripts/publish.sh
```

#### Semantics

* **`rerun`** (default): If the step was interrupted mid-execution, re-run it from the beginning upon resume.
* **`fail`**: If the step was interrupted mid-execution, fail immediately upon resume. Use this for non-idempotent steps, such as deploying artifacts or firing external webhooks.
* **`reuse`**: Reserved for future step-level caching and output reuse.

If Conductor loses confirmation after dispatching a Kubernetes command,
it reports an unknown outcome rather than retrying automatically. For
example, a publish command may already have uploaded an artifact. Check
the destination before an explicit `resume`: `rerun` can publish it again.
Set `restart.mode: fail` to prevent rerunning the interrupted step on resume.

#### Step Groups

For parallel groups and for-each groups, `restart:` applies to the whole group. If execution stopped while any member was running, resuming the workflow re-runs all items in the group from the beginning. Partial group re-execution is deferred.

Periodic checkpoints behave differently from failure checkpoints. Because periodic checkpoints trigger at clean step boundaries where prior outputs are committed, resumption starts at the next pending step. The `restart:` policy governs steps that were interrupted midway during a failure.

### Reserved Modes and Validation Errors

Conductor enforces fail-closed validation for features reserved for future releases:

1. **Reserved `mode: isolated`**: Setting `workflow.workspace.mode: isolated` raises a validation error stating that isolated workspaces are reserved for future sandbox isolation.
2. **Reserved `restart.mode: reuse`**: Setting `restart.mode: reuse` raises a validation error stating that reuse restart mode is reserved for future step output reuse.
3. **Unsupported retained consumer**: A retained local agent requires a
   provider that supports managed local execution and a working directory.
   External Copilot runtimes aren't supported for this mode.

## See Also

- [Parallel Execution Guide](./parallel-execution.md) - Detailed parallel execution patterns
- [ACA Provider](./providers/aca.md) - Experimental Azure Container Apps sandbox provider (`sandbox:` block, `runtime.provider: {name: aca}`)
- [Examples](../examples/) - Complete workflow examples
- [README](../README.md) - Getting started and CLI reference
