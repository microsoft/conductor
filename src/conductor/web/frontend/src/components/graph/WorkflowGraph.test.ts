// @vitest-environment jsdom
import { act, createElement, type ReactNode } from 'react';
import { createRoot, type Root } from 'react-dom/client';
import type { Node } from '@xyflow/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { WorkflowGraph } from './WorkflowGraph';
import { PendingDecisionsPanel } from '@/components/layout/PendingDecisionsPanel';
import { nodeKey } from '@/lib/node-id';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';

const flow = vi.hoisted(() => ({
  props: {} as { nodes?: Node[]; deleteKeyCode?: unknown; onNodeClick?: (e: React.MouseEvent, node: Node) => void },
  camera: { fitView: vi.fn(), getInternalNode: vi.fn(), getViewport: vi.fn(() => ({ x: 0, y: 0, zoom: 1 })), setViewport: vi.fn() },
  builds: vi.fn(),
}));

vi.mock('@xyflow/react', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@xyflow/react')>();
  const { useCallback, useState } = await import('react');
  const wrap = ({ children }: { children?: ReactNode }) => createElement('div', null, children);
  return {
    ...actual,
    ReactFlowProvider: wrap,
    ReactFlow: (props: typeof flow.props & { children?: ReactNode }) => {
      flow.props = props;
      return createElement('div', { 'data-testid': 'graph' },
        (props.nodes ?? []).map((node) => createElement('button', {
          key: node.id, 'data-node': node.id, 'data-selected': String(!!node.selected),
          onClick: (e: React.MouseEvent) => props.onNodeClick?.(e, node),
        }, node.id)), props.children);
    },
    useReactFlow: () => flow.camera,
    useNodesState: (initial: Node[]) => {
      const [value, set] = useState(initial);
      const onChange = useCallback(() => {}, []);
      return [value, set, onChange];
    },
    useEdgesState: (initial: unknown[]) => {
      const [value, set] = useState(initial);
      const onChange = useCallback(() => {}, []);
      return [value, set, onChange];
    },
    MiniMap: () => null, Controls: wrap, Background: () => null,
  };
});
vi.mock('./graph-layout', async (importOriginal) => {
  const actual = await importOriginal<typeof import('./graph-layout')>();
  return { ...actual, buildGraphElements: (...args: Parameters<typeof actual.buildGraphElements>) => {
    flow.builds(); return actual.buildGraphElements(...args);
  } };
});

let root: Root;
let host: HTMLDivElement;

function send(type: WorkflowEvent['type'], data: Record<string, unknown>) {
  useWorkflowStore.getState().processEvent({ type, timestamp: 1, data });
}

function start() {
  send('workflow_started', { name: 'root', agents: [{ name: 'child', type: 'workflow' }, { name: 'other' }], routes: [], entry_point: 'child' });
  send('subworkflow_started', { agent_name: 'child', slot_key: 'child', workflow: 'child.yaml', parent_path: [] });
  send('workflow_started', { name: 'child', agents: [{ name: 'gate', type: 'human_gate' }], routes: [], entry_point: 'gate', subworkflow_path: ['child'] });
  send('gate_presented', { agent_name: 'gate', prompt: 'Decide', subworkflow_path: ['child'] });
}

function mount(panel = false) {
  act(() => root.render(createElement('div', null, panel && createElement(PendingDecisionsPanel), createElement(WorkflowGraph))));
}

function click(selector: string) {
  const button = host.querySelector<HTMLButtonElement>(selector);
  expect(button).not.toBeNull();
  act(() => button!.click());
}

beforeEach(() => {
  vi.stubGlobal('IS_REACT_ACT_ENVIRONMENT', true);
  vi.stubGlobal('requestAnimationFrame', (fn: FrameRequestCallback) => window.setTimeout(() => fn(0), 1));
  vi.stubGlobal('cancelAnimationFrame', (id: number) => window.clearTimeout(id));
  window.history.replaceState({}, '', '/');
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
  flow.builds.mockClear(); flow.camera.fitView.mockClear(); flow.camera.setViewport.mockClear();
  host = document.createElement('div'); document.body.append(host); root = createRoot(host);
});

afterEach(() => {
  act(() => root.unmount()); host.remove(); vi.useRealTimers(); vi.unstubAllGlobals();
});

