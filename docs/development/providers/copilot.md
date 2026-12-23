# Copilot provider

Deep notes for `src/conductor/providers/copilot.py`: custom model routing, connecting to an existing
runtime, dead-runtime recovery, usage and pricing, and per-agent tool allowlists. Read
[providers](../providers.md) first for the shared contract.

## When to read

- Editing `src/conductor/providers/copilot.py`.
- Editing `ProviderSettings` routing or runtime fields in `src/conductor/config/schema.py`.
- Changing how `tools:` resolves for Copilot agents, or how MCP tool names are formed.
- Touching Copilot usage, pricing, or telemetry wiring.
- Editing `src/conductor/providers/copilot_decisions.py` or the decision-model RPC path.

## Required invariants

### Custom routing (`runtime.provider` object form)

- Custom routing activates only when at least one non-`name` field is set in YAML
  (`ProviderSettings.has_custom_routing` in `src/conductor/config/schema.py`). Ambient `OPENAI_*`
  variables MUST never divert a bare `provider: copilot`.
- Once active, `CopilotProvider._resolve_sdk_provider_config` fills missing fields from env:
  `base_url` from `COPILOT_PROVIDER_BASE_URL` then `OPENAI_BASE_URL`; `api_key` only from
  `COPILOT_PROVIDER_API_KEY`; `bearer_token` only from `COPILOT_PROVIDER_BEARER_TOKEN`. Ambient
  `OPENAI_API_KEY` MUST NOT be a fallback. It raises `ProviderError` when routing is active but
  every resolved field is empty.
- `api_key`, `bearer_token`, `runtime_token` are `SecretStr`; `ProviderSettings` is frozen.
- With `resolve_environment=False`, only explicit settings are used: neither custom routing
  fields nor runtime URL/token fall back to environment variables. The runner uses this mode
  for host-effective settings, including missing fields.
- The schema rejects combinations that would silently no-op at the SDK boundary: `type`, `wire_api`,
  `headers`, or `azure` without `base_url`/`api_key`/`bearer_token`; empty `headers`; empty or
  whitespace-only secrets; `azure` without `api_version` or without `type: azure`
  (`ProviderSettings._check_field_compatibility`).
- The same routing applies to agent sessions, resumed sessions, and dialog turns
  (`_apply_provider_config` is called on all three), so every session in a run hits one endpoint.
- `--provider <name>` replaces the whole `ProviderSettings` and warns when structured config is
  dropped: `src/conductor/cli/run.py::_apply_provider_override`.
- Tests: `tests/test_providers/test_copilot_provider_routing.py`.

### SDK 2.x boundary

- The dependency is `microsoft-copilot-sdk>=2.0.1,<3` (renamed from `github-copilot-sdk`, still
  imported as `copilot`). SDK 2.x negotiates only SDK protocol 4 (Copilot CLI 1.0.113 and later);
  1.x negotiates only protocol 3, and the two distributions share the `copilot` package, so one
  install cannot speak both. A runtime on the other protocol fails `client.start()`;
  `_start_sdk_client` turns that into a non-retryable `ProviderError` naming the CLI to update.
- Every client is built with an explicit `mode="coding-agent"` (`_COPILOT_CLIENT_MODE`), the
  renamed 1.x default, so agents keep the CLI's built-in tools unless `tools:` narrows them.
- The owned runtime is always `RuntimeConnection.for_spawned_stdio()`, never the SDK 2.x default
  (in-process FFI). Dead-runtime recovery, managed workspaces and crash isolation need the child
  process, and the child inherits the environment (`COPILOT_CLI_PATH`, CAPI and integration-id
  variables). Do not let `COPILOT_SDK_DEFAULT_CONNECTION` or a missing connection select
  in-process hosting.
