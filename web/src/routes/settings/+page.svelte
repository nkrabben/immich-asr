<script lang="ts">
  import { onMount } from 'svelte';
  import { api, type TagMode } from '$lib/api';
  import { refresh, toast } from '$lib/state.svelte';

  type Names = { to_review: string; done: string; no_speech: string };
  type Tags = {
    mode: TagMode; names: Names; parent: string; pending: number;
    preview: { video_id: string; file_name: string; add: string; remove: { name: string; ours: boolean }[] }[];
    log: { at: string; action: 'add' | 'remove'; name: string; video_id: string; file_name: string | null }[];
  };
  const labels: [keyof Names, string][] = [['to_review', 'Transcribed, not proofread yet'], ['done', 'Proofread'], ['no_speech', 'No speech found']];
  const modes: [TagMode, string, string][] = [
    ['off', 'Off', 'No status tags.'],
    ['dry_run', 'Dry run', 'Shows below what would be tagged, without doing it.'],
    ['on', 'On', 'Keeps the tags below up to date on every video.']
  ];

  let tags = $state<Tags | null>(null);
  let mode = $state<TagMode>('off');
  let names = $state<Names>({ to_review: '', done: '', no_speech: '' });
  let parent = $state('');
  let conn = $state({ immich_url: '', immich_public_url: '', has_key: false });
  let key = $state('');
  let busy = $state(false);
  let error = $state({ tags: '', conn: '' });

  const changed = $derived(tags && (mode !== tags.mode || parent !== tags.parent || labels.some(([k]) => names[k] !== tags!.names[k])));

  function show(t: Tags) {
    tags = t;
    mode = t.mode;
    names = { ...t.names };
    parent = t.parent;
  }

  onMount(async () => {
    try {
      conn = await api.get('/api/settings/connection');
      show(await api.get<Tags>('/api/settings/tags'));
    } catch (e: any) {
      error.tags = e.message;
    }
  });

  async function attempt(where: 'tags' | 'conn', work: () => Promise<void>) {
    busy = true;
    error[where] = '';
    try {
      await work();
    } catch (e: any) {
      error[where] = e.message;
    }
    busy = false;
  }

  const saveTags = (e: Event) => {
    e.preventDefault();
    attempt('tags', async () => {
      show(await api.put<Tags>('/api/settings/tags', { mode, names, parent }));
      toast('Saved');
      refresh();
    });
  };

  const undo = () => {
    if (!confirm('Remove every tag this app added in Immich, including ones you picked here, and switch status tags off? Tags you added in Immich stay.')) return;
    attempt('tags', async () => {
      const r = await api.post<{ removed: number }>('/api/settings/tags/undo');
      show(await api.get<Tags>('/api/settings/tags'));
      toast(`Removed ${r.removed} ${r.removed === 1 ? 'tag' : 'tags'}`);
    });
  };

  const saveConn = (e: Event) => {
    e.preventDefault();
    attempt('conn', async () => {
      const r = await api.put<{ version: string }>('/api/settings/connection', {
        immich_url: conn.immich_url, immich_public_url: conn.immich_public_url, immich_api_key: key
      });
      key = '';
      conn.has_key = true;
      toast(`Connected to Immich ${r.version}`);
      setTimeout(refresh, 1500);
    });
  };

  async function logout() {
    await api.post('/api/logout');
    location.href = '/';
  }
</script>

