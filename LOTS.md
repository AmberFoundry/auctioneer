# Карточки автомобилей, лотов и управление состояниями (Agent Runbook)

Регламент структуры SSOT-карточки автомобиля (`registry/vehicles/<line>/<VIN>.md`), SSOT-карточки лота (`registry/lots/<line>/<lot_id>.md`), жизненного цикла лота и безошибочного перевода лотов между состояниями через CLI [`tools/registry.py`](tools/registry.py).

- Управляющий контур поисков (гипотез) описан отдельно в [SEARCH.md](SEARCH.md).
- Границы полномочий и правила коммитов в `main` — в [AGENTS.md](AGENTS.md).

---

## 1. Главный принцип: `VIN` статичен, состояния живут только у лота

- **`registry/vehicles/<line>/<VIN>.md`** — статичный паспорт автомобиля. У `VIN` **нет** ни `decision`, ни `auction_state`, и переводить `VIN` между статусами нельзя.
- **`registry/lots/<line>/<lot_id>.md`** — конкретное выставление на площадке (IAAI `0-*` / Copart `1-*`). Все решения владельца и статусы торгов принадлежат именно лоту.
- Если тот же автомобиль (`VIN`) повторно выставлен на аукцион под новым `lot_id`, создаётся **новая** карточка лота (`decision: new`, `auction_state: upcoming`); старый лот остаётся в реестре как история и не перезаписывается.
- **Никогда не редактируйте YAML-фронтматтер карточек лотов руками** для смены статусов — всегда используйте `tools/registry.py decide`. CLI сам проверяет переходы и инварианты, обновляет `decision_at` и синхронизирует таблицу лотов в карточке `VIN` (веб-доска `docs/` обновляется из JSON-проекции, см. [BOARD.md](BOARD.md)).

### 1.1. Паспорт автомобиля (`registry/vehicles/<line>/<VIN>.md`)

Карточка автомобиля — постоянный SSOT-паспорт (шаблон [`templates/vehicle_card.md`](templates/vehicle_card.md), формальная схема [`schemas/vehicle.schema.json`](schemas/vehicle.schema.json)). Создаётся один раз при первом появлении `VIN` и остаётся в реестре навсегда.

| Поле YAML (`schema_version: 3`) | Назначение | Кто пишет / гейткипер |
|---|---|---|
| `schema_version`, `entity`, `vin`, `line` | `3`, `"vehicle"`, 17-значный `VIN` (верхний регистр), слаг линейки | Ядро `registry.py` / `MONITOR` (иммутабельно после создания) |
| `vehicle.make`, `vehicle.model`, `vehicle.year`, `vehicle.first_seen_at` | Марка, модель, модельный год (`2000..2035`) и дата первого появления (UTC) | `MONITOR` при создании |
| `vehicle.trim`, `vehicle.engine`, `vehicle.body`, `vehicle.drive` | Комплектация, двигатель, кузов и привод | Только через `apply_vehicle_facts` (`MONITOR` / `TRIAGE` / `SCORING` / `owner`) |
| `vehicle.manufacture_year`, `vehicle.manufacture_date_raw` | Фактический год выпуска (`[year - 2, year]`) и сырая дата с шильдика двери (`11/20`, `04/21`; при наличии обоих сверяются) | Только через `apply_vehicle_facts` (`door_sticker` / `window_sticker` / `owner`) |
| `vehicle.confirmed_packages[]`, `vehicle.window_sticker_source` | Подтверждённые опциональные пакеты (allowlist из `rules/scoring.yaml`; монотонный union, замена только `--replace-packages` у `owner`) и источник наклейки | Только через `apply_vehicle_facts` (`window_sticker` / `owner`) |
| `provenance` | Происхождение подтверждённых фактов по ключам `trim`, `manufacture_year`, `engine`, `body`, `drive`, `confirmed_packages`; запись: `{ source, actor, lot_id, verified_at, evidence }` (`manufacture_date_raw` привязан к `manufacture_year`, `window_sticker_source` — к `confirmed_packages`) | Автоматически обновляется гейткипером `apply_vehicle_facts` |
| `external_history_rounds[]` | Архивные раунды торгов этого `VIN` по другим `lot_id`, для которых нет собственной карточки в `registry/lots/` | **Только `HISTORY`** (`tools/history.py publish`) |

