import { create } from 'zustand';
import {
  aggregateLabel,
  billingFromWire,
  coerceBillingMode,
  emptyBillingCounts,
  withBilling,
  type BillingCounts,
  type BillingMode,
} from '@/lib/billing';
import type { NodeStatus, NodeType } from '@/lib/constants';
import type {
  WorkflowEvent,
  WorkflowStartedData,
  AgentStartedData,
  AgentCompletedData,
  AgentFailedData,
  AgentPromptRenderedData,
  AgentReasoningData,
  AgentToolStartData,
  AgentToolCompleteData,
  AgentToolOutputTruncatedData,
  AgentParseRecoveryData,
  AgentTurnStartData,
  AgentMessageData,
  ScriptCompletedData,
  ScriptFailedData,
  WaitStartedData,
  WaitCompletedData,
  WaitFailedData,
  SetCompletedData,
  SetFailedData,
  McpStartedData,
  McpCompletedData,
  McpFailedData,
  GatePresentedData,
  GateResolvedData,
  GateResponseRejectedData,
  GateTimedOutData,
  GateTimeoutInfo,
  GateOptionDetail,
  QuestionsPresentedData,
  QuestionsAnsweredData,
  QuestionsCompletedData,
  QuestionsAnswerRejectedData,
  RouteTakenData,
  ParallelStartedData,
  ParallelAgentCompletedData,
  ParallelAgentFailedData,
  ParallelCompletedData,
  ForEachStartedData,
  ForEachItemStartedData,
  ForEachItemCompletedData,
  ForEachItemFailedData,
  ForEachCompletedData,
  AgentPausedData,
  AgentResumedData,
  DialogStartedData,
  DialogMessageData,
  DialogCompletedData,
  AgentValidatorStartData,
  AgentValidatorCompleteData,
  AgentValidationFailedData,
  SubworkflowStartedData,
  SubworkflowCompletedData,
  SubworkflowFailedData,
  StaticSubworkflowTopology,
  IterationLimitReachedData,
  IterationLimitResolvedData,
  IterationLimitResponseTarget,
  GuidanceReceivedData,
  GuidanceAppliedData,
  RunContinuedData,
  AccountingRestoredData,
  LifetimeUsage,
} from '@/types/events';
import { mergeGuidance, type GuidanceEntry } from '@/lib/guidance';
import { parseNodeKey } from '@/lib/node-id';
import { authHeaders } from '@/lib/auth';

export interface ActivityEntry {
  type: string;
  icon: string;
  label: string;
  text: string;
  detail?: string | null;
}

export interface IterationSnapshot {
  iteration: number;
  prompt?: string;
  output?: unknown;
  elapsed?: number;
  model?: string;
  reasoning_effort?: string;
  tokens?: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
  /** Billing provenance of this iteration's execution (null/absent: not stated). */
  billing_mode?: BillingMode | null;
  activity: ActivityEntry[];
  error_type?: string;
  error_message?: string;
}

export interface ForEachItemData {
  key: string;
  index: number;
  status: 'running' | 'completed' | 'failed';
  elapsed?: number;
  tokens?: number;
  cost_usd?: number;
  /** Billing provenance of an agent item (null/absent: not stated). */
  billing_mode?: BillingMode | null;
  /** Aggregate provenance of a `type: workflow` item's child total; null when not stated. */
  billing_counts?: BillingCounts | null;
  error_type?: string;
  error_message?: string;
  prompt?: string;
  output?: unknown;
  activity: ActivityEntry[];
  mcp_server?: string;
  mcp_tool?: string;
  mcp_is_error?: boolean;
  mcp_result_bytes?: number;
  mcp_truncated?: boolean;
  mcp_spill_path?: string;
}

export interface NodeData {
  name: string;
  status: NodeStatus;
  type: NodeType;
  elapsed?: number;
  model?: string;
  reasoning_effort?: string;
  // Context window tracking
  context_pct?: number;
  context_window_used?: number;
  context_window_max?: number;
  tokens?: number;
  input_tokens?: number;
  output_tokens?: number;
  cost_usd?: number;
  /** Billing provenance of this node's execution (null/absent: not stated). */
  billing_mode?: BillingMode | null;
  /** Aggregate provenance behind `cost_usd` for a node standing for a whole sub-workflow run. */
  billing_counts?: BillingCounts | null;
  output?: unknown;
  output_keys?: string[];
  prompt?: string;
  context_keys?: string[];
  latest_message?: string;
  iteration?: number;
  error_type?: string;
  error_message?: string;

  // MCP-specific
  mcp_server?: string;
  mcp_tool?: string;
  mcp_is_error?: boolean;
  mcp_result_bytes?: number;
  mcp_truncated?: boolean;
  mcp_spill_path?: string;

  // Script-specific
  stdout?: string;
  stderr?: string;
  exit_code?: number;
  // Wait-specific (issue #218)
  duration_seconds?: number | null;
  waited_seconds?: number;
  requested_seconds?: number;
  reason?: string | null;
  interrupted?: boolean;
  // Set-step-specific (issue #221)
  set_output_type?: import('@/types/events').SetOutputType;
  set_output_keys?: string[];
  set_value_repr?: string;
  // Gate-specific
  /** A pause is not a human prompt, even when it leaves a gate status as waiting. */
  paused?: boolean;
  options?: string[];
  option_details?: GateOptionDetail[];
  /** Staleness token of the currently-presented prompt (questions nodes). */
  gate_prompt_id?: string | null;
  /** Timed gates (issue #700): absolute Unix deadline of the open activation. */
  gate_deadline?: number | null;
  gate_activation_id?: string | null;
  /** Declared timeout fallback of the open activation. */
  gate_timeout?: GateTimeoutInfo | null;
  /** Set once the deadline decided the activation (explanatory, not a completion). */
  gate_timed_out?: boolean;
  /** Which channel resolved the gate: `web`, `terminal`, `timeout`, ...; absent in older logs. */
  resolved_by?: string | null;
  /** Checkpoint completion provenance, independent of the submission channel. */
  completion_resolved_by?: 'human' | 'timeout' | null;
  /** Progress + results for a `type: questions` node. */
  questions_total?: number;
  questions_answered_count?: number;
  questions_skipped_count?: number;
  /** Per-question outcome, keyed by id, so Back cannot double-count. */
  questions_outcomes?: Record<string, 'answered' | 'skipped'>;
  questions_outcome?: string;
  questions_reject_reason?: string | null;
  selected_option?: string;
  route?: string;
  additional_input?: string;
  // Group-specific
  success_count?: number;
  failure_count?: number;
  // For-each per-item tracking
  for_each_items?: ForEachItemData[];
  // Activity
  activity: ActivityEntry[];
  // Timestamp when the agent started (for elapsed timer on refresh)
  startedAt?: number;
  // Iteration history (snapshots of completed previous iterations)
  iterationHistory?: IterationSnapshot[];
  // Dialog-specific
  dialog_id?: string;
  dialog_messages?: Array<{ role: 'user' | 'agent'; content: string }>;
  dialog_active?: boolean;
  dialog_awaiting_response?: boolean;
  // Validator-specific (issue #220)
  validator_state?: 'running' | 'passed' | 'failed' | 'error';
  validator_issues?: string[];
  validator_will_retry?: boolean;
  /** Number of times the validator has run for this node (1 normally). */
  validator_attempts?: number;
  validator_cost_usd?: number | null;
  validator_model?: string | null;
  /** Billing provenance of the validator call (null/absent: not stated). */
  validator_billing_mode?: BillingMode | null;
  // Terminate-specific (type: terminate steps; see issue #219)
  termination_status?: 'success' | 'failed';
  termination_reason?: string;
  terminated_by?: string;
  // Provider tier (#241) — populated from workflow_started.providers when
  // the agent's resolved provider is experimental, so the graph can
  // render a badge without re-derivation.
  provider_name?: string;
  provider_tier?: 'stable' | 'experimental' | null;
}

export interface GroupProgress {
  total: number;
  completed: number;
  failed: number;
}

export interface RouteEdge {
  from: string;
  to: string;
  when?: string;
}

export interface WorkflowAgent {
  name: string;
  type?: string;
  model?: string;
  reasoning_effort?: string | null;
  /** Provider this agent will use at runtime. Drives the experimental
   *  badge in the graph (#241). */
  provider_name?: string;
  /** Present only for `type: workflow` agents; see `StaticSubworkflowTopology`. */
  subworkflow?: StaticSubworkflowTopology | null;
}

// ProviderMetadata is defined in types/events.ts (single source of truth)
// and re-exported here for callers that import from the store.
export type { ProviderMetadata } from '@/types/events';

export interface ParallelGroup {
  name: string;
  agents: string[];
}

export interface ForEachGroup {
  name: string;
}

export type WorkflowStatus = 'pending' | 'running' | 'completed' | 'failed';
export type WsStatus = 'connecting' | 'connected' | 'disconnected' | 'reconnecting';

export interface NodeRevealTarget {
  contextPath: number[];
  selectedNodeId: string | null;
  centerNodeId: string | null;
}

export interface NodeRevealRequest extends NodeRevealTarget {
  id: number;
}

/** A single subworkflow execution context — isolated state for one invocation. */
export interface SubworkflowContext {
  /** Agent in the parent that triggered this subworkflow */
  parentAgent: string;
  /** Iteration number (for repeated subworkflow calls) */
  iteration: number;
  /**
   * Stable slot identifier for this context within its parent's children.
   * For sequential sub-workflow agents this is the agent name.
   * For for_each iterations it is `f"{group.name}[{key}]"`.
   * Used to disambiguate concurrent for_each iterations of the same group.
   */
  slotKey: string;
  /** The .yaml file reference */
  workflowFile: string;
  /** Resolved workflow name (from inner workflow_started) */
  workflowName: string;
  status: WorkflowStatus;
  /** Graph structure — isolated from parent */
  agents: WorkflowAgent[];
  routes: RouteEdge[];
  parallelGroups: ParallelGroup[];
  forEachGroups: ForEachGroup[];
  nodes: Record<string, NodeData>;
  groupProgress: Record<string, GroupProgress>;
  highlightedEdges: HighlightedEdge[];
  entryPoint: string | null;
  /** Nested child contexts (subworkflows within this subworkflow) */
  children: SubworkflowContext[];
  /** Counters */
  agentsCompleted: number;
  agentsTotal: number;
  totalCost: number;
  /** Provenance of the executions behind `totalCost`, counted under the same predicate. */
  billingCounts: BillingCounts;
  totalTokens: number;
  /** Agents that spent tokens but had no available pricing (see #265) */
  unpricedCount: number;
  /** Event/activity log scoped to this context */
  eventLog: LogEntry[];
  activityLog: ActivityLogEntry[];
  workflowOutput: unknown | null;
  workflowFailure: { error_type?: string; message?: string } | null;
}

/** Breadcrumb entry for navigation */
export interface BreadcrumbEntry {
  label: string;
  /** Index path to reach this context: [] = root, [0] = first child, [0, 2] = grandchild */
  path: number[];
}

export interface HighlightedEdge {
  from: string;
  to: string;
  state: 'highlighted' | 'taken' | 'failed';
}

export type LogLevel = 'info' | 'success' | 'error' | 'warning' | 'debug';

export type ActivityLogType = 'reasoning' | 'tool-start' | 'tool-complete' | 'turn' | 'message' | 'prompt' | 'parse-recovery' | 'compaction-config' | 'compaction-start' | 'compaction-complete' | 'compaction-error';

export interface LogEntry {
  timestamp: number;
  level: LogLevel;
  source: string;
  message: string;
  detail?: string;
}

export interface ActivityLogEntry {
  timestamp: number;
  source: string;
  type: ActivityLogType;
  message: string;
  detail?: string | null;
}

interface WorkflowState {
  // Workflow metadata
  workflowName: string;
  workflowStatus: WorkflowStatus;
  workflowStartTime: number | null;
  workflowFailure: { error_type?: string; message?: string; elapsed_seconds?: number; timeout_seconds?: number; current_agent?: string; checkpoint_path?: string; checkpoint_unavailable_reason?: string; stopped_by_user?: boolean; termination_reason?: string; terminated_by?: string; is_explicit?: boolean; status?: string } | null;
  workflowFailedAgent: string | null;
  workflowYaml: string | null;
  conductorVersion: string | null;
  entryPoint: string | null;

  // Explicit-termination metadata, populated for both success and failure
  // terminations (see issue #219). When present, the WorkflowSuccessBanner /
  // WorkflowErrorBanner can show the structured reason and terminate step
  // name in addition to the generic completion / failure banners.
  workflowTermination: {
    is_explicit: boolean;
    status: 'success' | 'failed';
    termination_reason?: string;
    terminated_by?: string;
  } | null;

  // Graph structure
  agents: WorkflowAgent[];
  routes: RouteEdge[];
  parallelGroups: ParallelGroup[];
  forEachGroups: ForEachGroup[];

  // Node state
  nodes: Record<string, NodeData>;
  groupProgress: Record<string, GroupProgress>;

  // Edge highlights
  highlightedEdges: HighlightedEdge[];

  // Counters
  agentsCompleted: number;
  agentsTotal: number;
  totalCost: number;
  /** Provenance of the executions behind `totalCost`, counted under the same predicate. */
  billingCounts: BillingCounts;
  totalTokens: number;
  /** Agents that spent tokens but had no available pricing (see #265) */
  unpricedCount: number;

  // UI state
  selectedNode: string | null;
  wsStatus: WsStatus;
  /**
   * Timestamp (ms) of when the WebSocket last dropped from `'connected'`.
   * Set on a fresh disconnect, preserved through the connecting/reconnecting
   * retry churn (so backoff cycling doesn't reset it), and cleared back to
   * `null` once reconnected. Used to detect a dashboard stuck reconnecting
   * for too long after the underlying process silently died (issue #330).
   */
  wsDisconnectedSince: number | null;
  /**
   * Set when the WebSocket handshake appears to have been rejected by the
   * server's auth guard (issue #397) rather than a generic network drop:
   * `/api/state` succeeded (so the server is reachable) but the
   * subsequent `/ws` connection closed without ever reaching `onopen`.
   * A rejected handshake is otherwise indistinguishable from a dead
   * process — both surface as `onclose` code 1006 — so without this the
   * dashboard looks "healthy" while every gate approval, dialog reply, and
   * guidance submission silently goes nowhere.
   */
  wsAuthFailed: boolean;
  /**
   * Set when a user action tried to send over the WebSocket
   * (`sendGateResponse`/`sendDialogMessage`/`sendDialogDecline`/
   * `sendIterationLimitResponse`) while it wasn't connected, so the UI can
   * surface "your response was not sent" instead of silently discarding
   * the click (issue #397).
   */
  wsSendFailed: boolean;
  /** `system.log_file` (the always-on `*.events.jsonl` structured event log, unrelated to `--log-file`) from the root `workflow_started` event, when non-empty (issue #330). */
  systemLogFile: string | null;
  /** `system.bg_stderr_log` from the root `workflow_started` event, only present for `--web-bg` runs (issue #330). */
  bgStderrLog: string | null;
  /** `system.bg_stdout_log` from the root `workflow_started` event, only present for `--web-bg` runs (issue #330). */
  bgStdoutLog: string | null;

  // Event log (terminal-like output)
  eventLog: LogEntry[];
  activityLog: ActivityLogEntry[];
  workflowOutput: unknown | null;
  lastEventTime: number | null;
  isPaused: boolean;
  /** Set when the engine is blocked on a max-iterations gate (issue #134). */
  iterationLimitGate: IterationLimitReachedData | null;
  /**
   * The server refused this client's last gate response (duplicate, stale,
   * past the deadline, or incomplete). Scoped by `prompt_id`; only the
   * matching prompt shows it.
   */
  gateSubmissionError: GateResponseRejectedData | null;
  /** Accumulated mid-run guidance entries, in submission/application order (issue #400). */
  userGuidance: GuidanceEntry[];

  // --- Continue-as-new generations (issue #669) ---
  /** Current generation of the run; 1 for legacy runs and before any continuation. */
  generation: number;
  /** The run can continue as new: its events carry `generation` or a route targets `$continue`. */
  continuationEnabled: boolean;
  /** When the current generation began (the root start time for generation 1). */
  generationStartTime: number | null;
  /** The latest `run_continued` marker, or null before the first continuation. */
  lastContinuation: RunContinuedData | null;

  // --- Subworkflow depth tracking ---
  /** Current nesting depth: 0 = root workflow events are active */
  wfDepth: number;
  /** Subworkflow contexts — each child workflow gets isolated state */
  subworkflowContexts: SubworkflowContext[];
  /** The context currently being populated by child events (stack of indices into children arrays) */
  activeContextPath: number[];

