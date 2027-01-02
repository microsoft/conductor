# Providers

The shared contract every agent provider (`copilot`, `claude`, `openai`, `claude-agent-sdk`,
`hermes`, `aca`, `apple`, `cursor`, `antigravity`) must honor: lifecycle, capability declarations, events, output and usage
accounting, recovery, and how a new provider is registered. Provider-specific deep notes live in
[providers/copilot.md](providers/copilot.md) and
[providers/claude-agent-sdk.md](providers/claude-agent-sdk.md).

## When to read

- Editing anything under `src/conductor/providers/` (including
  `src/conductor/providers/_pydantic_ai/`).
- Editing `src/conductor/aca_runner/` or `src/conductor/runner/protocol.py`.
- Adding a provider, a `ProviderCapabilities` field, or an `AgentProvider.execute()` kwarg.
- Touching cost, token, billing, or context-window accounting (`src/conductor/billing.py`,
  `src/conductor/engine/pricing.py`, `src/conductor/engine/usage.py`).
- Touching provider-related validation in `src/conductor/config/validator.py` or `ProviderSettings`
  in `src/conductor/config/schema.py`.
- Touching OpenTelemetry wiring in `src/conductor/telemetry/`.

## Required invariants

### Parity and lifecycle

- Every provider MUST keep the `AgentProvider` lifecycle (`validate_connection()`, `execute()`,
  `close()`) and return a fully shaped `AgentOutput` on success (fields may be `None`):
  `src/conductor/providers/base.py`.
- A change to one provider's behavior, contract, or capability MUST be checked against every other
  provider. The dashboard, JSONL log, console subscriber, and engine all assume consistent behavior.
- Every concrete provider MUST declare a class-level `CAPABILITIES: ProviderCapabilities`;
  `AgentProvider.__init_subclass__` raises `TypeError` at import time otherwise. Test fakes opt out
  with `class _Fake(AgentProvider, abstract=True)`: `src/conductor/providers/base.py`.

### Capabilities are contracts

- `CAPABILITIES` MUST describe observed behavior. If a capability cannot be honored under all
  conditions, declare the weaker value:
  `src/conductor/providers/capabilities.py::ProviderCapabilities`.
- Every capability-gated feature is enforced twice: statically by `conductor validate`
  (`src/conductor/config/validator.py`) and again at run time, because `conductor run` never calls
  the static validator. Run-time halves live in `src/conductor/executor/agent.py`
  (`_reject_unsupported_skills`, `_reject_unsupported_plugins`, `_reject_unsupported_settings_dir`,
  `_reject_unsupported_session_key`, ...) and
  `src/conductor/providers/factory.py::_enforce_temperature`. A new gated capability MUST get both
  halves.
- `reasoning_effort=()` is invalid (use `None` for "no concept"); `plugins=True` requires a
  non-`None` `plugin_flavor` (model validator).
- `empty_tools_supported=False` means authored `tools: []` is refused statically and at
  runtime; `cursor` and `antigravity` retain read-only tools even in ask/plan mode.
  Internal MCP-free grader calls may still use that mode. Antigravity omitted tools use its
  Default mode (saved grants still apply); `agy_mode: plan` is the read-only choice.
- Capability lookups that must not instantiate a provider go through `get_capabilities`,
  `uses_native_skills`, `uses_native_plugins`, `plugin_flavor_for`, which return `None` when the
  answer cannot be determined so callers skip rather than guess.
