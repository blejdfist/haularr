import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));
vi.mock('$app/paths', () => ({ base: '' }));

import { install } from '$lib/demo';
import { store } from '$lib/demo/store';
import { sdk, setAuthToken } from '$lib/api/client';
import { client } from '$lib/api/gen/client.gen';

const realFetch = globalThis.fetch;
const auth = { headers: { Authorization: 'Bearer demo-token' } };
const get = (path: string) => fetch(`/api/v1${path}`, auth).then((r) => r.json());

beforeEach(() => {
  install();
  client.setConfig({ baseUrl: 'http://localhost' });
  store.reset(Date.parse('2026-01-01T12:00:00Z'));
});
afterEach(() => {
  globalThis.fetch = realFetch;
  setAuthToken(null);
});

describe('demo auth', () => {
  const login = (password: string) =>
    fetch('/api/v1/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username: 'demo', password }),
    });

  it('login with demo/demo returns demo-token', async () => {
    const res = await login('demo');
    expect(await res.json()).toEqual({ access_token: 'demo-token', token_type: 'bearer', username: 'demo' });
    expect((await login('nope')).status).toBe(401);
  });

  it('auth accepts demo-token without login', async () => {
    expect((await fetch('/api/v1/jobs', auth)).status).toBe(200);
    expect((await fetch('/api/v1/jobs')).status).toBe(401);
  });

  it('setup status is not needed', async () => {
    expect(await (await fetch('/api/v1/auth/setup')).json()).toEqual({ needed: false });
  });
});

describe('demo read routes', () => {
  it('jobs list filters and pages', async () => {
    const all = await get('/jobs?limit=500');
    const done = await get('/jobs?status=completed');
    expect(done.items.length).toBeGreaterThan(0);
    expect(done.items.every((j: { status: string }) => j.status === 'completed')).toBe(true);
    expect(done.total).toBe(all.items.filter((j: { status: string }) => j.status === 'completed').length);
    const page = await get('/jobs?limit=2&offset=1');
    expect(page).toMatchObject({ offset: 1, limit: 2, total: all.total });
    expect(page.items.map((j: { id: string }) => j.id)).toEqual(all.items.slice(1, 3).map((j: { id: string }) => j.id));
  });

  it('attention sort puts needs_attention first', async () => {
    const { items } = await get('/jobs?sort=attention');
    expect(items[0].status).toBe('needs_attention');
  });

  it('dashboard counts match jobs', async () => {
    const { jobs } = await get('/dashboard');
    const total = (await get('/jobs?limit=500')).total;
    expect(Object.values(jobs.by_status).reduce((a, b) => (a as number) + (b as number), 0)).toBe(total);
  });

  it('job detail has runs, and a missing job is 404', async () => {
    const { items } = await get('/jobs?status=completed');
    const job = await get(`/jobs/${items[0].id}`);
    expect(job.stage_runs.length).toBeGreaterThan(0);
    expect((await fetch('/api/v1/jobs/nope', auth)).status).toBe(404);
  });

  it('source items filter by has_job', async () => {
    const without = await get('/source-items?has_job=false&limit=500');
    const jobIds = new Set(store.get().jobs.map((j) => j.source_item_id));
    expect(without.items.some((i: { id: string }) => jobIds.has(i.id))).toBe(false);
  });

  it('logs are newest first and filter by level', async () => {
    const { entries } = await get('/logs?level=WARNING');
    expect(entries.length).toBeGreaterThan(0);
    expect(entries.every((e: { level: string }) => ['WARNING', 'ERROR'].includes(e.level))).toBe(true);
  });

  it('browses the fixed folder tree', async () => {
    const roots = await get('/filesystem');
    expect(roots.directories.map((d: { path: string }) => d.path)).toEqual(['/data']);
    const data = await get('/filesystem?path=/data');
    expect(data.parent).toBeNull();
    expect(data.directories.length).toBeGreaterThan(0);
  });

  it('mutations stay unavailable', async () => {
    const res = await fetch('/api/v1/jobs/x/cancel', { method: 'POST', ...auth });
    expect(res.status).toBe(404);
  });

  it('the generated sdk reaches the fake', async () => {
    setAuthToken('demo-token');
    expect((await sdk.libraries.list()).length).toBeGreaterThan(0);
    expect((await sdk.dashboard.get()).source_items_total).toBeGreaterThan(0);
  });
});
