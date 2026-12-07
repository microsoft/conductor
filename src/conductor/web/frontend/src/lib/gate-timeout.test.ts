import { describe, expect, it } from 'vitest';
import { formatDeadlineClock, formatRemaining, gateCountdown } from './gate-timeout';

const DEADLINE = 1_700_000_000; // Unix seconds

describe('gateCountdown', () => {
  it('returns null for an untimed gate', () => {
    expect(gateCountdown(undefined, 0)).toBeNull();
    expect(gateCountdown(null, 0)).toBeNull();
    expect(gateCountdown(Number.NaN, 0)).toBeNull();
  });

  it('counts down from an absolute deadline with an explicit clock', () => {
    const c = gateCountdown(DEADLINE, (DEADLINE - 245) * 1000);
    expect(c).toEqual({ remainingSeconds: 245, expired: false, label: '4m 05s' });
  });

  it('rounds partial seconds up so it never shows 0s early', () => {
    const c = gateCountdown(DEADLINE, (DEADLINE - 0.2) * 1000);
    expect(c?.label).toBe('1s');
    expect(c?.expired).toBe(false);
  });

  it('is exactly expired at the deadline and never negative after it', () => {
    expect(gateCountdown(DEADLINE, DEADLINE * 1000)).toEqual({
      remainingSeconds: 0,
      expired: true,
      label: '0s',
    });
    expect(gateCountdown(DEADLINE, (DEADLINE + 3600) * 1000)?.remainingSeconds).toBe(0);
  });

  it('reflects a large forward clock jump (sleep/wake) on the next render', () => {
    const before = gateCountdown(DEADLINE, (DEADLINE - 7200) * 1000);
    const afterWake = gateCountdown(DEADLINE, (DEADLINE + 1) * 1000);
    expect(before?.label).toBe('2h 00m');
    expect(afterWake?.expired).toBe(true);
  });

  it('reflects a backward clock jump as more time left', () => {
    expect(gateCountdown(DEADLINE, (DEADLINE - 90_000) * 1000)?.label).toBe('25h 00m');
  });
});

describe('formatRemaining', () => {
  it('formats hours, minutes and seconds compactly', () => {
    expect(formatRemaining(0)).toBe('0s');
    expect(formatRemaining(59)).toBe('59s');
    expect(formatRemaining(60)).toBe('1m 00s');
    expect(formatRemaining(3725)).toBe('1h 02m');
    expect(formatRemaining(-5)).toBe('0s');
    expect(formatRemaining(Number.POSITIVE_INFINITY)).toBe('0s');
  });
});

describe('formatDeadlineClock', () => {
  it('renders a local clock time', () => {
    expect(formatDeadlineClock(DEADLINE)).toMatch(/\d/);
  });

  it('handles an unrepresentable deadline', () => {
    expect(formatDeadlineClock(1e20)).toBe('an unrepresentable time');
  });
});
