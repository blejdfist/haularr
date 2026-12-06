import type { Step, StepState } from '$lib/components/steps/types';
import { REASON_LABELS } from './status';

/** Backend job stages grouped into the phases shown to the user. */
export const PHASES = [
  { key: 'download', label: 'Download', stages: ['source_download'] },
  { key: 'library', label: 'Library', stages: ['check_library'] },
  { key: 'transfer', label: 'Transfer', stages: ['transfer'] },
  { key: 'verify', label: 'Verify', stages: ['verify'] },
  { key: 'unpack', label: 'Unpack', stages: ['extract', 'move'] },
  { key: 'import', label: 'Import', stages: ['inspect_import', 'import'] },
  { key: 'finish', label: 'Finish', stages: ['cleanup'] },
];

const STATE: Record<string, StepState> = {
  running: 'active',
  queued: 'active',
  waiting: 'queued', // claimed, no free task slot yet: nothing runs, but nothing is stuck
  blocked: 'waiting', // except while downloading on the seedbox, see jobSteps
  paused: 'waiting',
  needs_attention: 'failed',
  cancelled: 'failed',
  skipped: 'skipped', // stopped on purpose at its stage, e.g. already in the library
};

/** Stages that report byte progress; while active they start at 0% instead of showing no progress. */
const METERED = ['source_download', 'transfer', 'extract'];

type JobLike = {
  status: string;
  stage: string;
  downloading?: boolean;
  reason?: string | null;
  reason_detail?: string | null;
  stages?: string[]; // the backend stages this job goes through; a phase none of them belong to is hidden
};

/** The line saying why the job is stuck. */
export function reasonFor(job: JobLike): string | undefined {
  if (job.status === 'cancelled') return 'Cancelled';
  if (job.status === 'paused') return 'Paused';
  if (!job.reason || job.downloading) return undefined;
  return REASON_LABELS[job.reason] ?? job.reason;
}

/** What happened, when it says more than the reason line. */
export function detailFor(job: JobLike): string | undefined {
  const reason = reasonFor(job);
  return reason && job.reason_detail !== reason ? (job.reason_detail ?? undefined) : undefined;
}

export function jobSteps(job: JobLike, progress?: number): Step[] {
  const state = job.downloading ? 'active' : STATE[job.status];
  const phases = job.stages ? PHASES.filter((p) => p.stages.some((s) => job.stages!.includes(s))) : PHASES;
  const cur = Math.max(0, phases.findIndex((p) => p.stages.includes(job.stage)));
  return phases.map((p, i): Step => {
    const base = { key: p.key, label: p.label };
    // Unknown status (completed) means the job is finished.
    if (!state || i < cur) return { ...base, state: 'done' };
    if (i > cur) return { ...base, state: 'pending' };
    // Live progress (seedbox download, transfer or extract) belongs to whichever phase is running.
    if (state === 'active') return { ...base, state, progress: progress ?? (METERED.includes(job.stage) ? 0 : undefined) };
    return { ...base, state, reason: reasonFor(job), detail: detailFor(job) };
  });
}

type RunLike = { stage: string; started_at: string | null };

/**
 * The run that describes each stage's current state. Runs are replayed in
 * start order; a stage starting again (retry, retry-import, restart) opens a
 * new pass, so runs of the stages after it belong to the old pass and drop out.
 * Attempt numbers are useless here: restart resets them.
 */
export function currentRuns<R extends RunLike>(runs: R[]): Map<string, R> {
  const order = PHASES.flatMap((p) => p.stages);
  const latest = new Map<string, R>();
  // Same start time (e.g. second resolution): fall back to pipeline order.
  const sorted = [...runs].sort(
    (a, b) => (a.started_at ?? '').localeCompare(b.started_at ?? '') || order.indexOf(a.stage) - order.indexOf(b.stage),
  );
  for (const r of sorted) {
    for (const st of order.slice(order.indexOf(r.stage) + 1)) latest.delete(st);
    latest.set(r.stage, r);
  }
  return latest;
}

export type RateSample = { got: number; t: number };

/**
 * Byte rate (per second) over the last `window` ms of samples, for ETAs.
 * Only points where the count changed are kept, and a lone starting point slides
 * forward while nothing moves, so idle time before the transfer starts (or
 * before the drawer saw it move) doesn't drag the rate down.
 */
export function trackRate(
  samples: RateSample[],
  got: number,
  t: number,
  window = 20_000,
): { samples: RateSample[]; rate?: number } {
  const last = samples.at(-1);
  let s: RateSample[];
  if (!last || got < last.got) s = [{ got, t }]; // first sample, or counter restarted
  else if (got === last.got) s = samples.length === 1 ? [{ got, t }] : samples;
  else s = [...samples, { got, t }];
  s = s.filter((x, i) => x.t >= t - window || i >= s.length - 2);
  const a = s[0];
  const b = s[s.length - 1];
  return { samples: s, rate: s.length > 1 && b.t > a.t ? (b.got - a.got) / ((b.t - a.t) / 1000) : undefined };
}
