<script lang="ts">
  import { goto } from '$app/navigation';
  import { page } from '$app/state';
  import { api, type Summary } from '$lib/api';
  import { app, refresh, toast } from '$lib/state.svelte';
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

  let videos = $state<Summary[]>([]);
  let more = $state(false);
  let loaded = $state('');
  let error = $state('');

  async function load(v: string, offset = 0) {
    try {
      const r = await api.get<{ videos: Summary[]; more: boolean }>(`/api/videos?view=${v}&offset=${offset}`);
      if (v !== view) return; // switched while loading
      videos = offset ? [...videos, ...r.videos] : r.videos;
      more = r.more;
      loaded = v;
      error = '';
    } catch (e: any) {
      error = e.message;
    }
  }
  // Again when the count changes, so finished videos turn up by themselves.
  $effect(() => {
    counts[view];
    load(view);
  });

  async function act(path: string, message: string) {
    try {
      await api.post(path);
      toast(message);
      setTimeout(refresh, 1500);
      load(view);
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
      {:else if app.status.loading}
        Loading the speech model (the first time downloads 650 MB)…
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

{#if error}
  <p class="err">{error}</p>
{:else if loaded !== view}
  <p class="muted">Loading…</p>
{:else}
  {#each videos as v (v.id)}
    <VideoRow video={v}>
      {#if v.state === 'failed'}<button onclick={() => act(`/api/videos/${v.id}/retry`, 'Trying again')}>Try again</button>{/if}
    </VideoRow>
  {:else}
    <p class="muted">{view === 'to_review' && counts.waiting ? 'The first transcripts will appear here.' : views[view]?.[1]}</p>
  {/each}
  {#if more}<button onclick={() => load(view, videos.length)}>Show more</button>{/if}
  {#if view === 'failed' && videos.length > 1}<button onclick={() => act('/api/retry', 'Trying all of them again')}>Try all again</button>{/if}
{/if}

<style>
  .views { display: flex; gap: .4rem; overflow-x: auto; margin: 0 -1rem .5rem; padding: 3px 1rem; scrollbar-width: none; }
  .views button { flex: none; }
  .views [aria-selected='true'] { background: var(--primary-soft); color: var(--primary); border-color: transparent; font-weight: 600; }
</style>
