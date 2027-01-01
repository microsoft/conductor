import { beforeEach, describe, expect, it } from 'vitest';
import { firstPromptLine, pendingDecisions, PENDING_PROMPT_MAX_LENGTH } from './pending-decisions';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';
import { nodeKey } from '@/lib/node-id';

function event(
  type: WorkflowEvent['type'],
  data: Record<string, unknown>,
  timestamp = 1,
): WorkflowEvent {
  return { type, timestamp, data };
}

function startRoot(
  agents: Array<{ name: string; type?: string }>,
  forEachGroups: Array<{ name: string }> = [],
): void {
  useWorkflowStore.getState().processEvent(
    event('workflow_started', {
      name: 'root',
      agents,
      routes: [],
      parallel_groups: [],
      for_each_groups: forEachGroups,
      entry_point: agents[0]?.name ?? '',
    }),
  );
}

function startChild(
  agentName: string,
  slotKey: string,
  parentPath: string[],
  agents: Array<{ name: string; type?: string }>,
): void {
  const { processEvent } = useWorkflowStore.getState();
  processEvent(
    event('subworkflow_started', {
      agent_name: agentName,
      slot_key: slotKey,
      workflow: `${slotKey}.yaml`,
      parent_path: parentPath,
      ...(slotKey.includes('[') ? { item_key: slotKey.slice(slotKey.indexOf('[') + 1, -1) } : {}),
    }),
  );
  processEvent(
    event('workflow_started', {
      name: slotKey,
      agents,
      routes: [],
      parallel_groups: [],
      for_each_groups: [],
      entry_point: agents[0]?.name ?? '',
      subworkflow_path: [...parentPath, slotKey],
    }),
  );
}

function decisions() {
  const state = useWorkflowStore.getState();
  return pendingDecisions(state);
}

beforeEach(() => {
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
});

