import { memo } from 'react';
import {
  BaseEdge,
  EdgeLabelRenderer,
  getBezierPath,
  type EdgeProps,
} from '@xyflow/react';

export const AnimatedEdge = memo(function AnimatedEdge({
  id,
  sourceX,
  sourceY,
  targetX,
  targetY,
  sourcePosition,
  targetPosition,
  data,
}: EdgeProps) {
  const [edgePath, labelX, labelY] = getBezierPath({
    sourceX,
    sourceY,
    targetX,
    targetY,
    sourcePosition,
    targetPosition,
  });

  const whenExpr = (data as Record<string, unknown> | undefined)?.when as string | undefined;
  // A `$continue` route: restarts the run at `$start` in a new generation.
  const isContinuation = (data as Record<string, unknown> | undefined)?.continuation === true;
  // Highlight state is resolved per context and stamped onto edge.data by
  // WorkflowGraph, since a single viewed-context lookup can't disambiguate
  // edges rendered inside inline-expanded subworkflows.
  const highlightState = (data as Record<string, unknown> | undefined)?.highlightState as
    | 'highlighted'
    | 'taken'
    | 'failed'
    | undefined;
  const hasWhen = !!whenExpr;
  const labelText = isContinuation
    ? `↻ continue as new${whenExpr ? ` · ${whenExpr}` : ''}`
    : whenExpr;
  const labelTitle = isContinuation
    ? `Continue as new: restart at the entry point in a new generation${whenExpr ? ` when ${whenExpr}` : ''}`
    : whenExpr;
  const isTaken = highlightState === 'taken';
  const isHighlighted = highlightState === 'highlighted';
  const isFailed = highlightState === 'failed';

  let strokeColor = 'var(--edge-color)';
  let strokeWidth = 2;
  let strokeDasharray: string | undefined;

  if (isFailed) {
    strokeColor = 'var(--failed)';
    strokeWidth = 3;
  } else if (isTaken) {
    strokeColor = 'var(--edge-taken)';
    strokeWidth = 3;
  } else if (isHighlighted) {
    strokeColor = 'var(--edge-active)';
    strokeWidth = 3;
  }

  if (isContinuation && !isTaken && !isHighlighted && !isFailed) {
    strokeColor = 'var(--running)';
    strokeDasharray = '2 4';
  } else if (hasWhen && !isTaken && !isHighlighted && !isFailed) {
    strokeDasharray = '6 3';
  }

  const markerSuffix = isFailed ? 'failed' : isTaken ? 'taken' : isHighlighted ? 'active' : 'default';

  return (
    <>
      <BaseEdge
        id={id}
        path={edgePath}
        style={{
          stroke: strokeColor,
          strokeWidth,
          strokeDasharray,
          transition: 'stroke 0.3s ease, stroke-width 0.3s ease',
        }}
        markerEnd={`url(#arrow-${markerSuffix})`}
      />
      {/* Condition label for conditional edges */}
      {labelText && (
        <EdgeLabelRenderer>
          <div
            className="nodrag nopan"
            style={{
              position: 'absolute',
              transform: `translate(-50%, -50%) translate(${labelX}px,${labelY}px)`,
              pointerEvents: 'all',
            }}
          >
            <span
              className="inline-block px-1.5 py-0.5 rounded-full text-[9px] font-mono leading-tight max-w-[140px] truncate"
              style={{
                backgroundColor: isFailed
                  ? 'var(--failed)'
                  : isTaken
                    ? 'var(--edge-taken)'
                    : 'var(--surface)',
                color: isFailed || isTaken ? 'var(--bg)' : 'var(--text-muted)',
                border: `1px solid ${isFailed ? 'var(--failed)' : isTaken ? 'var(--edge-taken)' : isContinuation ? 'var(--running)' : 'var(--border)'}`,
              }}
              title={labelTitle}
            >
              {labelText}
            </span>
          </div>
        </EdgeLabelRenderer>
      )}
      {/* Flowing dot animation for taken edges */}
      {isTaken && (
        <circle r="3" fill="var(--edge-taken)">
          <animateMotion dur="1s" repeatCount="indefinite" path={edgePath} />
        </circle>
      )}
      {/* Pulsing dot for failed edges */}
      {isFailed && (
        <circle r="3" fill="var(--failed)" opacity="0.8">
          <animateMotion dur="1.5s" repeatCount="indefinite" path={edgePath} />
        </circle>
      )}
    </>
  );
});
