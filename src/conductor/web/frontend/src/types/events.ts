/** TypeScript types for all workflow event payloads. Mirrors events.py. */

export interface WorkflowEvent {
  type: EventType;
  timestamp: number;
  data: Record<string, unknown>;
}

export type EventType =
  | 'workflow_started'
  | 'run_continued'
  | 'accounting_restored'
  | 'agent_started'
  | 'agent_completed'
  | 'agent_failed'
  | 'agent_prompt_rendered'
  | 'agent_reasoning'
  | 'agent_tool_start'
  | 'agent_tool_complete'
  | 'agent_tool_output_truncated'
  | 'agent_parse_recovery'
  | 'agent_turn_start'
  | 'agent_message'
  | 'script_started'
  | 'script_completed'
  | 'script_failed'
  | 'wait_started'
  | 'wait_completed'
  | 'wait_failed'
  | 'set_started'
  | 'set_completed'
  | 'set_failed'
  | 'mcp_started'
  | 'mcp_completed'
  | 'mcp_failed'
  | 'gate_presented'
  | 'gate_resolved'
  | 'gate_timed_out'
  | 'gate_response_rejected'
  | 'questions_presented'
  | 'questions_answered'
  | 'questions_completed'
  | 'questions_answer_rejected'
  | 'route_taken'
  | 'parallel_started'
  | 'parallel_agent_completed'
  | 'parallel_agent_failed'
  | 'parallel_completed'
  | 'for_each_started'
  | 'for_each_item_started'
  | 'for_each_agent_started'
  | 'for_each_item_completed'
  | 'for_each_item_failed'
  | 'for_each_completed'
  | 'subworkflow_started'
  | 'subworkflow_completed'
  | 'subworkflow_failed'
  | 'workflow_completed'
  | 'workflow_failed'
  | 'checkpoint_saved'
  | 'agent_paused'
  | 'agent_resumed'
  | 'dialog_started'
  | 'dialog_message'
  | 'dialog_completed'
  | 'agent_validator_start'
  | 'agent_validator_complete'
  | 'agent_validation_failed'
  | 'iteration_limit_reached'
  | 'iteration_limit_resolved'
  | 'budget_exceeded'
  | 'guidance_received'
  | 'guidance_applied'
  | 'agent_compaction_config'
  | 'agent_compaction_start'
  | 'agent_compaction_complete';

// --- Workflow lifecycle ---

/**
 * Continue-as-new annotation. When the root workflow declares a `$continue`
 * route, every event carries the root's current `generation` (>= 1); legacy
 * workflows send no such key, which consumers read as generation 1.
 */
export interface GenerationAnnotation {
  generation?: number;
}

/** Lifetime billing provenance aggregate on the wire (see `lib/billing.ts::billingFromWire`). */
export interface BillingAggregate {
  state: string;
  breakdown: Record<string, number>;
}

/**
 * Authoritative lifetime totals through a continuation boundary or resume
 * checkpoint. Replace running totals, then sum later completions.
 */
export interface LifetimeUsage {
  input_tokens?: number;
  output_tokens?: number;
  total_tokens?: number;
  cache_read_tokens?: number;
  cache_write_tokens?: number;
  /** `null` when nothing was priced. */
  cost_usd?: number | null;
  /** Executions that consumed tokens. */
  execution_count?: number;
  unpriced_count?: number;
  billing?: BillingAggregate | null;
}

export interface AccountingRestoredData extends GenerationAnnotation {
  lifetime_usage: LifetimeUsage;
}

/**
 * Root marker for the start of a new generation of the same run. Not terminal
 * and not a `workflow_started` (the frontend's `wfDepth` must not change).
 */
