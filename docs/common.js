// Общее для доски и карточки. Данные берутся только из ./data.json (см. CONTRACT.md).
export async function loadData() {
  const res = await fetch(`./data.json?t=${Date.now()}`, {cache: 'no-store'});
  if (!res.ok) throw new Error(`data.json: HTTP ${res.status}`);
  const data = await res.json();
  if (data.schema_version !== 1) throw new Error(`data.json: неизвестная версия схемы ${data.schema_version}`);
  lineNames = nameLines(data.searches);
  return data;
}

export const $ = (id) => document.getElementById(id);

// h('td', {class: 'r'}, 'текст', узел): текст всегда попадает в страницу как текст, не как HTML
export function h(tag, attrs, ...kids) {
  const el = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v == null || v === false) continue;
    if (k.startsWith('on')) el.addEventListener(k.slice(2), v);
    else if (k in el && typeof v === 'boolean') el[k] = v;
    else el.setAttribute(k, v);
  }
  el.append(...kids.flat(Infinity).filter((x) => x != null && x !== false));
  return el;
}

// Название модели берём из данных поиска, чтобы новый поиск не требовал правки сайта.
// Если одну модель ищут несколькими поисками, добавляем годы: VW Tiguan 2021, VW Tiguan 2022–2024
const SHORT = {Volkswagen: 'VW'};
let lineNames = {};
function nameLines(searches) {
  const base = ({site: s}) => `${SHORT[s.make] || s.make} ${s.model}`, years = ({site: {year: [a, b]}}) => a === b ? a : `${a}–${b}`;
  const twin = (s) => searches.some((x) => x.line !== s.line && base(x) === base(s));
  return Object.fromEntries(searches.map((s) => [s.line, twin(s) ? `${base(s)} ${years(s)}` : base(s)]));
}
export const lineName = (l) => lineNames[l] || l;

// Статусы и решения показываем как в данных, только «_» заменяем пробелом
const names = (...keys) => Object.fromEntries(keys.map((k) => [k, k.replaceAll('_', ' ')]));
export const STATE = names('upcoming', 'live', 'pending_result', 'not_sold', 'sold', 'delisted', 'counteroffer', 'refused', 'won');
export const DECISION = names('new', 'watching', 'bidding', 'rejected');

