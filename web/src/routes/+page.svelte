<script lang="ts">
  import { untrack } from 'svelte';
  import { afterNavigate, beforeNavigate, goto } from '$app/navigation';
  import { page } from '$app/state';
  import { api, month, type Summary } from '$lib/api';
  import { app, lastList, refresh, setOrder, toast } from '$lib/state.svelte';
  import VideoRow from '$lib/VideoRow.svelte';

  const views: Record<string, [label: string, empty: string]> = {
    to_review: ['To review', 'Nothing to review.'],
    in_progress: ['In progress', "Videos move here when you change something in them."],
    done: ['Done', 'Nothing finished yet.'],
    no_speech: ['No speech', 'No videos without speech.'],
    waiting: ['Waiting', 'Everything has been transcribed.'],
    failed: ['Failed', 'No problems.'],
    removed: ['Removed', 'No transcripts of removed videos.']
  };
  const view = $derived(page.url.searchParams.get('view') ?? 'to_review');
  const counts = $derived(app.status?.counts ?? {});
  // The first three always; the others only when there is something in them.
  const shown = $derived(Object.keys(views).filter((k, i) => i < 3 || counts[k] || k === view));

  const PAGE = 50;
  const count = $derived(counts[view]); // on its own, so other news from the server doesn't reload the list
  const key = $derived(`${view} ${app.oldestFirst}`);

  const kept = untrack(() => lastList.key === key);
  let videos = $state.raw<Summary[]>(kept ? lastList.videos : []);
  let more = $state(kept && lastList.more);
  let loaded = $state(kept ? lastList.key : '');
  let error = $state('');
  let latest = 0;

  /** Everything shown so far again, or one page further. */
  async function load(further = false) {
    const [mine, wanted] = [++latest, key];
    const have = loaded === wanted ? videos.length : 0;
    const range = further ? `offset=${have}` : `limit=${Math.max(have, PAGE)}`;
    try {
      const r = await api.get<{ videos: Summary[]; more: boolean }>(`/api/videos?view=${view}&oldest_first=${app.oldestFirst}&${range}`);
      if (mine !== latest) return; // something newer was asked for
      const known = new Set(further ? videos.map((v) => v.id) : []);
      videos = further ? [...videos, ...r.videos.filter((v) => !known.has(v.id))] : r.videos;
      more = r.more;
      loaded = wanted;
      error = '';
    } catch (e: any) {
      if (mine === latest) error = e.message;
    }
  }
  // Again when the count changes, so finished videos turn up by themselves.
  $effect(() => {
    count;
    key;
    untrack(() => load());
  });

  /** Fetch more a little before the end of the list comes into view. */
  function nearEnd(button: HTMLElement) {
    const seen = new IntersectionObserver(([e]) => e.isIntersecting && load(true), { rootMargin: '600px' });
    seen.observe(button);
    return () => seen.disconnect();
  }

  let arrived = false;
  afterNavigate(() => {
    if (kept && !arrived) window.scrollTo(0, lastList.scroll); // here, since SvelteKit goes to the top first
    arrived = true;
  });
  beforeNavigate(() => {
    if (loaded === key) Object.assign(lastList, { key, videos, more, scroll: window.scrollY });
  });
  $effect(() => {
    app.listUrl = page.url.pathname + page.url.search;
  });

  async function act(path: string, message: string) {
    try {
      await api.post(path);
      toast(message);
      setTimeout(refresh, 1500);
      load();
    } catch (e: any) {
      toast(e.message);
    }
  }

  function left(s: number): string {
    return s < 90 ? 'about a minute' : s < 5400 ? `about ${Math.round(s / 60)} minutes` : `about ${Math.round(s / 3600)} hours`;
  }
</script>

{#if app.status}
  <p class="muted small row">
    <span>
      {#if app.status.working}
        Transcribing {app.status.working}. {counts.waiting} left{app.status.seconds_left ? `, ${left(app.status.seconds_left)}` : ''}.
      {:else if app.status.finding_voices}
        Finding speakers in {app.status.finding_voices}. {app.status.voices_left} left.
      {:else if app.status.loading}
        Getting ready (the first time downloads the speech models)…
      {:else if app.status.last_scan}
        Checked Immich at {new Date(app.status.last_scan).toLocaleTimeString([], { timeStyle: 'short' })}.
      {:else}
        Not checked yet.
      {/if}
    </span>
    <span class="spacer"></span>
    <button onclick={() => act('/api/scan', 'Checking Immich for new videos')}>Check now</button>
  </p>
{/if}

<div class="views" role="tablist">
  {#each shown as k}
    <button role="tab" aria-selected={k === view} onclick={() => goto(k === 'to_review' ? '/' : `/?view=${k}`, { noScroll: true })}>
      {views[k][0]}{counts[k] ? ` ${counts[k]}` : ''}
    </button>
  {/each}
</div>

<div class="row order">
  <button aria-label="Order: {app.oldestFirst ? 'oldest' : 'newest'} first" onclick={() => setOrder(!app.oldestFirst)}>
    {app.oldestFirst ? '↑ Oldest first' : '↓ Newest first'}</button>
</div>

{#if error}<p class="err">{error}</p>{/if}
{#if loaded !== key}
  {#if !error}<p class="muted">Loading…</p>{/if}
{:else}
  {#each videos as v, i (v.id)}
    {#if i === 0 || month(v.taken_at) !== month(videos[i - 1].taken_at)}<h2>{month(v.taken_at)}</h2>{/if}
    <VideoRow video={v}>
      {#if v.state === 'failed'}<button onclick={() => act(`/api/videos/${v.id}/retry`, 'Trying again')}>Try again</button>{/if}
    </VideoRow>
  {:else}
    <p class="muted">{view === 'to_review' && counts.waiting ? 'The first transcripts will appear here.' : views[view]?.[1]}</p>
  {/each}
  {#if more}<button {@attach nearEnd} onclick={() => load(true)}>Show more</button>{/if}
  {#if view === 'failed' && videos.length > 1}<button onclick={() => act('/api/retry', 'Trying all of them again')}>Try all again</button>{/if}
{/if}

<style>
  .views { display: flex; gap: .4rem; overflow-x: auto; margin: 0 -1rem .5rem; padding: 3px 1rem; scrollbar-width: none; }
  .views button { flex: none; }
  .order { justify-content: end; }
  h2 { margin: .8rem 0 .2rem; color: var(--muted); }
  .views [aria-selected='true'] { background: var(--primary-soft); color: var(--primary); border-color: transparent; font-weight: 600; }
</style>
