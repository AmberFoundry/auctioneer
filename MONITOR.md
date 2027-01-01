# Мониторинг лотов `bid.cars` — компонент `MONITOR` (Discovery Runbook)

Регламент планового мониторинга (фаза **Discovery**), спроектированный **специально для ИИ-агентов** (любой агент с браузером для `bid.cars`, Python 3 и `git`).

Документ состоит из двух частей:
1. **Часть 1. Основной контракт фазы `MONITOR`** — моделе- и средонезависимые правила сбора, фильтрации, локальной записи и публикации.
2. **Часть 2. Приложение: заметки по окружениям** — практические детали для Antigravity, Claude и Windows PowerShell 5.1.

---

# Часть 1. Основной контракт фазы `MONITOR`

## 1. Принцип разделения ответственности (SoC)

`MONITOR` является **чистым компонентом Discovery**:

- **Браузер агента** только открывает страницы `bid.cars` и выгружает сырые данные выдачи/карточек в компактный **TSV**.
- **Локальный CLI [`tools/monitor.py`](tools/monitor.py)** (только стандартная библиотека Python; парсеры/валидаторы сырых входов выделены в [`tools/monitor_io.py`](tools/monitor_io.py), общие чистые правила — в [`tools/domain_rules.py`](tools/domain_rules.py)) детерминированно выполняет весь цикл Discovery:
  - в строго **read-only** фазах `plan` и `build` проверяет полноту `All (N)`, нормализует даты/пробеги/суммы/статусы торгов, декодирует VIN (с учётом подтверждённых паспортов в `registry/vehicles/` и fallback-валидацией NHTSA vPIC), сверяет VIN с мощностью (`HP`), считает `mileage_conf`, фильтрует продавцов и повреждения, сверяется с `registry/` и `state/excluded_lots.json`, формирует `LF`-CSV, считает diff и дельты кэшей;
  - в единственной локальной точке записи `publish` (двухфазно, атомарно) записывает **строго слой `MONITOR`**: снапшот `snapshots/<search_id>/`, кэши `state/excluded_lots.json`, `state/vpic_cache.json` и маркер свежести обходов `state/monitor_runs.json` (для `HISTORY` даже при 0 прошедших лотах), VIN-факты в `registry/vehicles/` через монотонный гейткипер `registry.apply_vehicle_facts`, а в `registry/lots/` — видимые (`passing`) лоты (`listing.*`, `last_seen_at`, публичный `sale_status` витрины через `registry.apply_public_auction_state`), перерендер сиблингов при ре-листе `VIN` и точечную синхронизацию подтверждённых на Шаге 3 фактов исключения (`non_insurer` / исключённые вторичные повреждения) в уже существующих карточках (без изменения `decision`/`auction_state`);
  - возвращает точный список `modified_files`, `commit_subject` и `commit_body` для публикации в `main` через самостоятельный компонент `GIT` ([`tools/git_sync.py`](tools/git_sync.py), см. [GIT.md](GIT.md)).
- **Что НЕ входит в `MONITOR`:**
  - резолв миниатюр (`lot.media`) — вынесен в отдельный медиа-компонент;
  - скоринг и производные оценки — вынесены в отдельный аналитический контур;
  - сборка сводной доски — вынесена в отдельный read-only JSON-генератор (`docs/data.json`);
  - чтение `lot.history` и управление жизненным циклом пропавших/`404` лотов (карточки отсутствующих в выдаче и `404`-лотов в `MONITOR` не мутируются; уточнение исхода торгов относится к [HISTORY.md](HISTORY.md));
  - вызовы `git` — отдельный компонент [GIT.md](GIT.md).

**Не декодируйте VIN вручную, не считайте формулу пробега в уме, не конвертируйте часовые пояса и не форматируйте CSV/карточки руками** — используйте CLI.

---

## 2. Общее правило по Cloudflare / CAPTCHA и доступности браузера

На практике `bid.cars` защищён Cloudflare. Агент **никогда** не кликает, не решает и не обходит антибот-проверки.

