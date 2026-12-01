/** Typed API client for Haularr backend. */

const API_BASE = '/api/v1';

import { goto } from '$app/navigation';
import { client } from './gen/client.gen';
import { Sdk } from './gen';

const TOKEN_KEY = 'haularr_token';

function loadToken(): string | null {
  try {
    return localStorage.getItem(TOKEN_KEY);
  } catch {
    return null;
  }
}

let authToken: string | null = loadToken();

export function getAuthToken() {
  return authToken;
}

export function setAuthToken(token: string | null) {
  authToken = token;
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch {
    /* storage unavailable: token lives in memory only */
  }
}

function getHeaders(): Record<string, string> {
  const headers: Record<string, string> = {
    'Content-Type': 'application/json',
  };
  if (authToken) {
    headers['Authorization'] = `Bearer ${authToken}`;
  }
  return headers;
}

/** FastAPI error body to a readable message. */
export function errorMessage(body: unknown, status: number): string {
  const d = (body as { detail?: unknown } | null)?.detail;
  const msg = Array.isArray(d)
    ? d.map((x: any) => x?.msg ?? JSON.stringify(x)).join('; ')
    : typeof d === 'string'
      ? d
      : d
        ? JSON.stringify(d)
        : '';
  return msg || `HTTP ${status}`;
}

client.interceptors.request.use((request) => {
  if (authToken) request.headers.set('Authorization', `Bearer ${authToken}`);
  return request;
});

client.interceptors.error.use((body, response, request) => {
  if (!response || !request) return body;
  if (response.status === 401 && !new URL(request.url).pathname.startsWith(`${API_BASE}/auth/`)) {
    setAuthToken(null);
    goto('/login/');
  }
  return new Error(errorMessage(body, response.status));
});

export const sdk = new Sdk();

async function apiFetch<T>(
  path: string,
  options: RequestInit = {},
): Promise<T> {
  const response = await fetch(`${API_BASE}${path}`, {
    ...options,
    headers: { ...getHeaders(), ...options.headers },
  });
  if (!response.ok) {
    if (response.status === 401 && !path.startsWith('/auth/')) {
      setAuthToken(null);
      goto('/login/');
    }
    const error = await response.json().catch(() => ({ detail: response.statusText }));
    const d = error.detail;
    const msg = Array.isArray(d)
      ? d.map((x: any) => x?.msg ?? JSON.stringify(x)).join('; ')
      : typeof d === 'string'
        ? d
        : d
          ? JSON.stringify(d)
          : '';
    throw new Error(msg || `HTTP ${response.status}`);
  }
  if (response.status === 204) {
    return {} as T;
  }
  return response.json();
}

export const api = {
  get: <T>(path: string) => apiFetch<T>(path, { method: 'GET' }),
  post: <T>(path: string, body?: unknown) =>
    apiFetch<T>(path, {
      method: 'POST',
      body: body ? JSON.stringify(body) : undefined,
    }),
  patch: <T>(path: string, body?: unknown) =>
    apiFetch<T>(path, {
      method: 'PATCH',
      body: body ? JSON.stringify(body) : undefined,
    }),
  delete: <T>(path: string) => apiFetch<T>(path, { method: 'DELETE' }),
};

export interface DirectoryListing {
  path: string | null;
  parent: string | null;
  directories: { name: string; path: string }[];
}

export interface PathMapping { source_prefix: string; remote_prefix: string }
/** Fetch config as returned by the API (secrets never returned). */
export interface Fetch {
  type: 'ftps' | 'sftp';
  auth: 'password' | 'key';
  host: string;
  port: number;
  username: string;
  tls_verify: boolean;
  path_mappings: PathMapping[];
  has_password: boolean;
  has_key: boolean;
  host_fingerprint: string;
}
/** Fetch config as sent on POST/PATCH. Blank secrets and a null fingerprint keep the saved ones. */
export type FetchInput = Omit<Fetch, 'has_password' | 'has_key' | 'host_fingerprint'> & {
  password: string;
  private_key: string;
  passphrase: string;
  host_fingerprint: string | null;
};

/** Why a tagged item got no job; the Skipped tab lists these. */
export const SKIPPED_REASONS: Record<string, string> = {
  already_available: 'Already in library',
  not_registered: 'Not in library',
  needs_review: 'Library needs review',
  waiting_library: 'Library unreachable',
};

export interface Source {
  id: string;
  name: string;
  adapter_type: string;
  enabled: boolean;
  connection_config: Record<string, any>;
  has_credential: boolean;
  default_transfer_id: string | null;
  poll_interval: number;
  onboarding_state: string;
  initial_scan_at: string | null;
  last_scan_at: string | null;
  last_scan_error: string | null;
  created_at: string | null;
  fetch: Fetch | null;
  label_rules: LabelRule[];
}

export interface LabelRule {
  id: string;
  source_id: string;
  label: string;
  priority: number;
  enabled: boolean;
  automatic_processing: boolean;
  temporary_directory: string;
  completed_directory: string;
  library_instance_id: string | null;
  transfer_override_id: string | null;
  retention_days: number | null;
}

export interface Library {
  id: string;
  name: string;
  adapter_type: string;
  base_url: string;
  api_key_secret_ref: string | null;
  enabled: boolean;
  options: Record<string, any>;
}

/** Library as sent on POST/PATCH; api_key_secret_ref carries the raw key (omit on PATCH to keep). */
export interface LibraryInput {
  name: string;
  adapter_type: 'sonarr' | 'radarr';
  base_url: string;
  api_key_secret_ref: string;
  enabled?: boolean;
  options?: Record<string, any>;
}

