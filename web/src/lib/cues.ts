// Pure edits on transcript lines. Each returns a new list and leaves the old one alone, so undo is
// just keeping the old list.
import type { Cue } from './api';

const tokens = (text: string) => text.split(/\s+/).filter(Boolean);
const round = (n: number) => Math.round(n * 100) / 100;

/** Word timings survive an edit if the word count does. A word you changed is no longer unsure. */
export function setText(cues: Cue[], i: number, text: string): Cue[] {
  const before = tokens(cues[i].text);
  const after = tokens(text);
  if (!after.length) return remove(cues, i);
  const aligned = cues[i].words.length === after.length && before.length === after.length;
  const words = aligned
    ? cues[i].words.map((w, n): Cue['words'][0] => (before[n] === after[n] ? w : [w[0], w[1], 1]))
    : [];
  return cues.with(i, { ...cues[i], text: after.join(' '), words });
}

export const remove = (cues: Cue[], i: number): Cue[] => cues.toSpliced(i, 1);

/** Split at a character position, using word timings if there are any, else by length. */
export function split(cues: Cue[], i: number, at: number): Cue[] {
  const cue = cues[i];
  const left = tokens(cue.text.slice(0, at));
  const right = tokens(cue.text.slice(at));
  if (!left.length || !right.length) return cues;
  const n = left.length;
  // A split inside a word makes one more word than there are timings.
  const timed = cue.words.length === n + right.length;
  const middle = round(cue.start + ((cue.end - cue.start) * left.join(' ').length) / cue.text.length);
  return cues.toSpliced(
    i, 1,
    { start: cue.start, end: timed ? cue.words[n - 1][1] : middle, text: left.join(' '), words: timed ? cue.words.slice(0, n) : [] },
    { start: timed ? cue.words[n][0] : middle, end: cue.end, text: right.join(' '), words: timed ? cue.words.slice(n) : [] }
  );
}

export function mergeNext(cues: Cue[], i: number): Cue[] {
  const [a, b] = [cues[i], cues[i + 1]];
  if (!b) return cues;
  const words = a.words.length && b.words.length ? [...a.words, ...b.words] : [];
  return cues.toSpliced(i, 2, { start: a.start, end: Math.max(a.end, b.end), text: `${a.text} ${b.text}`, words });
}

/** An empty line at a time, kept in order. Returns the list and where it went. */
export function insertAt(cues: Cue[], time: number): [Cue[], number] {
  const start = round(time);
  let i = cues.findIndex((c) => c.start > start);
  if (i < 0) i = cues.length;
  const next = cues[i]?.start ?? Infinity;
  return [cues.toSpliced(i, 0, { start, end: round(Math.min(start + 2, Math.max(next, start + 0.5))), text: '', words: [] }), i];
}

/** The line being spoken: the last one that has started. */
export function current(cues: Cue[], time: number): number {
  let lo = 0;
  let hi = cues.length;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (cues[mid].start <= time + 0.05) lo = mid + 1;
    else hi = mid;
  }
  return lo - 1;
}
