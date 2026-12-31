<script lang="ts">
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { api, clock, type Summary } from '$lib/api';
  import VideoRow from '$lib/VideoRow.svelte';

  type Result = Summary & { lines: { start: number; text: string }[] };
  let q = $state(page.url.searchParams.get('q') ?? '');
  let results = $state<Result[] | null>(null);
  let error = $state('');

  $effect(() => {
    const query = q.trim();
    const t = setTimeout(async () => {
      // In the address, so Back from a video returns to the results.
      const url = query ? `/search?q=${encodeURIComponent(query)}` : '/search';
      if (url !== location.pathname + location.search) goto(url, { replaceState: true, keepFocus: true, noScroll: true });
      try {
        const r = query ? await api.get<Result[]>(`/api/search?q=${encodeURIComponent(query)}`) : null;
        if (query === q.trim()) results = r;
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
{#if error}<p class="err">{error}</p>{/if}
{#if results}
  {#each results as r (r.id)}
    <VideoRow video={r}>
      <ul>
        {#each r.lines as l}
          <li><a href="/v/{r.id}?t={l.start}"><span class="muted">{clock(l.start)}</span>
            <span>{#each parts(l.text) as p, i}{#if i % 2}<mark>{p}</mark>{:else}{p}{/if}{/each}</span></a></li>
        {/each}
      </ul>
    </VideoRow>
  {:else}
    <p class="muted">Nothing found. All the words have to be in the same line.</p>
  {/each}
{/if}

<style>
  input { width: 100%; margin-bottom: .75rem; }
  ul { list-style: none; margin: 0 0 .6rem; padding: 0; }
  li a { display: flex; gap: .7rem; padding: .6rem 0; color: inherit; text-decoration: none; }
</style>
