<script lang="ts">
  import { onMount } from 'svelte';
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { api, clock, type Summary } from '$lib/api';
  import { app } from '$lib/state.svelte';
  import VideoRow from '$lib/VideoRow.svelte';

  type Result = Summary & { lines: { start: number; text: string; speaker: string }[] };
  let q = $state(page.url.searchParams.get('q') ?? '');
  let who = $state(page.url.searchParams.get('speaker') ?? '');
  let names = $state<string[]>([]);
  let results = $state<Result[] | null>(null);
  let error = $state('');
  let latest = 0;

  onMount(async () => {
    names = await api.get<string[]>('/api/speakers').catch(() => []);
  });

  $effect(() => {
    const wanted = new URLSearchParams();
    if (q.trim()) wanted.set('q', q.trim());
    if (who) wanted.set('speaker', who);
    const query = wanted.toString();
    const mine = ++latest;
    const t = setTimeout(async () => {
      // In the address, so Back from a video returns to the results.
      const url = query ? `/search?${query}` : '/search';
      app.listUrl = url;
      if (url !== location.pathname + location.search) goto(url, { replaceState: true, keepFocus: true, noScroll: true });
      try {
        const r = query ? await api.get<Result[]>(`/api/search?${query}`) : null;
        if (mine === latest) results = r;
        error = '';
      } catch (e: any) {
        error = e.message;
      }
    }, 250);
    return () => clearTimeout(t);
  });

  // The server marks matches with control characters, so the text is never treated as HTML.
  const parts = (text: string) => text.split(/[\x02\x03]/);
</script>

<!-- svelte-ignore a11y_autofocus -->
<input type="search" aria-label="Search what was said" placeholder="Search what was said" bind:value={q} autofocus={!q} />
{#if names.length || who}
  <select aria-label="Said by" bind:value={who}>
    <option value="">Said by anyone</option>
    {#each who && !names.includes(who) ? [who, ...names] : names as n}<option value={n}>{n}</option>{/each}
  </select>
{/if}
{#if error}<p class="err">{error}</p>{/if}
{#if results}
  {#each results as r (r.id)}
    <VideoRow video={r}>
      <ul>
        {#each r.lines as l}
          <li><a href="/v/{r.id}?t={l.start}"><span class="muted">{clock(l.start)}</span>
            <span>{#if l.speaker}<b>{l.speaker}:</b> {/if}{#each parts(l.text) as p, i}{#if i % 2}<mark>{p}</mark>{:else}{p}{/if}{/each}</span></a></li>
        {/each}
      </ul>
    </VideoRow>
  {:else}
    <p class="muted">Nothing found. All the words have to be in the same line.</p>
  {/each}
{/if}

<style>
  input, select { width: 100%; margin-bottom: .75rem; min-height: 44px; }
  ul { list-style: none; margin: 0 0 .6rem; padding: 0; }
  li a { display: flex; gap: .7rem; padding: .6rem 0; color: inherit; text-decoration: none; }
</style>
