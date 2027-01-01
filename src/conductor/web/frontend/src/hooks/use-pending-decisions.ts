import { useMemo } from 'react';
import { pendingDecisions } from '@/lib/pending-decisions';
import { useWorkflowStore } from '@/stores/workflow-store';

export function usePendingDecisions() {
  const workflowStatus = useWorkflowStore((state) => state.workflowStatus);
  const agents = useWorkflowStore((state) => state.agents);
  const nodes = useWorkflowStore((state) => state.nodes);
  const subworkflowContexts = useWorkflowStore((state) => state.subworkflowContexts);

  return useMemo(
    () =>
      pendingDecisions({
        workflowStatus,
        agents,
        nodes,
        subworkflowContexts,
      }),
    [workflowStatus, agents, nodes, subworkflowContexts],
  );
}