  // --- Breadcrumb navigation ---
  /** Path to the currently *viewed* context ([] = root) */
  viewContextPath: number[];

  /**
   * Context keys (see `lib/node-id.ts` `contextKey`) whose subworkflow DAG is
   * expanded inline in the graph. Empty = everything collapsed (default), which
   * renders identically to the pre-inline single-context view.
   */
  expandedContexts: Set<string>;

  /** A reveal originating outside ReactFlow (for example, the decisions panel). */
  revealRequest: NodeRevealRequest | null;
  /** User-controlled panel preference for the current page session. */
  pendingPanelCollapsed: boolean;
  /** Increments only for user navigation; pending deep links must yield to it. */
  userSelectionVersion: number;

  // Replay mode state
  replayMode: boolean;
  replayEvents: WorkflowEvent[];
  replayPosition: number;
  replayTotalEvents: number;
  replayPlaying: boolean;
  replaySpeed: number;

  // Actions
  processEvent: (event: WorkflowEvent) => void;
  replayState: (events: WorkflowEvent[]) => void;
  selectNode: (name: string | null) => void;
  cancelPendingDeepLink: () => void;
  setWsStatus: (status: WsStatus) => void;
  setWsAuthFailed: (failed: boolean) => void;
  setWsSendFailed: (failed: boolean) => void;
  setEdgeHighlight: (from: string, to: string, state: 'highlighted' | 'taken' | 'failed') => void;
  clearEdgeHighlight: (from: string, to: string) => void;

  // Breadcrumb navigation actions
  navigateToContext: (path: number[]) => void;
  navigateUp: () => void;
  navigateIntoSubworkflow: (slotKey: string) => void;

  /** Toggle inline expansion of a subworkflow context by its context key. */
  toggleContextExpanded: (contextKey: string) => void;

  /** Mark a set of subworkflow context keys as expanded inline (union). */
  expandContexts: (contextKeys: string[]) => void;

  /** Collapse a set of subworkflow context keys (difference). */
  collapseContexts: (contextKeys: string[]) => void;

  /** Queue a root-framed reveal for the graph to consume. */
  requestNodeReveal: (target: NodeRevealTarget) => void;
  clearNodeReveal: (requestId: number) => void;
  setPendingPanelCollapsed: (collapsed: boolean) => void;

  // Computed: get the currently viewed context's data
  getViewedContext: () => {
    workflowName: string;
    agents: WorkflowAgent[];
    routes: RouteEdge[];
    parallelGroups: ParallelGroup[];
    forEachGroups: ForEachGroup[];
    nodes: Record<string, NodeData>;
    groupProgress: Record<string, GroupProgress>;
    highlightedEdges: HighlightedEdge[];
    entryPoint: string | null;
    subworkflowContexts: SubworkflowContext[];
  };
  getBreadcrumbs: () => BreadcrumbEntry[];

  // Replay actions
  setReplayMode: (events: WorkflowEvent[]) => void;
  markReplayMode: () => void;
  setReplayPosition: (position: number) => void;
  setReplayPlaying: (playing: boolean) => void;
  setReplaySpeed: (speed: number) => void;

  // WebSocket send function (set by use-websocket hook)
  _wsSend: ((data: object) => void) | null;
  setWsSend: (fn: ((data: object) => void) | null) => void;
  sendGateResponse: (agentName: string, selectedValue: string, additionalInput?: Record<string, string>, promptId?: string | null) => void;
  // Dialog state
  activeDialog: { agentName: string; dialogId: string } | null;
  dialogEngaged: boolean;
  engageDialog: () => void;
  disengageDialog: () => void;
  sendDialogMessage: (agentName: string, dialogId: string, message: string) => void;
  sendDialogDecline: (agentName: string, dialogId: string) => void;
  /**
   * Resolve a max-iterations gate from the dashboard (issue #198).
   *
   * Send ``additionalIterations === 0`` to stop the workflow, or any positive
   * integer to continue with N more iterations. ``gateId`` must match the
   * id from the most recent ``iteration_limit_reached`` event so the engine
   * ignores stale responses.
   *
   * ``target`` uses a discriminated union — exactly one of ``agent_name`` or
   * ``group_name`` must be set, preventing accidental dual-target payloads
   * that the engine wouldn't know how to interpret.
   */
  sendIterationLimitResponse: (
    target: IterationLimitResponseTarget,
    gateId: string,
    additionalIterations: number,
  ) => void;

  /**
   * Submit mid-run guidance text to the running workflow (issue #400).
   *
   * POSTs to ``/api/guidance`` (not the WebSocket — a 403/409/422 needs a
   * status code the caller can render, and an HTTP response is the one
   * server-side code path shared with ``conductor guide``). Returns a
   * discriminated result so the modal can show the exact rejection reason
   * (403/409/422) rather than a generic failure, and separately handle an
   * unreachable dashboard.
   */
  sendGuidance: (
    text: string,
  ) => Promise<
    | { ok: true; pending: number; paused: boolean }
    | { ok: false; status: number | null; error: string }
  >;
}

function ensureNode(nodes: Record<string, NodeData>, name: string, type: NodeType = 'agent'): NodeData {
  if (!nodes[name]) {
    nodes[name] = { name, status: 'pending', type, activity: [] };
  }
  if (!nodes[name]!.activity) {
    nodes[name]!.activity = [];
  }
  return nodes[name]!;
}

function resetGateTimeout(
  node: NodeData,
  data: Pick<GatePresentedData, 'deadline' | 'timeout'>,
): void {
  node.gate_deadline = data.deadline ?? null;
  node.gate_timeout = data.timeout ?? null;
  node.gate_timed_out = false;
  node.resolved_by = null;
  node.completion_resolved_by = null;
}

function addActivity(nodes: Record<string, NodeData>, agentName: string, entry: ActivityEntry) {
  const nd = ensureNode(nodes, agentName);
  nd.activity.push(entry);
}

/** Create a new reference for a node to ensure React/ReactFlow detects the change. */
function replaceNode(nodes: Record<string, NodeData>, name: string): void {
  if (nodes[name]) {
    nodes[name] = { ...nodes[name]! };
  }
}

/** Add an activity entry to a for-each item's activity array. */
function addForEachItemActivity(nodes: Record<string, NodeData>, groupName: string, itemKey: string, entry: ActivityEntry): void {
  const nd = nodes[groupName];
  if (!nd?.for_each_items) return;
  const item = nd.for_each_items.find((i) => i.key === itemKey);
  if (item) {
    item.activity.push(entry);
  }
}

// ---------------------------------------------------------------------------
// Subworkflow context helpers
// ---------------------------------------------------------------------------

function createSubworkflowContext(parentAgent: string, iteration: number, workflowFile: string, slotKey?: string): SubworkflowContext {
  return {
    parentAgent,
    iteration,
    slotKey: slotKey ?? parentAgent,
    workflowFile,
    workflowName: '',
    status: 'pending',
    agents: [],
    routes: [],
    parallelGroups: [],
    forEachGroups: [],
    nodes: {},
    groupProgress: {},
    highlightedEdges: [],
    entryPoint: null,
    children: [],
    agentsCompleted: 0,
    agentsTotal: 0,
    totalCost: 0,
    totalTokens: 0,
    unpricedCount: 0,
    billingCounts: emptyBillingCounts(),
    eventLog: [],
    activityLog: [],
    workflowOutput: null,
    workflowFailure: null,
  };
}

/**
 * Build a `pending` placeholder `SubworkflowContext` from a statically
 * eager-resolved `StaticSubworkflowTopology` (see `WorkflowStartedData`'s
 * `subworkflow` field, produced by
 * `WorkflowEngine._build_static_subworkflow_topology`). This lets the graph
 * render — and lets the user expand — a sub-workflow's internal DAG before
 * the engine ever reaches that step, reusing the exact same
 * `SubworkflowContext` / expansion-key machinery as a runtime child (see
 * `subworkflow_started`, which locates and reuses this placeholder by
 * `slotKey` instead of pushing a duplicate once the step actually starts).
 *
 * Recurses into nested `type: workflow` agents so multi-level static
 * previews are expandable all the way down.
 */
function buildStaticChildContext(
  parentAgentName: string,
  topology: StaticSubworkflowTopology,
  workflowFile: string,
): SubworkflowContext {
  const ctx = createSubworkflowContext(parentAgentName, 1, workflowFile, parentAgentName);
  ctx.workflowName = topology.name || '';
  ctx.entryPoint = topology.entry_point || null;
  ctx.agents = topology.agents;
  ctx.routes = topology.routes || [];
  ctx.parallelGroups = topology.parallel_groups || [];
  ctx.forEachGroups = topology.for_each_groups || [];

  const groupAgents = new Set<string>();
  const agentNames = new Set<string>();
  const agentTypes = new Map<string, NodeType>(ctx.agents.map((a) => [a.name, (a.type || 'agent') as NodeType]));
  for (const pg of ctx.parallelGroups) {
    for (const a of pg.agents) groupAgents.add(a);
    agentNames.add(pg.name);
    ensureNode(ctx.nodes, pg.name, 'parallel_group');
    ctx.groupProgress[pg.name] = { total: pg.agents.length, completed: 0, failed: 0 };
    for (const agentName of pg.agents) ensureNode(ctx.nodes, agentName, agentTypes.get(agentName) || 'agent');
  }
  for (const fg of ctx.forEachGroups) {
    agentNames.add(fg.name);
    ensureNode(ctx.nodes, fg.name, 'for_each_group');
    ctx.groupProgress[fg.name] = { total: 0, completed: 0, failed: 0 };
  }
  for (const a of ctx.agents) {
    if (agentNames.has(a.name) || groupAgents.has(a.name)) continue;
    const nodeType = (a.type || 'agent') as NodeType;
    ensureNode(ctx.nodes, a.name, nodeType);
    agentNames.add(a.name);
  }
  // Seed nested static previews for every `type: workflow` agent — including
  // ones that belong to a parallel group — not just "standalone" agents.
  // Node creation above intentionally skips parallel-group members (they
  // already got a node from the `pg.agents` loop), but a static preview is
  // still owed to them regardless of group membership.
  seedStaticSubworkflowChildren(ctx.agents, ctx.children);
  return ctx;
}

/**
 * Push static child-context placeholders (see `buildStaticChildContext`)
 * for every `type: workflow` agent in `agents` that carries an eagerly
 * resolved `subworkflow` topology and doesn't already have a runtime or
 * placeholder child in `children` (matched by slotKey === agent name).
 * Called from the `workflow_started` handler for both the root workflow
 * and every child sub-workflow, so previews are built at every depth.
 */
function seedStaticSubworkflowChildren(
  agents: WorkflowAgent[],
  children: SubworkflowContext[],
): void {
  for (const a of agents) {
    if (a.type !== 'workflow' || !a.subworkflow) continue;
    if (children.some((c) => c.slotKey === a.name)) continue;
    children.push(buildStaticChildContext(a.name, a.subworkflow, ''));
  }
}

/**
 * Shallow-clone a single SubworkflowContext's own mutable containers
 * (`nodes`, `groupProgress`, `routes`, `highlightedEdges`, `children`,
 * `agents`, `parallelGroups`, `forEachGroups`, `eventLog`, `activityLog`).
 * Grandchildren inside `children` are NOT deep-cloned — callers that need to
 * descend further re-clone the next level themselves (see
 * `resolveMutableContext`), leaving untouched sibling subtrees at their
 * existing references.
 */
function cloneContextShallow(ctx: SubworkflowContext): SubworkflowContext {
  return {
    ...ctx,
    agents: [...ctx.agents],
    routes: [...ctx.routes],
    parallelGroups: [...ctx.parallelGroups],
    forEachGroups: [...ctx.forEachGroups],
    nodes: { ...ctx.nodes },
    groupProgress: { ...ctx.groupProgress },
    highlightedEdges: [...ctx.highlightedEdges],
    eventLog: [...ctx.eventLog],
    activityLog: [...ctx.activityLog],
    children: [...ctx.children],
  };
}

/**
 * Clone-on-write along a single index path into the SubworkflowContext tree.
 *
 * React/Zustand only re-render on a reference change, so any container a
 * handler mutates needs a fresh reference for the update to be noticed.
 * `processEvent` already does this for root-level `nodes`/`groupProgress`/
 * `eventLog`/`activityLog` on every event. Event handlers reached through
 * `activeTarget()` mutate the equivalent containers *inside* a resolved
 * `SubworkflowContext` — this helper gives them the same guarantee, but
 * scoped to just the branch being touched: only the top-level array and the
 * ancestor chain down to (and including) `indexPath` get a new reference.
 * Every sibling subtree, including its own unmodified descendants, keeps
 * its existing reference, so unrelated selectors/`useMemo` calls don't
 * spuriously recompute on events that don't touch them.
 *
 * Mutates `state.subworkflowContexts` in place with the freshly-spliced
 * clone and returns the cloned context at the end of `indexPath` (or `null`
 * if `indexPath` is empty or doesn't resolve — the top-level array is still
 * cloned in that case, which callers rely on before pushing a new root-level
 * context, e.g. `subworkflow_started`).
 */
function resolveMutableContext(state: MutableState, indexPath: number[]): SubworkflowContext | null {
  function cloneSpine(contexts: SubworkflowContext[], path: number[]): { contexts: SubworkflowContext[]; ctx: SubworkflowContext | null } {
    const newContexts = [...contexts];
    if (path.length === 0) return { contexts: newContexts, ctx: null };
    const idx = path[0]!;
    const original = newContexts[idx];
    if (!original) return { contexts: newContexts, ctx: null };
    const cloned = cloneContextShallow(original);
    if (path.length > 1) {
      const childResult = cloneSpine(original.children, path.slice(1));
      cloned.children = childResult.contexts;
      newContexts[idx] = cloned;
      return { contexts: newContexts, ctx: childResult.ctx };
    }
    newContexts[idx] = cloned;
    return { contexts: newContexts, ctx: cloned };
  }

  const result = cloneSpine(state.subworkflowContexts, indexPath);
  state.subworkflowContexts = result.contexts;
  return result.ctx;
}

/**
 * Slot-path variant of `resolveMutableContext`: resolves `slotPath` via
 * `resolveSlotPath` (read-only) and then clones the spine for mutation.
 * Returns the resolved `indexPath` alongside the freshly-cloned `ctx`.
 */
function resolveMutableSlotPath(
  state: MutableState,
  slotPath: string[],
): { indexPath: number[]; ctx: SubworkflowContext | null } | null {
  const resolved = resolveSlotPath(state.subworkflowContexts, slotPath);
  if (!resolved) return null;
  const ctx = resolveMutableContext(state, resolved.indexPath);
  return { indexPath: resolved.indexPath, ctx };
}

/** Resolve a SubworkflowContext from a path of indices (e.g. [0, 2] = first child's third child). */
function resolveContext(contexts: SubworkflowContext[], path: number[]): SubworkflowContext | null {
  if (path.length === 0) return null;
  let ctx: SubworkflowContext | undefined = contexts[path[0]!];
  for (let i = 1; i < path.length && ctx; i++) {
    ctx = ctx.children[path[i]!];
  }
  return ctx ?? null;
}

/**
 * Walk the subworkflow context tree by slot keys, returning the index path
 * (numeric, for use with resolveContext) and the resolved context.
 *
 * For each slot, matches the newest matching context to support re-runs /
 * iteration loops where the same slot key appears multiple times. Note the
 * consequence: older iterations of the same slot become unreachable via this
 * path resolver — late-arriving events targeting them must use the index
 * path captured at the time the iteration was active. Issue #145 (S3).
 *
 * Returns null if any segment cannot be matched.
 */
function resolveSlotPath(
  contexts: SubworkflowContext[],
  slotPath: string[],
): { indexPath: number[]; ctx: SubworkflowContext | null } | null {
  if (slotPath.length === 0) {
    return { indexPath: [], ctx: null };
  }
  const indexPath: number[] = [];
  let current = contexts;
  let ctx: SubworkflowContext | null = null;
  for (const slot of slotPath) {
    // Match newest matching slot (handles re-runs / iteration loops).
    let foundIdx = -1;
    for (let i = current.length - 1; i >= 0; i--) {
      if (current[i]!.slotKey === slot) {
        foundIdx = i;
        break;
      }
    }
    if (foundIdx === -1) return null;
    indexPath.push(foundIdx);
    ctx = current[foundIdx]!;
    current = ctx.children;
  }
  return { indexPath, ctx };
}