- **Проверка Cloudflare / CAPTCHA:**
  - в автономном/фоновом запуске без пользователя — **немедленно остановить весь запуск** (код `3`) и сообщить в отчёте, не переходя к `build`/`publish`;
  - в интерактивном запуске с владельцем в чате — допускается интерактивная пауза: оставить вкладку открытой, попросить владельца пройти проверку вручную и продолжить в **той же** браузерной сессии после его подтверждения; при отказе, отсутствии ответа или зацикливании — немедленно остановить запуск (код `3`).
- **Недоступность браузера (например, `BROWSER_UNAVAILABLE`):** немедленно остановить запуск без изменения файлов реестра/снапшотов и отдельно сообщить владельцу в отчёте (не смешивать с кодом `3` блокировки Cloudflare).

---

## 3. Компоненты и источники правды

| Файл | Назначение |
|---|---|
| `searches/<id>.yaml` | URL выдачи, статус (`draft \| active \| suspended \| retired`) и фильтры поиска ([SEARCH.md](SEARCH.md)) |
| `rules/common.yaml` | Машиночитаемые общие правила (продавцы, документы, повреждения, схема CSV) |
| `rules/<line>.yaml` | Машиночитаемые таблицы VIN, мощностей и алиасов комплектаций (`rules/*.md` — справочно; приоритет у YAML) |
| `registry/vehicles/<line>/<VIN>.md` | SSOT-карточки автомобилей (статичный паспорт `VIN` навсегда) |
| `registry/lots/<line>/<lot_id>.md` | SSOT-карточки лотов (`MONITOR` пишет только `listing.*`, `last_seen_at`, `url` и публичный `sale_status` видимых лотов) |
| `snapshots/<search_id>/<ts>.csv` | Иммутабельные исторические срезы выдачи (`LF`, 22 колонки из `rules/common.yaml`) |
| `state/excluded_lots.json` | Кэш отсеянных со страниц лотов (дилеры, скрытые `Rollover/Water/Flood/Fire/Burn`), не попавших в `registry/` |
| `state/vpic_cache.json` | VDS-кэш (`<VIN[:8]>:<ModelYear>`) ответов NHTSA vPIC для fallback-валидации неизвестных/низкоуверенных VIN |
| `state/monitor_runs.json` | Маркер последнего успешного обхода по `search_id` (`line`, `last_observed_at`, `total_raw`, `passed_count`; читается `HISTORY` для `is_stale_listing` даже при 0-лотовых прогонах) |
| `tools/domain_rules.py` | Чистый модуль общих доменных правил без I/O (`decode_vin`, `classify_sale_doc`, `check_damage_exclusions`, `evaluate_vehicle_criteria`) |
| `tools/git_sync.py` | Самостоятельный компонент `GIT` (`status`, `sync`, `publish` по точному списку файлов без `--autostash` и `force push`, см. [GIT.md](GIT.md)) |
| `tools/monitor_io.py` | Парсеры TSV/JSON, нормализаторы полей и структурные валидаторы `--raw`/`--details`/отчётов `MONITOR` (зависит только от stdlib + `domain_rules`) |
| `tools/monitor.py`, `tools/registry.py`, `tools/vin_validator.py` | Детерминированные CLI (`plan`, `build`, `publish`, `audit`, `list-searches`, `decode`, `check-rules`) |
| `schemas/raw_search.schema.json`, `schemas/raw_lot_details.schema.json`, `schemas/monitor_build_report.schema.json`, `schemas/monitor_publish_report.schema.json` | JSON-контракты сырых входов (`--raw`/`--details`) и транспортных отчётов `build`/`publish` |

---

## 4. Алгоритм запуска (только для поисков со `status: active`)

Список активных поисков всегда берётся из CLI на Шаге 0 (не хардкодить список моделей). *(Поиски в статусе `suspended` и `retired` пропускаются автоматически; запуск `plan`/`build`/`publish` по ним блокируется без явного `--allow-suspended`. Поиски в `draft` можно собирать для разведки — их лоты не попадают в активные рабочие корзины JSON-доски до перевода в `active`.)*