export interface RunContinuedData extends GenerationAnnotation {
  /** The NEW generation. */
  generation: number;
  previous_generation: number;
  /** Step or group whose route selected `$continue`. */
  from_agent: string;
  entry_point: string;
  /** Sorted names of inputs carried by the route's `with:` mapping. */
  carried_inputs: string[];
  max_generations: number | null;
  /** Steps executed in all completed generations. */
  lifetime_iterations: number;
  /** Seconds since the run (process) started. */
  elapsed: number;
  checkpoint_path: string | null;
  lifetime_usage: LifetimeUsage;
}

export interface ProviderMetadata {
  name: string;
  /** Discriminator: `"ok"` for resolved providers; `"unresolved"` when
   *  the engine could not load capabilities (validator should have
   *  caught this before run, so it's a forensic signal). */
  status: 'ok' | 'unresolved';
  /** Provider stability tier — `null` when `status: "unresolved"`. */
  tier: 'stable' | 'experimental' | null;
  /** Upstream package pin, e.g. `"claude-agent-sdk>=0.1.0"`. */
  upstream_pin?: string | null;
  /** Free-form maintainer attribution, e.g. `"@external (best-effort)"`. */
  maintainer?: string | null;
}

/**
 * Statically-resolved sub-workflow topology, eagerly attached to a
 * `type: workflow` agent's entry in `WorkflowStartedData.agents` (see
 * `WorkflowEngine._build_static_subworkflow_topology`). Lets the dashboard
 * render — and let the user expand — a sub-workflow's internal DAG before
 * the parent engine ever reaches that step. Recurses into nested
 * `type: workflow` agents. `null`/absent when the reference could not be
 * resolved eagerly (e.g. a registry fetch failure); the sub-workflow still
 * resolves normally, synchronously, once the engine reaches it.
 */
export interface StaticSubworkflowTopology {
  name: string;
  entry_point?: string;
  agents: Array<{
    name: string;
    type?: string;
    /** Present only for nested `type: workflow` agents. */
    subworkflow?: StaticSubworkflowTopology | null;
  }>;
  /** `on_failure` edges carry `when: 'on_failure'` (display only) and `on_failure: true`. */
  routes: Array<{ from: string; to: string; when?: string; on_failure?: boolean }>;
  parallel_groups?: Array<{ name: string; agents: string[] }>;
  for_each_groups?: Array<{ name: string }>;
}

export interface WorkflowStartedData extends GenerationAnnotation {
  name: string;
  entry_point?: string;
  agents: Array<{
    name: string;
    type?: string;
    model?: string;
    /** Provider this agent will use at runtime (honors per-agent override). */
    provider_name?: string;
    reasoning_effort?: string | null;
    /** Present only for `type: workflow` agents; see `StaticSubworkflowTopology`. */
    subworkflow?: StaticSubworkflowTopology | null;
  }>;
  /** `on_failure` edges carry `when: 'on_failure'` (display only) and `on_failure: true`. */
  routes: Array<{ from: string; to: string; when?: string; on_failure?: boolean }>;
  parallel_groups?: Array<{ name: string; agents: string[] }>;
  for_each_groups?: Array<{ name: string }>;
  /** Per-provider tier/capability metadata keyed by provider name (#241). */
  providers?: Record<string, ProviderMetadata>;
  /**
   * Runtime diagnostics captured at process start (see
   * `WorkflowEngine._build_system_metadata()`). Used by the dashboard to
   * point at relevant logs when the WebSocket connection is stuck
   * reconnecting for a long time (issue #330).
   */
  system?: {
    /**
     * Path to the always-on structured JSONL event log
     * (`*.events.jsonl`, written by `EventLogSubscriber` for every run —
     * no CLI flag required, and unrelated to the separate `--log-file`
     * debug-output flag). Always a string (defaults to `""` when unset)
     * on the wire, never `null`; callers should use a truthy check.
     */
    log_file?: string;
    /** Only present for `--web-bg` runs (issue #116). */
    bg_stderr_log?: string;
    bg_stdout_log?: string;
    [key: string]: unknown;
  };
}

