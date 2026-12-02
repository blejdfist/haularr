import type { LabelRuleCreate, LabelRuleUpdate, SourceUpdate } from '$lib/api/gen';
import type { DemoState } from './state';

/** `now` and new ids come from the caller, so reducing stays pure. */
export type Action =
  | { type: 'source.update'; now: number; id: string; patch: SourceUpdate }
  | { type: 'label.create'; now: number; sourceId: string; ruleId: string; rule: LabelRuleCreate }
  | { type: 'label.update'; now: number; sourceId: string; ruleId: string; patch: LabelRuleUpdate }
  | { type: 'label.delete'; now: number; sourceId: string; ruleId: string }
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
  return next;
}
