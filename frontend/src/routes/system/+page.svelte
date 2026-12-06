<script lang="ts">
  import { onMount } from 'svelte';
  import { Alert, Spinner } from 'flowbite-svelte';
  import { health as fetchHealth, sdk } from '$lib/api/client';
  import type { HealthResponse, PoolResponse } from '$lib/api/gen';

  let health = $state<HealthResponse | null>(null);
  let pools = $state<PoolResponse[]>([]);
  let error = $state('');

  const cards = $derived(
    health
      ? [
          { label: 'Version', value: health.version, wrap: true },
          { label: 'Status', value: health.status === 'healthy' ? 'Healthy' : 'Degraded', ok: health.status === 'healthy' },
          { label: 'Database', value: health.database === 'ok' ? 'OK' : 'Error', ok: health.database === 'ok' },
        ]
      : [],
  );

  onMount(() => {
    (async () => {
      try {
        health = await fetchHealth();
      } catch (e) {
        error = (e as Error).message;
      }
    })();
    const refresh = () => sdk.system.pools().then((p) => (pools = p), () => {});
    refresh();
    const t = setInterval(refresh, 3000);
    return () => clearInterval(t);
  });
</script>

<div class="max-w-2xl">
  <h1 class="mb-6 text-2xl font-bold">System</h1>

  {#if error}
    <Alert color="red">{error}</Alert>
  {:else if !health}
    <Spinner />
  {:else}
    <dl class="grid divide-y divide-gray-200 rounded-lg border border-gray-200 bg-white shadow-xs sm:grid-cols-[minmax(33.333%,max-content)_1fr_1fr] sm:divide-x sm:divide-y-0 dark:divide-gray-700 dark:border-gray-700 dark:bg-gray-800">
      {#each cards as c}
        <div class="min-w-0 px-4 py-3">
          <dt class="text-sm text-gray-500 dark:text-gray-400">{c.label}</dt>
          <dd class="mt-1 flex items-center gap-2 font-semibold tabular-nums text-gray-900 dark:text-white text-lg" title={c.value}>
            {#if c.ok !== undefined}
              <span aria-hidden="true" class="h-2.5 w-2.5 shrink-0 rounded-full {c.ok ? 'bg-green-500' : 'bg-red-500'}"></span>
            {/if}
            <span class={c.wrap ? 'min-w-0 break-all' : 'whitespace-nowrap'}>{c.value}</span>
          </dd>
        </div>
      {/each}
    </dl>
  {/if}

  {#if pools.length}
    <h2 class="mt-10 mb-3 text-lg font-semibold">Task pools</h2>
    <ul class="divide-y divide-gray-200 overflow-hidden rounded-lg border border-gray-200 bg-white shadow-xs dark:divide-gray-700 dark:border-gray-700 dark:bg-gray-800">
      {#each pools as p, row (p.name)}
        {@const full = p.limit != null && p.running >= p.limit}
        <li
          class="row grid grid-cols-[1fr_auto] items-center gap-x-4 gap-y-2 px-4 py-3 sm:grid-cols-[6.5rem_1fr_5.5rem] {p.waiting ? 'backed-up' : ''}"
          style="animation-delay: {row * 60}ms"
        >
          <span class="font-medium text-gray-900 capitalize dark:text-white">{p.name}</span>
          <span
            class="order-last col-span-2 flex items-center gap-1.5 sm:order-none sm:col-span-1"
            role="img"
            aria-label="{p.running} running, {p.waiting} waiting"
          >
            {#if p.limit == null}
              <span class="text-sm text-gray-500 dark:text-gray-400">No limit</span>
            {:else}
              {#each { length: p.limit } as _, i}
                <span
                  class="pip h-3 min-w-6 flex-1 rounded {i < p.running ? 'busy' : 'bg-gray-200 dark:bg-gray-700'}"
                  style="transition-delay: {i * 50}ms"
                ></span>
              {/each}
              {#if p.waiting}
                <span class="w-2"></span>
                {#each { length: Math.min(p.waiting, 4) } as _}
                  <span class="queued h-3 w-7 shrink-0 rounded"></span>
                {/each}
                {#if p.waiting > 4}
                  <span class="chip shrink-0 text-xs font-semibold tabular-nums text-amber-600 dark:text-amber-400">+{p.waiting - 4}</span>
                {/if}
              {/if}
            {/if}
          </span>
          <span class="flex items-baseline justify-end text-sm tabular-nums">
            <span class="w-6 text-right font-semibold {full ? 'text-amber-700 dark:text-amber-400' : 'text-gray-900 dark:text-white'}">{p.running}</span>
            <span class="ml-1.5 w-12 text-gray-500 dark:text-gray-400">{p.limit != null ? `/ ${p.limit}` : 'running'}</span>
          </span>
        </li>
      {/each}
    </ul>
  {/if}
</div>

<style>
  .row {
    animation: rise 400ms cubic-bezier(0.16, 1, 0.3, 1) backwards;
  }
  .pip {
    transition:
      background-color 300ms,
      transform 300ms cubic-bezier(0.16, 1, 0.3, 1);
  }
  /* A running slot: blue with a slow highlight sweeping across it. */
  .pip.busy {
    background-color: var(--color-blue-600);
    background-image: linear-gradient(100deg, transparent 30%, rgb(255 255 255 / 0.35) 50%, transparent 70%);
    background-size: 200% 100%;
    animation: sweep 2.4s linear infinite;
  }
  .queued {
    background: repeating-linear-gradient(135deg, rgb(245 158 11 / 0.85) 0 3px, rgb(245 158 11 / 0.25) 3px 6px);
    animation: pop 350ms cubic-bezier(0.16, 1, 0.3, 1) backwards;
  }
  .backed-up {
    background-image: linear-gradient(90deg, rgb(245 158 11 / 0.07), transparent 60%);
  }
  .chip {
    animation: pop 350ms cubic-bezier(0.16, 1, 0.3, 1);
  }
  @keyframes rise {
    from {
      opacity: 0;
      transform: translateY(6px);
    }
  }
  @keyframes sweep {
    from {
      background-position: 150% 0;
    }
    to {
      background-position: -50% 0;
    }
  }
  @keyframes pop {
    from {
      transform: scale(0.8);
      opacity: 0.4;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .row,
    .pip.busy,
    .queued,
    .chip {
      animation: none;
    }
    .pip {
      transition: none;
    }
  }
</style>
