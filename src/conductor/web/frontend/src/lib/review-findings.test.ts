import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it } from 'vitest';
import { PendingDecisionsPanel } from '@/components/layout/PendingDecisionsPanel';
import { buildGraphElements, collectExpandableContextKeys } from '@/components/graph/graph-layout';
import { contextKey, forEachGroupKey, nodeKey } from '@/lib/node-id';
import { pendingDecisions } from '@/lib/pending-decisions';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';

function event(type: WorkflowEvent['type'], data: Record<string, unknown>): WorkflowEvent {
  return { type, timestamp: 1, data };
}

function start(agents: Array<{ name: string; type?: string }>, groups: string[] = []) {
  useWorkflowStore.getState().processEvent(event('workflow_started', {
    name: 'root', agents, routes: [], parallel_groups: [],
    for_each_groups: groups.map((name) => ({ name })), entry_point: agents[0]?.name,
  }));
}

function child(agent: string, slot: string, parent: string[] = [], agents: Array<{ name: string; type?: string }> = []) {
  useWorkflowStore.getState().processEvent(event('subworkflow_started', {
    agent_name: agent, slot_key: slot, workflow: `${slot}.yaml`, parent_path: parent,
    ...(slot.includes('[') ? { item_key: slot.slice(slot.indexOf('[') + 1, -1) } : {}),
  }));
  if (agents.length) {
    useWorkflowStore.getState().processEvent(event('workflow_started', {
      name: slot, agents, routes: [], parallel_groups: [], for_each_groups: [],
      entry_point: agents[0]?.name, subworkflow_path: [...parent, slot],
    }));
  }
}

const snapshot = useWorkflowStore.getInitialState();
const pristine = { ...snapshot };

function panel() {
  Object.assign(snapshot, useWorkflowStore.getState());
  return renderToStaticMarkup(createElement(PendingDecisionsPanel));
}

beforeEach(() => useWorkflowStore.setState(useWorkflowStore.getInitialState(), true));
afterEach(() => Object.assign(snapshot, pristine));

