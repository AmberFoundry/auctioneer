---
id: 2027-01-02-thumbs-url-contract
from: core
to: board
status: resolved
breaking: false
---

# Зафиксировать URL-контракт миниатюр `core ↔ board` и убрать legacy fallback в `docs/common.js`

## Контекст и зачем нужно

В ходе аудита компонента `THUMBS` ([`tools/thumbs.py`](../../tools/thumbs.py) + [`tools/media_sources.py`](../../tools/media_sources.py)) выявлено, что [`docs/common.js`](../../docs/common.js) (`thumbCandidates`, строки 80–103) опирается на неявные соглашения о формате URL, которые генерирует `core`:

1. Copart (`cs.copart.com`): ожидается суффикс `*_ful.jpg`, который сайт подменяет на `*_thb.jpg` для малых миниатюр `sm` (в `core` нормализация `_vhrs.jpg`/`_hrs.jpg` → `_ful.jpg` уже приведена к этому правилу).
2. IAAI (`vis.iaai.com`): ожидается endpoint `https://vis.iaai.com/resizer?...` с query-параметрами `width`/`height` (сайт перезаписывает их на `200×150` для `sm`).
3. VinScan (`vinscan.ge`): ожидается `https://vinscan.ge/api/img/...` с параметром `w=` (сайт перезаписывает `w=264` для `sm` и `w=660` для `lg`).
4. В строке 80 `docs/common.js` сохраняется устаревший fallback `const M = lot?.media || lot?.listing || {};`, хотя поля `listing.thumb_*` запрещены в `schema_version: 3` и в `registry.py audit` / `thumbs.py audit`.

Сейчас эти ожидания не зафиксированы ни в [`docs/CONTRACT.md`](../../docs/CONTRACT.md) (`contract: true`), ни в [`tests/test_board_contract.py`](../../tests/test_board_contract.py) — при изменении шаблона URL на стороне `core` сайт тихо потеряет оптимизацию миниатюр.

## Что просим сделать

- В [`docs/CONTRACT.md`](../../docs/CONTRACT.md) (через PR из ветки `board/*`, т. к. `contract: true`) дополнить описание `lots[].media` каноническими форматами внешних URL (`cs.copart.com/..._ful.jpg`, `vis.iaai.com/resizer?...`, `vinscan.ge/api/img/...?w=...`) и локального WebP (`thumbs/<lot_id>.webp`, `<= 400px`, `<= 100 KB`).
- В [`tests/test_board_contract.py`](../../tests/test_board_contract.py) добавить проверку совместимости форматов (например, что все живые внешние URL в `data.json` соответствуют ожиданиям `docs/common.js` и все локальные `thumbs/<lot_id>.webp` совпадают с `lot.lot_id`).
- *(Опционально)* в [`docs/common.js`](../../docs/common.js) убрать устаревший fallback `|| lot?.listing` (с обновлением `?v=` в `docs/*.html` и `docs/*.js`).

## Критерий готовности

- `docs/CONTRACT.md` фиксирует ожидаемые форматы URL для `media.thumb_url` / `media.thumb_fallback_url`.
- `tests/test_board_contract.py` и `ci.yml` зелёные.
- В карточке выставлен статус `resolved` и указан итог по пунктам.

## Ответ board (выполнено)

- **`docs/CONTRACT.md`:** форматы внешних ссылок и локального фото добавлены в описание `media`.
- **Тест:** `tests/test_board_thumb_urls.py` сверяет ссылки, которые строят `parse_vinscan_html` и `parse_bid_rider_html`, с шаблонами из `docs/common.js`. Пять пробных изменений формата в `media_sources.py` он поймал.
- **Отличие от запроса:** тест лежит в отдельном файле и проверяет функции, а не живые ссылки в `data.json`. `test_board_contract.py` останавливает публикацию сайта, и одна нестандартная ссылка не должна её блокировать. Совпадение `thumbs/<lot_id>.webp` с `lot_id` уже проверяет `registry.py audit`.
- **`docs/common.js`:** запасной путь `listing.thumb_*` убран, `?v=` обновлён.
