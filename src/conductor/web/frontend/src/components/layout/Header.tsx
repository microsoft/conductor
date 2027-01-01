import { useState, useEffect } from 'react';
import {
  Activity,
  Square,
  Play,
  X,
  Download,
  FileCode,
  MessageSquarePlus,
  ListChecks,
} from 'lucide-react';
import { useWorkflowStore } from '@/stores/workflow-store';
import { YamlViewer } from '@/components/layout/YamlViewer';
import { GuidanceModal } from '@/components/dialogs/GuidanceModal';
import { authHeaders } from '@/lib/auth';
import { usePendingDecisions } from '@/hooks/use-pending-decisions';

export function Header() {
  const workflowName = useWorkflowStore((s) => s.workflowName);
  const workflowStatus = useWorkflowStore((s) => s.workflowStatus);
  const isPaused = useWorkflowStore((s) => s.isPaused);
  const workflowYaml = useWorkflowStore((s) => s.workflowYaml);
  const conductorVersion = useWorkflowStore((s) => s.conductorVersion);
  const replayMode = useWorkflowStore((s) => s.replayMode);
  const generation = useWorkflowStore((s) => s.generation);
  const continuationEnabled = useWorkflowStore((s) => s.continuationEnabled);
  const lastContinuation = useWorkflowStore((s) => s.lastContinuation);
  const pendingPanelCollapsed = useWorkflowStore((s) => s.pendingPanelCollapsed);
  const setPendingPanelCollapsed = useWorkflowStore((s) => s.setPendingPanelCollapsed);
  const pendingCount = usePendingDecisions().length;
  const [stopping, setStopping] = useState(false);
  const [resuming, setResuming] = useState(false);
  const [killing, setKilling] = useState(false);
  const [showYaml, setShowYaml] = useState(false);
  const [showGuidance, setShowGuidance] = useState(false);
  const [controlError, setControlError] = useState<string | null>(null);

  // `ReplayDashboard` serves no /api/stop|resume|kill, so these controls
  // would 404 against a recorded log.
  const showPauseControls = !replayMode && isPaused;
  const showStopControl =
    !replayMode && !isPaused && (workflowStatus === 'running' || workflowStatus === 'pending');

  // Reset button states when transitioning out of paused
  useEffect(() => {
    if (!isPaused) {
      setStopping(false);
      setResuming(false);
      setKilling(false);
    }
  }, [isPaused]);

  // `fetch` resolves on 4xx/5xx, so an unchecked response leaves the button
  // latched in its disabled pending state with no console entry and no way
  // back except a page reload. Check the status explicitly.
  const postControl = async (path: string, action: string, setPending: (v: boolean) => void) => {
    setPending(true);
    setControlError(null);
    try {
      const res = await fetch(path, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', ...authHeaders() },
      });
      // On success the pending flag stays set — the effect above clears it
      // once the run leaves the paused state.
      if (res.ok) return;
      console.error(`Failed to ${action}: HTTP ${res.status} from ${path}`);
      setControlError(`Could not ${action} — server returned HTTP ${res.status}.`);
    } catch (err) {
      console.error(`Failed to ${action}:`, err);
      setControlError(`Could not ${action} — the dashboard is unreachable.`);
    }
    setPending(false);
  };

  const showGeneration = generation > 1 || continuationEnabled;
  const generationTitle = [
    `Continue-as-new run, generation ${generation}${
      lastContinuation?.max_generations ? ` of at most ${lastContinuation.max_generations}` : ''
    }.`,
    'The graph, logs and guidance show this generation only; earlier generations were cleared at the boundary.',
    'Cost and token totals cover the whole run. Download Logs for every generation.',
    lastContinuation
      ? `Continued from ${lastContinuation.from_agent} after ${lastContinuation.lifetime_iterations} step(s) in earlier generations.`
      : '',
  ]
    .filter(Boolean)
    .join(' ');

  const handleStop = () => postControl('/api/stop', 'stop the agent', setStopping);
  const handleResume = () => postControl('/api/resume', 'resume the agent', setResuming);
  const handleKill = () => postControl('/api/kill', 'kill the workflow', setKilling);

  return (
    <header className="flex items-center justify-between px-4 py-2 bg-[var(--surface)] border-b border-[var(--border)] flex-shrink-0">
      <div className="flex items-center gap-2">
        <Activity className="w-4 h-4 text-[var(--running)]" />
        <h1 className="text-sm font-semibold text-[var(--text)]">
          Conductor
        </h1>
        {workflowName && (
          <span className="text-sm text-[var(--text-muted)] font-normal">
            — {workflowName}
          </span>
        )}
        {showGeneration && (
          <span
            className="px-1.5 py-0.5 text-[10px] font-medium rounded
              bg-[var(--surface-hover)] text-[var(--text-secondary)] border border-[var(--border)]"
            title={generationTitle}
            aria-label={generationTitle}
            data-testid="generation-badge"
          >
            Generation {generation}
          </span>
        )}
      </div>
      <div className="flex items-center gap-3">
        {pendingCount > 0 && (
          <button
            type="button"
            onClick={() => setPendingPanelCollapsed(!pendingPanelCollapsed)}
            className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
              bg-amber-500/10 text-[var(--waiting)] border border-amber-500/30
              hover:bg-amber-500/20 hover:border-amber-500/40 transition-colors
              focus-visible:outline-2 focus-visible:outline-offset-2
              focus-visible:outline-[var(--waiting)]"
            aria-expanded={!pendingPanelCollapsed}
            aria-controls="pending-decisions-panel"
            title={pendingPanelCollapsed ? 'Show pending decisions' : 'Hide pending decisions'}
          >
            <ListChecks className="w-3 h-3" />
            {pendingCount} pending
          </button>
        )}
        {controlError && (
          <span className="text-xs text-red-400" role="alert">
            {controlError}
          </span>
        )}
        {showPauseControls && (
          <>
            <button
              onClick={handleResume}
              disabled={resuming}
              className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
                bg-emerald-500/10 text-emerald-400 border border-emerald-500/20
                hover:bg-emerald-500/20 hover:border-emerald-500/30
                disabled:opacity-50 disabled:cursor-not-allowed
                transition-colors"
              title="Re-execute the paused agent"
            >
              <Play className="w-3 h-3" />
              {resuming ? 'Resuming...' : 'Resume'}
            </button>
            <button
              onClick={handleKill}
              disabled={killing}
              className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
                bg-red-500/10 text-red-400 border border-red-500/20
                hover:bg-red-500/20 hover:border-red-500/30
                disabled:opacity-50 disabled:cursor-not-allowed
                transition-colors"
              title="Stop the workflow and save a checkpoint for CLI resume"
            >
              <X className="w-3 h-3" />
              {killing ? 'Killing...' : 'Kill'}
            </button>
          </>
        )}
        {showStopControl && (
          <button
            onClick={handleStop}
            disabled={stopping}
            className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
              bg-red-500/10 text-red-400 border border-red-500/20
              hover:bg-red-500/20 hover:border-red-500/30
              disabled:opacity-50 disabled:cursor-not-allowed
              transition-colors"
            title="Pause the current agent, then choose Resume or Kill"
          >
            <Square className="w-3 h-3" />
            {stopping ? 'Stopping...' : 'Stop'}
          </button>
        )}
        {workflowYaml && (
          <button
            onClick={() => setShowYaml(true)}
            className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
              bg-[var(--surface-hover)] text-[var(--text-secondary)] border border-[var(--border)]
              hover:text-[var(--text)] hover:bg-[var(--surface)]
              transition-colors"
            title="View workflow YAML configuration"
          >
            <FileCode className="w-3 h-3" />
            YAML
          </button>
        )}
        {!replayMode && (
          <button
            onClick={() => setShowGuidance(true)}
            className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
              bg-[var(--surface-hover)] text-[var(--text-secondary)] border border-[var(--border)]
              hover:text-[var(--text)] hover:bg-[var(--surface)]
              transition-colors"
            title={
              showGeneration
                ? `Send mid-run guidance to generation ${generation}; guidance is cleared when the run continues as new`
                : 'Send mid-run guidance to the workflow'
            }
          >
            <MessageSquarePlus className="w-3 h-3" />
            Guide
          </button>
        )}
        <a
          href="/api/logs"
          download="conductor-logs.json"
          className="flex items-center gap-1.5 px-2.5 py-1 text-xs font-medium rounded
            bg-[var(--surface-hover)] text-[var(--text-secondary)] border border-[var(--border)]
            hover:text-[var(--text)] hover:bg-[var(--surface)]
            transition-colors"
          title={
            showGeneration
              ? 'Download the full event log (every generation) as JSON'
              : 'Download full event log as JSON'
          }
        >
          <Download className="w-3 h-3" />
          Logs
        </a>
        <span className="text-xs text-[var(--text-muted)]">v{conductorVersion ?? '—'}</span>
      </div>
      {showYaml && workflowYaml && (
        <YamlViewer yaml={workflowYaml} onClose={() => setShowYaml(false)} />
      )}
      {showGuidance && <GuidanceModal onClose={() => setShowGuidance(false)} />}
    </header>
  );
}