### 1.2. Иерархия источников `provenance` и правила `apply_vehicle_facts`

Любые изменения мутабельных полей паспорта проходят через единственный fail-closed гейткипер `tools/registry.py:apply_vehicle_facts` (атомарная валидация до записи):

| Ранг | `source` | Разрешённые `actor` | Разрешённые поля `vehicle.*` | `evidence` |
|---:|---|---|---|---|
| `10` | `vin_rules_low` | `monitor` | `trim`, `engine`, `body`, `drive` | опционально |
| `20` | `vpic` | `monitor` | `trim`, `engine`, `body`, `drive` | опционально |
| `30` | `vin_rules_medium` | `monitor` | `trim`, `engine`, `body`, `drive` | опционально |
| `40` | `vin_rules_high` | `monitor` | `trim`, `engine`, `body`, `drive` | опционально |
| `50` | `triage_visual` | `triage`, `scoring` | `trim`, `engine`, `body`, `drive` | **обязательно** |
| `60` | `door_sticker` | `triage`, `scoring` | `trim`, `engine`, `body`, `drive`, `manufacture_year`, `manufacture_date_raw` | **обязательно** |
| `70` | `window_sticker` | `scoring` | все поля паспорта (включая `confirmed_packages`, `window_sticker_source`) | **обязательно** |
| `80` | `owner` | `owner` (`vehicle-set`) | все поля паспорта (включая `--replace-packages`) | опционально |

**Ключевые инварианты паспорта (проверяются в `apply_vehicle_facts` и `tools/registry.py audit`):**
1. **Монотонность:** источник более низкого ранга никогда не перезаписывает факт более высокого ранга (повторный прогон `MONITOR` не может затереть результат `TRIAGE`, `window_sticker` или `owner`).
2. **Конфликт на равном ранге:** для `owner` (80) перезапись разрешена всегда; на рангах `50–70` требуется явное разрешение `allow_same_rank_overwrite` (`--force`), кроме монотонного расширения `confirmed_packages`; на автоматических рангах `10–40` сохраняется прежнее непустое значение с предупреждением.
3. **Запрет `unknown` на высоких рангах и валидация доменов:** ранги `50–70` не могут подтверждать значение `"unknown"` и обязаны передавать непустой `evidence`; `trim` нормализуется по `rules/<line>.yaml`, `confirmed_packages` сверяется с `rules/scoring.yaml`, а `manufacture_year` проверяется на `[year - 2, year]` и согласие с `manufacture_date_raw`.
4. **Каскадный перерендер:** после изменения паспорта ядро перерендеривает все связанные карточки лотов этого `VIN` (`rerender_lots_for_vin`) — производные `DESIRE (D)`, паспортные предупреждения (`unknown_vin`, тройной акциз `2020`), предупреждения об устаревании `staleness` для `REPAIR`/`VALUE` и деактивация нецелевых `new`-лотов обновляются автоматически.

### 1.3. Разделы Markdown-тела карточки автомобиля

`tools/registry.py:render_vehicle_card` автоматически рендерит тело карточки в фиксированном порядке:
1. Заголовок `# <year> <make> <model> <trim_display> — <VIN>`.
2. `## Паспорт` (таблица полей `vehicle.*` и строка `Подтверждения (provenance)` с `evidence` для `trim`, `manufacture_year`, `confirmed_packages`).
3. `## Лоты` (`<!-- auto:vehicle-lots:start/end -->` — сводная таблица всех карточек лотов этого `VIN` из `registry/lots/`, синхронизируется автоматически и командой `tools/registry.py sync-vehicles`).
4. `## Архивная история (внешние лоты)` *(выводится, если `external_history_rounds` не пуст)*.
5. `## Заметки` *(опционально)* — единственный ручной блок, сохраняемый без изменений при пересборке карточки.

---

## 2. Структура карточки лота (`registry/lots/<line>/<lot_id>.md`)

