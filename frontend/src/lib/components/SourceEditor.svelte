<script lang="ts">
  import { untrack } from 'svelte';
  import {
    Modal,
    Button,
    Input,
    Label,
    Select,
    Radio,
    Textarea,
    Toggle,
    Alert,
    Spinner,
  } from 'flowbite-svelte';
  import { sdk } from '$lib/api/client';
  import type { FetchConfig, SourceCreate, SourceResponse, LabelRuleResponse, LibraryResponse } from '$lib/api/gen';
  import { STATUS_GROUPS } from '$lib/status';
  import TagRulesTable from './TagRulesTable.svelte';

  let {
    open = $bindable(false),
    source,
    libraries,
    onsaved,
    ondeleted,
  }: { open: boolean; source: SourceResponse | null; libraries: LibraryResponse[]; onsaved: () => void; ondeleted: () => void } =
    $props();

  const SOURCE_TYPES = [
    { value: 'rtorrent', name: 'rTorrent' },
    { value: 'deluge', name: 'Deluge' },
  ];
  const METHODS = [
    { value: 'ftps', name: 'FTPS (explicit TLS)' },
    { value: 'sftp', name: 'SFTP' },
  ];
  const DEFAULT_PORTS = { ftps: 21, sftp: 22 };

  let current = $state<SourceResponse | null>(null);
  let type = $state('rtorrent');
  let name = $state('');
  let host = $state('');
  let port = $state(443);
  let urlPath = $state('');
  let useTls = $state(true);
  let tlsVerify = $state(true);
  let username = $state('');
  let password = $state('');
  let pollInterval = $state(30);
  let enabled = $state(true);

  let fType = $state<'ftps' | 'sftp'>('ftps');
  let fAuth = $state<'password' | 'key'>('password'); // SFTP only
  let fHost = $state('');
  let fPort = $state(21);
  let fUser = $state('');
  let fPass = $state('');
  let fKey = $state('');
  let fPhrase = $state('');
  // An SFTP server fingerprint belongs to the host and port it was seen on
  let pinned = $state<{ fingerprint: string; host: string; port: number } | null>(null);
  let presented = $state(''); // by the server in the last test
  let fVerify = $state(true);
  let fMaps = $state<{ source_prefix: string; remote_prefix: string }[]>([]);
  let fetchTouched = $state(false);
  let connTouched = $state(false);
  // Renaming alone must not count as a connection edit
  const touch = (e: Event) => {
    if ((e.target as HTMLElement).id !== 's-name') connTouched = true;
  };

  let error = $state('');
  type TestResult = { ok: boolean; text: string };
  let testResult = $state<TestResult | null>(null); // source
  let fetchResult = $state<TestResult | null>(null); // transfer
  let busy = $state(false);
  let confirmOpen = $state(false);
  let removeTagsOpen = $state(false);
  let jobsToCancel = $state(0);
  let seenLabels = $state<string[]>([]);
  let tab = $state<'conn' | 'tags' | 'fetch'>('conn');
  // Tag edits are a draft; Save diffs them against savedTags and writes the changes.
  let tags = $state<LabelRuleResponse[]>([]);
  let savedTags = $state<LabelRuleResponse[]>([]);
  let testing = $state(false);
  let fetchTesting = $state(false);

  // Required fields per tab; a tab with gaps shows a red dot and blocks save.
  const typeName = $derived(SOURCE_TYPES.find((t) => t.value === type)?.name ?? type);
  // Deluge has nothing but the password to sign in with
  const needsPassword = $derived(type === 'deluge' && !current?.has_credential);
  const connMissing = $derived(!name.trim() || !host.trim() || (needsPassword && !password));
  const fetchUsed = $derived(!!(fHost || fUser || fPass || fKey));
  const auth = $derived(fType === 'sftp' ? fAuth : 'password');
  // An empty secret keeps the saved one (backend), but only for the same method and login.
  const sameMethod = $derived(current?.fetch?.type === fType);
  const pwSaved = $derived(sameMethod && !!current?.fetch?.has_password);
  const keySaved = $derived(sameMethod && !!current?.fetch?.has_key);
  const secretMissing = $derived(auth === 'key' ? !fKey && !keySaved : !fPass && !pwSaved);
  const fetchMissing = $derived(fetchUsed && (!fHost.trim() || !fUser.trim() || secretMissing));
  const fingerprint = $derived(
    pinned && pinned.host === fHost && pinned.port === fPort ? pinned.fingerprint : '',
  );

  // Reset the form each time the editor opens.
  $effect(() => {
    if (!open) return;
    // untrack: load() reads and writes state; tracking it would re-run this effect forever.
    untrack(() => {
      tab = 'conn';
      load(source);
    });
  });

  function load(s: SourceResponse | null) {
    current = s;
    type = s?.adapter_type ?? 'rtorrent';
    const c: Record<string, any> = s?.connection_config ?? {};
    name = s?.name ?? '';
    host = c.host ?? '';
    port = c.port ?? 443;
    urlPath = c.url_path ?? '';
    useTls = c.use_tls ?? true;
    tlsVerify = c.tls_verify ?? true;
    username = c.username ?? '';
    password = '';
    pollInterval = s?.poll_interval ?? 30;
    enabled = s?.enabled ?? true;
    const f = s?.fetch;
    fType = f?.type ?? 'ftps';
    fAuth = f?.auth ?? 'password';
    fHost = f?.host ?? '';
    fPort = f?.port ?? 21;
    fUser = f?.username ?? '';
    fPass = '';
    fKey = '';
    fPhrase = '';
    pinned = f?.host_fingerprint
      ? { fingerprint: f.host_fingerprint, host: f.host, port: f.port }
      : null;
    presented = '';
    fVerify = f?.tls_verify ?? true;
    fMaps = f ? f.path_mappings.map((m) => ({ ...m })) : [];
    fetchTouched = false;
    connTouched = false;
    error = '';
    testResult = null;
    fetchResult = null;
    seenLabels = [];
    tags = [];
    savedTags = [];
    if (s) {
      loadSeen(s.id);
      savedTags = s.label_rules;
      tags = s.label_rules.map((t) => ({ ...t }));
    }
  }

  const tagFields = (t: LabelRuleResponse) => ({
    label: t.label,
    library_instance_id: t.library_instance_id,
    temporary_directory: t.temporary_directory,
    completed_directory: t.completed_directory,
    enabled: t.enabled,
    automatic_processing: t.automatic_processing,
  });

  const removedTags = $derived(savedTags.filter((o) => !tags.some((t) => t.id === o.id)));

  async function countUnfinished(rules: LabelRuleResponse[]) {
    const status = [...STATUS_GROUPS.active, ...STATUS_GROUPS.failed].join(',');
    const pages = await Promise.all(rules.map((r) => sdk.jobs.list({ rule_id: r.id, status, limit: 1 })));
    return pages.reduce((n, p) => n + p.total, 0);
  }

  // Writes tag changes; savedTags tracks progress so a retry after a failure redoes only what's left.
  async function syncTags(sourceId: string) {
    for (const old of removedTags) {
      await sdk.sources.labels.delete({ source_id: sourceId, rule_id: old.id });
      savedTags = savedTags.filter((t) => t.id !== old.id);
    }
    for (const t of tags) {
      const old = savedTags.find((o) => o.id === t.id);
      if (!old) {
        const created = await sdk.sources.labels.create({ source_id: sourceId, labelRuleCreate: tagFields(t) });
        tags = tags.map((x) => (x.id === t.id ? created : x));
        savedTags = [...savedTags, created];
      } else if (JSON.stringify(tagFields(old)) !== JSON.stringify(tagFields(t))) {
        const updated = await sdk.sources.labels.update({ source_id: sourceId, rule_id: t.id, labelRuleUpdate: tagFields(t) });
        savedTags = savedTags.map((x) => (x.id === t.id ? updated : x));
      }
    }
  }

  async function loadSeen(id: string) {
    try {
      const page = await sdk.sourceItems.list({ source_id: id, limit: 500 });
      const set = new Set<string>();
      for (const it of page.items) for (const l of it.labels ?? []) set.add(l);
      seenLabels = [...set].sort();
    } catch {
      /* suggestions are optional */
    }
  }

  const connectionConfig = () => ({
    host,
    port,
    ...(urlPath ? { url_path: urlPath } : {}),
    use_tls: useTls,
    tls_verify: tlsVerify,
    ...(type === 'rtorrent' ? { username } : {}),
  });

  async function test() {
    if (current && connTouched && !password) {
      testResult = { ok: false, text: 'Enter the password to test changed settings' };
      return;
    }
    testResult = null;
    testing = true;
    try {
      const r =
        current && !connTouched
          ? await sdk.sources.test({ source_id: current.id })
          : await sdk.sources.testConfig({
              sourceTestRequest: {
                adapter_type: type,
                connection_config: connectionConfig(),
                credential: password,
              },
            });
      testResult = r.ok
        ? { ok: true, text: `Connected${r.version ? ' (v' + r.version + ')' : ''}` }
        : { ok: false, text: r.error ?? 'Connection failed' };
    } catch (e: any) {
      testResult = { ok: false, text: e.message };
    } finally {
      testing = false;
    }
  }

  function setMethod(method: 'ftps' | 'sftp') {
    const other = method === 'sftp' ? 'ftps' : 'sftp';
    if (fPort === DEFAULT_PORTS[other]) fPort = DEFAULT_PORTS[method];
    fetchResult = null;
    presented = '';
  }

  const fetchInput = (): FetchConfig => ({
    type: fType,
    auth,
    host: fHost,
    port: fPort,
    username: fUser,
    password: auth === 'password' ? fPass : '',
    private_key: auth === 'key' ? fKey : '',
    passphrase: auth === 'key' ? fPhrase : '',
    host_fingerprint: fingerprint || null,
    tls_verify: fVerify,
    path_mappings: fMaps.filter((m) => m.source_prefix && m.remote_prefix),
  });

  function trust(seen: string) {
    pinned = { fingerprint: seen, host: fHost, port: fPort };
    fetchTouched = true;
  }

  // Tests the fetch fields as typed; blank secrets fall back to the saved ones.
  async function testFetch() {
    if (!fHost.trim() || !fUser.trim()) {
      fetchResult = { ok: false, text: 'Enter host and username first' };
      return;
    }
    fetchResult = null;
    presented = '';
    fetchTesting = true;
    try {
      const r = await sdk.sources.fetchTest({
        fetchTest: {
          ...fetchInput(),
          path_mappings: [],
          ...(current ? { source_id: current.id } : {}),
        },
      });
      presented = r.host_fingerprint ?? '';
      if (r.ok && presented && !fingerprint) trust(presented);
      fetchResult = r.ok ? { ok: true, text: 'Connected' } : { ok: false, text: r.error ?? 'Connection failed' };
    } catch (e: any) {
      fetchResult = { ok: false, text: e.message };
    } finally {
      fetchTesting = false;
    }
  }

  async function save(e: SubmitEvent) {
    e.preventDefault();
    if (connMissing || fetchMissing) {
      tab = connMissing ? 'conn' : 'fetch';
      error = 'Fill in the required fields marked *';
      return;
    }
    busy = true;
    error = '';
    try {
      jobsToCancel = await countUnfinished(removedTags);
    } catch (err: any) {
      error = err.message;
      return;
    } finally {
      busy = false;
    }
    if (jobsToCancel) removeTagsOpen = true;
    else await write();
  }

  async function write() {
    removeTagsOpen = false;
    busy = true;
    error = '';
    try {
      const body: Record<string, any> = {
        name,
        connection_config: connectionConfig(),
        poll_interval: pollInterval,
        enabled,
        ...(password ? { credential: password } : {}),
      };
      if ((fetchTouched || !current) && fHost) body.fetch = fetchInput();
      if (current) await sdk.sources.update({ source_id: current.id, sourceUpdate: body });
      // Remember a new source so a retry after a failed tag updates it instead of duplicating it.
      else current = await sdk.sources.create({ sourceCreate: { ...body, adapter_type: type } as SourceCreate });
      await syncTags(current.id);
      open = false;
      onsaved();
    } catch (err: any) {
      error = err.message;
    } finally {
      busy = false;
    }
  }

  let scanning = $state(false);
  async function scan() {
    if (!current) return;
    scanning = true;
    error = '';
    try {
      await sdk.sources.scan({ source_id: current.id });
      // Scans run in the background; refresh once it has had a moment.
      await new Promise((r) => setTimeout(r, 1500));
      onsaved();
    } catch (e: any) {
      error = e.message;
    } finally {
      scanning = false;
    }
  }

  async function remove() {
    if (!current) return;
    try {
      await sdk.sources.delete({ source_id: current.id });
      confirmOpen = false;
      open = false;
      ondeleted();
    } catch (e: any) {
      confirmOpen = false;
      error = e.message;
    }
  }
