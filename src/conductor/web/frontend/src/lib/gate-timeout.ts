/**
 * Countdown helpers for timed gates (issue #700).
 *
 * Everything is computed from an absolute Unix deadline and an explicit
 * current time, so a sleep/wake cycle or a clock jump simply shows the right
 * remaining time on the next render. The countdown is advisory: the server
 * decides whether a response arrived before the deadline.
 */

export interface GateCountdown {
  /** Whole seconds left (never negative). */
  remainingSeconds: number;
  /** True once the deadline has passed (the server may not have recorded it yet). */
  expired: boolean;
  /** Compact remaining time, e.g. `4m 05s`, `1h 02m`, `0s`. */
  label: string;
}

/** Format a nonnegative number of seconds compactly (mirrors the terminal). */
export function formatRemaining(seconds: number): string {
  const total = Math.max(0, Math.ceil(Number.isFinite(seconds) ? seconds : 0));
  const hours = Math.floor(total / 3600);
  const minutes = Math.floor((total % 3600) / 60);
  const secs = total % 60;
  const pad = (n: number) => String(n).padStart(2, '0');
  if (hours > 0) return `${hours}h ${pad(minutes)}m`;
  if (minutes > 0) return `${minutes}m ${pad(secs)}s`;
  return `${secs}s`;
}

/**
 * Countdown for a deadline, or `null` when the gate is untimed.
 *
 * @param deadline Absolute deadline in Unix seconds (from `gate_presented`).
 * @param nowMs Current time in milliseconds (e.g. `Date.now()`).
 */
export function gateCountdown(
  deadline: number | null | undefined,
  nowMs: number,
): GateCountdown | null {
  if (deadline == null || !Number.isFinite(deadline)) return null;
  const remaining = Math.max(0, deadline - nowMs / 1000);
  const remainingSeconds = Math.ceil(remaining);
  return {
    remainingSeconds,
    expired: remaining <= 0,
    label: formatRemaining(remaining),
  };
}

/** Local wall-clock time of a deadline, for "times out at …" text. */
export function formatDeadlineClock(deadline: number): string {
  const date = new Date(deadline * 1000);
  if (Number.isNaN(date.getTime())) return 'an unrepresentable time';
  return date.toLocaleTimeString();
}
