import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { NodeData } from '@/stores/workflow-store';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';
import { GateDetail } from './GateDetail';
import { QuestionsDetail } from './QuestionsDetail';

const NOW = 1_700_000_000; // Unix seconds

function gate(overrides: Partial<NodeData> = {}): NodeData {
  return {
    name: 'review',
    type: 'human_gate',
    status: 'waiting',
    prompt: 'Approve the release?',
    options: ['approve', 'changes'],
    option_details: [
      { label: 'Approve', value: 'approve', route: 'ship' },
      { label: 'Request changes', value: 'changes', route: '$end', prompt_for: 'feedback' },
    ],
    gate_prompt_id: 'review:1',
    gate_deadline: NOW + 245,
    gate_timeout: { choose: 'changes', description: 'selects "Request changes"' },
    activity: [],
    ...overrides,
  } as unknown as NodeData;
}

function render(node: NodeData, component = GateDetail): string {
  return renderToStaticMarkup(createElement(component, { node }));
}

// Server rendering reads zustand's *initial* snapshot, so tests patch that
// object (and restore it afterwards) instead of calling setState.
const initialSnapshot = useWorkflowStore.getInitialState() as unknown as Record<string, unknown>;
const pristine = { ...initialSnapshot };

function setRenderState(partial: Record<string, unknown>) {
  Object.assign(initialSnapshot, partial);
}

beforeEach(() => {
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
  setRenderState({ wsStatus: 'connected' });
  vi.useFakeTimers();
  vi.setSystemTime(NOW * 1000);
});

afterEach(() => {
  for (const key of Object.keys(initialSnapshot)) delete initialSnapshot[key];
  Object.assign(initialSnapshot, pristine);
  vi.useRealTimers();
});

describe('GateDetail — timed gates (issue #700)', () => {
  it('shows a countdown, the fallback and the submit-before-deadline warning', () => {
    const html = render(gate());

    expect(html).toContain('Times out in 4m 05s');
    expect(html).toContain('selects &quot;Request changes&quot;');
    expect(html).toContain('Only a fully submitted answer counts');
    expect(html).toContain('does not extend the deadline');
  });

  it('does not infer a fallback while a human resolution publication is delayed', () => {
    const { processEvent } = useWorkflowStore.getState();
    processEvent({
      type: 'gate_presented',
      timestamp: NOW - 10,
      data: { agent_name: 'review', prompt_id: 'review:1', deadline: NOW - 5 },
    });
    const html = render(useWorkflowStore.getState().nodes.review!);

    expect(html).toContain('Deadline passed — recorded resolution pending');
    expect(html).not.toContain('waiting for the engine to apply the fallback');
    expect(html).not.toContain('Resolved automatically');

    processEvent({
      type: 'gate_resolved',
      timestamp: NOW,
      data: {
        agent_name: 'review',
        prompt_id: 'review:1',
        resolved_by: 'web',
        selected_option: 'approve',
      },
    });
    const resolved = useWorkflowStore.getState().nodes.review!;
    expect(render(resolved)).toContain('Decision Completed');
    expect(render(resolved)).not.toContain('timed out');
  });

  it('renders no countdown for an untimed gate', () => {
    const html = render(gate({ gate_deadline: null, gate_timeout: null }));

    expect(html).not.toContain('data-testid="gate-deadline"');
    expect(html).toContain('Select an option to continue the workflow');
  });

  it('renders a timeout resolution distinctly from a human decision', () => {
    const timedOut = render(
      gate({ status: 'completed', selected_option: 'changes', resolved_by: 'timeout' }),
    );
    const human = render(gate({ status: 'completed', selected_option: 'approve', resolved_by: 'web' }));

    expect(timedOut).toContain('Resolved automatically — timed out');
    expect(timedOut).not.toContain('Decision Completed');
    expect(human).toContain('Decision Completed');
    expect(human).not.toContain('timed out');
  });

  it('shows a refused submission for this prompt only', () => {
    setRenderState({
      gateSubmissionError: {
        agent_name: 'review',
        prompt_id: 'review:1',
        error: 'The gate timed out before the response arrived.',
      },
    });
    expect(render(gate())).toContain('Your response was not accepted');

    setRenderState({
      gateSubmissionError: { agent_name: 'review', prompt_id: 'review:0', error: 'old' },
    });
    expect(render(gate())).not.toContain('Your response was not accepted');
  });

  it.each([NOW + 245, NOW - 245])(
    'is non-interactive in replay mode and shows a static deadline (%s)',
    (deadline) => {
      setRenderState({ replayMode: true });

      const html = render(gate({ gate_deadline: deadline }));

      expect(html).toContain('Replay — this gate cannot be answered here');
      expect(html).not.toContain('Select an option to continue the workflow');
      expect(html).toContain('Times out at');
      expect(html).not.toContain('Times out in');
      expect(html).not.toContain('Deadline passed');
      expect(html).not.toContain('recorded resolution pending');
    },
  );
});

