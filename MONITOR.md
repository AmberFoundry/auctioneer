# Мониторинг лотов bid.cars (Agent Runbook)

Регламент планового мониторинга, спроектированный **специально для ИИ-агентов** (любой агент с браузером для `bid.cars`, Python 3 и `git`).

Принцип разделения ответственности:
- **Браузер агента** только открывает страницы `bid.cars` и выгружает сырые данные выдачи/карточек в компактный **TSV** (единый формат для встроенного браузера Antigravity App и облачного браузера Claude).
- **Локальный CLI [`tools/monitor.py`](tools/monitor.py)** (только стандартная библиотека Python, без `pip install`) детерминированно делает всё остальное: проверяет полноту `All (N)`, нормализует даты/пробеги/суммы/статусы торгов, декодирует VIN (с учётом подтверждённых паспортов в `registry/vehicles/` и fallback-валидацией NHTSA vPIC), сверяет VIN с мощностью (`HP`), считает `mileage_conf`, фильтрует продавцов и повреждения, кэширует отсеянные лоты (`state/excluded_lots.json`), дедуплицирует по `lot_id` и `VIN` через SSOT-реестр `registry/`, собирает `LF`-CSV, считает diff, создаёт/обновляет слой `listing` карточек `registry/lots/<line>/<lot_id>.md` и VIN-факты паспорта через гейткипер `registry.py` (не перебивая подтверждённые факты `provenance` и не мутируя чужие слои), делегирует резолв миниатюр (`lot.media`) в [`tools/thumbs.py`](tools/thumbs.py), пересобирает `BOARD.md` (с производным расчётом `D`) и коммитит прямо в `main` по правилам [AGENTS.md](AGENTS.md).

**Не декодируйте VIN вручную, не считайте формулу пробега в уме, не конвертируйте часовые пояса и не форматируйте CSV/карточки/`BOARD.md` руками** — используйте CLI.

---

## Выбор браузера для `bid.cars` (Cloudflare)

На практике `bid.cars` защищён Cloudflare, который часто блокирует облачные песочницы и встроенные webview/Chromium (из-за нестандартного `User-Agent` и списка брендов без `Google Chrome`).

**Общее правило по Cloudflare / CAPTCHA и доступности браузера:** агент **никогда** не кликает, не решает и не обходит антибот-проверки.
- **Проверка Cloudflare / CAPTCHA:**
  - в автономном/фоновом запуске без пользователя — **немедленно остановить весь запуск** (код `3`) и сообщить в отчёте, не переходя к `build`/`publish`;
  - в интерактивном запуске с владельцем в чате (`This Computer` в Antigravity App / локальный Chrome) — допускается интерактивная пауза: оставить вкладку открытой, попросить владельца пройти проверку вручную и продолжить в **той же** браузерной сессии (`send_message`) после его подтверждения; при отказе, отсутствии ответа или зацикливании — немедленно остановить запуск (код `3`).
- **Недоступность встроенного браузера (`BROWSER_UNAVAILABLE` / нет открытого Hub window):** немедленно остановить запуск без изменения файлов реестра/снапшотов и отдельно сообщить владельцу в отчёте (не смешивать с кодом `3` блокировки Cloudflare).

### Antigravity (Gemini) — маршрутизация модели

- **Точка входа (всегда):** плановый запуск стартует на **`Gemini Helium (Medium)`** (в селекторе Antigravity App или `agy --model gemini-helium-medium "Выполни мониторинг по MONITOR.md"`). Координатор выполняет дешёвый Шаг 0 (синхронизация `main`, аудиты, `list-searches --status active`); если `audit` завершился с ошибкой или активных поисков нет — запуск останавливается сразу, без браузера и без эскалации модели.
- **Единая маршрутизация сбора (TSV):** после успешного Шага 0 координатор делегирует Шаги 1–5 воркеру `invoke_subagent(TypeName="self", Model="Gemini Neon (Medium)", Role="Monitor Runner")` (с защитой от рекурсии, чтобы воркер пропускал Шаг 0; встроенный субагент `browser` всегда запускается на `Model: "flash"`, не закрывается и переиспользуется через `send_message` между Шагом 1, Шагом 3 и всеми поисками). Если текущая сессия уже запущена на `Gemini Neon` или среда не поддерживает `invoke_subagent` с выбором `Model` (например, облачный Claude) — Шаги 1–5 выполняются напрямую в текущей сессии.
- **`Remote` (облачная песочница):** встроенный браузер получает `HTTP 403` от Cloudflare на `bid.cars` (проверено 22.12.2026) — для сбора `bid.cars` не подходит.
- **`This Computer` в Antigravity App (личный Google Account):** локальный встроенный браузер (`webview_browser`) с домашнего IP проходит Cloudflare на `bid.cars` (`HTTP 200`, при потере фокуса и появлении проверки доступна интерактивная пауза и ручной перехват вкладки). **Ограничение Hub window (проверено 27.12.2026):** `webview_browser` физически привязан к открытому UI-окну беседы Antigravity App (`Hub window`) и **не работает** в фоновых расписаниях `agentapi new-conversation` (возвращает `conversation is not open in any Hub window`). Поэтому штатный режим мониторинга в Antigravity App — **ручной интерактивный запуск в открытой беседе** (фоновое cron-расписание `auctioneer-monitor` держится отключённым).
- **Ограничение standalone `chrome-devtools-mcp` (проверено 27.12.2026):** запуск Chrome самим `chrome-devtools-mcp` через Puppeteer зацикливается на проверке Cloudflare Turnstile на `bid.cars` даже при ручном прохождении — для `bid.cars` не используется (сбор всегда идёт через встроенный браузер App в формате TSV).

