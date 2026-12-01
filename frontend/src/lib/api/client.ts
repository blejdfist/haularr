/** Typed API client for Haularr backend. */

const API_BASE = '/api/v1';

import { goto } from '$app/navigation';
import { client } from './gen/client.gen';
import {
  Sdk,
  type JobResponse,
  type SourceResponse,
  type LabelRuleResponse,
  type LibraryResponse,
  type LogEntryResponse,
  type HealthResponse,
} from './gen';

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

/** Why a tagged item got no job; the Skipped tab lists these. */
export const SKIPPED_REASONS: Record<string, string> = {
  already_available: 'Already in library',
  not_registered: 'Not in library',
  needs_review: 'Library needs review',
  waiting_library: 'Library unreachable',
};

export type Source = SourceResponse;
export type LabelRule = LabelRuleResponse;

export type Library = LibraryResponse;

export type Job = JobResponse;

export type LogEntry = LogEntryResponse;

/** Not the generated call: a degraded backend answers 503 with the same body, which the UI shows. */
export async function health(): Promise<HealthResponse> {
  const response = await fetch(`${API_BASE}/health`);
  if (!response.ok && response.status !== 503) throw new Error(`HTTP ${response.status}`);
  return response.json();
}