export interface WorkflowCompletedData {
  elapsed?: number;
  output?: unknown;
  /** Slot-key path of the completing engine (present only at depth > 0). */
  subworkflow_path?: string[];
}

export interface WorkflowFailedData {
  agent_name?: string;
  error_type?: string;
  message?: string;
  /** Slot-key path of the failing engine (present only at depth > 0). */
  subworkflow_path?: string[];
  /** Issue #245: true when the run ended via a user Stop/Kill from the UI. */
  stopped_by_user?: boolean;
  /** Best-effort checkpoint written for a user Stop/Kill (hard-Kill path). */
  checkpoint_path?: string;
  /** Why no checkpoint could be written, when one couldn't (Stop/Kill). */
  checkpoint_unavailable_reason?: string;
}

// --- Agent lifecycle ---

export interface AgentStartedData {
  agent_name: string;
  agent_type?: string;
  iteration?: number;
  context_window_max?: number;
}

export interface AgentCompletedData {
  agent_name: string;
  /** Checkpoint completion provenance, not the live submission channel. */
  resolved_by?: 'human' | 'timeout';
  elapsed?: number;
  model?: string;
  tokens?: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
  /** Prompt size of the most recent single API call, not a cumulative
   * total; absent/null when the provider couldn't measure it (issue #412). */
  context_window_used?: number;
  context_window_max?: number;
  output?: unknown;
  output_keys?: string[];
  /** Billing provenance of this execution (`metered_api` | `subscription` | `unknown`).
   * Absent when the provider makes no statement. Typed `string` because a newer writer may
   * send a value this version does not recognize (treated as `unknown`). */
  billing_mode?: string | null;
}

/** Classification of an agent failure routed to its `on_failure` handler. */
export type AgentFailureKind = 'provider_error' | 'timeout' | 'parse_error' | 'schema_error';

export interface AgentFailedData {
  agent_name: string;
  elapsed?: number;
  error_type?: string;
  message?: string;
  /**
   * True when the failure was routed to the agent's `on_failure` handler.
   * The node still failed, but the workflow continues; a `route_taken` with
   * `on_failure: true` follows.
   */
  handled?: boolean;
  /** Failure classification; present only when `handled`. */
  error_kind?: AgentFailureKind;
  /** The `on_failure` target; present only when `handled`. */
  on_failure?: string;
}

// --- Streaming events ---

export interface AgentPromptRenderedData {
  agent_name: string;
  rendered_prompt: string;
  context_keys?: string[];
  continuation?: boolean;
}

export interface AgentReasoningData {
  agent_name: string;
  content: string;
}

export interface AgentToolStartData {
  agent_name: string;
  tool_name: string;
  arguments?: string;
}

export interface AgentToolCompleteData {
  agent_name: string;
  tool_name?: string;
  result?: string;
}

export interface AgentToolOutputTruncatedData {
  agent_name: string;
  tool_name?: string;
  original_chars?: number;
  kept_chars?: number;
  spill_path?: string;
}

export interface AgentParseRecoveryData {
  agent_name: string;
  attempt?: number;
  max_attempts?: number;
  reason?: 'schema' | 'syntax';
  error?: string;
}

export interface AgentTurnStartData {
  agent_name: string;
  turn?: number;
}

export interface AgentMessageData {
  agent_name: string;
  content: string;
}

// --- Script lifecycle ---

export interface ScriptStartedData {
  agent_name: string;
}

export interface ScriptCompletedData {
  agent_name: string;
  elapsed?: number;
  stdout?: string;
  stderr?: string;
  exit_code?: number;
}

export interface ScriptFailedData {
  agent_name: string;
  elapsed?: number;
  error_type?: string;
  message?: string;
}

// --- Wait lifecycle (issue #218) ---

export interface WaitStartedData {
  agent_name: string;
  iteration?: number;
  /** Parsed duration in seconds (null if the template could not be pre-rendered). */
  duration_seconds?: number | null;
  reason?: string | null;
}