- Retained local agents require both `working_dir` and `managed_local_workspace`. A provider
  declaring the latter must account for attempted resources and implement targeted
  `release_workspace(workspace_root)` without closing unrelated roots or the provider itself.
  The root combines that release with native process proof and owner joins; API success alone
  doesn't authorize an idle marker or deletion. See
  [local retained workspace design](../design/local-retained-workspace.md#ownership-and-shutdown).

### Registering a provider

- Add the name to `ProviderName` in `src/conductor/config/schema.py` (`ProviderType` in
  `src/conductor/providers/factory.py` is an alias of it), wire construction in
  `src/conductor/providers/factory.py::create_provider`, add a credential spec to
  `_CREDENTIAL_SPECS` in `src/conductor/providers/diagnostics.py`, and add the class path to
  `_PROVIDER_CLASS_PATHS` in `src/conductor/providers/capabilities.py`.
- Every runtime field a provider needs MUST be forwarded by
  `src/conductor/providers/registry.py::ProviderRegistry._get_or_create_provider` to
  `create_provider`; a missing kwarg there is a latent forwarding bug that no unit test of the
  provider alone will catch.
- Provider creation is serialized per registry: `_get_or_create_provider` holds one `asyncio.Lock`
  across `create_provider(...)` and re-checks the cache inside it, so concurrent agents share one
  instance. Cached reads stay lock-free. Do not move construction outside the lock.
- Structured `runtime.provider` settings are passed only to the provider whose name matches
  `runtime.provider.name`; a per-agent override onto another provider gets `None` and must fall back
  to safe defaults.
- Per-name `ProviderSettings` field acceptance is enforced in
  `src/conductor/config/schema.py::ProviderSettings._check_field_compatibility`. The user-facing
  table is canonical in [configuration](../configuration.md#field-compatibility-by-provider); keep
  it in sync when adding a field.

### Event callbacks

- Emit the same event types at the same semantic points:
  - `agent_turn_start` with `{"turn": "awaiting_model"}` immediately before each API call;
  - `agent_turn_start` with `{"turn": N}` at the start of each agentic-loop iteration;
  - `agent_message` for response text, `agent_reasoning` for thinking content;
  - `agent_tool_start` / `agent_tool_complete` around tool executions.
- Any reasoning content the model returns MUST surface as `agent_reasoning`, or the provider
  declares `agent_reasoning_events=False`.

### Retry and error handling

- Retry semantics, retryable-vs-fatal classification, and timeout behavior MUST match across
  providers. Deterministic failures (bad config, bad path, refused option) raise
  `ProviderError(is_retryable=False)`.
- `AgentProvider.validate_model(model)` is a synchronous model-selection preflight. It reads local
  configuration only and MUST NOT perform network or SDK I/O; it raises
  `ProviderError(is_retryable=False)` for a selection the configuration cannot run. The base
  implementation accepts every model. The engine calls it before an optional evaluator's
  fail-open boundary (see [workflow engine](workflow-engine.md)), and the provider MUST also enforce
  the same rule on its own execution paths, before retries or a runtime start. Copilot uses it for
  exhaustive `runtime.provider.model_limits` (see [Copilot](providers/copilot.md)).
- Pydantic AI providers (`claude`, `openai`) build agents with `AgentRetries(tools=0, output=N)`:
  tool retries stay 0 because Conductor's `execute_with_retry` is the only retry layer for API and
  tool failures: `src/conductor/providers/_pydantic_ai/agent_builder.py`.
- `copilot`, `claude`, `openai` and `apple` run a Conductor transient-retry loop. `hermes` and
  `claude-agent-sdk` make one attempt per execution and do not apply `retry.max_attempts`; this is
  documented, not an oversight to "fix" in one provider alone.
  `cursor` and `antigravity` also make a single execution attempt; their separate in-session
  structured-output recovery still applies.

### Failure provenance for `on_failure` (#698)

- A terminal failure is routable to an agent's `on_failure` handler only when the code that raised
  it sets an explicit `failure_kind` on `ProviderError` / `ValidationError`
  (`src/conductor/exceptions.py`: `provider_error`, `timeout`, `parse_error`, `schema_error`).
  The default is unclassified (fatal). The engine never infers a kind from the exception type,
  message text or `is_retryable`; routing eligibility, retryability and safe teardown are three
  independent questions.
- Classify only at the boundary that has evidence: an SDK API error or request-timeout type
  (`src/conductor/providers/_failure.py::api_failure_kind`, which walks explicit `__cause__`
  chains and excludes local URL/proxy/decoding errors), a provider-reported API error status, or
  exhausted final-output parsing (`parse_error`) / schema validation (`schema_error`). A bare
  `TimeoutError` is never evidence: it is also what agent and workflow deadlines raise. Watchdogs,
  iteration limits, startup/configuration refusals and opaque exceptions stay unclassified.
- Intentional wrapping (exhausted or declined retries) MUST carry the classification forward
  (`failure_kind=failure_kind_of(cause)`; Pydantic AI uses `_terminal_failure_kind`).
  Pydantic AI's `OutputRetriesExceeded` proves output exhaustion; `ToolRetriesExceeded` does
  not. For a plain `UnexpectedModelBehavior`, require the legacy `_OUTPUT_EXHAUSTED_PREFIX`.
  The distinction is pinned against real in-process agent runs in
  `tests/test_providers/test_failure_classification.py`.
- When cleanup or ownership cannot be confirmed (an unconfirmed session disconnect, managed
  release/join, Docker runner retirement, Claude CLI shutdown), keep the original exception
  primary but call `suppress_failure_routing` on it: a run must never route to a handler beside
  work that may still be running.
- Remote runners forward the classification in the terminal `error` frame (`failure_kind`, see
  [runner protocol](../design/runner-protocol.md)); hosts trust it only from a terminal frame
  after the stream ended cleanly.

### Structured-output recovery (#343)

- Schema validation MUST happen inside the provider's in-session recovery loop, never only after
  returning. `validate_output` in `src/conductor/executor/agent.py` is a backstop; by the time it
  runs Copilot has disconnected its session, so a shape failure there is unrecoverable.
- Every provider calls `src/conductor/providers/_output_shape.py::normalize_agent_output` before
  `validate_output`. It rejects a non-object response and applies `unwrap_scalar_wrappers`, which
  unwraps only when exactly one candidate slot (the field name, `value`, `result`) has the expected
  scalar type; ambiguity leaves the object untouched so the caller re-prompts. Do not add coercion
  to `src/conductor/executor/output.py`; it also validates `set`/`script` output and is strict by
  design.
- Copilot and Hermes run an explicit loop: parse, normalize, validate; on failure emit
  `agent_parse_recovery` via `src/conductor/providers/_event_format.py::emit_parse_recovery_event`
  and re-prompt with `src/conductor/providers/_recovery_prompt.py::build_parse_recovery_prompt`,
  whose wording differs for schema vs syntax failures. Pinned by
  `tests/test_providers/test_copilot_schema_recovery.py` and
  `tests/test_providers/test_hermes_schema_recovery.py`.
- On budget exhaustion re-raise the original `ValidationError` for a schema failure (it names the
  field and type); raise `ProviderError` only for a syntax failure.
- Trap: `parse_json_output` wraps JSON syntax errors in `ValidationError` too, so syntax and schema
  failures cannot be told apart by exception type; split them by which call failed (see
  `src/conductor/providers/hermes.py::HermesProvider._parse_and_validate`).
- `claude` and `openai` request structured output through a Pydantic AI `ToolOutput` built from the
  schema; Pydantic AI validates and re-prompts in-session up to `max_parse_recovery_attempts`, and
  each output retry emits `agent_parse_recovery` via
  `src/conductor/providers/_pydantic_ai/events.py::emit_output_recovery_event`. The result then
  still passes through `normalize_agent_output` + `validate_output` in
  `src/conductor/providers/_pydantic_ai/structured_output.py::extract_content`; a plain-text answer
  goes through `parse_text_fallback`.
- `claude-agent-sdk` has no in-session loop: it relies on the SDK `output_format` and declares
  `structured_output="prompt_injection"`; the executor backstop is the only validation.

### Plugin component kwargs (#378)

- `execute()` accepts `skill_directories`, `custom_agents`, and `extra_mcp_servers` on every
  provider. A provider declaring `plugins=True` MUST honor all three and declare
  `supports_native_plugins`; `__init_subclass__` rejects the signature drift at import time, and
  `tests/test_plugins/test_providers.py` covers "accepted then ignored". There is no eager-injection
  fallback for a subagent or an MCP server. See [plugins and skills](plugins-and-skills.md).

### Output, usage, and context-window accounting

- `AgentOutput.input_tokens` is the total prompt across all calls and MUST include
  `cache_read_tokens` and `cache_write_tokens` (they are subsets, never additions). Copilot and
  Pydantic AI report it that way natively; `claude-agent-sdk` folds them in via
  `src/conductor/providers/claude_agent_sdk.py::_read_usage`, the single parser for those keys.
- `src/conductor/engine/pricing.py::calculate_cost` subtracts a cache bucket from the input total
  only when the pricing has a non-zero rate for it, then clamps a negative residual and logs once
  per model (never raises). Pinned by `tests/test_engine/test_pricing.py`.
- `AgentOutput.last_call_input_tokens` MUST be the prompt size of the most recent single API call,
  or `None`; never an aggregate (#412). Claude Agent SDK sums `input_tokens +
  cache_read_input_tokens + cache_creation_input_tokens` for it. A provider that cannot isolate one
  call reports `None` (Hermes after a parse-recovery run). The engine builds
  `context_window_used`/`context_window_max` only in `WorkflowEngine._context_window_fields` in
  `src/conductor/engine/workflow.py`, drops both to `None` when used exceeds max, and warns once per
  run (`_context_window_anomaly_warned`). Pinned by
  `tests/test_engine/test_context_window_events.py`.
- Max-token hooks `get_max_prompt_tokens` / `get_max_output_tokens` are optional (base returns
  `None`). `claude`, `openai`, `copilot` implement them; `None` from the others is a first-class
  "fall through to registry/fallback" signal for compaction, not an error. These hooks are
  best-effort metadata and MUST never raise, even for a model `validate_model` would reject;
  rejecting a selection belongs to execution, not to metadata lookup.
- Pricing hook `get_model_pricing(model)` is optional (base returns `None`) and MUST never raise.
  Resolution order in `src/conductor/engine/pricing.py::get_pricing`: workflow `cost.pricing`
  override, provider hook, `llm-prices` (only when the `pricing` extra is installed and the
  provider's `pricing_host()` names the serving host; looked up with `lookup_provider(host,
  model)`, never another host's row, no fuzzy match), `DEFAULT_PRICING`, `None`. A provider
  whose endpoint is a gateway or unknown host MUST return `None` from `pricing_host()`. The engine resolves each (provider, model) pair once via
  `WorkflowEngine._ensure_pricing_resolved` and passes the resulting `PricingSource` (host and
  hook rate) to every `UsageTracker.record`, so two providers serving the same model id are
  each priced at their own rate. Never cache a host or rate by model name alone; pinned by
  `tests/test_engine/test_pricing_hook.py::TestMixedProviderPricing`. Only Copilot
  implements the hook (see [copilot](providers/copilot.md)). Partial totals MUST surface
  `unpriced_agents` / `has_unpriced` from `src/conductor/engine/usage.py` (`~$X (N agents
  unpriced)`), never as complete.
- Cursor and Antigravity pass the serving provider name to pricing so unpublished `-fast`
  variants stay unpriced; other providers retain shared suffix matching. Cursor model spelling
  aliases are pricing-only; Gemini 4 rows are API list-price estimates, not plan usage.

### Billing provenance (#573)

- `AgentOutput.billing_mode` has three states: `None` (the provider made no statement; renders
  exactly as before), `"unknown"` (tried and could not prove it), or a known mode (`metered_api`,
  `subscription`). A provider MUST never invent a value.
- Only `claude-agent-sdk` populates it, via `_derive_billing` (evidence-based, defaulting to
  `"unknown"`); every other provider leaves `None`.
- `src/conductor/billing.py` is a stdlib-only leaf importing nothing from `conductor`, so providers,
  engine, fleet, and CLI can all depend on it. Aggregates are `AggregateBilling` with a derived
  `state` (`mixed` whenever more than one class is present; no dominant mode, no tie-break).
  Rendered labels are constants from that module plus integer counts, so a logged value never
  reaches rendered text or Rich markup. `coerce_billing_mode` maps an unknown string to `"unknown"`
  and a non-string to `None`; `count_mode` is the only place a mode becomes a class.
- A billing label MUST be counted on the same events and under the same predicate as the cost figure
  it sits beside (Fleet does this in `src/conductor/fleet/summary.py` via `_contributes_usage` /
  `_count_billing`), never taken from a terminal record or engine aggregate. Sub-workflow usage
  rolls up through the parent's `subworkflow_completed` event; see
  [Fleet TUI](fleet-tui.md#event-log-derived-state) for the accounting rule. Tests:
  `tests/test_billing.py`, `tests/test_providers/test_claude_agent_sdk_billing.py`,
  `tests/test_engine/test_billing_provenance.py`.

### Reasoning effort

- The unified vocabulary is `low | medium | high | xhigh | max`
  (`src/conductor/providers/reasoning.py`). Each provider declares the subset it supports in
  `CAPABILITIES.reasoning_effort` (or `None` for no concept), translates it natively, and re-checks
  the resolved value at run time (it may only be known after Jinja rendering), raising
  `ValidationError` with a clear message.
- Current declarations: `copilot`, `claude`, `aca`, `claude-agent-sdk` all five; `hermes` omits
  `max`; `openai` declares `("low", "medium", "high")`.
- `claude-agent-sdk` forwards the resolved level as `ClaudeAgentOptions.effort`, whose
  `EffortLevel` is the same five literals, so nothing is mapped; the CLI receives `--effort`.
  Because the CLI silently drops or downgrades an unsupported level, `_refuse_unsupported_effort`
  refuses known model/level combinations with a non-retryable `ProviderError`, like the provider's
  other run-time refusals.
- Copilot validates per model against `supported_reasoning_efforts`
  (`CopilotProvider._validate_reasoning_effort_for_model`). Claude maps effort to an extended
  thinking budget via `EFFORT_TO_BUDGET_TOKENS` (low=2048, medium=8192, high=16384, xhigh=32768,
  max=59904, i.e. 64000 minus 4096 answer headroom), and
  `src/conductor/providers/_pydantic_ai/agent_builder.py::_coerce_for_thinking` forces temperature
  to 1.0 and raises `max_tokens` above the budget. OpenAI checks the model profile's
  `openai_supports_reasoning` at agent-build time; the check is tri-state and
  only rejects (`False`) legacy `gpt-4*`/`gpt-3.5*`/`chatgpt-4o*` models on the default endpoint;
  unknown models and any custom `base_url` skip it.

### In-memory continuation

- A provider that can continue a completed execution declares `supports_continuation=True`, sets
  `AgentOutput.continuation_state` on every completed non-partial output, and treats
  `rendered_prompt` as the sole next user turn when handed the state back. Today: `claude`/`openai`
  (`outcome.result.all_messages()` in `src/conductor/providers/_pydantic_ai/runner.py`) and `hermes`
  (`result["messages"]`, withheld when a parse-recovery call produced the output).
- A provider that cannot MUST ignore the kwarg (an "Ignored." docstring entry plus `del`) and leave
  the field `None`, which tells the executor to rebuild the prompt statelessly.
- The state is provider-opaque (`object` at the boundary), MUST never be handed to another provider,
  and MUST never be serialized to checkpoints or event logs. The executor refuses state from a
  provider without support: `src/conductor/executor/agent.py`.

### Checkpoint session recovery (#722)

- Automatic recovery is one-shot and invocation-scoped, never keyed by agent name. The engine
  names a root step invocation with
  `src/conductor/session_resume.py::InvocationIdentity` (workflow, generation, step, iteration
  and, in groups, member or for-each key/index) and passes it as `recovery_invocation` to
  `AgentExecutor.execute()`, which binds it with `invocation_scope()` only around
  `provider.execute()`. Providers read it with `current_invocation()`; it never reaches the
  prompt, YAML models or synthetic grader/dialog calls, and nested engines never pass one.
- A recovering provider (`copilot`, `hermes`) keeps a `RecoveryLedger`:
  `restore_resume_records()` installs restored candidates, `take()` consumes the exact
  invocation's candidate synchronously before any resume `await` (even when the resume is then
  refused or fails). Copilot tracks new sessions before sending the turn and compatible restored
  candidates before awaiting attachment; Hermes tracks only captured conversation history, so an
  interruption before any history is captured starts fresh. Only a complete, non-partial result
  returned after any managed shutdown and release verification calls `complete()`.
  Interrupted, failed and cancelled calls retain any tracked state until the engine's next
  checkpoint; never clear it in cancellation cleanup.
  `get_resume_records()` exports unconsumed candidates and unfinished sessions, and
  `reset_for_generation()` clears the ledger. Records carry no runtime handles or credentials.
- Copilot settings are part of the record. A missing setting is unknown, an explicit `None` is a
  recorded unset value, and any difference (including explicit-to-default) starts a fresh session
  with a warning. Copilot compares cwd, resolved model, reasoning effort and context tier and
  re-sends every resolved create option on resume. Hermes instead replays captured history with
  the current model and reasoning effort; it does not require the saved settings to match.
- The engine exports only records of the checkpoint's current step at the current iteration and
  generation, minus invocations it settled (accepted group members, handled failures). The
  low-level `set_resume_session_ids()` hooks of Copilot and Hermes remain one-shot compatibility
  hooks for unscoped calls only; their per-agent-name maps are never checkpoint state.
- Explicit `session_key` continuity (`claude-agent-sdk`, `session_continuity=True`) is separate: it
  keeps its namespaced `get_session_ids()` map, which the engine still merges into
  `copilot_session_ids` and resume still restores. Tests: `tests/test_session_resume.py`,
  `tests/test_integration/test_checkpoint_session_isolation.py`.

### Generation reset (continue-as-new, #669)

- A root `$continue` route starts a new generation of the same run. At that boundary the engine
  calls `src/conductor/providers/registry.py::ProviderRegistry.reset_for_generation`, which, under
  the creation lock, clears the pending resume id and cwd seeds (including seeds for providers not
  yet created) and calls `AgentProvider.reset_for_generation()` on every active provider once. It
  never instantiates or `close()`s a provider; it attempts every provider, then raises the first
  failure with the others attached as notes.
- The hook runs only while the provider is quiescent. It MUST clear all generation-local state
  (session and conversation maps, restored resume maps, diagnostic histories, per-cwd MCP
  managers), raise on any failure (never a best-effort swallow like `close()`), keep configuration
  and reusable HTTP clients, never delete user or shared transcripts, and never release retained
  workspaces. The base implementation refuses with a non-retryable `ProviderError`.
- `ProviderCapabilities.generation_reset` (default `False`) declares support: `copilot`, `claude`,
  `openai`, `claude-agent-sdk`, `hermes`, `apple`, `cursor`, `antigravity`. `aca` keeps the refusing default.
- Preflight, so a continue-as-new run is refused before its first step: the synchronous
  `AgentProvider.generation_reset_refusal()` returns `None` or a reason (default: derived from the
  capability; Copilot adds external-runtime and injected-client reasons), and
  `reset_for_generation()` raises `ProviderError` with that same reason.
  `ProviderRegistry.generation_reset_refusals()` maps ACTIVE provider types to reasons; for providers
  not yet created use `capabilities.py::generation_reset_supported` or
  `ProviderRegistry.supports_generation_reset`, which read settings without instantiating.
- Per provider: Copilot clears histories, session and cwd maps, recovery records,
  `_fusion_session_ids` and the interrupted session, then strictly stops an owned spawned runtime so the next call spawns a fresh
  one lazily; it refuses an external `runtime_url`/`COPILOT_PROVIDER_RUNTIME_URL` and an injected
  client (one that is not `_owned_legacy_client`), and keeps `mock_handler`. `claude`/`openai`
  clear `_retry_history` and strictly close the per-cwd MCP pool via
  `src/conductor/providers/_generation_reset.py::close_mcp_managers_for_generation` (refusing an
  in-flight connect; a manager whose close failed stays pooled for terminal `close()`).
  `claude-agent-sdk` clears current and restored `session_key` maps and the `settings_dir` warning
  latch, refusing while a keyed session is in flight. `hermes` drops current and restored
  conversation references and recovery records but never calls `cleanup_sessions()` (the
  directory is shared and earlier checkpoints may reference its snapshots).
- Distinct from in-memory continuation (`supports_continuation`, one execution's validator retry),
  session continuity and checkpoint resume (which deliberately carry sessions forward), and
  terminal `close()` (end of run, best effort for some providers). Tests:
  `tests/test_providers/test_generation_reset.py`.

### MCP-free executions

- `execute(suppress_mcp_servers=True)` (keyword-only, default `False`) runs with no MCP servers at
  all: neither workflow `runtime.mcp_servers` nor per-call `extra_mcp_servers`. Every provider
  declaring `mcp_tools` MUST honor it; `hermes` (`mcp_tools=False`) ignores it with `del`.
- The only caller is `src/conductor/engine/validator.py::OutputValidator`. The signal is
  execution-level on purpose: nothing in YAML can set it, so authored `tools: []` + MCP refusals
  stay load-bearing. Pinned by `tests/test_providers/test_base.py::TestSuppressMcpServersContract`
  (all providers' signatures) and
  `tests/test_engine/test_validator_integration.py::TestValidatorRunsWithoutMcpServers` (drives the
  real validator, which is fail-open and would otherwise swallow a refusal).

### Shared Pydantic AI runner

- `claude` and `openai` delegate `execute()` to
  `src/conductor/providers/_pydantic_ai/runner.py::run_agent_pipeline`, which owns toolset wiring,
  retry/interrupt/extract, partial output, and model-name resolution. A provider wrapper only
  resolves its MCP manager, builds a `build_agent_fn(toolsets, *, max_parse_recovery_attempts,
  compaction)` closure, converts its `RetryConfig`, and delegates.
- The runner imports its seam helpers (`run_with_interrupt`, `execute_with_retry`,
  `extract_content`, `MCPManagerToolset`, `build_agent_output`) inside `run_agent_pipeline`, not at
  module scope. Keep it that way: tests patch them at their defining modules.

### OpenAI provider

- YAML `api_key`/`base_url` win over `OPENAI_API_KEY`/`OPENAI_BASE_URL`. Once a custom `base_url` is
  in effect (YAML or `OPENAI_BASE_URL`), an ambient `OPENAI_API_KEY` is never forwarded: client
  construction raises `ValidationError` unless `api_key` was passed explicitly
  (`src/conductor/providers/openai.py::OpenAIProvider._initialize_client`). `self._api_key` stays
  `None` on the ambient path so the matching guard in `_resolve_openai_model` stays reachable.
- Chat Completions only; hence `agent_reasoning_events=False` (Pydantic AI only builds thinking
  parts from DeepSeek/Moonshot-style `reasoning_content`).
- `ProviderSettings(name="openai")` rejects Copilot-only fields; `type` and `wire_api` get targeted
  "always speaks Chat Completions" messages, the rest the generic Copilot-only message.

### Host-effective runner authentication

- The concrete Copilot, Claude and OpenAI constructors accept keyword-only
  `resolve_environment=True`. The runner passes `False` whenever `inner_provider_settings`
  is a supplied dict, including an empty dict: missing fields are authoritative absences,
  not invitations to read the runner's environment. `None` retains legacy environment fallback.
- Claude and OpenAI propagate this mode to lazy model construction for execution and dialog.
  In isolated mode, materialize canonical API URLs only at the SDK boundary, keeping `_base_url`
  unset for compaction's custom-endpoint detection. Explicit empty Anthropic credentials suppress
  the SDK's independent fallback for the absent opposite credential. Never mutate `os.environ`.

### Temperature bounds

- The schema allows `0..2`; each provider's ceiling is `CAPABILITIES.max_temperature` (`1.0` for all
  but `openai`, which is `None`). It is enforced statically in `src/conductor/config/validator.py`
  and at construction in `src/conductor/providers/factory.py::_enforce_temperature`, the choke point
  `run`, `resume`, and `validate` share. `claude-agent-sdk` rejects `temperature`/`max_tokens`
  outright.

### Apple Foundation Models

- Follow the [helper protocol](apple-protocol.md). Never route inference to a
  server. Only Python may connect to workflow-declared MCP servers; filter at
  discovery and recheck the invocation's grants before every dispatch.
- Keep independent agents in fresh sessions. Tool-enabled executions must not
  automatically replay side effects on repair, validation or transport loss.
  Retry a transient model failure only before dispatch, never after it or
  after a broken protocol exchange. The before/after controls are in
  `tests/test_integration/test_apple_workflows.py::test_retry_stops_at_reservation_dispatch`.
- Keep model-facing content separate from event previews. Scrub decoded
  structured values before JSON encoding and full results before truncation.
  Never convert unconfirmed cleanup into a successful probe or resumable pause.

### Hermes

- Experimental; `mcp_tools=False` (so `tools: []` genuinely disables tools and stays valid),
  `interrupt=False`, `reasoning_effort` without `max` (re-checked at execute time), skills via eager
  injection. Checkpoint recovery follows the contract above: history is saved only for an
  unfinished scoped invocation that captured messages, as a uniquely named snapshot published by an
  atomic rename (never `<agent>.json`); a call interrupted before any history was captured restarts
  fresh. See [Hermes](../providers/hermes.md).

### Cursor and Antigravity

- Both are experimental CLI-backed providers. The headless subprocess owns its process group,
  applies deadlines/interrupt while writing stdin, and drains only briefly when an inherited pipe
  remains open after CLI exit. Any non-cancellation exception stops the group; a missing terminal
  result is an error, not empty success.
- `cursor_force`, `cursor_trust`, and `agy_skip_permissions` default to false; explicit approval
  requests cannot be answered in headless mode. Antigravity unset mode passes per-session
  `agentMode: ""` (Default) unless skip-permissions is true, which selects Auto plus the skip flag;
  explicit mode wins, and Plan suppresses skip. Default is not read-only; saved grants still
  apply. A terminal headless denial with no output is a non-retryable failure, even at exit 0.
  No implicit duration or silence limit is applied; unattended runs should set `max_session_seconds`.
  Configured read-only modes suppress permission flags but retain read-only tools.
  `working_dir` is not a sandbox. Cursor's custom endpoint requires an explicit key and excludes
  ambient authentication variables; stderr is bounded and redacted.
- `cursor` prefers `cursor-agent` to generic `agent` and reports configured model IDs over CLI
  display names (except `auto`/unset). `antigravity` uses `--no-server` to avoid a shared daemon.

### ACA provider

- `src/conductor/providers/aca.py::AcaRuntimeProvider` is a host-side transport shim: it derives a
  session identifier, authenticates with `DefaultAzureCredential`, and relays NDJSON frames from the
  in-container runner (`src/conductor/aca_runner/server.py`, which wraps a real `CopilotProvider`)
  verbatim to `event_callback`. The wire contract is `src/conductor/runner/protocol.py`;
  the former ACA-specific protocol shim has been removed.
- Inner credential precedence (`_resolve_inner_provider_settings`): `COPILOT_PROVIDER_BASE_URL`
  (BYOK, with optional `COPILOT_PROVIDER_API_KEY`/`COPILOT_PROVIDER_BEARER_TOKEN`), then
  `COPILOT_GITHUB_TOKEN`/`GH_TOKEN`/`GITHUB_TOKEN`, then `gh auth token` (`_resolve_gh_cli_token`,
  where every failure means "no token"), else `ProviderError`. Do NOT read the editor plugins'
  `~/.config/github-copilot/auth.db`. Secrets stay `SecretStr` until wire serialization.
- Tests asserting the "no credential" error MUST stub the `gh` subprocess (see
  `TestAcaCredentialPrecedence._clear_credential_env` in `tests/test_providers/test_aca.py`), or
  they pick up the developer's real token.
- Capabilities (re-verified): `mcp_tools=True`, `workflow_tools_passthrough=False`,
  `working_dir=False` (only the container-relative `sandbox.working_dir` is honored), `skills=False`
  and `plugins=False` (host paths the sandbox cannot read), `checkpoint_resume=False` (ephemeral
  sessions), `interrupt=True` and `max_session_seconds=True` declared host-side.
- Tools policy enforced by `src/conductor/config/validator.py` (`_check_agent_tools`): a non-empty
  `tools:` is refused; `tools: []` is refused only when the workflow declares `mcp_servers` (the
  runner attaches every server unconditionally); an omitted `tools:` that would inherit a non-empty
  workflow `tools:` is refused. The runner does forward `tools` to its inner `CopilotProvider`,
  which since #585 applies it as `available_tools`; the host capability has not been re-audited for
  that, so the refusals stand until it is.
- Runner MVP gaps: there is no `/interrupt` endpoint and no runner-level `max_session_seconds` guard
  (only the inner Copilot's own check). The host falls back to a best-effort session delete; both
  cleanup calls use a 10-second timeout. Stopping an `aca` agent stops the host waiting, not the
  sandbox computing.
- Runner hardening (#396), five independent layers: loopback bind by default
  (`src/conductor/aca_runner/__main__.py`; the image sets `ACA_RUNNER_HOST=0.0.0.0`); opt-in
  `ACA_RUNNER_AUTH_TOKEN` checked on `/execute` before the inner provider is built
  (`src/conductor/aca_runner/auth.py::resolve_runner_token`, constant-time compare); an
  `inner_provider_settings` key allowlist (`check_inner_provider_settings`,
  `ALLOWED_INNER_PROVIDER_SETTINGS_KEYS`) plus optional `ACA_RUNNER_ALLOWED_BASE_URLS`; the
  `X-Conductor-Runner-Token` header sent only on `execute()`, `_send_interrupt()`, and
  `validate_connection()`, never `_stop_session()`; and `identifier` treated as routing metadata,
  not authentication. A new key in `_resolve_inner_provider_settings` MUST also be added to the
  runner allowlist. `/health` stays unauthenticated and reports header presence only.

### Experimental tier

- Allowed carve-outs and promotion criteria are canonical in [experimental
  providers](../providers/experimental.md). An experimental provider MUST still: keep the lifecycle
  and `AgentOutput` shape; raise real exceptions; declare accurate capabilities; ship a mocked-SDK
  smoke test; keep `concurrent_safe=True` or fail validation in concurrent groups.
- `skills` is not a carve-out: a provider reaches `skills=True` natively
  (`supports_native_skills=True`) or through `AgentExecutor`'s eager injection; declare `False` only
  when neither can work (`aca`). The validator cross-checks `skills:` against the flag.
- `plugins` is a carve-out because there is no fallback; `plugins=True` requires honoring all three
  component kwargs (see above).

### Telemetry

- A provider whose SDK emits tool spans declares `native_otel_spans=True` (`copilot`, `claude`,
  `openai`). For local execution, per-run activation is computed by
  `src/conductor/providers/capabilities.py::native_otel_spans_active` and carried as
  `native_otel_spans_active` on agent start events.
- Remote agent starts report native instrumentation as inactive. A Docker runner can report
  actual Pydantic AI instrumentation on each tool event after negotiated W3C context extraction
  and explicit runner telemetry setup. `true` suppresses the host fallback for that tool;
  `false` or a missing marker preserves it. A later exporter failure cannot retroactively
  enable fallback. Docker runner Copilot remains on fallback and its spawned child has telemetry
  disabled. See [Docker agent tracing](../telemetry.md#docker-agent-tracing).
- Local Copilot native spans need an active telemetry run, an `http/protobuf` or `http/json` OTLP
  protocol, and a spawned runtime (not `runtime_url`). Under gRPC (the default) the client is built
  without telemetry and `src/conductor/telemetry/guards.py::warn_copilot_grpc_once` warns once per
  run.
- The OTLP protocol and endpoint are latched per run and shared by the engine and the Copilot
  client; do not re-read the environment mid-run. Global spans dispatch through
  `src/conductor/telemetry/delegating.py::_DelegatingTracerProvider`. See
  [telemetry](../telemetry.md).

### Tool output limits

- `runtime.tool_output` is a per-result cap, not a context budget; user semantics are canonical in
  [MCP tools](../mcp-tools.md#tool-output-limits).
- `claude`/`openai` truncate Conductor-side in `MCPManagerToolset` and emit
  `agent_tool_output_truncated`; `copilot` maps the config onto the SDK `large_output` option
  (`_large_output_config`, `max_chars` as bytes; `spill_to_file: false` disables limiting and
  warns); `aca` forwards the config to the runner; `claude-agent-sdk` ignores it (the CLI's
  `MAX_MCP_OUTPUT_TOKENS` governs); `hermes` has no MCP. Spill files hold raw output and are never
  deleted by Conductor.

### Context compaction (`claude`, `openai`)

- Always on. Plan in
  `src/conductor/providers/_pydantic_ai/compaction_window.py::resolve_compaction_plan`: `trigger =
  window - output_limit - min(buffer, 25% of window)`, target `min(55% of window, trigger - 5%
  margin)`; a trigger under `MIN_VIABLE_TRIGGER` disables compaction for the execution
  (`insufficient_headroom`) rather than arming a degenerate threshold. `output_limit` is the minimum
  of the effective `max_tokens` and the provider/registry output cap; `buffer = 2 * ceil(max_chars /
  4) + 15000` (`tool_buffer_tokens`).
- A density-calibrated second estimate guards the hard window against token-dense content; when it
  fires the tier chain is driven against that measurement. Telemetry stays on the primary scale.
- `src/conductor/providers/_pydantic_ai/compaction.py::_TieredCompaction` requests compaction
  in `prepare_model_request` and returns a `CompactionResult` from `compact_history`. Let
  Pydantic AI persist the selected history and invalidate stale usage measurements. Keep the
  sliding window's full first task and tool-safe tail when installing a summary.
- If primary measurement fails, emit `agent_compaction_skipped` for this request only. An
  unexpected strategy failure emits an errored complete event and disables compaction for
  the rest of the execution. See [context compaction](../workflow-syntax.md#context-compaction).
- Summary requests count against `max_agent_iterations`. Return the summary's usage even
  when the sliding window wins; the SDK accounts for it when it accepts the result.

## Change checklist

- [ ] Applied the change to every provider it concerns, or declared the carve-out in `CAPABILITIES`.
- [ ] New capability-gated feature has both a validator check and a run-time refusal.
- [ ] New run-owned provider state (session maps, histories, pools) is cleared by
      `reset_for_generation`, or the provider declares `generation_reset=False`.
- [ ] New `execute()` kwarg added to every provider (unused ones `del` it with an "Ignored." note)
      and to `tests/test_providers/test_base.py` contract tests where applicable.
- [ ] New provider: `ProviderName`, `create_provider`, `_CREDENTIAL_SPECS`, `_PROVIDER_CLASS_PATHS`,
      registry forwarding, smoke test, user doc under `docs/providers/`.
- [ ] Token fields: `input_tokens` cache-inclusive, `last_call_input_tokens` single-call or `None`.
- [ ] Billing: `billing_mode` left `None` unless the provider has evidence.
- [ ] Reasoning tuple declared accurately and re-checked at run time.
- [ ] `ProviderSettings` field added to `_check_field_compatibility` and the configuration table.
- [ ] Ran `uv run pytest tests/test_providers tests/test_config/test_validator_capabilities.py`.

## Rationale and evidence

**Dual enforcement.** `conductor run` never calls `validate_workflow_config`, so a capability
checked only statically holds in one command and is silently contradicted in the other.

**Recovery inside the loop (#343).** Copilot disconnects its SDK session before returning, so only
an in-session check can re-prompt. `normalize_agent_output` refuses to guess on ambiguity so that
`{"answer": {"error": "..."}}` is never laundered into an answer.

**Cache-inclusive totals.** Billing cache buckets additively overstated a cached tool-calling run by
roughly an order of magnitude; a `0.0` cache rate in `DEFAULT_PRICING` means "no published rate", so
subtracting it unconditionally would price a cached prompt at nothing. This matches `genai_prices`
except that Conductor clamps instead of raising, because a cost annotation must never abort a run.
Reading cache keys inline at several sites once let defaults drift and double-count.

**Context window (#412).** Reusing the billing sum produced false ">100%" bars on multi-turn agents.
A debug-only anomaly log never reaches an operator, hence the once-per-run warning.

**Billing provenance (#573).** A cost figure is an estimate, not an invoice; labelling it requires
evidence, and the label must describe the exact figure next to it.

**Serialized creation.** Without the lock, concurrent agents each built a provider and the last
write won, losing per-instance state.

**OpenAI key rule.** Forwarding a personal `OPENAI_API_KEY` to an endpoint the author did not pair
it with is a credential leak; Copilot custom routing refuses the same fallback.

**MCP-free validator.** The synthetic grader asks for `tools: []`; on `claude-agent-sdk` that plus
attached servers is refused, and the validator's fail-open would then pass every graded output.

**ACA.** The sandbox cannot do interactive OAuth, so the host forwards a credential; `auth.db`
belongs to the Copilot Language Server, has changed format twice, and is slated for encryption. The
runner token rides `X-Conductor-Runner-Token` because the ACA gateway consumes `Authorization`, and
`_stop_session` is a management-plane call where the header would leak to Azure (#396).

**Telemetry.** Native Copilot spans come from the CLI child, which only exports over HTTP OTLP;
latching avoids mid-run protocol drift between engine and client.

**Compaction.** The 50-request default limit Pydantic AI applies to a nested agent run would refuse
summaries exactly when long runs need them, so the nested run inherits the parent's limits.

## Related references

- [Experimental providers](../providers/experimental.md) (carve-outs, promotion criteria)
- [Provider comparison](../providers/comparison.md), [OpenAI](../providers/openai.md),
  [Hermes](../providers/hermes.md), [ACA](../providers/aca.md),
  [Claude](../providers/claude-provider.md)
- [Configuration: field compatibility](../configuration.md#field-compatibility-by-provider),
  [reasoning effort](../configuration.md#reasoning-effort)
- [MCP tools: tool output limits](../mcp-tools.md#tool-output-limits), [telemetry](../telemetry.md)
- [Runner protocol design](../design/runner-protocol.md), [ACA provider
  design](../projects/aca/aca-provider.design.md)
- Deep notes: [Copilot](providers/copilot.md), [Claude Agent SDK](providers/claude-agent-sdk.md)
- Related guides: [plugins and skills](plugins-and-skills.md), [workflow
  engine](workflow-engine.md), [testing](testing.md)
