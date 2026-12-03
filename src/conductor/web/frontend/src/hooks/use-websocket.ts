import { useEffect } from 'react';
import { useWorkflowStore } from '@/stores/workflow-store';
import type { WorkflowEvent } from '@/types/events';
import { withToken } from '@/lib/auth';

const MAX_RECONNECT_DELAY = 30000;
const INITIAL_RECONNECT_DELAY = 1000;

/** The store surface the socket client drives. */
export interface WorkflowSocketStore {
  generation: number;
  processEvent: (event: WorkflowEvent) => void;
  replayState: (events: WorkflowEvent[]) => void;
  setWsStatus: (status: 'connecting' | 'connected' | 'disconnected' | 'reconnecting') => void;
  setWsSend: (fn: ((data: object) => void) | null) => void;
  setWsAuthFailed: (failed: boolean) => void;
}

/** The subset of the browser `WebSocket` the client uses. */
export interface SocketLike {
  readyState: number;
  onopen: ((ev: unknown) => void) | null;
  onmessage: ((ev: { data: string }) => void) | null;
  onclose: ((ev: unknown) => void) | null;
  onerror: ((ev: unknown) => void) | null;
  send: (data: string) => void;
  close: () => void;
}

export interface WorkflowSocketDeps {
  fetch: (input: string, init?: { signal?: AbortSignal }) => Promise<Response>;
  createSocket: (url: string) => SocketLike;
  socketUrl: () => string;
  getStore: () => WorkflowSocketStore;
  setTimeout?: (fn: () => void, ms: number) => unknown;
  clearTimeout?: (handle: unknown) => void;
}

const SOCKET_OPEN = 1;

/** The generation an event explicitly declares, or null for legacy (unannotated) events. */
export function eventGeneration(event: WorkflowEvent): number | null {
  const generation = (event.data as Record<string, unknown> | undefined)?.generation;
  return typeof generation === 'number' && Number.isFinite(generation) ? generation : null;
}

export type DeliveryAction = 'process' | 'ignore' | 'reseed';

/**
 * Decide what to do with a live event given the store's current generation.
 *
 * Obsolete-generation deliveries (an event from a generation the dashboard has
 * already moved past) are ignored. An event from a NEWER generation that is not
 * its `run_continued` marker means the marker was missed (it fell between the
 * `/api/state` snapshot and the socket opening), so the client must reseed.
 * Events without a `generation` are legacy runs and are always processed.
 */
export function classifyDelivery(event: WorkflowEvent, currentGeneration: number): DeliveryAction {
  const generation = eventGeneration(event);
  if (generation === null) return 'process';
  if (generation < currentGeneration) return 'ignore';
  if (generation > currentGeneration && event.type !== 'run_continued') return 'reseed';
  return 'process';
}

/**
 * Live connection to the dashboard: snapshot from `/api/state`, then stream `/ws`.
 *
 * Reconnects forever with backoff. Any reconnect (including the server closing
 * a client that fell behind) re-seeds from a fresh snapshot, and a detected
 * generation gap re-seeds immediately over the same authenticated flow.
 */
