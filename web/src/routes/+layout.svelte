<script lang="ts">
  import '../app.css';
  import { onMount } from 'svelte';
  import { page } from '$app/state';
  import { api } from '$lib/api';
  import { app, refresh } from '$lib/state.svelte';

  let { children } = $props();
  let session = $state<{ mode: string; authenticated: boolean } | null>(null);
  let password = $state('');
  let code = $state('');
  let error = $state('');

  const setup = $derived(session?.mode === 'unconfigured');
  const nav = [['/', 'Transcripts'], ['/search', 'Search'], ['/settings', 'Settings']];
  const editing = $derived(page.url.pathname.startsWith('/v/'));

  async function load() {
    try {
      session = await api.get('/api/session');
      error = '';
    } catch (e: any) {
      error = e.message;
    }
    if (session?.authenticated) refresh();
  }

  async function enter(e: Event) {
    e.preventDefault();
    try {
      await api.post(setup ? '/api/setup' : '/api/login', setup ? { code, password } : { password });
      password = code = '';
      await load();
    } catch (e: any) {
      error = e.message;
    }
  }

  onMount(() => {
    load();
    window.addEventListener('asr:unauthorized', load);
    const t = setInterval(() => session?.authenticated && !document.hidden && refresh(), 10000);
    return () => {
      window.removeEventListener('asr:unauthorized', load);
      clearInterval(t);
    };
  });
</script>

{#if !session}
  <p class="center muted">{error || 'Loading…'}</p>
{:else if !session.authenticated}
  <form class="center card stack" onsubmit={enter}>
    <h1>{setup ? 'Choose a password' : 'Transcripts'}</h1>
    {#if setup}
      <p class="muted">The setup code is in the log:<br /><code>docker compose logs | grep "setup code"</code></p>
      <input aria-label="Setup code" placeholder="Setup code" bind:value={code} autocomplete="off" autocapitalize="none" />
    {/if}
    <input type="password" aria-label="Password" placeholder={setup ? 'New password (8 or more characters)' : 'Password'}
      bind:value={password} minlength={setup ? 8 : undefined} autocomplete={setup ? 'new-password' : 'current-password'} />
    <button class="primary" disabled={!password || (setup && !code)}>{setup ? 'Set password' : 'Log in'}</button>
    {#if error}<p class="err">{error}</p>{/if}
  </form>
{:else}
  {#if !editing}
    <nav>
      {#each nav as [href, label]}
        <a {href} aria-current={page.url.pathname === href ? 'page' : undefined}>{label}</a>
      {/each}
    </nav>
  {/if}
  <main class={{ editing }}>
    {#if !editing}
      {#each app.status?.problems ?? [] as p}<div class="banner" role="alert">{p}</div>{/each}
    {/if}
    {@render children()}
  </main>
{/if}
<div class={["toast", { shown: app.toast, raised: editing }]} role="status">{app.toast}</div>

<style>
  .center { max-width: 400px; margin: 12vh auto 0; text-align: center; padding: 1.5rem; }
  nav { display: flex; justify-content: center; gap: .25rem; border-bottom: 1px solid var(--border); position: sticky; top: 0; background: var(--bg); z-index: 5; }
  nav a { padding: .9rem 1rem; text-decoration: none; color: var(--muted); border-bottom: 2px solid transparent; }
  nav a[aria-current] { color: var(--primary); border-color: var(--primary); font-weight: 600; }
  main { max-width: 760px; margin: 0 auto; padding: 1rem 1rem 4rem; }
  main.editing { max-width: 1100px; padding: 0; }
  .toast { position: fixed; bottom: calc(1rem + env(safe-area-inset-bottom)); left: 50%; transform: translateX(-50%); background: var(--text); color: var(--bg); padding: .7rem 1.1rem; border-radius: 10px; visibility: hidden; z-index: 20; max-width: 90vw; }
  .toast.raised { bottom: calc(5rem + env(safe-area-inset-bottom)); } /* keep the editor's Undo reachable */
  .toast.shown { visibility: visible; }
</style>
