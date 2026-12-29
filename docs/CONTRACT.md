# Auctioneer Board — Backend ↔ Frontend Contract (`docs/`)

Технический контракт между SSOT-бэкендом репозитория (`tools/registry.py` + GitHub Actions) и статическим веб-интерфейсом в `docs/` (GitHub Pages).

- Регламент статусов и карточек лотов: [LOTS.md](../LOTS.md)
- Правила репозитория и коммитов: [AGENTS.md](../AGENTS.md)

---

## 1. Деплой и структура `docs/`

- GitHub Pages настраивается в режиме **Settings → Pages → Source: `GitHub Actions`** (workflow [`.github/workflows/pages.yml`](../.github/workflows/pages.yml)).
- **Zero-build:** всё содержимое `docs/` должно быть чистой статикой (`index.html`, CSS, JS — без `npm build`, `package.json` и `node_modules`). При деплое `pages.yml` копирует `docs/` в `_site/` (кроме `CONTRACT.md`), добавляет `.nojekyll` и генерирует свежий `_site/data.json` командой:
  ```bash
  python3 tools/registry.py export-json --out _site/data.json
  ```
- Файл `docs/data.json` **НЕ коммитится** в `git` (он всегда генерируется свежим при каждом пуше в `main` и после каждого `apply_decision.yml`). Для локальной отладки можно сгенерировать временный файл:
  ```bash
  python3 tools/registry.py export-json --out docs/data.json
  ```
  *(добавлен в `.gitignore`, чтобы случайно не попасть в коммит).*

---

## 2. Чтение данных: контракт `./data.json` (`schema_version: 1`)

Фронтенд читает **единственный** файл `./data.json` (рекомендуется с cache-busting и `cache: "no-store"`):

```js
const res = await fetch(`./data.json?t=${Date.now()}`, { cache: "no-store" });
const data = await res.json();
```

### Корневые поля

| Поле | Тип | Описание |
|---|---|---|
| `schema_version` | `1` | Версия контракта |
| `generated_at` | `string` (ISO UTC) | Момент генерации снимка (`2026-12-25T18:20:00Z`) |
| `commit_sha` | `string \| null` | SHA коммита `main`, из которого собран `data.json` |
| `repo` | `string` | `"AmberFoundry/auctioneer"` |
| `workflow` | `object` | `{ apply_decision: "apply_decision.yml", branch: "main", input_name: "decisions_json" }` |
| `rules` | `object` | Канонические константы переходов из `tools/registry.py`: `decisions`, `public_auction_states` (`upcoming`, `live`, `pending_result`, `not_sold`, `sold`, `delisted`), `participant_auction_states` (`counteroffer`, `refused`, `won`), `final_auction_states` (`sold`, `won`, `delisted`), `allowed_decision_transitions` |
| `summary` | `object` | Счётчики: `vehicles_count`, `lots_count`, `bidding_count`, `watching_count`, `new_active_count`, `won_count`, `rejected_count`, `sold_count`, `delisted_count`, `new_hidden_out_of_criteria_count` |
| `searches` | `Search[]` | Все поиски из `searches/*.yaml` (`id`, `line`, `status`, `suspended_at`, `suspended_reason`, `retired_at`, `retired_reason`, `site`, `counts: { bidding, watching, new_active, total_lots }`) |
| `vehicles` | `Record<VIN, Vehicle>` | Словарь паспортов авто по 17-значному `VIN` (`make`, `model`, `year`, `manufacture_year`, `manufacture_date_raw`, `trim`, `engine`, `trim_display`, `body`, `drive`, `confirmed_packages[]`, `window_sticker_source`, `first_seen_at`, `provenance`, `external_history_rounds[]`, `lot_ids[]`, `notes`, `card_path`) |
| `lots` | `Lot[]` | Массив **всех** лотов из `registry/lots/`, отсортированный по `lot_id` |

### Поля элемента `lots[]`