Каждая карточка лота — Markdown-файл с машиночитаемым **YAML frontmatter** (SSOT) и **автогенерируемым телом** (`tools/registry.py:render_lot_card`). При любом перерендере CLI сохраняет только пользовательский раздел `## Заметки` в конце файла; все остальные блоки пересобираются из frontmatter.

### 2.1. Корневые поля YAML frontmatter (`schema_version: 3`, Single Writer)

| Поле | Назначение | Единственный писатель / гейткипер |
|---|---|---|
| `schema_version`, `entity` | `3`, `"lot"` (формальные схемы: [`schemas/lot.schema.json`](schemas/lot.schema.json), [`schemas/vehicle.schema.json`](schemas/vehicle.schema.json)) | Ядро `registry.py` |
| `lot_id`, `vin`, `line` | Номер лота (`0-*` IAAI / `1-*` Copart), 17-значный `VIN` (связь с `registry/vehicles/<line>/<VIN>.md`), слаг линейки | `MONITOR` (иммутабельно после создания) |
| `platform`, `url` | Площадка (`IAAI` / `Copart`) и прямая ссылка на лот в **`bid.cars`** | `MONITOR` |
| `first_seen_at`, `last_seen_at`, `first_snapshot` | Время первого/последнего появления в выдаче `bid.cars` (UTC) и путь к первому снапшоту | `MONITOR` |
| `auction_state` | Состояние торгов (6 публичных / 3 участнических; см. раздел 3.2) | Гейткиперы `registry.py` (`apply_public_auction_state` для `MONITOR`/`HISTORY`; `apply_owner_decision` для владельца) |
| `decision`, `decision_reason`, `decision_at` | Решение владельца (`new \| watching \| bidding \| rejected`), комментарий и время изменения | **Только владелец** (`decide` / `apply-batch`) |
| `v_limit_usd` | Верхний лимит ставки владельца на аукционе (USD) | **Только владелец** (`decide` / `apply-batch`) |
| `counteroffer_usd` | Сумма встречного предложения страховой (USD; допускается только при `bidding` + `counteroffer`) | **Только владелец** (`decide` / `apply-batch`; автосброс в `null` ядром `apply_public_auction_state` при новом будущем раунде) |
| `listing` | Срез фактов с выдачи и страницы лота `bid.cars`: `mileage_k`, `mileage_conf`, `odometer_status`, `seller`, `seller_approved`, `seller_status`, `sale_doc`, `export_ok`, `location`, `damage`, `secondary_damage`, `secondary_checked`, `vehicle_status`, `airbags`, `keys`, `est_min_usd`, `est_max_usd`, `auction_start_gmt`, `current_bid_usd`, `buy_now_usd`, **`open_questions[]`** *(только вопросы слоя выдачи)* | **Только `MONITOR`** |
| `media` | Выделенный медиа-слой миниатюр (`null` до резолва): `thumb_url`, `thumb_fallback_url`, `source`, `resolved_at` | **Только `THUMBS`** (`tools/thumbs.py`) |
| `history` | Блок аукционной истории (`null` до первой проверки `HISTORY`; включая **`iaai_item_id`**, `rounds[]`, `sources[]`, `unresolved_conflicts[]`, `coverage`; см. раздел 2.2) | **Только `HISTORY`** |
| `repair` | Ось `R` ([REPAIR.md](REPAIR.md)): `evaluated`, `r_raw`, `r_display`, `r_min`, `r_max`, `provisional`, `gates[]`, `dashboard`, `body_map`, `scores`, `blocking_issues[]`, `evaluated_at` | **Только `REPAIR`** (`tools/scoring.py`) |
| `value` | Ось `V` ([VALUE.md](VALUE.md)): `status`, `live_prices`, `fees_at_ref_bid`, `logistics`, `customs`, `landed_before_repair_usd`, `effective_market_value_usd`, `target_all_in_usd`, `scenarios`, `b_max`, `evaluated_at` | **Только `VALUE`** (`tools/scoring.py`) |

