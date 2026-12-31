<script lang="ts">
  import { onMount } from 'svelte';
  import { api, type TagMode } from './api';
  import { toast } from './state.svelte';

  let { id, mode }: { id: string; mode: TagMode } = $props();
  let tags = $state<{ id: string; name: string; removable: boolean }[] | null>(null);
  let all = $state<string[]>([]);
  let name = $state('');
  let busy = $state(false);
  let error = $state('');

  async function attempt(work: () => Promise<unknown>) {
    busy = true;
    error = '';
    try {
      await work();
      tags = await api.get(`/api/videos/${id}/tags`);
    } catch (e: any) {
      error = e.message;
    }
    busy = false;
  }

  onMount(() => attempt(async () => (all = await api.get('/api/tags'))));

  function add(e: Event) {
    e.preventDefault();
    attempt(async () => {
      const r = await api.post<{ name: string }>(`/api/videos/${id}/tags`, { name });
      toast(`Tagged ${r.name}`);
      if (!all.includes(r.name)) all = [...all, r.name].sort();
      name = '';
    });
  }
</script>

<div class="box">
  <div class="row">
    {#each tags ?? [] as t (t.id)}
      <span class="tag">{t.name}{#if t.removable}<button class="plain" aria-label="Remove {t.name}" disabled={busy}
            onclick={() => attempt(() => api.del(`/api/videos/${id}/tags/${t.id}`))}>×</button>{/if}</span>
    {:else}
      <span class="muted small">{tags ? 'No tags on this video.' : error ? '' : 'Loading…'}</span>
    {/each}
  </div>
  <form class="row" onsubmit={add}>
    <input list="all-tags" aria-label="Add a tag" placeholder="Add a tag" bind:value={name} autocapitalize="none" autocomplete="off" />
    <datalist id="all-tags">{#each all as t}<option value={t}></option>{/each}</datalist>
    <button disabled={busy || !name.trim() || mode !== 'on'}>Add</button>
  </form>
  {#if mode === 'dry_run'}<p class="muted small">Dry run is on, so tags can't be added yet. Switch them on in Settings.</p>{/if}
  {#if error}<p class="err small" role="alert">{error}</p>{/if}
</div>

<style>
  .box { padding: .75rem 1rem; border-top: 1px solid var(--border); display: flex; flex-direction: column; gap: .6rem; max-height: 45dvh; overflow-y: auto; }
  .tag { background: var(--panel); border-radius: 999px; padding: 0 .8rem; min-height: 36px; display: inline-flex; align-items: center; }
  .tag button { min-height: 36px; padding: 0 .4rem; margin-right: -.6rem; font-size: 1.2rem; }
  input { flex: 1; min-width: 0; }
  p { margin: 0; }
</style>
