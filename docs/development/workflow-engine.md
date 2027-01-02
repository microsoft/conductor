# Workflow Engine

How a workflow YAML becomes a running loop: config loading and validation, context modes,
routing, the engine-local step types, output validation, checkpoints and resume state,
continue-as-new generations, the `validator:` block, mid-run guidance, and the terminal
human-in-the-loop surfaces (gates and the Esc/Ctrl+G interrupt listener).

## When to read

- Editing `src/conductor/config/schema.py`, `src/conductor/config/loader.py` or
  `src/conductor/config/validator.py` (any new restriction or step field).
- Editing `src/conductor/engine/workflow.py`, `src/conductor/engine/context.py`,
  `src/conductor/engine/router.py`, `src/conductor/engine/limits.py`,
  `src/conductor/engine/checkpoint.py`, `src/conductor/engine/validator.py` or
  `src/conductor/engine/guidance.py`.
- Editing `src/conductor/executor/output.py`, `src/conductor/executor/set_step.py`,
  `src/conductor/executor/decision.py`,
  `src/conductor/executor/wait.py`, `src/conductor/executor/template.py` or
  `src/conductor/executor/template_values.py`.
- Adding a field to `LimitEnforcer` or to the checkpoint payload.
- Touching routing, `$continue` / continue-as-new, generations, or anything the
  generation boundary resets or preserves.
- Editing `src/conductor/gates/` or `src/conductor/interrupt/listener.py`.
- Execution backends, bundles and secret resolution are covered in
  [execution backends](execution-backends.md); skills and plugins in
  [plugins and skills](plugins-and-skills.md).

## Required invariants

### Config loading and validation

- `conductor run` and `conductor resume` NEVER call the cross-reference validator
  (`src/conductor/config/validator.py::validate_workflow_config`); they only get Pydantic schema
  validation via `src/conductor/config/loader.py`. Only `conductor validate`
  (`src/conductor/cli/validate.py`) runs the static checks. Therefore every new restriction that
  must hold at run time MUST also be enforced at run time (executor, engine or provider), not
  only in the validator. Existing pairs to copy: `src/conductor/executor/agent.py::AgentExecutor`
  (`_reject_unsupported_skills`, `_reject_discovery_without_native_skills`,
  `_reject_unsupported_plugins`, `_reject_unfilterable_agents`,
  `_reject_unsupported_settings_dir`) and `src/conductor/providers/factory.py` for temperature.
- Steps are a discriminated union (`src/conductor/config/schema.py::StepDef`) and every variant
  is `extra="forbid"`. A field that only makes sense on LLM steps (`validator`, `skills`,
  `plugins`, `session_key`, ...) belongs on `AgentDef` only; the other variants (`human_gate`,
  `questions`, `script`, `mcp`, `wait`, `set`, `terminate`, `workflow`) then reject it
  structurally. Do not add per-type "not allowed here" checks for such fields.
- Executable steps (`ExecutableStepBase`) are the only ones carrying `execution:`; engine-local
  steps reject it via `extra="forbid"`.
- Pydantic skips field validators on an already-built instance (`model_copy` nested in
  `WorkflowConfig`). Invariants that must survive revalidation need an after-model validator, as
  `TerminateStepDef.validate_termination` and `WaitStepDef` do.
- Include provenance (`!file` / `!yamlfile`) is recorded per load; the recorder is reset at the
  same point the loader sets its base dir and file stack
  (`src/conductor/config/loader.py::load_config_with_graph`, `IncludedFilesGraph`). The bundle
  collector depends on this graph.
- Validator-side checks for secrets and Docker profiles live in
  `src/conductor/config/validator.py::_validate_secret_references` and
  `src/conductor/config/validator.py::_validate_docker_profiles`; their semantics are described in
  [execution backends](execution-backends.md).

### Context, routing and tool resolution

- Context modes (`src/conductor/engine/context.py::WorkflowContext`): `accumulate` (default, all
  prior outputs), `last_only` (previous step only), `explicit` (only declared `input:`; a missing
  non-optional input raises `KeyError`).
- `WorkflowContext.store` accepts any JSON-safe value, not just dicts (set steps store scalars and
  lists). `step.output` returns a scalar verbatim; `step.output.field` on a non-dict output MUST
  raise a clear `KeyError` (`_add_agent_input`).
- Routes (`src/conductor/engine/router.py::Router`): the first matching `when` wins; a route with
  no `when` always matches. Conditions are Jinja2 first, then `simpleeval` arithmetic. Only the
  selected route's `output` or `with` templates are rendered.
- `$end` and `$continue` are reserved targets (`src/conductor/config/schema.py`,
  `RESERVED_ROUTE_TARGETS`) and cannot name a step. `RouteDef.validate_continuation` allows
  `with` only on `$continue` and forbids `output` there; `WorkflowConfig.validate_references`
  rejects `$continue` where the engine never evaluates it (parallel members, for-each inline
  agents, human gate `routes` / option `route`, questions `abort_route`).