> **Производные проекции (не хранятся в YAML лота):** ось **`DESIRE` (`D`)** и объединённый список **`open_questions`** (включая паспортные предупреждения `unknown_vin` / `manufacture_year: 2020 (+~$2 300)` и предупреждения об устаревании `staleness`) вычисляются детерминированно ядром [`tools/registry.py`](tools/registry.py) (`compute_lot_desire`, `collect_lot_warnings`) при рендере Markdown-карточки и JSON-проекции доски (`docs/data.json`, см. [BOARD.md](BOARD.md)).

### 2.2. Блок `history` и раздел источников (`history.sources[]`)

После запуска [HISTORY.md](HISTORY.md) (`tools/history.py publish`) блок `history` содержит:

- метаданные и текущее состояние: `iaai_item_id` (внутренний Salvage/Item ID IAAI для прямой ссылки `vehicledetail/{id}~US`, проецируется в `lot.iaai_item_id` в `docs/data.json`), `last_checked_at`, `sold_confirmed`, `latest_status`, `sale_type`, `seller_reserve_usd`, `last_known_seller_reserve`, `current_resolved` (`current_bid_usd`, `buy_now_usd`, `seller_reserve_usd`, `sale_type`, `timed_at_gmt`, `live_at_gmt`, `rounds_count`), `unresolved_conflicts[]`;
- `rounds[]` — раунды торгов, относящиеся к этому `lot_id` (раунды других/архивных `lot_id` этого VIN складываются в `external_history_rounds[]` карточки `VIN`);
- **`sources[]`** — чистый отсортированный список **подтверждённых источников истории с прямыми ссылками** (готов для рендера кликабельными чипсами в UI):

```yaml
history:
  ...
  sources:
    - id: iaai
      name: IAA / IAAI
      url: https://www.iaai.com/vehicledetail/46641536~US
    - id: vinscan
      name: VinScan.ge
      url: https://vinscan.ge/vin/WA1EAAFY0P2166632
    - id: finalbid
      name: FinalBid
      url: https://finalbid.vin/en/audi/q5/2023/46141803-WA1EAAFY0P2166632
    - id: bid_rider
      name: Bid Rider
      url: https://bid-rider.com/en/vin/WA1EAAFY0P2166632
  coverage:
    bid_rider: Data found
    finalbid: Data found
    iaai: Data found
    vinscan: Data found
```

**Правила наполнения `history.sources[]` (проверяются в `tools/history.py` и `tools/registry.py audit`):**
1. **Строго `Data found` + конкретный URL страницы VIN/лота:** в `history.sources[]` попадают только те источники, где страница VIN/лота реально найдена и есть конкретная ссылка (никогда не записывается корневой домен `base_url` или `search_url`).
2. **Никаких пустых и недоступных источников:** если у источника статус **`No records`** (например, в FinalBid страницы этого VIN не было) или **`Unavailable (*)`** (например, блокировка/DNS у Stat.vin), этот источник **не добавляется** в `history.sources[]` и не выводится в теле карточки.
3. **Удаление исчезнувших страниц и сохранение при частичных перепроверках:** если при повторной проверке источник вернул `No records`, он удаляется из `history.sources[]`; если перепроверка опрашивала только часть источников, ранее подтверждённые ссылки остальных сохраняются.
4. **Порядок и связь с `bid.cars`:** элементы отсортированы в каноническом порядке [rules/history_sources.yaml](rules/history_sources.yaml) (первоисточник `IAA / IAAI` или `Copart` → основные агрегаторы → архивы → `Bid Rider`). Ссылка на `bid.cars` всегда лежит в корневом поле `url` карточки (и дублируется в `history.sources[]` только если `bidcars` отдельно опрашивался при сборе истории).
5. **Техническое поле `history.coverage`:** хранит диагностический статус всех опрошенных источников (`Data found` / `No records` / `Unavailable (*)`) для метрик и агентов `HISTORY`; для отображения ссылок-чипсов в UI и теле карточки используется именно `history.sources[]`.

### 2.3. Разделы Markdown-тела карточки

