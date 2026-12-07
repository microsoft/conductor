import { beforeEach, describe, expect, it } from 'vitest';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';
import { buildGraphElements, collectExpandableContextKeys, expansionKeysForContextPath, type GraphContextInput } from './graph-layout';
import {
  contextKey,
  nodeKey,
  parseNodeKey,
  forEachGroupKey,
  parseForEachSlotKey,
  isGroupExpansionKey,
} from '@/lib/node-id';

function event(
  type: WorkflowEvent['type'],
  data: Record<string, unknown>,
  timestamp = Date.now() / 1000,
): WorkflowEvent {
  return { type, timestamp, data };
}

/** Assemble the root graph-context input from the current store state. */
function rootBase(): GraphContextInput {
  const s = useWorkflowStore.getState();
  return {
    agents: s.agents,
    routes: s.routes,
    parallelGroups: s.parallelGroups,
    forEachGroups: s.forEachGroups,
    nodes: s.nodes,
    groupProgress: s.groupProgress,
    entryPoint: s.entryPoint,
    parentAgent: null,
    children: s.subworkflowContexts,
  };
}

/**
 * Dispatch a root workflow that reaches a `type: workflow` step, then start
 * and populate that subworkflow's inner DAG (as the engine does via a
 * `subworkflow_path`-stamped child `workflow_started`).
 */
