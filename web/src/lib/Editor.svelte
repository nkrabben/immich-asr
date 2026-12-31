<script lang="ts">
  import { onMount, tick, untrack } from 'svelte';
  import { beforeNavigate, goto } from '$app/navigation';
  import { api, clock, precise, type ApiError, type Cue, type Video } from './api';
  import { current, insertAt, mergeNext, remove, setSpeaker, setText, setTime, split, type Scope } from './cues';
  import { app, refresh, toast } from './state.svelte';
  import SpeakerBox from './SpeakerBox.svelte';
  import TagBox from './TagBox.svelte';

  let { id, startAt }: { id: string; startAt: number | null } = $props();

  const UNSURE = 0.5;
  const NUDGE = 0.1;
  const SPEEDS = [1, 1.25, 1.5, 0.75];

  let video = $state<Video | null>(null);
  let cues = $state.raw<Cue[]>([]);
  let history = $state.raw<Cue[][]>([]);
  let loadError = $state('');
  let playError = $state(false);

  // ---- saving: every change is sent on its own shortly after -------------------

  let version = 0;
  let saving = $state<'saved' | 'waiting' | 'sending' | 'offline' | 'conflict'>('saved');
  let timer: ReturnType<typeof setTimeout>;
  let sending: Promise<void> | null = null;

  function change(next: Cue[], undoable = true) {
    if (next === cues) return;
    naming = -1; // its line may have moved
    if (undoable) history = [...history.slice(-99), cues];
    cues = next;
    if (saving === 'conflict') return;
    saving = 'waiting';
    clearTimeout(timer);
    timer = setTimeout(save, 800);
  }

  async function save(leaving = false): Promise<void> {
    clearTimeout(timer);
    if (sending) await sending;
    if (saving !== 'waiting' && saving !== 'offline') return;
    saving = 'sending';
    sending = (async () => {
      try {
        const body = { version, cues: cues.filter((c) => c.text) };
        version = (await api.put<{ version: number }>(`/api/videos/${id}/transcript`, body, leaving)).version;
        if (saving === 'sending') saving = 'saved'; // else it changed meanwhile, and a save is due
      } catch (e) {
        const { status, message } = e as ApiError;
        if (status === 409) saving = 'conflict';
        else {
          saving = 'offline';
          if (status) toast(message);
          timer = setTimeout(save, 5000);
        }
      }
    })();
    await sending;
    sending = null;
  }

  function leave() {
    applyDraft();
    if (saving === 'waiting' || saving === 'offline') save(true);
  }
  beforeNavigate(leave);

  function undo() {
    if (!history.length) return;
    editing = -1;
    const before = history[history.length - 1];
    history = history.slice(0, -1);
    change(before, false);
  }

  // ---- playing -------------------------------------------------------------------

  let player = $state<HTMLVideoElement>();
  let list = $state<HTMLElement>();
  let paused = $state(true);
  let speed = $state(1);
  let time = $state(0);
  let length = $state(0);
  let active = $state(-1);
  let stopAt = Infinity;
  let handsOff = 0; // don't scroll by ourselves until then: they're scrolling

  function watch() {
    if (!player) return;
    time = player.currentTime;
    const at = current(cues, player.currentTime);
    if (at !== active) {
      active = at;
      if (!player.paused && editing < 0 && Date.now() > handsOff) showLine(at);
    }
    if (player.currentTime >= stopAt) {
      stopAt = Infinity;
      player.pause();
    }
    if (!player.paused) requestAnimationFrame(watch);
  }

  function showLine(i: number) {
    list?.querySelector(`[data-line="${i}"]`)?.scrollIntoView({ block: 'center', behavior: 'smooth' });
  }

  function play(from: number, until = Infinity) {
    if (!player) return;
    stopAt = until;
    player.currentTime = from;
    player.play().catch(() => {}); // refused or interrupted: the controls still show the state
  }

  function toggle() {
    if (!player) return;
    stopAt = Infinity;
    if (player.paused) player.play().catch(() => {});
    else player.pause();
  }

  function seek(to: number) {
    if (!player) return;
    stopAt = Infinity;
    time = Math.min(Math.max(to, 0), length || to);
    player.currentTime = time;
  }

  function nextSpeed() {
    speed = SPEEDS[(SPEEDS.indexOf(speed) + 1) % SPEEDS.length];
  }

  // ---- which sound to hear ----------------------------------------------------------

  type Sound = '' | 'level' | 'denoise';
  const SOUNDS: [Sound, string][] = [['', 'Original'], ['level', 'Even volume'], ['denoise', 'Less noise']];
  let sound = $state<Sound>('');
  let making = $state<Sound>(''); // being prepared; the current sound plays on meanwhile
  let goTo = untrack(() => startAt); // where to be once the video has loaded
  let playOn = false;
  let gone = false;

  async function listen(to: Sound) {
    making = to;
    try {
      while (to) {
        const r = await api.post<{ state: string; error?: string }>(`/api/videos/${id}/sound/${to}`);
        if (gone || making !== to) return; // they picked another meanwhile
        if (r.state === 'failed') throw new Error(r.error);
        if (r.state === 'ready') break;
        await new Promise((go) => setTimeout(go, 1000));
        if (gone || making !== to) return;
      }
      making = '';
      if (to === sound || !player) return;
      if (player.readyState) {
        goTo = player.currentTime;
        playOn = !player.paused;
      }
      player.defaultPlaybackRate = speed; // what a new source starts at
      sound = to;
      playError = false;
    } catch (e: any) {
      if (gone || making !== to) return;
      making = '';
      toast(`Couldn't change the sound: ${e.message}`);
    }
  }

  function loaded() {
    if (!player) return;
    if (goTo !== null) player.currentTime = time = goTo;
    goTo = null;
    if (playOn) player.play().catch(() => {});
    playOn = false;
  }

  // ---- editing one line --------------------------------------------------------------

  let editing = $state(-1);
  let draft = $state('');
  let base: Cue | null = null; // the line as it was, to keep its word timings while typing
  let recorded = false; // one undo step for a whole edit, not one per pause in typing
  let resume = false;
  let field = $state<HTMLTextAreaElement>();
  let draftTimer: ReturnType<typeof setTimeout>;

  async function edit(i: number) {
    i = settle(i);
    resume = !!player && !player.paused;
    player?.pause();
    base = cues[i];
    draft = base.text;
    recorded = false;
    editing = i;
    await tick();
    field?.focus();
    field?.scrollIntoView({ block: 'center' });
  }

  function typed() {
    clearTimeout(draftTimer);
    draftTimer = setTimeout(applyDraft, 800);
  }

  function applyDraft() {
    clearTimeout(draftTimer);
    if (editing < 0 || !base || !draft.trim() || draft.trim() === cues[editing].text) return;
    change(setText(cues.with(editing, base), editing, draft), !recorded);
    recorded = true;
  }

  /** Close the line. True if it was empty and so is gone. */
  function finish(): boolean {
    applyDraft();
    const emptied = !draft.trim();
    // An added line left empty was never there; an old one that was emptied is deleted.
    if (emptied) base?.text ? change(remove(cues, editing), !recorded) : undo();
    editing = -1;
    return emptied;
  }

  /** Close any open line first. If it was empty it goes away, and line i may move up. */
  function settle(i: number): number {
    const open = editing;
    return open >= 0 && finish() && i > open ? i - 1 : i;
  }

  function done() {
    const from = base?.start ?? 0;
    finish();
    if (resume) play(from);
  }

  function cancel() {
    clearTimeout(draftTimer);
    editing = -1;
    if (recorded) undo();
  }

  /** The bin next to the pencil. No question asked: Undo is right there. */
  function removeLine(i: number) {
    i = settle(i);
    change(remove(cues, i));
    toast('Line deleted. Undo brings it back.');
  }

  function structural(work: (i: number) => Cue[]) {
    applyDraft();
    const i = editing;
    editing = -1;
    change(work(i));
  }

  function moveEdge(edge: 'start' | 'end', to: number) {
    applyDraft();
    const next = setTime(cues, editing, edge, to, length);
    if (next === cues) return;
    change(next, !recorded);
    recorded = true;
    base = { ...base!, start: next[editing].start, end: next[editing].end };
  }

  const nudge = (edge: 'start' | 'end', by: number) => editing >= 0 && moveEdge(edge, cues[editing][edge] + by);

  /** One step per tap, and more while held down. */
  const holdable = (step: () => void) => (button: HTMLButtonElement) => {
    let wait: ReturnType<typeof setTimeout>;
    let held = false;
    const again = () => {
      held = true;
      step();
      wait = setTimeout(again, 100);
    };
    const release = () => clearTimeout(wait);
    button.onpointerdown = () => {
      held = false;
      wait = setTimeout(again, 400);
    };
    button.onpointerup = button.onpointerleave = button.onpointercancel = release;
    button.oncontextmenu = (e) => e.preventDefault(); // a long press on a phone
    button.onclick = () => {
      if (!held) step(); // letting go after a hold is a click too
      held = false;
    };
    return release;
  };

  function splitHere() {
    const at = field?.selectionStart ?? 0;
    // Positions are in the draft; the saved text has single spaces.
    const before = draft.slice(0, at).trimStart().replace(/\s+/g, ' ').length;
    if (!draft.slice(0, at).trim() || !draft.slice(at).trim()) return toast('Put the cursor where the line should split');
    structural((i) => split(cues, i, before));
  }

  function addLine() {
    if (editing >= 0) finish();
    const [next, i] = insertAt(cues, player?.currentTime ?? 0);
    const before = cues;
    cues = next; // not saved until something is typed
    edit(i);
    history = [...history.slice(-99), before];
    recorded = true;
  }

  function editKey(e: KeyboardEvent) {
    if (e.isComposing) return;
    if (e.key === 'Enter') {
      e.preventDefault();
      done();
    } else if (e.key === 'Escape') cancel();
  }

  function pageKey(e: KeyboardEvent) {
    const on = e.target as HTMLElement;
    if (on.closest('input, textarea, button, a, video, summary') && !on.matches('.words')) return;
    if (e.ctrlKey || e.metaKey) {
      if (e.key === 'z') { e.preventDefault(); undo(); }
    } else if (e.key === ' ') { e.preventDefault(); toggle(); }
    else if (e.key === 'e' && active >= 0) { e.preventDefault(); edit(active); }
  }

  // ---- the whole video ------------------------------------------------------------------

  let showTags = $state(false);

  // ---- speakers --------------------------------------------------------------------------

  let naming = $state(-1); // the line whose speaker is being picked
  const speakerOf = (c: Cue) => c.speaker ?? '';
  const inUse = $derived([...new Set(cues.map(speakerOf))].filter(Boolean));
  const finding = $derived(video?.voices === 'waiting' || video?.voices === 'working');

  function pickFor(i: number) {
    showTags = false;
    naming = naming === i ? -1 : i;
  }

  function pick(name: string, scope: Scope) {
    const i = naming; // saving the draft closes the picker
    applyDraft();
    const next = setSpeaker(cues, i, name, scope);
    change(next, !(editing >= 0 && recorded));
    if (editing >= 0 && base) {
      recorded = true;
      base = { ...base, speaker: next[editing].speaker };
    }
  }

  async function findAgain() {
    const answer = prompt('How many people speak in this video? Leave empty to let the app work it out.\n\nThis replaces the names on all lines.', '');
    if (answer === null) return;
    const count = answer.trim() ? Number(answer) : null;
    if (count !== null && !(Number.isInteger(count) && count >= 1 && count <= 20)) return toast('Type a number from 1 to 20');
    if (editing >= 0) finish();
    await save();
    if (saving !== 'saved') return toast('Not saved yet. Try again in a moment.');
    try {
      await api.post(`/api/videos/${id}/voices`, { version, count });
      await load();
    } catch (e: any) {
      toast(e.message);
    }
  }

  // Show the speakers when they're ready, but never while something here is unsaved or being edited.
  $effect(() => {
    if (!finding) return;
    const t = setInterval(async () => {
      if (document.hidden || saving !== 'saved' || editing >= 0 || naming >= 0) return;
      const v = await api.get<Video>(`/api/videos/${id}`).catch(() => null);
      if (!v || v.voices === 'waiting' || v.voices === 'working') return;
      if (saving !== 'saved' || editing >= 0 || naming >= 0 || v.version !== version) return;
      cues = v.cues;
      video = v;
    }, 3000);
    return () => clearInterval(t);
  });

  async function load() {
    try {
      const v = await api.get<Video>(`/api/videos/${id}`);
      cues = v.cues;
      version = v.version;
      history = [];
      saving = 'saved';
      video = v;
      if (startAt !== null) {
        active = current(cues, startAt);
        await tick();
        showLine(active);
      }
    } catch (e: any) {
      loadError = e.message;
    }
  }

  async function setDone(isDone: boolean) {
    if (editing >= 0) finish();
    await save();
    if (saving !== 'saved') return toast("Not saved yet, so it can't be marked done");
    try {
      const r = await api.put<{ next: string | null }>(`/api/videos/${id}/review`, {
        review: isDone ? 'done' : 'in_progress', oldest_first: app.oldestFirst
      });
      refresh();
      if (!isDone) {
        video!.review = 'in_progress';
        return;
      }
      toast(r.next ? 'Done. Here is the next one.' : 'Done. That was the last one!');
      goto(r.next ? `/v/${r.next}` : app.listUrl);
    } catch (e: any) {
      toast(e.message);
    }
  }

  async function revert() {
    if (!confirm("Go back to the model's text? Your corrections stay in the history, but not on this page.")) return;
    editing = -1;
    await save();
    try {
      await api.post(`/api/videos/${id}/revert`, { version });
      await load();
    } catch (e: any) {
      toast(e.message);
    }
  }

  onMount(() => {
    load();
    const hidden = () => document.hidden && leave();
    document.addEventListener('visibilitychange', hidden);
    window.addEventListener('pagehide', leave);
    return () => {
      gone = true;
      document.removeEventListener('visibilitychange', hidden);
      window.removeEventListener('pagehide', leave);
      clearTimeout(draftTimer);
    };
  });

  const saveText = { saved: 'Saved', waiting: 'Saving…', sending: 'Saving…', offline: 'Not saved, trying again', conflict: '' };
  const words = (c: Cue) => c.text.split(' ').map((text, i) => ({ text, unsure: (c.words[i]?.[2] ?? 1) < UNSURE }));