`tools/registry.py` автоматически рендерит тело карточки в фиксированном порядке:
1. Заголовок `# <year> <make> <model> <trim> — Лот <lot_id>`, ссылка на карточку `VIN` и на `bid.cars` (+ баннер `relist`, если у этого `VIN` есть другие лоты).
2. `## Статус и решение` (`auction_state`, `decision`, `v_limit_usd`, даты выдачи).
3. `## Выставление (bid.cars)` (таблица полей `listing`).
4. `## История торгов (HISTORY.md)` (если `history != null`): актуальные ставки/резерв/даты, таблица раундов и кликабельная строка источников из `history.sources[]`:
   > `**Источники истории:** [IAA / IAAI](...) · [VinScan.ge](...) · [FinalBid](...) · [Bid Rider](...)`
5. `## Оценка DESIRE (D)` *(производная проекция)*, `## Оценка REPAIR (R)`, `## Оценка VALUE (V, Грузия)` (выводятся для доступных/рассчитанных осей).
6. `## Открытые вопросы` (доменная агрегация ядра `collect_lot_warnings`: паспорт `passport`, выдача `listing.open_questions`, конфликты `history.unresolved_conflicts`, стоп-факторы `repair.blocking_issues` и предупреждения об устаревании `staleness`).
7. `## Заметки` *(опционально)* — единственный ручной блок, сохраняемый без изменений при пересборке карточки.

---

## 3. Две независимые оси состояния лота

Состояние каждого лота описывается парой независимых полей: **`decision`** (решение владельца) и **`auction_state`** (факт торгов).

### 3.1. `decision` — решение владельца

Меняется **только по прямому указанию владельца**. Агенты `MONITOR`, `HISTORY`, `DESIRE`, `REPAIR`, `VALUE` никогда не меняют `decision` самовольно.

| Значение | Смысл |
|---|---|
| **`new`** | Автоматически найден мониторингом; владелец ещё не разбирал |
| **`watching`** | Отобран владельцем в наблюдение; готовим `HISTORY` / `REPAIR` / `VALUE` |
| **`bidding`** | Владелец участвует в торгах (или уже выиграл лот с `auction_state: won`) |
| **`rejected`** | Лот отклонён владельцем; исключён из плановых проверок по умолчанию |

*(Канонические правила распределения по корзинам `board_bucket` на доске описаны в [BOARD.md](BOARD.md).)*

#### Карта допустимых переходов `decision` (`ALLOWED_DECISION_TRANSITIONS`)

```text
new      ──► watching | bidding | rejected
watching ──► bidding  | rejected | new
bidding  ──► watching | rejected          (переход bidding -> new запрещён!)
rejected ──► watching | bidding | new
```

- **Основания для возврата `bidding → watching | rejected`:**
  - проиграли торги (не дотянули по ставке);
  - страховая отказала в продаже (`refused` / `not_sold`) или не сошлись по `counteroffer`;
  - передумали участвовать до начала торгов.
- **Выигранный лот НЕ переводится из `bidding`:** у `decision` нет значения `won`. Победа фиксируется парой `decision: bidding` + `auction_state: won`.
- Переход `bidding → new` заблокирован защитой CLI (переопределение `--force` допустимо только при явном указании владельца, например при исправлении ошибки ввода).

### 3.2. `auction_state` — состояние торгов

Разделён на **публичный** и **участнический** уровни:

| Уровень | Значение | Смысл | Кто обновляет |
|---|---|---|---|
| Публичный | **`upcoming`** | Торги предстоят (дата назначена или ожидается) | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`live`** | Торги идут прямо сейчас | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`pending_result`** | Торги прошли, итог не подтверждён (`On Approval` / `Result Pending`) | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`not_sold`** | Раунд завершился без продажи (и мы не участвовали / вышли из торгов) | `HISTORY` / CLI |
| Публичный | **`sold`** | Подтверждённая продажа другому покупателю (или без нашего участия) | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`delisted`** | Подтверждённое снятие лота с торгов / отмена выставления (`Delisted` / `Canceled` / `Withdrawn`; финальный статус, пока не открыт подтверждённый новый будущий раунд) | `HISTORY` / CLI |
| Участнический | **`counteroffer`** | Страховая прислала встречное предложение по цене (`counteroffer_usd`) | **Только владелец** через `decide` |
| Участнический | **`refused`** | Страховая отказала / выставила жёсткое «take it or leave it», мы не сошлись | **Только владелец** через `decide` |
| Участнический | **`won`** | Мы выиграли лот (финальное состояние) | **Только владелец** через `decide` |