**Порядок обхода нескольких поисков:** Шаги **1–5** выполняются **последовательно для каждого активного поиска (`1 → 2 → 3 → 4 → 5`)**. Не копите `build` от нескольких поисков до `publish`: каждый поиск завершается своим `publish` и коммитом через `tools/git_sync.py publish --zone core` в `main`, прежде чем переходить к следующему. При коде `2` (`incomplete`) пропустить только текущий поиск (без `build`/`publish`) и перейти к следующему; при коде `3` (`blocked`) или `4` (`layout_error`) — остановить весь запуск немедленно.

### Шаг 0. Синхронизация и самопроверка

```bash
python3 tools/git_sync.py sync
python3 tools/registry.py audit
python3 tools/monitor.py audit --offline
python3 tools/registry.py list-searches --status active
```

*(Команда `tools/git_sync.py sync` проверяет чистое дерево без `--autostash`, делает `fetch`, переключается на `main` и при `behind > 0` выполняет `rebase` с гарантированным `rebase --abort` при конфликте; подробнее см. [GIT.md](GIT.md).)*

Если `git_sync.py sync` завершился с ненулевым кодом (`1`/`2`/`3`), `audit` завершился с кодом `5` или активных поисков нет — остановиться сразу и сообщить владельцу (без запуска браузера).

### Шаг 1. Сбор сырой выдачи в браузере *(начало цикла по `<id>`)*

Открыть `site.url` из `searches/<id>.yaml`. При проверке Cloudflare/CAPTCHA действовать по правилу из раздела 2.

1. Прокрутить выдачу и нажать «Load More...» до загрузки всех карточек; после последней подгрузки **перепроверить актуальный счётчик `All (N)`** (во время прокрутки живые торги могут добавить или снять лот). Если число карточек не совпало из-за живого дрейфа — сделать **1 повторный добор/пересбор** до возврата кода `2` (`incomplete`).
2. Записать все собранные карточки (без ручной фильтрации!) в компактный TSV `/tmp/raw_<id>.tsv`:
   ```tsv
   # all=68 observed_at=2026-12-22T20:50:00Z
   lot_id	vin	year	hp	mileage	seller	seller_approved	sale_doc	export_ok	location	damage	status	est	auction_start	bid	buy_now	sale_status	url
   0-46784995	WA1BAAFY5M2007295	2021	261HP	47,120 mi Actual	Progressive Casualty Insurance	yes	Salvage (OH)	yes	Columbus (OH)	Collision | Front end	Run and Drive	$10,160 - $13,910	2026-12-23 14:30 GMT	$7,100		upcoming	https://bid.cars/en/lot/0-46784995/2021-Audi-Q5-WA1BAAFY5M2007295
   ```
   - Заголовок `# all=<N>` **обязателен** (без него `monitor.py` вернёт код `2`). Если выдача пустая (`All (0)`), всё равно записать `# all=0 observed_at=...` и строку заголовка колонок.
   - `year` рекомендуется указывать явно из заголовка карточки (если колонка опущена, CLI определяет модельный год по 10-му символу VIN через `rules/<line>.yaml` и стандартную таблицу ISO 3779).
   - `mileage`: указывать пробег в милях с единицей (`mi` или `k`, например `47,120 mi Actual`, `500 mi Actual`, `47k`), не писать голые числа `< 1000` без единиц; суффикс `(... km)` писать не нужно (CLI нормализует пробелы/NBSP в разрядах, отбрасывает скобочные `(... km)` и не принимает чистые километры за мили).
   - `seller_approved` и `export_ok`: `yes` / `no` / `?` (не путать галочку у `Sale doc.` с галочкой у `Seller`). Для `seller: Non-insurance Company` ставить `seller_approved: no` (явный не-страховщик отсекается сразу), для `seller: Updating` или `---` — `?`. Значение `?` (включая `seller: No information`) отправляет лот в `plan.detail_urls` на проверку страницы лота, а явное `no` отсекает лот.
   - `auction_start` и `sale_status`: **обязательно сохранять суффикс часового пояса** из `bid.cars` (`GMT±N`, `GMT±HH:MM`, `GMT±HHMM`, `UTC±N`/`UTC±HHMM`, ISO-оффсет `±HH:MM` или `EST`/`EDT`/`CST`/`CDT`/`MST`/`MDT`/`PST`/`PDT`/`CET`/`CEST`; поддерживается 12-часовой формат `AM`/`PM`). CLI нормализует сырые даты (включая день недели и опущенный год относительно `observed_at`) и текстовые статусы (`Opened auction`/`Timed auction`/`Future` → `upcoming`, `On approval` → `on_approval`, `Not sold` → `ended`, `Archived` → `archived` → `pending_result`, нераспознанный текст → `unknown`).
   - Структурная защита `--raw` (TSV/JSON): `plan`/`build` проверяют `schema_version: 1`, `observed_at` (ISO-8601), неотрицательный `# all=<N>` / `counter_after` (отсутствие счётчика → код `2`, битый `# all`/`observed_at` → код `4`), обязательные колонки TSV (`lot_id`, `vin`, `mileage`/`odometer_mi`/`mileage_k`) с разделителем `Tab`, allowlist колонок, отсутствие пустых/дублирующихся колонок, лишних табуляций и дубликатов `lot_id`, а также долю валидных `lot_id`/`vin` (`<=40%` ошибок) и пробега (`<=50%` пропусков при `>=2` строках) — при нарушении возвращают код `4` (`layout_error`) с `layout_warnings`.