- Session options are built as one flat mapping (create, resume, dialog, and the
  `_ManagedCopilotSession.resume_kwargs` a managed continuation stores) and translated to SDK 2.x
  nested groups only at the call by `_sdk_session_options`. A new session option needs an entry
  there; an unknown key raises instead of being dropped. Custom routing (`provider`) becomes one
  named BYOK connection (`_BYOK_PROVIDER_NAME`) with `github.capi.enabled: False`, and
  `_apply_provider_config` adds `byok_model`: the session model, registered on that connection
  under its own name and selected as `conductor/<name>`. Unregistered, SDK 2.x would read a
  slash-containing name such as `org/model` as a provider prefix and `auto` as Copilot routing;
  registered, every name reaches the endpoint unchanged as with the 1.x singular `provider`.
  Resume (checkpoint and managed continuation) must re-send the registration or the persisted
  selection fails to resolve. `assistant.usage.model` reports the endpoint name, not
  `conductor/<name>`, so usage attribution and `cost.pricing` keys are unaffected.
- Tests: `tests/test_providers/test_copilot_sdk_options.py`.

### Checkpoint resume (#722)

- `_execute_sdk_call` resumes a checkpointed session only through `_take_resume_session`: a scoped
  call (see [providers](../providers.md#checkpoint-session-recovery-722)) consumes the candidate
  restored for exactly its invocation, once, and resumes it only when the recorded cwd, resolved
  model, reasoning effort and context tier equal the current ones. An unrecorded or changed
  setting (including a return to the default) logs `Skipping resume of Copilot session ...` and
  creates a fresh session: transport support for changing settings on resume does not prove a warm
  runtime applies them. A scoped call never falls back to the per-agent-name map; unscoped calls
  use `set_resume_session_ids()` once (legacy cwd check included).
- The resume kwargs are a copy of the resolved create kwargs: `model`, `streaming`,
  `reasoning_effort`, `context_tier`, BYOK registration and budgets, `github_token`, tools,
  system prompt, MCP servers, skills, plugin agents and `capi`. A failed resume consumes the
  candidate and falls back to create with the same options.
- The session is recorded in the recovery ledger immediately after create/resume, and only a
  complete result marks the invocation finished; partial, failed and cancelled calls stay
  recoverable. Tests: `tests/test_providers/test_copilot_resume.py`,
  `tests/test_providers/test_copilot_working_dir.py`,
  `tests/test_integration/test_checkpoint_session_isolation.py`.

### Session continuity (`session_key`, #665)

- Keyed sessions live in `_keyed_sessions` (this run, wins) and `_keyed_resume_sessions` (restored),
  keyed by `(session_key, cwd)` and never by agent name. A keyed call never uses
  `_take_resume_session` or the recovery ledger, so checkpoint recovery and explicit continuity
  cannot cross.
- `_claim_keyed_slot` holds the `(session_key, cwd)` slot and refuses a second claim: the static
  validator cannot see a keyed agent inside a concurrent `type: workflow` step. `execute()` holds it
  across retries, backoff and managed teardown, and `send_followup()` until the session disconnected.
- Access isolation (the main risk): on a warm resume SDK 2.x keeps the previous value of any omitted
  option and cannot stop MCP servers already running. An execution whose `_access_fingerprint`
  (tools, MCP servers, skills, plugin agents) differs from the session's is refused before any SDK
  call; `config/validator.py::_copilot_session_key_access_errors` applies the rule to declarations.
  Only the digest is checkpointed.
- The fingerprint MUST leave out MCP header and env **values** (`_mcp_server_identity`; names count):
  a renewed token is not a change of access. Servers that differ only in such a value therefore
  count as the same one, and the resume re-sends the current agent's value.
- `_keyed_resume_options` re-sends every resolved create option, and MUST send the access options and
  `system_message` even when empty. `available_tools` is omitted only for the default catalog.
- The runtime restores an omitted effort and tier, even after a disconnect and with another model
  (checked live). An unset tier is therefore sent as `default`. No resume option clears an effort,
  and a model without efforts then fails the turn, so the fingerprint and the validator refuse a key
  where only some executions set one.
- A Fusion tier is restored the same way, also when the next model is `auto`, and
  `set_auto_tier(None)` takes the session out of Fusion (checked live).
  `_KeyedSession.has_routing_tier` records that some execution set a tier, and a later `fusion` or
  `auto` agent without one is refused. It is checkpointed as a `+tier` suffix of `<access>`.
- `get_session_metadata()` returning `None` logs a warning and creates a fresh session. Any other
  lookup or resume failure propagates; the keyed path never silently starts over.
- A retry resumes the keyed session and sends the prompt into it again (an unkeyed retry creates a
  new session): starting over would drop the turns of earlier agents.
- `_attached_keyed_sessions` keeps every keyed handle until its `disconnect()` succeeds. One is left
  over after a failed or cancelled disconnect, or an interrupt that no guidance follow-up claims. The
  next keyed execution disconnects it first (`_release_attached_session`); if that keeps failing the
  agent fails, because the session's tools and MCP servers may still be running. Repeating a
  `session.detach` is safe: the runtime reports success for a session it no longer holds (checked
  against SDK 2.0.1). A runtime restart drops the handles, since the dead process held them.
- Checked against a live runtime: an interrupted prompt stays in the history and the partial text
  does not, so the next agent may also finish that request.
- Managed workspaces own a fresh client per call, so every keyed resume there is cold; the same map,
  checks and re-send apply.
- Checkpoint entries are `copilot:["<key>", "<cwd>", "<access>"]`, restored ones included.
  Malformed entries are skipped, and `reset_for_generation()` clears both maps.
- Usage is per execution: a resumed session's earlier calls are not billed again. `aca` keeps
  `session_continuity=False` (ephemeral sandboxes). The capability describes the provider, not the
  placement: `run_manifest.py::_require_agent_backend_capability` refuses a keyed agent on a remote
  backend, because `AgentSpec` does not carry the key.
- Tests: `tests/test_providers/test_copilot_session_key.py`,
  `tests/test_providers/test_copilot_session_key_managed.py`,
  `tests/test_config/test_validator_session_key_access.py`,
  `tests/test_integration/test_copilot_session_key_continuity.py`.

### BYOK model budgets (`model_limits`, #603)

- `ProviderSettings.model_limits` maps exact model IDs to complete `CopilotModelLimits` profiles
  (`max_context_window_tokens`, `max_prompt_tokens`, `max_output_tokens`; strict positive
  integers, prompt plus output no greater than context). It is Copilot-only, needs a YAML routing
  anchor, and counts toward `has_custom_routing()`.
- Construction validates a provider-owned snapshot of `model_limits`; selection and metadata use
  that snapshot, so changes to the caller's mapping or shallow-copied settings cannot alter it.
- When set it is exhaustive: `CopilotProvider._selected_model_limits` resolves `None` through the
  provider default and raises a non-retryable `ProviderError` for any model without an exact-ID
  entry. `validate_model` (the no-I/O preflight hook) runs it at the top of `execute` and
  `execute_dialog_turn`, before retries and managed-runtime startup, and `_apply_provider_config`
  enforces it again. No alias, `match_model_id` or catalog lookup selects a profile.
- Budgets belong on the model entry (`inference.models[]`, SDK `ProviderModelConfig`), never on
  the connection (`inference.providers[]`, which held them in SDK 1.x). `_apply_provider_config`
  converts the selected profile to a fresh dict only when attaching the flat internal option
  `byok_model_limits`, and `_sdk_session_options`
  merges its three fields into the registered `byok_model` entry; budgets without a registered
  BYOK model raise. Shared settings are never mutated.
- The runtime does not persist model budgets across `resume_session`; a resume that omits them
  falls back to 128,000. Create, checkpoint resume, failed-resume fallback to create, dialog turns
  and `_ManagedCopilotSession.resume_kwargs` (managed continuation) all carry the same validated
  profile.
- `get_max_prompt_tokens` / `get_max_output_tokens` return configured values for an exact match
  before any catalog lookup, routing-selector handling, mock or runtime start; an unlisted model
  under `model_limits` returns `None` and never raises. Without `model_limits` they keep the
  catalog lookup.
- `create_provider` refuses `model_limits` for any other provider type, and
  `resolve_realm_credentials` refuses it for Docker/ACA agent realms (the runner protocol does not
  carry budgets); `run_manifest._require_agent_backend_capability` reports the same statically.
- The output budget reaches the wire (CLI 1.0.114: Chat Completions `max_tokens`, Responses
  `max_output_tokens`); some reasoning models reject Chat `max_tokens`. Do not drop the budget or
  change the wire API to work around that.
- Tests: `tests/test_providers/test_copilot_provider_routing.py::TestModelLimits`,
  `tests/test_providers/test_copilot_sdk_options.py`, `tests/test_providers/test_copilot.py::
  TestConfiguredModelLimitMetadata`, `tests/test_providers/test_copilot_managed_workspace.py`
  (real-SDK camelCase wire, Linux only), `tests/test_integration/test_copilot_model_limits.py`
  (engine paths; the `real_api` cases observe native `session.usage_info` and compaction against a
  loopback endpoint).

### Existing runtime connection

- `runtime_url` (optional `runtime_token`) makes `_build_client` attach with
  `RuntimeConnection.for_tcp(host, port, ...)` instead of spawning a nested `copilot`.
  `_parse_runtime_url` keeps the forms SDK 1.x's `for_uri` accepted (`port`, `host:port`,
  `[ipv6]:port`, `http://host:port`) and refuses `https://`. The SDK does not spawn for attached
  connections and its `stop()` leaves the external server running.
- `_resolve_runtime_connection` reads YAML first, then `COPILOT_PROVIDER_RUNTIME_URL` /
  `COPILOT_PROVIDER_RUNTIME_TOKEN`; the env vars activate the connection on their own (zero-YAML
  path for orchestrators).
- `has_external_runtime()` is a separate axis from `has_custom_routing()`; both may be active at
  once. `has_structured_config()` counts either, so neither collapses to bare-string serialization.
- Schema rejects `runtime_token` without `runtime_url`, empty/whitespace values, and both fields on
  any provider other than `copilot`.
- Retained local calls require an owned native stdio runtime. `_managed_call` refuses an
  external `runtime_url`, including the ambient `COPILOT_PROVIDER_RUNTIME_URL`, and an injected
  external client. Keep this guard scoped to managed calls; the unmanaged external runtime path
  remains supported. Each managed call registers its process scope and uses targeted workspace
  release as described in the [local retained workspace design](../../design/local-retained-workspace.md).

### Dead spawned runtime recovery (#483)

- `_ensure_client_started` runs under `_start_lock`. When the client is already started it checks
  `_runtime_is_dead()` and, if the spawned child exited, `_restart_spawned_runtime()` rebuilds the
  client before returning, so the next SDK call lands on a fresh runtime.
- The rebuild MUST set `_client = None` and `_started = False` before building and starting the
  replacement, so a failed spawn (for example OOM) never leaves a never-started client marked
  started.
- `_MAX_CONSECUTIVE_RUNTIME_RESTARTS` (fixed, not configurable) caps restarts with no intervening
  successful agent call; the counter resets on a successful execute call and on `close()`. Auxiliary
  callers of `_ensure_client_started` can increment it without resetting it. Exceeding the cap
  raises a non-retryable `ProviderError`.
- An externally owned runtime (`runtime_url`) is never respawned: `_spawned_runtime_process` returns
  `None` for it.
- `_spawned_runtime_process` reads the SDK's `_cli_process` (the spawned child; `None` for attached
  TCP and in-process FFI). `_fix_pipe_blocking_mode` reads `_process` (the transport: a socket
  wrapper in TCP mode, an FFI adapter with its own `poll()`). Do not unify them onto `_process`; FFI
  mode would then look like a killable child. A missing `_cli_process` on a started spawned client
  warns once.
