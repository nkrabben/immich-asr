<script lang="ts">
  import type { Snippet } from 'svelte';
  import { clock, taken, type Summary } from './api';

  let { video, children }: { video: Summary; children?: Snippet } = $props();
  const open = $derived(video.state === 'ready' || video.state === 'no_speech');
</script>

{#snippet inside()}
  <img src="/api/videos/{video.id}/thumb" alt="" loading="lazy" onerror={(e) => ((e.currentTarget as HTMLElement).style.visibility = 'hidden')} />
  <span class="about">
    <b>{video.file_name}</b>
    <span class="small">{taken(video.taken_at)} <span class="muted">· {clock(video.duration)}{video.state === 'working' ? ' · transcribing now' : ''}</span></span>
    {#if video.error}<span class={['small', video.state === 'failed' ? 'err' : 'muted']}>{video.error}</span>{/if}
  </span>
{/snippet}

<div class="item">
  {#if open}
    <a class="video" href="/v/{video.id}">{@render inside()}</a>
  {:else}
    <div class="video">{@render inside()}</div>
  {/if}
  {@render children?.()}
</div>

<style>
  .item + :global(.item) { border-top: 1px solid var(--border); }
  .video { display: flex; gap: .8rem; align-items: center; padding: .6rem 0; color: inherit; text-decoration: none; }
  img { width: 72px; height: 54px; object-fit: cover; border-radius: 8px; background: var(--panel); flex: none; }
  .about { display: flex; flex-direction: column; min-width: 0; gap: .1rem; }
  b { font-weight: 500; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
</style>
