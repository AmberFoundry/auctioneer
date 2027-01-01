import {$, h, loadData, lineName, STATE, DECISION, num, usd, pct, text, day, when, auctionAt, trimName, range, thumbCandidates, thumbEl, keepScroll} from './common.js?v=20270102-1';
import {decisionCard} from './decision.js?v=20270102-1';
import {token} from './token.js?v=20270102-1';

const id = new URLSearchParams(location.search).get('id') || '';
const restoreScroll = keepScroll('lot-' + id);

// «Назад»: если пришли с доски, возвращаемся по истории браузера, иначе просто открываем доску
$('back').addEventListener('click', (e) => {
  const from = document.referrer && new URL(document.referrer);
  if (from && from.origin === location.origin && /\/(index\.html)?$/.test(from.pathname) && history.length > 1) { e.preventDefault(); history.back(); }
});

// Страница из кэша «назад»: если токен за это время добавили или удалили, форма должна появиться или исчезнуть
const hadToken = !!token.get();
addEventListener('pageshow', (e) => { if (e.persisted && !!token.get() !== hadToken) location.reload(); });

// Если название не помещается: многоточие, затем вся строка проплывает справа налево и встаёт на место
const REST_MS = 6000, SPEED = 50, GAP = 48;
let titleRun = 0;
async function setTitle(name) {
  const el = $('title'), run = ++titleRun, still = matchMedia('(prefers-reduced-motion: reduce)');
  el.textContent = name; el.classList.remove('run', 'full');
  const cut = () => { const c = el.scrollWidth > el.clientWidth + 1; el.classList.toggle('cut', c || el.classList.contains('full')); return c; };
  el.onclick = () => { if (el.classList.contains('cut')) { el.textContent = name; el.classList.remove('run'); el.classList.toggle('full'); } };
  await document.fonts.ready;
  while (run === titleRun && el.isConnected) {
    cut();
    await new Promise((r) => setTimeout(r, REST_MS));
    if (run !== titleRun || document.hidden || still.matches || !cut()) continue;
    const shift = el.scrollWidth + GAP, track = h('span', {class: 'track'}, h('span', null, name), h('span', {'aria-hidden': 'true'}, name));
    el.classList.add('run'); el.replaceChildren(track);
    const move = track.animate([{transform: 'none'}, {transform: `translateX(${-shift}px)`}], {duration: shift / SPEED * 1000, easing: 'linear'});
    while (run === titleRun && track.isConnected && move.playState === 'running') await new Promise((r) => setTimeout(r, 50));
    if (track.isConnected) { el.textContent = name; el.classList.remove('run'); }
  }
}

const SITE = {iaai: 'IAAI', copart: 'Copart', bidcars: 'bid.cars', vinscan: 'VinScan', finalbid: 'FinalBid', bid_rider: 'Bid Rider'};
const NODE = {structure: 'Силовая структура кузова', srs: 'Подушки и ремни', powertrain: 'Двигатель и трансмиссия', suspension_steering: 'Подвеска и рулевое', electronics_adas: 'Электроника и ассистенты'};
const BODY = {front_bumper: 'передний бампер', grille_radar: 'решётка и радар', radiator_core_support: 'передняя панель и радиаторы', hood: 'капот', headlight_left: 'левая фара', headlight_right: 'правая фара', fender_front_left: 'левое переднее крыло', fender_front_right: 'правое переднее крыло', door_front_left: 'левая передняя дверь', door_rear_left: 'левая задняя дверь', door_front_right: 'правая передняя дверь', door_rear_right: 'правая задняя дверь', quarter_rear_left: 'левая задняя четверть', quarter_rear_right: 'правая задняя четверть', rocker_sills: 'пороги', pillars_abc: 'стойки', rear_bumper: 'задний бампер', tailgate: 'крышка багажника', taillight_left: 'левый задний фонарь', taillight_right: 'правый задний фонарь', windshield: 'лобовое стекло', panoramic_roof: 'панорамная крыша', wheels_suspension_alignment: 'положение колёс'};
const DAMAGE = {cosmetic: 'косметика', deformed: 'деформация', missing_or_destroyed: 'разрушен или отсутствует', not_visible: 'не видно на фото'};
const SELLER = {insurer: 'страховая', likely_insurance: 'вероятно страховая', non_insurer: 'не страховая', unverified: 'не проверен'};
const PROV_LABEL = {trim: 'комплектация', manufacture_year: 'год выпуска', confirmed_packages: 'пакеты', body: 'кузов', drive: 'привод'};

