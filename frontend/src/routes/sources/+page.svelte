<script lang="ts">
  import { onMount } from 'svelte';
  import { Button, Spinner } from 'flowbite-svelte';
  import { sdk } from '$lib/api/client';

  import type { SourceResponse, LibraryResponse } from '$lib/api/gen';
  import { sourceHealth, ago } from '$lib/status';
  import SourceEditor from '$lib/components/SourceEditor.svelte';
  import EntityCard from '$lib/components/EntityCard.svelte';
  import EntityPage from '$lib/components/EntityPage.svelte';

  let sources = $state<SourceResponse[]>([]);
  let libraries = $state<LibraryResponse[]>([]);
  let loaded = $state(false);
  let error = $state('');
  let open = $state(false);
  let editing = $state<SourceResponse | null>(null);
  let scanning = $state(false);

  async function load() {
    try {
      [sources, libraries] = await Promise.all([sdk.sources.list(), sdk.libraries.list()]);
      error = '';
    } catch (e: any) {
      error = e.message;
    }
    loaded = true;
  }
  onMount(load);

  function edit(s: SourceResponse | null) {
    editing = s;
    open = true;
  }

  async function scanAll() {
    scanning = true;
    try {
      await Promise.all(sources.filter((s) => s.enabled).map((s) => sdk.sources.scan({ source_id: s.id })));
      // Scans run in the background; refresh once they have had a moment.
      await new Promise((r) => setTimeout(r, 1500));
      await load();
    } catch (e: any) {
      error = e.message;
    } finally {
      scanning = false;
    }
  }

  const HEALTH = {
    ok: 'Last scan OK',
    error: 'Last scan failed',
    never: 'Not scanned yet',
  } as const;
  const TYPES: Record<string, string> = { rtorrent: 'rTorrent', deluge: 'Deluge' };
</script>

<EntityPage
  title="Sources"
  {error}
  empty={loaded && !sources.length && !error ? 'No sources yet. Add one.' : undefined}
>
  {#snippet actions()}
    <Button color="alternative" disabled={scanning || !sources.some((s) => s.enabled)} onclick={scanAll}>
      {#if scanning}<Spinner size="4" class="me-2" />{/if}Scan all
    </Button>
    <Button onclick={() => edit(null)}>Add source</Button>
  {/snippet}
  {#each sources as s (s.id)}
    {@const h = sourceHealth(s)}
    {@const busy = scanning && s.enabled}
    <EntityCard
      name={s.name}
      dot={busy ? 'checking' : h}
      dotText={busy ? 'Scanning…' : HEALTH[h]}
      badge={TYPES[s.adapter_type] ?? s.adapter_type}
      badgeColor="purple"
      onclick={() => edit(s)}
    >
      {#if busy}
        Scanning…
      {:else if h === 'error'}
        Scan failed{s.last_scan_at ? ` ${ago(s.last_scan_at)}` : ''}: {s.last_scan_error}
      {:else}
        {#if !s.enabled}Disabled ·{/if}
        Last scan: {s.last_scan_at ? ago(s.last_scan_at) : 'never'} · {s.label_rules.length}
        {s.label_rules.length === 1 ? 'tag' : 'tags'}
      {/if}
    </EntityCard>
  {/each}
</EntityPage>

<SourceEditor bind:open source={editing} {libraries} onsaved={load} ondeleted={load} />
