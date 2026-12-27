# BACKLOG — Отложенные улучшения и известные ограничения

Короткий список осознанно отложенных задач и архитектурных компромиссов, чтобы не потерять их при дальнейшем развитии `auctioneer`.

---

## Безопасность

### 1. Общий origin `amberfoundry.github.io` для GitHub PAT в `localStorage`
- **Контекст:** интерактивная доска в `docs/` хранит Fine-grained PAT (`Actions: Read and write` на `AmberFoundry/auctioneer`) в `localStorage` браузера. В браузерах `localStorage` привязан к origin (`https://amberfoundry.github.io`), а не к подпапке `/auctioneer/`.
- **Текущий статус:** риска нет, пока в организации `AmberFoundry` нет других сайтов на `amberfoundry.github.io` и в `docs/` не грузятся сторонние скрипты с CDN.
- **Триггер к действию:** появление любого второго GitHub Pages сайта в организации `AmberFoundry`.
- **Возможные решения:**
  1. Перевести хранение PAT с `localStorage` на `sessionStorage` (живёт только внутри вкладки и стирается при её закрытии).
  2. Подключить к Pages этого репозитория отдельный собственный поддомен (custom domain) — это полностью изолирует origin `localStorage`.

---

## Интерфейс (`docs/`)

### 2. Массовое изменение `decision` со страницы доски
- **Контекст:** бэкенд ([`.github/workflows/apply_decision.yml`](.github/workflows/apply_decision.yml) + `tools/registry.py apply-batch`) уже поддерживает атомарную обработку пачки до 100 лотов за один коммит, но в первом релизе UI решение меняется по одному лоту внутри `lot.html`.
- **Триггер к действию:** если разбор новых лотов по одному начнёт занимать заметное время.
- **Возможное решение:** добавить чекбоксы выбора в таблицу «Новые лоты» на `index.html` и панель пакетного перевода (например, массовый `rejected` с общей причиной).

---

## Инструменты (`tools/`)

### 3. Классификация `sale_doc` с полным названием штата в `tools/monitor.py`
- **Контекст:** регулярка `STATE_SUFFIX_RE` в [`tools/monitor.py`](tools/monitor.py) сейчас отрезает только двухбуквенный суффикс `(CA)`, но не полное название штата `(California)` / `(Ohio)`. Из-за этого стандартные salvage-коды вроде `SC (California)` и `ST (Ohio)` попадают в `doc: unverified` и создают шум в открытых вопросах.
- **Триггер к действию:** при следующем пересмотре правил документов/экспорта (`rules/common.yaml`).
- **Возможное решение:** расширить `STATE_SUFFIX_RE` для снятия полных названий штатов США в скобках и добавить юнит-тест в `tests/test_monitor.py`.

### 4. JS-экстрактор `bid.cars` (бывший «Режим B» `MONITOR.md`) — заморожен под тегом `archive/monitor-mode-b-2026-12`
- **Где сохранена реализация:** аннотированный Git-тег `archive/monitor-mode-b-2026-12` на коммите-якоре `7aebea9` (последний коммит `main`, содержащий полный стек Режима B). Извлечение файлов из архива:
  ```bash
  git checkout archive/monitor-mode-b-2026-12 -- tools/bidcars_extract.js tools/bidcars_selectors.json tests/test_extract.mjs
  ```
  Поддержка JSON-входа в [`tools/monitor.py`](tools/monitor.py) (`load_raw_search_input`, `load_raw_details_input`) и схемы [`schemas/raw_search.schema.json`](schemas/raw_search.schema.json), [`schemas/raw_lot_details.schema.json`](schemas/raw_lot_details.schema.json) оставлены в `main` как готовая точка входа.
- **Почему вырезано из `main`:**
  1. **Нулевое боевое использование:** в реальной эксплуатации работают только фоновые прогоны (`agentapi`) и интерактивный Antigravity App (`This Computer`) — обе среды работают строго в TSV-режиме (встроенный браузер App не поддерживает `page.evaluate`, standalone `chrome-devtools-mcp`/Puppeteer зацикливается на Cloudflare Turnstile, а Chrome `--autoConnect` требует ручного клика *Allow*).
  2. **Текущий масштаб выдач:** `~11–47` лотов на поиск (`~100` суммарно по 4 активным поискам) комфортно обрабатывается единым TSV-контуром без второго пайплайна.
  3. **Налог двойной поддержки и рассинхрон контракта:** содержание ~1 550 строк неиспользуемого JS-стека порождало дублирующий контракт с `tools/monitor.py` / `MONITOR.md` и систематический дрейф.
- **Известные дефекты К2 на момент консервации (обязательно исправить при возврате Режима B):**
  - `extractLotDetail` не детектирует удалённые / `404` страницы лотов и никогда не возвращает `status: "not_found"` (нарушает контракт `MONITOR.md` / `schemas/raw_lot_details.schema.json` для `details_not_found`);
  - `extractLotDetail` фактически отключает детектор `layout_error`: `vinMatch` делает fallback на `url.match(VIN_RE)`, из-за чего `isLayoutError = !seller && !sale_doc && !primary_damage && !vin` на реальных URL `/en/lot/<id>/<title>-<VIN>` всегда `false`, и сломанная/404-страница уходит как `status: "ok"` с `null`-полями;
  - `extractLotDetail` вычисляет `sale_status` через `inferSaleStatus(fullText)` по всему тексту `document.body` (без привязки к бейджу лота) — любое вхождение `Sold` в рекомендациях/истории на странице способно ложно перевести активный лот в терминальный `sold`;
  - `normalizeAuctionDateToGmt` в `tools/bidcars_extract.js` отстал от `tools/monitor.py`: не поддерживает 12-часовой формат `AM`/`PM`, смещения `GMT±HH:MM` и аббревиатуры таймзон (`EST`/`EDT`/`CST`/`CDT`/`MST`/`MDT`/`PST`/`PDT`/`CET`/`CEST` и др.), а `monitor.py` не использует `auction_start_raw` как fallback при `auction_start_gmt: null`;
  - `extractSearch` (`retryOnDrift`) при расхождении `All (N)` делает только повторный доскролл (`scrollAndLoadAll`), который не помогает, если за время сбора счётчик `All (N)` уменьшился (`counter_after < anchors.size`).
  - *(Примечание: 1-строчный фикс защиты `item.sale_status` от перезаписи значением `detail.sale_status == "unknown"` в `tools/monitor.py` уже внесён в `main`.)*
- **Триггеры к возврату:**
  1. переход на регулярный интерактивный мониторинг через `agy`/IDE + локальный Chrome (`--autoConnect`) или *Claude in Chrome*;
  2. рост выдач до `150–300+` лотов на поиск (когда TSV-выгрузка через LLM начнёт системно ошибаться или сжигать квоту `Gemini Neon`);
  3. появление поддержки `JS-eval` во встроенном браузере Antigravity или надёжного автономного способа проходить Cloudflare без ручного *Allow*.