### Шаг 2. Фаза 1 — фильтрация и минимальный список страниц лотов (`plan`)

```bash
python3 tools/monitor.py plan \
  --search <id> \
  --raw /tmp/raw_<id>.tsv \
  --out /tmp/plan_<id>.json
```

Команда отсекает неподходящие `trim/engine/body/drive`, первичные исключаемые повреждения и явно не-страховых продавцов, сверяется с `registry/lots/`, `registry/vehicles/` (подтверждённый паспорт `vehicle.trim` перекрывает неоднозначный `unknown`-код VIN, включая ре-листы) и кэшем отсеянных `state/excluded_lots.json`.

**Встроенный fallback-валидатор NHTSA vPIC (`tools/vin_validator.py`):** локальная таблица `rules/<line>.yaml` всегда первична — для известных `high`/`medium` кодов и кодов с `possible_trims` vPIC не вызывается. Для неизвестных/низкоуверенных VIN, годов вне `years` или конфликта `VIN` с `HP` режим `--vpic-mode auto|cache-only|off` (по умолчанию `auto`) проверяет VDS-кэш `state/vpic_cache.json` и при промахе выполняет один batch-запрос в NHTSA vPIC с graceful degradation при сетевой ошибке. **Команда `plan` строго read-only** — `state/vpic_cache.json` на диск в `plan` не записывается. Предложения по пополнению правил выводятся в `vpic_rule_suggestions`.

Проверить код выхода:
- `0` — перейти к Шагу 3;
- `2` (`incomplete`) — неполный сбор `All (N)`; пропустить текущий поиск и перейти к следующему;
- `3` (`blocked`) — блокировка/капча сайта; **немедленно остановить весь запуск**;
- `4` (`layout_error`) — сломалась вёрстка `bid.cars`; остановить запуск и приложить `layout_warnings`.

### Шаг 3. Фаза 2 — дообогащение страниц лотов (только `plan.detail_urls`)

В `plan.detail_urls` попадают **только**:
- не-`rejected` и не-финальные (`auction_state` не `sold`/`won`/`delisted`) лоты без подтверждённого продавца в выдаче (`seller: ---` или `?`), у которых ещё нет подтверждённого `seller_status` (`insurer` / `likely_insurance` / `non_insurer`) в `registry/lots/` или `state/excluded_lots.json`;
- все не-`rejected` и не-финальные лоты с `secondary_checked: false` (как новые кандидаты `new_lot_secondary_damage`, так и существующие карточки `secondary_damage_unchecked`).

Если `plan.detail_urls` пуст — шаг пропускается (флаг `--details` в Шаге 4 не передаётся).

