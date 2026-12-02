import { describe, it, expect } from 'vitest';

import { reduce } from '$lib/demo/reducer';
import { SCRIPTS } from '$lib/demo/scripts';
import { SHOWCASE_ID, seed } from '$lib/demo/seed';
import type { DemoState } from '$lib/demo/state';

const NOW = 1_700_000_000_000;
const tick = (s: DemoState) => reduce(s, { type: 'tick', now: s.now + 1000 });
const find = (s: DemoState, id: string) => s.jobs.find((j) => j.id === id)!;

/** Tick once a second, recording the job's (stage, status) each time it changes. */
function play(s: DemoState, id: string, seconds: number) {
  const seen: string[] = [];
  for (let i = 0; i < seconds; i++) {
    s = tick(s);
    const label = `${find(s, id).stage}/${find(s, id).status}`;
    if (seen.at(-1) !== label) seen.push(label);
  }
  return { s, seen };
}

describe('scripts', () => {
  it('showcase plays every stage and completes', () => {
    const { s, seen } = play(seed(NOW), SHOWCASE_ID, 120);
    const stages = ['check_library', 'transfer', 'verify', 'extract', 'move', 'inspect_import', 'import', 'cleanup'];
    expect(seen.slice(0, 2)).toEqual(['source_download/blocked', 'check_library/queued']);
    expect(seen).toEqual(expect.arrayContaining(stages.flatMap((st) => [`${st}/queued`, `${st}/running`])));
    const job = find(s, SHOWCASE_ID);
    expect(job.status).toBe('completed');
    expect(job.stage_runs.map((r) => r.status)).toEqual(Array(9).fill('succeeded'));
    expect(job.events.at(-1)!.kind).toBe('job.completed');
  });

  it('showcase restarts after its rest', () => {
    let s = seed(NOW);
    while (find(s, SHOWCASE_ID).status !== 'completed') s = tick(s);
    s = play(s, SHOWCASE_ID, 29).s;
    expect(find(s, SHOWCASE_ID).status).toBe('completed');
    s = tick(s);
    const job = find(s, SHOWCASE_ID);
    expect(job.stage).toBe('source_download');
    expect(job.stage_runs.length).toBeLessThanOrEqual(1);
    expect(job.files).toEqual([]);
  });

  it('a paused showcase stands still and resumes where it stopped', () => {
    let s = play(seed(NOW), SHOWCASE_ID, 20).s;
    const before = find(s, SHOWCASE_ID);
    const { stage, stage_progress } = structuredClone(before);
    s = reduce(s, { type: 'job.pause', now: s.now, id: SHOWCASE_ID });
    s = play(s, SHOWCASE_ID, 10).s;
    expect(find(s, SHOWCASE_ID)).toMatchObject({ stage, status: 'paused', stage_progress });
    s = reduce(s, { type: 'job.resume', now: s.now, id: SHOWCASE_ID });
    s = tick(s);
    expect(find(s, SHOWCASE_ID).stage).toBe(stage);
    expect(find(s, SHOWCASE_ID).status).not.toBe('paused');
    expect(find(s, SHOWCASE_ID).status).not.toBe('queued');
    s = play(s, SHOWCASE_ID, 120).s;
    expect(find(s, SHOWCASE_ID).status).toBe('completed');
  });

  it('a new script is a few lines', () => {
    const s = seed(NOW);
    const id = s.jobs[0].id;
    SCRIPTS[id] = { steps: [{ stage: 'check_library', seconds: 2 }, { stage: 'import', seconds: 2 }], rest: 5 };
    try {
      const { s: end, seen } = play(s, id, 10);
      expect(seen).toContain('check_library/running');
      expect(seen).toContain('import/running');
      expect(find(end, id).status).toBe('completed');
    } finally {
      delete SCRIPTS[id];
    }
  });
});