### 3.3. Жёсткие инварианты (проверяются в `decide` и `audit`)

1. **Участнические статусы (`counteroffer`, `refused`, `won`) допустимы ТОЛЬКО при `decision: bidding`.**
   - Попытка поставить `--auction-state counteroffer|refused|won` лоту с `decision != bidding` завершится ошибкой (нужно в той же команде передать `--decision bidding`, если лот ещё не в `bidding`).
   - **Частая ошибка агентов при выходе из `bidding`:** если у лота сейчас `decision: bidding` и `auction_state: counteroffer` (или `refused`), команда с одним `--decision watching` или `--decision rejected` **упадёт с ошибкой валидации**, потому что `counteroffer`/`refused` останутся на лоте вне `bidding`. При выходе из `bidding` **обязательно** передайте публичный `--auction-state` (обычно `not_sold`, либо `upcoming`, если лот уже перевыставлен на новую дату, либо `sold`, если ушёл другому покупателю).
2. **Защита от затирания:** `MONITOR` и `HISTORY` никогда не перезаписывают `won`, `counteroffer` или `refused` менее точными публичными статусами (`sold`, `pending_result`, `not_sold`, `delisted`) в рамках того же раунда, а финальный статус `delisted` не откатывается отстающими сигналами (переход `delisted → upcoming | live` допускается только при подтверждённом новом будущем раунде на том же `lot_id`).
3. **Инвариант и автоочистка `counteroffer_usd`:** ненулевая сумма `counteroffer_usd` допускается **только** при паре `decision: bidding` + `auction_state: counteroffer` (попытка задать `--counteroffer` в другом статусе отклоняется `decide`, `apply-batch` и `audit`); при смене `--auction-state` с `counteroffer` на любой другой статус (или при открытии новой будущей даты торгов через единый гейткипер `apply_public_auction_state` в `MONITOR`/`HISTORY`) CLI автоматически сбрасывает `counteroffer_usd` в `null`.

---

## 4. Справочник CLI `tools/registry.py decide`

```bash
python3 tools/registry.py decide \
  --lot <lot_id>[,<lot_id2>...] \
  [--decision new|watching|bidding|rejected] \
  [--auction-state upcoming|live|pending_result|not_sold|sold|delisted|counteroffer|refused|won] \
  [--reason "Текст причины или комментария"] \
  [--v-limit <USD>] \
  [--counteroffer <USD>] \
  [--force] \
  [--out /tmp/decide_report.json]
```

*(На Windows, если `python3` не в `PATH`, используйте `python` или путь к установленному интерпретатору Python 3.)*

| Флаг | Назначение и нюансы |
|---|---|
| `--lot` | **Обязателен.** Номер лота (`0-XXXXXXXX` или `1-XXXXXXXX`), **не VIN**. Можно передать несколько через запятую или пробел в кавычках: `--lot "0-46141803,1-75017176"`. |
| `--decision` | Новое решение владельца (`new \| watching \| bidding \| rejected`). Если не передан — сохраняется текущее. |
| `--auction-state` | Новый статус торгов. Если не передан — сохраняется текущий (но см. инвариант 3.3 при выходе из `bidding`!). |
| `--reason` | Причина решения или заметка к событию (`decision_reason`). Передача пустой строки `--reason ""` очищает поле (`null`). |
| `--v-limit` | Верхний предел ставки владельца в USD (`v_limit_usd`, округляется до целого). Передача `--v-limit 0` очищает поле (`null`). |
| `--counteroffer` | Сумма встречного предложения страховой в USD (`counteroffer_usd`). Используется вместе с `--auction-state counteroffer`. Передача `--counteroffer 0` очищает поле. |
| `--force` | Отключает проверку `ALLOWED_DECISION_TRANSITIONS` (например, для `bidding → new`). **Не отключает** инвариант участнических статусов. Использовать только по явному указанию владельца. |
| `--out` | Опциональный путь сохранения JSON-отчёта (`modified_files`, `commit_subject`, `commit_body`) для публикации в `main` через `tools/git_sync.py publish --zone core --from-report` (см. [GIT.md](GIT.md)). |

