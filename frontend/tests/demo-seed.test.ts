import { describe, it, expect } from 'vitest';
import { seed } from '$lib/demo/seed';

describe('demo seed', () => {
  it('has every job state', () => {
    const { jobs } = seed(0);
    expect(jobs).toHaveLength(17);
    const statuses = new Set(jobs.map((j) => j.status));
    for (const s of ['blocked', 'running', 'queued', 'paused', 'needs_attention', 'completed', 'skipped', 'cancelled'])
      expect(statuses).toContain(s);
  });

  it('sources use host', () => {
    const { sources } = seed(0);
    for (const s of sources) {
      expect(s.connection_config.host).toMatch(/^[a-z.-]+$/);
      expect(s.connection_config.url_path).toBe('/RPC2');
      expect(s.connection_config).not.toHaveProperty('url');
    }
  });

  it('is deterministic', () => {
    expect(seed(0)).toEqual(seed(0));
  });
});