export interface WaitCompletedData {
  agent_name: string;
  elapsed?: number;
  /** Actual wall-clock seconds slept. */
  waited_seconds: number;
  /** Parsed requested duration. */
  requested_seconds: number;
  reason?: string | null;
  /** True if an interrupt cut the wait short. */
  interrupted?: boolean;
}

export interface WaitFailedData {
  agent_name: string;
  elapsed?: number;
  error_type?: string;
  message?: string;
}

// --- Set step lifecycle (issue #221) ---

/** Effective output-type label used during coercion. Mirrors the schema's
 * `AgentDef.output_type` enumeration and `SetOutputType` in set_step.py. */
export type SetOutputType =
  | 'auto'
  | 'string'
  | 'number'
  | 'integer'
  | 'boolean'
  | 'list'
  | 'dict';

export interface SetStartedData {
  agent_name: string;
  iteration?: number;
}

export interface SetCompletedData {
  agent_name: string;
  elapsed?: number;
  /** Effective output type used for coercion. */
  output_type?: SetOutputType;
  /** Sorted dict keys for multi-`values:` steps; empty array for scalars. */
  output_keys?: string[];
  /** Short JSON-safe preview of the bound value (truncated to ~512 chars). */
  value_repr?: string;
}

export interface SetFailedData {
  agent_name: string;
  elapsed?: number;
  error_type?: string;
  message?: string;
}

// --- MCP lifecycle ---

export interface McpStartedData {
  agent_name: string;
  iteration?: number;
  server: string;
  tool: string;
  argument_keys: string[];
  group_name?: string;
  item_key?: string;
}

export interface McpCompletedData {
  agent_name: string;
  elapsed?: number;
  server: string;
  tool: string;
  is_error: boolean;
  result_bytes: number;
  truncated: boolean;
  spill_path?: string;
  group_name?: string;
  item_key?: string;
}

export interface McpFailedData {
  agent_name: string;
  elapsed?: number;
  server: string;
  tool: string;
  error_type?: string;
  message?: string;
  group_name?: string;
  item_key?: string;
}

// --- Gate events ---

export interface GateOptionDetail {
  label: string;
  value: string;
  route: string;
  prompt_for?: string | null;
  multiline?: boolean;
}

/** Declared fallback of a timed gate (issue #700). */
export interface GateTimeoutInfo {
  after_seconds?: number;
  /** Option value (`human_gate`) or `recommended` / `skip_all` (`questions`). */
  choose?: string;
  choose_label?: string | null;
  /** Human-readable fallback, e.g. `selects "Approve"`. */
  description?: string;
}

export interface GatePresentedData {
  agent_name: string;
  prompt?: string;
  options?: string[];
  option_details?: GateOptionDetail[];
  /** Staleness token; echoed back so a late click can't resolve a later prompt. */
  prompt_id?: string | null;
  /** 'questions' when this prompt is one question of a questions node. */
  step_type?: string;
  /** Timed gates only: absolute Unix deadline (seconds). */
  deadline?: number;
  /** Timed gates only: activation identity (constant across a questions step). */
  activation_id?: string;
  timeout?: GateTimeoutInfo;
}

/** The deadline decided the open prompt (issue #700). */
export interface GateTimedOutData {
  agent_name: string;
  step_type?: string;
  prompt_id?: string | null;
  activation_id?: string | null;
  deadline?: number | null;
  choose?: string | null;
  description?: string | null;
  selected_option?: string;
}

/** Sent only to the client whose response was refused (never logged). */
export interface GateResponseRejectedData {
  agent_name?: string;
  prompt_id?: string | null;
  error?: string;
  status?: number;
}

export interface QuestionsPresentedData {
  agent_name: string;
  total: number;
  prompt?: string | null;
  questions?: Array<{ id: string; text: string; hint?: string | null; choices?: string[] }>;
  deadline?: number;
  activation_id?: string;
  timeout?: GateTimeoutInfo;
}