**Обработка крайних случаев на странице лота:**
- **Cloudflare / CAPTCHA:** действовать по правилу из раздела 2 (поддерживается `# status=blocked reason=...` → код `3`, `# status=layout_error reason=...` → код `4`).
- **Страница лота пропала (`404` / удалена между Шагом 1 и 3):** записать `not_found` в колонке `row_status` (оставив остальные поля пустыми) и продолжить по остальным URL; `build` засчитывает лот в покрытие `plan.detail_urls`, фиксирует в `details_not_found` и **исключает из текущего снапшота** (`excluded_by_reason.detail_not_found`, без кэширования в `state/excluded_lots.json` и без создания новой карточки в `registry/`). Существующие карточки `404`-лотов в `registry/lots/` **не мутируются** — они попадают в read-only сводку `not_seen_in_listing` отчёта `publish` (уточнение статуса остаётся за [HISTORY.md](HISTORY.md)).
- **Сломана вёрстка карточки (`layout_error`):** `build` вернёт код `4` и `layout_warnings` — остановить запуск и сообщить владельцу.

Открыть каждый URL из `plan.detail_urls`, прочитать блок `Vehicle information` и записать `/tmp/details_<id>.tsv`:
```tsv
lot_id	vin	row_status	seller	seller_approved	sale_doc	export_ok	location	loss_type	primary_damage	secondary_damage	vehicle_status	airbags	keys
1-81707936	WA1DECF32R1157505	ok	No information	yes	Cert of title-salvage (OH)	yes	Columbus (OH)	Collision	Front end	None	Run and Drive	Intact	Present
```
- **Разделение `row_status` и `vehicle_status`:** `row_status` задаёт строго транспортный статус сбора (`ok | blocked | not_found | layout_error`; пустая ячейка или отсутствие колонки трактуется как `ok`), а `vehicle_status` — состояние авто (`Run and Drive`, `Stationary` и т. д.). Перегруженная колонка `status` в `details_<id>.tsv` **запрещена** (код `4`).
- Пустые ячейки `seller` / `sale_doc` / `location` нормализуются в `null` и **не затирают** уже известные данные; непустое значение `location` уточняет обрезанную локацию (`...` / `---`) из `raw_<id>.tsv`.
- В `secondary_damage` для лотов с `row_status=ok`, требующих проверки вторичных повреждений, **обязательно** заполнять значение: при отсутствии писать `None` (`---` также нормализуется в `None`), иначе `build` отклонит сбор кодом `2` (`incomplete_secondary_detail_ids`).
- В `seller_approved` для лотов с `row_status=ok`, требующих проверки продавца (`seller_missing_or_unverified`), **обязательно** указывать `yes` (есть голубая галочка Approved) либо `no` (галочки нет / `Non-insurance Company`), иначе `build` отклонит сбор кодом `2` (`incomplete_seller_detail_ids`).
- В `loss_type` переносить поле `Loss` со страницы лота (при `---` оставить пустым).
- **Структурная валидация и полнота `--details`:** `build` до фильтрации и vPIC проверяет структуру TSV/JSON, allowlist колонок, `detail.vin == raw.vin`, непустую нагрузку `row_status=ok` и пересечение с `--raw` (нарушение → код `4`), затем проверяет полноту покрытия всех `plan.detail_urls`, заполненность `secondary_damage` и подтверждение `seller_approved` (неполнота → код `2` без записи на диск).

### Шаг 4. Сборка снапшота, расчёт diff и подготовка обновлений (`build`)

```bash
python3 tools/monitor.py build \
  --search <id> \
  --raw /tmp/raw_<id>.tsv \
  --plan /tmp/plan_<id>.json \
  --details /tmp/details_<id>.tsv \
  --write-snapshot \
  --update-cache \
  --skip-unchanged \
  --out /tmp/build_<id>.json
```

*(Если `plan.detail_urls` пуст — опустить `--details`. Флаг `--plan` переиспользует `vpic_cache_delta` из Шага 2 без повторного HTTP-запроса в NHTSA vPIC, сохраняя `plan` и `build` строго read-only. При непустом `plan.detail_urls` команда работает fail-closed и без `--details` вернёт код `2`, если не передан отладочный флаг `--allow-incomplete-details`. Опционально `--timestamp YYYY-MM-DDTHHMMZ` переопределяет метку имени CSV.)*

