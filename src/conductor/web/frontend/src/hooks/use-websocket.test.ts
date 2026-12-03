import { beforeEach, describe, expect, it, vi } from 'vitest';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';
import { classifyDelivery, createWorkflowSocket, type SocketLike } from './use-websocket';

class FakeSocket implements SocketLike {
  readyState = 0;
  onopen: ((ev: unknown) => void) | null = null;
  onmessage: ((ev: { data: string }) => void) | null = null;
  onclose: ((ev: unknown) => void) | null = null;
  onerror: ((ev: unknown) => void) | null = null;
  sent: string[] = [];
  closed = false;
  send(data: string) {
    this.sent.push(data);
  }
  close() {
    this.closed = true;
  }
  open() {
    this.readyState = 1;
    this.onopen?.({});
  }
  deliver(event: WorkflowEvent) {
    this.onmessage?.({ data: JSON.stringify(event) });
  }
}

function ev(type: WorkflowEvent['type'], data: Record<string, unknown>, timestamp = 1): WorkflowEvent {
  return { type, timestamp, data };
}

const topology = {
  name: 'forever',
  entry_point: 'worker',
  agents: [{ name: 'worker' }],
  routes: [{ from: 'worker', to: '$continue' }],
  parallel_groups: [],
  for_each_groups: [],
};

function marker(generation: number): WorkflowEvent {
  return ev('run_continued', {
    generation,
    previous_generation: generation - 1,
    from_agent: 'worker',
    entry_point: 'worker',
    carried_inputs: [],
    max_generations: null,
    lifetime_iterations: generation - 1,
    elapsed: 1,
    checkpoint_path: null,
    lifetime_usage: { total_tokens: 0, cost_usd: null },
  });
}

/** Server stub: each `/api/state` call returns the next queued snapshot. */
function harness(snapshots: WorkflowEvent[][]) {
  const sockets: FakeSocket[] = [];
  const fetchMock = vi.fn(async () => {
    const body = snapshots.length > 1 ? snapshots.shift()! : snapshots[0]!;
    return { ok: true, status: 200, json: async () => body } as unknown as Response;
  });
  const client = createWorkflowSocket({
    fetch: fetchMock,
    createSocket: () => {
      const s = new FakeSocket();
      sockets.push(s);
      return s;
    },
    socketUrl: () => 'ws://127.0.0.1:1/ws?token=t',
    getStore: () => useWorkflowStore.getState(),
    setTimeout: (fn: () => void) => {
      queueMicrotask(fn);
      return 0;
    },
    clearTimeout: () => {},
  });
  return { client, sockets, fetchMock };
}

async function settle() {
  for (let i = 0; i < 5; i++) await Promise.resolve();
}

beforeEach(() => {
  useWorkflowStore.setState(useWorkflowStore.getInitialState(), true);
});

describe('classifyDelivery', () => {
  it('processes legacy events and the current or next marker', () => {
    expect(classifyDelivery(ev('agent_started', { agent_name: 'a' }), 3)).toBe('process');
    expect(classifyDelivery(ev('agent_started', { generation: 3 }), 3)).toBe('process');
    expect(classifyDelivery(marker(4), 3)).toBe('process');
  });

  it('ignores obsolete generations and reseeds on a missed marker', () => {
    expect(classifyDelivery(ev('agent_started', { generation: 2 }), 3)).toBe('ignore');
    expect(classifyDelivery(marker(2), 3)).toBe('ignore');
    expect(classifyDelivery(ev('agent_started', { generation: 4 }), 3)).toBe('reseed');
  });
});

describe('createWorkflowSocket — generation handoff (#669)', () => {
  it('ignores events from a generation the snapshot already moved past', async () => {
    const { client, sockets } = harness([
      [ev('workflow_started', { ...topology, generation: 1 }), marker(2)],
    ]);
    client.connect();
    await settle();
    sockets[0]!.open();

    sockets[0]!.deliver(ev('agent_started', { agent_name: 'worker', iteration: 1, generation: 1 }));
    expect(useWorkflowStore.getState().nodes.worker?.status).toBe('pending');

    sockets[0]!.deliver(ev('agent_started', { agent_name: 'worker', iteration: 1, generation: 2 }));
    expect(useWorkflowStore.getState().nodes.worker?.status).toBe('running');
    client.dispose();
  });

  it('reseeds from a fresh snapshot when a continuation happened during the handoff', async () => {
    const { client, sockets, fetchMock } = harness([
      [ev('workflow_started', { ...topology, generation: 1 })],
      [
        ev('workflow_started', { ...topology, generation: 1 }),
        marker(2),
        ev('agent_started', { agent_name: 'worker', iteration: 1, generation: 2 }),
      ],
    ]);
    client.connect();
    await settle();
    sockets[0]!.open();
    expect(useWorkflowStore.getState().generation).toBe(1);

    // The marker fell between the snapshot and the socket opening.
    sockets[0]!.deliver(ev('agent_completed', { agent_name: 'worker', generation: 2 }));
    expect(sockets[0]!.closed).toBe(true);
    expect(useWorkflowStore.getState().nodes.worker?.status).toBe('pending');
    await settle();

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(sockets).toHaveLength(2);
    sockets[1]!.open();
    const s = useWorkflowStore.getState();
    expect(s.generation).toBe(2);
    expect(s.nodes.worker?.status).toBe('running');
    expect(s.wsStatus).toBe('connected');
    client.dispose();
  });

  it('processes a live marker without reseeding', async () => {
    const { client, sockets, fetchMock } = harness([[ev('workflow_started', { ...topology, generation: 1 })]]);
    client.connect();
    await settle();
    sockets[0]!.open();

    sockets[0]!.deliver(marker(2));
    sockets[0]!.deliver(ev('agent_started', { agent_name: 'worker', iteration: 1, generation: 2 }));

    expect(fetchMock).toHaveBeenCalledTimes(1);
    expect(useWorkflowStore.getState().generation).toBe(2);
    expect(useWorkflowStore.getState().nodes.worker?.status).toBe('running');
    client.dispose();
  });

  it('does not loop when a fresh snapshot still lags the live generation', async () => {
    const stale = [ev('workflow_started', { ...topology, generation: 1 })];
    const { client, sockets, fetchMock } = harness([stale]);
    client.connect();
    await settle();
    sockets[0]!.open();

    sockets[0]!.deliver(ev('agent_started', { agent_name: 'worker', iteration: 1, generation: 2 }));
    await settle();
    sockets[1]!.open();
    sockets[1]!.deliver(ev('agent_started', { agent_name: 'worker', iteration: 1, generation: 2 }));

    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(useWorkflowStore.getState().nodes.worker?.status).toBe('running');
    client.dispose();
  });

  it('reconnects through a fresh snapshot after the server closes a lagging client', async () => {
    const { client, sockets, fetchMock } = harness([[ev('workflow_started', { ...topology, generation: 1 })]]);
    client.connect();
    await settle();
    sockets[0]!.open();

    sockets[0]!.onclose?.({ code: 1013 });
    await settle();

    expect(useWorkflowStore.getState().wsAuthFailed).toBe(false);
    expect(fetchMock).toHaveBeenCalledTimes(2);
    expect(sockets).toHaveLength(2);
    client.dispose();
  });
});