### Claude

- **Предпочтительно:** облачный браузер Claude → используйте штатный компактный TSV ниже (выполняется напрямую в текущей сессии).
- Встроенный браузер приложения Claude часто зацикливается на проверке Cloudflare.

---

## Компоненты и источники правды

| Файл | Назначение |
|---|---|
| `searches/<id>.yaml` | URL выдачи, статус (`draft \| active \| suspended \| retired`) и фильтры поиска ([SEARCH.md](SEARCH.md)) |
| `rules/common.yaml` | Машиночитаемые общие правила (продавцы, документы, повреждения, схема CSV) |
| `rules/<line>.yaml` | Машиночитаемые таблицы VIN, мощностей и алиасов комплектаций (`rules/*.md` — справочно; приоритет у YAML) |
| `registry/vehicles/<line>/<VIN>.md` | SSOT-карточки автомобилей (статичный паспорт `VIN` навсегда) |
| `registry/lots/<line>/<lot_id>.md` | SSOT-карточки лотов (`auction_state`, `decision`, факты выставления, торги, `D`/`R`/`V`) |
| `BOARD.md` | Автогенерируемая сводная доска всех активных поисков и лотов |
| `state/excluded_lots.json` | Кэш отсеянных со страниц лотов (дилеры, скрытые `Rollover/Water/Flood/Fire/Burn`), не попавших в `registry/` |
| `state/vpic_cache.json` | VDS-кэш (`<VIN[:8]>:<ModelYear>`) ответов NHTSA vPIC для fallback-валидации неизвестных/низкоуверенных VIN |
| `tools/monitor.py`, `tools/registry.py`, `tools/vin_validator.py`, `tools/thumbs.py` | Детерминированные CLI (`plan`, `build`, `publish`, `audit`, `board`, `decide`, `list-searches`, `decode`, `check-rules`, `resolve`, `import-webp`) |
| `schemas/raw_search.schema.json`, `schemas/raw_lot_details.schema.json` | JSON-контракт сырого входа `tools/monitor.py` (поддерживается CLI и автотестами; для штатного сбора в браузере используется TSV) |

---

## Алгоритм запуска (только для поисков со `status: active`)

Список активных поисков всегда берётся из CLI на Шаге 0 (не хардкодить список моделей). *(Поиски в статусе `suspended` и `retired` пропускаются автоматически; запуск `plan`/`build`/`publish` по ним блокируется без явного `--allow-suspended`. Поиски в `draft` можно собирать для разведки, но их лоты не попадают в рабочие секции `BOARD.md` до перевода в `active`.)*

**Порядок обхода нескольких поисков:** Шаги **1–5** выполняются **последовательно для каждого активного поиска (`1 → 2 → 3 → 4 → 5`)**. Не копите `build` от нескольких поисков до `publish`: каждый поиск завершается своим `publish` (один коммит в `main`), прежде чем переходить к следующему. При коде `2` (`incomplete`) пропустить только текущий поиск (без `build`/`publish`) и перейти к следующему; при коде `3` (`blocked`) или `4` (`layout_error`) — остановить весь запуск немедленно.

*(На Windows в PowerShell 5.1 не используйте `&&` и bash-переносы `\`: разделяйте команды переносом строки или `;`, многострочные вызовы CLI пишите в одну строку либо с переносом `` ` ``; используйте установленный `python.exe` вместо заглушки `python3` из Microsoft Store, а временные файлы `raw_*` / `plan_*` / `details_*` / `build_*` сохраняйте в рабочую `scratch/`-директорию беседы или `%TEMP%` — никогда не кладите их в корень репозитория.)*

