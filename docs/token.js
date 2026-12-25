// Токен GitHub живёт только в localStorage этого браузера (CONTRACT.md §4). Вводится на settings.html.
const KEY = 'auctioneer_gh_pat';
export const token = {
  get() { try { return localStorage.getItem(KEY) || ''; } catch { return ''; } },
  set(v) { try { localStorage.setItem(KEY, v); return true; } catch { return false; } },
  del() { try { localStorage.removeItem(KEY); } catch { /* нечего удалять */ } }};