export interface QuestionsAnsweredData {
  agent_name: string;
  question_id: string;
  cursor: number;
  total: number;
  source: string;
  skipped: boolean;
}

export interface QuestionsCompletedData {
  agent_name: string;
  outcome: string;
  answered_count: number;
  skipped_count: number;
  /** Timed steps only: `timeout` when the deadline finished the step. */
  resolved_by?: string | null;
}

export interface QuestionsAnswerRejectedData {
  agent_name: string;
  question_id: string;
  reason: string;
}

export interface GateResolvedData {
  agent_name: string;
  selected_option?: string;
  route?: string;
  additional_input?: string;
  /** Presentation token of the prompt that closed. */
  prompt_id?: string | null;
  /** `terminal`, `web`, `timeout`, `skip_gates` or `restored`; absent in older logs. */
  resolved_by?: string | null;
  step_type?: string;
}

// --- Route ---

export interface RouteTakenData {
  from_agent: string;
  to_agent: string;
  /** True when this is an `on_failure` route taken after a handled failure. */
  on_failure?: boolean;
}

// --- Parallel group ---

export interface ParallelStartedData {
  group_name: string;
  agents: string[];
}

export interface ParallelAgentCompletedData {
  group_name: string;
  agent_name: string;
  elapsed?: number;
  model?: string;
  tokens?: number;
  cost_usd?: number;
  /** Prompt size of the most recent single API call, not a cumulative
   * total; absent/null when the provider couldn't measure it (issue #412). */
  context_window_used?: number;
  context_window_max?: number;
  /** Billing provenance of this execution (`metered_api` | `subscription` | `unknown`).
   * Absent when the provider makes no statement. Typed `string` because a newer writer may
   * send a value this version does not recognize (treated as `unknown`). */
  billing_mode?: string | null;
}

export interface ParallelAgentFailedData {
  group_name: string;
  agent_name: string;
  elapsed?: number;
  error_type?: string;
  message?: string;
}

export interface ParallelCompletedData {
  group_name: string;
  failure_count: number;
}

// --- For-each group ---

export interface ForEachStartedData {
  group_name: string;
  item_count: number;
}

export interface ForEachItemStartedData {
  group_name: string;
  item_key: string;
  index: number;
  item?: unknown;
}

export interface ForEachAgentStartedData {
  group_name: string;
  agent_name: string;
  item_key: string;
  index: number;
  working_dir: string | null;
}

export interface ForEachItemCompletedData {
  group_name: string;
  item_key: string;
  index: number;
  elapsed?: number;
  tokens?: number;
  cost_usd?: number;
  output?: unknown;
  /** Billing provenance of this execution (`metered_api` | `subscription` | `unknown`).
   * Absent when the provider makes no statement. Typed `string` because a newer writer may
   * send a value this version does not recognize (treated as `unknown`). */
  billing_mode?: string | null;
  /** Aggregate provenance of a `type: workflow` item's child total (`{state, breakdown}`). */
  billing?: { state?: string; breakdown?: Record<string, number> } | null;
}

export interface ForEachItemFailedData {
  group_name: string;
  item_key: string;
  index: number;
  elapsed?: number;
  error_type?: string;
  message?: string;
}

export interface ForEachCompletedData {
  group_name: string;
  elapsed?: number;
  success_count?: number;
  failure_count?: number;
}

// --- Pause/Resume ---

export interface AgentPausedData {
  agent_name: string;
  partial_content?: string;
}

export interface AgentResumedData {
  agent_name: string;
  /** True when the resume was triggered by a mid-run guidance submission
   *  (issue #400) rather than a plain dashboard Resume click. */
  with_guidance?: boolean;
}

// --- Mid-run guidance (issue #400) ---

export interface GuidanceReceivedData {
  text: string;
  /** Number of guidance entries pending in the engine's channel, including this one. */
  pending: number;
}