### Шаг 0. Синхронизация, самопроверка и делегирование сбора

Выполняется стартовым агентом-координатором (при ручном запуске в Antigravity — **`Gemini Helium (Medium)`**):

```bash
git fetch origin
git checkout main
git rebase origin/main
python3 tools/registry.py audit
python3 tools/monitor.py audit --offline
python3 tools/registry.py list-searches --status active
```

Если `audit` завершился с кодом `5` или активных поисков нет — остановиться сразу и сообщить владельцу (без запуска браузера и без эскалации модели).

#### Делегирование сбора (`Monitor Runner`)

*(Выполняет **только** верхнеуровневый координатор. Если агент уже запущен как делегированный воркер `Monitor Runner` — пропустить Шаг 0 и делегирование во избежание рекурсии и перейти сразу к Шагу 1.)*

- В Antigravity (при старте на `Gemini Helium (Medium)` или более лёгкой модели) координатор **не** собирает TSV сам, а запускает делегированного воркера через `invoke_subagent`:
  - `TypeName`: `"self"`
  - `Model`: `"Gemini Neon (Medium)"`
  - `Role`: `"Monitor Runner"`
  - `Prompt`: передать список активных поисков из `list-searches`, URL из `searches/<id>.yaml` (или пути к файлам) и явную инструкцию: *«Ты уже делегированный воркер мониторинга (`Gemini Neon (Medium)`): Шаг 0 и делегирование не повторяй, сразу выполни цикл Шагов 1–5 последовательно по одному активному поиску (`1 → 2 → 3 → 4 → 5`) по `MONITOR.md` в формате TSV; встроенный субагент `browser` запускай на `Model: "flash"`, не закрывай (`kill`) и переиспользуй его же через `send_message` между Шагом 1, Шагом 3 и всеми поисками; затем верни готовую сводку по формату итогового отчёта»*.
- Дождаться ответа воркера (не поллить) и вывести его сводку пользователю.
- *(Если сессия уже запущена на `Gemini Neon` или среда не поддерживает `invoke_subagent` с выбором `Model`, например облачный Claude — выполнять Шаги 1–5 напрямую в текущей сессии.)*

### Шаг 1. Сбор сырой выдачи в браузере *(начало цикла по `<id>`)*

Открыть `site.url` из `searches/<id>.yaml`. Если видна проверка Cloudflare/CAPTCHA — действовать по правилу из раздела «Выбор браузера» (в фоновом запуске — немедленный стоп с кодом `3`; в интерактивном — пауза для ручного прохождения владельцем во вкладке либо стоп с кодом `3`).

1. Прокрутить выдачу и нажать «Load More...» до загрузки всех карточек; после последней подгрузки **перепроверить актуальный счётчик `All (N)`** (во время прокрутки живые торги могут добавить или снять лот). Если число карточек не совпало из-за живого дрейфа — сделать **1 повторный добор/пересбор** до возврата кода `2` (`incomplete`).
2. **Протокол `Monitor Runner` ↔ субагент `browser` (`Model: "flash"` в Antigravity):**
   - Субагент `browser` не имеет shell и не может записать файл в `scratch/` или `%TEMP%`: в его промпте требовать вернуть сырой TSV текстом (`# all=<N> observed_at=<UTC ISO>`, строку заголовка и **все** `N` карточек без пропусков и `...`), а файл `raw_<id>.tsv` на диск записывает сам воркер `Monitor Runner`.
   - Для длинных выдач (`80–150+` карточек) допустим постраничный возврат чанками по 30–40 строк через последовательные `send_message` до полного совпадения с `All (N)`.
   - После Шага 1 оставлять субагент `browser` открытым в ожидании (**не вызывать `kill`**) и переиспользовать **его же через `send_message`** для Шага 3 (`plan.detail_urls`) и для последующих поисков на `bid.cars`, чтобы сохранять прогретую Cloudflare-сессию.