/** Find a child context by slot key within a context's children. */
function findChildContext(
  contexts: SubworkflowContext[],
  slotKey: string,
): { ctx: SubworkflowContext; index: number } | null {
  // Iterate newest-first so that re-runs of the same slot pick the latest.
  for (let i = contexts.length - 1; i >= 0; i--) {
    const c = contexts[i]!;
    if (c.slotKey === slotKey) {
      return { ctx: c, index: i };
    }
  }
  return null;
}

/** Get the nodes/routes/etc. for the currently active child context (where events should be routed). */
function _getActiveChildState(state: WorkflowState): { nodes: Record<string, NodeData>; groupProgress: Record<string, GroupProgress>; eventLog: LogEntry[]; activityLog: ActivityLogEntry[] } | null {
  if (state.activeContextPath.length === 0) return null;
  const ctx = resolveContext(state.subworkflowContexts, state.activeContextPath);
  if (!ctx) return null;
  return { nodes: ctx.nodes, groupProgress: ctx.groupProgress, eventLog: ctx.eventLog, activityLog: ctx.activityLog };
}
void _getActiveChildState; // suppress unused warning

/** Generation fields every full re-derivation (snapshot, replay seek) starts from. */
const GENERATION_RESET = {
  generation: 1,
  continuationEnabled: false,
  generationStartTime: null,
  lastContinuation: null,
} as const;

export const useWorkflowStore = create<WorkflowState>((set, get) => ({
  workflowName: '',
  workflowStatus: 'pending',
  workflowStartTime: null,
  workflowFailure: null,
  workflowFailedAgent: null,
  workflowTermination: null,
  workflowYaml: null,
  conductorVersion: null,
  entryPoint: null,
  agents: [],
  routes: [],
  parallelGroups: [],
  forEachGroups: [],
  nodes: {},
  groupProgress: {},
  highlightedEdges: [],
  agentsCompleted: 0,
  agentsTotal: 0,
  totalCost: 0,
  totalTokens: 0,
  unpricedCount: 0,
  billingCounts: emptyBillingCounts(),
  selectedNode: null,
  wsStatus: 'connecting',
  wsDisconnectedSince: null,
  wsAuthFailed: false,
  wsSendFailed: false,
  systemLogFile: null,
  bgStderrLog: null,
  bgStdoutLog: null,
  eventLog: [],
  activityLog: [],
  workflowOutput: null,
  lastEventTime: null,
  isPaused: false,
  iterationLimitGate: null,
  gateSubmissionError: null,
  userGuidance: [],
  generation: 1,
  continuationEnabled: false,
  generationStartTime: null,
  lastContinuation: null,
  wfDepth: 0,
  subworkflowContexts: [],
  activeContextPath: [],
  viewContextPath: [],
  expandedContexts: new Set<string>(),
  revealRequest: null,
  pendingPanelCollapsed: false,
  userSelectionVersion: 0,
  replayMode: false,
  replayEvents: [],
  replayPosition: 0,
  replayTotalEvents: 0,
  replayPlaying: false,
  replaySpeed: 1,
  _wsSend: null,

  setWsSend: (fn) => {
    set({ _wsSend: fn });
  },

  sendGateResponse: (agentName, selectedValue, additionalInput, promptId) => {
    const send = useWorkflowStore.getState()._wsSend;
    // A new submission supersedes any earlier refusal for this prompt.
    set({ gateSubmissionError: null });
    if (send) {
      send({
        type: 'gate_response',
        agent_name: agentName,
        selected_value: selectedValue,
        additional_input: additionalInput || {},
        // Echoed so the engine can drop a click that lands after the next
        // question opened — every prompt in a questions node shares one name.
        prompt_id: promptId ?? null,
      });
      set({ wsSendFailed: false });
    } else {
      console.error('sendGateResponse: WebSocket not connected, response was not sent');
      set({ wsSendFailed: true });
    }
  },

  activeDialog: null,
  dialogEngaged: false,

  engageDialog: () => {
    set({ dialogEngaged: true });
  },
  disengageDialog: () => {
    set({ dialogEngaged: false });
  },

  sendDialogMessage: (agentName, dialogId, message) => {
    const send = useWorkflowStore.getState()._wsSend;
    if (send) {
      send({
        type: 'dialog_message',
        agent_name: agentName,
        dialog_id: dialogId,
        content: message,
      });
      // No optimistic update — the server echoes the user message back as a
      // `dialog_message` event with role='user', and the handler below flips
      // `dialog_awaiting_response` accordingly. Keeps state transitions in one
      // place and avoids a race where the agent reply arrives before the
      // optimistic set commits.
      set({ wsSendFailed: false });
    } else {
      console.error('sendDialogMessage: WebSocket not connected, message was not sent');
      set({ wsSendFailed: true });
    }
  },

  sendDialogDecline: (agentName, dialogId) => {
    const send = useWorkflowStore.getState()._wsSend;
    if (send) {
      send({
        type: 'dialog_decline',
        agent_name: agentName,
        dialog_id: dialogId,
      });
      set({ wsSendFailed: false });
    } else {
      console.error('sendDialogDecline: WebSocket not connected, decline was not sent');
      set({ wsSendFailed: true });
    }
  },

  sendIterationLimitResponse: (target, gateId, additionalIterations) => {
    const send = useWorkflowStore.getState()._wsSend;
    if (!send) {
      console.error(
        'sendIterationLimitResponse: WebSocket not connected, response was not sent',
      );
      set({ wsSendFailed: true });
      return;
    }
    // Clamp to non-negative integer. 0 means "stop", N>0 means "continue with N more".
    const additional = Math.max(0, Math.floor(Number(additionalIterations) || 0));
    // ``target`` is a discriminated union — exactly one branch is set, so a
    // simple `in` narrowing produces the right payload shape without risk of
    // sending both fields.
    const targetFields =
      'agent_name' in target
        ? { agent_name: target.agent_name }
        : { group_name: target.group_name };
    send({
      type: 'iteration_limit_response',
      gate_id: gateId,
      ...targetFields,
      additional_iterations: additional,
    });
    set({ wsSendFailed: false });
  },

  sendGuidance: async (text) => {
    try {
      const res = await fetch('/api/guidance', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
        body: JSON.stringify({ text }),
      });
      const body = (await res.json().catch(() => ({}))) as {
        pending?: number;
        paused?: boolean;
        error?: string;
      };
      if (res.ok) {
        return { ok: true, pending: body.pending ?? 0, paused: body.paused ?? false };
      }
      return { ok: false, status: res.status, error: body.error || `HTTP ${res.status}` };
    } catch {
      return { ok: false, status: null, error: 'The dashboard is unreachable.' };
    }
  },

  processEvent: (event: WorkflowEvent) => {
    const handler = eventHandlers[event.type];
    set((state) => {
      const newState = {
        ...state,
        nodes: { ...state.nodes },
        groupProgress: { ...state.groupProgress },
        eventLog: [...state.eventLog],
        activityLog: [...state.activityLog],
        lastEventTime: event.timestamp,
      };
      if (handler) {
        handler(newState, event.data, event.timestamp);
      }
      const logEntry = buildLogEntry(event);
      if (logEntry) {
        newState.eventLog.push(logEntry);
      }
      const activityEntry = buildActivityLogEntry(event);
      if (activityEntry) {
        newState.activityLog.push(activityEntry);
      }
      return newState;
    });
  },

  replayState: (events: WorkflowEvent[]) => {
    set((state) => {
      const newState: WorkflowState = {
        ...state,
        agentsCompleted: 0,
        totalCost: 0,
        totalTokens: 0,
        unpricedCount: 0,
        billingCounts: emptyBillingCounts(),
        nodes: {},
        groupProgress: {},
        highlightedEdges: [],
        eventLog: [],
        activityLog: [],
        workflowOutput: null,
        workflowFailedAgent: null,
        workflowTermination: null,
        activeDialog: null,
        dialogEngaged: false,
        ...GENERATION_RESET,
        wfDepth: 0,
        subworkflowContexts: [],
        activeContextPath: [],
      };
      for (const event of events) {
        const handler = eventHandlers[event.type];
        if (handler) {
          handler(newState, event.data, event.timestamp);
        }
        const logEntry = buildLogEntry(event);
        if (logEntry) {
          newState.eventLog.push(logEntry);
        }
        const activityEntry = buildActivityLogEntry(event);
        if (activityEntry) {
          newState.activityLog.push(activityEntry);
        }
        newState.lastEventTime = event.timestamp;
      }
      return newState;
    });
  },

  selectNode: (name: string | null) => {
    set({ selectedNode: name });
  },

  cancelPendingDeepLink: () => {
    set((state) => ({ userSelectionVersion: state.userSelectionVersion + 1 }));
  },

  toggleContextExpanded: (contextKey: string) => {
    set((state) => {
      const next = new Set(state.expandedContexts);
      if (next.has(contextKey)) {
        next.delete(contextKey);
      } else {
        next.add(contextKey);
      }
      return { expandedContexts: next };
    });
  },

  expandContexts: (contextKeys: string[]) => {
    if (contextKeys.length === 0) return;
    set((state) => {
      const next = new Set(state.expandedContexts);
      let changed = false;
      for (const key of contextKeys) {
        if (!next.has(key)) {
          next.add(key);
          changed = true;
        }
      }
      return changed ? { expandedContexts: next } : {};
    });
  },

  collapseContexts: (contextKeys: string[]) => {
    if (contextKeys.length === 0) return;
    set((state) => {
      const next = new Set(state.expandedContexts);
      let changed = false;
      for (const key of contextKeys) {
        if (next.delete(key)) changed = true;
      }
      return changed ? { expandedContexts: next } : {};
    });
  },

  requestNodeReveal: (target) => {
    set((state) => ({
      revealRequest: {
        ...target,
        id: (state.revealRequest?.id ?? 0) + 1,
      },
    }));
  },

  clearNodeReveal: (requestId) => {
    set((state) =>
      state.revealRequest?.id === requestId
        ? { revealRequest: null }
        : {},
    );
  },

  setPendingPanelCollapsed: (collapsed) => {
    set({ pendingPanelCollapsed: collapsed });
  },

  // Latch replay mode without waiting on the event payload. `setReplayMode`
  // only runs once GET /api/state resolves, so a slow or failed fetch would
  // otherwise leave `replayMode` false and let Header render live controls
  // against a server that serves no /api/stop|resume|kill.
  markReplayMode: () => {
    set({ replayMode: true });
  },

  setReplayMode: (events: WorkflowEvent[]) => {
    set((state) => {
      const newState: WorkflowState = {
        ...state,
        replayMode: true,
        replayEvents: events,
        replayTotalEvents: events.length,
        replayPosition: events.length,
        replayPlaying: false,
        replaySpeed: 1,
        agentsCompleted: 0,
        totalCost: 0,
        totalTokens: 0,
        unpricedCount: 0,
        billingCounts: emptyBillingCounts(),
        nodes: {},
        groupProgress: {},
        highlightedEdges: [],
        eventLog: [],
        activityLog: [],
        workflowOutput: null,
        workflowFailedAgent: null,
        workflowTermination: null,
        activeDialog: null,
        dialogEngaged: false,
        ...GENERATION_RESET,
        wfDepth: 0,
        subworkflowContexts: [],
        activeContextPath: [],
        viewContextPath: [],
      };
      for (const event of events) {
        const handler = eventHandlers[event.type];
        if (handler) handler(newState, event.data, event.timestamp);
        const logEntry = buildLogEntry(event);
        if (logEntry) newState.eventLog.push(logEntry);
        const activityEntry = buildActivityLogEntry(event);
        if (activityEntry) newState.activityLog.push(activityEntry);
        newState.lastEventTime = event.timestamp;
      }
      return newState;
    });
  },

  setReplayPosition: (position: number) => {
    set((state) => {
      const events = state.replayEvents.slice(0, position);
      const newState: WorkflowState = {
        ...state,
        replayPosition: position,
        agentsCompleted: 0,
        totalCost: 0,
        totalTokens: 0,
        unpricedCount: 0,
        billingCounts: emptyBillingCounts(),
        nodes: {},
        groupProgress: {},
        highlightedEdges: [],
        eventLog: [],
        activityLog: [],
        workflowOutput: null,
        workflowFailedAgent: null,
        workflowTermination: null,
        workflowStatus: 'pending',
        workflowStartTime: null,
        workflowName: '',
        workflowFailure: null,
        entryPoint: null,
        agents: [],
        routes: [],
        parallelGroups: [],
        forEachGroups: [],
        isPaused: false,
        iterationLimitGate: null,
        gateSubmissionError: null,
        userGuidance: [],
        lastEventTime: null,
        activeDialog: null,
        dialogEngaged: false,
        ...GENERATION_RESET,
        wfDepth: 0,
        subworkflowContexts: [],
        activeContextPath: [],
        viewContextPath: [],
      };
      for (const event of events) {
        const handler = eventHandlers[event.type];
        if (handler) handler(newState, event.data, event.timestamp);
        const logEntry = buildLogEntry(event);
        if (logEntry) newState.eventLog.push(logEntry);
        const activityEntry = buildActivityLogEntry(event);
        if (activityEntry) newState.activityLog.push(activityEntry);
        newState.lastEventTime = event.timestamp;
      }
      return newState;
    });
  },

  setReplayPlaying: (playing: boolean) => {
    set({ replayPlaying: playing });
  },

  setReplaySpeed: (speed: number) => {
    set({ replaySpeed: speed });
  },

  setWsStatus: (status: WsStatus) => {
    set((prev) => {
      // Track when the connection last dropped from a healthy state so a
      // "stuck reconnecting" banner (#330) can measure elapsed time across
      // the connecting/reconnecting backoff churn, rather than resetting
      // every retry cycle. Starts the clock on a *fresh* disconnect
      // (previous status was 'connected') OR on the very first failed
      // connection attempt (wsDisconnectedSince still null from the
      // initial 'connecting' state) -- without the latter, a WebSocket
      // that never connects at all (e.g. rejected at the auth guard, issue
      // #397) never starts the clock, so the banner never fires even
      // though the dashboard looks identically "stuck" to the user. Once
      // set, preserve it through subsequent non-connected statuses; clear
      // it once reconnected.
      let wsDisconnectedSince = prev.wsDisconnectedSince;
      if (status === 'connected') {
        wsDisconnectedSince = null;
      } else if (prev.wsStatus === 'connected' || wsDisconnectedSince === null) {
        wsDisconnectedSince = Date.now();
      }
      return { wsStatus: status, wsDisconnectedSince };
    });
  },

  setWsAuthFailed: (failed: boolean) => {
    set({ wsAuthFailed: failed });
  },

  setWsSendFailed: (failed: boolean) => {
    set({ wsSendFailed: failed });
  },

  setEdgeHighlight: (from: string, to: string, state: 'highlighted' | 'taken' | 'failed') => {
    set((prev) => ({
      highlightedEdges: [
        ...prev.highlightedEdges.filter((e) => !(e.from === from && e.to === to)),
        { from, to, state },
      ],
    }));
  },

  clearEdgeHighlight: (from: string, to: string) => {
    set((prev) => ({
      highlightedEdges: prev.highlightedEdges.filter((e) => !(e.from === from && e.to === to)),
    }));
  },

  // --- Breadcrumb navigation ---

  navigateToContext: (path: number[]) => {
    set({ viewContextPath: path, selectedNode: null });
  },

  navigateUp: () => {
    set((prev) => ({
      viewContextPath: prev.viewContextPath.slice(0, -1),
      selectedNode: null,
    }));
  },

  navigateIntoSubworkflow: (slotKey: string) => {
    const state = get();
    // Determine which context list to search in
    const viewPath = state.viewContextPath;
    let contexts: SubworkflowContext[];
    if (viewPath.length === 0) {
      contexts = state.subworkflowContexts;
    } else {
      const parent = resolveContext(state.subworkflowContexts, viewPath);
      if (!parent) return;
      contexts = parent.children;
    }
    const found = findChildContext(contexts, slotKey);
    if (found) {
      set({ viewContextPath: [...viewPath, found.index], selectedNode: null });
    }
  },

  getViewedContext: () => {
    const state = get();
    if (state.viewContextPath.length === 0) {
      return {
        workflowName: state.workflowName,
        agents: state.agents,
        routes: state.routes,
        parallelGroups: state.parallelGroups,
        forEachGroups: state.forEachGroups,
        nodes: state.nodes,
        groupProgress: state.groupProgress,
        highlightedEdges: state.highlightedEdges,
        entryPoint: state.entryPoint,
        subworkflowContexts: state.subworkflowContexts,
      };
    }
    const ctx = resolveContext(state.subworkflowContexts, state.viewContextPath);
    if (!ctx) {
      // Stale path — reset to root
      return {
        workflowName: state.workflowName,
        agents: state.agents,
        routes: state.routes,
        parallelGroups: state.parallelGroups,
        forEachGroups: state.forEachGroups,
        nodes: state.nodes,
        groupProgress: state.groupProgress,
        highlightedEdges: state.highlightedEdges,
        entryPoint: state.entryPoint,
        subworkflowContexts: state.subworkflowContexts,
      };
    }
    return {
      workflowName: ctx.workflowName,
      agents: ctx.agents,
      routes: ctx.routes,
      parallelGroups: ctx.parallelGroups,
      forEachGroups: ctx.forEachGroups,
      nodes: ctx.nodes,
      groupProgress: ctx.groupProgress,
      highlightedEdges: ctx.highlightedEdges,
      entryPoint: ctx.entryPoint,
      subworkflowContexts: ctx.children,
    };
  },

  getBreadcrumbs: () => {
    const state = get();
    const crumbs: BreadcrumbEntry[] = [{ label: state.workflowName || 'Root', path: [] }];
    let contexts = state.subworkflowContexts;
    for (let i = 0; i < state.viewContextPath.length; i++) {
      const idx = state.viewContextPath[i]!;
      const ctx = contexts[idx];
      if (!ctx) break;
      // Prefer the slot key (e.g. "plan_children_group[2]") so concurrent
      // for_each iterations are distinguishable; fall back to workflow name.
      const baseLabel = ctx.slotKey || ctx.workflowName || ctx.workflowFile || ctx.parentAgent;
      // Sequential subworkflows share slotKey === agentName, so a loop-back
      // re-invocation collides with its earlier sibling (issue #365) —
      // append the iteration number when siblings share a slotKey.
      const sameSlotSiblingCount = contexts.filter((c) => c.slotKey === ctx.slotKey).length;
      const label =
        sameSlotSiblingCount > 1 ? `${baseLabel} (iteration ${ctx.iteration})` : baseLabel;
      crumbs.push({ label, path: state.viewContextPath.slice(0, i + 1) });
      contexts = ctx.children;
    }
    return crumbs;
  },
}));

