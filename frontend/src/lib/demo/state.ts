import type {
  JobDetailResponse,
  LibraryResponse,
  LogEntryResponse,
  SettingsResponse,
  SourceItemDetailResponse,
  SourceResponse,
  StageProgress,
} from '$lib/api/gen';

export type DemoJob = JobDetailResponse & { stage_progress: StageProgress | null };

export type DemoState = {
  /** ms epoch, set from tick actions */
  now: number;
  /** mulberry32 state */
  rng: number;
  /** next log seq / id counter */
  seq: number;
  sources: SourceResponse[];
  libraries: LibraryResponse[];
  items: SourceItemDetailResponse[];
  jobs: DemoJob[];
  settings: SettingsResponse;
  logs: LogEntryResponse[];
};
