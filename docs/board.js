import {$, h, loadData, lineName, STATE, DECISION, usd, pct, day, when, iso, auctionAt, trimName, range, lotHref, thumbEl, keepScroll} from './common.js';
/* global d3 */

const restoreScroll = keepScroll('board');
const SIGNAL = {no_export: 'экспорт запрещён', check_2020_mfg: 'уточнить год выпуска', no_keys: 'нет ключей', likely_insurance: 'вероятно страховая', relist: 'выставлен повторно', disappeared: 'исчез из выдачи', search_suspended: 'поиск приостановлен', out_of_criteria: 'вне критериев', counteroffer: 'встречное предложение', bidding_refused: 'отказ продавца', bidding_not_sold: 'не продан'};
const UI_KEY = 'auctioneer_board_filters';
const ui = {line: '', state: 'upcoming', sort: 'time', exp: false};
try { Object.assign(ui, JSON.parse(sessionStorage.getItem(UI_KEY) || '{}')); } catch { /* фильтры по умолчанию */ }

let lots = [], cars = {}, lines = [];
const isNew = (l) => l.board_bucket === 'new';
const price = (l) => l.effective.seller_reserve_usd ?? l.effective.buy_now_usd;
const dNum = (l) => !l.desire ? null : l.desire.d_display ?? (l.desire.d_min != null ? (l.desire.d_min + l.desire.d_max) / 2 : null);
const series = (line) => 's' + Math.min(3, Math.max(0, lines.indexOf(line)));
const car = (l) => cars[l.vin] || {};
const signals = (l) => l.signals.map((s) => s === 'srs_check' ? (l.listing.airbags === '---' ? 'подушки: нет данных' : 'проверить подушки') : SIGNAL[s] || s).join('; ') || '—';
const link = (l) => h('a', {href: lotHref(l.lot_id)}, l.lot_id);
const thumbLink = (l, label) => h('a', {class: 'thumb-link', href: lotHref(l.lot_id), 'aria-label': `Открыть лот ${l.lot_id}${label ? `: ${label}` : ''}`}, thumbEl(l, 'sm', label || l.lot_id));
const row = (cells) => h('tr', null, cells.map(([v, c]) => h('td', {class: c}, v)));
const fill = (id, rows, cols, empty) => $(id).replaceChildren(...(rows.length ? rows : [h('tr', null, h('td', {colspan: cols}, empty))]));
const set = (id, v) => { $(id).textContent = v ?? '—'; };

function render(data) {
  ({lots, vehicles: cars} = data);
  lines = [...new Set(data.searches.map((s) => s.line))].sort();
  const s = data.summary, fresh = lots.filter(isNew), up = fresh.filter((l) => l.auction_state === 'upcoming');
  const days = up.map(auctionAt).filter(Boolean).map((x) => x.slice(0, 10)).sort();
  set('next-day', days[0] && day(days[0])); set('next-n', days.filter((x) => x === days[0]).length);
  set('pending', fresh.filter((l) => l.auction_state === 'pending_result').length);
  set('updated', when(data.generated_at));
  set('k-new', s.new_active_count); set('k-watching', s.watching_count); set('k-bidding', s.bidding_count);
  set('k-won', s.won_count); set('k-sold', s.sold_count); set('k-lots', s.lots_count);
  set('no-price', up.filter((l) => price(l) == null).length);
  const withNew = lines.filter((l) => fresh.some((x) => x.line === l));
  if (!withNew.includes(ui.line)) ui.line = '';
  $('f-line').replaceChildren(new Option('Все модели', ''), ...withNew.map((l) => new Option(lineName(l), l)));
  $('f-line').value = ui.line; $('f-state').value = ui.state; $('f-sort').value = ui.sort; $('f-exp').checked = ui.exp;
  fill('focus', lots.filter((l) => ['bidding', 'watching', 'won'].includes(l.board_bucket)).map((l) => {
    const c = car(l), v = l.value, sc = v?.scenarios?.expected, title = `${c.year} ${c.model} ${trimName(c, true)}`;
    return row([[thumbLink(l, title), 'thumb-cell'], [link(l)], [title], [l.board_bucket === 'won' ? STATE.won : l.auction_state === 'upcoming' ? DECISION[l.decision] : `${DECISION[l.decision]}. ${STATE[l.auction_state]}`], [l.listing.mileage_k ?? '—', 'r'], [range(l.desire, 'd'), 'r'], [range(l.repair, 'r'), 'r'], [usd(l.effective.seller_reserve_usd), 'r'], [usd(v?.b_max?.expected?.discount_15pct), 'r'], [usd(sc?.total_cost_at_ref_bid_usd), 'r'], [pct(sc?.discount_pct), 'r'], [when(auctionAt(l), 'не назначены')]]);
  }), 12, 'Сейчас нет лотов в торгах или наблюдении');
  drawCharts(); table();
}