describe('checkpoint completion provenance', () => {
  it.each([
    ['human_gate', 'timeout'],
    ['human_gate', 'human'],
    ['questions', 'timeout'],
    ['questions', 'human'],
  ] as const)('renders synthetic %s completion resolved by %s', (type, resolvedBy) => {
    const output = type === 'human_gate'
      ? { selected_option: 'changes', resolved_by: resolvedBy }
      : { outcome: 'completed', answered_count: 2, skipped_count: 0, resolved_by: resolvedBy };
    const events: WorkflowEvent[] = [
      {
        type: 'workflow_started',
        timestamp: NOW,
        data: {
          name: 'root',
          agents: [{ name: 'review', type }],
          routes: [],
          parallel_groups: [],
          for_each_groups: [],
          entry_point: 'review',
        },
      },
      {
        type: 'agent_started',
        timestamp: NOW,
        data: { agent_name: 'review', iteration: 1, agent_type: type, synthetic: true },
      },
      {
        type: 'agent_completed',
        timestamp: NOW,
        data: {
          agent_name: 'review',
          elapsed: 0,
          model: '',
          tokens: 0,
          input_tokens: 0,
          output_tokens: 0,
          cost_usd: 0,
          output,
          output_keys: Object.keys(output),
          synthetic: true,
          resolved_by: resolvedBy,
        },
      },
    ];
    useWorkflowStore.getState().replayState(events);

    const node = useWorkflowStore.getState().nodes.review!;
    expect(node.status).toBe('completed');
    expect(node.completion_resolved_by).toBe(resolvedBy);
    expect(node.resolved_by).toBeUndefined();
    expect(useWorkflowStore.getState().agentsCompleted).toBe(1);
    const html = render(node, type === 'questions' ? QuestionsDetail : GateDetail);
    if (resolvedBy === 'timeout') {
      expect(html).toContain(type === 'questions'
        ? 'remaining questions were completed automatically'
        : 'Resolved automatically — timed out');
    } else {
      expect(html).toContain(type === 'questions' ? 'Questions Completed' : 'Decision Completed');
      expect(html).not.toContain('timed out');
      expect(html).toContain('human');
    }
  });
});

describe('QuestionsDetail — timed steps (issue #700)', () => {
  it('reuses the waiting countdown', () => {
    const html = render(gate({ name: 'ask', type: 'questions', questions_total: 2 }), QuestionsDetail);

    expect(html).toContain('Times out in 4m 05s');
  });

  it('explains that remaining questions were completed automatically', () => {
    const html = render(
      gate({
        name: 'ask',
        type: 'questions',
        status: 'completed',
        questions_outcome: 'completed',
        questions_answered_count: 2,
        questions_skipped_count: 0,
        resolved_by: 'timeout',
        gate_timeout: { choose: 'recommended' },
      }),
      QuestionsDetail,
    );

    expect(html).toContain('remaining questions were completed automatically');
    expect(html).toContain('with their defaults');
    expect(html).toContain('earlier answers were kept');
  });
});
