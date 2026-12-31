import { api, type Status } from './api';

export const app = $state<{ status: Status | null; toast: string }>({ status: null, toast: '' });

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