- Tests: `tests/test_providers/test_copilot_runtime_recovery.py`.

### Per-agent tools allowlist (#585)

- Copilot declares `workflow_tools_passthrough=True` and MUST forward the resolved list as
  `available_tools` on both `create_session` and `resume_session`. Both use one value computed by
  `src/conductor/providers/copilot.py::copilot_tool_allowlist`, so the two paths cannot drift.
- Semantics: an explicit agent list, including `tools: []`, is enforced; an omitted agent `tools:`
  inherits a non-empty workflow list; an omitted agent list with an omitted or empty workflow list
  returns `None` and keeps the SDK default catalog. The user table is in [workflow
  syntax](../../workflow-syntax.md#agent-level-tools).
- MCP tool names: Conductor names them `server__tool`, the Copilot runtime registers `server-tool`.
  A name whose prefix is an attached MCP server (workflow or plugin `extra_mcp_servers`) is sent as
  `mcp:server-tool`; anything else (built-ins) passes through. Servers match longest-first so a
  server name containing `__` still resolves. Forwarding untranslated names hides the allowed tool.
- Tests: `tests/test_providers/test_copilot_tools_allowlist.py`.

### Routing preferences: Fusion and Auto tiers (#637)

- `CapiSessionOptions` (sent as `github.capi`) carries `fusion_tier`; SDKs that predate it drop
  unknown `capi` keys silently, so the SDK floor is the guard.
- One resolver, `src/conductor/providers/copilot_routing.py::resolve_routing_preference`, owns the
  precedence: an agent `fusion_tier`/`auto_tier` replaces both runtime defaults as a unit and must
  suit the model (`fusion_tier` needs `fusion` or `auto`, `auto_tier` needs `auto`); a default applies
  only to a matching routed model. The schema, static validator, executor, Copilot and `aca`
  providers, and the runner use it or its compatibility check; do not re-derive the rules.
- `CopilotProvider._routing_preference` sends the result as `capi={"fusion_tier": ...}` or
  `capi={"auto_tier": ...}` on create, resume and dialog sessions, and omits `capi` when nothing
  resolves so runtime defaults and persisted resume tiers survive. Managed continuations resume with
  the stored session kwargs, so they carry the same `capi`. A failed resume falls back to create with
  the same `capi`; a preference is never dropped to make a call succeed.
- BYOK custom routing (`has_custom_routing()`) refuses any resolved preference. `runtime_url` is a
  transport, not SDK remote/cloud sessions, and does not refuse.
- The Fusion-to-Auto tier mapping is runtime-owned; never hard-code HydraFusion routes. Deprecated
  HydraFusion model and tier identifiers pass through unchanged.

### Usage and pricing

- `assistant.usage` fires once per API call; totals accumulate across calls. A repeated event is
  deduplicated by `api_call_id`, falling back to `provider_call_id`, then `service_request_id` (all
  optional in the SDK schema; with none present the event counts as a new call).
- Parse-recovery calls add to all four billing counters, while `last_call_input_tokens` is replaced
  by the latest call's value, not summed.
- `CopilotProvider.get_model_pricing` derives USD from the SDK's `billing.token_prices` (AI Credits,
  `_COPILOT_USD_PER_CREDIT`, an observed 100 credits = $1). It MUST never raise; a missing or
  malformed price returns `None` so cost falls back to the static table.
