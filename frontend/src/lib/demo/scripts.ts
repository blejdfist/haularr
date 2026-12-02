import type { JobStage, StageProgress } from '$lib/api/gen';
import { SHOWCASE_ID, SHOWCASE_SIZE, SHOWCASE_TITLE, releaseFiles } from './seed';
import type { DemoJob, DemoState } from './state';

export type Step = {
  stage: JobStage;
  /** a range is drawn once per loop */
  seconds: number | [min: number, max: number];
  /** `f` runs 0..1 while the stage runs; may also move job fields (files, bytes) */
  progress?: (f: number, job: DemoJob, seconds: number) => StageProgress;
  /** stored when the stage succeeds */
  finish?: StageProgress;
};
/** `rest` is the seconds between completing and playing again. */
export type Script = { steps: Step[]; rest: number };

/** Spread `done` transferred bytes over the job's files in path order. */
export function fillFiles(job: DemoJob, done: number) {
  for (const f of [...job.files].sort((a, b) => a.remote_relpath.localeCompare(b.remote_relpath))) {
    f.bytes_received = Math.max(0, Math.min(f.size_bytes, done));
    f.transfer_status =
      f.bytes_received === f.size_bytes ? 'completed' : f.bytes_received ? 'in_progress' : 'pending';
    done -= f.size_bytes;
  }
}

export const downloadProgress =
  (size: number, files: [string, number][]): Step['progress'] =>
  (f, _job, seconds) => ({
    bytes_done: Math.trunc(size * f),
    bytes_total: size,
    bps: f ? Math.trunc(size / seconds) : 0,
    message: '',
    files: files.map(([path, s]) => ({ path, size_bytes: s, done_bytes: Math.trunc(s * f) })),
  });

/** Adds the files on first call, then fills them as the transfer goes. */
export const transferFiles =
  (size: number, files: [string, number][]): Step['progress'] =>
  (f, job) => {
    if (!job.files.length)
      job.files = files.map(([path, s], i) => ({
        id: `${job.id}-file-${i}`,
        remote_relpath: path,
        size_bytes: s,
        bytes_received: 0,
        transfer_status: 'pending',
        verified_at: null,
      }));
    job.download_bytes_total = size;
    job.download_bytes_done = Math.trunc(size * f);
    fillFiles(job, job.download_bytes_done);
    return {
      file: files[Math.min(Math.trunc(f * files.length), files.length - 1)][0],
      bytes_done: job.download_bytes_done,
      bytes_total: size,
    };
  };

const files = releaseFiles(SHOWCASE_TITLE, SHOWCASE_SIZE, 5);
const mkv = `${SHOWCASE_TITLE.toLowerCase()}.mkv`;
const published = `/data/completed/tv/${SHOWCASE_TITLE}`;
const candidate = `${published}/${mkv}`;
const archive = { archive: files[0][0], files: null };

/** Job id to its script. A job with live behaviour is a seed row plus an entry here. */
export const SCRIPTS: Record<string, Script> = {
  [SHOWCASE_ID]: {
    rest: 30,
    steps: [
      { stage: 'source_download', seconds: [5, 10], progress: downloadProgress(SHOWCASE_SIZE, files) },
      {
        stage: 'check_library',
        seconds: 2,
        finish: { eligibility: 'eligible', library: 'Sonarr Demo (sonarr)', reason: 'Wanted by the library', evidence: {} },
      },
      { stage: 'transfer', seconds: [5, 10], progress: transferFiles(SHOWCASE_SIZE, files) },
      {
        stage: 'verify',
        seconds: 2.5,
        progress: (f, job) => {
          if (f >= 1)
            for (const file of job.files) Object.assign(file, { transfer_status: 'verified', verified_at: job.updated_at });
          return { files: files.map(([path]) => ({ path, result: 'checking' })) };
        },
        finish: { checks: files.length, files: files.map(([path]) => ({ path, result: 'crc32 ok', detail: '' })) },
      },
      {
        stage: 'extract',
        seconds: [5, 10],
        progress: (f) => ({ bytes_done: Math.trunc(SHOWCASE_SIZE * f), bytes_total: SHOWCASE_SIZE, archives: [archive] }),
        finish: { bytes_done: SHOWCASE_SIZE, bytes_total: SHOWCASE_SIZE, archives: [{ ...archive, files: [mkv] }] },
      },
      { stage: 'move', seconds: 1.5, finish: { published_path: published, files: [mkv] } },
      {
        stage: 'inspect_import',
        seconds: 1.5,
        finish: { candidates: [{ path: candidate, quality: 'WEBDL-1080p', rejection_reasons: [], media_id: 1, episode_ids: [1] }] },
      },
      { stage: 'import', seconds: 2, finish: { imported: [candidate], rejected: [], skipped: [], pending: false } },
      {
        stage: 'cleanup',
        seconds: 1.5,
        finish: {
          cleaned_a: `/data/incoming/tv/${SHOWCASE_TITLE}`,
          deleted_a: { count: files.length, bytes: SHOWCASE_SIZE },
          cleaned_b: published,
          deleted_b: { files: [], bytes: 0 },
          skipped_b: false,
        },
      },
    ],
  },
};

