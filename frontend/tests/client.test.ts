import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest';

vi.mock('$app/navigation', () => ({ goto: vi.fn() }));

import { client } from '../src/lib/api/gen/client.gen';
import { errorMessage, sdk, getAuthToken, setAuthToken } from '../src/lib/api/client';

describe('errorMessage', () => {
  it('uses a string detail', () =>
    expect(errorMessage({ detail: 'Job not found' }, 404)).toBe('Job not found'));
  it('joins validation errors', () =>
    expect(errorMessage({ detail: [{ msg: 'a' }, { msg: 'b' }] }, 422)).toBe('a; b'));
  it('falls back to the status', () => expect(errorMessage(null, 502)).toBe('HTTP 502'));
});

describe('401 handling', () => {
  beforeEach(() => {
    client.setConfig({ baseUrl: 'http://localhost' });
    setAuthToken('t');
    vi.stubGlobal(
      'fetch',
      vi.fn(async () => Response.json({ detail: 'Unauthorized' }, { status: 401 })),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it('clears the token outside /auth/', async () => {
    await expect(sdk.jobs.pause({ job_id: 'x' })).rejects.toThrow('Unauthorized');
    expect(getAuthToken()).toBeNull();
  });

  it('keeps the token for a failed login', async () => {
    await expect(sdk.auth.login({ credentials: { username: 'a', password: 'b' } })).rejects.toThrow('Unauthorized');
    expect(getAuthToken()).toBe('t');
  });
});
