// Решение владельца: просмотр всегда, запись через workflow_dispatch (CONTRACT.md §3–4).
import {h, loadData, STATE, DECISION, usd, text, when} from './common.js?v=20270102-2';
import {token} from './token.js?v=20270102-2';

const HINT = {new: 'Ещё не разбирали', watching: 'Готовим оценку', bidding: 'Участвуем в торгах', rejected: 'Не интересен'};
const POLL_MS = 4000, POLL_LIMIT_MS = 90000;
const seen = new Set(); // уже завершённые запуски, чтобы не принять прошлый за новый
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

function api(data, path, init = {}) {
  return fetch(`https://api.github.com/repos/${data.repo}/actions/${path}`, {
    ...init, cache: 'no-store', referrerPolicy: 'no-referrer',
    headers: {Authorization: `Bearer ${token.get()}`, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', ...(init.body ? {'Content-Type': 'application/json'} : {})}});
}
const HTTP = {401: 'GitHub не принял токен: он неверный или истёк.', 403: 'У токена нет права запускать Actions. Нужно Actions: Read and write.', 404: 'GitHub не видит репозиторий с этим токеном. Проверьте, что выбран AmberFoundry/auctioneer и дано право Actions: Read and write.', 422: 'GitHub отклонил запрос: неверный формат или ветка.'};

/** Что изменится и что мешает сохранить. Правила: LOTS.md §3. Публичный статус владелец не выбирает. */
export function plan(rules, lot, f) {
  const own = rules.participant_auction_states, item = {lot_id: lot.lot_id}, errors = [];
  const bidding = f.decision === 'bidding', leaving = lot.decision === 'bidding' && !bidding, deal = bidding && f.state === 'counteroffer';
  const money = (s) => s.trim() === '' ? null : Number(s), limit = money(f.limit), co = money(f.counteroffer);
  if (!canMove(rules, lot, f.decision)) errors.push(`Переход «${DECISION[lot.decision]}» → «${DECISION[f.decision]}» запрещён.`);
  for (const [n, v] of [['Лимит ставки', leaving ? null : limit], ['Встречное предложение', deal ? co : null]]) if (v != null && !(Number.isInteger(v) && v >= 0)) errors.push(`${n}: нужно целое число от 0.`);
  if (f.decision !== lot.decision) item.decision = f.decision;
  // counteroffer и refused вне bidding недопустимы: при выходе лот получает not_sold, дальше статус ведут агенты
  if (bidding ? own.includes(f.state) && f.state !== lot.auction_state : own.includes(lot.auction_state)) item.auction_state = bidding ? f.state : 'not_sold';
  if (f.reason.trim() !== (lot.decision_reason || '')) item.reason = f.reason.trim();
  if (leaving ? lot.v_limit_usd : (limit || null) !== (lot.v_limit_usd || null)) item.v_limit_usd = leaving ? null : limit || null;
  if (deal && (co || null) !== (lot.counteroffer_usd || null)) item.counteroffer_usd = co || null;
  return {item, errors, deal, bidding, leaving, dirty: Object.keys(item).length > 1};
}
// won окончателен: выигранный лот остаётся в bidding
const canMove = (rules, lot, d) => !!rules.allowed_decision_transitions[lot.decision]?.includes(d) && !(lot.auction_state === 'won' && d !== lot.decision);

const LABEL = {decision: ['решение', (v) => DECISION[v]], auction_state: ['статус торгов', (v) => STATE[v]], reason: ['причина', (v) => v || 'очистить'], v_limit_usd: ['лимит', (v) => v ? usd(v) : 'очистить'], counteroffer_usd: ['встречное предложение', (v) => v ? usd(v) : 'очистить']};
const FIELD = {reason: 'decision_reason'};
const applied = (lot, item) => lot && Object.entries(item).every(([k, v]) => k === 'lot_id' || (lot[FIELD[k] || k] || null) === (v || null));

/** Без токена: только заполненные значения (или ничего). С токеном: одна форма, текущие значения стоят в полях. */
export function decisionCard(data, lot, rerender, note) {
  if (!token.get()) {
    const rows = [['Лимит ставки', lot.v_limit_usd && usd(lot.v_limit_usd)], ['Встречное предложение', lot.counteroffer_usd && usd(lot.counteroffer_usd)], ['Причина', lot.decision_reason && text(lot.decision_reason)], ['Принято', lot.decision_at && when(lot.decision_at)]].filter(([, v]) => v);
    return rows.length ? h('section', {class: 'card', id: 'decision'}, h('h2', null, 'Решение'), h('dl', null, rows.map(([k, v]) => h('div', null, h('dt', null, k), h('dd', null, v))))) : null;
  }
  const {rules} = data, own = rules.participant_auction_states;
  const status = h('p', {class: `status ${note?.cls || ''}`, role: 'status'}, note?.text || '');
  const say = (cls, ...kids) => { status.className = `status ${cls}`; status.replaceChildren(...kids); };
  const card = h('section', {class: 'card', id: 'decision'});
  const field = (label, input, cls = '') => h('label', {class: `field ${cls}`}, h('span', null, label), input);
  const money = (v) => { const el = h('input', {type: 'text', inputmode: 'numeric', autocomplete: 'off', placeholder: 'не задано'}); el.value = v ?? ''; return el; };

  const choices = h('div', {class: 'choices', role: 'radiogroup', 'aria-label': 'Решение'}, rules.decisions.map((d) => {
    const ok = canMove(rules, lot, d);
    return h('label', {title: ok ? HINT[d] : `Из «${DECISION[lot.decision]}» так перейти нельзя`}, h('input', {type: 'radio', name: 'decision', value: d, checked: d === lot.decision, disabled: !ok}), DECISION[d] || d);
  }));
  // Первый пункт — текущий публичный статус, остальные три знает только владелец
  const state = h('select', null, !own.includes(lot.auction_state) && h('option', {value: lot.auction_state}, STATE[lot.auction_state] || lot.auction_state), own.map((s) => h('option', {value: s}, STATE[s] || s)));
  state.value = lot.auction_state;
  const limit = money(lot.v_limit_usd), co = money(lot.counteroffer_usd), reason = h('textarea', {rows: 2}); reason.value = lot.decision_reason || '';
  const stateField = field('Статус торгов', state), coField = field('Встречное предложение, $', co), limitField = field('Лимит ставки, $', limit);
  const save = h('button', {type: 'submit', class: 'primary'}, 'Сохранить'), preview = h('span', {class: 'muted'}), actions = h('div', {class: 'actions'}, save, preview);
  const fields = h('fieldset', null, choices, h('div', {class: 'fields'}, stateField, coField, limitField, field('Причина или заметка', reason, 'full')), actions);
  const form = h('form', {novalidate: true, onsubmit: (e) => { e.preventDefault(); send(); }, oninput: edit, onchange: edit}, fields);

  const digits = (el) => el.value.replace(/[\s,$]/g, '');
  const read = () => ({decision: form.elements.decision.value || lot.decision, state: state.value, limit: digits(limit), counteroffer: digits(co), reason: reason.value});
  function update() {
    const p = plan(rules, lot, read());
    stateField.hidden = !p.bidding; coField.hidden = !p.deal; limitField.hidden = !p.bidding && (p.leaving || !lot.v_limit_usd);
    actions.hidden = !p.dirty && !p.errors.length; save.disabled = p.errors.length > 0;
    preview.className = p.errors.length ? 'error' : 'muted';
    preview.textContent = p.errors.length ? p.errors.join(' ') : 'Изменится: ' + Object.entries(p.item).filter(([k]) => LABEL[k]).map(([k, v]) => `${LABEL[k][0]} → ${LABEL[k][1](v)}`).join('; ');
    return p;
  }

  function edit() { say(''); update(); } // прошлое сообщение к новой правке не относится
  async function send() {
    const {item, errors, dirty} = update(); if (!dirty || errors.length || !token.get()) return;
    fields.disabled = true; say('', 'Отправляю в GitHub…');
    const from = Date.now(); let res;
    try { res = await api(data, `workflows/${data.workflow.apply_decision}/dispatches`, {method: 'POST', body: JSON.stringify({ref: data.workflow.branch, inputs: {[data.workflow.input_name]: JSON.stringify([item])}})}); } catch { res = null; }
    if (!res?.ok) { fields.disabled = false; update(); return say('bad', res ? HTTP[res.status] || `GitHub ответил ошибкой ${res.status}.` : 'Нет связи с GitHub. Решение не отправлено.', ...([401, 403, 404].includes(res?.status) ? [' ', h('a', {href: 'settings.html'}, 'Открыть настройки')] : [])); }
    track(item, from);
  }

  // Решение записывает задача apply, сайт публикует следующая. null: узнать не удалось
  async function isSaved(run) {
    try {
      const r = await api(data, `runs/${run.id}/jobs`), job = r.ok && (await r.json()).jobs.find((x) => x.name === 'apply');
      return job ? job.conclusion === 'success' : null;
    } catch { return null; }
  }

  // Ждём запуск и свежий data.json до 90 секунд, затем предлагаем проверить ещё раз
  async function track(item, from) {
    const end = Date.now() + POLL_LIMIT_MS; let run = null, fresh = null;
    const log = () => run && h('a', {href: run.html_url, target: '_blank', rel: 'noopener noreferrer'}, 'Открыть лог запуска');
    say('', 'Принято GitHub, применяю решение…');
    while (Date.now() < end && card.isConnected) {
      await wait(POLL_MS);
      try {
        const r = await api(data, `workflows/${data.workflow.apply_decision}/runs?event=workflow_dispatch&per_page=3`);
        if (r.ok) run = (await r.json()).workflow_runs.filter((x) => Date.parse(x.created_at) >= from - 15000 && !seen.has(x.id)).at(-1) || run;
      } catch { /* повторим на следующем шаге */ }
      if (run?.status === 'completed' && run.conclusion !== 'success') {
        seen.add(run.id);
        const saved = run.conclusion === 'skipped' ? false : await isSaved(run);
        // Сохранённое решение второй раз отправлять незачем: форма остаётся закрытой, пока сайт не обновится
        if (saved) return say('', 'Решение сохранено, но сайт не обновился: публикация завершилась с ошибкой. Повторно сохранять не нужно. ', log());
        fields.disabled = false; update();
        return say('bad', run.conclusion === 'skipped' ? 'Запуск пропущен: решения принимаются только от аккаунта владельца. ' : saved === false ? 'Решение не применено, репозиторий не изменён. ' : 'Запуск завершился с ошибкой. Проверьте в логе, сохранилось ли решение. ', log());
      }
      try { const d = await loadData(); if (d.commit_sha !== data.commit_sha) fresh = d; } catch { /* сайт ещё собирается */ }
      const l = fresh?.lots.find((x) => x.lot_id === lot.lot_id);
      if (applied(l, item)) { if (run) seen.add(run.id); rerender(fresh); document.getElementById('decision')?.replaceWith(decisionCard(fresh, l, rerender, {cls: 'ok', text: 'Решение сохранено.'})); return; }
      if (run) say('', run.status === 'completed' ? 'Решение применено, жду обновления сайта… ' : 'Выполняется… ', log());
    }
    say('', 'Ещё не завершилось. ', h('button', {type: 'button', onclick: () => track(item, from)}, 'Проверить ещё раз'), ' ', log() || '');
  }

  card.append(h('h2', null, 'Решение'), lot.decision_at ? h('p', {class: 'muted'}, `Принято ${when(lot.decision_at)}`) : '', form, status);
  update();
  return card;
}