<!-- Only once loaded, or loading could overwrite what's being typed. -->
{#if !tags}
  <p class={error.tags ? 'err' : 'muted'}>{error.tags || 'Loading…'}</p>
{:else}
<div class="stack">
  <form class="card stack" onsubmit={saveTags}>
    <h1>Tags in Immich</h1>
    <h2>Your own tags</h2>
    <label class="field"><span>Parent tag</span><input bind:value={parent} placeholder="Any tag" autocapitalize="none" autocomplete="off" /></label>
    <p class="muted small">While proofreading, you see and edit only the tags under this one, and new ones are created in it. Leave it empty to use all your tags. Changing it doesn't touch tags already on videos.</p>
    <h2>Status tags</h2>
    <p class="muted small">Added by the app as you work.</p>
    {#each modes as [value, label, about]}
      <label class="mode"><input type="radio" name="mode" {value} bind:group={mode} /><span><b>{label}</b><br /><span class="muted small">{about}</span></span></label>
    {/each}
    <h2>Status tag names</h2>
    <p class="muted small">Use / for levels. Saved in lower case. Leave one empty to not use it. After a rename, videos move to the new tag, and the old one stays in Immich, empty.</p>
    {#each labels as [k, label]}
      <label class="field"><span>{label}</span><input bind:value={names[k]} autocapitalize="none" autocomplete="off" /></label>
    {/each}
    <p class="muted small">For any tags, the API key also needs <code>tag.read</code>, <code>tag.create</code> and <code>tag.asset</code>.</p>
    {#if error.tags}<p class="err" role="alert">{error.tags}</p>{/if}
    <div class="row"><button class="primary" disabled={busy || !changed}>Save</button></div>

    {#if tags && tags.mode !== 'off' && tags.pending}
      <h2>{tags.mode === 'dry_run' ? 'Would change' : 'About to change'}: {tags.pending} {tags.pending === 1 ? 'video' : 'videos'}</h2>
      <ul>
        {#each tags.preview as p}
          <li><a href="/v/{p.video_id}">{p.file_name}</a>{#if p.add} + {p.add}{/if}{#each p.remove.filter((r) => r.ours) as r} − {r.name}{/each}</li>
        {/each}
        {#if tags.pending > tags.preview.length}<li class="muted">and {tags.pending - tags.preview.length} more</li>{/if}
      </ul>
    {/if}
    {#if tags?.log.length}
      <details>
        <summary>Changes made in Immich</summary>
        <ul>
          {#each tags.log as l}
            <li>{l.action === 'add' ? '+' : '−'} {l.name} <span class="muted small">{l.file_name} · {new Date(l.at).toLocaleString()}</span></li>
          {/each}
        </ul>
        <button type="button" class="danger" disabled={busy} onclick={undo}>Remove all tags this app added</button>
      </details>
    {/if}
  </form>

  <form class="card stack" onsubmit={saveConn}>
    <h1>Connection</h1>
    <label class="field"><span>Immich address, as this app reaches it</span><input type="url" required bind:value={conn.immich_url} /></label>
    <label class="field"><span>Immich address in your browser, for links</span><input type="url" bind:value={conn.immich_public_url} /></label>
    <label class="field"><span>API key</span><input type="password" bind:value={key} autocomplete="off" placeholder={conn.has_key ? 'Saved. Type to replace it.' : ''} /></label>
    {#if error.conn}<p class="err" role="alert">{error.conn}</p>{/if}
    <div class="row"><button class="primary" disabled={busy}>Test and save</button></div>
  </form>

  <div class="card stack">
    <h1>Export</h1>
    <p class="muted small">Every transcript as captions (.vtt), text (.txt) and a full record (.json) with the original, your corrections, the model version and the video's checksum.</p>
    <div class="row"><a class="button" href="/api/export.zip" download>Download all</a></div>
  </div>
  <div class="row"><button onclick={logout}>Log out</button></div>
</div>
{/if}

<style>
  h1, p { margin: 0; }
  h2 { margin: .5rem 0 0; }
  .mode { display: flex; gap: .7rem; align-items: start; }
  .mode input { width: 20px; height: 20px; margin: .1rem 0 0; flex: none; }
  ul { margin: 0; padding-left: 1.1rem; }
  li { margin: .3rem 0; overflow-wrap: anywhere; }
  summary { min-height: 44px; display: list-item; align-content: center; cursor: pointer; }
</style>
