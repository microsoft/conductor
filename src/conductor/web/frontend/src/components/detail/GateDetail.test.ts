import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import type { NodeData } from '@/stores/workflow-store';
import { useWorkflowStore } from '@/stores/workflow-store';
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

  it('says when the deadline has passed but the server has not decided yet', () => {
    const html = render(gate({ gate_deadline: NOW - 5 }));

    expect(html).toContain('Deadline passed');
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

  it('is non-interactive in replay mode and shows a static deadline', () => {
    setRenderState({ replayMode: true });

    const html = render(gate());

    expect(html).toContain('Replay — this gate cannot be answered here');
    expect(html).not.toContain('Select an option to continue the workflow');
    expect(html).toContain('Times out at');
    expect(html).not.toContain('Times out in');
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