| Поле | Тип | Описание |
|---|---|---|
| `lot_id`, `vin`, `line`, `platform` | `string` | Идентификаторы лота (`0-*` IAAI / `1-*` Copart) и связь с `vehicles[lot.vin]` |
| `url` | `string \| null` | Прямая ссылка на лот в `bid.cars` |
| `iaai_item_id`, `card_path` | `string \| null` | Проекция внутреннего Item ID IAAI (`history.iaai_item_id`) и относительный путь карточки в репо |
| `first_seen_at`, `last_seen_at`, `first_snapshot` | `string \| null` | Временные метки выдачи `bid.cars` |
| `auction_state`, `decision`, `decision_reason`, `decision_at` | `string \| null` | Текущие статусы лота (см. [LOTS.md](../LOTS.md) §3) |
| `v_limit_usd`, `counteroffer_usd` | `number \| null` | Лимит ставки владельца и сумма встречного предложения (USD) |
| `board_bucket` | `string` | Каноническая секция доски: `"bidding" \| "watching" \| "new" \| "won" \| "sold" \| "delisted" \| "rejected" \| "hidden_out_of_criteria"` |
| `matched_active_searches`, `matches_active_search`, `out_of_criteria_reasons`, `search_suspended` | `array / bool` | Результат динамической оценки критериев активных поисков |
| `sibling_lot_ids` | `string[]` | Другие `lot_id` того же `VIN` (признак `relist`) |
| `effective` | `object` | Объединённые актуальные показатели (`history` приоритетнее `listing`): `current_bid_usd`, `seller_reserve_usd`, `buy_now_usd`, `sale_type`, `live_at_gmt`, `timed_at_gmt` |
| `signals` | `string[]` | Машиночитаемые коды сигналов: `counteroffer`, `bidding_refused`, `bidding_not_sold`, `search_suspended`, `out_of_criteria`, `relist`, `likely_insurance`, `no_export`, `check_2020_mfg`, `excise_over_6y`, `no_keys`, `srs_check` |
| `listing` | `object` | Полный блок `listing` из YAML frontmatter карточки (данные `bid.cars`, включая `open_questions[]` слоя мониторинга; миниатюры вынесены в `media`) |
| `media` | `object \| null` | Выделенный медиа-слой миниатюр (`thumb_url` — чистый URL первоисточника `vis.iaai.com`/`cs.copart.com`, URL `vinscan.ge/api/img` или локальный WebP fallback `thumbs/<lot_id>.webp`; `thumb_fallback_url`, `source`, `resolved_at`) |
| `history` | `object \| null` | Полный блок `history` (включая `iaai_item_id`, `rounds[]`, `unresolved_conflicts[]`, `coverage` и **`sources[]`** — массив `[{ id, name, url }]` строго подтверждённых `Data found` источников, см. [LOTS.md](../LOTS.md) §2.2) |
| `desire` | `object \| null` | Производная проекция оси `D` (вычисляется детерминированно из паспорта `vehicle` + `listing.mileage_k` + `rules/scoring.yaml`; `null` для подтверждённых нецелевых комплектаций) |
| `repair`, `value` | `object \| null` | Полные хранимые блоки независимых осей `R` и `V` из YAML frontmatter |
| `open_questions` | `string[]` | Объединённый плоский список вопросов карточки (проекция `warnings_by_domain.passport + listing + staleness`; конфликты `history` и стоп-факторы `repair` выводятся в своих карточках) |
| `warnings_by_domain` | `object` | Доменная разбивка предупреждений и вопросов: `{ passport[], listing[], history[], repair[], staleness[] }` |
| `notes` | `string \| null` | Содержимое ручного блока `## Заметки` (если есть) |

---

## 3. Запись `decision`: вызов `apply_decision.yml` (`workflow_dispatch`)

Фронтенд **никогда не правит `.md`-файлы напрямую** — он вызывает GitHub Actions workflow [`.github/workflows/apply_decision.yml`](../.github/workflows/apply_decision.yml), который атомарно валидирует и применяет изменения через `tools/registry.py apply-batch`, прогоняет `tools/registry.py audit`, коммитит `registry/` + `BOARD.md` в `main` и сразу пересобирает GitHub Pages.

### 3.1. Запрос к GitHub REST API

```http
POST https://api.github.com/repos/AmberFoundry/auctioneer/actions/workflows/apply_decision.yml/dispatches
Authorization: Bearer <FINE_GRAINED_PAT>
Accept: application/vnd.github+json
X-GitHub-Api-Version: 2022-11-28
Content-Type: application/json

{
  "ref": "main",
  "inputs": {
    "decisions_json": "[{\"lot_id\":\"0-46141803\",\"decision\":\"bidding\",\"v_limit_usd\":14650,\"reason\":\"Играем до b15\"}]"
  }
}
```

Успешный запуск возвращает **`HTTP 204 No Content`**.

### 3.2. Формат `decisions_json` (строка с JSON-объектом или массивом до 100 элементов)

Каждый объект поддерживает строго этот набор ключей (неизвестные ключи отклоняются):

