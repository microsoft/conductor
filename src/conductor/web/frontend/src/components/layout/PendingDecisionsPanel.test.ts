import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { formatDeadlineClock } from '@/lib/gate-timeout';
import { useWorkflowStore } from '@/stores/workflow-store';
import { PendingDecisionsPanel } from './PendingDecisionsPanel';

const deadline = 1_700_000_000;

vi.mock('@/hooks/use-pending-decisions', () => ({
  usePendingDecisions: () => ['blue', 'green'].map((color, index) => ({
    id: `${index}:approval`,
    nodeName: 'approval',
    contextPath: [index],
    path: `outer[${color}]`,
    prompt: `Approve ${color} release`,
    deadline,
  })),
}));

// React server rendering reads the initial Zustand snapshot.
const snapshot = useWorkflowStore.getInitialState();
const originalReplayMode = snapshot.replayMode;

afterEach(() => {
  snapshot.replayMode = originalReplayMode;
  vi.useRealTimers();
});

describe('PendingDecisionsPanel', () => {
  it('distinguishes same-named decisions by iteration and prompt in button names', () => {
    const html = renderToStaticMarkup(createElement(PendingDecisionsPanel));

    for (const color of ['blue', 'green']) {
      expect(html).toContain(
        `aria-label="Reveal pending decision approval, outer[${color}], Approve ${color} release"`,
      );
    }
  });

  it('shows a live countdown but only the recorded deadline in replay', () => {
    vi.useFakeTimers();
    vi.setSystemTime((deadline - 30) * 1000);

    expect(renderToStaticMarkup(createElement(PendingDecisionsPanel))).toContain(
      'Time remaining: 30s',
    );

    snapshot.replayMode = true;
    vi.setSystemTime((deadline + 3600) * 1000);
    const html = renderToStaticMarkup(createElement(PendingDecisionsPanel));

    expect(html).toContain(`Times out at ${formatDeadlineClock(deadline)}`);
    expect(html).not.toContain('Time remaining');
  });
});