- Composite turns (`SDKResponse.composite`: a requested Fusion tier, any `session.fusion_*` or
  `assistant.fusion_*` event, or `assistant.usage` from more than one model) keep the configured
  selector as `AgentOutput.model` (`_attributed_model`). Their aggregate tokens MUST NOT be priced at
  the last constituent's rate, so routing selectors (`auto`, `fusion`, HydraFusion) get no provider
  price or context window; only a workflow `cost.pricing` entry prices them. Plain Auto reports the
  concrete model when usage names exactly one. Parse-recovery calls merge their model history into
  the same decision. Follow-ups account only for their own calls, while `_fusion_session_ids`
  retains the session's Fusion preference until a replacement is confirmed. Fusion
  attribution uses the configured selector (`fusion` or `auto`); a `cost.pricing` override must
  use that selector as its key.
- `_report_model_mismatch` warns (log plus an `agent_routing_warning` event with
  `reason: "model_mismatch"`, `configured_model` and `observed_models`) when a concrete configured
  model is not among the models `assistant.usage` reported, on agent turns and follow-ups. Routing
  selectors, composite turns and a missing usage model are never flagged, a `conductor/` BYOK
  prefix and case are ignored, and attribution is unchanged: a pricing alias still prices under
  the configured name.
- `session.fusion_completed` aggregate counts are a fallback used only when a turn produced no
  `assistant.usage`; they cover the same calls, so adding them would double-count. Never convert
  `total_nano_aiu` into a cost. A `degraded_reason` or `session.fusion_route_failed` logs a warning.

