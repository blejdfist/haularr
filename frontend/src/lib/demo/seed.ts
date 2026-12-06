import type {
  JobEventResponse,
  JobFileResponse,
  JobStage,
  JobStatus,
  LabelRuleResponse,
  LibraryResponse,
  Reason,
  SourceItemDetailResponse,
  SourceResponse,
  StageProgress,
  StageRunResponse,
} from '$lib/api/gen';
import type { DemoJob, DemoState } from './state';

const MB = 1024 ** 2;
const GB = 1024 ** 3;
const MIN = 60_000;

const STAGES: JobStage[] = [
  'source_download',
  'check_library',
  'transfer',
  'verify',
  'extract',
  'move',
  'inspect_import',
  'import',
  'cleanup',
];
const TERMINAL: JobStatus[] = ['completed', 'cancelled', 'skipped'];

export const SHOWCASE_ID = '00000000-0000-4000-8000-000000000001';
export const SHOWCASE_TITLE = 'Paperclip.Odyssey.S01E01.1080p.WEB.h264';
export const SHOWCASE_SIZE = Math.trunc(4.2 * GB);

type Extra = {
  done?: number;
  bps?: number;
  files?: number;
  ago?: number;
  retry?: boolean;
  reason?: string;
  why?: [Reason, string];
};
type Row = [
  title: string,
  label: string,
  source: 'alpha' | 'backup',
  size: number,
  stage: JobStage,
  status: JobStatus,
  extra: Extra,
];

// Adding a job to the demo is adding a row here. Titles are invented.
const JOBS: Row[] = [
  ['Watching.Paint.Dry.S02E05.1080p.WEB.h264', 'tv', 'alpha', Math.trunc(2.1 * GB), 'source_download', 'blocked', { done: 0.35, bps: 6 * MB, why: ['source_not_ready', ''] }],
  ['Beige.The.Movie.2024.2160p.WEB-DL.DDP5.1.HDR.H265', 'movies', 'alpha', 18 * GB, 'source_download', 'blocked', { done: 0.08, bps: 22 * MB, why: ['source_not_ready', ''] }],
  ['Spreadsheet.Stories.S01.1080p.BluRay.x264', 'tv', 'alpha', Math.trunc(9.6 * GB), 'transfer', 'running', { done: 0.42, bps: 14 * MB, files: 8 }],
  ['The.Waiting.Room.2023.1080p.BluRay.x264', 'movies', 'alpha', Math.trunc(8.4 * GB), 'extract', 'running', { done: 0.6, bps: 90 * MB }],
  ['Grass.Growing.Live.S03E01.720p.HDTV.x264', 'tv', 'alpha', 900 * MB, 'check_library', 'queued', {}],
  ['Tax.Form.Detectives.S04E02.1080p.WEB.h264', 'manual', 'alpha', Math.trunc(1.8 * GB), 'check_library', 'blocked', { why: ['approval', 'Waiting for you to start it'] }],
  ['Meetings.That.Could.Have.Been.Emails.S01E08.1080p.WEB.h264', 'tv', 'alpha', Math.trunc(1.6 * GB), 'check_library', 'blocked', { reason: 'Series not found in Sonarr Demo', why: ['not_in_library', 'Not in library'] }],
  ['The.Stapler.2022.1080p.WEB-DL.DDP5.1.H264', 'movies', 'alpha', Math.trunc(5.2 * GB), 'transfer', 'blocked', { done: 0.71, retry: true, why: ['error', 'Timed out reading from ftp.seedbox-alpha.invalid'] }],
  ['Great.Beige.Walls.S02.720p.WEB.h264', 'tv', 'alpha', Math.trunc(6.3 * GB), 'transfer', 'paused', { done: 0.18, files: 6 }],
  ['Queue.Masters.S05E10.1080p.WEB.h264', 'tv', 'alpha', Math.trunc(2.4 * GB), 'import', 'needs_attention', { why: ['rejected', 'Sonarr rejected the file: Not an upgrade for existing episode file'] }],
  ['Elevator.Music.2021.1080p.BluRay.x264', 'movies', 'alpha', Math.trunc(7.9 * GB), 'verify', 'needs_attention', { why: ['error', 'elevator.music.2021.1080p.bluray.x264.rar: CRC mismatch (expected 3fa9c210, got 0be14d77)'] }],
  ['Toast.Inspectors.S01E04.1080p.WEB.h264', 'tv', 'backup', Math.trunc(1.5 * GB), 'transfer', 'blocked', { why: ['not_configured', 'Done on seedbox — no fetch configured'] }],
  ['Small.Talk.S01E03.1080p.WEB.h264', 'tv', 'alpha', Math.trunc(1.9 * GB), 'cleanup', 'completed', { ago: 3 }],
  ['Dial.Tone.2020.1080p.BluRay.x264', 'movies', 'alpha', Math.trunc(9.1 * GB), 'cleanup', 'completed', { ago: 20 }],
  ['Filing.Cabinets.of.the.World.S02E04.1080p.WEB.h264', 'tv', 'alpha', Math.trunc(1.7 * GB), 'check_library', 'skipped', { ago: 40, reason: 'Episode already in Sonarr Demo', why: ['already_in_library', 'Already in library'] }],
  ['Puddle.Watch.S01E01.720p.WEB.h264', 'tv', 'backup', 800 * MB, 'transfer', 'cancelled', { ago: 75, done: 0.3 }],
];

