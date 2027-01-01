import { claimCameraForAnimation } from '@/lib/camera-authority';
import { expansionKeysForContextPath } from '@/components/graph/graph-layout';
import {
  useWorkflowStore,
  type NodeRevealTarget,
  type SubworkflowContext,
} from '@/stores/workflow-store';

const REVEAL_FIT_DURATION_MS = 400;
const REVEAL_MAX_ATTEMPTS = 40;

interface RevealCamera {
  fitView: (options: {
    nodes?: Array<{ id: string }>;
    padding: number;
    duration: number;
  }) => void | Promise<boolean>;
  getInternalNode: (id: string) =>
    | { measured?: { width?: number; height?: number } }
    | undefined;
}

function contextAtPath(
  contexts: SubworkflowContext[],
  path: number[],
): SubworkflowContext | null {
  let current = contexts;
  let context: SubworkflowContext | null = null;
  for (const index of path) {
    context = current[index] ?? null;
    if (!context) return null;
    current = context.children;
  }
  return context;
}

export function applyRevealTarget(target: NodeRevealTarget): string[] {
  const state = useWorkflowStore.getState();
  if (
    target.contextPath.length > 0 &&
    !contextAtPath(state.subworkflowContexts, target.contextPath)
  ) {
    console.warn(
      '[reveal-node] reveal target path is not fully materialized; ' +
        'expanding only the resolved prefix',
      target.contextPath,
    );
  }

  const expansionKeys = expansionKeysForContextPath(
    state.subworkflowContexts,
    target.contextPath,
  );
  state.expandContexts(expansionKeys);
  useWorkflowStore.setState({
    viewContextPath: [],
    selectedNode: target.selectedNodeId,
  });
  return expansionKeys;
}

/**
 * Reveal a node at the root frame and center it once React Flow has rebuilt.
 *
 * The returned function cancels the pending measurement poll. A newer reveal
 * replaces the old one so repeated clicks and rapid row changes cannot land on
 * a stale target.
 */
export function revealAndCenter(
  target: NodeRevealTarget,
  camera: RevealCamera,
  onConsumed: () => void = () => {},
): () => void {
  applyRevealTarget(target);
  if (!target.centerNodeId) {
    onConsumed();
    return () => {};
  }

  let cancelled = false;
  let frame: number | null = null;
  let attempts = 0;
  const fitId = target.centerNodeId;

  const fit = (fallback: boolean) => {
    if (cancelled) return;
    claimCameraForAnimation(REVEAL_FIT_DURATION_MS);
    camera.fitView(
      fallback
        ? { padding: 0.2, duration: REVEAL_FIT_DURATION_MS }
        : {
            nodes: [{ id: fitId }],
            padding: 0.5,
            duration: REVEAL_FIT_DURATION_MS,
          },
    );
    onConsumed();
  };

  const tick = () => {
    frame = null;
    if (cancelled) return;
    const measured = camera.getInternalNode(fitId)?.measured;
    if (measured?.width && measured?.height) {
      fit(false);
    } else if (attempts++ < REVEAL_MAX_ATTEMPTS) {
      frame = requestAnimationFrame(tick);
    } else {
      console.warn(
        `[reveal-node] node "${fitId}" was not measured in time; ` +
          'fitting the whole graph instead',
      );
      fit(true);
    }
  };

  frame = requestAnimationFrame(tick);
  return () => {
    cancelled = true;
    if (frame != null) cancelAnimationFrame(frame);
  };
}