3. Записать все собранные карточки (без ручной фильтрации!) в компактный TSV `/tmp/raw_<id>.tsv`:
   ```tsv
   # all=68 observed_at=2026-12-22T20:50:00Z
   lot_id	vin	year	hp	mileage	seller	seller_approved	sale_doc	export_ok	location	damage	status	est	auction_start	bid	buy_now	sale_status	url
   0-46784995	WA1BAAFY5M2007295	2021	261HP	47,120 mi Actual	Progressive Casualty Insurance	yes	Salvage (OH)	yes	Columbus (OH)	Collision | Front end	Run and Drive	$10,160 - $13,910	2026-12-23 14:30 GMT	$7,100		upcoming	https://bid.cars/en/lot/0-46784995/2021-Audi-Q5-WA1BAAFY5M2007295
   ```
   - Заголовок `# all=<N>` **обязателен** (без него `monitor.py` вернёт код `2`). Если выдача пустая (`All (0)`), всё равно записать `# all=0 observed_at=...` и строку заголовка колонок, чтобы `build` корректно зафиксировал исчезнувшие лоты.
   - `year` рекомендуется указывать явно из заголовка карточки (если колонка опущена, CLI определяет модельный год по 10-му символу VIN через `rules/<line>.yaml` и стандартную таблицу ISO 3779).
   - `mileage`: указывать пробег в милях с единицей (`mi` или `k`, например `47,120 mi Actual`, `500 mi Actual`, `47k`), не писать голые числа `< 1000` без единиц; суффикс `(... km)` писать не нужно (при этом `tools/monitor.py` безопасно нормализует пробелы/NBSP в разрядах и отбрасывает скобочные `(... km)`, а чистые километры без миль не принимаются за мили).
   - `seller_approved` и `export_ok`: `yes` / `no` / `?` (не путать галочку у `Sale doc.` с галочкой у `Seller`). Значение `?` (включая `seller: No information`) отправляет лот в `plan.detail_urls` на проверку страницы лота, а явное `no` отсекает лот.
   - `auction_start` и `sale_status`: **обязательно сохранять суффикс часового пояса** из `bid.cars` (`GMT±N`, `GMT±HH:MM`, `GMT±HHMM`, `UTC±N`/`UTC±HHMM`, ISO-оффсет `±HH:MM` или `EST`/`EDT`/`CST`/`CDT`/`MST`/`MDT`/`PST`/`PDT`/`CET`/`CEST`; поддерживается 12-часовой формат `AM`/`PM`). `tools/monitor.py` автоматически нормализует сырые даты (включая день недели и опущенный год относительно `observed_at`, например `Mon 28 Dec, 18:30 GMT+4` → `2026-12-28 14:30`; нераспознанный текст сбрасывается в `null`) и текстовые статусы (`Opened auction`/`Timed auction`/`Future` → `upcoming`, `On approval` → `on_approval`, `Not sold` → `ended`, нераспознанный текст → `unknown`).
   - Структурная защита `--raw` (TSV/JSON): `plan`/`build` проверяют валидность `schema_version: 1`, формата `observed_at` (ISO-8601), неотрицательного целого `# all=<N>` / `counter_after` (отсутствие счётчика в TSV **или** JSON → код `2` `incomplete`, нечисловое `# all` или битый `observed_at` → код `4` `layout_error`), наличие обязательных колонок TSV (`lot_id`, `vin`, `mileage`/`odometer_mi`/`mileage_k`) с разделителем Tab (`\t`), allowlist допустимых колонок, отсутствие пустых и дублирующихся колонок в заголовке, лишних табуляций в строках данных и дубликатов `lot_id`, а также долю валидных `lot_id`/`vin` (`<=40%` ошибок) и пробега (`<=50%` пропусков при `>=2` строках) — при сдвиге колонок, опечатке в заголовке или битой выгрузке возвращают код `4` (`layout_error`) с `layout_warnings` вместо пустого снапшота.

### Шаг 2. Фаза 1 — фильтрация и минимальный список страниц лотов (`plan`)

```bash
python3 tools/monitor.py plan \
  --search <id> \
  --raw /tmp/raw_<id>.tsv \
  --out /tmp/plan_<id>.json
```

Команда отсекает неподходящие `trim/engine/body/drive`, первичные исключаемые повреждения и явно не-страховых продавцов, сверяется с `registry/lots/`, `registry/vehicles/` (подтверждённый паспорт `vehicle.trim` в `registry/vehicles/` перекрывает неоднозначный `unknown`-код VIN, включая повторные выставления этого `VIN`) и кэшем отсеянных `state/excluded_lots.json`.