// Torrents on the sources that never became jobs.
const LOOSE_ITEMS: [title: string, labels: string[], verdict: string][] = [
  ['Fridge.Hum.Recordings.Vol.3.FLAC', ['music'], 'not_eligible'],
  ['Gravel.A.Documentary.2019.720p.WEB', [], 'no_label'],
  ['Bus.Timetables.Explained.S01.Complete.480p.DVDRip', ['tv'], 'ignored'],
];

/** Fake release contents: a split RAR set, or one .mkv for small releases. */
export function releaseFiles(title: string, size: number, n: number): [string, number][] {
  const base = title.toLowerCase();
  if (n <= 1) return [[`${title}/${base}.mkv`, size]];
  const part = Math.trunc(size / n);
  const names = [
    `${title}/${base}.rar`,
    ...Array.from({ length: n - 1 }, (_, i) => `${title}/${base}.r${String(i).padStart(2, '0')}`),
  ];
  return names
    .map((name, i): [string, number] => [name, i < n - 1 ? part : size - part * (n - 1)])
    .sort((a, b) => (a[0] < b[0] ? -1 : 1));
}

/** What a stage run's progress looks like for this stage. */
function stageProgress(
  stage: JobStage,
  size: number,
  files: [string, number][],
  x: Extra,
  library: LibraryResponse,
): StageProgress {
  const done = x.done ?? 1;
  if (stage === 'source_download')
    return {
      bytes_done: Math.trunc(size * done),
      bytes_total: size,
      bps: x.bps ?? 0,
      message: '',
      files: files.map(([path, s]) => ({ path, size_bytes: s, done_bytes: Math.trunc(s * done) })),
    };
  if (stage === 'check_library')
    return {
      eligibility: 'eligible',
      library: `${library.name} (${library.adapter_type})`,
      reason: x.reason ?? 'Wanted by the library',
      evidence: {},
    };
  if (stage === 'verify')
    return {
      files: files.map(([path], i) => {
        const bad = x.why && i === files.length - 1;
        return { path, result: bad ? 'failed' : 'crc32 ok', detail: bad ? x.why![1] : '' };
      }),
    };
  if (stage === 'extract')
    return {
      bytes_done: Math.trunc(size * done),
      bytes_total: size,
      archives: [{ archive: files[0][0], files: null }],
    };
  return {};
}

const RUN_STATUS: Partial<Record<JobStatus, string>> = {
  running: 'running',
  needs_attention: 'needs_attention',
  completed: 'succeeded',
  skipped: 'skipped',
  cancelled: 'failed',
  paused: 'running',
};