</script>

<svelte:window onkeydown={pageKey} />

{#if loadError}
  <p class="pad"><span class="err">{loadError}</span> <a href="/">Back</a></p>
{:else if !video}
  <p class="pad muted">Loading…</p>
{:else}
  <div class="editor">
    <header>
      <a class="back" href={app.listUrl} aria-label="Back to the list">‹</a>
      <h1>{video.file_name}</h1>
      <span class={['small', saving === 'offline' ? 'err' : 'muted']} role="status">{saveText[saving]}</span>
      <details class="menu">
        <summary aria-label="More">⋯</summary>
        <div class="card">
          {#if !video.removed}<a href={video.immich_url} target="_blank" rel="noreferrer">Open in Immich</a>{/if}
          <a href="/api/videos/{id}/export.vtt" download>Download captions (.vtt)</a>
          <a href="/api/videos/{id}/export.txt" download>Download text (.txt)</a>
          <a href="/api/videos/{id}/export.json" download>Download full record (.json)</a>
          {#if !video.removed && cues.length}<button class="plain" onclick={findAgain}>Find speakers again</button>{/if}
          <button class="plain" onclick={revert}>Go back to the original text</button>
        </div>
      </details>
    </header>

    <div class="player">
      {#if video.removed}
        <p class="pad muted">This video is no longer in Immich. Its transcript is kept here.</p>
      {:else}
        <!-- svelte-ignore a11y_media_has_caption -->
        <video bind:this={player} bind:paused bind:playbackRate={speed} src="/api/videos/{id}/stream{sound && `?sound=${sound}`}" bind:duration={length} playsinline preload="metadata"
          onclick={toggle} onloadedmetadata={loaded}
          onplay={() => requestAnimationFrame(watch)} onseeked={watch} onerror={() => (playError = true)}></video>
        {#if playError}<p class="pad err small">This video can't be played. Immich may be down, or your browser may not support its format.</p>{/if}
        <div class="scrub">
          <input type="range" min="0" max={length || video.duration} step="0.01" value={time} aria-label="Position"
            aria-valuetext={clock(time)} oninput={(e) => seek(e.currentTarget.valueAsNumber)} />
          <span class="small">{precise(time, 1)} / {clock(length || video.duration)}</span>
        </div>
        <div class="controls">
          <button onclick={() => seek(time - 5)}>−5 s</button>
          <button onclick={() => seek(time - 2)}>−2 s</button>
          <button onclick={toggle}>{paused ? 'Play' : 'Pause'}</button>
          <button onclick={nextSpeed} aria-label="Speed {speed}">{speed}×</button>
        </div>
        <div class="sounds" role="radiogroup" aria-label="Sound">
          {#each SOUNDS as [value, label]}
            <button role="radio" aria-checked={sound === value} aria-busy={!!value && making === value} onclick={() => listen(value)}>
              {value && making === value ? 'Preparing…' : label}</button>
          {/each}
        </div>
      {/if}
    </div>

    <!-- svelte-ignore a11y_no_static_element_interactions -->
    <div class="lines" bind:this={list} onwheel={() => (handsOff = Date.now() + 4000)} ontouchmove={() => (handsOff = Date.now() + 4000)}>
      {#if saving === 'conflict'}
        <div class="banner" role="alert">This transcript was changed somewhere else, so changes here can't be saved.
          <button onclick={load}>Load the latest</button></div>
      {/if}
      {#if finding && cues.length && !video.removed}<p class="muted small note">Finding speakers. They'll appear here by themselves.</p>
      {:else if video.voices === 'failed'}<p class="muted small note">Couldn't find speakers: {video.voices_error}</p>{/if}
      {#each cues as cue, i}
        {#if i === 0 || speakerOf(cue) !== speakerOf(cues[i - 1])}
          <button class={['plain', 'who', { on: naming === i, none: !cue.speaker }]} aria-label="Speaker: {cue.speaker || 'none'}, from {clock(cue.start)}"
            onclick={() => pickFor(i)}>{cue.speaker || (inUse.length ? 'No name' : 'Who is speaking?')}</button>
        {/if}
        {#if i === editing}
          <div class="edit card" data-line={i}>
            <textarea bind:this={field} bind:value={draft} oninput={typed} onkeydown={editKey} rows="3" aria-label="Text at {clock(cue.start)}" enterkeyhint="done"></textarea>
            <div class="time-row"><span>Who</span><button onclick={() => pickFor(i)}>{cue.speaker || 'Choose'}</button></div>
            {#each [['start', 'Start'], ['end', 'End']] as const as [edge, label]}
              <div class="time-row" role="group" aria-label={label}>
                <span>{label}</span>
                <button aria-label="{label} a tenth earlier" {@attach holdable(() => nudge(edge, -NUDGE))}>−0.1</button>
                <output>{precise(cue[edge])}</output>
                <button aria-label="{label} a tenth later" {@attach holdable(() => nudge(edge, NUDGE))}>+0.1</button>
                {#if !video.removed}<button aria-label="{label} where the video is now" onclick={() => moveEdge(edge, time)}>Now</button>{/if}
              </div>
            {/each}
            <div class="row">
              <button class="primary" onclick={done}>OK</button>
              {#if !video.removed}<button onclick={() => play(cue.start, Math.max(cue.end, cue.start + 0.5))}>Play line</button>{/if}
              <button onclick={splitHere}>Split</button>
              {#if i < cues.length - 1}<button onclick={() => structural((n) => mergeNext(cues, n))}>Join next</button>{/if}
              <button class="danger" onclick={() => { structural((n) => remove(cues, n)); toast('Line deleted. Undo brings it back.'); }}>Delete</button>
            </div>
          </div>
        {:else}
          <div class={['line', { active: i === active }]} data-line={i}>
            <button class="plain words" onclick={() => { if (editing >= 0) finish(); play(cue.start); }} ondblclick={() => edit(i)}>
              <span class="time">{clock(cue.start)}</span>
              <span>{#each words(cue) as w, n}{n ? ' ' : ''}{#if w.unsure}<span class="unsure">{w.text}</span>{:else}{w.text}{/if}{/each}</span>
            </button>
            <button class="plain pen" aria-label="Edit line at {clock(cue.start)}" onclick={() => edit(i)}>
              <svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M3 17.2V21h3.8L17.8 10 14 6.2 3 17.2zM20.7 7a1 1 0 000-1.4l-2.3-2.3a1 1 0 00-1.4 0L15.1 5.1l3.8 3.8z" /></svg>
            </button>
            <button class="plain pen" aria-label="Delete line at {clock(cue.start)}" onclick={() => removeLine(i)}>
              <svg viewBox="0 0 24 24" width="20" height="20"><path fill="currentColor" d="M6 19a2 2 0 002 2h8a2 2 0 002-2V7H6zM19 4h-3.5l-1-1h-5l-1 1H5v2h14z" /></svg>
            </button>
          </div>
        {/if}
      {:else}
        <p class="muted pad">No speech was found. If you hear some, pause there and use Add line.</p>
      {/each}
    </div>

    <footer>
      {#if naming >= 0 && cues[naming]}
        {#key naming}<SpeakerBox {id} speaker={cues[naming].speaker ?? ''} {inUse} onpick={pick} />{/key}
      {:else if showTags}<TagBox {id} />{/if}
      <div class="bar">
        <button onclick={undo} disabled={!history.length}>Undo</button>
        <button onclick={addLine}>Add line</button>
        {#if !video.removed}<button aria-expanded={showTags} onclick={() => { naming = -1; showTags = !showTags; }}>Tags</button>{/if}
        <span class="spacer"></span>
        {#if video.review === 'done'}
          <button onclick={() => setDone(false)}>Reopen</button>
        {:else}
          <button class="primary" onclick={() => setDone(true)}>Done</button>
        {/if}
      </div>
    </footer>
  </div>
{/if}

<style>
  .pad { padding: 1rem; }
  .editor { height: 100dvh; display: grid; grid-template: auto auto minmax(0, 1fr) auto / minmax(0, 1fr); }
  header { display: flex; align-items: center; gap: .5rem; padding: 0 .5rem; min-height: 48px; }
  h1 { flex: 1; margin: 0; font-size: 1rem; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .back { width: 44px; height: 44px; display: grid; place-items: center; font-size: 1.8rem; text-decoration: none; }
  .menu { position: relative; }
  summary { list-style: none; width: 44px; height: 44px; display: grid; place-items: center; font-size: 1.4rem; cursor: pointer; }
  summary::-webkit-details-marker { display: none; }
  .menu .card { position: absolute; right: 0; z-index: 10; width: max-content; padding: .3rem; box-shadow: 0 6px 24px #0003; }
  .menu .card > * { display: flex; align-items: center; justify-content: start; width: 100%; min-height: 44px; padding: 0 .8rem; color: var(--text); text-decoration: none; }
  video { display: block; width: 100%; height: 28dvh; background: #000; object-fit: contain; cursor: pointer; }
  .scrub { display: flex; align-items: center; gap: .7rem; padding: .3rem .9rem 0; }
  .scrub input { flex: 1; min-width: 0; height: 36px; margin: 0; padding: 0; border: none; background: none; accent-color: var(--primary); }
  .scrub span { font-variant-numeric: tabular-nums; white-space: nowrap; }
  .controls { display: flex; justify-content: center; gap: .5rem; padding: .5rem .5rem .3rem; }
  .controls button { min-width: 78px; padding: 0 .8rem; }
  .sounds { display: flex; justify-content: center; gap: .4rem; padding: 0 .5rem .5rem; border-bottom: 1px solid var(--border); }
  .sounds button { min-height: 40px; min-width: 104px; padding: 0 .6rem; font-size: .9rem; }
  .sounds [aria-checked='true'] { background: var(--primary-soft); color: var(--primary); border-color: transparent; font-weight: 600; }
  .lines { overflow-y: auto; padding: .5rem; overscroll-behavior: contain; }
  .note { margin: .3rem .5rem; }
  .who { min-height: 40px; padding: 0 .5rem; margin-top: .3rem; font-weight: 600; color: var(--primary); border-radius: 10px; max-width: 100%; white-space: normal; text-align: left; overflow-wrap: anywhere; }
  .who.none { color: var(--muted); font-weight: 400; }
  .who.on { background: var(--primary-soft); }
  .line { display: flex; border-radius: 10px; }
  .line.active { background: var(--primary-soft); }
  .words { flex: 1; min-width: 0; justify-content: start; align-items: baseline; text-align: left; white-space: normal; gap: .7rem; padding: .6rem .5rem; border-radius: 10px; line-height: 1.45; }
  .time { color: var(--muted); font-size: .85rem; font-variant-numeric: tabular-nums; min-width: 2.4rem; }
  .unsure { text-decoration: underline dotted var(--warn) 2px; text-underline-offset: 4px; }
  .pen { width: 44px; padding: 0; color: var(--muted); }
  .edit { margin: .4rem 0; padding: .6rem; }
  .time-row { display: flex; align-items: center; gap: .4rem; margin-bottom: .5rem; }
  .time-row > span { width: 2.6rem; }
  .time-row button { padding: 0 .8rem; user-select: none; -webkit-user-select: none; touch-action: manipulation; }
  .time-row output { min-width: 4.4rem; text-align: center; font-variant-numeric: tabular-nums; }
  textarea { width: 100%; resize: vertical; margin-bottom: .5rem; line-height: 1.45; }
  footer { border-top: 1px solid var(--border); background: var(--bg); padding-bottom: env(safe-area-inset-bottom); }
  .bar { display: flex; gap: .5rem; padding: .5rem .75rem; }
  .bar button { padding: 0 .9rem; }
  @media (min-width: 900px) {
    .editor { grid-template: auto minmax(0, 1fr) auto / minmax(0, 1fr) minmax(0, 1fr); }
    header, footer { grid-column: 1 / -1; }
    video { height: auto; max-height: 65dvh; }
    .sounds { border: none; }
  }
</style>