- Parallel / for-each `failure_mode`: `fail_fast` (default), `continue_on_error`,
  `all_or_nothing`. Only `for_each` also accepts [`collect_errors`](../dynamic-parallel.md#collect_errors).
  It requires unique resolved keys and routes even when all items fail recoverably.
  `_can_collect_item_error` uses `failure_kind_of` for provider failures; never infer a
  classification from error text. Keep gate refusals and cancellation ahead of item handling.
- Tool resolution (`src/conductor/executor/agent.py::resolve_agent_tools`): omitted `tools:` = all
  workflow tools, `[]` = none, a list = that subset (must be declared at workflow level). How each
  provider honors the list is in [providers](providers.md).

### Sub-workflow paths and script route diagnostics

- `WorkflowEngine._resolve_subworkflow_path_uncached` passes an existing relative child file to
  `src/conductor/registry/cache.py::ensure_cached_workflow` before returning it: an existing cached
  YAML does not prove its declared `requires` are present. Ordinary local files pass through
  unchanged. Cache files no index entry names pass through only after valid source metadata and
  a parsed index establish that they are unindexed; metadata is required even for intact files,
  and a missing or unreadable cached index may require network access at the recorded SHA.
  A missing sibling still goes through `auto_fetch_relative_workflow`. Pinned by
  `tests/test_engine/test_subworkflow.py::TestCrossWorkflowRegistryRef`.
- When a script step's routing raises `TemplateError` or `ValueError` and the real
  `ScriptOutput.exit_code` is nonzero, the message is prefixed in place with the script name, exit
  code, and bounded last nonblank stderr line, ahead of the router's diagnostic. Type, metadata,
  suggestion, and `__cause__` are preserved; a nonzero exit is still not fatal on its own and
  lifecycle events are unchanged. JSON stdout fields named `exit_code`/`stderr` never affect it.
  Pinned by `tests/test_engine/test_script_workflow.py::TestScriptFailureLeadsRouteDiagnostics`.

### Engine-local step types

- `set` (`src/conductor/executor/set_step.py::SetExecutor`, engine helper
  `WorkflowEngine._run_set_step`): no LLM, no subprocess. `output_type` defaults to `auto`: safe
  YAML parse of the rendered string, then `_to_json_safe` (`datetime`/`date`/`time` to ISO 8601;
  any other non-JSON type, including non-string dict keys, raises `ExecutionError`). Explicit
  `string`/`number`/`integer`/`boolean`/`list`/`dict` is only valid with single `value:`, never
  with `values:` (schema-enforced). `_run_set_step` enforces `output:` schema in all three
  positions (main loop, parallel group, for-each) and emits `set_started` / `set_completed` /
  `set_failed`.
- `wait` (`src/conductor/executor/wait.py::WaitExecutor`): `asyncio.sleep` raced against the
  engine's `interrupt_event` so Esc/Ctrl+G cancels immediately; the workflow timeout cancels it via
  `src/conductor/engine/limits.py::LimitEnforcer.wait_for_with_timeout`. The context output
  contract is exactly `{"waited_seconds": float}` (#218); `requested_seconds`, `reason` and
  `interrupted` go to the event payload only. Do not add keys to the context output.
- `terminate` (`TerminateStepDef`): ends the run immediately, no routes evaluated. It has no
  `routes`/`tools`/`output`/`prompt`/`model` and is refused as a parallel-group member or a
  for-each inline agent (`src/conductor/config/validator.py`); route to it from the group instead.
  `output_template` values are rendered then passed through `_maybe_parse_json`.
  - `status: success`: exit 0, `workflow_completed` with `is_explicit: true`.
  - `status: failed`: raises `src/conductor/exceptions.py::WorkflowTerminated`; the engine emits
    `workflow_failed` with `is_explicit: true` and the rendered `output`, the CLI prints the output
    JSON and exits 1. It MUST NOT save an on-failure checkpoint and MUST delete the run's periodic
    checkpoints (explicit termination is non-resumable).
  - Inside a sub-workflow, a failed terminate is converted at the parent boundary to
    `SubworkflowTerminatedError` carrying `terminated_output` / `terminated_reason` /
    `terminated_by`; the parent treats it as an ordinary sub-workflow failure and its own
    `workflow_failed` does NOT inherit `is_explicit`.

### Decision steps

- `type: decision` (`src/conductor/config/schema.py::DecisionStepDef`, renderer
  `src/conductor/executor/decision.py::DecisionExecutor`, engine helper
  `WorkflowEngine._run_decision_step`) asks a Copilot decision model typed questions through the
  root provider's sessionless RPC ([Copilot](providers/copilot.md#decision-models)). It is
  dispatched from three sites: `_execute_loop`, `_execute_parallel_group` and
  `_execute_for_each_group` (whose upfront inline-type guard admits it). Keep them in sync.
- Eligibility: the effective root provider (registry `default_provider_type`, which reflects
  `--provider` and is shared by sub-workflows; in single-provider mode the instance must satisfy
  `DecisionProvider`) must be Copilot without custom routing.
  `_enforce_decision_eligibility` runs in both `run()` and `resume()` and again per invocation;
  `src/conductor/config/validator.py::_validate_decision_steps` is the static half, checked
  against `_root_runtime`. `_continuation_scope_errors` and `_continuation_placement_errors`
  include decision-only workflows (the root provider must support generation reset).
- Failure boundary: template, rendered-shape and eligibility errors raise (`agent_failed` /
  member / item failure). Provider acquisition (bounded locally) and every operational failure
  become a routable output with `ok: false` and a stable `error_kind`; an `ok: false` result
  completes the step normally and is never a parallel/for-each error. Workflow timeout and task
  cancellation propagate unchanged.
- Refusal invariant: any refused question makes the whole step `ok: false`, `error_kind: refused`,
  keeping every returned answer and the reported usage. Never manufacture answers or
  probabilities.
- Output keys `ok`, `error_kind`, `error`, `model`, `usage`, `outputs`, `errors` are reserved
  (`DECISION_RESERVED_OUTPUT_KEYS`). The contract reserves `outputs` and `errors`
  because unbound contexts use these keys to identify groups. Engine-bound
  contexts use configured group names.
  In an engine, `WorkflowContext.group_names`, bound from configuration, decides which outputs
  are group outputs; only a context that was never bound checks the keys.
- Accounting: reported usage is recorded exactly once through `UsageTracker.record` under the
  step name (for-each: `<group>[<key>]`) with an empty `PricingSource`, so only `cost.pricing` or
  the static table can price it; no usage reported means no row and a null cost. No chat-model
  context-window lookup is made.
- Events, checkpoints and continuation use the existing conventions: agent/member/item lifecycle
  events tagged `agent_type: decision` (plus `ok`, `error_kind`), outputs stored in context and
  checkpointed like any step, routing through `_follow_route`. No new event family.
- `decision` is in `_LOCAL_RENDER_AGENT_TYPES`: explicit mode exposes `workflow.input`, while prior
  outputs still require `input:` declarations.

### Output parsing and validation

- `src/conductor/executor/output.py::validate_output` is strict and MUST NOT coerce. It also
  validates `set` and `script` output, where reshaping an authored value would be surprising.
- Response normalization (non-object rejection, scalar-wrapper unwrapping) belongs in
  `src/conductor/providers/_output_shape.py::normalize_agent_output`, called by providers inside
  their recovery loop; see [providers](providers.md).
- `parse_json_output` wraps JSON syntax errors in `ValidationError`, so callers cannot tell
  syntax from schema failures by exception type alone; split them by which call failed.

### Agent lifecycle events

- An `Exception` escaping sequential LLM primary dispatch emits one `agent_failed` before
  propagation. `WorkflowEngine._execute_loop` wraps primary dispatch (executor acquisition,
  guidance/callback preparation and `_execute_primary_agent`) in a narrow `except Exception` that
  emits `agent_failed` (`agent_name`, `elapsed`, `error_type`, `message`) through `_emit`, then
  re-raises with a bare `raise` when no applicable `on_failure` route exists. In that case, the
  original exception (type, traceback, `TemplateError`
  metadata, suggestion and cause) reaches the outer handlers unchanged, and they still own
  `workflow_failed` and the failure checkpoint.
- This boundary excludes cancellation and subsequent processing, including dialog and local
  validation; it does not guarantee a terminal event for every `agent_started`.
- Failures after `agent_completed` (routing conditions, `$end` output rendering, limits, budget)
  MUST NOT be attributed to the completed agent, and failures before `agent_started` (such as an
  exhausted iteration budget) MUST NOT fabricate an `agent_failed`. Keep those phases outside the
  dispatch boundary. `asyncio.CancelledError` and other `BaseException`s bypass it.
- Executor-level code (`AgentExecutor.execute`) does not emit lifecycle events: parallel,
  for-each, script, terminate and retry callers own their own `*_failed` events.

### Failure routing (`on_failure`, #698)

- `AgentDef.on_failure` (`OnFailureDef`, one literal `to`) is sequential-only. Targets and
  placement are checked by one shared helper, `src/conductor/config/schema.py::on_failure_errors`,
  used by `WorkflowConfig.validate_references`, `validate_workflow_config` and the engine's
  `_enforce_failure_routes` in both `run()` and `resume()`; `_execute_parallel_group` and
  `_execute_for_each_group` (before its empty-array return) refuse members that declare it, so a
  `model_copy` cannot bypass the rule. `$continue` is never a failure target.
- The transition lives at the primary dispatch boundary (and the CLI interactive re-execution in
  the partial-output path) via `_record_agent_failure` and `_take_failure_route`. A failure is
  routed only when `failure_kind_of(exc)` is set and the execution session is not sealed;
  everything else keeps the existing `agent_failed` + re-raise behavior, byte for byte. Never wrap
  success routing, final-output rendering, dialog or the validator's fail-open processing.
- A handled failure emits exactly one `agent_failed` (plus `handled`, `error_kind`, `on_failure`),
  stores `{kind, message}` with `WorkflowContext.store_failure` (removing any stale output),
  counts one `LimitEnforcer.record_execution`, clears its in-flight attempt, and sets
  `_current_agent_name` to the handler synchronously before any await. Then
  `_take_failure_route` checks timeout and budget, emits `route_taken` (`on_failure: true`) and
  runs the between-step interrupt check. It never evaluates success routes and never fabricates
  `agent_completed` or usage.
- Topology (`build_workflow_started_data`, `_build_static_subworkflow_topology`) and dry-run plans
  (`_trace_path`) include failure edges with the display-only `when: on_failure`
  (`ON_FAILURE_ROUTE_LABEL`); it is never passed to `Router`.
- Context: `WorkflowContext.agent_errors` is serialized only when non-empty (additive, protected in
  `_CHECKPOINT_PROTOCOL_KEYS`, validated on load) and reset at a generation boundary.
  `error_sources` is bound from configuration (construction, `set_context`, generation install)
  so `input: a.error` keeps its legacy `a.output.error` meaning for agents without `on_failure`.
  Trimming never drops the failure the handler is about to read.
- No checkpoint is written for a handled failure; the loop-top periodic save or a later failure
  checkpoint persists it (at-least-once recovery).

### Checkpoints

- For a non-OCI run with Apple as the effective default, persist
  `required_default_provider` with both failure and periodic checkpoints.
  Restore that default before constructing the registry. Reject a conflicting
  choice instead of sending the original inputs to the YAML's cloud default.
  This pins provider selection, not a model session. OCI continues to use
  its own resume contract.
- Failure checkpoints are written from the engine's exception handlers
  (`_save_checkpoint_on_failure`); periodic and failure saves share `_write_checkpoint`, which
  must never raise (`_collect_provider_sessions` isolates each provider's `get_session_ids()` /
  `get_resume_records()` so one raising provider costs only its own sessions).
- Provider sessions (#722). `provider_resume_sessions` holds serialized
  `src/conductor/session_resume.py::ResumeRecord`s, written only for unfinished invocations of the
  checkpoint's current step (`_eligible_resume_records`: same root workflow, generation, step,
  `WorkflowContext.current_iteration` and primary phase, not in `_settled_invocations`). A
  completed step has already advanced the iteration, so a gate, a later step or a loop-back to a
  same-named agent never exports an earlier invocation's session. Identities come from
  `_recovery_identity` at dispatch (sequential agents, parallel members by name, for-each items by
  key and index) and only the first `_execute_primary_agent` dispatch carries one; validator,
  dialog and guidance re-runs never do. Group members whose output the group accepted, and
  `on_failure`-handled failures, are settled. `copilot_session_ids` now only carries explicit
  `session_key` continuity; providers with structured recovery never contribute their
  per-agent-name maps.
- Cancellation lifetime: a Stop/Kill unwinds the provider call before `handle_dashboard_stop`
  saves, so unfinished records MUST survive task teardown; nothing clears them on cancellation.
  A restored record not yet consumed (the step has not dispatched) is re-exported by the next
  checkpoint, including the loop-top periodic save; records for providers the registry has not
  created yet come from `ProviderRegistry.pending_resume_records()`.
- `WorkflowEngine.resume(checkpoint=...)` restores records through `_restore_resume_records` for
  registry and single-provider engines. Malformed, redacted or ineligible records are dropped with
  a warning and those invocations start fresh; nothing ever authorizes reuse by agent name. Nested
  workflows restart from their entry point on resume, so sub-workflow engines never get recovery
  identities and their agents start fresh Copilot/Hermes sessions; explicit Claude `session_key`
  continuity is still restored. `_reset_generation_resources` clears
  settled invocations and providers clear their ledgers at a continue-as-new boundary. Recovery
  stays at-least-once: a resumed session can repeat tool side effects.
- Periodic checkpoints (`runtime.checkpoint`, `CheckpointConfig`; off unless `every_agent` or
  `every_seconds` is set) are saved ONLY from `_maybe_save_periodic_checkpoint()` at the top of
  `WorkflowEngine._execute_loop`. At that point prior outputs are committed and
  `_current_agent_name` is the step about to run, so resume semantics equal a failure checkpoint.
  Do not add other save sites.
- Periodic checkpoints are root-engine only (`_periodic_checkpoints_active`:
  `_subworkflow_depth == 0` and enabled), skip the first boundary of a fresh run
  (`current_iteration == 0`), and use `_periodic_checkpoint_due` (`every_agent` OR an
  `every_seconds` throttle; the first save always fires).
- A failed periodic save MUST NOT disrupt the run and MUST be surfaced: write + emit + rotate are
  wrapped, and failure calls `_record_periodic_checkpoint_failure`, which emits
  `checkpoint_save_failed` with a `consecutive_failures` count.
- Deletion is scoped to `trigger == "periodic"` AND an exact `run_id`
  (`src/conductor/engine/checkpoint.py::CheckpointManager._delete_periodic_checkpoints`); failure
  checkpoints and other runs are never touched. `rotate_periodic_checkpoints` is a no-op for
  `keep_last < 1` (schema bounds it to 1..100); `cleanup_periodic_for_run` deletes all.
- `_cleanup_run_periodic_checkpoints()` runs only at non-resumable terminal outcomes: clean
  completion of `run()`/`resume()`, an explicit `status: failed` terminate, and
  `MaxGenerationsError`. An unexpected failure leaves periodic checkpoints next to the failure
  checkpoint. For a continuation-enabled root it calls
  `CheckpointManager.cleanup_recovery_for_run`, which deletes the run's `continuation` and
  `periodic` checkpoints (never `failure` ones) whether or not periodic checkpointing is on.
- `trigger` (`CheckpointTrigger = Literal["failure", "periodic", "continuation"]`) is additive:
  no `CHECKPOINT_VERSION` bump, and a missing/unknown on-disk value normalizes to `"failure"`.
  Keep new checkpoint fields additive the same way.
- The narrow exception is #697: checkpoint v2 requires `working_dir_base`, the original
  run's host base, as a native absolute path. A v1 checkpoint cannot supply a trustworthy
  base, and defaulting it to the resume directory would be unsafe. Listings and resume
  discovery can see v1 metadata, but executing a selected v1 is refused without falling back
  to an older checkpoint. Automatic rotation and cleanup leave v1 files alone. Managed
  execution still uses the verified workspace. A save is refused if redaction would change
  the base. This does not change the additive rule for ordinary compatible additions.
- `find_latest_checkpoint` returns the newest by microsecond `created_at`, never by filename
  (same-second periodic files would otherwise win).
- Dashboard Stop/Kill can cancel the engine task from
  `src/conductor/cli/run.py::_execute_with_stop_signal`, bypassing the engine's handlers. After
  draining the task the CLI calls `WorkflowEngine.handle_dashboard_stop`, which writes a
  best-effort checkpoint and emits one `workflow_failed` with `stopped_by_user: true` plus
  `checkpoint_path` or `checkpoint_unavailable_reason` (#245). Its idempotence flag is
  `_dashboard_stop_handled`; NEVER key it on `_last_checkpoint_path`, which periodic saves also
  set.
- Any new top-level checkpoint key or `to_dict()` key MUST be added to
  `src/conductor/engine/checkpoint.py::_CHECKPOINT_PROTOCOL_KEYS`, or secret scrubbing can rename
  it and make the checkpoint unloadable (`tests/test_engine/test_checkpoint_redaction.py`).
  `provider_resume_sessions` is additive (no `CHECKPOINT_VERSION` bump, omitted when empty, loads
  as `[]`; a malformed value loads as `[]` with a warning) and is a preserve-all-keys path, so
  its record keys keep their names while values are scrubbed.
- Workspace lifecycle fields (`workspace`, `resume_contract`, `interrupted_step`) are additive
  and omitted for legacy runs. On retained resume, `WorkflowEngine.resume(checkpoint=...)`
  validates workflow, environment, manifest and bundle digests before attaching a workspace or
  dispatching a step; `src/conductor/cli/run.py::resume_workflow_async` must pass the checkpoint
  through, including the background-run path.
- A recorded non-null bundle digest is compared with the newly collected bundle; a recorded null
  digest isn't treated as a non-null digest. Retained local attach verifies the original idle
  incarnation and never repairs a missing identity or restages retained edits. An interrupted
  attempt remains unknown, so restart policy determines whether to rerun or refuse it.
  Runtime handles and bindings aren't checkpoint fields. See
  [local retained workspace design](../design/local-retained-workspace.md).

### LimitEnforcer resume state

- Persistent fields (survive resume) go in both
  `src/conductor/engine/limits.py::LimitEnforcer.to_dict` and `from_dict` deserialization: today
  `current_iteration`, `max_iterations`, `execution_history`, and `lifetime_iterations` (written
  only when non-zero; iterations of completed generations).
- Transient fields (fresh each run) are NOT serialized; they are keyword-only, required
  `from_dict` parameters sourced from the current config: today `timeout_seconds`, `budget_usd`,
  `budget_mode`. Do not give them defaults. Update the single call site in
  `src/conductor/cli/run.py::resume_workflow_async`.
- The budget-warning state (`_budget_last_emitted_usd`) is not in `to_dict`; continuation-enabled
  runs persist it in the checkpoint `accounting` block via `accounting_state()` /
  `restore_accounting_state()` (see [continue-as-new](#continue-as-new)).

### Continue-as-new

A root route to `$continue` starts a new generation of the same run
(`src/conductor/engine/workflow.py::WorkflowEngine._continue_as_new`). User contract:
[workflow syntax](../workflow-syntax.md#continue-as-new).

- **One transition point.** Every routable step and group hands its selected route to
  `_follow_route`; only it calls `_continue_as_new`. Do not add a second continuation path.
- **Boundary ordering.** `_continue_as_new` MUST, in this order: (1) check timeout, budget and
  `max_generations` against the completed generation; (2) build the candidate state (context via
  `WorkflowContext.next_generation_inputs` / `for_next_generation`, limits via
  `LimitEnforcer.reset_for_generation`, compacted usage) before any reset; (3) await
  `_reset_generation_resources`; (4) save the `continuation` checkpoint from the candidate
  snapshot (file-backed workflows); (5) install the candidate, sync the emitter annotation and
  emit `run_continued` synchronously, with no `await` in between. A failed reset or checkpoint
  save raises before the entry point runs.
- **Resource reset.** `_reset_generation_resources` closes pooled MCP step servers strictly
  (`close(strict=True)`, failures raise), calls `ProviderRegistry.reset_for_generation` (or the
  single provider's `reset_for_generation`; contract in [providers](providers.md)), and calls
  `ExecutionSession.discard_completed_generation_views`. It MUST NOT call `begin_generation` or
  `finalize_leases`: the run, its leases, redactor and root task are still live.
- **Carries.** `src/conductor/executor/template_values.py::render_carried_inputs` renders only the
  selected route. Next inputs are a deep copy of `context.original_inputs` (default-applied
  first-generation inputs) overlaid with that route's carries, never the previous generation's
  inputs. A declared `string` input keeps the rendered text verbatim; other types use the
  set-step `auto` rule, then are type-checked.
- **Reset vs. preserved.** Reset: outputs, context history, iteration counter/history, human
  max-iteration extensions (`max_iterations` returns to the configured value), applied guidance,
  provider sessions, MCP step servers. Preserved: run id, event log, dashboard, instructions
  preamble, queued (not yet applied) guidance in the `GuidanceChannel`, the timeout deadline,
  cumulative usage and budget-warning state.
- **Checkpoint fields.** Additive, no `CHECKPOINT_VERSION` bump, written only by
  continuation-enabled roots: top-level `generation` and `accounting`
  (`{version: ACCOUNTING_VERSION, usage, limits: {budget_last_emitted_usd}}`), context
  `generation` and `original_inputs`, limits `lifetime_iterations`. All are in
  `_CHECKPOINT_PROTOCOL_KEYS`. Loading normalizes a generation recorded at either level into both
  checkpoint metadata and context; conflicting values are rejected. Accounting-v1 requires
  `usage.agents`, `usage.lifetime`, every serialized row and totals field, and a `limits` object
  containing `budget_last_emitted_usd`; monetary values and durations must be finite and
  nonnegative (nullable fields may be null). Only an absent legacy accounting block gets
  fresh-window defaults; malformed present state is rejected as corrupt before installation
  (`_validate_continuation_blocks`), never silently reset. A legacy generation defaults to 1.
- **Boundary checkpoint.** The `continuation` checkpoint is mandatory, independent of
  `runtime.checkpoint`, has empty provider session maps and `current_agent` = entry point, and
  does not emit `checkpoint_saved`. `CheckpointManager.retain_latest_continuation` keeps only the
  newest one per exact run id, after `run_continued` is emitted. The periodic iteration-zero skip
  also applies at the first boundary of a new generation.
- **Terminal cleanup.** Success, an explicit failed terminate and `MaxGenerationsError` delete the
  run's continuation and periodic checkpoints, preserving older failure checkpoints.
  `MaxGenerationsError` occurs only on an attempt to continue beyond the configured ceiling:
  `workflow_failed` with `generation` / `max_generations`, no new failure checkpoint.
  Older failure checkpoints remain selectable; successful resume also deletes the selected
  checkpoint, regardless of trigger.
- **Scope enforcement.** `_enforce_continuation_scope` runs in `run()` and `resume()` before
  dispatch, because `conductor run` skips the static validator; it uses resolved placements and
  effective providers (`supports_generation_reset`, which refuses an external Copilot runtime).
  Child engines of a continuing root get `_continuation_local_only=True` and are checked before
  they dispatch; a sub-workflow that routes to `$continue` is always refused. Keep
  `src/conductor/config/validator.py::_validate_continuation` in sync.
- **Interruption.** Post-route `_check_interrupt` calls run after `_follow_route` returns, so they
  see the committed new generation and its entry point; a SKIP cannot replace a pending
  `$continue` with a target from the old generation.
- **Resume.** `resume()` restores (never increments) the generation, backfills
  `original_inputs` for pre-continuation checkpoints, and calls `restore_accounting` when the
  caller has not. Current inputs include carries; original default-applied inputs remain a
  separate base for future generations. Accounting restores only the selected snapshot, not
  later spending. Delivery is at-least-once: recovery uses the latest successfully written
  checkpoint unless another is selected; resource resets already performed are not rolled back.
- **Events.** For continuation-enabled roots, `WorkflowEventEmitter.set_generation` annotates
  every event with `data.generation` before redaction; legacy runs get no key. `run_continued`
  is not terminal and not a second `workflow_started`.

### Validator block

- `validator:` (`src/conductor/config/schema.py::ValidatorConfig`, `AgentDef` only) runs
  `src/conductor/engine/validator.py::OutputValidator`: a second LLM call through
  `provider.execute` with `tools=[]`, `suppress_mcp_servers=True` and a `{passed, issues}` schema.
- It is fail-open: a raising or unparseable validator call counts as a pass with a logged warning
  (`ValidationOutcome.errored`). Never make it fail-closed.
- Model configuration preflight precedes that boundary. `_apply_validator` renders a templated
  agent or `validator.model` (`_render_auxiliary_models`; graders call the provider directly, not
  through the executor that renders the primary) and calls the shared provider's no-I/O
  `validate_model` with the grader's effective model before entering the fail-open `try`.
  `_handle_dialog` does the same for the dialog model before its own fail-open handling. A
  rejection there (for example a Copilot model missing from an exhaustive
  `runtime.provider.model_limits`) fails the step instead of becoming a passed validation or a
  skipped dialog. Invocation, timeout and parsing failures keep the fail-open contract. Pinned by
  `tests/test_integration/test_copilot_model_limits.py`.
- `max_retries` is `Field(default=1, ge=0, le=1)`: hard cap of one re-run; `0` = report only.
  The second output is final; there is no second validation loop.
- On failure with retries left, `WorkflowEngine._apply_validator` re-runs the primary once with a
  `## Validation feedback` section. If the output carries `continuation_state`, it continues that
  conversation with the feedback as the only new user turn (no prompt re-render, no
  skills/instructions prefix); otherwise it rebuilds the prompt statelessly. The provider-side
  contract for `continuation_state` is in [providers](providers.md).
- Wired into the main loop, parallel groups and for-each, each guarded by
  `agent.validator and not output.partial`. For-each passes `usage_label` so usage rows match
  `<group>[<key>]`.
- Usage: the grading call and any discarded first attempt are recorded under
  `"<agent> (validator)"`; the primary row is the effective output.
- Events (through the per-agent `event_callback`, so for-each events carry `item_key`):
  `agent_validator_start`, `agent_validator_complete` (`passed`, `issues`, `errored`, `tokens`,
  `cost_usd`), `agent_validation_failed` (`issues`, `will_retry`). The dashboard renders them; see
  [dashboard](dashboard.md).

### Mid-run guidance

- `src/conductor/engine/guidance.py` is a leaf with no conductor imports, so `web/` can depend on
  it without importing the engine. It owns `GuidanceChannel` (buffer + `asyncio.Event`),
  `MAX_GUIDANCE_CHARS` (10,000) and `validate_guidance_text`, the single bound shared by
  `POST /api/guidance` and `resume --guidance` (`src/conductor/cli/run.py`).
- `WorkflowEngine.add_user_guidance(text, source=...)` is the ONLY place guidance is applied to
  context and `guidance_applied` emitted. The TTY interrupt path, dashboard drains and
  `resume --guidance` all go through it.
- `submit_guidance` only queues (it is the dashboard sink). Sub-workflow engines share the
  parent's channel (`_guidance_channel=`).
- Two drain points:
  1. `_drain_pending_guidance()` at the top of `_execute_loop`, right after the periodic
     checkpoint call, so every step type sees it. Root-only (`_subworkflow_depth == 0`):
     draining at every depth would let concurrent for-each sub-workflows race for one queued
     sentence.
  2. A guidance wait-arm in `_handle_web_pause`, active at every depth. Ordinary pauses
     consume already queued guidance. If replay could repeat Apple tool work, keep the
     text but require a fresh Resume or post-pause submission. Arm that wait before
     emitting `agent_paused`. `drain()` is destructive: a sibling that received no text
     must not treat the broadcast as permission to repeat a tool.
- `_handle_web_pause` returns `WebPauseOutcome(handled, guidance)` so the caller can try
  `_send_guidance_followup` before re-executing.
- Usage: an interrupted attempt whose output is not kept, and the answer a dialog replaces, are
  recorded under the agent's own name through `_record_dropped_attempt`, so their cost counts
  toward the budget.
- Parallel and for-each members render with the current `guidance_section`.
- Applied guidance lives in `WorkflowContext.user_guidance` and is dropped at a continue-as-new
  boundary; text still queued in the channel is not drained there and is applied at the new
  generation's first loop-top drain.
- HTTP and CLI surfaces are described in [dashboard](dashboard.md) and
  [CLI and runs](cli-and-runs.md).

### Gates and interrupt

- Gate policy (`src/conductor/gate_policy.py`, a leaf) is `wait`, `skip` or `fail`.
  `WorkflowEngine(gates=...)` normalizes it with `skip_gates` (a conflicting pair is a
  `ConfigurationError`), keeps `skip_gates` true only for `skip`, and passes `gates=` to both
  child-engine constructors. Under `fail`, every human decision point raises
  `HumanGatePolicyError` (a `HumanGateError`) carrying the gate name and the rendered prompt,
  before anything is presented: the `human_gate` step (before `gate_presented`), a non-empty
  `questions` node (before `questions_presented`), `_resolve_human_prompt`,
  `_resolve_max_iterations_gate` (`gate_name="max_iterations"`, after `iteration_limit_reached`,
  so the resolved event still closes the gate as aborted) and a triggered dialog. `skip`
  auto-selects in `_resolve_human_prompt` before any background web-only wait is chosen;
  questions keep their honest skipped answers.
- A policy refusal is the run's outcome, not a recoverable step error: `_handle_dialog`
  re-raises it ahead of its fail-open `except Exception`, and parallel and `for_each` groups
  re-raise it (found through the cause chain with `find_gate_policy_error`) under every
  `failure_mode`, including a partially successful `continue_on_error` group. Cancellation and
  draining are unchanged. It reaches `workflow_failed` and the terminal record through the
  ordinary failure and redaction paths. Pinned by `tests/test_engine/test_gate_policy.py`.

- `src/conductor/gates/human.py::read_multiline_lines(console, *, sentinel)` is the single
  blocking multi-line reader for both the human gate (`MULTILINE_SENTINEL`, `.`) and dialog gate
  (`DIALOG_SUBMIT_SENTINEL`, `/send`). `sentinel` stays keyword-only and required. It returns
  `(text, hit_eof)`: EOF with no text is a dismissal; the sentinel with no text is an empty
  submission. Trailing blank lines are dropped but a whitespace line is kept (pasted code).
- Dialog (`src/conductor/gates/dialog.py`): a tty turn reads multi-line; off a tty it falls back
  to single-line `Prompt.ask`. `_reads_multiline_turn()` is the one predicate for that rule and
  `_display_dialog_start` gates its sentinel hint on it.
- Submission guards compare stripped text (`not text.strip()`), never `== ""`, or whitespace is
  dispatched as a turn and Ctrl-D becomes a submission.
- `src/conductor/interrupt/listener.py::KeyboardListener` reads stdin on a daemon thread
  (delivering via `call_soon_threadsafe`, not abandoned executor futures), disambiguates bare Esc
  from escape sequences with a 50 ms read-ahead, captures the original tty settings once per
  process, and restores them from its SIGTERM handler (#290). Tests:
  `tests/test_interrupt/test_listener.py`, `tests/test_interrupt/test_listener_pty.py`.
- Gate UI goes through `src/conductor/console.py` primitives; see
  [console output](console-output.md).

### Gate timeouts and response arbitration

User contract: [gate timeouts](../workflow-syntax.md#gate-timeouts) and
[questions timeouts](../workflow-syntax.md#questions-timeouts) (#700).

- **Scope.** Only `HumanGateStepDef.timeout` and `QuestionsStepDef.timeout`. The max-iterations
  prompt, dialogs and the interrupt prompt never time out. `conductor run` does not validate, so
  `WorkflowEngine._open_human_gate_activation` / `_open_questions_activation` render `after` and
  fallback text and check the fallback (`questions_mod.timeout_fallback_blockers`) before
  `gate_presented`/`questions_presented`; the static checks in
  `src/conductor/config/validator.py::_validate_questions_timeout` are the advisory half.
  `resolve_gate_timeout_seconds` is the one parser: empty or `0` disables, malformed, negative
  or non-finite raises. `--skip-gates` returns before any activation is opened.
- **Activation identity.** One `_GateActivation` per gate execution (a `questions` step keeps one
  across answers, Back, rejections and the review). Its `deadline` is absolute Unix time from the
  injectable `_gate_clock`; every presentation gets a fresh `prompt_id` (`_new_prompt_id`, or the
  activation token plus a counter), including ordinary gates and resumed prompts.
- **Arbitration.** `src/conductor/gate_resolution.py::GateResolver` (a stdlib leaf) is the single
  winner per presentation. `_prepare_gate_channels` creates it and registers a
  `GateRegistration` with the dashboard BEFORE the prompt is published; dashboard/HTTP responses
  are validated and claimed at ingress (`_accept_web_submission`), the terminal arm claims once a
  complete answer is read, and `GateResolver.wait` claims the timeout using bounded polls
  (`_gate_poll_interval`) that re-read the wall clock, never one long monotonic wait. An accepted
  answer is never displaced; a claim at or after the deadline loses. Never pick a winner from
  `asyncio.wait`'s `done` set.
- **Cooperative stdin.** A terminal arm that races the dashboard or a deadline reads through
  `src/conductor/gates/input.py` (bounded descriptor polling and one-byte reads on POSIX,
  `msvcrt`/`PeekNamedPipe` on Windows) via `read_on_daemon_thread(..., cancel_event=...)`.
  Cancelling it stops and joins the reader and discards the abandoned partial line (`tcflush`)
  before `_resume_listener` restarts the keyboard listener, so no reader competes for stdin
  (`tests/test_gates/test_input_pty.py`). The plain terminal-only, untimed prompt keeps the
  blocking `Prompt.ask` path.
- **Checkpoint lifetime.** `_write_checkpoint` adds `active_gate` (`_GateActivation.to_state`)
  only when the open activation belongs to `current_agent`. `_release_gate_channels` runs
  synchronously before any cleanup `await`, copying an accepted winner into `selected`, so a
  cancellation (dashboard Stop/Kill) between acceptance and commit keeps the human's answer. The
  activation is cleared only after `context.store` (and at a continue-as-new boundary), never in
  cancellation cleanup. `resume()` validates `checkpoint.active_gate` before anything runs
  (`_validate_restored_gate`, `CheckpointError` on malformed or incompatible state) and the exact
  resumed step consumes it once; a loop-top save preserves an unconsumed restored activation.
  Pending human question answers retain the resolved question and navigation identity and must
  match the reconstructed prompt before replay. Timeout winners retain the saved policy and use
  current question defaults. Restored human-gate input fields must match the current option's
  `prompt_for`. Child engines share only the clock; their activations never enter the parent
  checkpoint, and re-running a `type: workflow` step opens a new activation.
- **Events.** One `gate_timed_out` per activation, then the usual `gate_resolved` (with
  `resolved_by`, `prompt_id`) and, for questions, `questions_completed` (with `resolved_by`).
  Timed outputs carry `resolved_by` (`timeout`/`human`); questions items created by the fallback
  carry `timed_out: true`. `active_gate` keys are in `_CHECKPOINT_PROTOCOL_KEYS`; their values are
  still scrubbed. Tests: `tests/test_engine/test_gate_timeout.py`,
  `tests/test_gate_resolution.py`, `tests/test_cli/test_web_kill_checkpoint.py`,
  `tests/test_engine/test_subworkflow.py::TestSubWorkflowGateTimeoutBoundary`.

## Change checklist

- [ ] New config restriction: added to `src/conductor/config/validator.py` AND enforced at run
      time; tests cover both paths.
- [ ] New LLM-only field: declared on `AgentDef` only, relying on `extra="forbid"` elsewhere.
- [ ] New invariant on a step model: after-model validator if it must survive revalidation.
- [ ] New `LimitEnforcer` field classified persistent or transient; `to_dict`/`from_dict`,
      `resume_workflow_async` and `_CHECKPOINT_PROTOCOL_KEYS` updated as needed.
- [ ] Compatible checkpoint additions are additive (no `CHECKPOINT_VERSION` bump) and have
      a load default. For the #697 exception, require the v2 base and reject selected v1
      checkpoints before execution; keep them visible and exclude them from automatic cleanup.
- [ ] Periodic checkpoint behavior changed only at the loop-top choke point; root-only gate kept.
- [ ] New per-run state classified as reset or preserved at a continue-as-new boundary; reset
      state is rebuilt in the candidate before `_reset_generation_resources`, and the install
      after the boundary checkpoint stays free of `await`.
- [ ] New continuation restriction enforced in both `_validate_continuation` and
      `_enforce_continuation_scope`.
- [ ] Validator change keeps fail-open, the retry cap of 1, and the three wiring sites in sync;
      frontend event types updated if payloads change ([dashboard](dashboard.md)).
- [ ] Guidance change routes through `add_user_guidance`; bounds stay in
      `validate_guidance_text`.
- [ ] Wait output contract unchanged (`{"waited_seconds": float}`).
- [ ] Decision-step change keeps the three dispatch sites, run/resume eligibility, the routable
      failure boundary and the refusal invariant in sync
      (`tests/test_engine/test_decision_workflow.py`).
- [ ] Gate interaction change keeps one resolver per presentation, registration before
      publication, cooperative terminal shutdown and the `active_gate` lifetime rules above.
- [ ] Run `uv run pytest tests/test_engine tests/test_executor tests/test_config tests/test_gates`.

## Rationale and evidence

**Run never validates.** Because `validate_workflow_config` is only reached from
`conductor validate`, several features shipped restrictions that held at validate time and were
silently ignored at run time (skills on unsupported providers, discovery on eager providers). The
paired run-time refusals in `AgentExecutor` exist for that reason.

**Structural rejection.** The `StepDef` union with `extra="forbid"` per variant makes "this field
is not valid on a script step" a schema error with no extra code, and keeps the published JSON
schema honest (`tests/test_config/test_step_def_union.py`).

**Strict output validation.** `validate_output` is shared by deterministic step types; coercion
there would silently reshape authored values. Provider-shaped fixes live in `_output_shape.py`
so they run inside the provider's recovery loop, where a re-prompt is still possible (#343).

**Periodic checkpoints (#244).** A single loop-top choke point guarantees the same
`current_agent` semantics as a failure checkpoint, so resume needs no special case. Sub-workflow
state is not independently resumable, hence root-only. `checkpoint_save_failed` exists because a
user who opted in for recovery must not be left silently without checkpoints. Scoping deletion
by trigger and `run_id` protects failure checkpoints and concurrent runs.
`find_latest_checkpoint` sorts by `created_at` because several periodic files can share a second.
Tests: `tests/test_engine/test_periodic_checkpoint.py`, `tests/test_engine/test_checkpoint.py`.

**Dashboard stop (#245).** Cancelling the engine task unwinds through the
`asyncio.CancelledError` arm, which by design saves nothing. Without `handle_dashboard_stop` a
Stop/Kill lost all progress. The dedicated idempotence flag exists because
`_last_checkpoint_path` is also set by periodic saves.

**Agent failure lifecycle (#680).** A prompt, system-prompt or model `TemplateError` raised
inside `AgentExecutor.execute` used to reach only the outer handler, so the dashboard and JSONL
log showed the agent as started and never finished. The boundary sits in the engine, not the
executor, because parallel, for-each and retry callers own their lifecycle events. Tests:
`tests/test_engine/test_event_emission.py::TestAgentFailureLifecycle`,
`tests/test_engine/test_resume.py::TestFullRoundTrip`.

**Terminate.** A failed terminate is an intended outcome, so a failure checkpoint would invite
resuming something the author ended on purpose. Converting it at the sub-workflow boundary keeps
the parent's failure handling uniform while preserving the child's rendered output.

**LimitEnforcer.** Transient parameters were previously defaulted, which let non-CLI callers
silently disable the budget on resume; they are now keyword-only and required
(`tests/test_engine/test_limits.py`, `tests/test_engine/test_resume.py`).

**Continue-as-new (#669).** Long-lived loops hit `max_iterations` and grow context and
conversations without bound; a generation boundary bounds per-generation state while keeping one
run identity. The candidate is built before any reset so a failed reset or checkpoint save
leaves its context, limits and usage intact, but does not roll back resource resets already
performed. The synchronous install means no task can observe a half-installed generation.
The mandatory boundary checkpoint is what makes an indefinite run
recoverable at all. Accounting is persisted because resetting cost on resume would silently
disarm `budget_usd` for a run meant to live forever. Scope is local-only because retained
workspaces, remote placements and externally owned sessions cannot be proven reset. Tests:
`tests/test_engine/test_continue_as_new.py` (`TestBoundaryCheckpoints`, `TestScope`,
`TestCeilingAndSafeguards`, `TestInterruptOrdering`), `tests/test_config/test_continue_as_new.py`,
`tests/test_executor/test_template_values.py`.

**Decision steps (#682).** Decision models answer with calibrated probabilities in one cheap,
sessionless call, so routing does not depend on parsing generated text. The API is experimental
and per-account, so every operational outcome is routable to a fallback rather than fatal; the
whole-step refusal rule keeps a partially answered step from passing a threshold route. Running on
the root provider only (and refusing BYOK) keeps context from reaching an endpoint the author did
not configure. Tests: `tests/test_engine/test_decision_workflow.py`,
`tests/test_config/test_decision_step_schema.py`,
`tests/test_config/test_decision_step_validation.py`, `tests/test_executor/test_decision.py`.

**Validator (#220).** One retry is the cap by design: beyond that the problem is prompt design.
Fail-open keeps a flaky grader from blocking a valid run. The grader runs with
`suppress_mcp_servers=True` because `tools=[]` alone does not stop MCP servers attaching on
MCP-capable providers
(`tests/test_engine/test_validator_integration.py::TestValidatorRunsWithoutMcpServers`).

**Guidance (#400).** Before the channel, only the TTY interrupt could inject guidance and the
dashboard/JSONL never saw it. One application entry point keeps every source observable. The
root-only loop drain avoids for-each races; the uncleared pause arm avoids requiring a second
submission. Tests: `tests/test_engine/test_guidance.py` (`TestRootOnlyDrain`,
`TestHandleWebPauseGuidanceArm`, `TestParallelAndForEachReceiveGuidance`).

**Gates.** A pasted block used to become one dialog turn per line; the shared reader and the
stripped-text guards close that and the Ctrl-D-as-submission trap
(`tests/test_gates/test_human.py`, `tests/test_gates/test_dialog.py`).

## Related references

- [Workflow syntax: context modes](../workflow-syntax.md#context-modes),
  [routes](../workflow-syntax.md#routes), [wait steps](../workflow-syntax.md#wait-steps),
  [set steps](../workflow-syntax.md#set-steps),
  [terminate steps](../workflow-syntax.md#terminate-steps),
  [decision steps](../workflow-syntax.md#decision-steps),
  [validator](../workflow-syntax.md#validator),
  [periodic checkpoints](../workflow-syntax.md#periodic-checkpoints),
  [continue-as-new](../workflow-syntax.md#continue-as-new)
- [CLI reference: conductor resume](../cli-reference.md#conductor-resume),
  [conductor guide](../cli-reference.md#conductor-guide)
- [Execution backends](execution-backends.md) (secrets, redaction, environments, bundles)
- [Plugins and skills](plugins-and-skills.md)
- [Providers](providers.md), [CLI and runs](cli-and-runs.md), [dashboard](dashboard.md),
  [console output](console-output.md), [testing](testing.md)