function provenanceSummary(car) {
  const byEv = new Map();
  for (const [k, p] of Object.entries(car?.provenance || {})) {
    const ev = p?.evidence && String(p.evidence).trim();
    if (!ev) continue;
    if (!byEv.has(ev)) byEv.set(ev, []);
    byEv.get(ev).push(PROV_LABEL[k] || k);
  }
  return [...byEv.entries()].map(([ev, ks]) => `${ks.join(', ')}: ${text(ev)}`).join('; ');
}

const isWeb = (u) => /^https:\/\//.test(u || '');
const noData = (v) => v == null || v === '---' ? 'нет данных' : v;
const card = (title, ...kids) => h('section', {class: 'card'}, h('h2', null, title), ...kids);
const pill = (kind, names, v, title) => h('span', {class: `pill ${kind}-${v}`, title}, names[v] || v);
const facts = (rows) => h('dl', null, rows.map(([k, v]) => h('div', null, h('dt', null, k), h('dd', null, v))));
// Заголовок таблицы: подпись в первой колонке, номер во второй; номер вместе с иконкой копируется по нажатию
function copyHead(label, value) {
  const num = h('span', null, value), icon = h('i', {class: 'copy-icon', 'aria-hidden': 'true'}), said = h('span', {class: 'sr', role: 'status'});
  let timer;
  const copy = async () => {
    clearTimeout(timer);
    try { await navigator.clipboard.writeText(value); icon.classList.add('done'); said.textContent = 'Скопировано'; }
    catch { getSelection().selectAllChildren(num); said.textContent = 'Не удалось скопировать, номер выделен'; } // останется скопировать вручную
    timer = setTimeout(() => { icon.classList.remove('done'); said.textContent = ''; }, 1500);
  };
  return h('div', {class: 'copy-head'}, h('h2', null, label), h('div', null, h('button', {type: 'button', class: 'copy', title: 'Скопировать', 'aria-label': `Скопировать ${label} ${value}`, onclick: copy}, num, icon), said));
}
const list = (items) => h('ul', null, items.map((x) => h('li', null, x)));
const asText = (x) => typeof x === 'string' ? text(x) : JSON.stringify(x);
const table = (head, rows) => h('div', {class: 'scroll'}, h('table', null, h('thead', null, h('tr', null, head.map(([t, c]) => h('th', {class: c}, t)))), h('tbody', null, rows)));
const tr = (cells, cls) => h('tr', {class: cls}, cells.map(([v, c]) => h('td', {class: c}, v)));

function links(lot) {
  const src = Object.fromEntries((lot.history?.sources || []).map((s) => [s.id, s])), home = lot.platform.toLowerCase();
  const direct = src[home]?.url || (home === 'copart' ? `https://www.copart.com/lot/${lot.lot_id.split('-')[1]}` : lot.iaai_item_id ? `https://www.iaai.com/vehicledetail/${lot.iaai_item_id}~US` : null);
  return [{id: home, name: lot.platform, url: direct}, {id: 'bidcars', name: 'bid.cars', url: lot.url}, ...(lot.history?.sources || []).filter((s) => s.id !== home && s.id !== 'bidcars')];
}
function chip(s) {
  const known = SITE[s.id], cls = `chip ${known ? s.id : 'plain'}`, inner = [known && h('img', {src: `icons/${s.id}.png`, alt: '', width: 16, height: 16}), known || s.name];
  return isWeb(s.url) ? h('a', {class: cls, href: s.url, target: '_blank', rel: 'noopener noreferrer'}, inner) : h('span', {class: cls}, inner);
}

function historyCard(lot, car) {
  const H = lot.history, rounds = [...(H?.rounds || []), ...(car.external_history_rounds || [])].sort((a, b) => String(b.date_iso).localeCompare(String(a.date_iso)));
  const src = (x) => (x || []).join(', ');
  const rows = rounds.map((r) => tr([[r.date_iso ? day(r.date_iso, true) : '—'], [text(r.auction)], [text(r.lot_id)], [r.result || 'не установлен'], [usd(r.final_bid_usd), 'r'], [usd(r.seller_reserve_usd), 'r'], [usd(r.buy_now_usd), 'r'], [text(r.result_verification)], [src(r.sources) || '—', 'wrap muted'],
    [[...(r.result_conflicts || []).map((c) => `${c.value} (${src(c.sources)})`), ...(r.final_bid_conflicts || []).map((c) => `ставка ${usd(c.value)} (${src(c.sources)})`), r.result_note].filter(Boolean).join('; ') || '—', 'wrap muted']]));
  return card('История торгов',
    h('p', {class: 'muted'}, H ? `Проверена ${when(H.last_checked_at)}` : 'Ещё не проверялась'),
    rows.length ? table([['Дата'], ['Площадка'], ['Лот'], ['Результат'], ['Ставка', 'r'], ['Резерв', 'r'], ['Buy Now', 'r'], ['Достоверность'], ['Источники'], ['Расхождения']], rows) : h('p', {class: 'note'}, 'Прошедших торгов по этому лоту не найдено.'),
    H?.unresolved_conflicts?.length > 0 && [h('h3', null, 'Нерешённые противоречия'), list(H.unresolved_conflicts.map(asText))]);
}

