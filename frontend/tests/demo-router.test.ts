import { describe, it, expect, vi, afterEach } from 'vitest';
import { demoFetch, route, json } from '$lib/demo/router';
import { install } from '$lib/demo';

const realFetch = globalThis.fetch;
afterEach(() => {
  globalThis.fetch = realFetch;
});

describe('demo router', () => {
  it('unknown api route is 404 and never reaches the network', async () => {
    const stub = vi.fn();
    globalThis.fetch = stub;
    install();
    const res = await fetch('/api/v1/nope');
    expect(res.status).toBe(404);
    expect(await res.json()).toEqual({ detail: 'Not available in the demo' });
    expect(stub).not.toHaveBeenCalled();
  });

  it('matches path params and accepts Request or url+init', async () => {
    route('POST', '/api/v1/x/{id}', ({ params, body }) => json({ id: params.id, body }));
    const want = { id: '7', body: { a: 1 } };
    const a = await demoFetch(new Request('http://h/api/v1/x/7', { method: 'POST', body: '{"a":1}' }));
    const b = await demoFetch('/api/v1/x/7', { method: 'POST', body: '{"a":1}' });
    expect(await a.json()).toEqual(want);
    expect(await b.json()).toEqual(want);
  });
});