export const num = (v) => v == null ? '—' : Math.round(v).toLocaleString('en-US');
export const usd = (v) => v == null ? '—' : (v < 0 ? '−$' : '$') + num(Math.abs(v));
export const pct = (v) => v == null ? '—' : (v > 0 ? '+' : '') + v + '%';
export const text = (v) => v == null || v === '' ? '—' : String(v).replace(/`/g, '');

const MON = ['янв', 'фев', 'мар', 'апр', 'мая', 'июн', 'июл', 'авг', 'сен', 'окт', 'ноя', 'дек'];
const WD = ['вс', 'пн', 'вт', 'ср', 'чт', 'пт', 'сб'];
// В карточках встречаются «2026-12-29 17:30» и «2026-12-29T17:30:00Z», оба по GMT
export const iso = (v) => v ? String(v).replace(' ', 'T').slice(0, 16) : null;
export function day(v, year) {
  if (!v) return '—';
  const t = new Date(String(v).slice(0, 10) + 'T00:00:00Z');
  return `${t.getUTCDate()} ${MON[t.getUTCMonth()]}${year ? ' ' + t.getUTCFullYear() : ''}, ${WD[t.getUTCDay()]}`;
}
export const when = (v, none = '—') => v ? `${day(v)}${iso(v).length > 10 ? ' ' + iso(v).slice(11) : ''}` : none;

export const auctionAt = (lot) => iso(lot.effective.live_at_gmt || lot.effective.timed_at_gmt || lot.listing.auction_start_gmt);
export const trimName = (car, full) => String((full ? car.trim_display : car.trim) ?? '').replace(/^unknown\b(?: \((.+)\))?/, (_, engine) => engine ? `Unknown ${engine}` : 'Unknown');
export const range = (o, k) => !o ? '—' : o[k + '_display'] != null ? o[k + '_display'].toFixed(1) : o[k + '_min'] != null ? `${o[k + '_min']}–${o[k + '_max']}` : '—';
export const lotHref = (id) => `lot.html?id=${encodeURIComponent(id)}`;

const THUMB_HOSTS = new Set(['vis.iaai.com', 'cs.copart.com', 'vinscan.ge']);
const LOCAL_THUMB = /^thumbs\/[01]-\d+\.webp$/;

function isSafeThumb(u) {
  if (!u || typeof u !== 'string') return false;
  if (LOCAL_THUMB.test(u)) return true;
  try {
    const p = new URL(u);
    return p.protocol === 'https:' && THUMB_HOSTS.has(p.hostname.toLowerCase());
  } catch { return false; }
}

function vinscanWidth(u, w) {
  try {
    const p = new URL(u);
    if (p.hostname.toLowerCase() === 'vinscan.ge' && p.pathname.startsWith('/api/img/')) {
      p.searchParams.set('w', String(w));
      return p.href;
    }
  } catch { /* ignore */ }
  return u;
}

export function thumbCandidates(lot, size = 'sm') {
  const M = lot?.media || lot?.listing || {};
  const out = [];
  const push = (u) => { if (isSafeThumb(u) && !out.includes(u)) out.push(u); };
  const primary = M.thumb_url;
  const fallback = M.thumb_fallback_url;
  if (primary && LOCAL_THUMB.test(primary)) {
    push(primary);
    return out;
  }
  if (primary && size === 'sm') {
    if (/^https:\/\/cs\.copart\.com\/.+_ful\.jpg(\?.*)?$/i.test(primary)) {
      push(primary.replace(/_ful\.jpg(\?.*)?$/i, '_thb.jpg$1'));
    } else if (/^https:\/\/vis\.iaai\.com\/resizer\?/i.test(primary)) {
      try {
        const p = new URL(primary);
        p.searchParams.set('width', '200');
        p.searchParams.set('height', '150');
        push(p.href);
      } catch { /* ignore */ }
    } else {
      push(vinscanWidth(primary, 264));
    }
    push(primary);
  } else if (primary) {
    push(size === 'lg' ? vinscanWidth(primary, 660) : primary);
  }
  if (fallback) push(vinscanWidth(fallback, size === 'sm' ? 264 : 660));
  return out;
}

export function thumbEl(lot, size = 'sm', alt = '') {
  const urls = thumbCandidates(lot, size);
  const wrap = h('span', {class: `thumb-box thumb-${size}`});
  if (!urls.length) { wrap.classList.add('empty'); return wrap; }
  let idx = 0;
  const img = h('img', {
    class: 'thumb-img',
    alt,
    loading: size === 'sm' ? 'lazy' : 'eager',
    decoding: 'async',
    referrerpolicy: 'no-referrer',
    src: urls[0], // последним: иначе часть браузеров начнёт загрузку до loading и referrerpolicy
  });
  img.addEventListener('error', () => {
    idx += 1;
    if (idx < urls.length) img.src = urls[idx];
    else { img.remove(); wrap.classList.add('empty'); }
  });
  wrap.append(img);
  return wrap;
}

// Место прокрутки своё у доски и у каждой карточки, живёт в пределах вкладки
export function keepScroll(name) {
  const key = 'auctioneer_scroll:' + name;
  let saved = 0, ready = false;
  try { saved = +sessionStorage.getItem(key) || 0; } catch { /* хранилище недоступно */ }
  history.scrollRestoration = 'manual';
  const save = () => { if (ready) try { sessionStorage.setItem(key, Math.round(scrollY)); } catch { /* хранилище недоступно */ } };
  addEventListener('pagehide', save);
  addEventListener('visibilitychange', save);
  return () => { if (!ready) { scrollTo(0, saved); ready = true; } };
}