// --- Event handlers (mutate the passed state directly) ---

type MutableState = WorkflowState;

/** Get the nodes/groupProgress/routes/highlightedEdges for the context that should receive the event.
 *
 * Routing is keyed strictly off the engine-supplied `subworkflow_path` stamp:
 * sub-workflow engines tag every event with their depth-aware path, the root
 * engine emits no stamp, and we resolve accordingly. This avoids conflating
 * "where did this event originate" (engine state) with "where is the user
 * looking" (UI state) — earlier versions fell back to `activeContextPath`
 * for unstamped events, which incorrectly routed parent-level events such
 * as `for_each_item_started` into whichever sub-workflow the user (or a
 * prior `subworkflow_started` event) had advanced the cursor into,
 * silently dropping iterations from the parent's for-each panel.
 */
function activeTarget(
  state: MutableState,
  data?: Record<string, unknown>,
): {
  agents: WorkflowAgent[];
  nodes: Record<string, NodeData>;
  groupProgress: Record<string, GroupProgress>;
  routes: RouteEdge[];
  highlightedEdges: HighlightedEdge[];
  addCost: (cost: number) => void;
  addTokens: (tokens: number) => void;
  addUnpriced: () => void;
  addBilling: (mode: BillingMode | null) => void;
  incrCompleted: () => void;
} {
  let ctx: SubworkflowContext | null = null;
  const subPath = data?.subworkflow_path;
  if (Array.isArray(subPath) && subPath.length > 0) {
    ctx = resolveMutableSlotPath(state, subPath as string[])?.ctx ?? null;
  }
  if (ctx) {
    const ctxRef = ctx;
    return {
      agents: ctxRef.agents,
      nodes: ctxRef.nodes,
      groupProgress: ctxRef.groupProgress,
      routes: ctxRef.routes,
      highlightedEdges: ctxRef.highlightedEdges,
      addCost: (cost: number) => { ctxRef.totalCost += cost; state.totalCost += cost; },
      addTokens: (tokens: number) => { ctxRef.totalTokens += tokens; state.totalTokens += tokens; },
      addUnpriced: () => { ctxRef.unpricedCount++; state.unpricedCount++; },
      addBilling: (mode: BillingMode | null) => {
        ctxRef.billingCounts = withBilling(ctxRef.billingCounts, mode);
        state.billingCounts = withBilling(state.billingCounts, mode);
      },
      incrCompleted: () => { ctxRef.agentsCompleted++; state.agentsCompleted++; },
    };
  }
  return {
    agents: state.agents,
    nodes: state.nodes,
    groupProgress: state.groupProgress,
    routes: state.routes,
    highlightedEdges: state.highlightedEdges,
    addCost: (cost: number) => { state.totalCost += cost; },
    addTokens: (tokens: number) => { state.totalTokens += tokens; },
    addUnpriced: () => { state.unpricedCount++; },
    addBilling: (mode: BillingMode | null) => { state.billingCounts = withBilling(state.billingCounts, mode); },
    incrCompleted: () => { state.agentsCompleted++; },
  };
}

/**
 * Insert `ctx` into `children`, reusing an existing static-preview
 * placeholder (see `buildStaticChildContext`) in place of pushing a
 * duplicate when one exists for the same `slotKey`. A placeholder is only
 * ever `status: 'pending'`; a genuine repeat invocation of the same
 * sequential sub-workflow step (loop-back route) has already transitioned
 * its earlier context to `'completed'`/`'failed'` and so won't match here,
 * preserving the existing multi-iteration-history behavior. Returns the
 * index of the (possibly reused) entry within `children`.
 */
function placeChildContext(children: SubworkflowContext[], ctx: SubworkflowContext): number {
  const placeholderIdx = children.findIndex((c) => c.slotKey === ctx.slotKey && c.status === 'pending');
  if (placeholderIdx >= 0) {
    // Keep the placeholder's statically-known agents/routes/nodes/children
    // (including nested static previews) — the real `workflow_started` for
    // this child fires momentarily and overwrites them anyway, but this
    // keeps the graph stable in the interim if events race. Only take the
    // lifecycle-identifying fields from the freshly-built `ctx`.
    const placeholder = children[placeholderIdx]!;
    children[placeholderIdx] = {
      ...placeholder,
      parentAgent: ctx.parentAgent,
      iteration: ctx.iteration,
      workflowFile: ctx.workflowFile || placeholder.workflowFile,
    };
    return placeholderIdx;
  }
  children.push(ctx);
  return children.length - 1;
}

/**
 * (Re)build the root graph's per-node state from its static topology: `$start`
 * running, every declared step pending, group progress zeroed, static
 * sub-workflow previews seeded. Shared by the root `workflow_started` and by
 * `run_continued`, which re-enters the same topology for a new generation.
 */
function seedRootTopology(
  state: MutableState,
  providerTier: (agent: WorkflowAgent) => 'stable' | 'experimental' | null | undefined,
): void {
  ensureNode(state.nodes, '$start', 'start');
  state.nodes['$start']!.status = 'running';
  replaceNode(state.nodes, '$start');

  const groupAgents = new Set<string>();
  const agentNames = new Set<string>();
  const agentTypes = new Map<string, NodeType>(state.agents.map((a) => [a.name, (a.type || 'agent') as NodeType]));

  for (const pg of state.parallelGroups) {
    for (const a of pg.agents) groupAgents.add(a);
    agentNames.add(pg.name);
    ensureNode(state.nodes, pg.name, 'parallel_group');
    state.groupProgress[pg.name] = { total: pg.agents.length, completed: 0, failed: 0 };
    for (const agentName of pg.agents) ensureNode(state.nodes, agentName, agentTypes.get(agentName) || 'agent');
  }
  for (const fg of state.forEachGroups) {
    agentNames.add(fg.name);
    ensureNode(state.nodes, fg.name, 'for_each_group');
    state.groupProgress[fg.name] = { total: 0, completed: 0, failed: 0 };
  }
  for (const a of state.agents) {
    if (!agentNames.has(a.name) && !groupAgents.has(a.name)) {
      const nodeType = (a.type || 'agent') as NodeType;
      ensureNode(state.nodes, a.name, nodeType);
      if (a.model) state.nodes[a.name]!.model = a.model;
      if (a.reasoning_effort) state.nodes[a.name]!.reasoning_effort = a.reasoning_effort;
      // Decorate the node with provider tier so the graph can render
      // the experimental badge without crawling the providers block.
      if (a.provider_name) {
        state.nodes[a.name]!.provider_name = a.provider_name;
        const tier = providerTier(a);
        if (tier) {
          state.nodes[a.name]!.provider_tier = tier;
        }
      }
      agentNames.add(a.name);
    }
  }
  state.agentsTotal = agentNames.size;

  // Eagerly seed static sub-workflow previews (see
  // `buildStaticChildContext`) so `type: workflow` steps are
  // expandable in the dashboard before the engine ever reaches them.
  resolveMutableContext(state, []);
  seedStaticSubworkflowChildren(state.agents, state.subworkflowContexts);
}

function nonNegativeNumber(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null;
}

/**
 * Billing breakdown from a marker's lifetime aggregate. Executions that consumed
 * tokens but are not in the stated breakdown count as `unstated`, matching how
 * `agent_completed` counts an execution with no `billing_mode`.
 */
function lifetimeBillingCounts(usage: LifetimeUsage): BillingCounts {
  const counts = billingFromWire(usage.billing) ?? emptyBillingCounts();
  const counted = counts.subscription + counts.metered_api + counts.unknown + counts.unstated;
  const executions = nonNegativeNumber(usage.execution_count) ?? counted;
  if (executions > counted) counts.unstated += executions - counted;
  return counts;
}