function table() {
  const inf = Infinity, p = (l) => price(l) ?? inf, d = (l) => l.desire?.d_display ?? l.desire?.d_min ?? -1, t = (l) => auctionAt(l) || '9', m = (l) => l.listing.mileage_k ?? inf;
  const by = {time: (a, b) => d3.ascending(t(a), t(b)) || d(b) - d(a), d: (a, b) => d(b) - d(a), price: (a, b) => d3.ascending(p(a), p(b)) || d(b) - d(a), miles: (a, b) => d3.ascending(m(a), m(b))};
  const rows = lots.filter((l) => isNew(l) && (!ui.line || l.line === ui.line) && (!ui.state || l.auction_state === ui.state) && (!ui.exp || !l.signals.includes('no_export'))).sort(by[ui.sort] || by.time);
  set('shown', rows.length);
  fill('new', rows.map((l) => {
    const title = `${car(l).year} ${trimName(car(l), true)}`;
    return row([[thumbLink(l, `${lineName(l.line)} ${title}`), 'thumb-cell'], [when(auctionAt(l), 'не назначены')], [link(l)], [lineName(l.line)], [title], [range(l.desire, 'd'), 'r'], [l.listing.mileage_k ?? '—', 'r'], [usd(l.effective.current_bid_usd), 'r'], [usd(l.effective.seller_reserve_usd), 'r'], [usd(l.effective.buy_now_usd), 'r'], [signals(l), 'wrap muted']]);
  }), 11, 'Под эти фильтры лотов нет');
}

function tooltip(box) {
  const tip = h('div', {class: 'tip', hidden: true}); box.append(tip);
  return {
    show(e, s) {
      tip.textContent = s; tip.hidden = false;
      const b = box.getBoundingClientRect(), x = e.clientX - b.left, y = e.clientY - b.top;
      tip.style.left = Math.max(0, Math.min(x + 12, b.width - tip.offsetWidth)) + 'px';
      tip.style.top = (y - tip.offsetHeight - 10 < 0 ? y + 16 : y - tip.offsetHeight - 10) + 'px';
    },
    hide() { tip.hidden = true; }};
}