function seedRootWithStartedSubworkflow(): void {
  const { processEvent } = useWorkflowStore.getState();

  processEvent(
    event('workflow_started', {
      name: 'root',
      agents: [
        { name: 'planner' },
        { name: 'sub_agent', type: 'workflow' },
      ],
      routes: [
        { from: 'planner', to: 'sub_agent' },
        { from: 'sub_agent', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'planner',
    }),
  );

  processEvent(
    event('subworkflow_started', {
      agent_name: 'sub_agent',
      workflow: 'sub.yaml',
      iteration: 1,
      slot_key: 'sub_agent',
      parent_path: [],
    }),
  );

  processEvent(
    event('workflow_started', {
      name: 'child-workflow',
      agents: [{ name: 'childA' }, { name: 'childB' }],
      routes: [
        { from: 'childA', to: 'childB' },
        { from: 'childB', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'childA',
      subworkflow_path: ['sub_agent'],
    }),
  );
}

/**
 * Like {@link seedRootWithStartedSubworkflow} but the child subworkflow itself
 * contains a started `type: workflow` step (`deep_sub`), producing a two-level
 * nesting: root → sub_agent → deep_sub.
 */
function seedNestedSubworkflows(): void {
  const { processEvent } = useWorkflowStore.getState();

  processEvent(
    event('workflow_started', {
      name: 'root',
      agents: [{ name: 'planner' }, { name: 'sub_agent', type: 'workflow' }],
      routes: [
        { from: 'planner', to: 'sub_agent' },
        { from: 'sub_agent', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'planner',
    }),
  );

  processEvent(
    event('subworkflow_started', {
      agent_name: 'sub_agent',
      workflow: 'sub.yaml',
      iteration: 1,
      slot_key: 'sub_agent',
      parent_path: [],
    }),
  );

  processEvent(
    event('workflow_started', {
      name: 'child-workflow',
      agents: [{ name: 'childA' }, { name: 'deep_sub', type: 'workflow' }],
      routes: [
        { from: 'childA', to: 'deep_sub' },
        { from: 'deep_sub', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'childA',
      subworkflow_path: ['sub_agent'],
    }),
  );

  processEvent(
    event('subworkflow_started', {
      agent_name: 'deep_sub',
      workflow: 'deep.yaml',
      iteration: 1,
      slot_key: 'deep_sub',
      parent_path: ['sub_agent'],
    }),
  );

  processEvent(
    event('workflow_started', {
      name: 'grandchild-workflow',
      agents: [{ name: 'g1' }, { name: 'g2' }],
      routes: [
        { from: 'g1', to: 'g2' },
        { from: 'g2', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'g1',
      subworkflow_path: ['sub_agent', 'deep_sub'],
    }),
  );
}

/**
 * Reproduces a loop-back re-invocation of the same sequential subworkflow
 * (issue #361): `sub_agent` runs to completion once, then a route sends
 * execution back through it a second time. This produces two sibling
 * `SubworkflowContext`s sharing `slotKey: 'sub_agent'` — index 0 (completed)
 * and index 1 (running) — so slot-key resolution must pick the newest
 * (index 1), not the first, match.
 */
function seedRootWithLoopedBackSubworkflow(): void {
  const { processEvent } = useWorkflowStore.getState();

  processEvent(
    event('workflow_started', {
      name: 'root',
      agents: [{ name: 'planner' }, { name: 'sub_agent', type: 'workflow' }],
      routes: [
        { from: 'planner', to: 'sub_agent' },
        { from: 'sub_agent', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'planner',
    }),
  );

  // First invocation: starts, runs, completes.
  processEvent(
    event('subworkflow_started', {
      agent_name: 'sub_agent',
      workflow: 'sub.yaml',
      iteration: 1,
      slot_key: 'sub_agent',
      parent_path: [],
    }),
  );
  processEvent(
    event('workflow_started', {
      name: 'child-workflow',
      agents: [{ name: 'childA' }],
      routes: [{ from: 'childA', to: '$end' }],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'childA',
      subworkflow_path: ['sub_agent'],
    }),
  );
  processEvent(
    event('workflow_completed', {
      output: {},
      subworkflow_path: ['sub_agent'],
    }),
  );
  processEvent(
    event('subworkflow_completed', {
      agent_name: 'sub_agent',
      elapsed: 1.0,
      parent_path: [],
    }),
  );

  // Loop-back: a route sends execution through `sub_agent` a second time,
  // creating a new sibling context with the same slotKey.
  processEvent(
    event('subworkflow_started', {
      agent_name: 'sub_agent',
      workflow: 'sub.yaml',
      iteration: 2,
      slot_key: 'sub_agent',
      parent_path: [],
    }),
  );
  processEvent(
    event('workflow_started', {
      name: 'child-workflow',
      agents: [{ name: 'childA' }],
      routes: [{ from: 'childA', to: '$end' }],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'childA',
      subworkflow_path: ['sub_agent'],
    }),
  );
  processEvent(event('agent_started', { agent_name: 'childA', iteration: 1, subworkflow_path: ['sub_agent'] }));
}

/**
 * Dispatch a root workflow with a `for_each`-of-workflow group (`batch`) that
 * has fanned out into `count` started iterations, each its own child
 * subworkflow with an inner DAG (`childA → childB`). Mirrors the engine's
 * slot-keyed events (`slot_key` / `item_key` / `subworkflow_path`).
 */
function seedForEachSubworkflows(count = 2): void {
  const { processEvent } = useWorkflowStore.getState();

  processEvent(
    event('workflow_started', {
      name: 'root',
      agents: [{ name: 'finder' }, { name: 'aggregator' }],
      routes: [
        { from: 'finder', to: 'batch' },
        { from: 'batch', to: 'aggregator' },
        { from: 'aggregator', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [{ name: 'batch' }],
      entry_point: 'finder',
    }),
  );

  for (let i = 0; i < count; i++) {
    processEvent(
      event('subworkflow_started', {
        agent_name: 'batch',
        workflow: 'sub.yaml',
        iteration: i + 1,
        slot_key: `batch[${i}]`,
        item_key: String(i),
        parent_path: [],
      }),
    );
    processEvent(
      event('workflow_started', {
        name: 'child-workflow',
        agents: [{ name: 'childA' }, { name: 'childB' }],
        routes: [
          { from: 'childA', to: 'childB' },
          { from: 'childB', to: '$end' },
        ],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'childA',
        subworkflow_path: [`batch[${i}]`],
      }),
    );
  }
}

/**
 * Two-level MIXED nesting: root → `sub_agent` (sequential subworkflow, context
 * [0]) → `inner_batch` (a `for_each`-of-workflow group) whose first iteration
 * `inner_batch[0]` (context [0, 0]) runs a child DAG (`gcA → gcB`). This is the
 * only shape that produces a `for_each` group key at a NON-root parent path
 * (`forEachGroupKey([0], 'inner_batch')`).
 */
function seedSeqThenForEach(): void {
  const { processEvent } = useWorkflowStore.getState();

  processEvent(
    event('workflow_started', {
      name: 'root',
      agents: [{ name: 'planner' }, { name: 'sub_agent', type: 'workflow' }],
      routes: [
        { from: 'planner', to: 'sub_agent' },
        { from: 'sub_agent', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'planner',
    }),
  );
  processEvent(
    event('subworkflow_started', {
      agent_name: 'sub_agent',
      workflow: 'sub.yaml',
      iteration: 1,
      slot_key: 'sub_agent',
      parent_path: [],
    }),
  );
  processEvent(
    event('workflow_started', {
      name: 'child-workflow',
      agents: [{ name: 'childRoot' }],
      routes: [
        { from: 'childRoot', to: 'inner_batch' },
        { from: 'inner_batch', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [{ name: 'inner_batch' }],
      entry_point: 'childRoot',
      subworkflow_path: ['sub_agent'],
    }),
  );
  processEvent(
    event('subworkflow_started', {
      agent_name: 'inner_batch',
      workflow: 'gc.yaml',
      iteration: 1,
      slot_key: 'inner_batch[0]',
      item_key: '0',
      parent_path: ['sub_agent'],
    }),
  );
  processEvent(
    event('workflow_started', {
      name: 'grandchild-workflow',
      agents: [{ name: 'gcA' }, { name: 'gcB' }],
      routes: [
        { from: 'gcA', to: 'gcB' },
        { from: 'gcB', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'gcA',
      subworkflow_path: ['sub_agent', 'inner_batch[0]'],
    }),
  );
}

/**
 * Two-level MIXED nesting the other way: root → `batch` (`for_each`-of-workflow
 * group) whose first iteration `batch[0]` (context [0]) runs a child DAG that
 * itself contains a sequential subworkflow `leaf_sub` (context [0, 0]) →
 * `deepAgent`. Exercises the walk continuing with a context key AFTER a
 * `for_each` ancestor.
 */
function seedForEachThenSeq(): void {
  const { processEvent } = useWorkflowStore.getState();

  processEvent(
    event('workflow_started', {
      name: 'root',
      agents: [{ name: 'finder' }, { name: 'aggregator' }],
      routes: [
        { from: 'finder', to: 'batch' },
        { from: 'batch', to: 'aggregator' },
        { from: 'aggregator', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [{ name: 'batch' }],
      entry_point: 'finder',
    }),
  );
  processEvent(
    event('subworkflow_started', {
      agent_name: 'batch',
      workflow: 'sub.yaml',
      iteration: 1,
      slot_key: 'batch[0]',
      item_key: '0',
      parent_path: [],
    }),
  );
  processEvent(
    event('workflow_started', {
      name: 'child-workflow',
      agents: [{ name: 'childRoot' }, { name: 'leaf_sub', type: 'workflow' }],
      routes: [
        { from: 'childRoot', to: 'leaf_sub' },
        { from: 'leaf_sub', to: '$end' },
      ],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'childRoot',
      subworkflow_path: ['batch[0]'],
    }),
  );
  processEvent(
    event('subworkflow_started', {
      agent_name: 'leaf_sub',
      workflow: 'leaf.yaml',
      iteration: 1,
      slot_key: 'leaf_sub',
      parent_path: ['batch[0]'],
    }),
  );
  processEvent(
    event('workflow_started', {
      name: 'grandchild-workflow',
      agents: [{ name: 'deepAgent' }],
      routes: [{ from: 'deepAgent', to: '$end' }],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: 'deepAgent',
      subworkflow_path: ['batch[0]', 'leaf_sub'],
    }),
  );
}

beforeEach(() => {
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
});

describe('node-id namespacing helpers', () => {
  it('round-trips root and nested ids', () => {
    expect(contextKey([])).toBe('');
    expect(contextKey([0, 2])).toBe('0.2');
    expect(nodeKey([], 'planner')).toBe('::planner');
    expect(nodeKey([0, 2], 'reviewer')).toBe('0.2::reviewer');

    expect(parseNodeKey('::planner')).toEqual({ contextPath: [], name: 'planner' });
    expect(parseNodeKey('0.2::reviewer')).toEqual({ contextPath: [0, 2], name: 'reviewer' });
    // reserved names survive the split (first `::` is the separator)
    expect(parseNodeKey(nodeKey([1], '$start'))).toEqual({ contextPath: [1], name: '$start' });
  });

  it('treats an un-namespaced id as the root context', () => {
    expect(parseNodeKey('planner')).toEqual({ contextPath: [], name: 'planner' });
  });
});

describe('buildGraphElements — namespacing', () => {
  it('namespaces every root node and edge id with the root context', () => {
    seedRootWithStartedSubworkflow();
    const { nodes, edges } = buildGraphElements(rootBase(), [], new Set());

    for (const n of nodes) {
      expect(n.id.includes('::')).toBe(true);
      expect(parseNodeKey(n.id).contextPath).toEqual([]);
    }
    expect(nodes.some((n) => n.id === nodeKey([], '$start'))).toBe(true);
    expect(nodes.some((n) => n.id === nodeKey([], 'planner'))).toBe(true);
    // Every edge endpoint must resolve to a real node id.
    const ids = new Set(nodes.map((n) => n.id));
    for (const e of edges) {
      expect(ids.has(e.source)).toBe(true);
      expect(ids.has(e.target)).toBe(true);
    }
  });
});

describe('buildGraphElements — inline subworkflow expansion', () => {
  it('is expandable from a static topology preview before the sub-workflow ever starts', () => {
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('workflow_started', {
        name: 'root',
        agents: [
          { name: 'planner' },
          {
            name: 'sub_agent',
            type: 'workflow',
            subworkflow: {
              name: 'child-workflow',
              entry_point: 'childA',
              agents: [{ name: 'childA' }],
              routes: [],
              parallel_groups: [],
              for_each_groups: [],
            },
          },
        ],
        routes: [
          { from: 'planner', to: 'sub_agent' },
          { from: 'sub_agent', to: '$end' },
        ],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'planner',
      }),
    );

    const { nodes } = buildGraphElements(rootBase(), [], new Set());
    const wf = nodes.find((n) => n.id === nodeKey([], 'sub_agent'));
    expect(wf).toBeDefined();
    expect(wf!.type).toBe('workflowNode');
    expect(wf!.data.expanded).toBe(false);
    // The key assertion: expandable even though `planner` hasn't run yet
    // and the engine hasn't reached `sub_agent` at all.
    expect(wf!.data.canExpand).toBe(true);
    expect(wf!.data.childContextKey).toBe(contextKey([0]));
  });

  it('renders a subworkflow node collapsed by default (no child nodes)', () => {
    seedRootWithStartedSubworkflow();
    const { nodes } = buildGraphElements(rootBase(), [], new Set());

    const wf = nodes.find((n) => n.id === nodeKey([], 'sub_agent'));
    expect(wf).toBeDefined();
    expect(wf!.type).toBe('workflowNode');
    expect(wf!.data.expanded).toBe(false);
    expect(wf!.data.canExpand).toBe(true);
    expect(wf!.data.childContextKey).toBe(contextKey([0]));

    // No child nodes are present while collapsed.
    expect(nodes.some((n) => n.id === nodeKey([0], 'childA'))).toBe(false);
  });

  it('renders the child DAG nested inside a sized container when expanded', () => {
    seedRootWithStartedSubworkflow();
    const expanded = new Set([contextKey([0])]);
    const { nodes, edges } = buildGraphElements(rootBase(), [], expanded);

    const container = nodes.find((n) => n.id === nodeKey([], 'sub_agent'));
    expect(container).toBeDefined();
    expect(container!.data.expanded).toBe(true);
    // Sized so the parent dagre pass reserves room for the child DAG.
    expect(typeof container!.style?.width).toBe('number');
    expect((container!.style!.width as number) > 0).toBe(true);
    expect((container!.style!.height as number) > 0).toBe(true);

    // Child agents render, namespaced to the child context, parented to the
    // container so React Flow draws them inside it.
    const childA = nodes.find((n) => n.id === nodeKey([0], 'childA'));
    expect(childA).toBeDefined();
    expect(childA!.parentId).toBe(nodeKey([], 'sub_agent'));
    expect(childA!.data.contextPath).toEqual([0]);

    // The child's boundary $start renders as an ingress node.
    const ingress = nodes.find((n) => n.id === nodeKey([0], '$start'));
    expect(ingress).toBeDefined();
    expect(ingress!.type).toBe('ingressNode');
    // Inline, the parent label is suppressed (the container header already
    // names the parent step) — avoids a confusing "return to <self>" read.
    expect(ingress!.data.parentAgent).toBeUndefined();

    // A child-internal edge exists and both endpoints are child-namespaced.
    const internal = edges.find(
      (e) => e.source === nodeKey([0], 'childA') && e.target === nodeKey([0], 'childB'),
    );
    expect(internal).toBeDefined();
  });

  it('keeps the parent label on boundary nodes in the drill-down (non-inline) view', () => {
    seedRootWithStartedSubworkflow();
    const child = useWorkflowStore.getState().subworkflowContexts[0]!;
    const childBase: GraphContextInput = {
      agents: child.agents,
      routes: child.routes,
      parallelGroups: child.parallelGroups,
      forEachGroups: child.forEachGroups,
      nodes: child.nodes,
      groupProgress: child.groupProgress,
      entryPoint: child.entryPoint,
      parentAgent: child.parentAgent,
      children: child.children,
    };
    // Viewed as the base context (drilled in), the boundary keeps its
    // "from/return to <parent>" label since no container header is shown.
    const { nodes } = buildGraphElements(childBase, [0], new Set());
    const ingress = nodes.find((n) => n.id === nodeKey([0], '$start'));
    expect(ingress?.type).toBe('ingressNode');
    expect(ingress?.data.parentAgent).toBe('sub_agent');
  });

  it('tracks the newest invocation after a loop-back re-invocation (issue #361)', () => {
    seedRootWithLoopedBackSubworkflow();
    const s = useWorkflowStore.getState();
    expect(s.subworkflowContexts).toHaveLength(2);
    expect(s.subworkflowContexts[0]!.status).toBe('completed');
    expect(s.subworkflowContexts[1]!.status).toBe('running');

    // Collapsed: childContextKey must point at the live (index 1) context,
    // not the stale completed (index 0) one. The pill's own status (sourced
    // from ctx.nodes['sub_agent'], separate from childContextKey resolution)
    // should agree that the subworkflow is live.
    const collapsed = buildGraphElements(rootBase(), [], new Set());
    const wfCollapsed = collapsed.nodes.find((n) => n.id === nodeKey([], 'sub_agent'));
    expect(wfCollapsed!.data.childContextKey).toBe(contextKey([1]));
    expect(wfCollapsed!.data.status).toBe('running');

    // Expanded: the inline child DAG embeds the newest (running) context's
    // agents, not the stale first invocation.
    const expanded = new Set([contextKey([1])]);
    const { nodes } = buildGraphElements(rootBase(), [], expanded);
    const container = nodes.find((n) => n.id === nodeKey([], 'sub_agent'));
    expect(container!.data.expanded).toBe(true);
    const childA = nodes.find((n) => n.id === nodeKey([1], 'childA'));
    expect(childA).toBeDefined();
    expect(childA!.data.contextPath).toEqual([1]);
    expect(childA!.data.status).toBe('running');
    // The stale first invocation's nodes are not rendered inline.
    expect(nodes.some((n) => n.id === nodeKey([0], 'childA'))).toBe(false);
  });
});

describe('collectExpandableContextKeys', () => {
  it('returns nothing for a plain workflow with no subworkflows', () => {
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('workflow_started', {
        name: 'root',
        agents: [{ name: 'a' }, { name: 'b' }],
        routes: [
          { from: 'a', to: 'b' },
          { from: 'b', to: '$end' },
        ],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'a',
      }),
    );
    const s = useWorkflowStore.getState();
    expect(collectExpandableContextKeys(s.agents, s.subworkflowContexts, [])).toEqual([]);
  });

  it('excludes a subworkflow step whose child DAG has not started yet', () => {
    const { processEvent } = useWorkflowStore.getState();
    // A `type: workflow` step exists, but no subworkflow_started/child
    // workflow_started has populated its inner DAG — nothing to expand.
    processEvent(
      event('workflow_started', {
        name: 'root',
        agents: [{ name: 'planner' }, { name: 'sub_agent', type: 'workflow' }],
        routes: [
          { from: 'planner', to: 'sub_agent' },
          { from: 'sub_agent', to: '$end' },
        ],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'planner',
      }),
    );
    const s = useWorkflowStore.getState();
    expect(collectExpandableContextKeys(s.agents, s.subworkflowContexts, [])).toEqual([]);
  });

  it('collects a started sequential subworkflow regardless of expansion state', () => {
    seedRootWithStartedSubworkflow();
    const s = useWorkflowStore.getState();
    // Enumerates the data subtree, not the currently-expanded set.
    expect(s.expandedContexts.size).toBe(0);
    expect(collectExpandableContextKeys(s.agents, s.subworkflowContexts, [])).toEqual([
      contextKey([0]),
    ]);
  });

  it('recurses into nested subworkflows, returning every expandable key', () => {
    seedNestedSubworkflows();
    const s = useWorkflowStore.getState();
    expect(collectExpandableContextKeys(s.agents, s.subworkflowContexts, [])).toEqual([
      contextKey([0]),
      contextKey([0, 0]),
    ]);
  });

  it('namespaces keys relative to the provided basePath (drilled-in view)', () => {
    seedNestedSubworkflows();
    const child = useWorkflowStore.getState().subworkflowContexts[0]!;
    // Viewed as if drilled into sub_agent (basePath [0]); only deep_sub remains.
    expect(collectExpandableContextKeys(child.agents, child.children, [0])).toEqual([
      contextKey([0, 0]),
    ]);
  });

  it('resolves to the newest context after a loop-back re-invocation (issue #361)', () => {
    seedRootWithLoopedBackSubworkflow();
    const s = useWorkflowStore.getState();
    expect(s.subworkflowContexts).toHaveLength(2);
    // Must key off index 1 (the live re-invocation), not index 0 (stale).
    expect(collectExpandableContextKeys(s.agents, s.subworkflowContexts, [])).toEqual([
      contextKey([1]),
    ]);
  });
});

describe('expansionKeysForContextPath', () => {
  it('returns no keys for a root-level target', () => {
    seedNestedSubworkflows();
    const s = useWorkflowStore.getState();
    expect(expansionKeysForContextPath(s.subworkflowContexts, [])).toEqual([]);
  });

  it('expands each sequential ancestor and the target context itself', () => {
    seedNestedSubworkflows();
    const s = useWorkflowStore.getState();
    // Target a grandchild agent's context [0, 0]: reveal sub_agent then deep_sub.
    expect(expansionKeysForContextPath(s.subworkflowContexts, [0, 0])).toEqual([
      contextKey([0]),
      contextKey([0, 0]),
    ]);
    // Target the intermediate subworkflow only: just its own context key.
    expect(expansionKeysForContextPath(s.subworkflowContexts, [0])).toEqual([contextKey([0])]);
  });

  it('emits BOTH the group key and the context key for a for_each iteration', () => {
    seedForEachSubworkflows(2);
    const s = useWorkflowStore.getState();
    expect(expansionKeysForContextPath(s.subworkflowContexts, [0])).toEqual([
      forEachGroupKey([], 'batch'),
      contextKey([0]),
    ]);
    expect(expansionKeysForContextPath(s.subworkflowContexts, [1])).toEqual([
      forEachGroupKey([], 'batch'),
      contextKey([1]),
    ]);
  });

  it('stops early when the path points past a materialized context', () => {
    seedNestedSubworkflows();
    const s = useWorkflowStore.getState();
    // [0, 5] — index 5 doesn't exist under sub_agent; only [0] resolves.
    expect(expansionKeysForContextPath(s.subworkflowContexts, [0, 5])).toEqual([contextKey([0])]);
  });

  it('produces keys that actually reveal a nested sequential agent', () => {
    seedNestedSubworkflows();
    const s = useWorkflowStore.getState();
    const keys = expansionKeysForContextPath(s.subworkflowContexts, [0, 0]);
    const { nodes } = buildGraphElements(rootBase(), [], new Set(keys));
    // The grandchild agent g1 renders only when both ancestors are expanded.
    expect(nodes.some((n) => n.id === nodeKey([0, 0], 'g1'))).toBe(true);
  });

  it('produces keys that actually reveal a for_each iteration agent', () => {
    seedForEachSubworkflows(2);
    const s = useWorkflowStore.getState();
    const keys = expansionKeysForContextPath(s.subworkflowContexts, [1]);
    const { nodes } = buildGraphElements(rootBase(), [], new Set(keys));
    // childA inside iteration batch[1] renders only with group + context keys.
    expect(nodes.some((n) => n.id === nodeKey([1], 'childA'))).toBe(true);
  });

  it('emits a for_each group key relative to its non-root parent path', () => {
    // root → sub_agent(seq, [0]) → inner_batch[0](for_each iter, [0,0]).
    seedSeqThenForEach();
    const s = useWorkflowStore.getState();
    const keys = expansionKeysForContextPath(s.subworkflowContexts, [0, 0]);
    // The group key must be namespaced to the parent context [0], NOT root —
    // this is the branch every root-level for_each test misses.
    expect(keys).toEqual([
      contextKey([0]),
      forEachGroupKey([0], 'inner_batch'),
      contextKey([0, 0]),
    ]);
    const { nodes } = buildGraphElements(rootBase(), [], new Set(keys));
    expect(nodes.some((n) => n.id === nodeKey([0, 0], 'gcA'))).toBe(true);
  });

  it('reveals a sequential subworkflow nested inside a for_each iteration', () => {
    // root → batch[0](for_each iter, [0]) → leaf_sub(seq, [0,0]).
    seedForEachThenSeq();
    const s = useWorkflowStore.getState();
    const keys = expansionKeysForContextPath(s.subworkflowContexts, [0, 0]);
    // The walk continues with a plain context key after the for_each ancestor.
    expect(keys).toEqual([
      forEachGroupKey([], 'batch'),
      contextKey([0]),
      contextKey([0, 0]),
    ]);
    const { nodes } = buildGraphElements(rootBase(), [], new Set(keys));
    expect(nodes.some((n) => n.id === nodeKey([0, 0], 'deepAgent'))).toBe(true);
  });
});

describe('bulk expand/collapse store actions', () => {
  it('unions keys on expand and removes them on collapse', () => {
    useWorkflowStore.getState().expandContexts(['0', '0.0']);
    expect(useWorkflowStore.getState().expandedContexts).toEqual(new Set(['0', '0.0']));

    // Union is idempotent — re-adding an existing key is a no-op.
    useWorkflowStore.getState().expandContexts(['0']);
    expect(useWorkflowStore.getState().expandedContexts).toEqual(new Set(['0', '0.0']));

    useWorkflowStore.getState().collapseContexts(['0']);
    expect(useWorkflowStore.getState().expandedContexts).toEqual(new Set(['0.0']));
  });

  it('collapse is scoped to the provided keys, preserving others', () => {
    useWorkflowStore.getState().expandContexts(['a', 'b', 'c']);
    useWorkflowStore.getState().collapseContexts(['b']);
    expect(useWorkflowStore.getState().expandedContexts).toEqual(new Set(['a', 'c']));
  });

  it('ignores empty key lists', () => {
    useWorkflowStore.getState().expandContexts(['x']);
    const before = useWorkflowStore.getState().expandedContexts;
    useWorkflowStore.getState().expandContexts([]);
    useWorkflowStore.getState().collapseContexts([]);
    // Same set reference is retained when nothing changes.
    expect(useWorkflowStore.getState().expandedContexts).toBe(before);
  });
});

describe('for_each slot/group key helpers', () => {
  it('parses for_each iteration slot keys and rejects sequential ones', () => {
    expect(parseForEachSlotKey('batch[0]')).toEqual({ group: 'batch', key: '0' });
    expect(parseForEachSlotKey('deep_dive_items[alpha]')).toEqual({
      group: 'deep_dive_items',
      key: 'alpha',
    });
    // A sequential subworkflow slot key equals the bare agent name.
    expect(parseForEachSlotKey('sub_agent')).toBeNull();
    // Leading bracket has no group name.
    expect(parseForEachSlotKey('[0]')).toBeNull();
  });

  it('builds group keys that are distinguishable from context keys', () => {
    expect(forEachGroupKey([], 'batch')).toBe('::batch');
    expect(forEachGroupKey([0, 1], 'batch')).toBe('0.1::batch');
    expect(isGroupExpansionKey(forEachGroupKey([0], 'batch'))).toBe(true);
    // Pure context keys never contain `::`, so they never look like group keys.
    expect(isGroupExpansionKey(contextKey([0, 2]))).toBe(false);
  });
});

describe('buildGraphElements — for_each-of-workflow inline expansion', () => {
  it('marks a started for_each-of-workflow group expandable but renders no members collapsed', () => {
    seedForEachSubworkflows(2);
    const { nodes } = buildGraphElements(rootBase(), [], new Set());

    const group = nodes.find((n) => n.id === nodeKey([], 'batch'));
    expect(group).toBeDefined();
    expect(group!.type).toBe('groupNode');
    expect(group!.data.type).toBe('for_each_group');
    expect(group!.data.canExpand).toBe(true);
    expect(group!.data.expanded).toBe(false);
    expect(group!.data.groupExpansionKey).toBe(forEachGroupKey([], 'batch'));

    // No iteration members while collapsed.
    expect(nodes.some((n) => n.id === nodeKey([], 'batch[0]'))).toBe(false);
  });

  it('is not expandable before any iteration has started', () => {
    // A for_each group declared but not yet fanned out (no child contexts).
    useWorkflowStore.getState().processEvent(
      event('workflow_started', {
        name: 'root',
        agents: [{ name: 'finder' }, { name: 'aggregator' }],
        routes: [
          { from: 'finder', to: 'batch' },
          { from: 'batch', to: 'aggregator' },
          { from: 'aggregator', to: '$end' },
        ],
        parallel_groups: [],
        for_each_groups: [{ name: 'batch' }],
        entry_point: 'finder',
      }),
    );
    const { nodes } = buildGraphElements(rootBase(), [], new Set());
    const group = nodes.find((n) => n.id === nodeKey([], 'batch'));
    expect(group!.data.canExpand).toBe(false);
    expect(group!.data.groupExpansionKey).toBeUndefined();
  });

  it('renders each iteration as a collapsed pill parented to the group container when expanded', () => {
    seedForEachSubworkflows(2);
    const expanded = new Set([forEachGroupKey([], 'batch')]);
    const { nodes } = buildGraphElements(rootBase(), [], expanded);

    const group = nodes.find((n) => n.id === nodeKey([], 'batch'));
    expect(group!.data.expanded).toBe(true);
    expect(typeof group!.style?.width).toBe('number');
    expect((group!.style!.width as number) > 0).toBe(true);
    expect((group!.style!.height as number) > 0).toBe(true);

    for (const key of ['batch[0]', 'batch[1]']) {
      const pill = nodes.find((n) => n.id === nodeKey([], key));
      expect(pill, key).toBeDefined();
      expect(pill!.type).toBe('workflowNode');
      expect(pill!.parentId).toBe(nodeKey([], 'batch'));
      expect(pill!.data.type).toBe('workflow');
      expect(pill!.data.isForEachIteration).toBe(true);
      expect(pill!.data.canExpand).toBe(true);
      expect(pill!.data.expanded).toBe(false);
    }
    // batch[0] is the parent's children[0], so its own context key is "0".
    const pill0 = nodes.find((n) => n.id === nodeKey([], 'batch[0]'))!;
    expect(pill0.data.childContextKey).toBe(contextKey([0]));
    expect(pill0.data.iterationContextPath).toEqual([0]);

    // Iteration inner DAGs stay hidden while the pills are collapsed.
    expect(nodes.some((n) => n.id === nodeKey([0], 'childA'))).toBe(false);
  });

  it('embeds an individual iteration inner DAG when that iteration is expanded', () => {
    seedForEachSubworkflows(2);
    const expanded = new Set([forEachGroupKey([], 'batch'), contextKey([0])]);
    const { nodes, edges } = buildGraphElements(rootBase(), [], expanded);

    const pill0 = nodes.find((n) => n.id === nodeKey([], 'batch[0]'))!;
    expect(pill0.data.expanded).toBe(true);
    expect((pill0.style!.width as number) > 0).toBe(true);

    // childA/childB render inside iteration 0, namespaced to its context [0]
    // and parented to the iteration pill.
    const childA = nodes.find((n) => n.id === nodeKey([0], 'childA'));
    expect(childA).toBeDefined();
    expect(childA!.parentId).toBe(nodeKey([], 'batch[0]'));
    expect(childA!.data.contextPath).toEqual([0]);
    const internal = edges.find(
      (e) => e.source === nodeKey([0], 'childA') && e.target === nodeKey([0], 'childB'),
    );
    expect(internal).toBeDefined();

    // The other iteration stays a collapsed pill (no inner nodes).
    expect(nodes.some((n) => n.id === nodeKey([1], 'childA'))).toBe(false);
  });

  it('collectExpandableContextKeys returns the group key, not per-iteration keys', () => {
    seedForEachSubworkflows(3);
    const s = useWorkflowStore.getState();
    expect(collectExpandableContextKeys(s.agents, s.subworkflowContexts, [])).toEqual([
      forEachGroupKey([], 'batch'),
    ]);
  });
});

describe('graph-layout parallel group node types', () => {
  // Requirement: Parallel group members must inherit their declared step type, not just 'agent' (Finding B).
  it('assigns correct React Flow node types to parallel group members based on declared type', () => {
    const { processEvent } = useWorkflowStore.getState();
    processEvent(event('workflow_started', {
      name: 'root',
      agents: [
        { name: 'mcp_member', type: 'mcp' },
        { name: 'script_member', type: 'script' }
      ],
      routes: [],
      parallel_groups: [{ name: 'pg1', agents: ['mcp_member', 'script_member'] }],
      for_each_groups: [],
      entry_point: 'pg1',
    }));

    const { nodes } = buildGraphElements(rootBase(), [], new Set());
    const mcpNode = nodes.find(n => n.id === nodeKey([], 'mcp_member'))!;
    const scriptNode = nodes.find(n => n.id === nodeKey([], 'script_member'))!;
    
    expect(mcpNode).toBeDefined();
    expect(mcpNode.type).toBe('mcpNode');
    expect(mcpNode.data.type).toBe('mcp');

    expect(scriptNode).toBeDefined();
    expect(scriptNode.type).toBe('scriptNode');
    expect(scriptNode.data.type).toBe('script');
  });
});

describe('buildGraphElements — continue-as-new routes (#669)', () => {
  it('draws a $continue route as a labelled restart edge into $start', () => {
    useWorkflowStore.getState().processEvent(
      event('workflow_started', {
        name: 'forever',
        agents: [{ name: 'worker' }, { name: 'judge' }],
        routes: [
          { from: 'worker', to: 'judge' },
          { from: 'judge', to: 'worker', when: 'retry' },
          { from: 'judge', to: '$continue', when: 'more' },
          { from: 'judge', to: '$end' },
        ],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'worker',
        generation: 1,
      }),
    );
    const { nodes, edges } = buildGraphElements(rootBase(), [], new Set());

    expect(nodes.some((n) => parseNodeKey(n.id).name === '$continue')).toBe(false);
    const fromJudge = edges.filter((e) => e.source === nodeKey([], 'judge'));
    const restart = fromJudge.filter((e) => (e.data as Record<string, unknown>).continuation === true);
    expect(restart).toHaveLength(1);
    expect(restart[0]!.target).toBe(nodeKey([], '$start'));
    expect(restart[0]!.data).toMatchObject({ when: 'more', routeTarget: '$continue' });

    const loopBack = fromJudge.find((e) => e.target === nodeKey([], 'worker'))!;
    const toEnd = fromJudge.find((e) => e.target === nodeKey([], '$end'))!;
    for (const plain of [loopBack, toEnd]) {
      expect((plain.data as Record<string, unknown>).continuation).toBeUndefined();
      expect(plain.id).not.toBe(restart[0]!.id);
    }
  });

  it('keeps the restart marker when duplicate $continue routes collapse', () => {
    useWorkflowStore.getState().processEvent(
      event('workflow_started', {
        name: 'forever',
        agents: [{ name: 'worker' }],
        routes: [
          { from: 'worker', to: '$continue', when: 'a' },
          { from: 'worker', to: '$continue' },
        ],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'worker',
      }),
    );
    const { edges } = buildGraphElements(rootBase(), [], new Set());
    const restart = edges.filter((e) => (e.data as Record<string, unknown>).continuation === true);
    expect(restart).toHaveLength(1);
    expect((restart[0]!.data as Record<string, unknown>).when).toBeUndefined();
  });
});

describe('buildGraphElements — decision steps', () => {
  function seedDecisionWorkflow(): void {
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('workflow_started', {
        name: 'triage',
        agents: [
          { name: 'triage', type: 'decision' },
          { name: 'fallback', type: 'agent' },
          { name: 'judge', type: 'decision' },
          { name: 'tag', type: 'set' },
        ],
        routes: [
          { from: 'triage', to: 'pg', when: '{{ output.ok }}' },
          { from: 'triage', to: 'fallback', when: '{{ not output.ok }}' },
          { from: 'fallback', to: '$end' },
          { from: 'pg', to: '$end' },
        ],
        parallel_groups: [{ name: 'pg', agents: ['judge', 'tag'] }],
        for_each_groups: [],
        entry_point: 'triage',
      }),
    );
  }

  it('keeps the decision type and renders it with the generic agent node', () => {
    seedDecisionWorkflow();
    const { nodes } = buildGraphElements(rootBase(), [], new Set());

    const triage = nodes.find((n) => n.id === nodeKey([], 'triage'));
    expect(triage).toBeDefined();
    expect(triage!.type).toBe('agentNode');
    expect(triage!.data.type).toBe('decision');
  });

  it('keeps both outgoing routes of a decision step', () => {
    seedDecisionWorkflow();
    const { edges } = buildGraphElements(rootBase(), [], new Set());

    const fromTriage = edges.filter((e) => e.source === nodeKey([], 'triage'));
    const targets = fromTriage.map((e) => parseNodeKey(e.target).name).sort();
    expect(targets).toEqual(['fallback', 'pg']);
  });

  it('places a decision member inside its parallel group', () => {
    seedDecisionWorkflow();
    const { nodes } = buildGraphElements(rootBase(), [], new Set());

    const judge = nodes.find((n) => parseNodeKey(n.id).name === 'judge');
    expect(judge).toBeDefined();
    expect(judge!.data.type).toBe('decision');
    expect(judge!.parentId).toBe(nodeKey([], 'pg'));
  });
});

describe('buildGraphElements — on_failure edges', () => {
  function seed(routes: Array<{ from: string; to: string; when?: string; on_failure?: boolean }>) {
    useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
    useWorkflowStore.getState().processEvent(
      event('workflow_started', {
        name: 'root',
        agents: [{ name: 'analyzer' }, { name: 'fallback' }, { name: 'report' }],
        routes,
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'analyzer',
      }),
    );
  }

  it('draws a failure-only destination and its labelled edge', () => {
    seed([
      { from: 'analyzer', to: 'report' },
      { from: 'fallback', to: 'report' },
      { from: 'report', to: '$end' },
      { from: 'analyzer', to: 'fallback', when: 'on_failure', on_failure: true },
    ]);
    const { nodes, edges } = buildGraphElements(rootBase(), [], new Set());

    expect(nodes.some((n) => n.id === nodeKey([], 'fallback'))).toBe(true);
    const failureEdge = edges.find(
      (e) => e.source === nodeKey([], 'analyzer') && e.target === nodeKey([], 'fallback'),
    );
    expect(failureEdge).toBeDefined();
    expect((failureEdge!.data as { when?: string }).when).toBe('on_failure');
  });

  it('collapses a success and a failure edge to the same destination like any duplicate pair', () => {
    seed([
      { from: 'analyzer', to: 'report', when: '{{ analyzer.output.ok }}' },
      { from: 'analyzer', to: 'report', when: 'on_failure', on_failure: true },
      { from: 'report', to: '$end' },
    ]);
    const { edges } = buildGraphElements(rootBase(), [], new Set());

    const pair = edges.filter(
      (e) => e.source === nodeKey([], 'analyzer') && e.target === nodeKey([], 'report'),
    );
    expect(pair).toHaveLength(1);
    // Differing labels are cleared rather than implying only one applies.
    expect((pair[0]!.data as { when?: string }).when).toBeUndefined();
  });
});
