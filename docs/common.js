// Общее для доски и карточки. Данные берутся только из ./data.json (см. CONTRACT.md).
export async function loadData() {
  const res = await fetch(`./data.json?t=${Date.now()}`, {cache: 'no-store'});
  if (!res.ok) throw new Error(`data.json: HTTP ${res.status}`);
  const data = await res.json();
  if (data.schema_version !== 1) throw new Error(`data.json: неизвестная версия схемы ${data.schema_version}`);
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

const LINES = {'audi-q3-2021-2024': 'Audi Q3', 'audi-q5-2021-2024': 'Audi Q5', 'vw-tiguan-2022-2024': 'VW Tiguan'};
export const lineName = (l) => LINES[l] || l;

export const STATE = {upcoming: 'Предстоят торги', live: 'Идут торги', pending_result: 'Торги прошли, ждём результата', not_sold: 'Не продан', sold: 'Продан', disappeared: 'Исчез из выдачи', counteroffer: 'Встречное предложение', refused: 'Отказ продавца', won: 'Выигран'};
export const DECISION = {new: 'Не принято', watching: 'В наблюдении', bidding: 'Участвуем в торгах', rejected: 'Отклонён'};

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
export const trimName = (car, full) => (full ? car.trim_display : car.trim) === undefined ? '' : String(full ? car.trim_display : car.trim).replace(/^unknown\b/, 'комплектация неизвестна');
export const range = (o, k) => !o ? '—' : o[k + '_display'] != null ? o[k + '_display'].toFixed(1) : o[k + '_min'] != null ? `${o[k + '_min']}–${o[k + '_max']}` : '—';
export const lotHref = (id) => `lot.html?id=${encodeURIComponent(id)}`;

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