Что делает команда автоматически:
1. Валидирует существование лота, допустимость перехода `decision` и инвариант `auction_state`.
2. Обновляет `registry/lots/<line>/<lot_id>.md` (включая `decision_at` в UTC).
3. Синхронизирует сводную таблицу лотов в `registry/vehicles/<line>/<VIN>.md`.
4. Возвращает в JSON точный список `modified_files`, `commit_subject` и `commit_body` для компонента `GIT` ([GIT.md](GIT.md)).

### Ручная правка паспорта автомобиля владельцем (`vehicle-set`)

Если владельцу нужно напрямую скорректировать паспорт `registry/vehicles/<line>/<VIN>.md` с наивысшим приоритетом (`owner`, ранг `80`, перекрывает `vin_rules` / `vpic` / `triage_visual` / `door_sticker` / `window_sticker`):

```bash
python3 tools/registry.py vehicle-set \
  --vin <17-char-VIN> \
  [--trim "Premium Plus"] \
  [--mfg-year 2021] \
  [--mfg-date "04/21"] \
  [--packages "convenience,panoramic_sunroof"] [--replace-packages] \
  [--sticker-source "Monroney PDF"] \
  [--evidence "Причина / ссылка на документ"] \
  [--out /tmp/vehicle_set_report.json]
```

Команда валидирует значения по `rules/<line>.yaml` и `rules/scoring.yaml`, обновляет корневой блок `provenance` карточки `VIN`, перерендеривает все связанные карточки лотов этого VIN и возвращает `modified_files` / `commit_subject` / `commit_body` для `tools/git_sync.py publish --zone core --from-report` ([GIT.md](GIT.md)).

### Формат пачки `decisions_json` (`apply-batch` и `apply_decision.yml`)

Команда `python3 tools/registry.py apply-batch (--file <path> | --env-var <VAR> | --stdin) [--out <report.json>]` принимает JSON-объект либо JSON-массив до 100 объектов. Этот же формат используется входом `decisions_json` workflow [`.github/workflows/apply_decision.yml`](.github/workflows/apply_decision.yml) (контракт UI — в [`docs/CONTRACT.md`](docs/CONTRACT.md) §3).

Каждый объект поддерживает строго следующий набор ключей (`BATCH_ALLOWED_KEYS`, неизвестные ключи отклоняются):

| Ключ | Тип | Обязателен | Правила |
|---|---|---|---|
| `lot_id` | `string` | **Да** | Номер лота `0-*` / `1-*` (существующий в `registry/lots/`) |
| `decision` | `string` | Нет* | `"new" \| "watching" \| "bidding" \| "rejected"` |
| `auction_state` | `string` | Нет* | Одно из 9 значений `PUBLIC_AUCTION_STATES ∪ PARTICIPANT_AUCTION_STATES` |
| `reason` | `string \| null` | Нет* | Комментарий; `""` или `null` очищает `decision_reason` |
| `v_limit_usd` *(или `v_limit`)* | `number \| null` | Нет* | Целое ≥ 0; `0` или `null` очищает `v_limit_usd` |
| `counteroffer_usd` *(или `counteroffer`)* | `number \| null` | Нет* | Целое ≥ 0; `0` или `null` очищает `counteroffer_usd` |
| `force` | `boolean` | Нет | По умолчанию `false`; отключает только проверку `ALLOWED_DECISION_TRANSITIONS` (НЕ отключает инвариант участнических статусов) |

*\*В каждом объекте должно быть указано хотя бы одно изменяемое поле помимо `lot_id`. Валидация всей пачки атомарна: при ошибке в любом элементе ни один файл в репозитории не изменяется.*

### Синхронизация обратных таблиц `## Лоты` (`sync-vehicles`)

Для пересборки автогенерируемых таблиц `## Лоты` во всех `registry/vehicles/` по фактическому состоянию `registry/lots/`:

```bash
python3 tools/registry.py sync-vehicles [--out /tmp/sync_vehicles.json]
```

---

## 5. Типовые сценарии (команды-рецепты)

