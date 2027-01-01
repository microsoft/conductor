// @vitest-environment jsdom
import { act, createElement, useEffect, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { ResizableLayout } from './ResizableLayout';
import { DialogEngagementPrompt } from '@/components/detail/DialogEngagementPrompt';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';

const ui = vi.hoisted(() => ({ graph: vi.fn() }));
vi.mock('@/components/graph/WorkflowGraph', () => ({ WorkflowGraph: () => { useEffect(() => { ui.graph(); }, []); return null; } }));
vi.mock('@/components/detail/DetailPanel', () => ({ DetailPanel: () => null }));
vi.mock('@/components/layout/OutputPane', () => ({ OutputPane: () => null }));
vi.mock('react-resizable-panels', () => {
  const wrap = ({ children }: { children?: ReactNode }) => createElement('div', null, children);
  return { PanelGroup: wrap, Panel: wrap, PanelResizeHandle: () => null };
});

let root: Root;
let host: HTMLDivElement;
function send(type: WorkflowEvent['type'], data: Record<string, unknown>) {
  useWorkflowStore.getState().processEvent({ type, timestamp: 1, data });
}
function open(id: string) {
  send('dialog_started', { agent_name: 'worker', dialog_id: id });
  send('dialog_message', { agent_name: 'worker', role: 'agent', content: 'Opening message' });
}
function click(label: string) {
  const button = host.querySelector<HTMLButtonElement>(`button[aria-label="${label}"]`);
  expect(button).not.toBeNull(); act(() => button!.click());
}
function input(value: string) {
  const field = host.querySelector<HTMLInputElement>('input');
  expect(field).not.toBeNull();
  act(() => {
    Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!.call(field, value);
    field!.dispatchEvent(new Event('input', { bubbles: true }));
  });
  return field!;
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  HTMLElement.prototype.scrollIntoView = vi.fn();
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
  useWorkflowStore.setState({ wsStatus: 'connected' });
  send('workflow_started', { name: 'root', agents: [{ name: 'worker' }], entry_point: 'worker' });
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
  ui.graph.mockClear();
});
afterEach(() => { act(() => root.unmount()); host.remove(); vi.unstubAllGlobals(); });

describe('dialog lifecycle in the real layout', () => {
  it('keeps a same-id draft across hiding and reopening, clears it for a new dialog, and keeps the graph mounted', () => {
    act(() => root.render(createElement(ResizableLayout)));
    act(() => open('first'));
    const mounts = ui.graph.mock.calls.length;
    act(() => useWorkflowStore.getState().engageDialog());
    expect(input('draft').value).toBe('draft');
    click('Return to workflow graph');
    expect(host.querySelector('input')?.closest('.hidden')).not.toBeNull();
    const reopen = Array.from(host.querySelectorAll('button')).find((button) => button.textContent?.includes('Open dialog'))!;
    act(() => reopen.click());
    expect(host.querySelector<HTMLInputElement>('input')?.value).toBe('draft');
    expect(ui.graph).toHaveBeenCalledTimes(mounts);
    act(() => open('second'));
    act(() => useWorkflowStore.getState().engageDialog());
    expect(host.querySelector<HTMLInputElement>('input')?.value).toBe('');
  });

  it('shows replay transcripts without composer, send or engagement/decline controls', () => {
    act(() => root.render(createElement(ResizableLayout)));
    act(() => {
      useWorkflowStore.getState().setReplayMode([
        { type: 'workflow_started', timestamp: 1, data: { name: 'root', agents: [{ name: 'worker' }], entry_point: 'worker' } },
        { type: 'dialog_started', timestamp: 2, data: { agent_name: 'worker', dialog_id: 'replay' } },
        { type: 'dialog_message', timestamp: 3, data: { agent_name: 'worker', role: 'agent', content: 'Replay opening' } },
      ]);
      useWorkflowStore.getState().setWsStatus('connected');
      useWorkflowStore.getState().engageDialog();
    });
    expect(host.textContent).toContain('Replay opening');
    expect(host.querySelector('input')).toBeNull();
    expect(Array.from(host.querySelectorAll('button')).some((button) => button.textContent?.includes('Send'))).toBe(false);
    act(() => root.render(createElement(DialogEngagementPrompt, { node: useWorkflowStore.getState().nodes.worker! })));
    expect(host.textContent).toContain('Replay opening');
    expect(host.textContent).not.toContain('Discuss');
    expect(host.textContent).not.toContain('Skip');
  });
});
