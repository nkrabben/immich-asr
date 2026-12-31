// Thin fetch wrapper. Errors carry the server's `detail` message.

export class ApiError extends Error {
  constructor(public status: number, message: string) {
    super(message);
  }
}

async function req<T>(method: string, path: string, body?: unknown, keepalive = false): Promise<T> {
  let r: Response;
  try {
    r = await fetch(path, {
      method,
      keepalive,
      headers: body === undefined ? {} : { 'content-type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body)
    });
  } catch {
    throw new ApiError(0, "Can't reach the server");
  }
  const data = await r.json().catch(() => null);
  if (!r.ok) {
    // Not for the login form itself: a wrong password isn't a lost session.
    if (r.status === 401 && path !== '/api/login' && path !== '/api/setup') window.dispatchEvent(new CustomEvent('asr:unauthorized'));
    throw new ApiError(r.status, typeof data?.detail === 'string' ? data.detail : `HTTP ${r.status}`);
  }
  return data as T;
}

export const api = {
  get: <T>(p: string) => req<T>('GET', p),
  post: <T>(p: string, b: unknown = {}) => req<T>('POST', p, b),
  put: <T>(p: string, b: unknown, keepalive = false) => req<T>('PUT', p, b, keepalive),
  del: <T>(p: string) => req<T>('DELETE', p)
};

// ---- types (mirror src/immich_asr/web.py) -------------------------------------

export type Review = 'unreviewed' | 'in_progress' | 'done';
export type TagMode = 'off' | 'dry_run' | 'on';
export interface Summary {
  id: string; file_name: string; taken_at: string; duration: number; error: string | null; review: Review;
  state: 'waiting' | 'working' | 'ready' | 'no_speech' | 'failed'; removed: boolean;
}
export interface Cue { start: number; end: number; text: string; words: [number, number, number][]; speaker?: string }
export interface Video extends Summary {
  version: number; cues: Cue[]; corrected: boolean; immich_url: string;
  voices: 'waiting' | 'working' | 'done' | 'failed'; voices_error: string | null;
}
export interface Status {
  counts: Record<string, number>; working: string | null; finding_voices: string | null; voices_left: number; loading: boolean; seconds_left: number | null;
  last_scan: string | null; next_scan: string; tag_mode: TagMode; problems: string[];
}

export function clock(seconds: number): string {
  const s = Math.floor(seconds);
  return `${Math.floor(s / 60)}:${String(s % 60).padStart(2, '0')}`;
}

/** With decimals: 0:05.32 */
export function precise(seconds: number, digits = 2): string {
  const units = Math.round(seconds * 10 ** digits);
  const perMinute = 60 * 10 ** digits;
  return `${Math.floor(units / perMinute)}:${((units % perMinute) / 10 ** digits).toFixed(digits).padStart(digits + 3, '0')}`;
}

/** Immich's local time carries a "Z" it doesn't mean, so read it as UTC to show it unshifted. */
function local(iso: string, format: Intl.DateTimeFormatOptions): string {
  const d = new Date(iso);
  return isNaN(+d) ? '' : d.toLocaleString(undefined, { timeZone: 'UTC', ...format });
}
export const taken = (iso: string) => local(iso, { dateStyle: 'medium', timeStyle: 'short' });
export const month = (iso: string) => local(iso, { month: 'long', year: 'numeric' });
