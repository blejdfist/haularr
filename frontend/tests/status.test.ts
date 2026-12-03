import { describe, it, expect } from 'vitest';
import { STATUS_GROUPS, groupOf, badgeColor, sourceHealth } from '../src/lib/status';

const ALL = [
  'queued', 'waiting', 'running', 'blocked', 'paused', 'needs_attention', 'completed', 'cancelled', 'skipped',
];

describe('status', () => {
  it('groups statuses', () => {
    expect(groupOf('blocked')).toBe('active');
    expect(groupOf('needs_attention')).toBe('failed');
    expect(groupOf('cancelled')).toBe('done');
    expect(groupOf('skipped')).toBe('skipped');
    expect(groupOf('bogus')).toBeNull();
  });
  it('maps every JobStatus to exactly one group', () => {
    for (const s of ALL) {
      const n = Object.values(STATUS_GROUPS).filter((g) => g.includes(s)).length;
      expect(n, s).toBe(1);
    }
    expect(Object.values(STATUS_GROUPS).flat().length).toBe(ALL.length);
  });
  it('badge colors', () => {
    expect(badgeColor('needs_attention')).toBe('red');
    expect(badgeColor('paused')).toBe('yellow');
    expect(badgeColor('running')).toBe('blue');
    expect(badgeColor('completed')).toBe('green');
    expect(badgeColor('skipped')).toBe('gray');
    expect(badgeColor('cancelled')).toBe('gray');
    expect(badgeColor('bogus')).toBe('gray');
  });
  it('source health', () => {
    expect(sourceHealth({ last_scan_at: null, last_scan_error: null })).toBe('never');
    expect(sourceHealth({ last_scan_at: '2026-11-23T00:00:00Z', last_scan_error: 'x' })).toBe('error');
    expect(sourceHealth({ last_scan_at: '2026-11-23T00:00:00Z', last_scan_error: null })).toBe('ok');
  });
});

import { parseUtc } from '../src/lib/status';
describe('parseUtc', () => {
  it('treats naive strings as UTC', () => {
    expect(parseUtc('2026-01-01T10:00:00').toISOString()).toBe('2026-01-01T10:00:00.000Z');
  });
  it('leaves Z and offsets alone', () => {
    expect(parseUtc('2026-01-01T10:00:00Z').toISOString()).toBe('2026-01-01T10:00:00.000Z');
    expect(parseUtc('2026-01-01T10:00:00+02:00').toISOString()).toBe('2026-01-01T08:00:00.000Z');
  });
});

import { jobIcon, runIcon } from '../src/lib/status';

describe('icons', () => {
  it('maps job statuses', () => {
    expect(jobIcon({ status: 'running' })).toBe('running');
    expect(jobIcon({ status: 'blocked', downloading: true })).toBe('running'); // downloading on the seedbox
    expect(jobIcon({ status: 'blocked' })).toBe('warning');
    expect(jobIcon({ status: 'paused' })).toBe('warning');
    expect(jobIcon({ status: 'queued' })).toBe('queued');
    expect(jobIcon({ status: 'needs_attention' })).toBe('failed');
    expect(jobIcon({ status: 'completed' })).toBe('done');
  });
  it('maps stage runs', () => {
    expect(runIcon(undefined)).toBe('pending');
    expect(runIcon('succeeded')).toBe('done');
    expect(runIcon('blocked')).toBe('warning');
    expect(runIcon('stopped')).toBe('skipped');
  });
});