Проверить код выхода `build` перед Шагом 5:
- `0` — перейти к Шагу 5 (`publish`);
- `2` (`incomplete`) — неполный сбор (`missing_detail_ids` / `incomplete_secondary_detail_ids` / `incomplete_seller_detail_ids` / `All (N)`); не запускать `publish`, отметить поиск как неполный и перейти к следующему;
- `3` (`blocked`) или `4` (`layout_error`) — немедленно остановить весь запуск и сообщить в отчёте;
- `1` — диагностировать ошибку и не запускать `publish`.

`build` **строго read-only** для всех файлов репозитория: все подготовленные данные (`snapshot_csv_text`, `snapshot_path`, `excluded_cache_delta`, `vpic_cache_delta`, `passing`, `diff`, `relisted_lots`, `details_not_found`) сохраняются только в `/tmp/build_<id>.json`, оставляя рабочее дерево чистым до Шага 5.

### Шаг 5. Синхронизация, локальная публикация слоя `MONITOR` и коммит в `main` *(конец цикла по `<id>`)*

Шаг 5 разделён на три явных этапа — синхронизация чистого дерева (`GIT`), единственная локальная точка записи (`MONITOR`) и точечный коммит/пуш (`GIT`, подробнее в [GIT.md](GIT.md)):

```bash
python3 tools/git_sync.py sync
python3 tools/monitor.py publish --report /tmp/build_<id>.json --out /tmp/publish_<id>.json
python3 tools/git_sync.py publish --zone core --from-report /tmp/publish_<id>.json
```

*(Для предварительного просмотра без записи на диск используйте `--dry-run` в `monitor.py publish`; для локального коммита без отправки на remote передайте `--no-push` в `git_sync.py publish`.)*

Что происходит на Шаге 5:
1. **`tools/git_sync.py sync` (на 100% чистом рабочем дереве, до локальной записи):** проверяет чистоту дерева без `--autostash`, делает `git fetch origin` и при `behind > 0` выполняет `git rebase origin/main` (при конфликте — гарантированный `git rebase --abort` и код `3`), подхватывая конкурентные решения владельца с веб-доски до локальной записи.
2. **`tools/monitor.py publish` (единственная локальная точка записи слоя `MONITOR`, без `git`):**
   - **снапшот:** если в `build_<id>.json` включён `write_snapshot`, сверяет `snapshot_csv_text` с актуальным последним CSV в `snapshots/<id>/` (при `skip_unchanged` и совпадении дубль не создаёт), иначе записывает `snapshots/<id>/<YYYY-MM-DDTHHMM>Z.csv` (`LF`);
   - **кэши и маркеры `state/`:** атомарно мержит `excluded_cache_delta` в `state/excluded_lots.json` (с монотонностью `checked_at`), `vpic_cache_delta` в `state/vpic_cache.json` (с очисткой просроченных записей) и обновляет `state/monitor_runs.json` (даже при 0 прошедших лотах);
   - **карточки `registry/` (двухфазная атомарная запись):**
     - `registry/vehicles/<line>/<VIN>.md`: создаёт/обновляет VIN-факты через монотонный гейткипер `registry.apply_vehicle_facts()` (никогда не перезаписывая подтверждённые факты более высокого ранга; дозаполняет отсутствующие `engine`/`body`/`drive` даже при частичном паспорте) и синхронизирует таблицу `## Лоты` затронутых VIN;
     - `registry/lots/<line>/<lot_id>.md`: для видимых (`passing`) лотов обновляет только слой `listing` (с защитой полной `location`, именного страховщика и `est_*` от деградации), монотонный `last_seen_at`, `url` и публичный `sale_status` витрины через `registry.apply_public_auction_state()` (ядро само читает предыдущую дату раунда и защищает `won`/`sold`/`counteroffer`/`refused`, автоматически сбрасывая `counteroffer_usd` при новом будущем раунде; при ре-листе существующего `VIN` перерендеривает старые сиблинг-лоты); для уже существующих карточек, отсеянных на Шаге 3 по подтверждённым фактам (`non_insurer` / исключённое вторичное повреждение), синхронизирует эти поля `listing` без изменения `decision`/`auction_state`;
     - **отсутствующие в выдаче и `404`-лоты не мутируются:** их карточки `registry/lots/` остаются нетронутыми и попадают в чисто информационную read-only сводку `not_seen_in_listing` (с указанием `excluded_reason` для отфильтрованных);
   - записывает в `/tmp/publish_<id>.json` (и stdout) точный список реально созданных/изменённых файлов `modified_files`, чистую Discovery-сводку `new_lots_summary`, read-only `not_seen_in_listing`, а также `commit_subject` (`Snapshot <id> <YYYY-MM-DDTHH:MM>Z: N lots`) и `commit_body`.