export interface GuidanceAppliedData {
  text: string;
  /** Where the guidance came from: an Esc/Ctrl+G interrupt, a dashboard/
   *  `conductor guide` submission, or `resume --guidance`. */
  source: 'interrupt' | 'dashboard' | 'cli';
  /** The step the guidance was applied ahead of, when known. */
  agent_name?: string | null;
}

// --- Dialog events ---

export interface DialogStartedData {
  dialog_id: string;
  agent_name: string;
  opening_question: string;
}

export interface DialogMessageData {
  dialog_id: string;
  agent_name: string;
  role: 'user' | 'agent';
  content: string;
}

export interface DialogCompletedData {
  dialog_id: string;
  agent_name: string;
  turn_count: number;
  user_dismissed?: boolean;
  user_declined?: boolean;
  agent_proposed_continue?: boolean;
  /** The dialog closed while the agent's last message still asked, or announced, a question. */
  agent_question_outstanding?: boolean;
}

// --- Validator events (issue #220) ---

export interface AgentValidatorStartData {
  agent_name: string;
  /** Present when the validated agent runs inside a for-each loop. */
  item_key?: string;
  /** Model used for the validator call (defaults to the agent's model). */
  model?: string | null;
  /** First ~200 chars of the validator criteria, for display. */
  criteria_preview?: string;
}

export interface AgentValidatorCompleteData {
  agent_name: string;
  item_key?: string;
  /** Whether the output satisfied the criteria. */
  passed: boolean;
  /** Concrete issues reported when not passed (empty when passed). */
  issues: string[];
  /** True when the validator failed open (call error / unparseable output). */
  errored?: boolean;
  model?: string | null;
  tokens?: number | null;
  input_tokens?: number | null;
  output_tokens?: number | null;
  cost_usd?: number | null;
  elapsed?: number;
  /** Billing provenance of the validator call; absent when the provider states none. */
  billing_mode?: string | null;
}

export interface AgentValidationFailedData {
  agent_name: string;
  item_key?: string;
  issues: string[];
  /** Whether the primary agent will be re-run once with feedback. */
  will_retry: boolean;
  /** True on the second emission, when the feedback re-run itself failed and
   *  the original (failing) output was kept. */
  rerun_errored?: boolean;
  /** Why the feedback re-run failed ("TypeError: ..."); set with rerun_errored. */
  error?: string;
  /** Whether the re-run continued the provider-held conversation. */
  continued?: boolean;
}

// --- Compaction events ---

export interface AgentCompactionConfigData {
  agent_name: string;
  model: string;
  context_window: number;
  context_window_source: string;
  output_limit: number;
  output_limit_source: string;
  /** False when compaction was disabled for this execution; trigger/target
   *  are null in that case and disabled_reason says why. */
  enabled?: boolean;
  disabled_reason?: string | null;
  tool_buffer?: number;
  effective_tool_buffer?: number;
  trigger_tokens: number | null;
  target_tokens: number | null;
}

export interface AgentCompactionStartData {
  agent_name: string;
  strategy: string;
  model: string;
  context_window: number;
  context_window_source: string;
  output_limit: number;
  output_limit_source: string;
  trigger_tokens: number;
  target_tokens: number;
  messages_before?: number;
  tokens_before?: number;
}

export interface AgentCompactionCompleteData {
  agent_name: string;
  strategy: string;
  model: string;
  context_window?: number;
  context_window_source?: string;
  messages_before?: number;
  messages_after?: number;
  tokens_before?: number;
  tokens_after?: number;
  tokens_saved?: number;
  elapsed?: number;
  errored: boolean;
  error_type?: string;
  message?: string;
  /** Tiers that degraded to a weaker strategy during this compaction. */
  degraded_tiers?: string[];
  /** True when the post-compaction size still exceeds the trigger. */
  still_over_trigger?: boolean;
}

