<script lang="ts">
  import { onMount } from 'svelte';
  import { Button } from 'flowbite-svelte';
  import { sdk } from '$lib/api/client';

  import type { LibraryResponse } from '$lib/api/gen';
  import LibraryModal from '$lib/components/LibraryModal.svelte';
  import EntityCard from '$lib/components/EntityCard.svelte';
  import EntityPage from '$lib/components/EntityPage.svelte';
  import type { Dot } from '$lib/status';

  let libraries = $state<LibraryResponse[]>([]);
  let loaded = $state(false);
  let error = $state('');
  let modalOpen = $state(false);
  let editing = $state<LibraryResponse | null>(null);
  let health = $state<Record<string, { dot: Dot; text: string }>>({});

  async function load() {
    try {
      libraries = await sdk.libraries.list();
      error = '';
    } catch (e: any) {
      error = e.message;
    }
    loaded = true;
    // One connection check per library per page view: feeds the status dot.
    for (const l of libraries) {
      health[l.id] = { dot: 'checking', text: 'Checking…' };
      sdk.libraries
        .test({ library_id: l.id })
        .then((r) => (health[l.id] = r.ok ? { dot: 'ok', text: `Connected${r.version ? ` (v${r.version})` : ''}` } : { dot: 'error', text: r.error ?? 'Connection failed' }))
        .catch((e) => (health[l.id] = { dot: 'error', text: e.message }));
    }
  }
  onMount(load);

  function edit(l: LibraryResponse | null) {
    editing = l;
    modalOpen = true;
  }
</script>

<EntityPage
  title="Libraries"
  {error}
  empty={loaded && !libraries.length && !error ? 'No libraries yet. Add a Sonarr or Radarr instance.' : undefined}
>
  {#snippet actions()}
    <Button onclick={() => edit(null)}>Add library</Button>
  {/snippet}
  {#each libraries as l (l.id)}
    {@const h = health[l.id] ?? { dot: 'checking', text: 'Checking…' }}
    <EntityCard
      name={l.name}
      dot={h.dot}
      dotText={h.text}
      badge={l.adapter_type === 'sonarr' ? 'Sonarr' : 'Radarr'}
      badgeColor={l.adapter_type === 'sonarr' ? 'blue' : 'yellow'}
      onclick={() => edit(l)}
    >
      {h.dot === 'error' ? h.text : l.base_url}
    </EntityCard>
  {/each}
</EntityPage>

<LibraryModal bind:open={modalOpen} library={editing} onsaved={load} ondeleted={load} />