3. **`tools/git_sync.py publish --zone core --from-report /tmp/publish_<id>.json`:** валидирует ветку `main`, права зоны `core` по `.github/ownership.json`, чистоту индекса и список `modified_files`, выполняет точечный `git add -- <exact_files>`, коммитит в `main` и пушит `origin main` с автоматическим ретраем (`fetch → rebase → push`, без `force push`).

---

## 5. Коды выхода `tools/monitor.py`

| Код | Смысл | Действие агента |
|---:|---|---|
| `0` | Успех | Продолжить пайплайн |
| `1` | Ошибка аргументов / конфига / окружения (в т. ч. попытка запуска `suspended`-поиска) | Диагностировать и сообщить владельцу |
| `2` | Неполный сбор (`All (N)` / `counter_after` отсутствует или не совпал, `--details` не передан или не покрывает все лоты из `plan.detail_urls` без `--allow-incomplete-details`, либо в `row_status=ok` не заполнена `secondary_damage` / не подтверждён `seller_approved`) | Не сохранять снапшот по этому поиску, отметить «неполный сбор» (`missing_detail_ids` / `incomplete_secondary_detail_ids` / `incomplete_seller_detail_ids`) в отчёте и перейти к следующему поиску |
| `3` | Блокировка сайта / Cloudflare / CAPTCHA | Не обходить защиту; в фоновом запуске — **немедленно остановить весь запуск**, в интерактивном — пауза для ручного прохождения владельцем либо стоп |
| `4` | Сломана вёрстка `bid.cars` или структура TSV/JSON (`--raw` / `--details`, `layout_error`) | Остановить запуск, сообщить владельцу с `layout_warnings` |
| `5` | Ошибки при `audit` | Не публиковать изменения до разбора ошибок |

---

## 6. Запреты

- Не менять `rules/`, `searches/`, `AGENTS.md`, регламенты и `decision` владельца в рамках планового запуска мониторинга.
- Не мутировать `lot.media`, `lot.history`, `lot.repair`, `lot.value` и не менять `auction_state` отсутствующих в выдаче / `404` лотов.
- Не обходить блокировки, Cloudflare и капчи сайта.
- Не делать `force push` в `main` и не создавать ветки `lot/*` или PR ([AGENTS.md](AGENTS.md)).

---

## 7. Итоговый отчёт запуска

В начале сводки указать режим запуска (см. Приложение), затем по каждому активному поиску вывести компактную сводку в чат:

1. **Воронка и кэш:** `All: N → passed: M` (`excluded: ...`), `cached_hits`, сколько страниц лотов открывалось на Шаге 3.
2. **Новые лоты (`new_lots_summary` из вывода `publish`):** отсортированы детерминированно по `lot_id` и содержат чистые факты витрины (`lot_id`, `vin`, `year`, `trim`, `mileage_k`, `damage`, `current_bid_usd`, `buy_now_usd`, `auction_start_gmt`, `url`).
3. **Ре-листы известных `VIN` (`relisted_lots`):** новый `lot_id` + ссылка на прошлые лоты этого `VIN` и их решения (`rejected` + причина, `sold` и т. д.).
4. **Не замечены в текущей выдаче (`not_seen_in_listing` из вывода `publish`, read-only):** разделять реально отсутствующие на `bid.cars` (`absent_from_raw: true` или `detail_not_found: true`) и отфильтрованные (`absent_from_raw: false` и `detail_not_found: false`), отдельно выделяя лоты в `bidding` / `watching` (идут первыми — кандидаты на проверку в [HISTORY.md](HISTORY.md)).
5. **Изменения по активным лотам (`diff.changed_lots`):** перенос даты торгов, появление/смена `Buy Now`, скачки ставок, смена `sale_status`.
6. **Аномалии витрины и проблемы:** `unknown_vin_codes`, `vin_power_mismatches`, `vpic_rule_suggestions`, `vpic_warnings`, `invalid_vin_rows`, `missing_mileage_rows`, `unparsed_date_rows`, `unverified_sellers`, `details_not_found`, ошибки кодов `2`/`3`/`4`.

