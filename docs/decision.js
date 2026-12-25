// Решение владельца: просмотр всегда, запись через workflow_dispatch (CONTRACT.md §3–4).
import {h, loadData, STATE, DECISION, usd, text, when} from './common.js';

const TOKEN_KEY = 'auctioneer_gh_pat';
const store = {
  get() { try { return localStorage.getItem(TOKEN_KEY) || ''; } catch { return ''; } },
  set(v) { try { localStorage.setItem(TOKEN_KEY, v); return true; } catch { return false; } },
  del() { try { localStorage.removeItem(TOKEN_KEY); } catch { /* нечего удалять */ } }};
const HINT = {new: 'Ещё не разбирали', watching: 'Готовим оценку', bidding: 'Участвуем в торгах', rejected: 'Не интересен'};
const POLL_MS = 4000, POLL_LIMIT_MS = 90000;
const seen = new Set(); // уже завершённые запуски, чтобы не принять прошлый за новый
const wait = (ms) => new Promise((r) => setTimeout(r, ms));

function api(data, path, init = {}) {
  return fetch(`https://api.github.com/repos/${data.repo}/actions/workflows/${data.workflow.apply_decision}/${path}`, {
    ...init, cache: 'no-store', referrerPolicy: 'no-referrer',
    headers: {Authorization: `Bearer ${store.get()}`, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28', ...(init.body ? {'Content-Type': 'application/json'} : {})}});
}
const HTTP = {401: 'GitHub не принял токен: он неверный или истёк. Удалите его и введите новый.', 403: 'У токена нет права запускать Actions. Нужно Actions: Read and write.', 404: 'GitHub не видит репозиторий с этим токеном. Проверьте, что выбран AmberFoundry/auctioneer и дано право Actions: Read and write.', 422: 'GitHub отклонил запрос: неверный формат или ветка.'};

/** Что изменится и что мешает сохранить. Правила: CONTRACT.md §3.3 и LOTS.md §3. */
export function plan(rules, lot, f) {
  const own = rules.participant_auction_states, item = {lot_id: lot.lot_id}, errors = [];
  const state = f.state || lot.auction_state, money = (s) => s.trim() === '' ? null : Number(s);
  if (!rules.allowed_decision_transitions[lot.decision]?.includes(f.decision)) errors.push(`Переход «${DECISION[lot.decision]}» → «${DECISION[f.decision]}» запрещён.`);
  if (own.includes(state) && f.decision !== 'bidding') errors.push(f.state ? `«${STATE[state]}» возможно только при решении «${DECISION.bidding}».` : `Лот выходит из торгов со статусом «${STATE[state]}». Выберите публичный статус, например «${STATE.not_sold}».`);
  const limit = money(f.limit), co = money(f.counteroffer), deal = f.decision === 'bidding' && state === 'counteroffer';
  for (const [n, v] of [['Лимит ставки', limit], ['Встречное предложение', deal ? co : null]]) if (v != null && !(Number.isInteger(v) && v >= 0)) errors.push(`${n}: нужно целое число от 0.`);
  if (f.decision !== lot.decision) item.decision = f.decision;
  if (state !== lot.auction_state) item.auction_state = state;
  if (f.reason.trim() !== (lot.decision_reason || '')) item.reason = f.reason.trim();
  if ((limit || null) !== (lot.v_limit_usd || null)) item.v_limit_usd = limit || null;
  if (deal && (co || null) !== (lot.counteroffer_usd || null)) item.counteroffer_usd = co || null;
  return {item, errors, deal, dirty: Object.keys(item).length > 1};
}

const LABEL = {decision: ['решение', (v) => DECISION[v]], auction_state: ['статус торгов', (v) => STATE[v]], reason: ['причина', (v) => v || 'очистить'], v_limit_usd: ['лимит', (v) => v ? usd(v) : 'очистить'], counteroffer_usd: ['встречное предложение', (v) => v ? usd(v) : 'очистить']};
const FIELD = {reason: 'decision_reason'};
const applied = (lot, item) => lot && Object.entries(item).every(([k, v]) => k === 'lot_id' || (lot[FIELD[k] || k] || null) === (v || null));

export function decisionCard(data, lot, rerender, note) {
  const {rules} = data, token = store.get(), own = rules.participant_auction_states;
  const status = h('p', {class: `status ${note?.cls || ''}`, role: 'status'}, note?.text || '');
  const say = (cls, ...kids) => { status.className = `status ${cls}`; status.replaceChildren(...kids); };
  const card = h('section', {class: 'card', id: 'decision'});
  const again = (d = data, l = lot, n) => card.replaceWith(decisionCard(d, l, rerender, n));

  const now = h('dl', null, [['Решение', h('b', null, DECISION[lot.decision] || lot.decision)], ['Статус торгов', STATE[lot.auction_state] || lot.auction_state], ['Принято', when(lot.decision_at)], ['Причина', text(lot.decision_reason)], ['Лимит ставки', usd(lot.v_limit_usd)], ['Встречное предложение', usd(lot.counteroffer_usd)]].map(([k, v]) => h('div', null, h('dt', null, k), h('dd', null, v))));

  const choices = h('div', {class: 'choices'}, rules.decisions.map((d) => {
    const ok = rules.allowed_decision_transitions[lot.decision]?.includes(d);
    return h('label', {title: ok ? HINT[d] : `Из «${DECISION[lot.decision]}» так перейти нельзя`}, h('input', {type: 'radio', name: 'decision', value: d, checked: d === lot.decision, disabled: !ok}), DECISION[d] || d);
  }));
  const options = (list) => list.filter((s) => s !== lot.auction_state).map((s) => h('option', {value: s}, STATE[s] || s));
  const ownGroup = h('optgroup', {label: 'Только при участии в торгах'}, options(own));
  const state = h('select', null, h('option', {value: ''}, `Не менять: ${STATE[lot.auction_state] || lot.auction_state}`), h('optgroup', {label: 'По данным площадки'}, options(rules.public_auction_states)), ownGroup);
  const reason = h('textarea', {rows: 2}); reason.value = lot.decision_reason || '';
  const limit = h('input', {type: 'text', inputmode: 'numeric', autocomplete: 'off', placeholder: 'не задан'}); limit.value = lot.v_limit_usd ?? '';
  const co = h('input', {type: 'text', inputmode: 'numeric', autocomplete: 'off'}); co.value = lot.counteroffer_usd ?? '';
  const save = h('button', {type: 'submit', class: 'primary'}, 'Сохранить решение'), preview = h('span', {class: 'muted'});
  const fields = h('fieldset', {disabled: !token}, h('legend', null, 'Изменить решение'), choices,
    h('div', {class: 'fields'},
      h('label', {class: 'field'}, h('span', null, 'Статус торгов'), state),
      h('label', {class: 'field'}, h('span', null, 'Лимит ставки, $'), limit),
      h('label', {class: 'field'}, h('span', null, 'Встречное предложение, $'), co, h('small', null, 'Только при участии в торгах и статусе «Встречное предложение»')),
      h('label', {class: 'field full'}, h('span', null, 'Причина или заметка'), reason)),
    h('div', {class: 'actions'}, save, preview));
  const form = h('form', {novalidate: true, onsubmit: (e) => { e.preventDefault(); send(); }, oninput: update, onchange: update}, fields);

  const read = () => ({decision: form.elements.decision.value || lot.decision, state: state.value, limit: limit.value.replace(/[\s,$]/g, ''), counteroffer: co.value.replace(/[\s,$]/g, ''), reason: reason.value});
  function update() {
    const f = read(), p = plan(rules, lot, f);
    ownGroup.disabled = f.decision !== 'bidding'; co.disabled = !p.deal; save.disabled = !p.dirty || p.errors.length > 0;
    preview.className = p.errors.length ? 'error' : 'muted';
    preview.textContent = p.errors.length ? p.errors.join(' ') : p.dirty ? 'Изменится: ' + Object.entries(p.item).filter(([k]) => LABEL[k]).map(([k, v]) => `${LABEL[k][0]} → ${LABEL[k][1](v)}`).join('; ') : token ? 'Изменений нет' : '';
    return p;
  }

  async function send() {
    const {item, errors, dirty} = update(); if (!dirty || errors.length || !store.get()) return;
    fields.disabled = true; say('', 'Отправляю в GitHub…');
    const from = Date.now(); let res;
    try { res = await api(data, 'dispatches', {method: 'POST', body: JSON.stringify({ref: data.workflow.branch, inputs: {[data.workflow.input_name]: JSON.stringify([item])}})}); } catch { res = null; }
    if (!res?.ok) { fields.disabled = false; update(); return say('bad', res ? HTTP[res.status] || `GitHub ответил ошибкой ${res.status}.` : 'Нет связи с GitHub. Решение не отправлено.'); }
    track(item, from);
  }

  // Ждём запуск и свежий data.json до 90 секунд, затем предлагаем проверить ещё раз
  async function track(item, from) {
    const end = Date.now() + POLL_LIMIT_MS; let run = null, fresh = null;
    const log = () => run && h('a', {href: run.html_url, target: '_blank', rel: 'noopener noreferrer'}, 'Открыть лог запуска');
    say('', 'Принято GitHub, применяю решение…');
    while (Date.now() < end && card.isConnected) {
      await wait(POLL_MS);
      try {
        const r = await api(data, 'runs?event=workflow_dispatch&per_page=3');
        if (r.ok) run = (await r.json()).workflow_runs.filter((x) => Date.parse(x.created_at) >= from - 15000 && !seen.has(x.id)).at(-1) || run;
      } catch { /* повторим на следующем шаге */ }
      if (run?.status === 'completed' && run.conclusion !== 'success') {
        seen.add(run.id); fields.disabled = false; update();
        return say('bad', run.conclusion === 'skipped' ? 'Запуск пропущен: решения принимаются только от аккаунта владельца. ' : 'Решение не применено, репозиторий не изменён или сайт не пересобрался. ', log());
      }
      try { const d = await loadData(); if (d.commit_sha !== data.commit_sha) fresh = d; } catch { /* сайт ещё собирается */ }
      const l = fresh?.lots.find((x) => x.lot_id === lot.lot_id);
      if (applied(l, item)) { if (run) seen.add(run.id); rerender(fresh); document.getElementById('decision')?.replaceWith(decisionCard(fresh, l, rerender, {cls: 'ok', text: 'Решение сохранено.'})); return; }
      if (run) say('', run.status === 'completed' ? 'Решение применено, жду обновления сайта… ' : 'Выполняется… ', log());
    }
    say('', 'Ещё не завершилось. ', h('button', {type: 'button', onclick: () => track(item, from)}, 'Проверить ещё раз'), ' ', log() || '');
  }

  const secret = h('input', {type: 'password', autocomplete: 'off', placeholder: 'github_pat_…', 'aria-label': 'Токен GitHub'});
  const tokenForm = token
    ? h('div', {class: 'actions'}, h('span', {class: 'muted'}, 'Токен GitHub сохранён в этом браузере.'), h('button', {type: 'button', onclick: () => { store.del(); again(); }}, 'Удалить токен'))
    : h('div', {class: 'banner'}, h('b', null, 'Только просмотр. '), 'Кнопки неактивны, потому что в этом браузере нет токена GitHub. Менять решения может только владелец репозитория.',
      h('form', {class: 'actions', onsubmit: (e) => { e.preventDefault(); const v = secret.value.trim(); secret.value = ''; if (!v) return; if (store.set(v)) again(); else say('bad', 'Браузер не дал сохранить токен.'); }}, secret, h('button', {type: 'submit'}, 'Сохранить токен')),
      h('p', {class: 'muted'}, 'Нужен fine-grained токен: владелец ресурса AmberFoundry, только репозиторий auctioneer, право Actions: Read and write. Он хранится лишь в этом браузере и отправляется только на api.github.com. ', h('a', {href: 'https://github.com/settings/personal-access-tokens/new', target: '_blank', rel: 'noopener noreferrer'}, 'Создать токен')));

  card.append(h('h2', null, 'Решение'), now, token ? '' : tokenForm, form, status, token ? tokenForm : '');
  update();
  return card;
}
