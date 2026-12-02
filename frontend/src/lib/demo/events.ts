import type { JobChangeResponse, LogEntryResponse, LogEventResponse } from '$lib/api/gen';
import type { DemoJob, DemoState } from './state';

const LEVELS = ['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL'];
const UUID = /[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}/g;

/** Log entries at or above `level` that contain `search`, as `GET /logs` filters them. */
export function filterLogs(entries: LogEntryResponse[], level?: string | null, search?: string | null) {
  const min = LEVELS.indexOf((level ?? '').toUpperCase());
  const needle = search?.toLowerCase();
  return entries.filter(
    (e) =>
      LEVELS.indexOf(e.level) >= min &&
      (!needle || e.message.toLowerCase().includes(needle) || e.logger.toLowerCase().includes(needle)),
  );
}

/** Titles of the records whose ids appear in the entries' messages. */
export function logNames(state: DemoState, entries: LogEntryResponse[]): Record<string, string> {
  const named = new Map<string, string>([
    ...state.sources.map((s): [string, string] => [s.id, s.name]),
    ...state.libraries.map((l): [string, string] => [l.id, l.name]),
    ...state.items.map((i): [string, string] => [i.id, i.title]),
    ...state.jobs.map((j): [string, string] => [j.id, j.title ?? '']),
  ]);
  const names: Record<string, string> = {};
  for (const id of entries.flatMap((e) => e.message.match(UUID) ?? [])) {
    if (named.get(id)) names[id] = named.get(id)!;
  }
  return names;
}

export function jobChange(job: DemoJob): JobChangeResponse {
  const live = job.status === 'running' || job.downloading;
  const [done, total] =
    job.stage === 'transfer'
      ? [job.download_bytes_done, job.download_bytes_total]
      : [job.stage_progress?.bytes_done ?? 0, job.stage_progress?.bytes_total ?? 0];
  let files: Record<string, number> | null = null;
  if (live) {
    files = {};
    for (const f of job.files) files[f.transfer_status] = (files[f.transfer_status] ?? 0) + 1;
  }
  return {
    id: job.id,
    status: job.status,
    stage: job.stage,
    downloading: job.downloading,
    reason: job.reason,
    reason_detail: job.reason_detail,
    download_bytes_done: job.download_bytes_done,
    download_bytes_total: job.download_bytes_total,
    stage_progress: job.stage_progress,
    progress: live && total ? Math.round((done * 100) / total) : null,
    files,
  };
}

export function changedJobs(prev: DemoState, next: DemoState): JobChangeResponse[] {
  const before = new Map(prev.jobs.map((j) => [j.id, JSON.stringify(jobChange(j))]));
  return next.jobs.map(jobChange).filter((c) => before.get(c.id) !== JSON.stringify(c));
}

export function newLogs(prev: DemoState, next: DemoState, level?: string | null, search?: string | null) {
  const entries = filterLogs(
    next.logs.filter((e) => e.seq >= prev.seq),
    level,
    search,
  );
  return entries.length ? ({ entries, names: logNames(next, entries) } satisfies LogEventResponse) : null;
}

/** An event stream fed by `subscribe`; it unsubscribes and closes when `signal` aborts. */
export function sse(
  signal: AbortSignal | undefined,
  subscribe: (send: (event: unknown) => void) => () => void,
): Response {
  const enc = new TextEncoder();
  let stop = () => {};
  const body = new ReadableStream<Uint8Array>({
    start(controller) {
      const write = (text: string) => controller.enqueue(enc.encode(text));
      const unsubscribe = subscribe((event) => write(`data: ${JSON.stringify(event)}\n\n`));
      const ping = setInterval(() => write(': ping\n\n'), 15_000);
      stop = () => {
        clearInterval(ping);
        unsubscribe();
        stop = () => {};
        try {
          controller.close();
        } catch {
          // already closed
        }
      };
      if (signal?.aborted) stop();
      else signal?.addEventListener('abort', () => stop());
    },
    cancel: () => stop(),
  });
  return new Response(body, { headers: { 'Content-Type': 'text/event-stream', 'Cache-Control': 'no-cache' } });
}
