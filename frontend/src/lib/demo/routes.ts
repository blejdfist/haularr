import type {
  DashboardResponse,
  DirectoryListing,
  JobDetailResponse,
  JobListResponse,
  JobResponse,
  LabelRuleCreate,
  LabelRuleUpdate,
  LogsResponse,
  PoolResponse,
  SourceItemListResponse,
  SourceItemResponse,
  SourceUpdate,
} from '$lib/api/gen';
import { DemoError, type Action } from './reducer';
import { changedJobs, filterLogs, logNames, newLogs, sse } from './events';
import { error, json, route, type Handler } from './router';
import { store } from './store';
import type { DemoJob, DemoState } from './state';

type Query = URLSearchParams;

const page = (q: Query) => ({
  offset: Number(q.get('offset') ?? 0),
  limit: Number(q.get('limit') ?? 50),
});
const csv = (q: Query, key: string) => q.get(key)?.split(',').filter(Boolean);

/** The job as the API shows it: no demo-only fields. */
const toDetail = ({ stage_progress, ...job }: DemoJob): JobDetailResponse => job;
const toListJob = ({ stage_runs, files, events, stage_progress, ...job }: DemoJob): JobResponse => job;

export function listJobs(state: DemoState, q: Query): JobListResponse {
  const statuses = csv(q, 'status');
  const stage = q.get('stage');
  const sourceId = q.get('source_id');
  const itemSource = new Map(state.items.map((i) => [i.id, i.source_id]));
  const attention = q.get('sort') === 'attention';
  const jobs = state.jobs
    .filter(
      (j) =>
        (!statuses || statuses.includes(j.status)) &&
        (!stage || j.stage === stage) &&
        (!sourceId || itemSource.get(j.source_item_id) === sourceId),
    )
    .sort(
      (a, b) =>
        (attention ? Number(b.status === 'needs_attention') - Number(a.status === 'needs_attention') : 0) ||
        (b.created_at ?? '').localeCompare(a.created_at ?? '') ||
        a.id.localeCompare(b.id),
    );
  const { offset, limit } = page(q);
  return { items: jobs.slice(offset, offset + limit).map(toListJob), total: jobs.length, offset, limit };
}

export const jobDetail = (state: DemoState, id: string) => {
  const job = state.jobs.find((j) => j.id === id);
  return job && toDetail(job);
};

/** Pools as the backend lists them; a job counts toward the pool that runs its stage. */
export function pools(state: DemoState): PoolResponse[] {
  const of = (stage: string) => (stage === 'transfer' ? 'download' : ['verify', 'extract', 'move', 'cleanup'].includes(stage) ? 'background' : 'simple');
  const count = (pool: string, status: string) => state.jobs.filter((j) => of(j.stage) === pool && j.status === status).length;
  return [
    { name: 'background', limit: 2 },
    { name: 'download', limit: 3 },
    { name: 'simple', limit: 8 },
    { name: 'unlimited', limit: null },
  ].map((p) => ({ ...p, running: count(p.name, 'running'), waiting: count(p.name, 'waiting') }));
}

export function dashboard(state: DemoState): DashboardResponse {
  const by_status: Record<string, number> = {};
  for (const j of state.jobs) by_status[j.status] = (by_status[j.status] ?? 0) + 1;
  const completedSince = (ms: number) =>
    state.jobs.filter((j) => j.status === 'completed' && j.ended_at && Date.parse(j.ended_at) >= state.now - ms)
      .length;
  const sources: Record<string, number> = {};
  for (const s of state.sources) sources[s.adapter_type] = (sources[s.adapter_type] ?? 0) + 1;
  const n = (s: string) => by_status[s] ?? 0;
  return {
    jobs: {
      queued: n('queued'),
      waiting: n('waiting'),
      running: n('running'),
      blocked: n('blocked'),
      needs_attention: n('needs_attention'),
      completed: n('completed'),
      completed_today: completedSince(24 * 3600e3),
      completed_7d: completedSince(7 * 24 * 3600e3),
      by_status,
      paused: n('paused'),
      cancelled: n('cancelled'),
    },
    source_health: state.sources.map(({ id, name, last_scan_at, last_scan_error }) => ({
      id,
      name,
      last_scan_at,
      last_scan_error,
    })),
    sources,
    enabled_sources: state.sources.filter((s) => s.enabled).length,
    source_items_total: state.items.length,
    recent_jobs: state.jobs
      .filter((j) => j.ended_at)
      .sort((a, b) => b.ended_at!.localeCompare(a.ended_at!))
      .slice(0, 10)
      .map(({ id, status, stage, ended_at }) => ({ id, status, stage, ended_at })),
  };
}