function desireCard(lot) {
  const D = lot.desire; if (!D) return null;
  return card('Из чего сложился D', h('p', {class: 'muted'}, 'Баллы от 0 до 100 и их вес в оценке. Сравнивать D можно только внутри одной модели.'),
    h('div', {class: 'bars'}, [['Комплектация', 'trim'], ['Пробег', 'mileage'], ['Двигатель', 'engine']].map(([n, k]) => {
      const v = D.components?.[k], w = D.weights?.[k];
      return [h('span', null, n), h('progress', {max: 100, value: v ?? 0, 'aria-label': n}), h('span', null, v ?? '—'), h('span', {class: 'muted'}, w == null ? 'не учитывается' : `вес ${Math.round(w * 100)}%`)];
    })));
}

function repairCard(lot) {
  const R = lot.repair;
  if (!R?.evaluated) return card('Ремонт (R)', h('p', {class: 'note'}, 'Этот лот по фото ещё не оценивался.'));
  const stops = [...(R.blocking_issues || []), ...(R.critical_criteria || []), ...(R.gates || [])], B = R.body_map, bad = Object.entries(B?.elements || {}).filter(([, v]) => v !== 'intact'), P = R.dashboard;
  return card('Ремонт (R)', h('p', {class: 'muted'}, `Оценка от ${when(R.evaluated_at)}. Балл узла: 0 без признаков повреждений, 100 критическое.`),
    stops.length > 0 && [h('h3', null, 'Стоп-факторы'), list(stops.map(asText))],
    table([['Узел'], ['Балл', 'r'], ['Обоснование']], Object.entries(R.scores || {}).map(([k, n]) => tr([[NODE[k] || k], [n.score ?? 'не оценён', 'r'], [text(n.reason), 'wide']]))),
    B?.evaluated && [h('p', {class: 'note'}, `Кузов: осмотрено элементов ${B.visible_elements}, целых ${B.intact}.${bad.length ? ' Остальные:' : ''}`), list(bad.map(([k, v]) => `${BODY[k] || k}: ${DAMAGE[v] || v}`))],
    P?.evaluated && h('p', {class: 'note'}, `Приборная панель: ${text(P.notes)} Одометр на фото: ${num(P.odometer_photo_mi)} миль.`));
}

function valueCard(lot) {
  const V = lot.value, title = 'Экономика ввоза в Грузию (V)';
  if (V?.reference_bid_usd == null) return card(title, h('p', {class: 'note'}, 'Для этого лота экономика ещё не посчитана.'));
  const E = V.scenarios?.expected || {}, X = V.scenarios?.high || {}, be = V.b_max?.expected || {}, bx = V.b_max?.high || {};
  const c = (label, a, b, f = usd, sum) => tr([[label], [f(a), 'r'], [f(b), 'r']], sum && 'sum'), same = (label, a, sum) => c(label, a, a, usd, sum);
  return card(title, h('p', {class: 'muted'}, `Расчёт от ${when(V.evaluated_at)}`),
    table([['Статья'], ['Ожидаемый ремонт', 'r'], ['Дорогой ремонт', 'r']], [
      same('Ставка для расчёта', V.reference_bid_usd), same('Сборы аукциона и брокер', V.fees_at_ref_bid?.total_fees_usd), same('Доставка до Грузии', V.logistics?.total_logistics_usd), same('Растаможка', V.customs?.total_usd),
      same('В Грузии до ремонта', V.landed_before_repair_usd, true), c('Ремонт', E.repair_usd, X.repair_usd), c('Резерв на скрытые дефекты', E.buffer_usd, X.buffer_usd), c('Под ключ', E.total_cost_at_ref_bid_usd, X.total_cost_at_ref_bid_usd, usd, true),
      same('Рынок Грузии', V.effective_market_value_usd), c('Выгода', E.equity_usd, X.equity_usd), c('Выгода, %', E.discount_pct, X.discount_pct, pct),
      c('Предельная ставка: вровень с рынком', be.parity_0pct, bx.parity_0pct), c('Предельная ставка: дешевле рынка на 15%', be.discount_15pct, bx.discount_15pct, usd, true), c('Предельная ставка: дешевле рынка на 20%', be.discount_20pct, bx.discount_20pct)]),
    h('p', {class: 'note'}, `Маршрут: ${text(V.logistics?.export_port_label)}. Рынок: ${text(V.market_source)}`));
}