const eventHandlers: Record<string, (state: MutableState, data: Record<string, unknown>, timestamp?: number) => void> = {
  workflow_started: (state, _data, timestamp) => {
    const data = _data as unknown as WorkflowStartedData;

    if (state.wfDepth === 0) {
      // Root workflow — initialize as before
      state.workflowStatus = 'running';
      state.workflowStartTime = timestamp ?? Date.now() / 1000;
      state.workflowName = data.name || '';
      state.workflowYaml = (_data as Record<string, unknown>).yaml_source as string ?? null;
      state.conductorVersion = (_data as Record<string, unknown>).version as string ?? null;
      state.entryPoint = data.entry_point || null;
      // Runtime diagnostics for the "stuck reconnecting" warning (#330) —
      // captured here (root workflow only) so the banner can point at the
      // right log file(s) if the WebSocket later drops and never recovers.
      // `log_file` is always a string on the wire (defaults to `""` when
      // unset), never `null`, so `||` (not `??`) normalizes the empty
      // string to `null` here too.
      state.systemLogFile = data.system?.log_file || null;
      state.bgStderrLog = data.system?.bg_stderr_log ?? null;
      state.bgStdoutLog = data.system?.bg_stdout_log ?? null;
      state.agents = data.agents || [];
      state.routes = data.routes || [];
      state.parallelGroups = data.parallel_groups || [];
      state.forEachGroups = data.for_each_groups || [];
      // Reset accumulated guidance for a fresh root run (issue #400). A
      // resumed run's restored context re-populates this via replayed
      // guidance_applied events, not this reset.
      state.userGuidance = [];

      // Continue-as-new (issue #669): a resumed run restores its generation.
      const generation = (_data as Record<string, unknown>).generation;
      state.generation = typeof generation === 'number' && generation >= 1 ? generation : 1;
      state.continuationEnabled =
        typeof generation === 'number' || state.routes.some((r) => r.to === '$continue');
      state.generationStartTime = state.workflowStartTime;
      state.lastContinuation = null;

      seedRootTopology(state, (a) => (a.provider_name ? data.providers?.[a.provider_name]?.tier : undefined));
    } else {
      // Child workflow — populate the owning child context. Locate it via
      // the engine-supplied subworkflow_path (slot-key path) when present,
      // because under concurrent for_each iterations the global
      // activeContextPath may have been advanced past us by a sibling
      // start, which would otherwise scramble whose routes/agents land
      // in which ctx.
      const subPath = (_data as Record<string, unknown>).subworkflow_path;
      const ctx = Array.isArray(subPath) && subPath.length > 0
        ? resolveMutableSlotPath(state, subPath as string[])?.ctx ?? null
        : resolveMutableContext(state, state.activeContextPath);
      if (ctx) {
        ctx.workflowName = data.name || '';
        ctx.status = 'running';
        ctx.entryPoint = data.entry_point || null;
        ctx.agents = data.agents || [];
        ctx.routes = data.routes || [];
        ctx.parallelGroups = data.parallel_groups || [];
        ctx.forEachGroups = data.for_each_groups || [];

        ensureNode(ctx.nodes, '$start', 'start');
        ctx.nodes['$start']!.status = 'running';

        const groupAgents = new Set<string>();
        const agentNames = new Set<string>();
        const agentTypes = new Map<string, NodeType>(ctx.agents.map((a) => [a.name, (a.type || 'agent') as NodeType]));

        for (const pg of ctx.parallelGroups) {
          for (const a of pg.agents) groupAgents.add(a);
          agentNames.add(pg.name);
          ensureNode(ctx.nodes, pg.name, 'parallel_group');
          ctx.groupProgress[pg.name] = { total: pg.agents.length, completed: 0, failed: 0 };
          for (const agentName of pg.agents) ensureNode(ctx.nodes, agentName, agentTypes.get(agentName) || 'agent');
        }
        for (const fg of ctx.forEachGroups) {
          agentNames.add(fg.name);
          ensureNode(ctx.nodes, fg.name, 'for_each_group');
          ctx.groupProgress[fg.name] = { total: 0, completed: 0, failed: 0 };
        }
        for (const a of ctx.agents) {
          if (!agentNames.has(a.name) && !groupAgents.has(a.name)) {
            const nodeType = (a.type || 'agent') as NodeType;
            ensureNode(ctx.nodes, a.name, nodeType);
            if (a.model) ctx.nodes[a.name]!.model = a.model;
            if (a.reasoning_effort) ctx.nodes[a.name]!.reasoning_effort = a.reasoning_effort;
            if (a.provider_name) {
              ctx.nodes[a.name]!.provider_name = a.provider_name;
              const providerMeta = data.providers?.[a.provider_name];
              if (providerMeta?.tier) {
                ctx.nodes[a.name]!.provider_tier = providerMeta.tier;
              }
            }
            agentNames.add(a.name);
          }
        }
        ctx.agentsTotal = agentNames.size;

        // The incoming runtime topology is authoritative over a reused
        // static-preview placeholder (see buildStaticChildContext /
        // placeChildContext): ensureNode never updates an existing node's
        // type, so a placeholder member seeded before the declared type was
        // honoured would keep rendering as a generic agent. Sync every
        // declared agent's node type explicitly — walking ctx.agents leaves
        // the group nodes (parallel_group / for_each_group) untouched.
        for (const a of ctx.agents) {
          const nd = ctx.nodes[a.name];
          if (nd) nd.type = (a.type || 'agent') as NodeType;
        }

        // Eagerly seed static sub-workflow previews for this child's own
        // `type: workflow` steps (see `buildStaticChildContext`).
        seedStaticSubworkflowChildren(ctx.agents, ctx.children);
      }
    }
    state.wfDepth++;
  },

  // Continue-as-new (issue #669): the same run re-enters its entry point with
  // fresh generation-local state. Topology, run identity, connection state and
  // replay controls are kept; everything the previous generation produced
  // (node results, iteration snapshots, nested contexts, logs, dialogs, pauses,
  // guidance) is cleared. The marker's lifetime totals REPLACE the running
  // totals; later completion events keep adding on top of them.
  run_continued: (state, _data, timestamp) => {
    const data = _data as unknown as RunContinuedData;
    const generation = typeof data.generation === 'number' ? data.generation : state.generation + 1;
    // A late, obsolete or repeated marker must not wipe live generation state.
    if (generation < state.generation) return;
    if (generation === state.generation && state.lastContinuation?.generation === generation) return;

    const previousNodes = state.nodes;
    state.generation = generation;
    state.continuationEnabled = true;
    state.generationStartTime = timestamp ?? Date.now() / 1000;
    state.lastContinuation = data;

    state.nodes = {};
    state.groupProgress = {};
    state.highlightedEdges = [];
    state.subworkflowContexts = [];
    state.activeContextPath = [];
    state.viewContextPath = [];
    state.eventLog = [];
    state.activityLog = [];
    state.workflowStatus = 'running';
    state.workflowOutput = null;
    state.workflowFailure = null;
    state.workflowFailedAgent = null;
    state.workflowTermination = null;
    state.isPaused = false;
    state.iterationLimitGate = null;
    state.gateSubmissionError = null;
    state.activeDialog = null;
    state.dialogEngaged = false;
    state.userGuidance = [];
    state.agentsCompleted = 0;
    // The marker is a root event and no root `workflow_started` follows it,
    // so exactly the root level stays open.
    state.wfDepth = 1;

    const usage = data.lifetime_usage;
    if (usage && typeof usage === 'object') {
      state.totalTokens = nonNegativeNumber(usage.total_tokens) ?? 0;
      state.totalCost = nonNegativeNumber(usage.cost_usd) ?? 0;
      state.unpricedCount = nonNegativeNumber(usage.unpriced_count) ?? 0;
      state.billingCounts = lifetimeBillingCounts(usage);
    }

    seedRootTopology(state, (a) => previousNodes[a.name]?.provider_tier);

    if (state.selectedNode) {
      const { contextPath, name } = parseNodeKey(state.selectedNode);
      if (contextPath.length > 0 || !state.nodes[name]) state.selectedNode = null;
    }
  },

  accounting_restored: (state, _data) => {
    const data = _data as unknown as AccountingRestoredData;
    if (data.generation != null && data.generation !== state.generation) return;
    const usage = data.lifetime_usage;
    state.totalTokens = nonNegativeNumber(usage.total_tokens) ?? 0;
    state.totalCost = nonNegativeNumber(usage.cost_usd) ?? 0;
    state.unpricedCount = nonNegativeNumber(usage.unpriced_count) ?? 0;
    state.billingCounts = lifetimeBillingCounts(usage);
  },

  agent_started: (state, _data, timestamp) => {
    const data = _data as unknown as AgentStartedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    const declared = t.agents.find((a) => a.name === data.agent_name);
    if (declared) nd.type = (declared.type || 'agent') as NodeType;
    else if (data.agent_type && [
      'agent', 'decision', 'script', 'set', 'mcp', 'human_gate', 'questions',
      'parallel_group', 'for_each_group', 'workflow', 'wait', 'terminate',
    ].includes(data.agent_type)) {
      nd.type = data.agent_type as NodeType;
    }
    nd.paused = false;

    // Snapshot previous iteration before clearing
    if (nd.iteration != null && (nd.output != null || nd.error_type != null)) {
      if (!nd.iterationHistory) nd.iterationHistory = [];
      nd.iterationHistory.push({
        iteration: nd.iteration,
        prompt: nd.prompt,
        output: nd.output,
        elapsed: nd.elapsed,
        model: nd.model,
        reasoning_effort: nd.reasoning_effort,
        tokens: nd.tokens,
        input_tokens: nd.input_tokens,
        output_tokens: nd.output_tokens,
        cost_usd: nd.cost_usd,
        billing_mode: nd.billing_mode,
        activity: nd.activity,
        error_type: nd.error_type,
        error_message: nd.error_message,
      });
    }

    nd.status = 'running';
    nd.iteration = data.iteration;
    nd.startedAt = timestamp ?? Date.now() / 1000;
    nd.activity = [];
    if (data.context_window_max != null) {
      nd.context_window_max = data.context_window_max;
    }
    nd.prompt = undefined;
    nd.output = undefined;
    nd.error_type = undefined;
    nd.error_message = undefined;
    nd.context_pct = undefined;
    replaceNode(t.nodes, data.agent_name);
  },

  agent_completed: (state, _data) => {
    const data = _data as unknown as AgentCompletedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'completed';
    t.incrCompleted();
    nd.elapsed = data.elapsed;
    nd.model = data.model;
    nd.tokens = data.tokens;
    nd.input_tokens = data.input_tokens;
    nd.output_tokens = data.output_tokens;
    nd.cost_usd = data.cost_usd;
    nd.billing_mode = coerceBillingMode(data.billing_mode);
    nd.output = data.output;
    nd.output_keys = data.output_keys;
    if (nd.type === 'human_gate' || nd.type === 'questions') {
      nd.completion_resolved_by = data.resolved_by ?? null;
    }
    nd.context_window_used = data.context_window_used;
    nd.context_window_max = data.context_window_max;
    if (data.context_window_used != null && data.context_window_max != null && data.context_window_max > 0) {
      nd.context_pct = Math.round((data.context_window_used / data.context_window_max) * 100);
    } else {
      nd.context_pct = undefined;
    }
    if (data.cost_usd) t.addCost(data.cost_usd);
    if (data.tokens) t.addTokens(data.tokens);
    if (data.tokens && data.cost_usd == null) t.addUnpriced();
    // Same predicate as the tokens above, so the label describes exactly the total shown.
    if (data.tokens) t.addBilling(coerceBillingMode(data.billing_mode));
    // Capture terminate-step metadata when present (issue #219). The engine
    // emits these on agent_completed for `status: success` terminate steps so
    // the TerminateNode can render the rendered reason in its body.
    const extra = _data as Record<string, unknown>;
    if (extra.terminated_by) {
      nd.termination_status = (extra.status as 'success' | 'failed' | undefined) ?? 'success';
      nd.termination_reason = extra.termination_reason as string | undefined;
      nd.terminated_by = extra.terminated_by as string;
    }
    replaceNode(t.nodes, data.agent_name);
  },

  agent_failed: (state, _data) => {
    const data = _data as unknown as AgentFailedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'failed';
    nd.elapsed = data.elapsed;
    nd.error_type = data.error_type;
    nd.error_message = data.message;
    for (const route of t.routes) {
      if (route.to === data.agent_name) {
        t.highlightedEdges.push({ from: route.from, to: route.to, state: 'failed' });
      }
    }
    // Capture terminate-step metadata when present (issue #219). For
    // `type: terminate status: failed`, the engine emits agent_failed with
    // the rendered termination fields so the TerminateNode can render the
    // reason directly without falling back to `error_message`.
    const extra = _data as Record<string, unknown>;
    if (extra.terminated_by) {
      nd.termination_status = (extra.status as 'success' | 'failed' | undefined) ?? 'failed';
      nd.termination_reason = extra.termination_reason as string | undefined;
      nd.terminated_by = extra.terminated_by as string;
    }
    replaceNode(t.nodes, data.agent_name);
  },

  agent_prompt_rendered: (state, _data) => {
    const data = _data as unknown as AgentPromptRenderedData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    // A continuation retry sends only the new follow-up turn — the original
    // task prompt lives in the provider-held conversation — so the panel
    // keeps the existing prompt and appends the turn instead of replacing it.
    nd.prompt = data.continuation
      ? `${nd.prompt ?? ''}\n\n${data.rendered_prompt}`
      : data.rendered_prompt;
    nd.context_keys = data.context_keys;
    if (itemKey) {
      addForEachItemActivity(t.nodes, data.agent_name, itemKey, {
        type: 'prompt', icon: '📝', label: 'prompt', text: 'Prompt rendered',
        detail: data.rendered_prompt?.slice(0, 500) || null,
      });
      const itemNd = t.nodes[data.agent_name];
      if (itemNd?.for_each_items) {
        const item = itemNd.for_each_items.find((i) => i.key === itemKey);
        if (item) {
          item.prompt = data.continuation
            ? `${item.prompt ?? ''}\n\n${data.rendered_prompt}`
            : data.rendered_prompt;
        }
      }
    }
    replaceNode(t.nodes, data.agent_name);
  },

  agent_reasoning: (state, _data) => {
    const data = _data as unknown as AgentReasoningData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = { type: 'reasoning', icon: '💭', label: 'thinking', text: data.content };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_tool_start: (state, _data) => {
    const data = _data as unknown as AgentToolStartData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = { type: 'tool-start', icon: '🔧', label: 'tool', text: data.tool_name, detail: data.arguments || null };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_tool_complete: (state, _data) => {
    const data = _data as unknown as AgentToolCompleteData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = { type: 'tool-complete', icon: '✓', label: 'result', text: data.tool_name || 'done', detail: data.result || null };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_compaction_config: (state, _data) => {
    const data = _data as unknown as import('@/types/events').AgentCompactionConfigData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = data.enabled === false
      ? { type: 'compaction-config', icon: '⚙', label: 'compaction', text: `disabled${data.disabled_reason ? `: ${data.disabled_reason}` : ''}` }
      : { type: 'compaction-config', icon: '⚙', label: 'compaction', text: `armed (window ${data.context_window} from ${data.context_window_source}, output limit ${data.output_limit} from ${data.output_limit_source}, trigger ${data.trigger_tokens ?? '?'}, target ${data.target_tokens ?? '?'})` };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_compaction_start: (state, _data) => {
    const data = _data as unknown as import('@/types/events').AgentCompactionStartData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = { type: 'compaction-start', icon: '🧹', label: 'compacting', text: `compacting context (${data.tokens_before ?? '?'} tokens, window ${data.context_window} from ${data.context_window_source})` };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_compaction_complete: (state, _data) => {
    const data = _data as unknown as import('@/types/events').AgentCompactionCompleteData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    let entry: ActivityEntry;
    if (data.errored) {
      entry = { type: 'compaction-error', icon: '⚠️', label: 'compaction failed', text: `${data.error_type || 'Error'}: ${data.message || 'unknown'}` };
    } else if (data.still_over_trigger || (data.degraded_tiers && data.degraded_tiers.length > 0)) {
      const reasons = [
        ...(data.degraded_tiers && data.degraded_tiers.length > 0 ? [`degraded tiers: ${data.degraded_tiers.join(', ')}`] : []),
        ...(data.still_over_trigger ? ['still over trigger'] : []),
      ];
      entry = { type: 'compaction-error', icon: '⚠️', label: 'compacted with warnings', text: `${data.tokens_before ?? '?'} → ${data.tokens_after ?? '?'} tokens (${reasons.join('; ')})` };
    } else {
      entry = { type: 'compaction-complete', icon: '🧹', label: 'compacted', text: `${data.tokens_before ?? '?'} → ${data.tokens_after ?? '?'} tokens (${data.messages_before ?? '?'} → ${data.messages_after ?? '?'} messages, ${data.elapsed != null ? formatSec(data.elapsed) : '?'}${data.tokens_saved != null ? `, saved ${data.tokens_saved} tokens` : ''})` };
    }
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_tool_output_truncated: (state, _data) => {
    const data = _data as unknown as AgentToolOutputTruncatedData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = { type: 'tool-complete', icon: '✂', label: 'truncated', text: data.tool_name || 'tool', detail: `${data.original_chars}→${data.kept_chars} chars${data.spill_path ? ' · full: ' + data.spill_path : ''}` };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_parse_recovery: (state, _data) => {
    const data = _data as unknown as AgentParseRecoveryData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const kind = data.reason === 'schema' ? 'output schema mismatch' : 'invalid JSON';
    const entry: ActivityEntry = { type: 'parse-recovery', icon: '↻', label: 'retry', text: `${kind} (${data.attempt ?? '?'}/${data.max_attempts ?? '?'})`, detail: data.error || null };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_turn_start: (state, _data) => {
    const data = _data as unknown as AgentTurnStartData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = { type: 'turn', icon: '⏳', label: 'turn', text: `Turn ${data.turn ?? '?'}` };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey) addForEachItemActivity(t.nodes, data.agent_name, itemKey, entry);
    replaceNode(t.nodes, data.agent_name);
  },

  agent_message: (state, _data) => {
    const data = _data as unknown as AgentMessageData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.latest_message = data.content;
    replaceNode(t.nodes, data.agent_name);
  },

  script_started: (state, _data, timestamp) => {
    const data = _data as { agent_name: string };
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'running';
    nd.startedAt = timestamp ?? Date.now() / 1000;
    replaceNode(t.nodes, data.agent_name);
  },

  script_completed: (state, _data) => {
    const data = _data as unknown as ScriptCompletedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'completed';
    t.incrCompleted();
    nd.elapsed = data.elapsed;
    nd.stdout = data.stdout;
    nd.stderr = data.stderr;
    nd.exit_code = data.exit_code;
    replaceNode(t.nodes, data.agent_name);
  },

  script_failed: (state, _data) => {
    const data = _data as unknown as ScriptFailedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'failed';
    nd.elapsed = data.elapsed;
    nd.error_type = data.error_type;
    nd.error_message = data.message;
    replaceNode(t.nodes, data.agent_name);
  },

  wait_started: (state, _data, timestamp) => {
    const data = _data as unknown as WaitStartedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'running';
    nd.startedAt = timestamp ?? Date.now() / 1000;
    nd.duration_seconds = data.duration_seconds ?? null;
    nd.reason = data.reason ?? null;
    nd.iteration = data.iteration;
    replaceNode(t.nodes, data.agent_name);
  },

  wait_completed: (state, _data) => {
    const data = _data as unknown as WaitCompletedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'completed';
    t.incrCompleted();
    nd.elapsed = data.elapsed;
    nd.waited_seconds = data.waited_seconds;
    nd.requested_seconds = data.requested_seconds;
    nd.reason = data.reason ?? null;
    nd.interrupted = data.interrupted;
    replaceNode(t.nodes, data.agent_name);
  },

  wait_failed: (state, _data) => {
    const data = _data as unknown as WaitFailedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'failed';
    nd.elapsed = data.elapsed;
    nd.error_type = data.error_type;
    nd.error_message = data.message;
    replaceNode(t.nodes, data.agent_name);
  },

  set_started: (state, _data, timestamp) => {
    const data = _data as { agent_name: string };
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'running';
    nd.startedAt = timestamp ?? Date.now() / 1000;
    replaceNode(t.nodes, data.agent_name);
  },

  set_completed: (state, _data) => {
    const data = _data as unknown as SetCompletedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'completed';
    t.incrCompleted();
    nd.elapsed = data.elapsed;
    nd.set_output_type = data.output_type;
    nd.set_output_keys = data.output_keys;
    nd.set_value_repr = data.value_repr;
    replaceNode(t.nodes, data.agent_name);
  },

  set_failed: (state, _data) => {
    const data = _data as unknown as SetFailedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'failed';
    nd.elapsed = data.elapsed;
    nd.error_type = data.error_type;
    nd.error_message = data.message;
    replaceNode(t.nodes, data.agent_name);
  },

  mcp_started: (state, _data, timestamp) => {
    const data = _data as unknown as McpStartedData;
    const t = activeTarget(state, _data);

    if (data.group_name != null && data.item_key != null) {
      const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
      if (nd.for_each_items) {
        nd.for_each_items = nd.for_each_items.map((i) =>
          i.key === data.item_key ? { ...i, status: 'running' } : i
        );
      }
      replaceNode(t.nodes, data.group_name);
    } else {
      const nd = ensureNode(t.nodes, data.agent_name, 'mcp');
      nd.status = 'running';
      nd.startedAt = timestamp ?? Date.now() / 1000;
      replaceNode(t.nodes, data.agent_name);
    }
  },

  mcp_completed: (state, _data) => {
    const data = _data as unknown as McpCompletedData;
    const t = activeTarget(state, _data);

    if (data.group_name != null && data.item_key != null) {
      const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
      if (nd.for_each_items) {
        nd.for_each_items = nd.for_each_items.map((i) =>
          i.key === data.item_key
            ? {
                ...i,
                status: 'completed',
                elapsed: data.elapsed,
                mcp_server: data.server,
                mcp_tool: data.tool,
                mcp_is_error: data.is_error,
                mcp_result_bytes: data.result_bytes,
                mcp_truncated: data.truncated,
                mcp_spill_path: data.spill_path,
              }
            : i
        );
      }
      replaceNode(t.nodes, data.group_name);
    } else {
      const nd = ensureNode(t.nodes, data.agent_name, 'mcp');
      nd.status = 'completed';
      if (data.group_name == null) {
        t.incrCompleted();
      }
      nd.elapsed = data.elapsed;
      nd.mcp_server = data.server;
      nd.mcp_tool = data.tool;
      nd.mcp_is_error = data.is_error;
      nd.mcp_result_bytes = data.result_bytes;
      nd.mcp_truncated = data.truncated;
      nd.mcp_spill_path = data.spill_path;
      replaceNode(t.nodes, data.agent_name);
    }
  },

  mcp_failed: (state, _data) => {
    const data = _data as unknown as McpFailedData;
    const t = activeTarget(state, _data);

    if (data.group_name != null && data.item_key != null) {
      const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
      if (nd.for_each_items) {
        nd.for_each_items = nd.for_each_items.map((i) =>
          i.key === data.item_key
            ? {
                ...i,
                status: 'failed',
                elapsed: data.elapsed,
                mcp_server: data.server,
                mcp_tool: data.tool,
                error_type: data.error_type,
                error_message: data.message,
              }
            : i
        );
      }
      replaceNode(t.nodes, data.group_name);
    } else {
      const nd = ensureNode(t.nodes, data.agent_name, 'mcp');
      nd.status = 'failed';
      nd.elapsed = data.elapsed;
      nd.mcp_server = data.server;
      nd.mcp_tool = data.tool;
      nd.error_type = data.error_type;
      nd.error_message = data.message;
      replaceNode(t.nodes, data.agent_name);
    }
  },

  gate_presented: (state, _data) => {
    const data = _data as unknown as GatePresentedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    if (data.step_type === 'questions' || data.step_type === 'human_gate') {
      nd.type = data.step_type;
    } else {
      const declared = t.agents.find((a) => a.name === data.agent_name);
      if (declared) nd.type = (declared.type || 'agent') as NodeType;
      else if (nd.type !== 'questions') nd.type = 'human_gate';
    }
    nd.status = 'waiting';
    nd.paused = false;
    nd.options = data.options;
    nd.option_details = data.option_details;
    nd.prompt = typeof data.prompt === 'string' ? data.prompt : undefined;
    nd.gate_prompt_id = data.prompt_id ?? null;
    resetGateTimeout(nd, data);
    nd.gate_activation_id = data.activation_id ?? null;
    if (state.gateSubmissionError?.agent_name === data.agent_name) {
      state.gateSubmissionError = null;
    }
    replaceNode(t.nodes, data.agent_name);
  },

  gate_resolved: (state, _data) => {
    const data = _data as unknown as GateResolvedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    // A resolution for a prompt that is no longer the open one (e.g. a late
    // event after re-entry) must not close the newer prompt.
    if (data.prompt_id && nd.gate_prompt_id && data.prompt_id !== nd.gate_prompt_id) {
      return;
    }
    if (data.step_type === 'questions' || (!data.step_type && nd.type === 'questions')) {
      // One question of a questions step closed; the step itself completes
      // only on `questions_completed`, which carries the authoritative counts.
      if (data.resolved_by === 'timeout') nd.resolved_by = 'timeout';
      replaceNode(t.nodes, data.agent_name);
      return;
    }
    nd.status = 'completed';
    t.incrCompleted();
    nd.selected_option = data.selected_option;
    nd.route = data.route;
    nd.additional_input = data.additional_input;
    nd.resolved_by = data.resolved_by ?? (nd.gate_timed_out ? 'timeout' : null);
    replaceNode(t.nodes, data.agent_name);
  },

  gate_timed_out: (state, _data) => {
    // Explanatory: the paired `gate_resolved` / `questions_completed` is the
    // completion; this only records that the deadline decided it.
    const data = _data as unknown as GateTimedOutData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    if (data.prompt_id && nd.gate_prompt_id && data.prompt_id !== nd.gate_prompt_id) {
      return;
    }
    nd.gate_timed_out = true;
    nd.resolved_by = 'timeout';
    replaceNode(t.nodes, data.agent_name);
  },

  gate_response_rejected: (state, _data) => {
    state.gateSubmissionError = _data as unknown as GateResponseRejectedData;
  },

  questions_presented: (state, _data) => {
    const data = _data as unknown as QuestionsPresentedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name, 'questions');
    nd.type = 'questions';
    nd.status = 'waiting';
    nd.paused = false;
    nd.prompt = typeof data.prompt === 'string'
      ? data.prompt
      : data.prompt == null ? nd.prompt : undefined;
    nd.questions_total = data.total;
    nd.questions_answered_count = 0;
    nd.questions_skipped_count = 0;
    nd.questions_outcomes = {};
    nd.questions_outcome = undefined;
    resetGateTimeout(nd, data);
    nd.gate_activation_id = data.activation_id ?? null;
    replaceNode(t.nodes, data.agent_name);
  },

  questions_answered: (state, _data) => {
    const data = _data as unknown as QuestionsAnsweredData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name, 'questions');
    nd.questions_total = data.total;
    // Track per-question outcomes rather than incrementing counters: going
    // back and re-answering emits a second event for the same question, so
    // a running count would exceed `total` and drive progress past 100%.
    const outcomes = { ...(nd.questions_outcomes || {}) };
    outcomes[data.question_id] = data.skipped ? 'skipped' : 'answered';
    nd.questions_outcomes = outcomes;
    const values = Object.values(outcomes);
    nd.questions_answered_count = values.filter((v) => v === 'answered').length;
    nd.questions_skipped_count = values.filter((v) => v === 'skipped').length;
    nd.questions_reject_reason = null;
    replaceNode(t.nodes, data.agent_name);
  },

  questions_answer_rejected: (state, _data) => {
    const data = _data as unknown as QuestionsAnswerRejectedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name, 'questions');
    nd.questions_reject_reason = data.reason;
    replaceNode(t.nodes, data.agent_name);
  },

  questions_completed: (state, _data) => {
    const data = _data as unknown as QuestionsCompletedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name, 'questions');
    nd.status = 'completed';
    t.incrCompleted();
    nd.questions_outcome = data.outcome;
    nd.questions_answered_count = data.answered_count;
    nd.questions_skipped_count = data.skipped_count;
    nd.questions_reject_reason = null;
    if (data.resolved_by) nd.resolved_by = data.resolved_by;
    replaceNode(t.nodes, data.agent_name);
  },

  route_taken: (state, _data) => {
    const data = _data as unknown as RouteTakenData;
    const t = activeTarget(state, _data);
    t.highlightedEdges.push({ from: data.from_agent, to: data.to_agent, state: 'taken' });
  },

  parallel_started: (state, _data) => {
    const data = _data as unknown as ParallelStartedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.group_name, 'parallel_group');
    nd.status = 'running';
    if (t.groupProgress[data.group_name]) {
      t.groupProgress[data.group_name]!.total = data.agents.length;
      t.groupProgress[data.group_name]!.completed = 0;
      t.groupProgress[data.group_name]!.failed = 0;
    }
    replaceNode(t.nodes, data.group_name);
  },

  parallel_agent_completed: (state, _data) => {
    const data = _data as unknown as ParallelAgentCompletedData;
    const t = activeTarget(state, _data);
    if (t.groupProgress[data.group_name]) {
      t.groupProgress[data.group_name]!.completed++;
    }
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'completed';
    nd.elapsed = data.elapsed;
    nd.model = data.model;
    nd.tokens = data.tokens;
    nd.cost_usd = data.cost_usd;
    nd.billing_mode = coerceBillingMode(data.billing_mode);
    nd.context_window_used = data.context_window_used;
    nd.context_window_max = data.context_window_max;
    if (data.context_window_used != null && data.context_window_max != null && data.context_window_max > 0) {
      nd.context_pct = Math.round((data.context_window_used / data.context_window_max) * 100);
    } else {
      nd.context_pct = undefined;
    }
    if (data.cost_usd) t.addCost(data.cost_usd);
    if (data.tokens) t.addTokens(data.tokens);
    if (data.tokens && data.cost_usd == null) t.addUnpriced();
    if (data.tokens) t.addBilling(coerceBillingMode(data.billing_mode));
    replaceNode(t.nodes, data.agent_name);
    replaceNode(t.nodes, data.group_name);
  },

  parallel_agent_failed: (state, _data) => {
    const data = _data as unknown as ParallelAgentFailedData;
    const t = activeTarget(state, _data);
    if (t.groupProgress[data.group_name]) {
      t.groupProgress[data.group_name]!.failed++;
    }
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'failed';
    nd.elapsed = data.elapsed;
    nd.error_type = data.error_type;
    nd.error_message = data.message;
    replaceNode(t.nodes, data.agent_name);
    replaceNode(t.nodes, data.group_name);
  },

  parallel_completed: (state, _data) => {
    const data = _data as unknown as ParallelCompletedData;
    const t = activeTarget(state, _data);
    t.incrCompleted();
    const nd = ensureNode(t.nodes, data.group_name, 'parallel_group');
    nd.status = data.failure_count === 0 ? 'completed' : 'failed';
    replaceNode(t.nodes, data.group_name);
  },

  for_each_started: (state, _data) => {
    const data = _data as unknown as ForEachStartedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
    nd.status = 'running';
    nd.for_each_items = [];
    if (t.groupProgress[data.group_name]) {
      t.groupProgress[data.group_name]!.total = data.item_count;
      t.groupProgress[data.group_name]!.completed = 0;
      t.groupProgress[data.group_name]!.failed = 0;
    }
    replaceNode(t.nodes, data.group_name);
  },

  for_each_item_started: (state, _data) => {
    const data = _data as unknown as ForEachItemStartedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
    if (!nd.for_each_items) nd.for_each_items = [];
    nd.for_each_items.push({
      key: data.item_key ?? String(data.index),
      index: data.index,
      status: 'running',
      activity: [],
    });
    replaceNode(t.nodes, data.group_name);
  },

  for_each_item_completed: (state, _data) => {
    const data = _data as unknown as ForEachItemCompletedData;
    const t = activeTarget(state, _data);
    if (t.groupProgress[data.group_name]) {
      t.groupProgress[data.group_name]!.completed++;
    }
    const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
    if (nd.for_each_items) {
      const itemKey = data.item_key ?? String(data.index);
      const item = nd.for_each_items.find((i) => i.key === itemKey);
      if (item) {
        item.status = 'completed';
        item.elapsed = data.elapsed;
        item.tokens = data.tokens;
        item.cost_usd = data.cost_usd;
        item.billing_mode = coerceBillingMode(data.billing_mode);
        item.billing_counts = billingFromWire(data.billing);
        item.output = data.output;
      }
    }
    replaceNode(t.nodes, data.group_name);
  },

  for_each_item_failed: (state, _data) => {
    const data = _data as unknown as ForEachItemFailedData;
    const t = activeTarget(state, _data);
    if (t.groupProgress[data.group_name]) {
      t.groupProgress[data.group_name]!.failed++;
    }
    const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
    if (nd.for_each_items) {
      const itemKey = data.item_key ?? String(data.index);
      const item = nd.for_each_items.find((i) => i.key === itemKey);
      if (item) {
        item.status = 'failed';
        item.elapsed = data.elapsed;
        item.error_type = data.error_type;
        item.error_message = data.message;
      }
    }
    replaceNode(t.nodes, data.group_name);
  },

  for_each_completed: (state, _data) => {
    const data = _data as unknown as ForEachCompletedData;
    const t = activeTarget(state, _data);
    t.incrCompleted();
    const nd = ensureNode(t.nodes, data.group_name, 'for_each_group');
    nd.status = (data.failure_count ?? 0) === 0 ? 'completed' : 'failed';
    nd.elapsed = data.elapsed;
    nd.success_count = data.success_count;
    nd.failure_count = data.failure_count;
    replaceNode(t.nodes, data.group_name);
  },

  workflow_completed: (state, _data) => {
    state.wfDepth = Math.max(0, state.wfDepth - 1);
    if (state.wfDepth === 0) {
      // Root workflow completed
      const data = _data as { output?: unknown; is_explicit?: boolean; termination_reason?: string; terminated_by?: string; status?: string };
      state.workflowStatus = 'completed';
      state.isPaused = false;
      // Clear any iteration-limit gate that wasn't paired with a resolved
      // event (defense-in-depth — see issue #134).
      state.iterationLimitGate = null;
      state.workflowOutput = data.output ?? null;
      // Explicit-termination metadata (issue #219). When the root workflow
      // ended via `type: terminate status: success`, the engine attaches
      // these fields; surface them via `workflowTermination` so the success
      // banner can show the reason and terminate step name.
      if (data.is_explicit) {
        state.workflowTermination = {
          is_explicit: true,
          status: (data.status as 'success' | 'failed' | undefined) ?? 'success',
          termination_reason: data.termination_reason,
          terminated_by: data.terminated_by,
        };
      } else {
        state.workflowTermination = null;
      }
      if (state.nodes['$end']) {
        state.nodes['$end']!.status = 'completed';
        replaceNode(state.nodes, '$end');
      }
      if (state.nodes['$start']) {
        state.nodes['$start']!.status = 'completed';
        replaceNode(state.nodes, '$start');
      }
      state.highlightedEdges = [];
    } else {
      // Child workflow completed — locate via subworkflow_path (engine-supplied
      // when running concurrently) so we don't depend on activeContextPath,
      // which under concurrency may have been advanced past us by another
      // sibling start.
      const data = _data as { output?: unknown; subworkflow_path?: string[] };
      const ctx = data.subworkflow_path
        ? resolveMutableSlotPath(state, data.subworkflow_path)?.ctx
        : resolveMutableContext(state, state.activeContextPath);
      if (ctx) {
        ctx.status = 'completed';
        ctx.workflowOutput = data.output ?? null;
        if (ctx.nodes['$end']) ctx.nodes['$end']!.status = 'completed';
        if (ctx.nodes['$start']) ctx.nodes['$start']!.status = 'completed';
        ctx.highlightedEdges = [];
      }
      // activeContextPath restoration is handled by the subsequent
      // subworkflow_completed event (which carries parent_path).
    }
  },

  workflow_failed: (state, _data) => {
    const data = _data as { agent_name?: string; error_type?: string; message?: string; elapsed_seconds?: number; timeout_seconds?: number; current_agent?: string; subworkflow_path?: string[]; is_explicit?: boolean; termination_reason?: string; terminated_by?: string; status?: string; checkpoint_path?: string; checkpoint_unavailable_reason?: string; stopped_by_user?: boolean };
    // Issue #245: a user-initiated Stop/Kill terminates the entire run,
    // including any active subworkflows. On the hard-cancel path the child
    // engines are cancelled silently (no per-level workflow_failed/subworkflow_failed),
    // so this single root-level event (no subworkflow_path) must collapse
    // wfDepth straight to 0 — otherwise the root-failed block never runs and the
    // "Workflow Stopped" banner never renders for runs that use subworkflows.
    const isRootUserStop = Boolean(data.stopped_by_user) && !data.subworkflow_path;
    state.wfDepth = isRootUserStop ? 0 : Math.max(0, state.wfDepth - 1);
    if (state.wfDepth === 0) {
      // Root workflow failed
      state.workflowStatus = 'failed';
      state.isPaused = false;
      // Clear any lingering iteration-limit gate so the StatusBar doesn't
      // keep an orphan banner around (defense-in-depth — see issue #134).
      state.iterationLimitGate = null;
      state.workflowFailedAgent = data.agent_name || null;
      if (data.agent_name && state.nodes[data.agent_name]) {
        state.nodes[data.agent_name]!.status = 'failed';
        replaceNode(state.nodes, data.agent_name);
        for (const route of state.routes) {
          if (route.to === data.agent_name) {
            state.highlightedEdges.push({ from: route.from, to: route.to, state: 'failed' });
          }
        }
      }
      state.workflowFailure = {
        error_type: data.error_type,
        message: data.message,
        elapsed_seconds: data.elapsed_seconds,
        timeout_seconds: data.timeout_seconds,
        current_agent: data.current_agent,
        // Issue #245: a user-initiated Stop/Kill carries the checkpoint outcome
        // inline (hard-Kill path) and a flag so the banner renders "Stopped"
        // rather than "Failed". The pause -> Kill path also sets stopped_by_user
        // but delivers checkpoint_path via a later checkpoint_saved event.
        checkpoint_path: data.checkpoint_path,
        checkpoint_unavailable_reason: data.checkpoint_unavailable_reason,
        stopped_by_user: data.stopped_by_user,
        // Issue #219: forward termination metadata so the error banner can
        // distinguish explicit terminate-step failures from generic crashes.
        termination_reason: data.termination_reason,
        terminated_by: data.terminated_by,
        is_explicit: data.is_explicit,
        status: data.status,
      };
      if (data.is_explicit) {
        state.workflowTermination = {
          is_explicit: true,
          status: (data.status as 'success' | 'failed' | undefined) ?? 'failed',
          termination_reason: data.termination_reason,
          terminated_by: data.terminated_by,
        };
      } else {
        state.workflowTermination = null;
      }
      if (state.nodes['$start']) {
        state.nodes['$start']!.status = 'completed';
        replaceNode(state.nodes, '$start');
      }
    } else {
      const ctx = data.subworkflow_path
        ? resolveMutableSlotPath(state, data.subworkflow_path)?.ctx
        : resolveMutableContext(state, state.activeContextPath);
      if (ctx) {
        ctx.status = 'failed';
        ctx.workflowFailure = { error_type: data.error_type, message: data.message };
      }
      // activeContextPath restoration is handled by subworkflow_failed.
    }
  },

  // --- Subworkflow lifecycle ---

  subworkflow_started: (state, _data) => {
    const data = _data as unknown as SubworkflowStartedData;
    // Slot key disambiguates concurrent for_each iterations of the same
    // group. Engines emit it explicitly; older engines fall back to
    // composing it here from agent_name + item_key.
    const slotKey =
      data.slot_key ??
      (data.item_key != null ? `${data.agent_name}[${data.item_key}]` : data.agent_name);

    const ctx = createSubworkflowContext(
      data.agent_name,
      data.iteration ?? 1,
      data.workflow,
      slotKey,
    );

    // Resolve parent strictly from engine-supplied parent_path when present,
    // else fall back to the legacy "current activeContextPath is parent"
    // heuristic (correct only for serial sub-workflows).
    let parentIndexPath: number[];
    if (data.parent_path !== undefined) {
      const resolved = resolveSlotPath(state.subworkflowContexts, data.parent_path);
      if (!resolved) return; // out-of-order arrival; tolerate
      parentIndexPath = resolved.indexPath;
    } else {
      parentIndexPath = state.activeContextPath;
    }

    // Capture sticky-follow intent BEFORE mutating activeContextPath.
    //
    // Disabled: previously, when the user's view was at the engine's live
    // edge (typical at first launch, when both paths are []), starting a
    // sub-workflow would auto-advance ``viewContextPath`` into the new
    // child. That made the dashboard land inside an iteration on first
    // open and follow whichever sub-workflow most recently started during
    // a for_each fan-out. Engine progress and user view are now decoupled:
    // ``activeContextPath`` still tracks the engine's cursor (used to
    // resolve ``parent_path`` for older engines that don't stamp it), but
    // the user's view stays where it is until they navigate explicitly.
    const wasAtLiveEdge = false;

    let newActivePath: number[];
    let parentCtx: SubworkflowContext | null = null;
    if (parentIndexPath.length === 0) {
      // Clone the top-level array before pushing so subworkflowContexts gets
      // a fresh reference (resolveMutableContext with an empty path still
      // clones the top array; it just has no context to descend into).
      resolveMutableContext(state, []);
      const idx = placeChildContext(state.subworkflowContexts, ctx);
      newActivePath = [idx];
    } else {
      parentCtx = resolveMutableContext(state, parentIndexPath);
      if (!parentCtx) return;
      const idx = placeChildContext(parentCtx.children, ctx);
      newActivePath = [...parentIndexPath, idx];
    }
    state.activeContextPath = newActivePath;
    if (wasAtLiveEdge) {
      // Advance the user's view along with the engine — they were following
      // the live edge, so a new gate inside this child should be reachable.
      state.viewContextPath = newActivePath;
    }

    // Mark the parent-side agent node as running so the graph reflects that
    // a sub-workflow is in flight.
    if (parentIndexPath.length === 0) {
      const nd = state.nodes[data.agent_name];
      if (nd) {
        nd.status = 'running';
        replaceNode(state.nodes, data.agent_name);
      }
    } else if (parentCtx) {
      const nd = parentCtx.nodes[data.agent_name];
      if (nd) {
        nd.status = 'running';
        replaceNode(parentCtx.nodes, data.agent_name);
      }
    }
  },

  subworkflow_completed: (state, _data) => {
    const data = _data as unknown as SubworkflowCompletedData;
    // Resolve the parent context (the one that owns the agent node) by
    // engine-supplied parent_path so concurrent completions land correctly.
    let parentIndexPath: number[];
    if (data.parent_path !== undefined) {
      const resolved = resolveSlotPath(state.subworkflowContexts, data.parent_path);
      // Mirror subworkflow_started: bail on resolution miss instead of
      // silently falling back to root. A null result here means the event
      // arrived before its sibling subworkflow_started or the path is
      // inconsistent. Falling back to [] would stamp 'completed' on a
      // same-named root agent and corrupt activeContextPath below.
      if (!resolved) return;
      parentIndexPath = resolved.indexPath;
    } else {
      parentIndexPath = state.activeContextPath;
    }

    const parentCtx = parentIndexPath.length === 0 ? null : resolveMutableContext(state, parentIndexPath);
    const targetNodes = parentIndexPath.length === 0 ? state.nodes : parentCtx?.nodes;
    if (targetNodes) {
      const nd = targetNodes[data.agent_name];
      if (nd) {
        // for_each-of-workflow emits one subworkflow_completed per iteration
        // but the parent agent node is the group, completed by for_each_completed.
        // Avoid double-incrementing or overwriting the group's status here.
        if (data.item_key == null) {
          nd.status = 'completed';
          nd.elapsed = data.elapsed;
          if (parentIndexPath.length === 0) {
            state.agentsCompleted++;
          } else if (parentCtx) {
            parentCtx.agentsCompleted++;
          }
        }
        replaceNode(targetNodes, data.agent_name);
      }
    }

    // Restore activeContextPath to the parent so the next root-level events
    // route correctly.
    state.activeContextPath = parentIndexPath;
  },

  subworkflow_failed: (state, _data) => {
    const data = _data as unknown as SubworkflowFailedData;
    let parentIndexPath: number[];
    if (data.parent_path !== undefined) {
      const resolved = resolveSlotPath(state.subworkflowContexts, data.parent_path);
      // See subworkflow_completed: bail on resolution miss to avoid
      // stamping 'failed' on an unrelated root node and clobbering
      // activeContextPath.
      if (!resolved) return;
      parentIndexPath = resolved.indexPath;
    } else {
      parentIndexPath = state.activeContextPath;
    }

    const targetNodes =
      parentIndexPath.length === 0
        ? state.nodes
        : resolveMutableContext(state, parentIndexPath)?.nodes;
    if (targetNodes) {
      const nd = targetNodes[data.agent_name];
      if (nd && data.item_key == null) {
        nd.status = 'failed';
        nd.elapsed = data.elapsed;
        nd.error_type = data.error_type;
        nd.error_message = data.message;
        replaceNode(targetNodes, data.agent_name);
      }
    }
    state.activeContextPath = parentIndexPath;
  },

  checkpoint_saved: (state, _data) => {
    const data = _data as { path?: string };
    if (data.path && state.workflowFailure) {
      state.workflowFailure = { ...state.workflowFailure, checkpoint_path: data.path };
    }
  },

  agent_paused: (state, _data) => {
    const data = _data as unknown as AgentPausedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'waiting';
    nd.paused = true;
    nd.activity.push({
      type: 'agent_paused',
      icon: '⏸',
      label: 'Paused',
      text: 'Agent paused — click Resume to re-execute',
    });
    replaceNode(t.nodes, data.agent_name);
    state.isPaused = true;
  },

  agent_resumed: (state, _data) => {
    const data = _data as unknown as AgentResumedData;
    const t = activeTarget(state, _data);
    const nd = ensureNode(t.nodes, data.agent_name);
    nd.status = 'running';
    nd.paused = false;
    nd.activity.push({
      type: 'agent_resumed',
      icon: '▶',
      label: 'Resumed',
      text: data.with_guidance
        ? 'Agent resumed with guidance — re-executing'
        : 'Agent resumed — re-executing',
    });
    replaceNode(t.nodes, data.agent_name);
    state.isPaused = false;
  },

  guidance_received: (state, _data) => {
    const data = _data as unknown as GuidanceReceivedData;
    state.userGuidance = mergeGuidance(state.userGuidance, {
      type: 'guidance_received',
      data,
    });
  },

  guidance_applied: (state, _data) => {
    const data = _data as unknown as GuidanceAppliedData;
    state.userGuidance = mergeGuidance(state.userGuidance, {
      type: 'guidance_applied',
      data,
    });
    if (data.agent_name) {
      const nd = ensureNode(state.nodes, data.agent_name);
      nd.activity.push({
        type: 'guidance_applied',
        icon: '💬',
        label: 'Guidance',
        text: `Guidance applied (${data.source}): ${data.text}`,
      });
      replaceNode(state.nodes, data.agent_name);
    }
  },

  iteration_limit_reached: (state, _data) => {
    const data = _data as unknown as IterationLimitReachedData;
    // Reuse the event payload directly so the slice always tracks the
    // canonical shape (no inline type drift — see types/events.ts).
    state.iterationLimitGate = data;
    const target = data.agent_name ?? data.group_name;
    if (target) {
      const nd = ensureNode(state.nodes, target);
      nd.activity.push({
        type: 'iteration_limit_reached',
        icon: '⚠',
        label: 'Iteration limit',
        text: `Reached ${data.current_iteration}/${data.max_iterations} iterations — ${
          data.skip_gates ? 'auto-stopping (--skip-gates)' : 'awaiting decision'
        }`,
      });
      replaceNode(state.nodes, target);
    } else if (typeof console !== 'undefined') {
      console.warn(
        '[workflow-store] iteration_limit_reached event missing both agent_name and group_name',
        data,
      );
    }
  },

  iteration_limit_resolved: (state, _data) => {
    const data = _data as unknown as IterationLimitResolvedData;
    state.iterationLimitGate = null;
    const target = data.agent_name ?? data.group_name;
    if (target) {
      const nd = ensureNode(state.nodes, target);
      nd.activity.push({
        type: 'iteration_limit_resolved',
        icon: data.continue_execution ? '▶' : '■',
        label: 'Iteration limit',
        text: data.aborted
          ? 'Gate aborted unexpectedly — stopping workflow'
          : data.continue_execution
            ? `Continuing with ${data.additional_iterations} more iteration(s)`
            : 'Stopping workflow',
      });
      replaceNode(state.nodes, target);
    } else if (typeof console !== 'undefined') {
      console.warn(
        '[workflow-store] iteration_limit_resolved event missing both agent_name and group_name',
        data,
      );
    }
  },

  dialog_started: (state, _data) => {
    const data = _data as unknown as DialogStartedData;
    const nd = ensureNode(state.nodes, data.agent_name);
    nd.dialog_id = data.dialog_id;
    nd.dialog_messages = [];
    nd.dialog_active = true;
    nd.dialog_awaiting_response = false;
    state.activeDialog = { agentName: data.agent_name, dialogId: data.dialog_id };
    state.dialogEngaged = false;
    replaceNode(state.nodes, data.agent_name);
  },

  dialog_message: (state, _data) => {
    const data = _data as unknown as DialogMessageData;
    const nd = ensureNode(state.nodes, data.agent_name);
    if (!nd.dialog_messages) nd.dialog_messages = [];
    nd.dialog_messages.push({ role: data.role, content: data.content });
    // A user message means we're now waiting on the agent; an agent message
    // means we're not. Centralizing the flag here (instead of optimistically
    // toggling it in `sendDialogMessage`) keeps the state machine single-sourced.
    if (data.role === 'user') {
      nd.dialog_awaiting_response = true;
    } else if (data.role === 'agent') {
      nd.dialog_awaiting_response = false;
    }
    replaceNode(state.nodes, data.agent_name);
  },

  dialog_completed: (state, _data) => {
    const data = _data as unknown as DialogCompletedData;
    const nd = ensureNode(state.nodes, data.agent_name);
    nd.dialog_active = false;
    nd.dialog_awaiting_response = false;
    state.activeDialog = null;
    state.dialogEngaged = false;
    replaceNode(state.nodes, data.agent_name);
  },

  agent_validator_start: (state, _data) => {
    const data = _data as unknown as AgentValidatorStartData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const entry: ActivityEntry = {
      type: 'validator-start',
      icon: '🔎',
      label: 'validator',
      text: 'validating output',
      detail: data.criteria_preview || null,
    };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey != null) {
      addForEachItemActivity(t.nodes, data.agent_name, String(itemKey), entry);
    } else {
      const nd = ensureNode(t.nodes, data.agent_name);
      nd.validator_state = 'running';
      nd.validator_model = data.model ?? null;
      nd.validator_attempts = (nd.validator_attempts ?? 0) + 1;
    }
    replaceNode(t.nodes, data.agent_name);
  },

  agent_validator_complete: (state, _data) => {
    const data = _data as unknown as AgentValidatorCompleteData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const verdict = data.errored ? 'error' : data.passed ? 'passed' : 'failed';
    const entry: ActivityEntry = {
      type: 'validator-complete',
      icon: data.errored ? '⚠️' : data.passed ? '✅' : '❌',
      label: 'validator',
      text: data.errored
        ? 'validation error (treated as pass)'
        : data.passed
          ? 'validation passed'
          : 'validation failed',
      detail: data.issues && data.issues.length ? data.issues.join('\n') : null,
    };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey != null) {
      addForEachItemActivity(t.nodes, data.agent_name, String(itemKey), entry);
    } else {
      const nd = ensureNode(t.nodes, data.agent_name);
      nd.validator_state = verdict;
      nd.validator_issues = data.issues ?? [];
      nd.validator_cost_usd = data.cost_usd ?? null;
      nd.validator_billing_mode = coerceBillingMode(data.billing_mode);
      nd.validator_model = data.model ?? nd.validator_model ?? null;
    }
    replaceNode(t.nodes, data.agent_name);
  },

  agent_validation_failed: (state, _data) => {
    const data = _data as unknown as AgentValidationFailedData;
    const itemKey = (_data as Record<string, unknown>).item_key as string | undefined;
    const t = activeTarget(state, _data);
    const rerunErrored = data.rerun_errored === true;
    const entry: ActivityEntry = {
      type: 'validation-failed',
      icon: rerunErrored ? '⚠️' : '❌',
      label: 'validator',
      text: rerunErrored
        ? 're-run failed — keeping original output'
        : data.will_retry
          ? 're-running once with feedback'
          : 'validation failed (no retry)',
      detail: [
        ...(data.issues && data.issues.length ? [data.issues.join('\n')] : []),
        ...(rerunErrored && data.error ? [`cause: ${data.error}`] : []),
      ].join('\n') || null,
    };
    addActivity(t.nodes, data.agent_name, entry);
    if (itemKey != null) {
      addForEachItemActivity(t.nodes, data.agent_name, String(itemKey), entry);
    } else {
      const nd = ensureNode(t.nodes, data.agent_name);
      nd.validator_will_retry = data.will_retry;
      nd.validator_issues = data.issues ?? [];
      // A failed feedback re-run leaves the node in an error state (the
      // original failing output was kept).
      if (rerunErrored) nd.validator_state = 'error';
    }
    replaceNode(t.nodes, data.agent_name);
  },
};