// --- Subworkflow lifecycle ---

export interface SubworkflowStartedData {
  agent_name: string;
  iteration?: number;
  workflow: string;
  /** Slot-key path of the parent context in the recursive sub-workflow tree. */
  parent_path?: string[];
  /** Slot identifier for this child context (e.g. "agent_name" or "group[2]"). */
  slot_key?: string;
  /** for_each item key (when this start was emitted by a for_each iteration). */
  item_key?: string;
}

export interface SubworkflowCompletedData {
  agent_name: string;
  elapsed?: number;
  output?: unknown;
  parent_path?: string[];
  slot_key?: string;
  item_key?: string;
}

export interface SubworkflowFailedData {
  agent_name: string;
  elapsed?: number;
  error_type?: string;
  message?: string;
  parent_path?: string[];
  slot_key?: string;
  item_key?: string;
}

// --- Iteration limit gate ---

/**
 * Discriminated target for iteration-limit events: the Python engine emits
 * either ``agent_name`` (single-agent gate) or ``group_name`` + ``agent_count``
 * (parallel-group gate) — never both. Modeling them as a union prevents the
 * "neither/both" illegal states that an independently-optional pair would admit.
 */
export type IterationLimitTarget =
  | {
      /** Agent name (when triggered before a single agent execution). */
      agent_name: string;
      group_name?: never;
      agent_count?: never;
    }
  | {
      /** Parallel group name (when triggered before a parallel group). */
      group_name: string;
      /** Number of agents in the parallel group. */
      agent_count: number;
      agent_name?: never;
    };

/**
 * Narrowed target used in the ``iteration_limit_response`` payload sent
 * from the dashboard back to the engine. The engine already knows the
 * group's ``agent_count`` from the original ``iteration_limit_reached``
 * event, so the response only needs to identify the target. Modeling
 * this as a discriminated union prevents accidentally sending both
 * ``agent_name`` and ``group_name`` (or neither). See issue #198.
 */
export type IterationLimitResponseTarget =
  | { agent_name: string; group_name?: never }
  | { group_name: string; agent_name?: never };

export type IterationLimitReachedData = IterationLimitTarget & {
  /**
   * Unique id for this gate occurrence. The dashboard must echo this in the
   * ``iteration_limit_response`` payload so a stale or duplicated response
   * from a previous gate cannot resolve a later gate for the same target.
   * Issue #198.
   */
  gate_id: string;
  current_iteration: number;
  max_iterations: number;
  /** Last up to 5 agents executed, oldest to newest. */
  agent_history: string[];
  /**
   * Heuristic: ``true`` when the last 3 entries of ``agent_history`` are all
   * the same agent (and history has at least 3 entries). Useful for flagging
   * stuck review loops.
   */
  possible_loop: boolean;
  /**
   * When ``true``, the workflow will auto-stop without prompting the user
   * (``--skip-gates``). Subscribers should render the gate as auto-closing
   * rather than awaiting console input.
   */
  skip_gates: boolean;
};

export type IterationLimitResolvedData = (
  | { agent_name: string; group_name?: never }
  | { group_name: string; agent_name?: never }
) & {
  /** Echo of the gate_id from the corresponding ``iteration_limit_reached``. */
  gate_id?: string;
  /**
   * ``true`` when the gate was resolved by continuing (user prompt or, in
   * ``--skip-gates`` mode, the auto-decision); ``false`` when the workflow
   * stopped at the gate.
   */
  continue_execution: boolean;
  /** Additional iterations granted; ``0`` when not continuing. */
  additional_iterations: number;
  /**
   * ``true`` when the gate was resolved by an unexpected exception
   * (e.g. ``EOFError`` on non-TTY, ``KeyboardInterrupt``) rather than by a
   * user or auto decision. The dashboard can use this to distinguish a
   * crash-driven stop from a deliberate one.
   */
  aborted?: boolean;
};