describe('graph and pending decisions DOM regressions', () => {
  it('permanently disables React Flow deletion, including document Backspace', () => {
    start(); mount();
    expect(flow.props.deleteKeyCode).toBeNull();
    act(() => document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Backspace', bubbles: true })));
    expect(flow.props.nodes?.some((n) => n.id === nodeKey([], 'child'))).toBe(true);
  });

  it('preserves selection across a rebuild and does not rebuild or move camera for selection alone', () => {
    start(); mount();
    click('[data-node="::child"]');
    expect(useWorkflowStore.getState().selectedNode).toBe(nodeKey([], 'child'));
    const builds = flow.builds.mock.calls.length;
    flow.camera.fitView.mockClear(); flow.camera.setViewport.mockClear();
    click('[data-node="::other"]');
    expect(flow.builds).toHaveBeenCalledTimes(builds);
    expect(flow.camera.fitView).not.toHaveBeenCalled();
    expect(flow.camera.setViewport).not.toHaveBeenCalled();
    expect(host.querySelector('[data-node="::other"]')?.getAttribute('data-selected')).toBe('true');
    click('[data-node="::child"]');
    act(() => useWorkflowStore.getState().toggleContextExpanded('0'));
    expect(host.querySelector('[data-node="::child"]')?.getAttribute('data-selected')).toBe('true');
    act(() => useWorkflowStore.getState().toggleContextExpanded('0'));
    expect(host.querySelector('[data-node="::child"]')?.getAttribute('data-selected')).toBe('true');
  });

  it('cancels a late deep link when the graph is clicked, without a reveal or banner', () => {
    vi.useFakeTimers(); window.history.replaceState({}, '', '/?agent=late');
    start(); mount();
    click('[data-node="::other"]');
    act(() => send('workflow_started', { name: 'child', agents: [{ name: 'gate' }, { name: 'late' }], routes: [], entry_point: 'gate', subworkflow_path: ['child'] }));
    act(() => vi.advanceTimersByTime(5100));
    expect(useWorkflowStore.getState().selectedNode).toBe(nodeKey([], 'other'));
    expect(useWorkflowStore.getState().revealRequest).toBeNull();
    expect(host.textContent).not.toContain('not found');
    expect(host.textContent).not.toContain('did not load');
  });

  it('cancels a hard-timeout deep link after panel selection and still applies an uncontested link', () => {
    vi.useFakeTimers(); window.history.replaceState({}, '', '/?agent=missing');
    start(); mount(true);
    click('button[aria-label*="Reveal pending decision"]');
    act(() => vi.advanceTimersByTime(5100));
    expect(useWorkflowStore.getState().selectedNode).toBe(nodeKey([0], 'gate'));
    expect(host.textContent).not.toContain('not found');
    act(() => root.unmount()); root = createRoot(host);
    window.history.replaceState({}, '', '/?agent=other');
    act(() => { useWorkflowStore.setState({ selectedNode: null, revealRequest: null }); });
    mount(); act(() => vi.advanceTimersByTime(250));
    expect(useWorkflowStore.getState().selectedNode).toBe(nodeKey([], 'other'));
  });

  it('resolves a deep link through a group-only root without a false empty-state error', () => {
    vi.useFakeTimers(); window.history.replaceState({}, '', '/?agent=gate');
    act(() => send('workflow_started', { name: 'root', agents: [], routes: [], for_each_groups: [{ name: 'outer' }], entry_point: 'outer' }));
    act(() => send('subworkflow_started', { agent_name: 'outer', slot_key: 'outer[x]', item_key: 'x', workflow: 'child.yaml', parent_path: [] }));
    act(() => send('workflow_started', { name: 'child', agents: [{ name: 'gate', type: 'human_gate' }], routes: [], entry_point: 'gate', subworkflow_path: ['outer[x]'] }));
    mount(); act(() => vi.advanceTimersByTime(250));
    expect(useWorkflowStore.getState().selectedNode).toBe(nodeKey([0], 'gate'));
    expect(host.textContent).not.toContain('did not load');
  });

  it('renders group-only nested topology and rebuilds when its groups arrive', () => {
    act(() => send('workflow_started', { name: 'root', agents: [{ name: 'child', type: 'workflow' }], routes: [], entry_point: 'child' }));
    act(() => send('subworkflow_started', { agent_name: 'child', slot_key: 'child', workflow: 'child.yaml', parent_path: [] }));
    mount();
    act(() => send('workflow_started', { name: 'child', agents: [], routes: [], parallel_groups: [{ name: 'group', agents: ['gate'] }], entry_point: 'group', subworkflow_path: ['child'] }));
    act(() => useWorkflowStore.getState().expandContexts(['0']));
    expect(host.querySelector('[data-node="0::group"]')).not.toBeNull();
    expect(host.querySelector('[data-node="0::gate"]')).not.toBeNull();
    expect(host.querySelector('[data-node="::child"]')).not.toBeNull();
  });
});