Ниже — готовые команды для всех типовых указаний владельца. Замените `<lot_id>` и значения аргументов на фактические из запроса.

### Взять лот в наблюдение (`new → watching`)
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision watching
```

### Отклонить один или несколько лотов (`* → rejected`)
```bash
python3 tools/registry.py decide --lot 1-80646336 --decision rejected --reason "Высокий риск ремонта / не подходит"
# Пакетно:
python3 tools/registry.py decide --lot "1-75017176,1-75741866" --decision rejected --reason "Высокий пробег и слабая комплектация"
```

### Вернуть отклонённый лот обратно (`rejected → watching` или `new`)
```bash
python3 tools/registry.py decide --lot 1-80646336 --decision watching --reason "Пересмотрели после снижения резерва"
```

### Пойти в торги и задать лимит ставки (`watching → bidding`)
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --v-limit 14650 --reason "Играем до b15"
```

### Обновить лимит ставки без смены статуса
```bash
python3 tools/registry.py decide --lot 0-46141803 --v-limit 15000
```

### Зафиксировать встречное предложение страховой (`counteroffer`)
*(Получает сигнал `counteroffer` в JSON-проекции доски и поднимается в верх секции «В торгах» на веб-доске `docs/`.)*
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --auction-state counteroffer --counteroffer 15500 --reason "Страховая просит $15,500 после нашей ставки $14,650"
```

### Зафиксировать отказ страховой (`refused`)
*(Оставляем в `bidding`, пока владелец решает — ждать следующий раунд или закрыть лот.)*
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --auction-state refused --reason "Страховая отклонила $14,650, take it or leave it $16,000"
```

### Зафиксировать победу на торгах (`won`)
*(Финальное состояние: `decision` остаётся `bidding`, `auction_state` становится `won`, `counteroffer_usd` обнуляется.)*
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --auction-state won --reason "Выиграли за $14,400"
```

### Выйти из торгов после проигрыша / отказа / `counteroffer` (`bidding → watching | rejected`)
**Обязательно указать публичный `--auction-state`**, если лот был в `counteroffer` или `refused`:
```bash
# Не отдали на этом раунде, но продолжаем следить за возможным перевыставлением этого же лота:
python3 tools/registry.py decide --lot 0-46141803 --decision watching --auction-state not_sold --v-limit 0 --reason "Не сошлись по counteroffer $15,500, ждём перевыставления"

# Проиграли торги другому покупателю и закрываем лот:
python3 tools/registry.py decide --lot 0-46141803 --decision rejected --auction-state sold --v-limit 0 --reason "Ушёл за $15,800 выше нашего лимита $14,650"

# Передумали участвовать до начала торгов (лот ещё upcoming):
python3 tools/registry.py decide --lot 0-46141803 --decision watching --v-limit 0 --reason "Пауза до ответа посредника"
```

---

## 6. Протокол коммита для агента

1. **Если владелец назвал VIN вместо `lot_id`:** найдите актуальный `lot_id` в `registry/vehicles/<line>/<VIN>.md` (если у VIN несколько лотов — уточните у владельца, к какому именно `lot_id` относится решение).
2. **Обновите `main` до изменений через компонент `GIT` ([GIT.md](GIT.md)):**
   ```bash
   python3 tools/git_sync.py sync
   ```
3. **Выполните `tools/registry.py decide ... --out /tmp/decide_report.json`** *(или `apply-batch` / `vehicle-set` с `--out`)*.
4. **Проверьте целостность реестра:**
   ```bash
   python3 tools/registry.py audit
   ```
5. **Опубликуйте изменения в `main` через компонент `GIT` ([GIT.md](GIT.md)):**
   ```bash
   python3 tools/git_sync.py publish --zone core --from-report /tmp/decide_report.json
   ```
   - в коммит попадают строго файлы `modified_files` из `registry/` (данные доски `docs/data.json` в `main` не коммитятся, см. [BOARD.md](BOARD.md));
   - **НЕ добавляйте запись в [CHANGELOG.md](CHANGELOG.md)** — решения владельца по лотам в системный журнал не вносятся ([AGENTS.md](AGENTS.md));
   - никаких веток `lot/*`, PR и force push.
