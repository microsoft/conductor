# Conductor Examples

This directory contains example workflow files demonstrating various features of Conductor.

## Quick Start Examples

### simple-qa.yaml

A minimal workflow with a single agent that answers questions. Demonstrates:
- Basic workflow structure
- Input parameters
- Output schema validation
- Simple routing to `$end`

```bash
conductor run examples/simple-qa.yaml --input question="What is Python?"
```


### agent-failure-routing.yaml

Falls back to a second provider when an agent fails. Demonstrates:
- `on_failure: {to: ...}` on a sequential agent
- Reading `analyzer.error.kind` and `analyzer.error.message` in the handler
- A workflow output guarded for either successful path

```bash
conductor run examples/agent-failure-routing.yaml --input topic="Rust async runtimes"
```


## Apple Foundation Models (experimental)

These workflows [require native Apple Silicon, macOS 27+, Apple Intelligence and
the matching helper](../docs/providers/apple.md) to run. `conductor validate`
does not need a Mac.

| Example | What runs |
|---|---|
| [apple-classifier.yaml](apple-classifier.yaml) | Local two-flag classifier. `set` sends ambiguous cases to review. No MCP or cloud provider. |
| [apple-mixed.yaml](apple-mixed.yaml) | Local categorization, then a **cloud** Copilot call using only the category in its prompt. Requires Copilot authentication. |
| [apple-mcp.yaml](apple-mcp.yaml) | One allowlisted stdio clock tool, then a tool-free agent. Install `mcp-server-time` separately and put it on `PATH`. |

```bash
conductor run examples/apple-classifier.yaml --input message="Export crashes. Please add PDF support too."
conductor run examples/apple-mixed.yaml --input message="I cannot sign in."
uv tool install mcp-server-time
conductor run examples/apple-mcp.yaml
```

## Parallel Execution Examples

### for-each-simple.yaml

Dynamic parallel processing with for-each groups. Demonstrates:
- For-each group definition
- Processing variable-length arrays
- Loop variable access (`{{ item }}`, `{{ _index }}`)
- Aggregating parallel outputs

```bash
conductor run examples/for-each-simple.yaml --input items='["apple", "banana", "cherry"]'
```

### parallel-research.yaml

Parallel research from multiple sources. Demonstrates:
- Static parallel groups
- Multiple specialized research agents
- Result aggregation from parallel outputs

```bash
conductor run examples/parallel-research.yaml --input topic="Renewable energy"
```

### parallel-validation.yaml

Parallel code validation checks. Demonstrates:
- Static parallel groups for concurrent validation
- Multiple validation agents (security, performance, style)
- Failure mode configuration

```bash
conductor run examples/parallel-validation.yaml --input code="def hello(): print('world')"
```

## Set Step Examples

### set-step.yaml

Derive named values from Jinja2 expressions without spending an LLM call. Demonstrates:

- Single `value:` binding (scalar output accessible as `step.output`)
- Multi `values:` binding (dict output accessible as `step.output.<key>`)
- Conditional routing on a derived boolean (`when: "{{ output.is_breaking }}"`)
- Combining derived values with downstream script-step consumers

```bash
# Breaking-change branch
conductor run examples/set-step.yaml \
  --input org=microsoft --input repo=conductor --input severity=high

# Safe-change branch with a custom model
conductor run examples/set-step.yaml \
  --input org=acme --input repo=widget --input severity=low \
  --input model=claude-haiku-4.5
```

## Decision Step Examples

### decision-triage.yaml

Classify a ticket with a Copilot decision model and route on calibrated
probabilities. Demonstrates:

- `type: decision` with boolean, choice, and score questions
- Threshold routing on `output.urgent.probability`
- A guarded fallback agent for any `ok: false` outcome (for example a runtime
  without the `DECISIONS_API` flag enabled)
- An explicit Copilot root provider, which decision steps require

```bash
conductor run examples/decision-triage.yaml \
  --input title="Checkout returns 500" \
  --input body="Every customer gets an error when paying since 09:00."
```