export interface Job {
  id: string;
  status: string;
  reason?: string | null;
  reason_detail?: string | null;
  downloading?: boolean;
  stage: string;
  title: string | null;
  library_name: string | null;
  source_name: string | null;
  label: string | null;
  config_snapshot: Record<string, any>;
  created_at: string | null;
  ended_at: string | null;
  download_bytes_done: number;
  download_bytes_total: number;
}

export interface LogEntry {
  seq: number;
  timestamp: string;
  level: string;
  logger: string;
  message: string;
  exception?: string | null;
}

export interface LogsResponse {
  entries: LogEntry[];
  total: number;
  capacity: number;
  /** Display names for ids mentioned in messages. */
  names: Record<string, string>;
}

type Page<T> = { items: T[]; total: number; offset: number; limit: number };

function qs(params: Record<string, string | number | undefined>): string {
  const p = new URLSearchParams();
  for (const [k, v] of Object.entries(params)) if (v !== undefined && v !== '') p.set(k, String(v));
  const s = p.toString();
  return s ? '?' + s : '';
}

// API endpoints
export const endpoints = {
  // Not apiFetch: a degraded backend answers 503 with the same body, which the UI shows.
  health: async (): Promise<{ status: 'healthy' | 'degraded'; database: 'ok' | 'error'; version: string }> => {
    const response = await fetch(`${API_BASE}/health`);
    if (!response.ok && response.status !== 503) throw new Error(`HTTP ${response.status}`);
    return response.json();
  },
  filesystem: {
    browse: (path: string = '') => api.get<DirectoryListing>(`/filesystem${qs({ path })}`),
  },
  auth: {
    login: (username: string, password: string) =>
      api.post<{ access_token: string; token_type: string; username: string }>('/auth/login', { username, password }),
    setupStatus: () => api.get<{ needed: boolean }>('/auth/setup'),
    setup: (username: string, password: string) =>
      api.post<{ access_token: string; token_type: string; username: string }>('/auth/setup', { username, password }),
  },
  sources: {
    list: () => api.get<Source[]>('/sources'),
    create: (data: Record<string, any> & { fetch?: FetchInput }) => api.post<Source>('/sources', data),
    update: (id: string, data: Record<string, any> & { fetch?: FetchInput }) =>
      api.patch<Source>(`/sources/${id}`, data),
    delete: (id: string) => api.delete(`/sources/${id}`),
    testConfig: (data: { adapter_type: string; connection_config: Record<string, any>; credential: string }) =>
      api.post<any>('/sources/test-config', data),
    test: (id: string) => api.post<any>(`/sources/${id}/test`),
    fetchTest: (data: FetchInput & { source_id?: string }) => api.post<any>('/sources/fetch-test', data),
    scan: (id: string) => api.post<any>(`/sources/${id}/scan`),
    labels: {
      create: (sourceId: string, data: Partial<LabelRule>) =>
        api.post<LabelRule>(`/sources/${sourceId}/labels`, data),
      update: (sourceId: string, ruleId: string, data: Partial<LabelRule>) =>
        api.patch<LabelRule>(`/sources/${sourceId}/labels/${ruleId}`, data),
      delete: (sourceId: string, ruleId: string) =>
        api.delete(`/sources/${sourceId}/labels/${ruleId}`),
    },
  },
  sourceItems: {
    list: (params?: Record<string, string>) =>
      api.get<Page<any>>(`/source-items${qs(params ?? {})}`),
    skipped: (p: { offset?: number; limit?: number } = {}) =>
      api.get<Page<any>>(
        `/source-items${qs({ eligibility: Object.keys(SKIPPED_REASONS).join(','), has_job: 'false', ...p })}`,
      ),
    queue: (id: string, force: boolean = false) =>
      api.post<{ job_id: string; status: string; stage: string }>(`/source-items/${id}/queue`, { force_transfer: force }),
  },
  jobs: {
    list: (p: { status?: string[]; sort?: 'newest' | 'attention'; offset?: number; limit?: number } = {}) =>
      api.get<Page<Job>>(`/jobs${qs({ ...p, status: p.status?.join(',') })}`),
    get: (id: string) => api.get<Job>(`/jobs/${id}`),
    pause: (id: string) => api.post<any>(`/jobs/${id}/pause`),
    resume: (id: string) => api.post<any>(`/jobs/${id}/resume`),
    retry: (id: string) => api.post<any>(`/jobs/${id}/retry`),
    restart: (id: string) => api.post<any>(`/jobs/${id}/restart`),
    cancel: (id: string) => api.post<any>(`/jobs/${id}/cancel`),
    retryImport: (id: string) => api.post<any>(`/jobs/${id}/retry-import`),
    approve: (id: string) => api.post<any>(`/jobs/${id}/approve`),
    skipLibrary: (id: string) => api.post<any>(`/jobs/${id}/skip-library`),
  },
  libraries: {
    list: () => api.get<Library[]>('/libraries'),
    create: (data: LibraryInput) => api.post<Library>('/libraries', data),
    update: (id: string, data: Partial<Omit<LibraryInput, 'adapter_type'>>) =>
      api.patch<Library>(`/libraries/${id}`, data),
    delete: (id: string) => api.delete(`/libraries/${id}`),
    test: (id: string) => api.post<any>(`/libraries/${id}/test`),
    testConfig: (data: { adapter_type: string; base_url: string; api_key: string; library_id?: string }) =>
      api.post<any>('/libraries/test-config', data),
  },
  settings: {
    get: () => api.get<any>('/settings'),
    patch: (data: any) => api.patch<any>('/settings', data),
  },
  config: {
    export: () => api.get<unknown>('/config/export'),
  },
  dashboard: {
    get: () => api.get<any>('/dashboard'),
  },
  logs: {
    list: (p: { level?: string; search?: string; limit?: number } = {}) =>
      api.get<LogsResponse>(`/logs${qs(p)}`),
  },
};