describe('pendingDecisions', () => {
  it('finds a root human gate with a root node id and no path', () => {
    startRoot([{ name: 'approval', type: 'human_gate' }]);
    useWorkflowStore.getState().processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: 'Approve this release?',
        prompt_id: 'approval:1',
      }),
    );

    expect(decisions()).toMatchObject([
      {
        id: nodeKey([], 'approval'),
        nodeName: 'approval',
        path: '',
        prompt: 'Approve this release?',
      },
    ]);
  });

  it('finds a gate three levels deep in workflow order with its slot path', () => {
    startRoot([{ name: 'outer', type: 'workflow' }]);
    startChild('outer', 'outer', [], [{ name: 'middle', type: 'workflow' }]);
    startChild('middle', 'middle', ['outer'], [{ name: 'inner', type: 'workflow' }]);
    startChild('inner', 'inner', ['outer', 'middle'], [
      { name: 'approval', type: 'human_gate' },
    ]);
    useWorkflowStore.getState().processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: '\n\n**Approve** the [release](https://example.test)?\nDetails follow.',
        subworkflow_path: ['outer', 'middle', 'inner'],
      }),
    );

    expect(decisions()).toEqual([
      {
        id: nodeKey([0, 0, 0], 'approval'),
        nodeName: 'approval',
        contextPath: [0, 0, 0],
        path: 'outer / middle / inner',
        prompt: 'Approve the release?',
        deadline: null,
      },
    ]);
  });

  it('returns the same gate separately for two running for_each iterations', () => {
    startRoot(
      [{ name: 'review_each', type: 'workflow' }],
      [{ name: 'review_each' }],
    );
    startChild('review_each', 'review_each[first]', [], [
      { name: 'approval', type: 'human_gate' },
    ]);
    startChild('review_each', 'review_each[second]', [], [
      { name: 'approval', type: 'human_gate' },
    ]);
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: 'First item?',
        subworkflow_path: ['review_each[first]'],
      }),
    );
    processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: 'Second item?',
        subworkflow_path: ['review_each[second]'],
      }),
    );

    expect(decisions().map((decision) => decision.id)).toEqual([
      nodeKey([0], 'approval'),
      nodeKey([1], 'approval'),
    ]);
    expect(decisions().map((decision) => decision.path)).toEqual([
      'review_each[first]',
      'review_each[second]',
    ]);
  });

  it('keeps a questions step pending across questions and clears on completion', () => {
    startRoot([{ name: 'survey', type: 'questions' }]);
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('questions_presented', {
        agent_name: 'survey',
        total: 2,
        prompt: 'Tell us what you need.',
      }),
    );
    expect(decisions()).toHaveLength(1);

    processEvent(
      event('gate_presented', {
        agent_name: 'survey',
        step_type: 'questions',
        prompt: 'First question?',
        prompt_id: 'survey:1',
      }),
    );
    processEvent(
      event('gate_resolved', {
        agent_name: 'survey',
        step_type: 'questions',
        prompt_id: 'survey:1',
      }),
    );
    processEvent(
      event('questions_answered', {
        agent_name: 'survey',
        question_id: 'q1',
        cursor: 0,
        total: 2,
        source: 'free_text',
        skipped: false,
      }),
    );
    expect(decisions()).toHaveLength(1);
    expect(decisions()[0]?.prompt).toBe('First question?');

    processEvent(
      event('questions_completed', {
        agent_name: 'survey',
        outcome: 'completed',
        answered_count: 2,
        skipped_count: 0,
      }),
    );
    expect(decisions()).toEqual([]);
  });

  it('clears a resolved gate and presents it again on a loop re-entry', () => {
    startRoot([{ name: 'approval', type: 'human_gate' }]);
    const { processEvent } = useWorkflowStore.getState();
    processEvent(event('gate_presented', { agent_name: 'approval', prompt: 'First pass?' }));
    processEvent(event('gate_resolved', { agent_name: 'approval', selected_option: 'yes' }));
    expect(decisions()).toEqual([]);

    processEvent(event('agent_started', { agent_name: 'approval', iteration: 2 }));
    expect(decisions()).toEqual([]);
    processEvent(event('gate_presented', { agent_name: 'approval', prompt: 'Second pass?' }));
    expect(decisions()).toHaveLength(1);
    expect(decisions()[0]?.prompt).toBe('Second pass?');
  });

  it('excludes paused agents, iteration-limit prompts, dialogs, and non-running contexts', () => {
    startRoot([{ name: 'worker', type: 'agent' }]);
    const { processEvent } = useWorkflowStore.getState();
    processEvent(event('agent_paused', { agent_name: 'worker' }));
    processEvent(
      event('iteration_limit_reached', {
        agent_name: 'worker',
        gate_id: 'limit-1',
        current_iteration: 3,
        max_iterations: 3,
        skip_gates: false,
      }),
    );
    processEvent(event('dialog_started', { agent_name: 'worker', dialog_id: 'dialog-1' }));
    expect(decisions()).toEqual([]);

    startChild('child', 'child', [], [{ name: 'approval', type: 'human_gate' }]);
    processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: 'Stale',
        subworkflow_path: ['child'],
      }),
    );
    processEvent(event('workflow_completed', { subworkflow_path: ['child'] }));
    expect(decisions()).toEqual([]);
  });

  it.each(['workflow_completed', 'workflow_failed'] as const)(
    'excludes waiting nodes when the root run has %s',
    (terminalEvent) => {
      startRoot([{ name: 'approval', type: 'human_gate' }]);
      useWorkflowStore.getState().processEvent(
        event('gate_presented', { agent_name: 'approval', prompt: 'Approve?' }),
      );
      useWorkflowStore.getState().processEvent(event(terminalEvent, {}));
      expect(decisions()).toEqual([]);
    },
  );

  it('derives replay decisions at the scrubbed position', () => {
    const events = [
      event('workflow_started', {
        name: 'root',
        agents: [{ name: 'approval', type: 'human_gate' }],
        routes: [],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'approval',
      }),
      event('gate_presented', { agent_name: 'approval', prompt: 'Approve?' }),
      event('gate_resolved', { agent_name: 'approval', selected_option: 'yes' }),
    ];
    const store = useWorkflowStore.getState();
    store.setReplayMode(events);
    expect(decisions()).toEqual([]);

    store.setReplayPosition(2);
    expect(decisions()).toHaveLength(1);

    store.setReplayPosition(3);
    expect(decisions()).toEqual([]);
  });

  it('infers gate types for events that arrive before a declared nested node', () => {
    startRoot([{ name: 'child', type: 'workflow' }]);
    const { processEvent } = useWorkflowStore.getState();
    processEvent(
      event('subworkflow_started', {
        agent_name: 'child',
        slot_key: 'child',
        workflow: 'child.yaml',
        parent_path: [],
      }),
    );
    processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: 'Approve?',
        subworkflow_path: ['child'],
      }),
    );
    expect(useWorkflowStore.getState().subworkflowContexts[0]?.nodes.approval?.type).toBe(
      'human_gate',
    );

    processEvent(
      event('workflow_started', {
        name: 'child',
        agents: [{ name: 'approval', type: 'human_gate' }],
        routes: [],
        parallel_groups: [],
        for_each_groups: [],
        entry_point: 'approval',
        subworkflow_path: ['child'],
      }),
    );
    expect(decisions()).toHaveLength(1);
  });

  it('truncates a plain-text prompt preview and preserves deadlines', () => {
    startRoot([{ name: 'approval', type: 'human_gate' }]);
    useWorkflowStore.getState().processEvent(
      event('gate_presented', {
        agent_name: 'approval',
        prompt: `\n  # ${'Approve '.repeat(30)}`,
        deadline: 2_000_000_000,
      }),
    );

    const decision = decisions()[0]!;
    expect(decision.prompt).toHaveLength(PENDING_PROMPT_MAX_LENGTH);
    expect(decision.prompt.endsWith('…')).toBe(true);
    expect(decision.deadline).toBe(2_000_000_000);
  });
});

describe('pending decisions panel preference', () => {
  it('stays collapsed for the page session when a later decision arrives', () => {
    startRoot([
      { name: 'first', type: 'human_gate' },
      { name: 'second', type: 'human_gate' },
    ]);
    const { processEvent, setPendingPanelCollapsed } = useWorkflowStore.getState();
    processEvent(event('gate_presented', { agent_name: 'first', prompt: 'First?' }));
    setPendingPanelCollapsed(true);
    processEvent(event('gate_resolved', { agent_name: 'first' }));
    processEvent(event('gate_presented', { agent_name: 'second', prompt: 'Second?' }));

    expect(decisions()).toHaveLength(1);
    expect(useWorkflowStore.getState().pendingPanelCollapsed).toBe(true);
  });
});

describe('firstPromptLine', () => {
  it.each([
    ['Merge release_v2_final into <branch>?', 'Merge release_v2_final into <branch>?'],
    ['Delete *.ts files? 2 * 3 * 4', 'Delete *.ts files? 2 * 3 * 4'],
    ['## **Approve** _this_ `npm_token` ~~old~~ change', 'Approve this npm_token old change'],
  ])('removes formatting but keeps literal characters: %s', (prompt, expected) => {
    expect(firstPromptLine(prompt)).toBe(expected);
  });
});