export function listItems(state: DemoState, q: Query): SourceItemListResponse {
  const eligibility = csv(q, 'eligibility');
  const sourceId = q.get('source_id');
  const label = q.get('label');
  const search = q.get('search')?.toLowerCase();
  const hasJob = q.get('has_job');
  const withJob = new Set(state.jobs.map((j) => j.source_item_id));
  const items = state.items
    .filter(
      (i) =>
        (!sourceId || i.source_id === sourceId) &&
        (!label || i.labels.includes(label)) &&
        (!eligibility || (i.last_eligibility && eligibility.includes(i.last_eligibility))) &&
        (!search || i.title.toLowerCase().includes(search)) &&
        (hasJob === null || withJob.has(i.id) === (hasJob === 'true')) &&
        (q.get('include_ignored') === 'true' || !i.ignored_at),
    )
    .sort((a, b) => (b.first_seen_at ?? '').localeCompare(a.first_seen_at ?? ''));
  const { offset, limit } = page(q);
  const list = items
    .slice(offset, offset + limit)
    .map(({ media_matches, eligibility_checks, ...item }): SourceItemResponse => item);
  return { items: list, total: items.length, offset, limit };
}

export const itemDetail = (state: DemoState, id: string) => state.items.find((i) => i.id === id);

export function listLogs(state: DemoState, q: Query): LogsResponse {
  const entries = filterLogs(state.logs, q.get('level'), q.get('search'))
    .sort((a, b) => b.seq - a.seq)
    .slice(0, Number(q.get('limit') ?? 200));
  return { entries, total: state.logs.length, capacity: 1000, names: logNames(state, entries) };
}

const TREE: Record<string, string[]> = {
  '/data': ['downloads', 'media'],
  '/data/downloads': ['complete', 'incoming'],
  '/data/media': ['movies', 'tv'],
};

function browse(path: string): Response {
  if (!path) {
    const roots: DirectoryListing = { path: null, parent: null, directories: [{ name: '/data', path: '/data' }] };
    return json(roots);
  }
  const children = TREE[path] ?? (path.startsWith('/data/') ? [] : undefined);
  if (!children) return error(404, 'Folder not found. Enter another path or browse from roots.');
  const listing: DirectoryListing = {
    path,
    parent: path === '/data' ? null : path.slice(0, path.lastIndexOf('/')),
    directories: children.map((name) => ({ name, path: `${path}/${name}` })),
  };
  return json(listing);
}

function exportConfig(s: DemoState) {
  return {
    settings: s.settings,
    sources: s.sources.map((x) => ({
      id: x.id,
      name: x.name,
      adapter_type: x.adapter_type,
      enabled: x.enabled,
      poll_interval: x.poll_interval,
      onboarding_state: x.onboarding_state,
      connection_config: x.connection_config,
      credential_ref: '***REDACTED***',
      default_transfer_id: x.default_transfer_id,
    })),
    label_rules: s.sources.flatMap((x) => x.label_rules),
    transfers: [],
    transfer_endpoints: [],
    libraries: s.libraries.map((l) => ({
      id: l.id,
      name: l.name,
      adapter_type: l.adapter_type,
      base_url: l.base_url,
      enabled: l.enabled,
      api_key_secret_ref: '***REDACTED***',
    })),
  };
}

const DEMO_TOKEN = 'demo-token';

/** The one auth check: every GET route but health needs the demo token. */
function authed(pattern: string, handler: Handler): void {
  route('GET', pattern, (req) => (req.token === DEMO_TOKEN ? handler(req) : error(401, 'Unauthorized')));
}

type Req = Parameters<Handler>[0];

/** A mutating route: dispatch the action, then answer with what `result` reads from the new state. */
function act<A extends Action>(
  method: string,
  pattern: string,
  status: number,
  action: (req: Req, now: number) => A,
  result: (action: A) => unknown,
): void {
  route(method, pattern, (req) => {
    if (req.token !== DEMO_TOKEN) return error(401, 'Unauthorized');
    const a = action(req, Date.now());
    try {
      store.dispatch(a);
    } catch (e) {
      if (e instanceof DemoError) return error(e.status, e.detail);
      throw e;
    }
    return status === 204 ? new Response(null, { status }) : json(result(a), status);
  });
}

/** A test button's fixed answer; nothing changes. */
const fixed = (pattern: string) =>
  route('POST', pattern, (req) =>
    req.token === DEMO_TOKEN ? json({ ok: true, adapter: 'demo', version: 'demo' }) : error(401, 'Unauthorized'),
  );