// mulberry32 on state.rng, so reducing stays deterministic
function random(state: DemoState) {
  state.rng = (state.rng + 0x6d2b79f5) | 0;
  let t = Math.imul(state.rng ^ (state.rng >>> 15), state.rng | 1);
  t ^= t + Math.imul(t ^ (t >>> 7), t | 61);
  return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
}

/** Bring every scripted job to where its script is, `state.now` seconds after its loop started. */
export function applyScripts(state: DemoState, prevNow = state.now): void {
  const iso = new Date(state.now).toISOString();
  for (const [id, script] of Object.entries(SCRIPTS)) {
    const job = state.jobs.find((j) => j.id === id);
    if (!job) continue;
    const item = state.items.find((i) => i.id === job.source_item_id);
    const event = (kind: string, message: string, stage: JobStage | null = null) => {
      job.events.push({ id: `${id}-event-${job.events.length}`, created_at: iso, severity: 'info', kind, stage, message, details: {} });
      state.logs.push({ seq: state.seq++, timestamp: iso, level: 'INFO', logger: 'haularr.demo', message: `${message} (${job.title})` });
    };
    // every stage after the seedbox download waits queued for a second first
    const queue = (s: Step) => (s.stage === 'source_download' ? 0 : 1);
    const length = (secs: number[]) => script.steps.reduce((n, s, i) => n + queue(s) + secs[i], 0);

    let loop = state.loops[id];
    // a paused job stands still: push its loop forward by the time that passed
    if (loop && job.status === 'paused') {
      loop.start += state.now - prevNow;
      continue;
    }
    if (!loop || state.now - loop.start >= (length(loop.secs) + script.rest) * 1000) {
      const secs = script.steps.map((s) =>
        typeof s.seconds === 'number' ? s.seconds : s.seconds[0] + random(state) * (s.seconds[1] - s.seconds[0]),
      );
      loop = state.loops[id] = { start: state.now, secs };
      Object.assign(job, {
        stage: script.steps[0].stage,
        status: 'blocked',
        reason: 'source_not_ready',
        downloading: true,
        created_at: iso,
        ended_at: null,
        download_bytes_total: 0,
        download_bytes_done: 0,
        stage_runs: [],
        files: [],
        events: [],
      });
      if (item) Object.assign(item, { source_status: 'active', completed_at: null });
      event('job.created', 'Job created');
    }

    const elapsed = (state.now - loop.start) / 1000;
    let at = 0;
    script.steps.forEach((step, i) => {
      const began = at;
      const runAt = began + queue(step);
      const end = runAt + loop.secs[i];
      at = end;
      if (elapsed < began) return;
      job.updated_at = iso;
      if (elapsed < runAt) {
        Object.assign(job, { stage: step.stage, status: 'queued', reason: null, downloading: false });
        return;
      }
      let run = job.stage_runs[i];
      if (!run) {
        const download = step.stage === 'source_download';
        Object.assign(job, { stage: step.stage, downloading: download });
        run = {
          id: `${id}-run-${i}`,
          stage: step.stage,
          attempt: 1,
          status: 'running',
          started_at: iso,
          ended_at: null,
          reason: null,
          reason_detail: null,
          progress: step.progress?.(0, job, loop.secs[i]) ?? {},
        };
        job.stage_runs.push(run);
        event('stage.started', `Stage ${step.stage} started`, step.stage);
      }
      if (run.status !== 'running') return;
      const download = step.stage === 'source_download';
      Object.assign(job, { status: download ? 'blocked' : 'running', reason: download ? 'source_not_ready' : null });
      if (elapsed < end) {
        run.progress = step.progress?.((elapsed - runAt) / loop.secs[i], job, loop.secs[i]) ?? run.progress;
        return;
      }
      const last = step.progress?.(1, job, loop.secs[i]);
      Object.assign(run, { status: 'succeeded', ended_at: iso, progress: step.finish ?? last ?? run.progress });
      if (step.stage === 'source_download') {
        Object.assign(job, { status: 'queued', reason: null, downloading: false });
        if (item) Object.assign(item, { source_status: 'completed', completed_at: iso });
      }
      event('stage.completed', `Stage ${step.stage} finished`, step.stage);
    });

    if (elapsed >= length(loop.secs) && job.status !== 'completed') {
      Object.assign(job, { status: 'completed', reason: null, ended_at: iso });
      event('job.completed', 'Job completed');
    }
    job.stage_progress = job.stage_runs.find((r) => r.status === 'running')?.progress ?? null;
  }
}