**Встроенный fallback-валидатор NHTSA vPIC (`tools/vin_validator.py`):** локальная таблица `rules/<line>.yaml` всегда первична — для известных `high`/`medium` кодов и заведомо неоднозначных кодов с `possible_trims` (как Tiguan MY2021 `pos4=2`) vPIC не вызывается. Если встретился отсутствующий в `vin_map` код, код с `confidence: low/unknown`, год вне `years` или конфликт `VIN` с мощностью `HP`, `plan`/`build` (режим `--vpic-mode auto|cache-only|off`, по умолчанию `auto`, опционально `--refresh-vpic`) проверяют VDS-кэш `state/vpic_cache.json` и при промахе делают один batch-запрос в NHTSA vPIC с нормализацией по блоку `vpic:` в `rules/<line>.yaml`. При сетевой ошибке мониторинг продолжает работу без падения (graceful degradation). *(Учтите: в режиме `--vpic-mode auto` команда `plan` при промахе кэша записывает `state/vpic_cache.json` на диск — в штатном прогоне он коммитится на Шаге 5, но при досрочной остановке на Шаге 3 проверьте `git status`; для строго read-only запуска передайте `--vpic-mode cache-only`.)* Предложения по пополнению правил выводятся в `vpic_rule_suggestions` (сами `rules/*.yaml` автоматически не меняются). Для ручной сверки правил доступна команда `python3 tools/vin_validator.py check-rules`.

Проверить код выхода:
- `0` — перейти к шагу 3;
- `2` (`incomplete`) — неполный сбор `All (N)`; снапшот не сохранять, отметить в отчёте и перейти к следующему поиску;
- `3` (`blocked`) — блокировка/капча сайта; **немедленно остановить весь запуск** и сообщить в отчёте;
- `4` (`layout_error`) — сломалась вёрстка `bid.cars`; остановить запуск и приложить `layout_warnings` в отчёте.

### Шаг 3. Фаза 2 — дообогащение страниц лотов (только `plan.detail_urls`)

В `plan.detail_urls` попадают **только**:
- не-`rejected` и не-финальные (`auction_state` не `sold`/`won`) лоты без подтверждённого продавца в выдаче (`seller: ---` или неясный бейдж `?`), у которых ещё нет подтверждённого `seller_status` (`insurer` / `likely_insurance` / `non_insurer`) в `registry/lots/` или `state/excluded_lots.json` (включая существующие в `registry/lots/` лоты со статусом `seller_status: unverified`);
- все не-`rejected` и не-финальные (`auction_state` не `sold`/`won`) лоты, у которых ещё не проверено `Secondary Damage` (`secondary_checked: false` — как новые кандидаты `new_lot_secondary_damage`, так и существующие карточки `registry/lots/` `secondary_damage_unchecked`).

Если `plan.detail_urls` пуст — шаг пропускается (флаг `--details` в шаге 4 не передаётся).

**Проверка Cloudflare / CAPTCHA и крайних случаев на странице лота:**
- **Cloudflare / CAPTCHA:** действовать по правилу из раздела «Выбор браузера» (в фоновом запуске — немедленно остановить весь запуск с кодом `3`, не открывая оставшиеся URL и не переходя к `build`). Поддерживается явная передача верхнеуровневого статуса в шапке `details_<id>.tsv` (`# status=blocked reason=...` → код `3`, `# status=layout_error reason=...` → код `4`).
- **Страница лота пропала (`404` / удалена между Шагом 1 и 3):** записать для этого `lot_id` значение `not_found` в колонке `row_status` (оставив остальные поля пустыми) и продолжить по остальным URL; `build` не падает, засчитывает лот в покрытие `plan.detail_urls`, фиксирует его в `details_not_found` и **исключает из текущего снапшота** (`excluded_by_reason.detail_not_found`, без кэширования в `state/excluded_lots.json` и без создания новой карточки в `registry/`), а уже существующий в `registry/lots/` лот на Шаге 5 трактуется как пропавший через гейткипер `apply_public_auction_state`.
- **Сломана вёрстка карточки (`layout_error`):** `build` завершится с кодом `4` и `layout_warnings` — остановить запуск и сообщить владельцу.