| Ключ | Тип | Обязателен | Правила |
|---|---|---|---|
| `lot_id` | `string` | **Да** | Номер лота `0-*` / `1-*` (существующий в `registry/lots/`) |
| `decision` | `string` | Нет* | `"new" \| "watching" \| "bidding" \| "rejected"` |
| `auction_state` | `string` | Нет* | Одно из 9 значений `rules.public_auction_states ∪ rules.participant_auction_states` |
| `reason` | `string \| null` | Нет* | Комментарий; `""` или `null` очищает `decision_reason` |
| `v_limit_usd` *(или `v_limit`)* | `number \| null` | Нет* | Целое ≥ 0; `0` или `null` очищает `v_limit_usd` |
| `counteroffer_usd` *(или `counteroffer`)* | `number \| null` | Нет* | Целое ≥ 0; `0` или `null` очищает `counteroffer_usd` |
| `force` | `boolean` | Нет | По умолчанию `false`; отключает только проверку `allowed_decision_transitions` (НЕ отключает инвариант участнических статусов) |

*\*В каждом объекте должно быть указано хотя бы одно изменяемое поле помимо `lot_id`. Валидация всей пачки атомарна: при ошибке в любом элементе ни один файл в репозитории не изменяется.*

### 3.3. Обязательные инварианты валидации в UI (зеркало [LOTS.md](../LOTS.md) §3)

1. Переходы `decision` проверяются по `data.rules.allowed_decision_transitions` (в частности, **`bidding → new` запрещён**).
2. **`counteroffer`, `refused`, `won` допустимы ТОЛЬКО при `decision: "bidding"`** (`won` — это `auction_state`, не `decision`!).
3. **Выход из `bidding` после `counteroffer` / `refused`:** если текущий `lot.auction_state` находится в `data.rules.participant_auction_states`, при переводе `decision` в `"watching"` или `"rejected"` UI **обязан** передать в payload также публичный `auction_state` (обычно `"not_sold"`, `"sold"` или `"upcoming"`).
4. **Инвариант `counteroffer_usd`:** ненулевая сумма `counteroffer_usd` допускается **только** при `decision: "bidding"` и `auction_state: "counteroffer"` (иначе `apply-batch` и `audit` вернут ошибку); при уходе с `auction_state: "counteroffer"` на другой статус `counteroffer_usd` автоматически обнуляется бэкендом.

### 3.4. Отслеживание завершения и обновление данных

После получения `HTTP 204` на `dispatches`:
1. Запомнить `prevSha = data.commit_sha` и `dispatchedAt = Date.now()`.
2. Опрашивать каждые 3–5 сек (до ~90 сек):
   - статус запуска (если токен имеет `Actions: read`):
     `GET https://api.github.com/repos/AmberFoundry/auctioneer/actions/workflows/apply_decision.yml/runs?event=workflow_dispatch&per_page=3`
     → найти run с `created_at >= dispatchedAt - 15s`; при `status === "completed"` проверить `conclusion === "success"` (при `"failure"` показать ссылку `html_url` на лог ошибки);
   - свежесть витрины:
     `GET ./data.json?t=<now>` с `cache: "no-store"` → как только `newData.commit_sha !== prevSha`, заменить состояние UI на `newData`.

---

## 4. Требования безопасности (публичный репозиторий)

1. **Fine-grained PAT:** пользователь создаёт токен под своим аккаунтом (`martyszewski`) с областью **Only select repositories → `AmberFoundry/auctioneer`** и единственным правом **`Actions: Read and write`** (без `Contents`, `Issues`, `Pull requests`).
2. **Хранение токена в UI:** ввод через `<input type="password">`, хранение **только** в `localStorage` браузера (например, ключ `auctioneer_gh_pat`), кнопка «Удалить токен», никогда не передавать токен в URL/hash/query и не выводить в `console.log`.
3. **Read-only без токена:** если токен не задан, доска полноценно работает в режиме просмотра, а элементы редактирования в карточке лота не отображаются. Токен вводится и удаляется только на странице настроек (`docs/settings.html`, вход с доски). Если GitHub отклонил токен при сохранении (`401`, `403`, `404`), UI показывает ошибку со ссылкой на настройки.
4. **Защита на стороне Actions:** `apply_decision.yml` дополнительно ограничен проверкой `if: github.actor == 'martyszewski'`, принимает `decisions_json` строго через `env:` (без подстановки в shell) и работает под `concurrency: auctioneer-main-write`.

---

## 5. Правила коммитов при переносе UI в `docs/`

- Все изменения фронтенда коммитятся прямо в `main` (без веток и PR — см. [AGENTS.md](../AGENTS.md)).
- Не изменять `rules/`, `searches/`, `registry/`, `tools/` без отдельного согласования.
- При первом коммите UI в `docs/` добавить краткую запись в [CHANGELOG.md](../CHANGELOG.md).
