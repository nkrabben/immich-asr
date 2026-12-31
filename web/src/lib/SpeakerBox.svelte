<script lang="ts">
  import { onMount, untrack } from 'svelte';
  import { api } from './api';
  import { isNumbered, type Scope } from './cues';

  let { id, speaker, inUse, onpick }: {
    id: string; speaker: string; inUse: string[]; onpick: (name: string, scope: Scope) => void;
  } = $props();

  let people = $state<{ here: string[]; others: string[] }>({ here: [], others: [] });
  let typed = $state('');
  let error = $state('');
  // A numbered voice is one person throughout; a wrong name is usually just that line.
  let scope = $state<Scope>(untrack(() => (isNumbered(speaker) ? 'all' : speaker ? 'line' : 'on')));

  const scopes = $derived<[Scope, string][]>([
    ['line', 'This line'],
    ['on', 'From here on'],
    ['all', speaker ? `All ${speaker} lines` : 'All lines without a name']
  ]);
  const query = $derived(typed.trim().toLowerCase());
  const names = $derived(
    [...new Set([...people.here, ...inUse, ...people.others])].filter((n) => n !== speaker && n.toLowerCase().includes(query))
  );

  onMount(async () => {
    try {
      people = await api.get(`/api/videos/${id}/people`);
    } catch (e: any) {
      error = `Couldn't get names from Immich: ${e.message}`;
    }
  });

  function enter(e: Event) {
    e.preventDefault();
    if (query) onpick(names.find((n) => n.toLowerCase() === query) ?? typed.trim().replace(/\s+/g, ' '), scope);
  }
</script>

<section aria-label="Speaker">
  <div class="scopes" role="radiogroup" aria-label="Which lines">
    {#each scopes as [value, label]}
      <button role="radio" aria-checked={scope === value} onclick={() => (scope = value)}>{label}</button>
    {/each}
  </div>
  <form onsubmit={enter}>
    <input aria-label="Name" placeholder="Find or type a name" bind:value={typed} autocomplete="off" autocapitalize="words" maxlength="100" enterkeyhint="done" />
  </form>
  {#if error}<p class="err small" role="alert">{error}</p>{/if}
  <div class="row names">
    {#if query && !names.some((n) => n.toLowerCase() === query)}<button class="new" onclick={enter}>Use “{typed.trim()}”</button>{/if}
    {#each names as n (n)}
      <button class={{ here: people.here.includes(n) }} onclick={() => onpick(n, scope)}>{n}</button>
    {/each}
    {#if speaker && !query}<button class="muted" onclick={() => onpick('', scope)}>No name</button>{/if}
  </div>
  {#if people.here.length}<p class="muted small">Outlined names are people Immich sees in this video.</p>{/if}
</section>

<style>
  section { padding: .75rem; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; gap: .6rem; }
  .scopes { display: flex; gap: .4rem; overflow-x: auto; padding: 3px; scrollbar-width: none; }
  .scopes button { flex: none; min-height: 40px; }
  [aria-checked='true'] { background: var(--primary-soft); color: var(--primary); border-color: transparent; font-weight: 600; }
  input { width: 100%; }
  .names { max-height: 22dvh; overflow-y: auto; overscroll-behavior: contain; padding: 3px; }
  .names button { min-height: 40px; max-width: 100%; white-space: normal; overflow-wrap: anywhere; }
  .names .here, .names .new { border-color: var(--primary); }
  p { margin: 0; }
</style>