function render(data) {
  const lot = data.lots.find((l) => l.lot_id === id);
  if (!lot) { $('title').textContent = 'Карточки с таким номером нет'; $('chips').replaceChildren(); $('pills').replaceChildren(); $('body').replaceChildren(); return; }
  const car = data.vehicles[lot.vin] || {}, L = lot.listing, e = lot.effective, last = lot.history?.last_known_seller_reserve;
  const name = `${car.year} ${car.make} ${car.model} ${trimName(car)} ${car.engine || ''}`.trim();
  document.title = `${name}, лот ${lot.lot_id}`; setTitle(name);
  $('pills').replaceChildren(pill('state', STATE, lot.auction_state, 'Статус торгов'), pill('decision', DECISION, lot.decision, 'Решение'));
  $('chips').replaceChildren(...links(lot).map(chip));
  const search = data.searches.filter((s) => s.line === lot.line), reason = search.map((s) => s.suspended_reason || s.retired_reason).find(Boolean);
  const price = (label, v) => h('div', {class: 'card'}, h('span', {class: 'price'}, v), h('span', {class: 'muted'}, label));
  const kpis = h('section', {class: 'kpis', 'aria-label': 'Цены и оценки'}, price('торги, GMT', when(auctionAt(lot))), price('ставка', usd(e.current_bid_usd)), price('резерв продавца', usd(e.seller_reserve_usd)), price('Buy Now', usd(e.buy_now_usd)), price('D, больше лучше', range(lot.desire, 'd')), price('R, меньше лучше', range(lot.repair, 'r')));
  const hasThumb = thumbCandidates(lot, 'lg').length > 0;
  const hero = hasThumb
    ? h('div', {class: 'lot-hero'},
        isWeb(lot.url)
          ? h('a', {class: 'lot-photo', href: lot.url, target: '_blank', rel: 'noopener noreferrer', title: 'Открыть галерею на bid.cars'}, thumbEl(lot, 'lg', name))
          : h('div', {class: 'lot-photo'}, thumbEl(lot, 'lg', name)),
        kpis)
    : kpis;
  $('body').replaceChildren(...[
    lot.search_suspended && h('p', {class: 'intro note'}, `Поиск по модели ${lineName(lot.line)} сейчас не активен, поэтому новые лоты скрыты с доски.${reason ? ` Причина: ${text(reason)}` : ''}`),
    hero,
    decisionCard(data, lot, render),
    h('div', {class: 'two'},
      h('section', {class: 'card'}, copyHead('Лот', lot.lot_id), facts([['Пробег', `${L.mileage_k ?? '—'} тыс. миль, уверенность ${L.mileage_conf ?? '—'}%`], ['Повреждения', text(L.damage)], ['Вторичные', L.secondary_damage || (L.secondary_checked ? 'нет' : 'не проверены')], ['Состояние', text(L.vehicle_status)], ['Ключи', noData(L.keys)], ['Подушки', noData(L.airbags)], ['Оценка bid.cars', `${usd(L.est_min_usd)} – ${usd(L.est_max_usd)}`],
        ['Последний известный резерв', last?.amount_usd != null ? `${usd(last.amount_usd)}, ${day(last.observed_at)}` : '—'], ['Тип продажи', text(e.sale_type)], ['Продавец', `${text(L.seller)}${L.seller_status ? ` (${SELLER[L.seller_status] || L.seller_status})` : ''}`], ['Документ', text(L.sale_doc)], ['Экспорт', L.export_ok == null ? '—' : L.export_ok ? 'разрешён' : 'запрещён'], ['Место', text(L.location)], ['В выдаче', `${when(lot.first_seen_at)} – ${when(lot.last_seen_at)}`]])),
      h('section', {class: 'card'}, copyHead('VIN', lot.vin), facts([['Модельный год', text(car.year)], ['Год выпуска', car.manufacture_year ?? 'Unknown'], ['Комплектация', trimName(car)], ['Двигатель', text(car.engine)], ['Кузов и привод', `${text(car.body)}, ${text(car.drive)}`], ['Подтверждённые пакеты', (car.confirmed_packages || []).join(', ') || '—'], ['Заводская наклейка', text(car.window_sticker_source)], ...(provenanceSummary(car) ? [['Подтверждения', provenanceSummary(car)]] : [])]))),
    historyCard(lot, car), desireCard(lot), repairCard(lot), valueCard(lot),
    lot.open_questions?.length > 0 && card('Открытые вопросы', list(lot.open_questions.map(asText))),
    lot.notes && card('Заметки', h('p', {class: 'note'}, lot.notes)),
  ].filter(Boolean));
}

try { render(await loadData()); restoreScroll(); } catch (e) { $('title').textContent = 'Карточка не загрузилась'; $('error').textContent = `Не удалось загрузить данные. ${e.message}`; $('error').hidden = false; }