Открыть каждый URL из `plan.detail_urls` (в Antigravity — через `send_message` тому же субагенту `browser`), прочитать блок `Vehicle information` и записать `/tmp/details_<id>.tsv`:
```tsv
lot_id	vin	row_status	seller	seller_approved	sale_doc	export_ok	location	loss_type	primary_damage	secondary_damage	vehicle_status	airbags	keys
1-81707936	WA1DECF32R1157505	ok	No information	yes	Cert of title-salvage (OH)	yes	Columbus (OH)	Collision	Front end	None	Run and Drive	Intact	Present
```
- **Разделение `row_status` и `vehicle_status`:** опциональная колонка `row_status` задаёт строго транспортный статус сбора (`ok | blocked | not_found | layout_error`; пустая ячейка или отсутствие колонки трактуется как `ok`, любое значение вне enum вроде `404`/`not-found` отклоняется кодом `4`), а `vehicle_status` — состояние авто (`Run and Drive`, `Stationary` и т. д.). Перегруженная колонка `status` в `details_<id>.tsv` **запрещена** (возвращает код `4` `layout_error` с подсказкой; в JSON-формате `--details` транспортный статус по-прежнему хранится в `status` с опциональным алиасом `row_status`).
- Пустые ячейки `seller` / `sale_doc` / `location` в `details_<id>.tsv` нормализуются в `null` и **не затирают** уже известные данные из `raw_<id>.tsv`, `registry/lots/` или `state/excluded_lots.json`; непустое значение `location` уточняет/перекрывает обрезанную локацию (`...` / `---`) из `raw_<id>.tsv`.
- В колонке `secondary_damage` для лотов с непроверенным `Secondary Damage` (`row_status=ok`) **обязательно** заполнять значение: при отсутствии вторичного повреждения (`---` / `None` на странице) писать `None` (прочерк `---` CLI также нормализует в `None`), иначе `build` **отклонит сбор кодом `2` (`incomplete`, поле `incomplete_secondary_detail_ids`)** без записи снапшота, `state/excluded_lots.json` и `state/vpic_cache.json`. (Если в `registry/lots/` уже есть активная не-`rejected` и не-финальная карточка с `secondary_checked: false`, `plan` автоматически вернёт её в `plan.detail_urls` до подтверждения.)
- В колонке `loss_type` переносить поле `Loss` со страницы лота (если на странице `---` или поля нет — оставить ячейку пустой; при наличии составного `Loss | Primary` в сырой выдаче CLI сохранит префикс автоматически).
- **Структурная валидация и полнота `--details`:** `build` до фильтрации и vPIC проверяет `schema_version: 1`, верхнеуровневый статус (`# status=blocked|layout_error|incomplete`), разделитель Tab (`\t`), отсутствие пустых и дублирующихся колонок в заголовке, обязательную колонку `lot_id`, allowlist допустимых имён колонок (в т. ч. запрет устаревшей колонки `status` в TSV и опечаток вроде `sec_damage`), лишние табы в строке, непустоту файла, валидность `row_status`/`lot_id`/`vin` (включая сверку `detail.vin == raw.vin`), отсутствие дубликатов `lot_id`, непустую нагрузку для `row_status=ok` и пересечение с `--raw` (любое нарушение → код `4` `layout_error`), а затем проверяет полноту покрытия всех лотов из `plan.detail_urls` (даже если `--details` вообще не был передан!) и заполненность `secondary_damage` для требующих проверки лотов со `status=ok` (непокрытые лоты или пустая `secondary_damage` → код `2` `incomplete` с `missing_detail_ids` и `incomplete_secondary_detail_ids` **без** записи снапшота, `state/excluded_lots.json` и `state/vpic_cache.json`).

### Шаг 4. Сборка снапшота, расчёт diff и подготовка обновлений (`build`)

```bash
python3 tools/monitor.py build \
  --search <id> \
  --raw /tmp/raw_<id>.tsv \
  --details /tmp/details_<id>.tsv \
  --write-snapshot \
  --update-cache \
  --skip-unchanged \
  --out /tmp/build_<id>.json
```

*(Если `plan.detail_urls` пуст — опустить `--details`. Если `plan.detail_urls` непуст, `build` работает fail-closed и без `--details` вернёт код `2` `incomplete` без мутаций на диске; для явного отладочного обхода проверки полноты деталей предусмотрен opt-in флаг `--allow-incomplete-details`. Опционально `--timestamp YYYY-MM-DDTHHMMZ` переопределяет метку имени CSV, по умолчанию берётся из `observed_at`.)*

Проверить код выхода `build` перед Шагом 5:
- `0` — перейти к Шагу 5 (`publish`);
- `2` (`incomplete`) — неполный сбор (`All (N)` / `counter_after` отсутствует или не совпал, `--details` не передан при непустом `plan.detail_urls`, `--details` не покрывает все лоты из `plan.detail_urls` или в `row_status=ok` оставлена пустая `secondary_damage` — в выводе `missing_detail_ids` и `incomplete_secondary_detail_ids`, снапшот, `state/excluded_lots.json` и `state/vpic_cache.json` не записаны); не запускать `publish`, отметить поиск как неполный и перейти к следующему;
- `3` (`blocked`) или `4` (`layout_error`, в т. ч. при структурной ошибке `--raw`/`--details`: пробелы вместо `Tab`, пустые/дублирующиеся колонки, устаревшая колонка `status` в `details.tsv`, невалидный `row_status`, опечатка в колонке, пустой файл, лишние табы, сдвиг колонок, расхождение `detail.vin != raw.vin`, дубликат `lot_id`, битый `# all` / `observed_at`, несовпадение с `--raw`) — немедленно остановить весь запуск и сообщить в отчёте;
- `1` — диагностировать ошибку и не запускать `publish`.