export function seed(now: number): DemoState {
  let seq = 0;
  const uid = (kind: number, n: number) =>
    `00000000-0000-4000-${kind.toString(16).padStart(4, '0')}-${n.toString(16).padStart(12, '0')}`;
  const nextId = () => uid(0x9, ++seq);
  const at = (minutesAgo: number) => new Date(now - minutesAgo * MIN).toISOString();

  const libraries: LibraryResponse[] = [
    { id: uid(1, 1), name: 'Sonarr Demo', adapter_type: 'sonarr', base_url: 'http://sonarr.demo.invalid:8989', api_key_secret_ref: '***', enabled: true, options: {} },
    { id: uid(1, 2), name: 'Radarr Demo', adapter_type: 'radarr', base_url: 'http://radarr.demo.invalid:7878', api_key_secret_ref: '***', enabled: true, options: {} },
  ];
  const [sonarr, radarr] = libraries;

  const rule = (n: number, sourceId: string, label: string, lib: LibraryResponse, auto = true): LabelRuleResponse => ({
    id: uid(3, n),
    source_id: sourceId,
    label,
    priority: 0,
    enabled: true,
    automatic_processing: auto,
    temporary_directory: `/data/incoming/${label}`,
    completed_directory: `/data/completed/${label}`,
    library_instance_id: lib.id,
    transfer_override_id: null,
    retention_days: null,
  });
  const source = (n: number, name: string, host: string, days: number, lastScanMin: number, error: string | null): SourceResponse => ({
    id: uid(2, n),
    name,
    adapter_type: 'rtorrent',
    enabled: true,
    connection_config: { host, port: 443, url_path: '/RPC2', use_tls: true, tls_verify: true, username: 'demo' },
    has_credential: false,
    default_transfer_id: null,
    poll_interval: 30,
    onboarding_state: 'completed',
    initial_scan_at: at(days * 24 * 60),
    last_scan_at: at(lastScanMin),
    last_scan_error: error,
    created_at: at(days * 24 * 60),
    fetch: null,
    label_rules: [],
  });
  const alpha = source(1, 'Seedbox Alpha', 'seedbox-alpha.invalid', 12, 1 / 3, null);
  const backup = source(2, 'Backup Box', 'backup-box.invalid', 30, 4, 'Connection refused (backup-box.invalid:443)');
  alpha.default_transfer_id = uid(7, 1);
  alpha.fetch = {
    type: 'ftps',
    auth: 'password',
    host: 'ftp.seedbox-alpha.invalid',
    port: 21,
    username: 'demo',
    tls_verify: true,
    path_mappings: [{ source_prefix: '/home/demo/downloads', remote_prefix: '/downloads' }],
    has_password: true,
    has_key: false,
    host_fingerprint: '',
  };
  const rules = {
    'alpha/tv': rule(1, alpha.id, 'tv', sonarr),
    'alpha/movies': rule(2, alpha.id, 'movies', radarr),
    'alpha/manual': rule(3, alpha.id, 'manual', sonarr, false),
    'backup/tv': rule(4, backup.id, 'tv', sonarr),
  };
  alpha.label_rules = [rules['alpha/manual'], rules['alpha/movies'], rules['alpha/tv']];
  backup.label_rules = [rules['backup/tv']];
  const sources = { alpha, backup };

  const items: SourceItemDetailResponse[] = [];
  const jobs: DemoJob[] = [];

  const addItem = (
    n: number,
    src: SourceResponse,
    title: string,
    labels: string[],
    over: Partial<SourceItemDetailResponse>,
  ) => {
    const item: SourceItemDetailResponse = {
      id: uid(4, n),
      source_id: src.id,
      source_name: src.name,
      remote_id: `DEMO${n.toString(16).toUpperCase().padStart(36, '0')}`,
      title,
      labels,
      label: src.label_rules.find((r) => labels.includes(r.label))?.label ?? null,
      source_status: 'completed',
      remote_path: `/home/demo/downloads/${title}`,
      size_bytes: 0,
      completed_at: null,
      first_seen_at: at(0),
      last_seen_at: at(0),
      last_eligibility: 'eligible',
      eligible_rule_id: null,
      ignored_at: null,
      media_matches: [],
      eligibility_checks: [],
      ...over,
    };
    items.push(item);
    return item;
  };

  const snapshot = (src: SourceResponse, r: LabelRuleResponse, title: string) => ({
    source_id: src.id,
    source_name: src.name,
    label: r.label,
    transfer_id: src.default_transfer_id,
    library_instance_id: r.library_instance_id,
    temporary_directory: r.temporary_directory,
    completed_directory: r.completed_directory,
    title,
    approved: r.automatic_processing,
  });

  JOBS.forEach(([title, label, srcKey, size, stage, status, x], i) => {
    const src = sources[srcKey];
    const r = rules[`${srcKey}/${label}` as keyof typeof rules];
    const library = r.library_instance_id === radarr.id ? radarr : sonarr;
    const created = (x.ago ?? 0) + 30 + i * 7;
    const downloading = stage === 'source_download';
    const stageIdx = STAGES.indexOf(stage);
    const files = releaseFiles(title, size, x.files ?? (size < 3 * GB ? 1 : 5));
    const item = addItem(i + 1, src, title, [label], {
      source_status: downloading ? 'active' : 'completed',
      size_bytes: size,
      completed_at: downloading ? null : at(created),
      first_seen_at: at(created),
      eligible_rule_id: r.id,
    });

    const why: [Reason | null, string] = x.why ?? [null, ''];
    const transferred = stage === 'transfer' ? Math.trunc(size * (x.done ?? 0)) : stageIdx > 2 ? size : 0;
    const ended = TERMINAL.includes(status) ? at(x.ago ?? 0) : null;

    const jobFiles: JobFileResponse[] = [];
    if (stageIdx >= 2) {
      let left = transferred;
      for (const [path, fsize] of files) {
        const got = Math.min(fsize, left);
        left -= got;
        const state =
          stageIdx > 3 ? 'verified' : got === fsize ? 'completed' : got && status === 'running' ? 'in_progress' : 'pending';
        jobFiles.push({ id: nextId(), remote_relpath: path, size_bytes: fsize, bytes_received: got, transfer_status: state, verified_at: null });
      }
    }

    const events: JobEventResponse[] = [];
    const event = (min: number, kind: string, message: string, stg: string | null, severity = 'info') =>
      events.push({ id: nextId(), created_at: at(min), severity, kind, stage: stg, message, details: {} });
    event(created, 'job.created', `Job created for tag '${label}'`, null);

    const runs: StageRunResponse[] = [];
    let t = created;
    for (const s of STAGES.slice(0, stageIdx + 1)) {
      const current = s === stage;
      let runStatus: string | undefined = 'succeeded';
      if (current) runStatus = downloading ? 'running' : x.retry ? 'failed' : RUN_STATUS[status];
      if (runStatus === undefined) break; // queued / blocked: stage not started yet
      t -= 2;
      const open = runStatus === 'running';
      const [reason, detail] = current && !open ? why : [null, ''];
      runs.push({
        id: nextId(),
        stage: s,
        attempt: 1,
        status: runStatus,
        started_at: at(t),
        ended_at: open ? null : at(t - 1),
        reason,
        reason_detail: detail || null,
        progress: stageProgress(s, size, files, current ? x : {}, library),
      });
      if (!current) event(t, 'stage.completed', `Stage ${s} finished`, s);
    }
    if (x.retry || status === 'needs_attention')
      event(1, 'stage.error', why[1], stage, x.retry ? 'warning' : 'error');

    jobs.push({
      id: uid(5, i + 2),
      source_item_id: item.id,
      rule_id: r.id,
      status,
      stage,
      downloading: downloading && status === 'blocked' && why[0] === 'source_not_ready',
      source_removed: false,
      attempts: x.retry ? 2 : 1,
      priority: 0,
      config_snapshot: snapshot(src, r, title),
      next_run_at: x.retry ? at(-2) : null,
      created_at: at(created),
      updated_at: ended ?? at(0),
      ended_at: ended,
      reason: why[0],
      reason_detail: why[1] || null,
      download_bytes_total: stageIdx >= 2 ? size : 0,
      download_bytes_done: transferred,
      title,
      source_name: src.name,
      label,
      library_name: library.name,
      stages: STAGES,
      stage_runs: runs,
      files: jobFiles,
      events: events.sort((a, b) => a.created_at.localeCompare(b.created_at)),
      stage_progress: runs.find((run) => run.status === 'running')?.progress ?? null,
    });
  });

  // The showcase job waits at the seedbox, ready to be played.
  const r = rules['alpha/tv'];
  const showcaseItem = addItem(JOBS.length + 1, alpha, SHOWCASE_TITLE, ['tv'], {
    source_status: 'active',
    size_bytes: SHOWCASE_SIZE,
    eligible_rule_id: r.id,
  });
  jobs.push({
    id: SHOWCASE_ID,
    source_item_id: showcaseItem.id,
    rule_id: r.id,
    status: 'blocked',
    stage: 'source_download',
    downloading: true,
    source_removed: false,
    attempts: 1,
    priority: 0,
    config_snapshot: snapshot(alpha, r, SHOWCASE_TITLE),
    next_run_at: null,
    created_at: at(0),
    updated_at: at(0),
    ended_at: null,
    reason: 'source_not_ready',
    reason_detail: null,
    download_bytes_total: 0,
    download_bytes_done: 0,
    title: SHOWCASE_TITLE,
    source_name: alpha.name,
    label: 'tv',
    library_name: sonarr.name,
    stages: STAGES,
    stage_runs: [],
    files: [],
    events: [],
    stage_progress: null,
  });

  LOOSE_ITEMS.forEach(([title, labels, verdict], j) =>
    addItem(JOBS.length + 2 + j, alpha, title, labels, {
      size_bytes: (j + 2) * GB,
      completed_at: at((j + 1) * 24 * 60),
      last_eligibility: verdict,
      ignored_at: verdict === 'ignored' ? at(0) : null,
    }),
  );

  const startup: [string, string, string][] = [
    ['INFO', 'app.main', 'Haularr demo started'],
    ['INFO', 'app.demo', 'Demo data seeded (log in as demo / demo)'],
    ['INFO', 'app.services.discovery', 'Scanned Seedbox Alpha: 20 items'],
    ['WARNING', 'app.services.discovery', 'Backup Box: Connection refused (backup-box.invalid:443)'],
  ];
  const logs = startup.map(([level, logger, message], k) => ({
    seq: ++seq,
    timestamp: at(startup.length - k),
    level,
    logger,
    message,
  }));

  return {
    now,
    rng: 1,
    seq: seq + 1,
    loops: {},
    sources: [alpha, backup],
    libraries,
    items,
    jobs,
    settings: {
      max_concurrent_download_jobs: 3,
      max_concurrent_background_tasks: 2,
      max_concurrent_simple_tasks: 8,
      completed_history_days: 14,
      discovery_interval_seconds: 30,
      retry_limit: 5,
      stage_lease_seconds: 90,
    },
    logs,
  };
}
