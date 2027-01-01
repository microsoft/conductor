import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { applyRevealTarget, revealAndCenter } from './reveal-node';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';
import { nodeKey } from '@/lib/node-id';

function event(type: WorkflowEvent['type'], data: Record<string, unknown>): WorkflowEvent {
  return { type, timestamp: 1, data };
}

beforeEach(() => {
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
});

afterEach(() => {
  vi.unstubAllGlobals();
});

describe('applyRevealTarget', () => {
  it('expands a nested gate path and selects its namespaced node at the root frame', () => {
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('workflow_started', {
        name: 'root',
        agents: [{ name: 'child', type: 'workflow' }],
        routes: [],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'child',
      }),
    );
    processEvent(
      event('subworkflow_started', {
        agent_name: 'child',
        workflow: 'child.yaml',
        slot_key: 'child',
        parent_path: [],
      }),
    );
    processEvent(
      event('workflow_started', {
        name: 'child',
        agents: [{ name: 'nested', type: 'workflow' }],
        routes: [],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'nested',
        subworkflow_path: ['child'],
      }),
    );
    processEvent(
      event('subworkflow_started', {
        agent_name: 'nested',
        workflow: 'nested.yaml',
        slot_key: 'nested',
        parent_path: ['child'],
      }),
    );
    processEvent(
      event('workflow_started', {
        name: 'nested',
        agents: [{ name: 'approval', type: 'human_gate' }],
        routes: [],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'approval',
        subworkflow_path: ['child', 'nested'],
      }),
    );

    const targetId = nodeKey([0, 0], 'approval');
    useWorkflowStore.setState({ viewContextPath: [0, 0] });
    expect(useWorkflowStore.getState().expandedContexts).toEqual(new Set());
    const expansionKeys = applyRevealTarget({
      contextPath: [0, 0],
      selectedNodeId: targetId,
      centerNodeId: targetId,
    });

    const state = useWorkflowStore.getState();
    expect(expansionKeys).toEqual(['0', '0.0']);
    expect(state.expandedContexts).toEqual(new Set(['0', '0.0']));
    expect(state.viewContextPath).toEqual([]);
    expect(state.selectedNode).toBe(targetId);
  });

  it('gives repeated reveal requests distinct ids', () => {
    const target = {
      contextPath: [],
      selectedNodeId: nodeKey([], 'approval'),
      centerNodeId: nodeKey([], 'approval'),
    };
    const { requestNodeReveal } = useWorkflowStore.getState();

    requestNodeReveal(target);
    const firstId = useWorkflowStore.getState().revealRequest?.id;
    requestNodeReveal(target);
    const secondId = useWorkflowStore.getState().revealRequest?.id;

    expect(firstId).toBe(1);
    expect(secondId).toBe(2);
  });

  it('cancels an in-progress measurement before a newer reveal is applied', () => {
    const frames = new Map<number, FrameRequestCallback>();
    let nextFrame = 1;
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
      const id = nextFrame++;
      frames.set(id, callback);
      return id;
    });
    vi.stubGlobal('cancelAnimationFrame', (id: number) => {
      frames.delete(id);
    });

    const fitView = vi.fn();
    const first = {
      contextPath: [],
      selectedNodeId: nodeKey([], 'first'),
      centerNodeId: nodeKey([], 'first'),
    };
    const second = {
      contextPath: [],
      selectedNodeId: nodeKey([], 'second'),
      centerNodeId: nodeKey([], 'second'),
    };
    const cancelFirst = revealAndCenter(first, {
      fitView,
      getInternalNode: () => ({ measured: { width: 100, height: 40 } }),
    });
    cancelFirst();
    revealAndCenter(second, {
      fitView,
      getInternalNode: () => ({ measured: { width: 100, height: 40 } }),
    });

    const pendingFrame = [...frames.values()][0]!;
    pendingFrame(0);

    expect(fitView).toHaveBeenCalledTimes(1);
    expect(fitView.mock.calls[0]?.[0]).toMatchObject({
      nodes: [{ id: nodeKey([], 'second') }],
    });
    expect(useWorkflowStore.getState().selectedNode).toBe(nodeKey([], 'second'));
  });
});