export function createWorkflowSocket(deps: WorkflowSocketDeps): {
  connect: () => void;
  dispose: () => void;
} {
  const schedule = deps.setTimeout ?? ((fn: () => void, ms: number) => setTimeout(fn, ms));
  const cancel = deps.clearTimeout ?? ((h: unknown) => clearTimeout(h as ReturnType<typeof setTimeout>));
  let socket: SocketLike | null = null;
  let reconnectDelay = INITIAL_RECONNECT_DELAY;
  let reconnectTimer: unknown = null;
  let fetchAbort: AbortController | null = null;
  let disposed = false;
  // Generation a reseed was last triggered for: a second gap for the same
  // generation after a fresh snapshot is processed rather than looping.
  let reseededFor: number | null = null;

  const scheduleReconnect = () => {
    if (disposed) return;
    deps.getStore().setWsStatus('reconnecting');
    reconnectTimer = schedule(() => {
      reconnectTimer = null;
      reconnectDelay = Math.min(reconnectDelay * 2, MAX_RECONNECT_DELAY);
      connect();
    }, reconnectDelay);
  };

  const detachSocket = () => {
    const current = socket;
    socket = null;
    if (!current) return;
    current.onopen = null;
    current.onmessage = null;
    current.onclose = null;
    current.onerror = null;
    try {
      current.close();
    } catch {
      // Already closed.
    }
    deps.getStore().setWsSend(null);
  };

  const reseed = (generation: number) => {
    reseededFor = generation;
    detachSocket();
    connect();
  };

  const openSocket = () => {
    const store = deps.getStore();
    let ws: SocketLike;
    try {
      ws = deps.createSocket(deps.socketUrl());
    } catch {
      scheduleReconnect();
      return;
    }
    socket = ws;
    // Whether this attempt's handshake ever completed. A WebSocket rejected
    // at the auth guard (issue #397) never fires `onopen` and closes with the
    // same code 1006 a dead process would produce. Since the preceding
    // `/api/state` fetch just confirmed the server is reachable, an immediate
    // close with no `onopen` is a strong signal of a handshake rejection.
    let didOpen = false;

    ws.onopen = () => {
      didOpen = true;
      reconnectDelay = INITIAL_RECONNECT_DELAY;
      store.setWsStatus('connected');
      store.setWsAuthFailed(false);
      store.setWsSend((data: object) => {
        if (ws.readyState === SOCKET_OPEN) {
          ws.send(JSON.stringify(data));
        }
      });
    };

    ws.onmessage = (evt) => {
      let event: WorkflowEvent;
      try {
        event = JSON.parse(evt.data) as WorkflowEvent;
      } catch (e) {
        console.error('Failed to parse WebSocket message:', e);
        return;
      }
      const current = deps.getStore();
      const action = classifyDelivery(event, current.generation);
      if (action === 'ignore') return;
      if (action === 'reseed') {
        const generation = eventGeneration(event)!;
        if (reseededFor !== generation) {
          reseed(generation);
          return;
        }
      }
      current.processEvent(event);
    };

    ws.onclose = () => {
      if (socket === ws) socket = null;
      store.setWsStatus('disconnected');
      store.setWsSend(null);
      if (!didOpen) {
        store.setWsAuthFailed(true);
        // Don't hot-loop retrying a likely auth rejection; jump straight to
        // the slow retry cadence. A reload (which re-reads the token) is the
        // actual remedy.
        reconnectDelay = MAX_RECONNECT_DELAY;
      }
      scheduleReconnect();
    };

    ws.onerror = () => {
      // onclose fires after onerror
    };
  };

  function connect() {
    if (disposed) return;
    deps.getStore().setWsStatus('connecting');

    // Cancel any in-flight fetch from a previous connect attempt
    fetchAbort?.abort();
    const abortController = new AbortController();
    fetchAbort = abortController;

    // Always fetch full state before opening WebSocket (handles initial + reconnect)
    deps
      .fetch('/api/state', { signal: abortController.signal })
      .then((resp) => {
        if (!resp.ok) {
          // `/api/state` is Origin/Host-guarded (issue #397); fetch resolves
          // on 4xx/5xx, so a rejection must be checked explicitly or a 403
          // body would render as though state were empty.
          throw new Error(`GET /api/state -> ${resp.status}`);
        }
        return resp.json() as Promise<WorkflowEvent[]>;
      })
      .then((events: WorkflowEvent[]) => {
        if (disposed || abortController.signal.aborted) return;
        if (events && events.length > 0) {
          deps.getStore().replayState(events);
        }
        openSocket();
      })
      .catch((err) => {
        if (abortController.signal.aborted || disposed) return;
        console.error('Failed to fetch state:', err);
        scheduleReconnect();
      });
  }

  const dispose = () => {
    disposed = true;
    fetchAbort?.abort();
    if (reconnectTimer !== null) cancel(reconnectTimer);
    detachSocket();
    deps.getStore().setWsSend(null);
  };

  return { connect, dispose };
}

export function useWebSocket() {
  useEffect(() => {
    const client = createWorkflowSocket({
      fetch: (input, init) => fetch(input, init),
      createSocket: (url) => new WebSocket(url) as unknown as SocketLike,
      socketUrl: () => {
        const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
        return withToken(`${proto}//${window.location.host}/ws`);
      },
      getStore: () => useWorkflowStore.getState(),
    });
    client.connect();
    return () => client.dispose();
  }, []);
}