---

# Часть 2. Приложение: заметки по окружениям

Этот раздел содержит практические особенности конкретных клиентских сред и не является частью доменного контракта `tools/monitor.py`.

## A. Antigravity App — работа с браузером

- **Выполнение в текущей сессии:** Шаг 0 и цикл Шагов 1–5 выполняются напрямую в текущей сессии Antigravity App (без запуска отдельного субагента-воркера и без проверок запущенной модели и Effort). В первой строке итогового отчёта указать: `Мониторинг (TSV) · текущая сессия`.
- **Протокол со встроенным субагентом `browser`:**
  - Субагент `browser` не имеет shell и не может писать в `scratch/`: требовать возвращать сырой TSV текстом (`# all=<N> observed_at=<UTC ISO>`, строку заголовка и **все** `N` карточек без пропусков и `...`), а файл `raw_<id>.tsv` на диск записывает текущая сессия.
  - Для длинных выдач (`80–150+` карточек) допустим постраничный возврат чанками по 30–40 строк через последовательные `send_message` до полного совпадения с `All (N)`.
  - После Шага 1 оставлять субагент `browser` открытым (**не вызывать `kill`**) и переиспользовать **его же через `send_message`** для Шага 3 (`plan.detail_urls`) и последующих поисков на `bid.cars`, сохраняя прогретую Cloudflare-сессию.
- **`Remote` vs `This Computer` и ограничение Hub window (Cloudflare):**
  - **`Remote` (облачная песочница):** встроенный браузер получает `HTTP 403` от Cloudflare на `bid.cars` (проверено 22.12.2026) — для сбора `bid.cars` не подходит.
  - **`This Computer` в Antigravity App:** локальный встроенный браузер (`webview_browser`) с домашнего IP проходит Cloudflare на `bid.cars` (`HTTP 200`; при появлении проверки доступна интерактивная пауза и ручной перехват вкладки). **Ограничение Hub window (проверено 27.12.2026):** `webview_browser` привязан к открытому UI-окну беседы (`Hub window`) и не работает в фоновых расписаниях `agentapi new-conversation` (возвращает `BROWSER_UNAVAILABLE` / `conversation is not open in any Hub window`). Штатный режим — ручной интерактивный запуск в открытой беседе.
  - **Standalone `chrome-devtools-mcp` (проверено 27.12.2026):** запуск Chrome через Puppeteer зацикливается на Cloudflare Turnstile на `bid.cars` даже при ручном прохождении — для `bid.cars` не используется.

## B. Claude

- **Предпочтительно:** облачный браузер Claude → штатный компактный TSV напрямую в текущей сессии (`Мониторинг (TSV) · текущая сессия`).
- Встроенный браузер настольного приложения Claude часто зацикливается на проверке Cloudflare.

## C. Windows PowerShell 5.1

- Не используйте `&&` и bash-переносы `\`: разделяйте команды переносом строки или `;` с проверкой `$LASTEXITCODE`; многострочные вызовы CLI пишите в одну строку либо с переносом `` ` ``.
- Используйте установленный `python` вместо заглушки `python3` из Microsoft Store.
- Временные файлы (`raw_*`, `plan_*`, `details_*`, `build_*`, `publish_*`) сохраняйте строго в `scratch/` внутри Artifact Directory Path текущей беседы — никогда не кладите их в корень репозитория.