</script>

{#snippet tester(run: () => void, busy: boolean, result: TestResult | null)}
  <div class="flex flex-wrap items-center gap-3 md:col-span-2">
    <Button size="sm" color="alternative" disabled={busy} onclick={run}>
      {#if busy}<Spinner size="4" class="me-2" />{/if}Test connection
    </Button>
    {#if result}
      <span class="text-sm wrap-anywhere {result.ok ? 'text-green-700 dark:text-green-400' : 'text-red-700 dark:text-red-300'}"
        >{result.text}</span
      >
    {/if}
  </div>
{/snippet}

{#snippet tabButton(id: 'conn' | 'tags' | 'fetch', label: string, missing: boolean)}
  <button
    type="button"
    role="tab"
    aria-selected={tab === id}
    class="-mb-px flex items-center border-b-2 px-4 py-2 text-sm font-medium {tab === id
      ? 'border-primary-500 text-primary-500'
      : 'border-transparent text-gray-500 hover:text-gray-300 dark:text-gray-400'}"
    onclick={() => (tab = id)}
  >
    {label}
    {#if missing}<span class="ms-1.5 inline-block h-2 w-2 rounded-full bg-red-500" title="Required fields missing"></span>{/if}
  </button>
{/snippet}

<Modal bind:open title={current ? `Edit source: ${current.name}` : 'Add source'} size="lg">
  <div class="flex flex-col gap-4">
    {#if error}<Alert color="red">{error}</Alert>{/if}
    {#if current?.last_scan_error}<Alert color="red">Last scan failed: {current.last_scan_error}</Alert>{/if}

    <div role="tablist" class="flex border-b border-gray-200 dark:border-gray-700">
      {@render tabButton('conn', 'Connection', connMissing)}
      {@render tabButton('tags', `Tags (${tags.length})`, false)}
      {@render tabButton('fetch', 'Fetch', fetchMissing)}
    </div>

    <form id="source-form" onsubmit={save} novalidate>
      <!-- svelte-ignore a11y_no_static_element_interactions -->
      <section class="grid gap-4 md:grid-cols-2" class:hidden={tab !== 'conn'} oninput={touch} onchange={touch}>
        <div class="md:col-span-2">
          <Label for="s-name" class="mb-2">Name *</Label>
          <Input id="s-name" bind:value={name} placeholder="Seedbox" />
        </div>
        <div class="md:col-span-2">
          <Label for="s-type" class="mb-2">Type</Label>
          <Select id="s-type" items={SOURCE_TYPES} bind:value={type} disabled={!!current} />
        </div>
        <div class="md:col-span-2">
          <Label for="s-host" class="mb-2">{typeName} host *</Label>
          <Input id="s-host" bind:value={host} placeholder="box.example.com" />
        </div>
        {#if type === 'rtorrent'}
          <div>
            <Label for="s-user" class="mb-2">Username</Label>
            <Input id="s-user" bind:value={username} autocomplete="off" />
          </div>
        {/if}
        <div class={type === 'deluge' ? 'md:col-span-2' : ''}>
          <Label for="s-pass" class="mb-2">{type === 'deluge' ? 'Web UI password' : 'Password'}{needsPassword ? ' *' : ''}</Label>
          <Input
            id="s-pass"
            type="password"
            autocomplete="new-password"
            bind:value={password}
            placeholder={current?.has_credential ? '••••• saved' : ''}
          />
        </div>
        {#if type === 'deluge'}
          <p class="text-sm text-gray-500 md:col-span-2 dark:text-gray-400">
            The address of the Deluge web UI. A standalone web UI listens on port 8112; set it under Advanced.
          </p>
        {/if}
        <div class="md:col-span-2"><Toggle bind:checked={enabled}>Enabled</Toggle></div>
        <details class="rounded-lg border border-gray-200 p-3 md:col-span-2 dark:border-gray-700">
          <summary class="cursor-pointer text-sm font-medium text-gray-500 dark:text-gray-400">Advanced</summary>
          <div class="mt-3 grid gap-4 md:grid-cols-2">
            <div>
              <Label for="s-port" class="mb-2">Port</Label>
              <Input id="s-port" type="number" bind:value={port} />
            </div>
            <div>
              <Label for="s-poll" class="mb-2">Poll interval (seconds)</Label>
              <Input id="s-poll" type="number" min="5" bind:value={pollInterval} />
            </div>
            <div class="md:col-span-2">
              <Label for="s-path" class="mb-2">{type === 'deluge' ? 'URL path' : 'RPC path'}</Label>
              <Input
                id="s-path"
                bind:value={urlPath}
                placeholder={type === 'deluge' ? 'deluge/' : 'rutorrent/plugins/rpc/rpc.php'}
              />
            </div>
            <div class="flex flex-wrap gap-4 md:col-span-2">
              <Toggle bind:checked={useTls}>TLS</Toggle>
              <Toggle bind:checked={tlsVerify}>Verify certificate</Toggle>
            </div>
          </div>
        </details>
        {@render tester(test, testing, testResult)}
      </section>

      <!-- svelte-ignore a11y_no_static_element_interactions -->
      <section
        class="grid gap-4 md:grid-cols-2"
        class:hidden={tab !== 'fetch'}
        oninput={() => (fetchTouched = true)}
        onchange={() => (fetchTouched = true)}
      >
        <p class="text-sm text-gray-500 md:col-span-2 dark:text-gray-400">
          How finished downloads are fetched. Optional: without it, jobs wait on the seedbox.
        </p>
        <div class="md:col-span-2">
          <Label for="f-type" class="mb-2">Method</Label>
          <Select
            id="f-type"
            items={METHODS}
            bind:value={fType}
            onchange={(e) => setMethod(e.currentTarget.value as 'ftps' | 'sftp')}
          />
        </div>
        <div class="md:col-span-2">
          <Label for="f-host" class="mb-2">Server host{fetchUsed ? ' *' : ''}</Label>
          <Input id="f-host" bind:value={fHost} placeholder="box.example.com" />
        </div>
        {#if fType === 'sftp'}
          <div class="flex flex-wrap gap-4 md:col-span-2">
            <Radio name="f-auth" value="password" bind:group={fAuth}>Password</Radio>
            <Radio name="f-auth" value="key" bind:group={fAuth}>Private key</Radio>
          </div>
        {/if}
        <div class={auth === 'key' ? 'md:col-span-2' : ''}>
          <Label for="f-user" class="mb-2">Username{fetchUsed ? ' *' : ''}</Label>
          <Input id="f-user" bind:value={fUser} autocomplete="off" />
        </div>
        {#if auth === 'password'}
          <div>
            <Label for="f-pass" class="mb-2">Password{fetchUsed && !pwSaved ? ' *' : ''}</Label>
            <Input
              id="f-pass"
              type="password"
              autocomplete="new-password"
              bind:value={fPass}
              placeholder={pwSaved ? '••••• saved' : ''}
            />
          </div>
        {:else}
          <div class="md:col-span-2">
            <Label for="f-key" class="mb-2">Private key{fetchUsed && !keySaved ? ' *' : ''}</Label>
            <Textarea
              id="f-key"
              rows={5}
              class="w-full font-mono text-xs dark:bg-gray-700"
              spellcheck="false"
              autocomplete="off"
              bind:value={fKey}
              placeholder={keySaved ? '••••• saved' : '-----BEGIN OPENSSH PRIVATE KEY-----'}
            />
          </div>
          <div class="md:col-span-2">
            <Label for="f-phrase" class="mb-2">Passphrase (if the key has one)</Label>
            <Input id="f-phrase" type="password" autocomplete="new-password" bind:value={fPhrase} />
          </div>
        {/if}
        <div class="space-y-2 md:col-span-2">
          <Label>Path mappings (source path → server path)</Label>
          {#each fMaps as m, i}
            <div class="flex gap-2">
              <Input placeholder="/downloads" bind:value={m.source_prefix} />
              <Input placeholder="/files" bind:value={m.remote_prefix} />
              <Button
                size="xs"
                color="alternative"
                onclick={() => {
                  fMaps.splice(i, 1);
                  fetchTouched = true;
                }}>Remove</Button
              >
            </div>
          {/each}
          <Button
            size="xs"
            color="alternative"
            onclick={() => {
              fMaps.push({ source_prefix: '', remote_prefix: '' });
              fetchTouched = true;
            }}>Add mapping</Button
          >
        </div>
        <details class="rounded-lg border border-gray-200 p-3 md:col-span-2 dark:border-gray-700">
          <summary class="cursor-pointer text-sm font-medium text-gray-500 dark:text-gray-400">Advanced</summary>
          <div class="mt-3 grid gap-4 md:grid-cols-2">
            <div>
              <Label for="f-port" class="mb-2">Port</Label>
              <Input id="f-port" type="number" bind:value={fPort} />
            </div>
            {#if fType === 'ftps'}
              <div class="flex items-end"><Toggle bind:checked={fVerify}>Verify certificate</Toggle></div>
            {/if}
          </div>
        </details>
        {#if fType === 'sftp'}
          <div class="space-y-1 text-sm md:col-span-2">
            <p class="font-medium text-gray-900 dark:text-gray-300">Server fingerprint</p>
            <p class="break-all text-gray-500 dark:text-gray-400 {fingerprint ? 'font-mono' : ''}">
              {fingerprint || 'Not verified yet: saved on first connection'}
            </p>
            {#if fingerprint && presented && presented !== fingerprint}
              <Button
                size="xs"
                color="alternative"
                onclick={() => {
                  trust(presented);
                  fetchResult = null;
                }}>Accept new fingerprint</Button
              >
            {/if}
          </div>
        {/if}
        {@render tester(testFetch, fetchTesting, fetchResult)}
      </section>
    </form>

    <div class:hidden={tab !== 'tags'}>
      {#key current?.id}
        <TagRulesTable bind:rules={tags} {libraries} {seenLabels} />
      {/key}
    </div>

    <div class="flex flex-wrap items-center gap-2 border-t border-gray-200 pt-4 dark:border-gray-700">
      {#if current}
        <Button color="red" outline onclick={() => (confirmOpen = true)}>Delete</Button>
        <Button color="alternative" disabled={scanning || !current.enabled} onclick={scan}>
          {#if scanning}<Spinner size="4" class="me-2" />{/if}Scan now
        </Button>
      {/if}
      <Button color="alternative" class="ms-auto" onclick={() => (open = false)}>Close</Button>
      <Button type="submit" form="source-form" disabled={busy}>
        {#if busy}<Spinner size="4" class="me-2" />{/if}Save
      </Button>
    </div>
  </div>
</Modal>

<Modal bind:open={confirmOpen} title="Delete source" size="xs">
  <p>
    Delete <strong>{current?.name}</strong>? Its tag mappings, fetch config and job history are removed
    too.
  </p>
  <div class="mt-4 flex justify-end gap-2">
    <Button color="alternative" onclick={() => (confirmOpen = false)}>Cancel</Button>
    <Button color="red" onclick={remove}>Delete</Button>
  </div>
</Modal>

<Modal bind:open={removeTagsOpen} title={removedTags.length === 1 ? 'Remove tag' : 'Remove tags'} size="xs">
  <p>
    Removing <strong>{removedTags.map((t) => t.label).join(', ')}</strong> cancels {jobsToCancel} unfinished
    {jobsToCancel === 1 ? 'job' : 'jobs'}. Cancelled jobs stay in the job list.
  </p>
  <div class="mt-4 flex justify-end gap-2">
    <Button color="alternative" onclick={() => (removeTagsOpen = false)}>Cancel</Button>
    <Button color="red" onclick={write}>Remove and save</Button>
  </div>
</Modal>