To classify many contexts, use a decision step as a `for_each` inline agent;
see [Decision Steps: batching](../docs/workflow-syntax.md#decision-steps).

## MCP Step Examples

### mcp-step.yaml

Call an MCP server tool directly without an LLM. Demonstrates:

- `type: mcp` step executing a tool on a configured stdio MCP server
- Passing Jinja2-templated arguments to the tool
- Capturing the result envelope (`content`, `structured`, `is_error`) in context
- Routing conditionally on `output.is_error` to handle tool errors
- Zero LLM tokens spent on tool execution

```bash
conductor run examples/mcp-step.yaml
```

## Execution Profiles

### execution-profiles.yaml

Demonstrates execution profile defaults and per-step overrides with an execution environment document. Demonstrates:
- Setting a workflow-wide default execution profile via `workflow.defaults.execution.profile`
- Overriding the profile on individual steps via `execution.profile`
- Resolving logical profile names against an execution environment document (`examples/.conductor/environments/demo.yaml`)
- Provider-free script steps executing on the resolved runner backend

```bash
# Validate against the demo environment
conductor validate examples/execution-profiles.yaml --environment demo

# Run with the demo environment
conductor run examples/execution-profiles.yaml --environment demo
```

### docker-script.yaml

Demonstrates containerized script step execution on the Docker runner backend. Demonstrates:
- Executing script steps inside short-lived containers
- Sharing workspace state across steps via the run-scoped `/workspace` volume
- Accessing staged bundle closure files under `/workspace/main/`
- Resolving Docker execution profile settings from `examples/.conductor/environments/docker-demo.yaml`

```bash
# Validate against the docker-demo environment
conductor validate examples/docker-script.yaml --environment docker-demo

# Run the workflow inside Docker containers (requires Docker daemon)
conductor run examples/docker-script.yaml --environment docker-demo
```

- [docker-workspace-retention.yaml](docker-workspace-retention.yaml) demonstrates Docker workspace retention on failure with a pinned image digest and restart policy.

### docker-agent-realm.yaml

Demonstrates running an agent step inside an isolated Docker runner container using an execution profile. Demonstrates:
- Executing an agent inside a long-lived runner container
- Colocating the agent loop, stdio MCP processes, and workspace state
- Pinned `runner_image` reference by digest in `examples/.conductor/environments/docker-agent.yaml`
- Communication over the internal bridge without publishing container ports to the host

```bash
# Validate against the docker-agent environment
conductor validate examples/docker-agent-realm.yaml --environment examples/.conductor/environments/docker-agent.yaml

# Bare validation checks profile placement against discovered environments
conductor validate examples/docker-agent-realm.yaml
```

### aca-profile.yaml

Demonstrates running an agent step inside an Azure Container Apps (ACA) dynamic session sandbox using an execution profile. Demonstrates:
- Decoupling the model provider (`copilot`) from the execution backend (`aca`)
- Configuring ACA pool connection and session parameters in an environment profile
- Sequential session reuse based on `identifier_scope: agent`
- Running agents without requiring bundle staging on the host

```bash
# Validate against the docker-agent environment
conductor validate examples/aca-profile.yaml --environment examples/.conductor/environments/docker-agent.yaml

# Bare validation checks profile references
conductor validate examples/aca-profile.yaml
```

## Run Bundles

### run-bundle.yaml

Demonstrates content-addressed run bundle packaging for workflow dependencies. Demonstrates:
- Declaring static asset files under `workflow.bundle.assets`
- External file inclusions via `!file`
- Inspecting the offline bundle closure with `conductor validate --environment demo`
- Building and storing the content-addressed bundle with `conductor bundle build --environment demo`
- Provider-free execution with set and script steps

```bash
# Build the run bundle
conductor bundle build examples/run-bundle.yaml --environment demo

# Validate and view the bundle closure report
conductor validate examples/run-bundle.yaml --environment demo

# Run the workflow
conductor run examples/run-bundle.yaml --environment demo
```

## Secret Bindings

### secret-bindings.yaml

Demonstrates declarative secret bindings delivered to a script step. Demonstrates:
- Requesting a logical secret reference on a step via `execution.secrets`
- Mapping the logical secret to a host environment variable in an execution environment document (`examples/.conductor/environments/secrets-demo.yaml`)
- Delivering the secret into the subprocess environment safely
- Verifying secret delivery in a provider-free script step without exposing the secret value

```bash
# Validate against the secrets-demo environment
conductor validate examples/secret-bindings.yaml --environment secrets-demo

# Run with the secrets-demo environment (requires DEMO_SECRET)
DEMO_SECRET="my-secret-token" conductor run examples/secret-bindings.yaml --environment secrets-demo
```

## Human-in-the-Loop Examples

### design-review.yaml

An iterative design workflow with human approval. Demonstrates:
- Multiple agents with conditional routing
- Loop-back patterns for refinement
- Human gates for approval decisions
- Context accumulation between iterations
- Safety limits (max_iterations, timeout)

```bash
# Interactive mode
conductor run examples/design-review.yaml --input requirement="Build a REST API"

# Automation mode (auto-approves)
conductor run examples/design-review.yaml --input requirement="Build a REST API" --skip-gates
```

## Explicit Termination

### terminate.yaml

A workflow with multiple legitimate end states beyond "the last agent finished," using `type: terminate` steps to surface each outcome distinctly. Demonstrates:

- `status: success` — early-exit when there's nothing to do (CLI exit 0, dashboard ✅)
- `status: failed` — refuse-to-run on unsafe input (CLI exit 1, dashboard ❌, emits `workflow_failed` with `is_explicit: true` and `error_type: WorkflowTerminated`)
- Pass-through normal pipeline for the "do the work" path
- Optional `output_template:` that replaces the workflow-level `output:` for a termination path

```bash
# Success path — soft no-op, exit 0
conductor run examples/terminate.yaml --input document_state=current

# Failure path — hard refusal, exit 1 with structured reason
conductor run examples/terminate.yaml --input document_state=unsafe

# Normal pipeline (no terminate hit)
conductor run examples/terminate.yaml --input document_state=stale
```

CI / dashboard / notification tooling can read `is_explicit: true` from the JSONL event log to distinguish an intentional termination from a generic crash.

## Reasoning Effort

### reasoning-effort.yaml

A two-stage workflow that demonstrates configuring model reasoning / extended-thinking effort. Demonstrates:
- Workflow-wide default via `runtime.default_reasoning_effort`
- Per-agent override via `reasoning.effort` (wins over the default)
- Conditional routing on a structured boolean output
- The unified field translates to each provider's native API: `reasoning_effort` on the Copilot session, or extended `thinking` budget on Claude

```bash
conductor run examples/reasoning-effort.yaml \
  --input topic="how the Raft consensus algorithm handles leader election"
```

See [Reasoning Effort](../docs/configuration.md#reasoning-effort) for the per-provider translation, supported models, and validation rules.

## Context Tier

### context-tier.yaml

A two-stage workflow that demonstrates selecting a model's long-context (e.g. 1M-token) window. Demonstrates:
- Workflow-wide default via `runtime.default_context_tier`
- Per-agent override via `context_tier` (wins over the default)
- Composition with `reasoning.effort` — the two map to separate `create_session` kwargs
- Conditional routing on a structured boolean output

```bash
conductor run examples/context-tier.yaml \
  --input topic="root-causing a multi-service latency regression"
```

See [Context Tier](../docs/configuration.md#context-tier) for details. This is a Copilot-only capability.

## Copilot Fusion and Auto Routing

### copilot-fusion.yaml

A two-agent, tool-free workflow that lets the Copilot runtime route model calls. Demonstrates:
- Copilot Fusion via `runtime.default_model: fusion` with an explicit `runtime.default_fusion_tier: high`
- An agent that switches to `model: auto` with its own `auto_tier`, which replaces the workflow default
- Conservative cost reporting: Fusion tokens appear under `fusion` with an unknown cost unless `cost.pricing` names it

Prerequisites: the `copilot` provider with Copilot's own routing (not BYOK `base_url`), and a Copilot account and runtime with Fusion enabled. Fusion is experimental; running the example consumes Copilot quota.

```bash
conductor run examples/copilot-fusion.yaml \
  --input question="What trade-offs matter when choosing a consensus algorithm?"
```

See [Copilot Fusion and Auto Routing](../docs/configuration.md#copilot-fusion-and-auto-routing) for precedence, resume behavior and restrictions.

## OpenTelemetry Tracing

Enable tracing by setting an OTLP endpoint after installing the optional extra. The trace
contains provider-independent workflow, agent, and tool spans for every
provider. Native spans from `copilot`, `claude`, and `openai` are nested
within a single unified trace tree.

```bash
uv sync --extra telemetry
export OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:4318
export OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_SERVICE_NAME=conductor
conductor run examples/simple-qa.yaml --input question="What is OpenTelemetry?"
```

The HTTP protocol is what lets the Copilot CLI emit its native spans; with
the default gRPC protocol this recipe exports Conductor's orchestration
spans only.

No prompt or response content is exported by default. See
[OpenTelemetry Tracing](../docs/configuration.md#opentelemetry-tracing) before
setting `OTEL_INSTRUMENTATION_GENAI_CAPTURE_MESSAGE_CONTENT`.

## Output Validation

### validator.yaml

A code-review workflow that demonstrates the `validator:` block — a second LLM call that grades an agent's output against a rubric and re-runs the agent once with feedback when it fails. Demonstrates:
- A `validator.criteria` rubric checking for a real bug, actionable suggestions, and no fabricated names
- Optional `validator.model` (defaults to the primary agent's model)
- `max_retries: 1` (hard cap; `0` validates-and-reports without re-running)
- Validator cost appears as a separate `code_reviewer (validator)` usage row

```bash
conductor run examples/validator.yaml
conductor run examples/validator.yaml --input diff="$(git diff HEAD~1)"
```

See [Validator](../docs/workflow-syntax.md#validator) for the full field reference and behavior notes.

## Context Compaction

### compaction.yaml

Demonstrates automatic, client-side context compaction for `claude` and `openai` providers. A single research agent runs a long sequence of web searches through an MCP server; the large tool results accumulate in the message history within that one execution, and once the history crosses the calculated trigger threshold, older tool results and messages are compacted. (Loop-back iterations would not demonstrate this — provider history starts fresh on each execution.)

```bash
conductor run examples/compaction.yaml --input topic="vector databases"
```

## Multi-Agent Workflows

### research-assistant.yaml

A multi-agent research workflow with tools. Demonstrates:
- Multiple specialized agents
- Tool configuration at workflow and agent levels
- Explicit context mode
- Conditional routing based on coverage
- Complex output schemas

```bash
conductor run examples/research-assistant.yaml --input topic="AI in healthcare"

# With custom depth
conductor run examples/research-assistant.yaml --input topic="Quantum computing" --input depth="comprehensive"
```

### research-assistant-claude.yaml

The research assistant configured for Claude provider. Demonstrates:
- Claude provider with multi-agent workflow
- Model selection per agent

```bash
export ANTHROPIC_API_KEY=sk-ant-...
conductor run examples/research-assistant-claude.yaml --input topic="Machine learning"
```

### multi-provider-research.yaml

Research workflow demonstrating multi-provider patterns. Demonstrates:
- Provider configuration options
- Cross-provider workflow patterns

```bash
conductor run examples/multi-provider-research.yaml --input topic="Cloud computing"
```

### copilot-local-llm.yaml

Routes the Copilot SDK at a local / custom OpenAI-compatible endpoint
(Ollama, vLLM, LM Studio, Azure OpenAI, etc.) via structured
`runtime.provider` configuration. Demonstrates:
- Object form of `runtime.provider` (the bare-string `provider: copilot`
  shorthand still works)
- `type` / `wire_api` / `base_url` / `api_key` forwarded to the Copilot
  SDK's `create_session(provider=…)` parameter
- Secret hygiene via `${OPENAI_API_KEY:-ollama}` interpolation
- Azure OpenAI variant in a commented block

```bash
# Requires Ollama running on http://localhost:11434
conductor run examples/copilot-local-llm.yaml --input question="What is Python?"
```

See [Configuration → Custom Provider Routing](../docs/configuration.md#custom-provider-routing-ollama--vllm--azure-openai)
for env-var fallbacks, validator rules, and the security rationale.

### openai-compatible.yaml

Route the native `openai` provider at any OpenAI-compatible Chat Completions endpoint (Ollama, vLLM, OpenRouter, LM Studio, etc.). Demonstrates:
- Object form of `runtime.provider` for the `openai` provider
- `base_url` / `api_key` forwarded to the OpenAI client
- Secret hygiene via `${OPENAI_BASE_URL:-...}` and `${OPENAI_API_KEY:-...}` interpolation with placeholder defaults
- Commented alternates for OpenRouter, Ollama, and omniroute gateways

```bash
# Requires an OpenAI-compatible endpoint; defaults point at Ollama on localhost
conductor run examples/openai-compatible.yaml --input question="What is Python?"
```

See [Configuration → OpenAI-compatible Provider Routing](../docs/configuration.md#openai-compatible-provider-routing) for env-var fallbacks, validator rules, and the security rationale.

### claude-custom-endpoint.yaml

Route the Claude provider through a custom Anthropic-compatible endpoint or proxy. Demonstrates:
- Object form of `runtime.provider` for the `claude` provider
- `base_url` and `api_key` forwarded to the Anthropic client
- Secret hygiene via `${ANTHROPIC_API_KEY:-placeholder-key}` interpolation
- Bearer-token gateway variant (`auth_token`) shown in a commented block at the bottom of the file

```bash
# Requires ANTHROPIC_API_KEY (the bearer-token gateway variant is at the bottom of the example file)
conductor run examples/claude-custom-endpoint.yaml --input question="What is Python?"
```

See [Claude Provider](../docs/providers/claude-provider.md) for setup details.

## Step Types

### script-step.yaml

Script step with shell command, JSON output parsing, and `exit_code`-based routing.
Demonstrates:
- `type: script` agents (cross-platform shell command execution)
- Capturing stdout/stderr/exit_code
- Routing on `exit_code` (`when: "exit_code == 0"`)
- Passing script output to downstream LLM agents

```bash
conductor run examples/script-step.yaml
```

### mcp-step.yaml

Direct MCP step with tool execution and `is_error`-based routing. Demonstrates:
- `type: mcp` agents calling stdio MCP server tools directly
- Passing Jinja2-templated arguments to the tool
- Capturing structured content and error flags
- Routing on `is_error` (`when: "{{ output.is_error }}"`)
- Passing MCP step output to downstream steps

```bash
conductor run examples/mcp-step.yaml
```

### script-stdin.yaml

Hand a structured payload to a script step via **stdin** instead of
command-line `args` — the cross-platform-safe way to pass large or
structured data (no Windows ~32 KB command-line limit, no temp files). Demonstrates:
- `stdin:` as a Jinja2 string template piped to the child as UTF-8
- JSON handoff via the built-in `tojson` filter (`{{ x | tojson }}`)
- A script consuming an upstream agent's structured output (`json.load(sys.stdin)`)

```bash
conductor run examples/script-stdin.yaml --input topic="error handling"
```

### wait-step.yaml

Polling pattern with a wait step and a routing loop-back. Demonstrates:
- `type: wait` agents (pure `asyncio.sleep`, cross-platform — no shell `sleep` dependency)
- Templated `duration` (`"{{ workflow.input.poll_interval_seconds }}s"`)
- Loop-back from wait → script for polling
- `reason` field surfaced in the dashboard

```bash
conductor run examples/wait-step.yaml \
  --input poll_interval_seconds=2 --input max_attempts=3
```

### wait-smoke.yaml

Minimal wait-only workflow — no LLM, no scripts, no provider required.
Useful as a smoke test for installation, dashboard rendering, and
interrupt/timeout behavior. Three sequential wait steps demonstrate
the three duration syntaxes (suffixed string, templated, plain numeric).

```bash
conductor run examples/wait-smoke.yaml

# Watch wait nodes animate in the dashboard:
conductor run examples/wait-smoke.yaml --web

# Trigger the workflow timeout cancelling an in-flight wait:
conductor run examples/wait-smoke.yaml --input middle_duration_ms=30000
```

### human-gate-timeout.yaml

A `human_gate` and a `questions` step that fall back to author-declared
choices when nobody answers in time. No provider required. Attended by
default: the timeout is templated from an input whose default is empty.
Demonstrates:
- `timeout.after` / `timeout.choose` on a gate, with `additional_input` for
  an option that asks for feedback
- `choose: recommended` on questions with explicit defaults
- `resolved_by: timeout` provenance in the step outputs

```bash
conductor run examples/human-gate-timeout.yaml
conductor run examples/human-gate-timeout.yaml --input gate_timeout=20s
conductor run examples/human-gate-timeout.yaml --web --input gate_timeout=2m
```

## Planning and Implementation

### plan.yaml

A comprehensive design and implementation planning workflow. Demonstrates:
- Architect agent for creating solution designs with implementation plans
- Reviewer agent for quality assessment of design and actionability
- Loop-back pattern until quality threshold is met (score >= 85)
- Structured output following design document and implementation plan templates
- MCP server integration (web-search, context7) for research
- Traceability between requirements and implementation tasks

```bash
conductor run examples/plan.yaml --input purpose="Build a user authentication system with OAuth2"

# Resume from existing plan
conductor run examples/plan.yaml --input purpose="..." --input existing_plan="path/to/plan.md"

# With verbose output
conductor -V run examples/plan.yaml --input purpose="..."
```

### implement.yaml

An epic-based implementation workflow with multi-tier review. Demonstrates:
- Coder agent (Opus 4.5) for deep research, analysis, and implementation
- Epic reviewer agent (Opus 4.5) for per-epic quality assessment
- Committer agent (Sonnet) for git commits and plan updates
- Plan reviewer agent (Opus 4.5) for holistic review of all changes
- Fixer agent (Opus 4.5) for addressing plan-level issues
- Iterative epic-by-epic implementation with automatic plan tracking
- Two-tier review: epic-level (fast) and plan-level (thorough)

```bash
conductor run examples/implement.yaml --input plan="path/to/implementation.plan.md"

# With specific epic
conductor run examples/implement.yaml --input plan="..." --input epic="EPIC-001"

# With verbose output
conductor -V run examples/implement.yaml --input plan="..."
```

## Running Examples

### Prerequisites

1. Install Conductor:
   ```bash
   uvx conductor
   ```

2. Ensure you have valid credentials for your provider:
   - **Copilot**: GitHub authentication via `gh auth login`
   - **Claude**: Set `ANTHROPIC_API_KEY` environment variable

### Validate Before Running

You can validate a workflow without executing it:

```bash
conductor validate examples/simple-qa.yaml
```

### Dry Run

Preview the execution plan without actually running the workflow:

```bash
conductor run examples/simple-qa.yaml --dry-run
```

### Verbose Mode

See detailed execution progress:

```bash
conductor -V run examples/simple-qa.yaml --input question="Hello"
```

## Web Dashboard

### web-dashboard-test.yaml

A multi-pattern workflow for testing the web dashboard. Demonstrates:
- Real-time DAG visualization with live node state updates
- Agent detail panel with streaming reasoning and tool calls
- Sequential, parallel, and script step patterns in a single workflow

```bash
# Foreground dashboard (keeps running after workflow completes)
conductor run examples/web-dashboard-test.yaml --web --input topic="Python async programming"

# Background mode (prints URL and exits immediately)
conductor run examples/web-dashboard-test.yaml --web-bg --input topic="Rust vs Go"
```

## Creating Your Own Workflows

Use the `init` command to create a new workflow from a template:

```bash
# List available templates
conductor templates

# Create from a template
conductor init my-workflow --template loop
```

## Tips

1. **Start simple**: Begin with a linear workflow and add complexity incrementally.

2. **Validate often**: Use `conductor validate` to catch configuration errors early.

3. **Use dry-run**: Preview execution with `--dry-run` before running expensive workflows.

4. **Explicit context**: Use `context.mode: explicit` for complex workflows to control exactly what context each agent sees.

5. **Safety limits**: Always set appropriate `max_iterations` and `timeout_seconds` for workflows with loops.

6. **Optional dependencies**: Use `?` suffix for optional input references to avoid errors when agents haven't run yet.

## See Also

- [Workflow Syntax Reference](../docs/workflow-syntax.md) - Complete YAML schema
- [CLI Reference](../docs/cli-reference.md) - Full command documentation
- [Parallel Execution](../docs/parallel-execution.md) - Static parallel groups
- [Dynamic Parallel](../docs/dynamic-parallel.md) - For-each groups