Что делает `build`:
- валидирует структуру `--raw` и `--details` (до `evaluate_lots` и NHTSA vPIC) и fail-closed полноту покрытия `plan.detail_urls` (до записи снапшота, `state/excluded_lots.json` и `state/vpic_cache.json`, если не передан `--allow-incomplete-details`);
- применяет данные страниц лотов (отсекает выявленных дилеров и скрытые `Rollover/Water/Flood/Fire/Burn` во вторичных повреждениях **до** записи снапшота и реестра, сохраняя отсеянные лоты в `state/excluded_lots.json`);
- записывает CSV `snapshots/<line>/<YYYY-MM-DDTHHMM>Z.csv` в формате `LF`, отсортированный по `lot_id` (22 колонки из `rules/common.yaml`), либо пропускает при `--skip-unchanged`, если CSV идентичен последнему снапшоту;
- определяет новые лоты (`new_lots`), ре-листы уже известных `VIN` (`relisted_lots` — с указанием предыдущих лотов этого `VIN`, их `decision` и `decision_reason`), пропавшие (`diff.disappeared_lots`) и изменившиеся (`diff.changed_lots`) лоты;
- считает воронку отсева.

### Шаг 5. Публикация в реестр и `main` (`publish`) *(конец цикла по `<id>`)*

```bash
python3 tools/monitor.py publish --report /tmp/build_<id>.json
```

*(Для предварительного просмотра используйте `--dry-run`; для отладки без git/push доступны `--no-git` и `--no-push`.)*

Что делает `publish`:
1. **До чтения карточек `registry/`** синхронизирует `main` с `origin/main` (`git fetch origin` и, если `origin/main` ушёл вперёд, `git rebase --autostash origin/main`, без force push) — так изменённые в Шагах 2/4 `state/excluded_lots.json` и `state/vpic_cache.json` не ломают `rebase`, а решения владельца, попавшие в `origin/main` во время сбора, подхватываются без перезаписи.
2. Для каждого прошедшего лота:
   - если `VIN` новый — создаёт статичную карточку `registry/vehicles/<line>/<VIN>.md` (с `provenance`), а для уже существующего VIN обновляет только слабоуверенные поля паспорта через гейткипер `registry.apply_vehicle_facts()` (никогда не перезаписывая подтверждённые факты более высокого ранга);
   - если `lot_id` новый — создаёт карточку `registry/lots/<line>/<lot_id>.md` с `decision: new` и `auction_state` по выдаче (при ре-листе существующего `VIN` новый лот получает пометку о предыдущих лотах этого `VIN`);
   - если `lot_id` уже есть в `registry/lots/` — обновляет **только** слой `listing` (включая `listing.open_questions` — вопросы уровня выдачи), `last_seen_at` и `auction_state` через единый гейткипер ядра `registry.apply_public_auction_state()` (не трогая `media`, `history`, `repair`, `value`, `decision` владельца, финальные `won`/`sold` и защищённые участнические `counteroffer`/`refused` в рамках того же раунда; если у лота в `counteroffer`/`refused` открылась новая будущая дата/время торгов, гейткипер переводит `auction_state` в `upcoming`/`live` и сбрасывает `counteroffer_usd` в `null`).
3. Для лотов из `diff.disappeared_lots`, которые **действительно отсутствуют в сырой выдаче (`raw_lot_ids`)**, **а также** для существующих карточек `registry/lots/`, получивших `not_found` (`404`) на Шаге 3 (`details_not_found`), выставляет `auction_state: disappeared` через гейткипер `apply_public_auction_state`, если текущий статус `upcoming`/`live`, либо `pending_result` у неразобранных (`decision: new` / `rejected`, чтобы отыгравшие лоты уходили из «Новых» на `BOARD.md`). Лоты, оставшиеся на `bid.cars` (и не получившие `404`, но отсеянные фильтрами или подтверждённым паспортом), статусы `sold`/`won`/`not_sold`/`refused`/`counteroffer`, а также `pending_result` у отслеживаемых лотов (`watching`/`bidding`) не перезаписываются.
4. После сохранения карточек делегирует резолв миниатюр для лотов без `media.thumb_url` в [`tools/thumbs.py`](tools/thumbs.py) (`--thumbs-mode auto|off`: единственный писатель слоя `lot.media`; сначала `vinscan.ge` SSR HTML → чистый upstream `vis.iaai.com`/`cs.copart.com` + fallback `vinscan.ge/api/img`; при отсутствии на `vinscan.ge` — вторичный SSR `bid-rider.com`; если и там нет живого upstream — default fallback в локальный WebP `docs/thumbs/<lot_id>.webp` автоматически или через `--thumbs-fallback-dir` / `tools/thumbs.py import-webp`), обновляет обратные таблицы лотов в затронутых карточках `registry/vehicles/` и пересобирает [BOARD.md](BOARD.md). *(Ось **`DESIRE` (`D`)** вычисляется как чистая производная проекция при рендере карточек и доски и в YAML лота не хранится.)*
5. Делает один коммит в `main` (`Snapshot <id> <YYYY-MM-DDTHH:MM>Z: N lots`) со снапшотом (если записан), карточками `registry/`, `BOARD.md`, `docs/thumbs/` (если добавлялись локальные WebP), `state/excluded_lots.json` и `state/vpic_cache.json`, пушит `main`. *(При `--skip-unchanged` дублирующий `.csv` не создаётся, но обновления `last_seen_at` карточек и `BOARD.md` коммитятся штатно.)*

