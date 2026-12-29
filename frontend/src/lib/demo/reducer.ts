import type { LabelRuleCreate, LabelRuleUpdate, SourceUpdate } from '$lib/api/gen';
import { SCRIPTS, applyScripts, fillFiles } from './scripts';
import type { DemoState } from './state';

const MB = 1024 * 1024;
// Jobs with a script are played by it, not by the ticker.
const scripted = (id: string) => id in SCRIPTS;

/** `now` and new ids come from the caller, so reducing stays pure. */
export type Action =
  | { type: 'source.update'; now: number; id: string; patch: SourceUpdate }
  | { type: 'label.create'; now: number; sourceId: string; ruleId: string; rule: LabelRuleCreate }
  | { type: 'label.update'; now: number; sourceId: string; ruleId: string; patch: LabelRuleUpdate }
  | { type: 'label.delete'; now: number; sourceId: string; ruleId: string }
  | { type: 'tick'; now: number }
  | { type: 'job.pause' | 'job.resume'; now: number; id: string };

/** A refusal the fake backend answers like the real one would. */
export class DemoError extends Error {
  constructor(
    public status: number,
    public detail: string,
  ) {
    super(detail);
  }
}

/** Apply an action to a copy of the state; the input is never mutated. */
export function reduce(state: DemoState, action: Action): DemoState {
  const next = structuredClone(state);
  const rules = (sourceId: string) => {
    const s = next.sources.find((x) => x.id === sourceId);
    if (!s) throw new DemoError(404, 'Source not found');
    return s.label_rules;
  };
  const duplicate = (sourceId: string, label: string, ruleId: string) =>
    rules(sourceId).some((r) => r.label === label && r.id !== ruleId);
  const log = (message: string) =>
    next.logs.push({
      seq: next.seq++,
      timestamp: new Date(action.now).toISOString(),
      level: 'INFO',
      logger: 'haularr.demo',
      message,
    });

  switch (action.type) {
    case 'tick': {
      const secs = Math.min((action.now - state.now) / 1000, 5);
      next.now = action.now;
      for (const job of next.jobs) {
        if (scripted(job.id) || !(job.status === 'running' || job.downloading)) continue;
        const p = job.stage_progress;
        if (job.stage === 'source_download' && p) {
          const total = p.bytes_total || 1;
          const done = (p.bytes_done ?? 0) + (p.bps ?? 0) * secs;
          p.bytes_done = done >= total ? 0 : Math.trunc(done);
          for (const f of (p.files ?? []) as { size_bytes: number; done_bytes: number }[]) {
            f.done_bytes = Math.trunc((f.size_bytes * p.bytes_done) / total);
          }
        } else if (job.stage === 'extract' && p) {
          const done = (p.bytes_done ?? 0) + 90 * MB * secs;
          p.bytes_done = done >= (p.bytes_total ?? 1) ? 0 : Math.trunc(done);
        } else if (job.stage === 'transfer') {
          const done = job.download_bytes_done + 14 * MB * secs;
          job.download_bytes_done = done >= job.download_bytes_total ? 0 : Math.trunc(done);
          fillFiles(job, job.download_bytes_done);
        }
        // the running stage run shares the job's progress object
        const run = job.stage_runs.find((r) => r.status === 'running');
        if (run && p) run.progress = p;
      }
      applyScripts(next, state.now);
      break;
    }
    case 'source.update': {
      const s = next.sources.find((x) => x.id === action.id);
      if (!s) throw new DemoError(404, 'Source not found');
      const { name, enabled, default_transfer_id, poll_interval, connection_config, credential } = action.patch;
      if (name != null) s.name = name;
      if (enabled != null) s.enabled = enabled;
      if (default_transfer_id !== undefined) s.default_transfer_id = default_transfer_id;
      if (poll_interval != null) s.poll_interval = poll_interval;
      if (connection_config != null) s.connection_config = connection_config;
      if (credential) s.has_credential = true;
      log(`Updated source ${s.id}`);
      break;
    }
    case 'label.create': {
      const { rule } = action;
      if (duplicate(action.sourceId, rule.label, action.ruleId)) throw new DemoError(409, 'Label rule already exists');
      rules(action.sourceId).push({
        priority: 0,
        enabled: true,
        automatic_processing: true,
        library_instance_id: null,
        transfer_override_id: null,
        retention_days: null,
        ...rule,
        id: action.ruleId,
        source_id: action.sourceId,
      });
      log(`Added tag rule "${rule.label}" to source ${action.sourceId}`);
      break;
    }
    case 'label.update': {
      const rule = rules(action.sourceId).find((r) => r.id === action.ruleId);
      if (!rule) throw new DemoError(404, 'Label rule not found');
      const patch = Object.fromEntries(Object.entries(action.patch).filter(([, v]) => v !== undefined));
      if (patch.label && duplicate(action.sourceId, patch.label as string, rule.id)) {
        throw new DemoError(409, 'Label rule already exists');
      }
      Object.assign(rule, patch);
      log(`Updated tag rule "${rule.label}" on source ${action.sourceId}`);
      break;
    }
    case 'label.delete': {
      const list = rules(action.sourceId);
      const at = list.findIndex((r) => r.id === action.ruleId);
      if (at >= 0) list.splice(at, 1);
      for (const item of next.items) if (item.eligible_rule_id === action.ruleId) item.eligible_rule_id = null;
      for (const job of next.jobs.filter((j) => j.rule_id === action.ruleId)) {
        job.rule_id = null;
        if (['completed', 'skipped', 'cancelled'].includes(job.status)) continue;
        job.status = 'cancelled';
        job.reason = job.reason_detail = job.next_run_at = null;
        job.ended_at = job.updated_at = new Date(action.now).toISOString();
      }
      log(`Deleted tag rule ${action.ruleId} from source ${action.sourceId}`);
      break;
    }
    case 'job.pause':
    case 'job.resume': {
      const job = next.jobs.find((j) => j.id === action.id);
      if (!job) throw new DemoError(404, 'Job not found');
      const pause = action.type === 'job.pause';
      const download = !pause && job.stage === 'source_download';
      job.status = pause ? 'paused' : download ? 'blocked' : 'queued';
      job.reason = download ? 'source_not_ready' : null;
      job.reason_detail = null;
      job.next_run_at = null;
      job.updated_at = new Date(action.now).toISOString();
      job.events.push({
        id: `${job.id}-event-${job.events.length}`,
        created_at: job.updated_at,
        severity: 'info',
        kind: pause ? 'job.paused' : 'job.resumed',
        stage: null,
        message: `Job ${pause ? 'paused' : 'resumed'} by user`,
        details: {},
      });
      log(`Job ${job.id} ${pause ? 'paused' : 'resumed'} by user`);
      break;
    }
  }
  next.logs.splice(0, next.logs.length - 1000); // newest 1000, as listLogs reports
  return next;
}
