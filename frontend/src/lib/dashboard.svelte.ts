// Dashboard numbers shared by the menu and the dashboard page: one fetch serves both.
import { sdk } from '$lib/api/client';
import type { DashboardResponse } from '$lib/api/gen';
import { coalesce } from '$lib/live';

export const dashboard = $state<{ data: DashboardResponse | null }>({ data: null });

export const refreshDashboard = coalesce(async () => {
  try {
    dashboard.data = await sdk.dashboard.get();
  } catch {
    /* the numbers are a hint; the pages show their own errors */
  }
}, 300);
