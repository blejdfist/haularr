import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/paths', () => ({ base: '' }));

import { install } from '$lib/demo';
import { store } from '$lib/demo/store';
import { setAuthToken } from '$lib/api/client';

const realFetch = globalThis.fetch;
const send = (method: string, path: string, body?: unknown) =>
  fetch(`/api/v1${path}`, {
    method,
    headers: { Authorization: 'Bearer demo-token', 'Content-Type': 'application/json' },
    body: body ? JSON.stringify(body) : undefined,
  });
const get = (path: string) => send('GET', path).then((r) => r.json());
const jobWith = (status: string) => store.get().jobs.find((j) => j.status === status)!;

beforeEach(() => {
  install();
  store.reset(Date.parse('2026-01-01T12:00:00Z'));
});
afterEach(() => {
  globalThis.fetch = realFetch;
  setAuthToken(null);
});

describe('demo actions', () => {
  it('edit a source', async () => {
    const { id } = store.get().sources[0];
    const res = await send('PATCH', `/sources/${id}`, { name: 'Renamed' });
    expect(res.status).toBe(200);
    expect((await res.json()).name).toBe('Renamed');
    expect((await get(`/sources/${id}`)).name).toBe('Renamed');
    expect(store.get().logs.at(-1)).toMatchObject({ level: 'INFO', logger: 'haularr.demo' });
  });

  it('add and delete a label rule', async () => {
    const { id } = store.get().sources[0];
    const rule = { label: 'docs', temporary_directory: '/data/downloads/incoming', completed_directory: '/data/media/tv' };
    const res = await send('POST', `/sources/${id}/labels`, rule);
    expect(res.status).toBe(201);
    const created = await res.json();
    expect((await get(`/sources/${id}`)).label_rules.map((r: { id: string }) => r.id)).toContain(created.id);
    expect((await send('POST', `/sources/${id}/labels`, rule)).status).toBe(409);
    await send('PATCH', `/sources/${id}/labels/${created.id}`, { retention_days: 7 });
    await send('PATCH', `/sources/${id}/labels/${created.id}`, { retention_days: null });
    expect((await get(`/sources/${id}`)).label_rules.find((r: { id: string }) => r.id === created.id).retention_days).toBeNull();

    expect((await send('DELETE', `/sources/${id}/labels/${created.id}`)).status).toBe(204);
    expect((await get(`/sources/${id}`)).label_rules.map((r: { id: string }) => r.id)).not.toContain(created.id);
  });

  it('pause then resume a running job', async () => {
    const { id } = jobWith('running');
    const paused = await send('POST', `/jobs/${id}/pause`);
    expect(await paused.json()).toEqual({ status: 'paused', job_id: id });
    expect((await get(`/jobs/${id}`)).status).toBe('paused');
    const resumed = await send('POST', `/jobs/${id}/resume`);
    expect(await resumed.json()).toEqual({ status: 'queued', job_id: id });
    expect((await get(`/jobs/${id}`)).events.slice(-2).map((e: { kind: string }) => e.kind)).toEqual([
      'job.paused',
      'job.resumed',
    ]);
  });

  it('unsupported action is 404', async () => {
    const res = await send('POST', `/jobs/${jobWith('running').id}/cancel`);
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ detail: 'Not available in the demo' });
  });

  it('test buttons succeed', async () => {
    const { id } = store.get().sources[0];
    expect((await (await send('POST', `/sources/${id}/test`)).json()).ok).toBe(true);
    expect((await (await send('POST', '/libraries/test-config', {})).json()).ok).toBe(true);
  });
});