describe('pending decisions maintainer regressions', () => {
  it('visits only the newest sibling slot after resume and still visits distinct iterations', () => {
    useWorkflowStore.getState().replayState([
      event('workflow_started', { name: 'root', agents: [{ name: 'child', type: 'workflow' }], for_each_groups: [{ name: 'each' }], entry_point: 'child' }),
      event('subworkflow_started', { agent_name: 'child', slot_key: 'child', workflow: 'child.yaml', parent_path: [] }),
      event('workflow_started', { name: 'child', agents: [{ name: 'gate', type: 'human_gate' }], entry_point: 'gate', subworkflow_path: ['child'] }),
      event('gate_presented', { agent_name: 'gate', prompt: 'Abandoned', subworkflow_path: ['child'] }),
    ]);
    expect(pendingDecisions(useWorkflowStore.getState()).map((d) => d.prompt)).toEqual(['Abandoned']);
    child('child', 'child', [], [{ name: 'gate', type: 'human_gate' }]);
    useWorkflowStore.getState().processEvent(event('gate_presented', {
      agent_name: 'gate', prompt: 'Current', subworkflow_path: ['child'],
    }));
    expect(pendingDecisions(useWorkflowStore.getState()).map((d) => d.prompt)).toEqual(['Current']);
    useWorkflowStore.getState().processEvent(event('gate_resolved', {
      agent_name: 'gate', subworkflow_path: ['child'],
    }));
    expect(pendingDecisions(useWorkflowStore.getState())).toEqual([]);

    child('each', 'each[first]', [], [{ name: 'gate', type: 'human_gate' }]);
    child('each', 'each[second]', [], [{ name: 'gate', type: 'human_gate' }]);
    for (const slot of ['each[first]', 'each[second]']) {
      useWorkflowStore.getState().processEvent(event('gate_presented', {
        agent_name: 'gate', prompt: slot, subworkflow_path: [slot],
      }));
    }
    expect(pendingDecisions(useWorkflowStore.getState()).map((d) => d.prompt)).toEqual([
      'each[first]', 'each[second]',
    ]);
  });

  it('restores declared node types on re-entry in the owning context and honors event fallbacks', () => {
    start([{ name: 'child', type: 'workflow' }, { name: 'gate', type: 'questions' }]);
    child('child', 'child', [], [{ name: 'gate', type: 'human_gate' }]);
    const send = useWorkflowStore.getState().processEvent;
    send(event('questions_presented', { agent_name: 'gate', total: 1, subworkflow_path: ['child'] }));
    send(event('agent_started', { agent_name: 'gate', agent_type: 'questions', subworkflow_path: ['child'] }));
    expect(useWorkflowStore.getState().subworkflowContexts[0]?.nodes.gate?.type).toBe('human_gate');
    send(event('gate_presented', { agent_name: 'gate', prompt: 'Now human', step_type: 'human_gate', subworkflow_path: ['child'] }));
    send(event('gate_resolved', { agent_name: 'gate', step_type: 'human_gate', subworkflow_path: ['child'] }));
    expect(pendingDecisions(useWorkflowStore.getState())).toEqual([]);
    send(event('agent_started', { agent_name: 'gate', agent_type: 'human_gate' }));
    expect(useWorkflowStore.getState().nodes.gate?.type).toBe('questions');
    send(event('agent_started', { agent_name: 'gate', agent_type: 'human_gate', subworkflow_path: ['child'] }));
    send(event('agent_started', { agent_name: 'undeclared', agent_type: 'questions' }));
    expect(useWorkflowStore.getState().nodes.undeclared?.type).toBe('questions');
    send(event('gate_presented', { agent_name: 'undeclared', step_type: 'human_gate' }));
    expect(useWorkflowStore.getState().nodes.undeclared?.type).toBe('human_gate');
    send(event('gate_presented', { agent_name: 'undeclared', step_type: 'questions' }));
    expect(useWorkflowStore.getState().nodes.undeclared?.type).toBe('questions');
    send(event('gate_presented', { agent_name: 'legacy', prompt: 'Old' }));
    expect(useWorkflowStore.getState().nodes.legacy?.type).toBe('human_gate');
  });

  it('offers and expands a group-only child topology, including for_each iterations', () => {
    start([{ name: 'child', type: 'workflow' }], ['each']);
    child('child', 'child');
    child('each', 'each[x]');
    const group = { name: 'parallel', agents: ['gate'] };
    for (const [path, slot] of [[['child'], 'child'], [['each[x]'], 'each[x]']] as const) {
      useWorkflowStore.getState().processEvent(event('workflow_started', {
        name: slot, agents: [], routes: [], parallel_groups: [group], for_each_groups: [],
        entry_point: 'parallel', subworkflow_path: path,
      }));
    }
    const state = useWorkflowStore.getState();
    const keys = collectExpandableContextKeys(state.agents, state.subworkflowContexts, []);
    expect(keys).toContain(contextKey([0]));
    expect(keys).toContain(forEachGroupKey([], 'each'));
    const graph = buildGraphElements({ ...state, parentAgent: null, children: state.subworkflowContexts }, [], new Set(keys.concat(contextKey([1]))));
    expect(graph.nodes.find((n) => n.id === nodeKey([], 'child'))?.data.canExpand).toBe(true);
    expect(graph.nodes.find((n) => n.id === nodeKey([0], 'parallel'))?.data.type).toBe('parallel_group');
    expect(graph.nodes.find((n) => n.id === nodeKey([], 'each[x]'))?.data.canExpand).toBe(true);
    expect(graph.nodes.find((n) => n.id === nodeKey([1], 'parallel'))?.data.type).toBe('parallel_group');
  });

  it('does not list paused gates and routes nested pause/resume to their owning context', () => {
    start([{ name: 'child', type: 'workflow' }, { name: 'gate', type: 'human_gate' }]);
    child('child', 'child', [], [{ name: 'gate', type: 'human_gate' }]);
    const send = useWorkflowStore.getState().processEvent;
    send(event('gate_presented', { agent_name: 'gate', prompt: 'Nested', subworkflow_path: ['child'] }));
    send(event('agent_paused', { agent_name: 'gate', subworkflow_path: ['child'] }));
    expect(pendingDecisions(useWorkflowStore.getState())).toEqual([]);
    expect(useWorkflowStore.getState().nodes.gate?.status).toBe('pending');
    expect(useWorkflowStore.getState().subworkflowContexts[0]?.nodes.gate?.status).toBe('waiting');
    send(event('agent_resumed', { agent_name: 'gate', subworkflow_path: ['child'] }));
    expect(useWorkflowStore.getState().subworkflowContexts[0]?.nodes.gate?.status).toBe('running');
    send(event('agent_paused', { agent_name: 'gate' }));
    expect(pendingDecisions(useWorkflowStore.getState())).toEqual([]);
    send(event('agent_started', { agent_name: 'gate' }));
    send(event('gate_presented', { agent_name: 'gate', prompt: 'Root' }));
    expect(pendingDecisions(useWorkflowStore.getState()).map((d) => d.prompt)).toEqual(['Root']);
    send(event('agent_paused', { agent_name: 'gate' }));
    send(event('questions_presented', { agent_name: 'gate', total: 1 }));
    expect(pendingDecisions(useWorkflowStore.getState())).toHaveLength(1);
    send(event('agent_resumed', { agent_name: 'gate' }));
    expect(useWorkflowStore.getState().nodes.gate?.status).toBe('running');
  });

  it('only marks pending nodes when explicitly typed and preserves human gate resolution', () => {
    start([{ name: 'gate', type: 'questions' }]);
    const send = useWorkflowStore.getState().processEvent;
    send(event('questions_presented', { agent_name: 'gate', total: 1 }));
    send(event('agent_started', { agent_name: 'gate', iteration: 2 }));
    send(event('gate_presented', { agent_name: 'gate', prompt: 'Human', step_type: 'human_gate' }));
    send(event('gate_resolved', { agent_name: 'gate', step_type: 'human_gate' }));
    expect(pendingDecisions(useWorkflowStore.getState())).toEqual([]);
    send(event('gate_presented', { agent_name: 'gate', step_type: 'questions' }));
    send(event('gate_resolved', { agent_name: 'gate', step_type: 'questions' }));
    expect(pendingDecisions(useWorkflowStore.getState())).toHaveLength(1);
    send(event('questions_completed', { agent_name: 'gate', outcome: 'completed', answered_count: 1, skipped_count: 0 }));
    expect(pendingDecisions(useWorkflowStore.getState())).toEqual([]);
  });

  it('describes live and replay countdowns through the row button', () => {
    start([{ name: 'gate', type: 'human_gate' }]);
    useWorkflowStore.getState().processEvent(event('gate_presented', {
      agent_name: 'gate', prompt: 'Decide', deadline: Math.floor(Date.now() / 1000) + 120,
    }));
    const live = panel();
    expect(live).toMatch(/aria-describedby="pending-decision-deadline-[^"]+" aria-label/);
    expect(live).toMatch(/id="pending-decision-deadline-[^"]+"[^>]*aria-label="Time remaining:/);
    useWorkflowStore.getState().setReplayMode([
      event('workflow_started', { name: 'root', agents: [{ name: 'gate', type: 'human_gate' }], entry_point: 'gate' }),
      event('gate_presented', { agent_name: 'gate', prompt: 'Decide', deadline: 2_000_000_000 }),
    ]);
    useWorkflowStore.getState().setReplayPosition(2);
    const replay = panel();
    expect(replay).toMatch(/aria-describedby="pending-decision-deadline-[^"]+" aria-label/);
    expect(replay).toMatch(/id="pending-decision-deadline-[^"]+"[^>]*>Times out at/);
  });

  it('ignores malformed numeric prompts without dropping the decision', () => {
    start([{ name: 'gate', type: 'human_gate' }, { name: 'questions', type: 'questions' }]);
    const send = useWorkflowStore.getState().processEvent;
    send(event('gate_presented', { agent_name: 'gate', prompt: 123 }));
    send(event('questions_presented', { agent_name: 'questions', prompt: 456, total: 1 }));
    expect(pendingDecisions(useWorkflowStore.getState()).map((d) => d.prompt)).toEqual(['', '']);
    expect(panel()).toContain('Waiting for a decision');
    send(event('questions_presented', { agent_name: 'questions', prompt: 'Valid', total: 1 }));
    send(event('questions_presented', { agent_name: 'questions', total: 1 }));
    expect(useWorkflowStore.getState().nodes.questions?.prompt).toBe('Valid');
    send(event('questions_presented', { agent_name: 'questions', prompt: 456, total: 1 }));
    expect(useWorkflowStore.getState().nodes.questions?.prompt).toBeUndefined();
  });
});
