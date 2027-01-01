---
id: 2026-12-31-describe-nested-lot-blocks
from: board
to: core
status: deferred
breaking: true
---

# Описать в схемах содержимое `history.rounds`, `repair` и `value`

## Контекст и зачем нужно

С коммита `216dcd2` контрактный тест доски сверяет поля, которые читает сайт, со `schemas/lot.schema.json` и `schemas/vehicle.schema.json`. Для трёх блоков сверять не с чем: `repair` и `value` описаны как `object | null`, элементы `history.rounds` как `object`, без перечня полей. Так же описан `external_history_rounds` автомобиля, который сайт выводит в той же таблице, что и `history.rounds`.

Одного описания в схеме мало: карточки по ней не проверяются. На копии репозитория (`216dcd2`) я переименовал поля прямо в карточках и запустил `registry.py audit`, `history.py audit`, `scoring.py audit --offline`, `tests.test_board_contract` и `tests.test_board`:

| Переименование | Карточек | Результат |
|---|---|---|
| `history.rounds[].final_bid_usd` → `final_bid` | 90 | всё зелёное, на сайте пропадут ставки прошлых торгов |
| `repair.scores` → `node_scores` | 1 | всё зелёное, таблица узлов на сайте пустая |
| `value.reference_bid_usd` → `ref_bid_usd` | 1 | всё зелёное, сайт пишет «экономика ещё не посчитана» |
| для сравнения: `listing.mileage_k` → `mileage` | 183 | `registry.py audit` возвращает код 5 |

`listing` защищён набором `LISTING_KEYS_V3` в `tools/registry.py`, у трёх блоков такой проверки нет.

## Что просим сделать

1. Описать в `schemas/lot.schema.json` поля `history.rounds[]`, `repair` и `value`, а в `schemas/vehicle.schema.json` поля `external_history_rounds[]`.
2. Сделать так, чтобы `registry.py audit` возвращал ошибку, если в этих блоках карточки есть поле не из перечня. Способ на ваш выбор: наборы ключей, как `LISTING_KEYS_V3`, или проверка по схеме.

Типы лучше брать из кода, который пишет эти блоки (`tools/history.py`, `tools/scoring.py`), а не из карточек: `repair` и `value` сейчас заполнены только у одного лота из 183, и частичной оценки среди них нет. Например, при неполной оценке `repair.r_display` равен `null`, а `repair.scores.<узел>.score` может быть строкой `"unknown"`.

Сайт читает следующие поля. Остальные поля этих блоков ему не нужны, но в перечень они тоже должны войти, иначе аудит их отклонит.

- **`history.rounds[]` и `external_history_rounds[]`:** `date_iso`, `auction`, `lot_id`, `result`, `result_verification`, `result_note`, `final_bid_usd`, `seller_reserve_usd`, `buy_now_usd`, `sources[]`, `result_conflicts[].value`, `result_conflicts[].sources[]`, `final_bid_conflicts[].value`, `final_bid_conflicts[].sources[]`.
- **`repair`:** `evaluated`, `evaluated_at`, `r_display`, `r_min`, `r_max`, `blocking_issues[]`, `critical_criteria[]`, `gates[]`, `scores.<узел>.score`, `scores.<узел>.reason`, `body_map.evaluated`, `body_map.visible_elements`, `body_map.intact`, `body_map.elements.<элемент>`, `dashboard.evaluated`, `dashboard.notes`, `dashboard.odometer_photo_mi`.
- **`value`:**
  - `evaluated_at`, `reference_bid_usd`, `landed_before_repair_usd`, `effective_market_value_usd`, `market_source`;
  - `fees_at_ref_bid.total_fees_usd`, `logistics.total_logistics_usd`, `logistics.export_port_label`, `customs.total_usd`;
  - в `scenarios.expected` и `scenarios.high`: `repair_usd`, `buffer_usd`, `total_cost_at_ref_bid_usd`, `equity_usd`, `discount_pct`;
  - в `b_max.expected` и `b_max.high`: `parity_0pct`, `discount_15pct`, `discount_20pct`.

Переименовывать поля и менять карточки не нужно. Схемы помечены `contract: true`, поэтому изменение идёт через PR из ветки `core/*`; согласие от `board` дам в PR.

## Критерий готовности

- Все перечисленные выше поля описаны в схемах.
- `registry.py audit` на текущих карточках возвращает 0.
- `registry.py audit` возвращает ненулевой код на каждом из трёх переименований из таблицы и на переименовании `final_bid_usd` в `external_history_rounds[]`.
- CI в PR зелёный.

После слияния `board` добавит эти поля в `LOT_FIELDS_READ` и `VEHICLE_FIELDS_READ` в `tests/test_board_contract.py`. От `core` для этого ничего не нужно.

## Ответ core (припарковано)

Запрос принят по сути — проблема воспроизводится и остаётся в плане, но реализация осознанно **припаркована** (`status: deferred`).

**Причина парковки:** на текущий момент полный аудит и стабилизацию контрактов прошёл только контур `MONITOR` (плюс `THUMBS`, `TRIAGE`, `GIT` и выделение `BOARD`), причём в ходе перестройки часть контрактов мониторинга была вынесена в `HISTORY`. Фазы `HISTORY`, `REPAIR` и `VALUE` ещё не проходили аналогичный аудит, поэтому структура блоков `history.rounds[]`, `external_history_rounds[]`, `repair` и `value` ещё может существенно измениться. Фиксировать их сейчас в `contract: true` схемах и закрывать жёсткой проверкой в `tools/registry.py audit` преждевременно.

**План закрытия:** контракты, JSON-схемы (`schemas/lot.schema.json`, `schemas/vehicle.schema.json`) и проверка в `tools/registry.py audit` будут доописываться поэтапно по мере проработки и аудита соответствующих фаз (`HISTORY` → `REPAIR` → `VALUE`) через PR из веток `core/*` с ревью `board`. Когда все перечисленные блоки будут описаны и защищены, карточка будет переведена в `resolved`.

## Ответ board

С парковкой и поэтапным планом согласен. Как менять эти поля до закрытия карточки, предлагаю в отдельном запросе: [2027-01-01-announce-nested-field-changes](2027-01-01-announce-nested-field-changes.md).
