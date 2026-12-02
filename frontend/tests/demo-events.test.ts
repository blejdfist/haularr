import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/paths', () => ({ base: '' }));

import { install } from '$lib/demo';
import { store } from '$lib/demo/store';
import { demoFetch } from '$lib/demo/router';
import { setAuthToken } from '$lib/api/client';

const realFetch = globalThis.fetch;
const auth = { Authorization: 'Bearer demo-token' };

const open = (path: string, signal: AbortSignal) =>
  demoFetch(`/api/v1/events/${path}`, { headers: auth, signal });

async function data(res: Response): Promise<any> {
  const { value } = await res.body!.getReader().read();
  return JSON.parse(new TextDecoder().decode(value).replace(/^data: /, ''));
}

beforeEach(() => {
  vi.useFakeTimers();
  install();
  store.reset(Date.parse('2026-01-01T12:00:00Z'));
});
afterEach(() => {
  vi.useRealTimers();
  globalThis.fetch = realFetch;
  setAuthToken(null);
});

describe('demo event streams', () => {
  it('pause emits one job change', async () => {
    const ctrl = new AbortController();
    const res = await open('jobs', ctrl.signal);
    const job = store.get().jobs.find((j) => j.status === 'running')!;
    store.dispatch({ type: 'job.pause', now: Date.now(), id: job.id });
    expect(await data(res)).toMatchObject({ id: job.id, status: 'paused' });
    ctrl.abort();
  });

  it('log stream sends new entries with names', async () => {
    const ctrl = new AbortController();
    const res = await open('logs', ctrl.signal);
    const job = store.get().jobs.find((j) => j.status === 'running')!;
    store.dispatch({ type: 'job.pause', now: Date.now(), id: job.id });
    const event = await data(res);
    expect(event.entries).toHaveLength(1);
    expect(event.entries[0].message).toContain(job.id);
    expect(event.names[job.id]).toBe(job.title);
    ctrl.abort();
  });

  it('streams need the token', async () => {
    const res = await demoFetch('/api/v1/events/jobs');
    expect(res.status).toBe(401);
  });

  it('abort unsubscribes', async () => {
    const ctrl = new AbortController();
    const res = await open('logs', ctrl.signal);
    const reader = res.body!.getReader();
    ctrl.abort();
    expect((await reader.read()).done).toBe(true);
    expect(store.listenerCount()).toBe(0);
  });
});
