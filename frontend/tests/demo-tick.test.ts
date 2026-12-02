import { describe, it, expect, vi, afterEach } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/paths', () => ({ base: '' }));

import { install } from '$lib/demo';
import { reduce } from '$lib/demo/reducer';
import { seed } from '$lib/demo/seed';
import type { DemoState } from '$lib/demo/state';
import { store } from '$lib/demo/store';

const MB = 1024 * 1024;
const NOW = 1_700_000_000_000;
const tick = (s: DemoState, ms = 1000) => reduce(s, { type: 'tick', now: s.now + ms });
const job = (s: DemoState, stage: string) => s.jobs.find((j) => j.stage === stage && j.status !== 'completed' && (j.status === 'running' || j.downloading))!;

afterEach(() => vi.useRealTimers());

describe('tick', () => {
  it('advances a seedbox download by its rate', () => {
    const s = seed(NOW);
    const before = job(s, 'source_download').stage_progress!.bytes_done!;
    const after = job(tick(s), 'source_download');
    expect(after.stage_progress!.bytes_done).toBe(before + job(s, 'source_download').stage_progress!.bps!);
    expect(after.stage_runs.find((r) => r.status === 'running')!.progress).toEqual(after.stage_progress);
  });

  it('wraps a finished download to zero', () => {
    const s = seed(NOW);
    const p = job(s, 'source_download').stage_progress!;
    p.bytes_done = p.bytes_total! - 1;
    expect(job(tick(s), 'source_download').stage_progress!.bytes_done).toBe(0);
  });

  it('fills transfer files in path order', () => {
    const s = seed(NOW);
    const before = job(s, 'transfer').download_bytes_done;
    const j = job(tick(s), 'transfer');
    expect(j.download_bytes_done).toBe(before + 14 * MB);
    const files = [...j.files].sort((a, b) => a.remote_relpath.localeCompare(b.remote_relpath));
    const states = files.map((f) => f.transfer_status);
    expect(states).toEqual([...states].sort((a, b) => ['completed', 'in_progress', 'pending'].indexOf(a) - ['completed', 'in_progress', 'pending'].indexOf(b)));
    expect(files.reduce((n, f) => n + f.bytes_received, 0)).toBe(j.download_bytes_done);
  });

  it('advances an extraction 90 MB per second and wraps', () => {
    const s = seed(NOW);
    const before = job(s, 'extract').stage_progress!.bytes_done!;
    expect(job(tick(s), 'extract').stage_progress!.bytes_done).toBe(before + 90 * MB);
    const p = job(s, 'extract').stage_progress!;
    p.bytes_done = p.bytes_total! - 1;
    expect(job(tick(s), 'extract').stage_progress!.bytes_done).toBe(0);
  });

  it('sets now, caps a long gap and writes no log for plain jobs', () => {
    const s = seed(NOW);
    const t = tick(s, 60_000);
    expect(t.now).toBe(NOW + 60_000);
    expect(job(t, 'transfer').download_bytes_done - job(s, 'transfer').download_bytes_done).toBe(14 * MB * 5);
    expect(t.logs.filter((l) => !l.message.includes('Paperclip'))).toEqual(s.logs);
  });

  it('install starts one one-second ticker', () => {
    vi.useFakeTimers({ now: NOW });
    store.reset(NOW);
    install();
    install();
    vi.advanceTimersByTime(3000);
    expect(store.get().now).toBe(NOW + 3000);
  });
});
