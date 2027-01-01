import { useEffect, useState } from 'react';
import { Clock, ListChecks, X } from 'lucide-react';
import { formatDeadlineClock, gateCountdown } from '@/lib/gate-timeout';
import { usePendingDecisions } from '@/hooks/use-pending-decisions';
import { useWorkflowStore } from '@/stores/workflow-store';

function PendingCountdown({ deadline, id }: { deadline: number; id: string }) {
  const [now, setNow] = useState(() => Date.now());

  useEffect(() => {
    const timer = setInterval(() => setNow(Date.now()), 1000);
    return () => clearInterval(timer);
  }, []);

  const countdown = gateCountdown(deadline, now);
  if (!countdown) return null;

  return (
    <span
      id={id}
      className="flex items-center gap-1 text-[10px] text-[var(--waiting)] tabular-nums"
      aria-label={`Time remaining: ${countdown.label}`}
    >
      <Clock className="w-3 h-3" />
      {countdown.label}
    </span>
  );
}

export function PendingDecisionsPanel() {
  const decisions = usePendingDecisions();
  const replayMode = useWorkflowStore((state) => state.replayMode);
  const requestNodeReveal = useWorkflowStore((state) => state.requestNodeReveal);
  const cancelPendingDeepLink = useWorkflowStore((state) => state.cancelPendingDeepLink);
  const setPendingPanelCollapsed = useWorkflowStore(
    (state) => state.setPendingPanelCollapsed,
  );
  const disengageDialog = useWorkflowStore((state) => state.disengageDialog);

  return (
    <aside
      id="pending-decisions-panel"
      role="region"
      aria-labelledby="pending-decisions-heading"
      className="h-full flex flex-col bg-[var(--surface)] border-r border-[var(--border)]"
    >
      <div className="flex items-center justify-between px-3 py-2.5 border-b border-[var(--border)]">
        <div className="flex items-center gap-2 min-w-0">
          <ListChecks className="w-3.5 h-3.5 text-[var(--waiting)] flex-shrink-0" />
          <h2
            id="pending-decisions-heading"
            className="text-xs font-semibold text-[var(--text)]"
          >
            Pending decisions
          </h2>
          <span className="text-[10px] text-[var(--waiting)] tabular-nums">
            {decisions.length}
          </span>
        </div>
        <button
          type="button"
          onClick={() => setPendingPanelCollapsed(true)}
          className="p-1 rounded text-[var(--text-muted)] hover:text-[var(--text)]
            hover:bg-[var(--surface-hover)] transition-colors
            focus-visible:outline-2 focus-visible:outline-offset-2
            focus-visible:outline-[var(--waiting)]"
          aria-label="Close pending decisions panel"
          title="Close pending decisions panel"
        >
          <X className="w-3.5 h-3.5" />
        </button>
      </div>

      <div className="flex-1 overflow-y-auto p-2 space-y-1.5">
        {decisions.map((decision) => (
          <button
            key={decision.id}
            type="button"
            onClick={() => {
              cancelPendingDeepLink();
              disengageDialog();
              requestNodeReveal({
                contextPath: decision.contextPath,
                selectedNodeId: decision.id,
                centerNodeId: decision.id,
              });
            }}
            className="w-full text-left px-2.5 py-2 rounded-md border
              border-[var(--border)] bg-[var(--surface-raised)]
              hover:border-[var(--waiting-muted)] hover:bg-[var(--surface-hover)]
              transition-colors focus-visible:outline-2 focus-visible:outline-offset-1
              focus-visible:outline-[var(--waiting)]"
            aria-describedby={decision.deadline != null ? `pending-decision-deadline-${encodeURIComponent(decision.id)}` : undefined}
            aria-label={[
              `Reveal pending decision ${decision.nodeName}`,
              decision.path,
              decision.prompt,
            ].filter(Boolean).join(', ')}
          >
            <div className="flex items-start justify-between gap-2">
              <span className="text-xs font-medium text-[var(--text)] truncate">
                {decision.nodeName}
              </span>
              <span className="w-1.5 h-1.5 mt-1 rounded-full bg-[var(--waiting)] flex-shrink-0" />
            </div>
            {decision.path && (
              <p
                className="mt-0.5 text-[10px] text-[var(--text-secondary)] truncate"
                title={decision.path}
              >
                {decision.path}
              </p>
            )}
            <div className="mt-1 flex items-end justify-between gap-2">
              <p
                className="min-w-0 text-[11px] leading-4 text-[var(--text-secondary)]
                  line-clamp-2"
                title={decision.prompt || undefined}
              >
                {decision.prompt || 'Waiting for a decision'}
              </p>
              {decision.deadline != null &&
                (replayMode ? (
                  <span id={`pending-decision-deadline-${encodeURIComponent(decision.id)}`} className="text-[10px] text-[var(--waiting)]">
                    Times out at {formatDeadlineClock(decision.deadline)}
                  </span>
                ) : (
                  <PendingCountdown deadline={decision.deadline} id={`pending-decision-deadline-${encodeURIComponent(decision.id)}`} />
                ))}
            </div>
          </button>
        ))}
      </div>
    </aside>
  );
}