### Decision models

- `CopilotProvider.ask_decisions` (contract `DecisionProvider` in
  `src/conductor/providers/copilot_decisions.py`) answers `type: decision` steps through the
  public typed SDK surface: `client.rpc.models.list(ModelsListRequest(...)).decision_models` for
  the separate decision-model catalog and limits, and `client.rpc.decisions.ask(DecisionsAskRequest(...))`.
  `client.list_models()` is the chat catalog and is never used for decisions. No session is
  created and nothing is retried.
- It reuses `_ensure_client_started` and the owned/attached client (so dead-runtime recovery
  applies) and resets `_consecutive_runtime_restarts` after a successful decision RPC.
  `timeout_ms` is sent as the runtime-side `timeoutMs` deadline for `decisions.ask`;
  preparation, provider acquisition, startup and discovery are excluded. Acquisition and startup
  have separate 120-second bounds, discovery has a 30-second bound, and the local invocation
  wait allows `timeout_ms / 1000 + 2` seconds for transport grace. Workflow limits and
  cancellation abort the run rather than becoming fallback outcomes.
- `decision_refusal()` refuses custom BYOK routing (`has_custom_routing()`) without I/O, and
  `ask_decisions` checks it before sending anything: the sessionless RPC cannot use the
  per-session BYOK endpoint. `runtime_url` connections are supported.
