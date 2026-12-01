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
