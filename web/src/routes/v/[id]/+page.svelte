<script lang="ts">
  import { page } from '$app/state';
  import Editor from '$lib/Editor.svelte';
</script>

<!-- A fresh editor for each video, so nothing carries over from the last one. -->
{#key page.params.id}
  <Editor id={page.params.id!} startAt={Number(page.url.searchParams.get('t')) || null} />
{/key}
