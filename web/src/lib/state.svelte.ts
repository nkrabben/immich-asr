import { api, type Status, type Summary } from './api';

export const app = $state<{ status: Status | null; toast: string; oldestFirst: boolean; listUrl: string }>({
  status: null,
  toast: '',
  oldestFirst: localStorage.getItem('order') === 'oldest',
  listUrl: '/' // where "back" from a video goes
});

export function setOrder(oldestFirst: boolean) {
  app.oldestFirst = oldestFirst;
  localStorage.setItem('order', oldestFirst ? 'oldest' : 'newest');
}

/** The list as it was left, to come back to the same place in it. */
export const lastList = { key: '', videos: [] as Summary[], more: false, scroll: 0 };

export async function refresh() {
  try {
    app.status = await api.get<Status>('/api/status');
  } catch {
    // The next poll tries again; a lost login is handled by the layout.
  }
}

let timer: ReturnType<typeof setTimeout>;
export function toast(text: string) {
  app.toast = text;
  clearTimeout(timer);
  timer = setTimeout(() => (app.toast = ''), 4000);
}
