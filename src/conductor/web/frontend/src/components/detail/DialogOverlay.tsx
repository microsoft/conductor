import { useWorkflowStore } from '@/stores/workflow-store';
import { DialogDetail } from './DialogDetail';
import { MessageCircle, X } from 'lucide-react';

export function DialogOverlay({ visible }: { visible: boolean }) {
  const activeDialog = useWorkflowStore((s) => s.activeDialog);
  const disengageDialog = useWorkflowStore((s) => s.disengageDialog);
  const nodes = useWorkflowStore((s) => s.nodes);

  if (!activeDialog) return null;

  const node = nodes[activeDialog.agentName];
  if (!node) return null;

  return (
    <div className="h-full flex flex-col bg-[var(--bg)] overflow-hidden">
      {/* Header */}
      <div className="flex items-center gap-2.5 px-5 py-3 border-b border-[var(--border)] bg-[var(--surface)] flex-shrink-0">
        <MessageCircle className="w-4 h-4 text-fuchsia-400" />
        <h2 className="text-sm font-semibold text-[var(--text)]">
          Dialog with {activeDialog.agentName}
        </h2>
        <button
          type="button"
          onClick={disengageDialog}
          className="ml-auto p-1 rounded text-[var(--text-muted)] hover:text-[var(--text)]
            hover:bg-[var(--surface-hover)] transition-colors
            focus-visible:outline-2 focus-visible:outline-offset-2
            focus-visible:outline-fuchsia-400"
          aria-label="Return to workflow graph"
          title="Return to workflow graph"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>

      {/* Dialog content */}
      <div className="flex-1 overflow-hidden px-5 py-4">
        <DialogDetail node={node} visible={visible} />
      </div>
    </div>
  );
}