// --- Build log entries from events ---

/** Label an event source as ``agent`` or ``agent[item_key]`` (for-each). */
function eventSource(d: Record<string, unknown>): string {
  return d.item_key != null ? `${d.agent_name}[${d.item_key}]` : String(d.agent_name);
}

function buildLogEntry(event: WorkflowEvent): LogEntry | null {
  const ts = event.timestamp;
  const d = event.data as Record<string, unknown>;

  switch (event.type) {
    case 'workflow_started':
      return { timestamp: ts, level: 'info', source: 'workflow', message: `Workflow "${d.name || ''}" started` };

    case 'run_continued':
      return {
        timestamp: ts, level: 'info', source: 'workflow',
        message: `Generation ${d.generation ?? '?'} started: ${d.from_agent || 'a route'} continued the run as new at ${d.entry_point || 'the entry point'}`,
      };

    case 'agent_started':
      return { timestamp: ts, level: 'info', source: String(d.agent_name), message: `Agent started${d.iteration != null ? ` (iteration ${d.iteration})` : ''}` };

    case 'agent_completed':
      return {
        timestamp: ts, level: 'success', source: String(d.agent_name),
        message: `Agent completed${d.elapsed != null ? ` in ${formatSec(d.elapsed as number)}` : ''}${d.tokens != null ? ` · ${(d.tokens as number).toLocaleString()} tokens` : ''}${d.cost_usd != null ? ` · $${(d.cost_usd as number).toFixed(4)}` : ''}`,
      };

    case 'agent_failed':
      return { timestamp: ts, level: 'error', source: String(d.agent_name), message: `Agent failed: ${d.message || d.error_type || 'unknown error'}` };

    case 'script_started':
      return { timestamp: ts, level: 'info', source: String(d.agent_name), message: 'Script started' };

    case 'script_completed':
      return { timestamp: ts, level: 'success', source: String(d.agent_name), message: `Script completed (exit ${d.exit_code ?? '?'})${d.elapsed != null ? ` in ${formatSec(d.elapsed as number)}` : ''}` };

    case 'script_failed':
      return { timestamp: ts, level: 'error', source: String(d.agent_name), message: `Script failed: ${d.message || d.error_type || 'unknown error'}` };

    case 'mcp_started':
      return { timestamp: ts, level: 'info', source: String(d.agent_name), message: `MCP tool started: ${(d.server as string)}/${(d.tool as string)}` };

    case 'mcp_completed':
      return { timestamp: ts, level: d.is_error ? 'warning' : 'success', source: String(d.agent_name), message: `MCP tool completed: ${(d.server as string)}/${(d.tool as string)}${d.elapsed != null ? ` in ${formatSec(d.elapsed as number)}` : ''}` };

    case 'mcp_failed':
      return { timestamp: ts, level: 'error', source: String(d.agent_name), message: `MCP tool failed: ${(d.server as string)}/${(d.tool as string)} — ${d.message || d.error_type || 'unknown error'}` };

    case 'wait_started': {
      const dur = d.duration_seconds as number | null | undefined;
      const reason = d.reason as string | null | undefined;
      const durStr = typeof dur === 'number' ? formatSec(dur) : '?';
      return {
        timestamp: ts,
        level: 'info',
        source: String(d.agent_name),
        message: `Waiting ${durStr}${reason ? ` — ${reason}` : ''}`,
      };
    }

    case 'wait_completed': {
      const waited = d.waited_seconds as number | undefined;
      const interrupted = d.interrupted as boolean | undefined;
      return {
        timestamp: ts,
        level: 'success',
        source: String(d.agent_name),
        message: `Wait completed${waited != null ? ` (${formatSec(waited)})` : ''}${interrupted ? ' — interrupted' : ''}`,
      };
    }

    case 'wait_failed':
      return { timestamp: ts, level: 'error', source: String(d.agent_name), message: `Wait failed: ${d.message || d.error_type || 'unknown error'}` };

    case 'set_started':
      return { timestamp: ts, level: 'info', source: String(d.agent_name), message: 'Set started' };

    case 'set_completed': {
      const keys = (d.output_keys as string[] | undefined) ?? [];
      const summary = keys.length > 0 ? ` · ${keys.join(', ')}` : '';
      return {
        timestamp: ts,
        level: 'success',
        source: String(d.agent_name),
        message: `Set completed${summary}${d.elapsed != null ? ` in ${formatSec(d.elapsed as number)}` : ''}`,
      };
    }

    case 'set_failed':
      return { timestamp: ts, level: 'error', source: String(d.agent_name), message: `Set failed: ${d.message || d.error_type || 'unknown error'}` };

    case 'gate_presented':
      return { timestamp: ts, level: 'warning', source: String(d.agent_name), message: 'Waiting for human input…' };

    case 'gate_resolved':
      return { timestamp: ts, level: 'success', source: String(d.agent_name), message: `Gate resolved → ${d.selected_option || 'continue'}${d.resolved_by === 'timeout' ? ' (timeout)' : ''}` };

    case 'gate_timed_out':
      return { timestamp: ts, level: 'warning', source: String(d.agent_name), message: `Timed out — ${d.description || `fallback ${d.choose ?? ''}`}` };

    case 'questions_presented':
      return { timestamp: ts, level: 'warning', source: String(d.agent_name), message: `Asking ${d.total} question(s)…` };

    case 'questions_answered':
      return { timestamp: ts, level: 'info', source: String(d.agent_name), message: `${d.skipped ? 'Skipped' : 'Answered'} ${d.question_id} (${(d.cursor as number) + 1}/${d.total})` };

    case 'questions_answer_rejected':
      return { timestamp: ts, level: 'warning', source: String(d.agent_name), message: String(d.reason) };

    case 'questions_completed':
      return { timestamp: ts, level: 'success', source: String(d.agent_name), message: `Questions ${d.outcome} — ${d.answered_count} answered, ${d.skipped_count} skipped` };

    case 'route_taken':
      return { timestamp: ts, level: 'debug', source: 'router', message: `${d.from_agent} → ${d.to_agent}` };

    case 'parallel_started':
      return { timestamp: ts, level: 'info', source: String(d.group_name), message: `Parallel group started (${(d.agents as string[])?.length || '?'} agents)` };

    case 'parallel_completed':
      return {
        timestamp: ts,
        level: (d.failure_count as number) === 0 ? 'success' : 'error',
        source: String(d.group_name),
        message: `Parallel group completed${(d.failure_count as number) > 0 ? ` with ${d.failure_count} failure(s)` : ''}`,
      };

    case 'for_each_started':
      return { timestamp: ts, level: 'info', source: String(d.group_name), message: `For-each started (${d.item_count} items)` };

    case 'for_each_completed':
      return {
        timestamp: ts,
        level: ((d.failure_count as number) ?? 0) === 0 ? 'success' : 'error',
        source: String(d.group_name),
        message: `For-each completed · ${d.success_count} succeeded${(d.failure_count as number) > 0 ? ` · ${d.failure_count} failed` : ''}`,
      };

    case 'workflow_completed':
      return { timestamp: ts, level: 'success', source: 'workflow', message: `Workflow completed${d.elapsed != null ? ` in ${formatSec(d.elapsed as number)}` : ''}` };

    case 'workflow_failed':
      return { timestamp: ts, level: 'error', source: 'workflow', message: `Workflow failed: ${d.message || d.error_type || 'unknown error'}` };

    case 'budget_exceeded': {
      const spent = (d.spent_usd as number) ?? 0;
      const budget = (d.budget_usd as number) ?? 0;
      const mode = String(d.budget_mode ?? 'audit');
      const at = d.current_agent ? ` at ${d.current_agent}` : '';
      // The label is a constant chosen from the parsed aggregate, never event text.
      const billingLabel = aggregateLabel(billingFromWire(d.billing), true);
      const modeText = billingLabel ? `${mode}, ${billingLabel}` : mode;
      return {
        timestamp: ts,
        level: mode === 'enforce' ? 'error' : 'warning',
        source: 'workflow',
        message: `Budget exceeded — $${spent.toFixed(2)} of $${budget.toFixed(2)} (${modeText})${at}`,
      };
    }

    case 'checkpoint_saved':
      return { timestamp: ts, level: 'info', source: 'workflow', message: `Checkpoint saved: ${(d.path as string)?.split('/').pop() || 'unknown'}` };

    case 'agent_paused':
      return { timestamp: ts, level: 'warning', source: String(d.agent_name), message: 'Agent paused — waiting for resume' };

    case 'agent_resumed':
      return {
        timestamp: ts,
        level: 'info',
        source: String(d.agent_name),
        message: d.with_guidance ? 'Agent resumed with guidance — re-executing' : 'Agent resumed — re-executing',
      };

    case 'guidance_received':
      return { timestamp: ts, level: 'info', source: 'guidance', message: `Guidance received (pending: ${d.pending}): ${d.text}` };

    case 'guidance_applied': {
      const target = (d.agent_name as string) || 'workflow';
      return { timestamp: ts, level: 'info', source: target, message: `Guidance applied (${d.source}): ${d.text}` };
    }

    case 'iteration_limit_reached': {
      const target = (d.agent_name ?? d.group_name ?? 'workflow') as string;
      const auto = d.skip_gates ? ' — auto-stopping (--skip-gates)' : ' — awaiting decision';
      return {
        timestamp: ts,
        level: 'warning',
        source: String(target),
        message: `Iteration limit reached (${d.current_iteration}/${d.max_iterations})${auto}`,
      };
    }

    case 'iteration_limit_resolved': {
      const target = (d.agent_name ?? d.group_name ?? 'workflow') as string;
      const continued = Boolean(d.continue_execution);
      const additional = (d.additional_iterations as number) ?? 0;
      return {
        timestamp: ts,
        level: continued ? 'info' : 'warning',
        source: String(target),
        message: continued
          ? `Iteration limit resolved — continuing with ${additional} more`
          : 'Iteration limit resolved — stopping workflow',
      };
    }

    case 'dialog_started':
      return { timestamp: ts, level: 'warning', source: String(d.agent_name), message: 'Dialog started — waiting for user…' };

    case 'dialog_completed':
      return { timestamp: ts, level: 'success', source: String(d.agent_name), message: `Dialog completed (${d.turn_count || 0} messages)` };

    case 'agent_validator_start': {
      const src = eventSource(d);
      return { timestamp: ts, level: 'info', source: src, message: 'Validating output…' };
    }

    case 'agent_validator_complete': {
      const src = eventSource(d);
      if (d.errored) {
        return { timestamp: ts, level: 'warning', source: src, message: 'Validator error — treated as pass' };
      }
      if (d.passed) {
        return { timestamp: ts, level: 'success', source: src, message: 'Validation passed' };
      }
      const issues = Array.isArray(d.issues) ? d.issues.length : 0;
      return { timestamp: ts, level: 'warning', source: src, message: `Validation failed (${issues} issue${issues === 1 ? '' : 's'})` };
    }

    case 'agent_validation_failed': {
      const src = eventSource(d);
      if (d.rerun_errored) {
        return { timestamp: ts, level: 'error', source: src, message: 'Validation re-run failed — keeping original output' };
      }
      const action = d.will_retry ? 're-running once with feedback' : 'no retry';
      return { timestamp: ts, level: 'warning', source: src, message: `Validation failed — ${action}` };
    }

    // Skip high-frequency streaming events from the log
    default:
      return null;
  }
}