function drawCharts() {
  const up = lots.filter((l) => isNew(l) && l.auction_state === 'upcoming');
  // Календарь
  const box = $('days'), dated = up.filter(auctionAt), days = [...new Set(dated.map((l) => auctionAt(l).slice(0, 10)))].sort();
  const count = (q, line) => dated.filter((l) => auctionAt(l).startsWith(q) && (!line || l.line === line)).length;
  box.replaceChildren(h('div', {class: 'legend muted'}, lines.filter((l) => dated.some((x) => x.line === l)).map((l) => h('span', {class: series(l)}, h('i'), lineName(l)))));
  const tip = tooltip(box), L = 78, x = d3.scaleLinear([0, d3.max(days, (q) => count(q)) || 1], [0, Math.max(10, box.clientWidth - L - 30)]);
  const svg = d3.select(box).append('svg').attr('height', days.length * 34).attr('role', 'img').attr('aria-label', 'Лотов по дням: ' + days.map((q) => `${day(q)} ${count(q)}`).join('; '));
  days.forEach((q, i) => {
    const y = i * 34 + 7; let done = 0;
    svg.append('text').attr('y', y + 14).text(day(q));
    for (const l of lines) {
      const n = count(q, l); if (!n) continue;
      svg.append('rect').attr('class', `fill ${series(l)}`).attr('x', L + x(done)).attr('y', y).attr('width', Math.max(1, x(n) - 2)).attr('height', 20).attr('rx', 2)
        .on('pointermove', (e) => tip.show(e, `${day(q)}\n${lineName(l)}: ${n}`)).on('pointerleave', tip.hide);
      done += n;
    }
    svg.append('text').attr('class', 'strong').attr('x', L + x(done) + 6).attr('y', y + 14).text(done);
  });
  // D и цена
  const pts = up.filter((l) => price(l) != null && dNum(l) != null), top = d3.max(pts, price) || 1, lo = Math.floor((d3.min(pts, (l) => l.desire.d_display ?? l.desire.d_min) || 0) / 10) * 10;
  const shown = lines.filter((l) => pts.some((p) => p.line === l)), boxes = shown.map((l) => h('div', {class: `facet ${series(l)}`}, h('b', null, lineName(l))));
  $('scatter').replaceChildren(...boxes);
  shown.forEach((line, i) => {
    const b = boxes[i], W = b.clientWidth, H = 230, m = {l: 38, r: 10, t: 12, b: 36}, rows = pts.filter((l) => l.line === line), t = tooltip(b);
    const X = d3.scaleLinear([lo, 100], [m.l, W - m.r]), Y = d3.scaleLinear([0, top], [H - m.b, m.t]).nice(5);
    const g = d3.select(b).append('svg').attr('height', H).attr('role', 'group').attr('aria-label', `${lineName(line)}: D и цена, лотов ${rows.length}`);
    for (const v of Y.ticks(5)) { g.append('line').attr('class', 'gridline').attr('x1', m.l).attr('x2', W - m.r).attr('y1', Y(v)).attr('y2', Y(v)); g.append('text').attr('x', m.l - 6).attr('y', Y(v) + 4).attr('text-anchor', 'end').text(v ? `$${v / 1000}k` : '0'); }
    for (const v of X.ticks(4)) g.append('text').attr('x', X(v)).attr('y', H - m.b + 16).attr('text-anchor', 'middle').text(v);
    g.append('text').attr('x', W - m.r).attr('y', H - 3).attr('text-anchor', 'end').text('D, привлекательность →');
    for (const l of rows) {
      const open = l.desire.d_display == null, y = Y(price(l)), name = `${car(l).year} ${trimName(car(l), true)}`;
      const a = g.append('a').attr('href', lotHref(l.lot_id)).attr('aria-label', `${name}, ${l.lot_id}, D ${range(l.desire, 'd')}, ${usd(price(l))}`);
      if (open) a.append('line').attr('class', 'range').attr('x1', X(l.desire.d_min)).attr('x2', X(l.desire.d_max)).attr('y1', y).attr('y2', y);
      a.append('circle').attr('class', open ? 'dot open' : 'dot').attr('cx', X(dNum(l))).attr('cy', y).attr('r', 5);
      a.append('circle').attr('class', 'hit').attr('cx', X(dNum(l))).attr('cy', y).attr('r', 11)
        .on('pointermove', (e) => t.show(e, `${name}\n${l.lot_id}\nD ${range(l.desire, 'd')}, ${l.listing.mileage_k ?? '—'} тыс. миль\n${usd(price(l))} (${l.effective.seller_reserve_usd != null ? 'резерв' : 'Buy Now'})\n${when(auctionAt(l), 'торги не назначены')}`)).on('pointerleave', t.hide);
    }
  });
}

const changed = () => { try { sessionStorage.setItem(UI_KEY, JSON.stringify(ui)); } catch { /* не сохраняем */ } table(); };
for (const [id, k] of [['f-line', 'line'], ['f-state', 'state'], ['f-sort', 'sort']]) $(id).addEventListener('change', (e) => { ui[k] = e.target.value; changed(); });
$('f-exp').addEventListener('change', (e) => { ui.exp = e.target.checked; changed(); });
let width = innerWidth;
addEventListener('resize', () => { if (innerWidth !== width) { width = innerWidth; drawCharts(); } });

async function refresh() {
  try { render(await loadData()); $('error').hidden = true; restoreScroll(); } catch (e) { $('error').textContent = `Не удалось загрузить данные. ${e.message}`; $('error').hidden = false; }
}
// После возврата «Назад» браузер может показать страницу из памяти: обновляем данные, чтобы было видно новое решение
addEventListener('pageshow', (e) => { if (e.persisted) refresh(); });
refresh();
