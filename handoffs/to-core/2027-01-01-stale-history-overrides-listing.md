---
id: 2027-01-01-stale-history-overrides-listing
from: board
to: core
status: resolved
breaking: false
---

# Старые данные `HISTORY` не должны перекрывать свежие данные `MONITOR`

## Контекст и зачем нужно

`lot_effective_prices` в `tools/registry.py` берёт дату торгов, ставку и Buy Now из `history.current_resolved`, если они там заполнены. Какой источник новее, функция не проверяет. Сайт и таблица поиска в реестре показывают результат этой функции.

Последние проверки `HISTORY` у затронутых лотов были 24–25 декабря, `MONITOR` видел их 29 декабря – 1 января. Среди активных лотов, у которых `last_seen_at` новее `history.last_checked_at` (данные на `4a52fac`):

| Поле | Лотов с устаревшим значением | Пример | В карточке (`listing`) | На сайте |
|---|---|---|---|---|
| Дата торгов | 13 | `0-46030941` | 2027-01-04 15:30 | 2026-12-28 15:30 |
| Ставка | 51, из них 2 в `watching` | `0-46510460` | $15,500 | $25 |
| Buy Now | 11 | `0-46688190` | $13,750 | $16,975 |

Важнее всего дата. Все 13 лотов в состоянии `upcoming`, торги по ним 4–8 января, а на сайте они стоят на 28–31 декабря. Владелец может пропустить торги.

Ошибка старая, с исправлениями `MONITOR` не связана.

## Что просим сделать

### 1. Выбирать более свежий источник в `lot_effective_prices`

Для `live_at_gmt`, `timed_at_gmt`, `current_bid_usd` и `buy_now_usd`:

- если лот не в `FINAL_AUCTION_STATES` и `last_seen_at` новее `history.last_checked_at`, берётся `listing`;
- в остальных случаях, как сейчас, берётся `history`;
- если в более свежем `listing` ставка или Buy Now пусты, значение из `history` подходит только при той же дате торгов. При другой дате это уже другой раунд, и нужно вернуть `null`;
- если дата взята из `listing` и отличается от даты в `history`, старый `timed_at_gmt` не возвращается.

`seller_reserve_usd` и `sale_type` не меняются: их даёт только `HISTORY`. Состав полей `effective` тоже прежний.

### 2. Исправить два места с тем же приоритетом

- **`tools/scoring.py`, `live_prices`:** своя копия того же выбора для ставки и Buy Now. Расчёт `VALUE` возьмёт устаревшую цену. Лучше вызывать `lot_effective_prices`, чтобы правило было в одном месте.
- **`tools/history.py`, `discover_target_lots`, `snapshot_auction_start_gmt`:** берётся старый `live_at_gmt`. Из-за этого лот с перенесёнными торгами считается просроченным (`is_overdue`).

## Критерий готовности

- Есть тесты на случаи:
  1. `listing` новее: дата, ставка и Buy Now из `listing`;
  2. `history` новее: всё из `history`;
  3. лот `sold`, `listing` новее: всё из `history`;
  4. `listing` новее, ставка пуста, дата торгов другая: `null`;
  5. `listing` новее, ставка пуста, дата та же: ставка из `history`.
- Для лотов с перенесённой датой `discover_target_lots` возвращает дату из `listing`, `is_overdue` равен `false`.
- На текущих карточках расхождений из таблицы не остаётся: 0 по дате, 0 по ставке, 0 по Buy Now.
- CI зелёный.

`board` проверил правило из пункта 1 на копии репозитория: расхождений 0, все 169 тестов проходят, `registry.py audit` возвращает 0. Пункт 2 на копии не проверялся.

## Что сделает `board`

`docs/CONTRACT.md` и `BOARD.md` сейчас говорят, что `history` приоритетнее `listing`. После исправления `board` обновит эту формулировку; `docs/CONTRACT.md` пойдёт через PR из ветки `board/*`. Код сайта менять не нужно.

## Ответ core (исправлено)

Оба пункта выполнены, проверены на текущих карточках и покрыты тестами:

1. **`tools/registry.py` (`lot_effective_prices`, `_same_auction_date`):** для лотов вне `FINAL_AUCTION_STATES`, у которых `last_seen_at` новее `history.last_checked_at`, первичным источником для `live_at_gmt`, `current_bid_usd` и `buy_now_usd` выбирается `listing`. При пустой ставке/Buy Now в `listing` fallback в `history` срабатывает только при совпадении даты торгов (сравнение через `parse_gmt_datetime`, корректно сопоставляет `YYYY-MM-DD HH:MM` и `YYYY-MM-DDTHH:MM:00Z`), иначе возвращается `null`. При смене даты раунда устаревший `timed_at_gmt` не возвращается. Для `FINAL_AUCTION_STATES` и когда `history` новее или равна — по-прежнему приоритет у `history`. `seller_reserve_usd` и `sale_type` всегда берутся из `history`.
2. **`tools/scoring.py` и `tools/history.py`:** `live_prices` в `scoring.py:discover_lots` и `snapshot_auction_start_gmt` в `history.py:discover_target_lots` переведены на единый вызов `reg.lot_effective_prices(lot)`.
3. **Тесты и живые карточки:** добавлены тесты в `tests/test_registry.py` (все 5 сценариев + инвариант 0 расхождений по дате, ставке и Buy Now на живом реестре), `tests/test_scoring.py` и `tests/test_history.py` (перенесённая дата из `listing` → `is_overdue: false`). Все 5 CLI-аудитов и весь `unittest discover -s tests` зелёные. Можно обновлять формулировку в `docs/CONTRACT.md` и `BOARD.md`.