function formatSec(s: number): string {
  if (s < 1) return `${(s * 1000).toFixed(0)}ms`;
  if (s < 60) return `${s.toFixed(1)}s`;
  const m = Math.floor(s / 60);
  const sec = (s % 60).toFixed(0);
  return `${m}m ${sec}s`;
}

function buildActivityLogEntry(event: WorkflowEvent): ActivityLogEntry | null {
  const ts = event.timestamp;
  const d = event.data as Record<string, unknown>;

  switch (event.type) {
    case 'agent_started':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `Agent started${d.iteration != null ? ` (iteration ${d.iteration})` : ''}` };

    case 'agent_prompt_rendered':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'prompt',
        message: 'Prompt rendered',
        detail: truncate(String(d.rendered_prompt || ''), 500),
      };

    case 'agent_reasoning':
      return { timestamp: ts, source: String(d.agent_name), type: 'reasoning', message: String(d.content || '') };

    case 'agent_tool_start':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'tool-start',
        message: `→ ${d.tool_name}`,
        detail: d.arguments ? truncate(String(d.arguments), 300) : null,
      };

    case 'agent_tool_complete':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'tool-complete',
        message: `← ${d.tool_name || 'done'}`,
        detail: d.result ? truncate(String(d.result), 300) : null,
      };

    case 'agent_compaction_config':
      if (d.enabled === false) {
        return {
          timestamp: ts, source: String(d.agent_name), type: 'compaction-config',
          message: `⚙ compaction disabled${d.disabled_reason ? `: ${d.disabled_reason}` : ''}`,
        };
      }
      return {
        timestamp: ts, source: String(d.agent_name), type: 'compaction-config',
        message: `⚙ compaction armed (window ${d.context_window} from ${d.context_window_source}, output limit ${d.output_limit} from ${d.output_limit_source}, trigger ${d.trigger_tokens ?? '?'}, target ${d.target_tokens ?? '?'})`,
      };

    case 'agent_compaction_start':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'compaction-start',
        message: `🧹 compacting context (${d.tokens_before ?? '?'} tokens, window ${d.context_window} from ${d.context_window_source})`,
      };

    case 'agent_compaction_complete':
      if (d.errored) {
        return {
          timestamp: ts, source: String(d.agent_name), type: 'compaction-error',
          message: `⚠️ compaction failed — ${d.error_type || 'Error'}: ${d.message || 'unknown'}`,
        };
      }
      if (d.still_over_trigger || (Array.isArray(d.degraded_tiers) && d.degraded_tiers.length > 0)) {
        const reasons = [
          ...(Array.isArray(d.degraded_tiers) && d.degraded_tiers.length > 0 ? [`degraded tiers: ${(d.degraded_tiers as string[]).join(', ')}`] : []),
          ...(d.still_over_trigger ? ['still over trigger'] : []),
        ];
        return {
          timestamp: ts, source: String(d.agent_name), type: 'compaction-error',
          message: `⚠️ context compacted with warnings: ${d.tokens_before ?? '?'} → ${d.tokens_after ?? '?'} tokens (${reasons.join('; ')})`,
        };
      }
      return {
        timestamp: ts, source: String(d.agent_name), type: 'compaction-complete',
        message: `🧹 context compacted: ${d.tokens_before ?? '?'} → ${d.tokens_after ?? '?'} tokens (${d.messages_before ?? '?'} → ${d.messages_after ?? '?'} messages, ${d.elapsed != null ? formatSec(d.elapsed as number) : '?'}${typeof d.tokens_saved === 'number' ? `, saved ${d.tokens_saved} tokens` : ''})`,
      };

    case 'agent_tool_output_truncated':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'tool-complete',
        message: `✂ ${d.tool_name || 'tool'} truncated`,
        detail: `${d.original_chars}→${d.kept_chars} chars${d.spill_path ? ' · full: ' + d.spill_path : ''}`,
      };

    case 'agent_parse_recovery':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'parse-recovery',
        message: `↻ retrying output — ${d.reason === 'schema' ? 'output schema mismatch' : 'invalid JSON'} (${d.attempt ?? '?'}/${d.max_attempts ?? '?'})`,
        detail: d.error ? truncate(String(d.error), 300) : null,
      };

    case 'agent_turn_start':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `Turn ${d.turn ?? '?'}` };

    case 'agent_message':
      return { timestamp: ts, source: String(d.agent_name), type: 'message', message: truncate(String(d.content || ''), 500) };

    case 'agent_completed':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'turn',
        message: `Completed${d.elapsed != null ? ` in ${formatSec(d.elapsed as number)}` : ''}${d.tokens != null ? ` · ${(d.tokens as number).toLocaleString()} tokens` : ''}`,
      };

    case 'agent_failed':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `Failed: ${d.message || d.error_type || 'unknown'}` };

    case 'script_started':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: 'Script started' };

    case 'script_completed':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'tool-complete',
        message: `Script completed (exit ${d.exit_code ?? '?'})`,
        detail: d.stdout ? truncate(String(d.stdout), 300) : null,
      };

    case 'script_failed':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `Script failed: ${d.message || d.error_type || 'unknown'}` };

    case 'mcp_started':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `MCP tool started: ${(d.server as string)}/${(d.tool as string)}` };

    case 'mcp_completed':
      return {
        timestamp: ts, source: String(d.agent_name), type: 'tool-complete',
        message: `MCP tool completed: ${(d.server as string)}/${(d.tool as string)}${d.is_error ? ' (error)' : ''}`,
        detail: d.result_bytes ? `${d.result_bytes} bytes${d.truncated ? ' (truncated)' : ''}` : null,
      };

    case 'mcp_failed':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `MCP tool failed: ${(d.server as string)}/${(d.tool as string)} — ${d.message || d.error_type || 'unknown'}` };

    case 'wait_started': {
      const dur = d.duration_seconds as number | null | undefined;
      const reason = d.reason as string | null | undefined;
      const durStr = typeof dur === 'number' ? formatSec(dur) : '?';
      return {
        timestamp: ts,
        source: String(d.agent_name),
        type: 'turn',
        message: `Waiting ${durStr}${reason ? ` — ${reason}` : ''}`,
      };
    }

    case 'wait_completed': {
      const waited = d.waited_seconds as number | undefined;
      const interrupted = d.interrupted as boolean | undefined;
      return {
        timestamp: ts,
        source: String(d.agent_name),
        type: 'tool-complete',
        message: `Wait completed${waited != null ? ` (${formatSec(waited)})` : ''}${interrupted ? ' — interrupted' : ''}`,
      };
    }

    case 'wait_failed':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `Wait failed: ${d.message || d.error_type || 'unknown'}` };

    case 'set_started':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: 'Set started' };

    case 'set_completed': {
      const keys = (d.output_keys as string[] | undefined) ?? [];
      const summary = keys.length > 0 ? ` (${keys.join(', ')})` : '';
      return {
        timestamp: ts,
        source: String(d.agent_name),
        type: 'tool-complete',
        message: `Set completed${summary}`,
        detail: d.value_repr ? truncate(String(d.value_repr), 300) : null,
      };
    }

    case 'set_failed':
      return { timestamp: ts, source: String(d.agent_name), type: 'turn', message: `Set failed: ${d.message || d.error_type || 'unknown'}` };

    default:
      return null;
  }
}

function truncate(s: string, max: number): string {
  if (s.length <= max) return s;
  return s.slice(0, max) + '…';
}