---

## Коды выхода `tools/monitor.py`

| Код | Смысл | Действие агента |
|---:|---|---|
| `0` | Успех | Продолжить пайплайн |
| `1` | Ошибка аргументов / конфига / окружения (в т. ч. попытка запуска `suspended`-поиска) | Диагностировать и сообщить владельцу |
| `2` | Неполный сбор (`All (N)` / `counter_after` отсутствует или не совпал, `--details` не передан или не покрывает все лоты из `plan.detail_urls` без `--allow-incomplete-details`, либо в `row_status=ok` не заполнена `secondary_damage`) | Не сохранять снапшот по этому поиску, отметить «неполный сбор» (и `missing_detail_ids` / `incomplete_secondary_detail_ids` при наличии) в отчёте |
| `3` | Блокировка сайта / Cloudflare / CAPTCHA | Не обходить защиту; в фоновом запуске — **немедленно остановить весь запуск**, в интерактивном — пауза для ручного прохождения владельцем либо стоп |
| `4` | Сломана вёрстка `bid.cars` или структура TSV/JSON (`--raw` / `--details`, `layout_error`) | Остановить запуск, сообщить владельцу с `layout_warnings` |
| `5` | Ошибки при `audit` | Не публиковать изменения до разбора ошибок |

*(Примечание: ошибка `BROWSER_UNAVAILABLE` — например, отсутствие открытого Hub window в Antigravity App — возникает на этапе браузера до запуска `tools/monitor.py`; при ней запуск также немедленно останавливается без изменения файлов, но в отчёте она указывается отдельно от кода `3` Cloudflare.)*

---

## Запреты

- Не менять `rules/`, `searches/`, `AGENTS.md`, этот файл и `decision` владельца в рамках планового запуска мониторинга.
- Не обходить блокировки, Cloudflare и капчи сайта.
- Не делать `force push` в `main` и не создавать ветки `lot/*` или PR ([AGENTS.md](AGENTS.md)).

---

## Итоговый отчёт запуска

В начале сводки указать строку запуска (`Мониторинг (TSV) · делегировано Gemini Neon (Medium)` или `Мониторинг (TSV) · текущая сессия`, если без делегирования), затем по каждому активному поиску вывести компактную сводку в чат:
1. **Воронка и кэш:** `All: N → passed: M` (`excluded: ...`), `cached_hits`, сколько страниц лотов открывалось.
2. **Новые лоты (`new_lots_summary` из вывода `publish`)** — уже отсортированы по `D` убыв. с готовым `thumb_status` (`resolved` / `fallback_local` / `missing` / `skipped`) и готовы для выбора владельцем (`watching` / `rejected`).
3. **Ре-листы известных `VIN` (`relisted_lots`):** новый `lot_id` + ссылка на прошлые лоты этого `VIN` и их решения (`rejected` + причина, `sold` и т. д.).
4. **Исчезнувшие лоты (`disappeared_summary` из вывода `publish`):** разделять реально пропавшие с `bid.cars` (`absent_from_raw: true` или `detail_not_found: true`) и отфильтрованные (`absent_from_raw: false` и `detail_not_found: false`), отдельно выделять лоты в статусах `bidding` / `watching` (идут первыми, требуют уточнения итога торгов).
5. **Изменения по активным лотам (`diff.changed_lots`):** перенос даты торгов, появление/смена `Buy Now`, скачки ставок, смена `sale_status`.
6. **Аномалии и проблемы:** `unknown_vin_codes`, `vin_power_mismatches`, `vpic_rule_suggestions`, `vpic_warnings`, `unverified_sellers`, `details_not_found`, `thumbs_missing`, ошибки кодов `2`/`3`/`4`.