- Authentication mirrors sessions: `_decision_github_token` forwards the in-memory
  `github_token` as `gitHubToken` to both `models.list` and `decisions.ask`, except for an
  external runtime.
- Discovery: a non-empty catalog is cached per client under `_decision_discovery_lock` and
  invalidated (`_invalidate_decision_catalog`) on runtime replacement, `close()` and
  `reset_for_generation()`. An absent catalog, an empty one or a discovery failure is never
  cached. An absent catalog is not proof the `DECISIONS_API` flag is off; the runtime's
  `decisions.ask` answer stays authoritative. With a catalog, structural limits (question,
  option and level counts, JSON depth, serialized bytes excluding the credential) are checked
  before sending; tokenizer-dependent budgets are left to the runtime.
- Results are validated (completeness, order, names, kinds, probability shapes) without repair;
  `JsonRpcError.data` is parsed as `DecisionErrorData`, an unknown method maps to `unsupported`,
  and malformed answers to `upstreamProtocol`.
- Usage: `DecisionUsage` is preserved verbatim in the step output and mapped to `AgentOutput`
  accounting (cached tokens are a subset of input, reasoning tokens are already in output).
  Decision models carry no catalog prices; the engine records them without the pricing hook.
- Tests: `tests/test_providers/test_copilot_decisions.py` (real SDK dataclasses over a fake
  JSON-RPC transport).