const found = (row: unknown, what: string) => (row ? json(row) : error(404, `${what} not found`));

let registered = false;

export function registerRoutes(): void {
  if (registered) return;
  registered = true;

  route('GET', '/api/v1/health', () => json({ status: 'healthy', database: 'ok', version: 'demo' }));
  route('GET', '/api/v1/auth/setup', () => json({ needed: false }));
  route('POST', '/api/v1/auth/login', ({ body }) => {
    const { username, password } = (body ?? {}) as { username?: string; password?: string };
    return username === 'demo' && password === 'demo'
      ? json({ access_token: DEMO_TOKEN, token_type: 'bearer', username: 'demo' })
      : error(401, 'Invalid credentials');
  });

  authed('/api/v1/jobs', ({ query }) => json(listJobs(store.get(), query)));
  authed('/api/v1/jobs/{id}', ({ params }) => found(jobDetail(store.get(), params.id), 'Job'));
  authed('/api/v1/dashboard', () => json(dashboard(store.get())));
  authed('/api/v1/system/pools', () => json(pools(store.get())));
  authed('/api/v1/source-items', ({ query }) => json(listItems(store.get(), query)));
  authed('/api/v1/source-items/{id}', ({ params }) => found(itemDetail(store.get(), params.id), 'Source item'));
  authed('/api/v1/sources', () => json(store.get().sources));
  authed('/api/v1/sources/{id}', ({ params }) =>
    found(store.get().sources.find((s) => s.id === params.id), 'Source'),
  );
  authed('/api/v1/libraries', () => json(store.get().libraries));
  authed('/api/v1/libraries/{id}', ({ params }) =>
    found(store.get().libraries.find((l) => l.id === params.id), 'Library'),
  );
  authed('/api/v1/settings', () => json(store.get().settings));
  authed('/api/v1/logs', ({ query }) => json(listLogs(store.get(), query)));
  authed('/api/v1/events/jobs', ({ signal }) =>
    sse(signal, (send) =>
      store.listen((prev, next) => changedJobs(prev, next).forEach(send)),
    ),
  );
  authed('/api/v1/events/logs', ({ signal, query }) =>
    sse(signal, (send) =>
      store.listen((prev, next) => {
        const event = newLogs(prev, next, query.get('level'), query.get('search'));
        if (event) send(event);
      }),
    ),
  );
  authed('/api/v1/config/export', () => json(exportConfig(store.get())));
  authed('/api/v1/filesystem', ({ query }) => browse(query.get('path') ?? ''));

  const source = (id: string) => store.get().sources.find((s) => s.id === id);

  act(
    'PATCH',
    '/api/v1/sources/{id}',
    200,
    ({ params, body }, now) => ({ type: 'source.update', now, id: params.id, patch: body as SourceUpdate }),
    (a) => source(a.id),
  );
  act(
    'POST',
    '/api/v1/sources/{id}/labels',
    201,
    ({ params, body }, now) => ({
      type: 'label.create',
      now,
      sourceId: params.id,
      ruleId: crypto.randomUUID(),
      rule: body as LabelRuleCreate,
    }),
    (a) => source(a.sourceId)?.label_rules.find((r) => r.id === a.ruleId),
  );
  act(
    'PATCH',
    '/api/v1/sources/{id}/labels/{rule_id}',
    200,
    ({ params, body }, now) => ({
      type: 'label.update',
      now,
      sourceId: params.id,
      ruleId: params.rule_id,
      patch: body as LabelRuleUpdate,
    }),
    (a) => source(a.sourceId)?.label_rules.find((r) => r.id === a.ruleId),
  );
  act(
    'DELETE',
    '/api/v1/sources/{id}/labels/{rule_id}',
    204,
    ({ params }, now) => ({ type: 'label.delete', now, sourceId: params.id, ruleId: params.rule_id }),
    () => null,
  );
  for (const verb of ['pause', 'resume'] as const) {
    act(
      'POST',
      `/api/v1/jobs/{id}/${verb}`,
      200,
      ({ params }, now) => ({ type: `job.${verb}`, now, id: params.id }),
      (a) => ({ status: store.get().jobs.find((j) => j.id === a.id)?.status, job_id: a.id }),
    );
  }

  fixed('/api/v1/sources/{id}/test');
  fixed('/api/v1/sources/test-config');
  fixed('/api/v1/sources/fetch-test');
  fixed('/api/v1/libraries/{id}/test');
  fixed('/api/v1/libraries/test-config');
}
