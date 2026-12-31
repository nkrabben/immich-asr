<script lang="ts">
  import { onMount } from 'svelte';
  import { api } from './api';
  import { toast } from './state.svelte';

  let { id }: { id: string } = $props();
  let tags = $state<{ id: string; name: string; short: string; removable: boolean }[] | null>(null);
  let choices = $state<{ parent: string; all: string[]; recent: string[] }>({ parent: '', all: [], recent: [] });
  let typed = $state('');
  let busy = $state(false);
  let error = $state('');

  const SHOWN = 40;
  const query = $derived(typed.trim().toLowerCase());
  // Already on the video. With a parent, a tag outside it can share a name with one inside: that's another tag.
  const taken = $derived((tags ?? []).filter((t) => !choices.parent || t.short !== t.name).map((t) => t.short));
  // Last used first, then the rest by name; typing narrows it down.
  const matches = $derived(
    [...choices.recent, ...choices.all.filter((n) => !choices.recent.includes(n))].filter((n) => !taken.includes(n) && n.toLowerCase().includes(query))
  );
  const isNew = $derived(query && ![...choices.all, ...taken].some((n) => n.toLowerCase() === query));

  async function load() {
    [tags, choices] = await Promise.all([api.get<typeof tags>(`/api/videos/${id}/tags`), api.get<typeof choices>('/api/tags')]);
  }

  async function attempt(work: () => Promise<unknown>) {
    if (busy) return;
    busy = true;
    error = '';
    try {
      await work();
      await load();
    } catch (e: any) {
      error = /HTTP 40[13]/.test(e.message)
        ? "Immich refused. The API key needs the permissions tag.read, tag.create and tag.asset."
        : e.message;
    }
    busy = false;
  }
  onMount(() => attempt(async () => {}));

  const add = (name: string) =>
    attempt(async () => {
      const r = await api.post<{ name: string }>(`/api/videos/${id}/tags`, { name });
      toast(`Tagged ${r.name}`);
      typed = '';
    });

  function enter(e: Event) {
    e.preventDefault();
    // An existing tag by its exact name, or a new one.
    const exact = matches.find((n) => n.toLowerCase() === query);
    if (exact || isNew) add(exact ?? query);
  }
</script>

<section aria-label="Tags">
  <div class="row on">
    {#each tags ?? [] as t (t.id)}
      <span class="tag">{t.short}{#if t.removable}<button class="plain" aria-label="Remove {t.short}" disabled={busy}
            onclick={() => attempt(() => api.del(`/api/videos/${id}/tags/${t.id}`))}>×</button>{/if}</span>
    {:else}
      <span class="muted small">{tags ? 'No tags on this video yet.' : error ? '' : 'Loading…'}</span>
    {/each}
  </div>
  {#if error}<p class="err small" role="alert">{error}</p>{/if}
  <form onsubmit={enter}>
    <input aria-label="Find or create a tag" placeholder={choices.parent ? `Find or create a tag in ${choices.parent}` : 'Find or create a tag'} bind:value={typed} autocapitalize="none" autocomplete="off" enterkeyhint="done" />
  </form>
  <div class="row choices">
    {#if isNew}<button class="new" disabled={busy} onclick={() => add(query)}>Create “{query}”</button>{/if}
    {#each matches.slice(0, SHOWN) as name (name)}
      <button disabled={busy} onclick={() => add(name)}>{name}</button>
    {/each}
    {#if matches.length > SHOWN}<span class="muted small">{matches.length - SHOWN} more. Type to find them.</span>{/if}
  </div>
</section>

<style>
  section { padding: .75rem; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: .6rem; }
  .on { max-height: 84px; overflow-y: auto; }
  .tag { background: var(--primary-soft); color: var(--primary); border-radius: 999px; padding: 0 .8rem; min-height: 38px; display: inline-flex; align-items: center; overflow-wrap: anywhere; }
  .tag button { min-height: 38px; min-width: 36px; padding: 0; margin-right: -.7rem; font-size: 1.3rem; color: inherit; }
  input { width: 100%; }
  .choices { max-height: 22dvh; overflow-y: auto; overscroll-behavior: contain; padding: 3px; }
  .choices button { min-height: 40px; max-width: 100%; white-space: normal; overflow-wrap: anywhere; }
  .choices .new { border-color: var(--primary); color: var(--primary); }
  p { margin: 0; }
</style>