### Other Copilot-specific rules

- Structured output: explicit in-session recovery loop with `max_parse_recovery_attempts` (default
  5); see the shared rules in [providers](../providers.md).
- `runtime.tool_output` maps to the SDK `large_output` option (`_large_output_config`): `max_chars`
  becomes `max_size_bytes` 1:1, `enabled: false` and `spill_to_file: false` both send `{"enabled":
  False}` (the latter warns), and `output_directory` is set only for an explicit `spill_dir`. No
  `agent_tool_output_truncated` event is possible here.
- Native OTel spans: the client is built with telemetry only for a spawned runtime under HTTP OTLP
  (`_build_client_telemetry`); gRPC warns once per run.
- Reasoning effort is validated per model against `supported_reasoning_efforts`
  (`_validate_reasoning_effort_for_model`).

## Change checklist

- [ ] New routing field: added to `_check_field_compatibility`, `has_custom_routing` /
      `has_structured_config`, `_resolve_sdk_provider_config`, and the configuration doc table.
- [ ] Model-entry change (`byok_model`, `byok_model_limits`) re-sent on create, resume, failed-resume
      fallback, dialog and managed continuation, and pinned to `ProviderModelConfig`.
- [ ] Session kwargs change applied to create, resume, and dialog paths, and mapped to its SDK
      option group in `_sdk_session_options`. An access-relevant option also joins
      `_access_fingerprint`, and `_keyed_resume_options` sends it even when empty.
- [ ] Anything touching `_client`/`_started` keeps the invalidate-before-rebuild order and
      invalidates the decision-model catalog.
- [ ] Allowlist change covered in `tests/test_providers/test_copilot_tools_allowlist.py` for both
      create and resume paths.
- [ ] Usage change keeps dedup and the single-call `last_call_input_tokens` rule.
- [ ] Routing change keeps create, resume, dialog and continuation parity and is covered in
      `tests/test_providers/test_copilot_routing.py` (kwargs) and
      `tests/test_providers/test_copilot_managed_workspace.py` (real-SDK camelCase wire).

## Rationale and evidence

**No ambient key fallback.** Sending a personal `OPENAI_API_KEY` to whatever `base_url` points at is
a credential leak; users opt in by setting `api_key` explicitly, typically to an
environment-variable reference.

**Separate runtime axis.** Runtime transport and per-session model routing are independent, so an
orchestrator can share one authenticated `copilot --headless` while still routing models.

**Restart cap (#483).** A runtime that keeps dying before any success (for example persistent OOM)
must fail fast instead of looping; success resets the counter, so long runs that legitimately
restart are unaffected.

**Allowlist (#585).** Before #585 the resolved list never reached the SDK, so every agent, including
`tools: []` reviewers, received the CLI's full catalog (shell, files, web, all MCP servers).

**Dedup.** Without accumulation a multi-turn agent billed only its final call; without dedup a
repeated event double-billed.

## Related references

- [Configuration: custom
  routing](../../configuration.md#custom-provider-routing-ollama--vllm--azure-openai)
- [Configuration: existing
  runtime](../../configuration.md#connecting-to-an-existing-copilot-runtime)
- [Workflow syntax: agent-level tools](../../workflow-syntax.md#agent-level-tools)
- [Telemetry](../../telemetry.md), [MCP tools](../../mcp-tools.md#tool-output-limits)
- [Configuration: Copilot Fusion and Auto
  routing](../../configuration.md#copilot-fusion-and-auto-routing)
- Examples: `examples/copilot-local-llm.yaml`, `examples/copilot-existing-runtime.yaml`,
  `examples/copilot-fusion.yaml`, `examples/copilot-session-key.yaml`
- [Providers (shared contract)](../providers.md)
