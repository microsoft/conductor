import { PanelGroup, Panel, PanelResizeHandle } from 'react-resizable-panels';
import { WorkflowGraph } from '@/components/graph/WorkflowGraph';
import { DetailPanel } from '@/components/detail/DetailPanel';
import { OutputPane } from '@/components/layout/OutputPane';
import { useWorkflowStore } from '@/stores/workflow-store';
import { DialogOverlay } from '@/components/detail/DialogOverlay';
import { PendingDecisionsPanel } from '@/components/layout/PendingDecisionsPanel';
import { usePendingDecisions } from '@/hooks/use-pending-decisions';

export function ResizableLayout() {
  const selectedNode = useWorkflowStore((s) => s.selectedNode);
  const activeDialog = useWorkflowStore((s) => s.activeDialog);
  const dialogEngaged = useWorkflowStore((s) => s.dialogEngaged);
  const engageDialog = useWorkflowStore((s) => s.engageDialog);
  const pendingPanelCollapsed = useWorkflowStore((s) => s.pendingPanelCollapsed);
  const pendingDecisions = usePendingDecisions();
  const showPendingPanel = pendingDecisions.length > 0 && !pendingPanelCollapsed;

  return (
    <PanelGroup direction="vertical" className="flex-1 overflow-hidden">
      {/* Top: Graph + Detail */}
      <Panel id="workspace-top" order={1} defaultSize={70} minSize={30}>
        <PanelGroup direction="horizontal" className="h-full">
          {showPendingPanel && (
            <>
              <Panel
                key="pending-decisions"
                id="pending-decisions"
                order={1}
                defaultSize={22}
                minSize={15}
                maxSize={35}
              >
                <PendingDecisionsPanel />
              </Panel>
              <PanelResizeHandle
                key="pending-resize"
                className="w-[3px] bg-[var(--border)] hover:bg-[var(--text-muted)] transition-colors cursor-col-resize"
              />
            </>
          )}
          <Panel
            key="workflow-graph"
            id="workflow-graph"
            order={2}
            defaultSize={
              selectedNode
                ? showPendingPanel
                  ? 48
                  : 65
                : showPendingPanel
                  ? 78
                  : 100
            }
            minSize={35}
          >
            <div className="h-full relative">
              <div className="h-full" inert={Boolean(activeDialog && dialogEngaged)}>
                <WorkflowGraph />
              </div>
              {activeDialog && (
                <div className={dialogEngaged ? 'absolute inset-0 z-20' : 'hidden'}>
                  <DialogOverlay key={activeDialog.dialogId} visible={dialogEngaged} />
                </div>
              )}
              {activeDialog && !dialogEngaged && (
                <button
                  type="button"
                  onClick={engageDialog}
                  className="absolute top-3 right-3 z-10 rounded border border-[var(--border)]
                    bg-[var(--surface)] px-2 py-1 text-xs text-[var(--text)]"
                >
                  Open dialog with {activeDialog.agentName}
                </button>
              )}
            </div>
          </Panel>
          {selectedNode && (
            <>
              <PanelResizeHandle
                key="detail-resize"
                className="w-[3px] bg-[var(--border)] hover:bg-[var(--text-muted)] transition-colors cursor-col-resize"
              />
              <Panel
                key="node-detail"
                id="node-detail"
                order={3}
                defaultSize={showPendingPanel ? 30 : 35}
                minSize={20}
                maxSize={60}
              >
                <DetailPanel />
              </Panel>
            </>
          )}
        </PanelGroup>
      </Panel>

      {/* Resize handle */}
      <PanelResizeHandle className="h-[3px] bg-[var(--border)] hover:bg-[var(--text-muted)] transition-colors cursor-row-resize" />

      {/* Bottom: Output pane */}
      <Panel
        id="workflow-output"
        order={2}
        defaultSize={30}
        minSize={5}
        maxSize={70}
        collapsible
      >
        <OutputPane />
      </Panel>
    </PanelGroup>
  );
}
