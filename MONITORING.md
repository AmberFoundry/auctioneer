# Мониторинг лотов bid.cars (Agent Runbook)

Регламент планового мониторинга, спроектированный **специально для ИИ-агентов** (любой агент с браузером для `bid.cars`, Python 3, `git` и `gh`).

Принцип разделения ответственности:
- **Браузер агента** только открывает страницы `bid.cars` и выгружает сырые данные выдачи/карточек в компактный **TSV** (для браузеров без выполнения JS, например облачный браузер Claude) или **JSON** (для браузеров с выполнением JS через `tools/bidcars_extract.js`).
- **Локальный CLI [`tools/monitor.py`](tools/monitor.py)** (только стандартная библиотека Python, без `pip install`) детерминированно делает всё остальное: проверяет полноту `All (N)`, нормализует даты/пробеги/суммы, декодирует VIN, сверяет VIN с мощностью (`HP`), считает `mileage_conf`, фильтрует продавцов и повреждения, кэширует проверенные страницы лотов, дедуплицирует по `lot_id` и `VIN`, собирает `LF`-CSV, считает diff и идемпотентно публикует коммиты/PR по правилам [AGENTS.md](AGENTS.md).

**Не декодируйте VIN вручную, не считайте формулу пробега в уме, не конвертируйте часовые пояса и не форматируйте CSV/карточки/PR руками** — используйте CLI.

---

## Выбор браузера для `bid.cars` (Cloudflare)

На практике `bid.cars` защищён Cloudflare, который часто блокирует облачные песочницы и встроенные webview/Chromium (из-за нестандартного `User-Agent` и списка брендов без `Google Chrome`).

Общее правило для всех агентов: если появилась проверка Cloudflare/CAPTCHA — **не пытайтесь её обходить**, остановитесь и сообщите в отчёте (код `3`).

### Antigravity (Gemini)

- **`Remote` (облачная песочница):** встроенный браузер получает `HTTP 403` от Cloudflare на `bid.cars` (проверено 22.12.2026) — для сбора `bid.cars` не подходит.
- **`This Computer` в Antigravity App (личный Google Account):** локальный встроенный браузер с домашнего IP проходит Cloudflare на `bid.cars` (проверено 23.12.2026 на выдаче `vw-tiguan-2022-2024` `All (35)` и страницах лотов IAAI/Copart, `HTTP 200`; если окно теряет фокус и появляется проверка — доступна пауза и интерактивный перехват вкладки). **Ограничение:** встроенный браузер App не поддерживает выполнение произвольного JS (`page.evaluate`), поэтому для него подходит сбор через DOM/TSV (**Режим A**), а не прямой запуск `tools/bidcars_extract.js` внутри страницы. При включённом *Remote Control* (`Settings → Environments`) можно запускать и контролировать с телефона или `antigravity.google.com`.
- **`This Computer` в Antigravity CLI (`agy`) / Antigravity IDE + `/browser`:** подключается напрямую к установленному Google Chrome (v144+) через Chrome DevTools MCP (`chrome://inspect/#remote-debugging` → *Allow remote debugging*). Настоящий Chrome + полный JS-eval (**Режим B**, `tools/bidcars_extract.js` с откалиброванными селекторами `tools/bidcars_selectors.json`) — оптимальный и самый устойчивый к Cloudflare вариант.

### Claude

- **Предпочтительно (без JS-eval):** облачный браузер Claude → используйте **Режим A (компактный TSV)** ниже.
- **Оптимально (с JS-eval):** настоящий Chrome с расширением *Claude in Chrome* → используйте **Режим B (`tools/bidcars_extract.js`)**: минимальный расход токенов и автоматическая прокрутка/парсинг.
- Встроенный браузер приложения Claude часто зацикливается на проверке Cloudflare.

---

## Компоненты и источники правды

| Файл | Назначение |
|---|---|
| `searches/<id>.yaml` | URL выдачи и фильтры конкретного поиска |
| `rules/common.yaml` | Машиночитаемые общие правила (продавцы, документы, повреждения, схема CSV) |
| `rules/<модель>.yaml` | Машиночитаемые таблицы VIN, мощностей и алиасов комплектаций |
| `rules/*.md` | Пояснения, примеры и источники (справочно; приоритет у YAML) |
| `tools/bidcars_extract.js` | Браузерные экстракторы (`extractSearch`, `extractLotDetail`, `inspectDom`) для Режима B (с JS-eval) |
| `tools/bidcars_selectors.json` | Калибруемые CSS-селекторы `bid.cars` (при `calibrated: false` работают семантические якоря) |
| `tools/monitor.py` | Детерминированный CLI: `plan`, `build`, `publish`, `init-cache`, `audit` (принимает `.tsv` и `.json`) |
| `state/lot_facts.json` | Кэш подтверждённых фактов со страниц лотов (`Seller`, `Secondary Damage`, `Airbags`, `Keys`) |
| `templates/lot_card.md`, `templates/lot_pr.md` | Канонические шаблоны карточки лота и описания PR |
| `schemas/raw_search.schema.json`, `schemas/raw_lot_details.schema.json` | JSON-контракт для Режима B |

### Однократная калибровка селекторов DOM (только для Режима B)

Если в [`tools/bidcars_selectors.json`](tools/bidcars_selectors.json) стоит `"calibrated": false`, `tools/bidcars_extract.js` работает на семантических якорях. При первом запуске в браузере с поддержкой JS-eval (например, Chrome + расширение):
1. Выполнить `window.AuctioneerExtract.inspectDom()` на странице выдачи и на странице лота.
2. Зафиксировать точные CSS-селекторы в `tools/bidcars_selectors.json`, выставить `"calibrated": true` и закоммитить в `main`.

---

## Алгоритм запуска (для каждого `searches/<id>.yaml`)

### Шаг 0. Синхронизация и быстрая самопроверка

```bash
git fetch origin && git checkout main && git rebase origin/main
python3 tools/monitor.py audit --offline
```

Если `audit --offline` завершился с кодом `5` — остановиться и сообщить владельцу об ошибке в правилах/снапшотах.

### Шаг 1. Сбор сырой выдачи в браузере

Открыть `site.url` из `searches/<id>.yaml`. Если видна проверка Cloudflare/CAPTCHA — остановиться и сообщить.

#### Режим A — браузер БЕЗ запуска JS (облачный браузер Claude и аналоги)
1. Прокрутить выдачу и нажать «Load More...» до загрузки всех карточек (сравнить число карточек со счётчиком `All (N)`).
2. Записать все собранные карточки (без ручной фильтрации!) в компактный TSV `/tmp/raw_<id>.tsv` — **в ~4 раза экономичнее JSON по токенам**:
   ```tsv
   # all=68 observed_at=2026-12-22T20:50:00Z
   lot_id	vin	hp	mileage	seller	seller_approved	sale_doc	export_ok	location	damage	status	est	auction_start	bid	buy_now	sale_status	url
   0-46784995	WA1BAAFY5M2007295	261HP	47,120 mi Actual	Progressive Casualty Insurance	yes	Salvage (OH)	yes	Columbus (OH)	Collision | Front end	Run and Drive	$10,160 - $13,910	2026-12-23 14:30 GMT	$7,100		upcoming	https://bid.cars/en/lot/0-46784995/2021-Audi-Q5-WA1BAAFY5M2007295
   ```
   - Заголовок `# all=<N>` **обязателен** (без него `monitor.py` вернёт код `2`).
   - `seller_approved` и `export_ok`: `yes` / `no` / `?` (не путать галочку у `Sale doc.` с галочкой у `Seller`).
   - `monitor.py` сам приведёт `mileage` (`15k`, `15,400 mi Actual`), `est` (`$7,330 - $12,960`), `bid`/`buy_now` (`$7,100`), смещение времени (`GMT+1` → `GMT`), `auction` (по префиксу `0-`/`1-`) и `year` (по 10-й позиции VIN). Пустые необязательные колонки можно оставлять пустыми.

#### Режим B — браузер С запуском JS (Chrome + расширение / Playwright / DevTools)
1. Подгрузить [`tools/bidcars_extract.js`](tools/bidcars_extract.js) и прочитать `tools/bidcars_selectors.json`.
2. Выполнить `await window.AuctioneerExtract.extractSearch({ selectors })` — скрипт сам проверит Cloudflare, догрузит выдачу, сверит `All (N)` (с 1 ретраем при дрейфе) и проверит целостность разметки.
3. Сохранить результат в `/tmp/raw_<id>.json`.

### Шаг 2. Фаза 1 — фильтрация и минимальный список страниц лотов (`plan`)

```bash
python3 tools/monitor.py plan \
  --search <id> \
  --raw /tmp/raw_<id>.tsv \   # или /tmp/raw_<id>.json
  --out /tmp/plan_<id>.json
```

Команда отсекает неподходящие `trim/engine/body/drive`, первичные исключаемые повреждения и явно не-страховых продавцов, проверяет кэш `state/lot_facts.json` и историю всех PR (`state=all`, ветки `lot/*`, `registry/`) по **`lot_id` и `VIN`**.

Проверить код выхода (`$?`):
- `0` — перейти к шагу 3;
- `2` (`incomplete`) — неполный сбор `All (N)`; снапшот не сохранять, PR не открывать, отметить в отчёте и перейти к следующему поиску;
- `3` (`blocked`) — блокировка/капча сайта; **немедленно остановить весь запуск** и сообщить в отчёте;
- `4` (`layout_error`) — сломалась вёрстка `bid.cars`; остановить запуск и приложить `layout_warnings` в отчёте.

### Шаг 3. Фаза 2 — дообогащение страниц лотов (только `plan.detail_urls`)

В `plan.detail_urls` попадают **только**:
- лоты без подтверждённого продавца в выдаче (`seller: ---` или неясный бейдж), которых ещё нет в кэше и которые не отклонены ранее по `lot_id`/`VIN`;
- действительно новые кандидаты на PR, у которых ещё не проверено `Secondary Damage`.

На повторных запусках список обычно состоит из 0–3 URL (вместо 20–40).

- Если `plan.detail_urls` пуст — шаг пропускается (флаг `--details` в шаге 4 не передаётся).
- **Режим A (без JS-eval):** открыть каждый URL из `plan.detail_urls`, прочитать блок `Vehicle information` и записать `/tmp/details_<id>.tsv`:
  ```tsv
  lot_id	vin	seller	seller_approved	sale_doc	export_ok	primary_damage	secondary_damage	status	airbags	keys
  1-81707936	WA1DECF32R1157505	No information	yes	Cert of title-salvage (OH)	yes	Front end	None	Run and Drive	Intact	Present
  ```
- **Режим B (с JS-eval):** на каждой странице выполнить `window.AuctioneerExtract.extractLotDetail({ selectors })` и сохранить `/tmp/details_<id>.json` (`{"schema_version": 1, "observed_at": "<UTC ISO>", "lots": [...]}`).
- Если на любой странице получена блокировка Cloudflare/CAPTCHA — остановиться и сообщить в отчёте.

### Шаг 4. Сборка снапшота, обновление кэша и расчёт diff (`build`)

```bash
python3 tools/monitor.py build \
  --search <id> \
  --raw /tmp/raw_<id>.tsv \       # или .json
  --details /tmp/details_<id>.tsv \  # или .json; опустить, если шаг 3 не требовался
  --write-snapshot \
  --update-cache \
  --skip-unchanged \
  --out /tmp/build_<id>.json
```

*(Если шаг 3 не требовался, опустить `--details`.)*

Что делает `build`:
- применяет данные страниц лотов (отсекает выявленных дилеров/не-страховых и скрытые `Rollover/Water/Flood/Fire/Burn` во вторичных повреждениях **до** записи снапшота и PR);
- обновляет `state/lot_facts.json` (кэширует подтверждённых страховщиков, `likely_insurance`, `non_insurer` и `secondary_damage`; никогда не кэширует `unverified`);
- записывает CSV `snapshots/<id>/<YYYY-MM-DDTHHMM>Z.csv` в формате `LF`, отсортированный по `lot_id` (22 колонки из `rules/common.yaml`: 20 базовых + `secondary_damage`, `sale_status`), либо пропускает запись при `--skip-unchanged`, если CSV идентичен последнему снапшоту;
- проверяет новизну каждого лота по **`lot_id` и `VIN`**:
  - отклонённый ранее `VIN` (закрытый PR, даже с удалённой веткой) под новым `lot_id` **не** попадает в `new_for_pr`, а выносится в `relisted_rejected_vins`;
  - активный `VIN` под новым `lot_id` выносится в `relisted_active_vins`;
- считает полную воронку отсева и diff к последнему снапшоту (`disappeared_lots`, `changed_lots`).

### Шаг 5. Идемпотентная публикация (`publish`)

```bash
python3 tools/monitor.py publish --report /tmp/build_<id>.json
```

*(Для предварительного просмотра без записи в git/GitHub используйте `--dry-run`.)*

Что делает `publish`:
1. Обновляет `main` (`git fetch origin && git rebase origin/main`, без force push).
2. Коммитит снапшот и обновлённый `state/lot_facts.json` в `main` с заголовком `Snapshot <id> <YYYY-MM-DDTHH:MM>Z: N lots` и воронкой отсева в теле коммита, пушит `main`.
3. Для каждого лота из `new_for_pr` повторно проверяет отсутствие ветки/PR (идемпотентность при обрыве посреди запуска), создаёт ветку `lot/<lot_id>` во временном `git worktree`, рендерит `registry/<id>/<lot_id>.md` из `templates/lot_card.md`, пушит ветку и открывает PR из `templates/lot_pr.md` с меткой `iaai` (`0-`) или `copart` (`1-`) и автоматическим REST-fallback при HTTP 403 по GraphQL.

---

## Коды выхода `tools/monitor.py`

| Код | Смысл | Действие агента |
|---:|---|---|
| `0` | Успех | Продолжить пайплайн |
| `1` | Ошибка аргументов / конфига / окружения | Диагностировать и сообщить владельцу |
| `2` | Неполный сбор (`All (N)` не совпал) | Не сохранять снапшот по этому поиску, отметить «неполный сбор» в отчёте |
| `3` | Блокировка сайта / Cloudflare / CAPTCHA | **Немедленно остановить запуск**, не пытаться обходить, сообщить в отчёте |
| `4` | Сломана вёрстка `bid.cars` (`layout_error`) | Остановить запуск, сообщить владельцу с `layout_warnings` |
| `5` | Ошибки при `audit` | Не публиковать изменения до разбора ошибок |

---

## Запреты

- Не менять `rules/`, `searches/`, `AGENTS.md`, этот файл, существующие карточки и чужие ветки в рамках планового запуска мониторинга.
- Не обходить блокировки, Cloudflare и капчи сайта.
- Не делать `force push` в `main` и не открывать PR ни на что, кроме карточки одного лота ([AGENTS.md](AGENTS.md)).
- Коммиты и PR — строго от агентского аккаунта, под которым работает агент.

---

## Итоговый отчёт запуска (и сигналы для `HISTORY.md` / `SCORING.md`)

По каждому поиску из `build_<id>.json` и `publish` вывести компактную сводку:
1. **Воронка и кэш:** `All: N → passed: M` (`excluded: ...`), сколько лотов взято из кэша (`cached_hits`) и сколько страниц лотов открывалось.
2. **Новые PR (`new_for_pr`):** список ссылок на открытые PR — готовы для разбора по [HISTORY.md](HISTORY.md) и [SCORING.md](SCORING.md).
3. **Исчезнувшие лоты (`diff.disappeared_lots`):** пропали из выдачи относительно прошлого снапшота — кандидаты на проверку `sold` / `relisted` по [HISTORY.md](HISTORY.md).
4. **Изменения по активным лотам (`diff.changed_lots`):** перенос даты торгов, появление/смена `Buy Now`, скачки ставок, смена `sale_status`.
5. **Ре-листы и аномалии:**
   - `relisted_rejected_vins` (отклонённый VIN всплыл под новым `lot_id` — PR не открывался) и `relisted_active_vins`;
   - `unknown_vin_codes` и `vin_power_mismatches` (кандидаты на пополнение `rules/<модель>.yaml`);
   - `unverified_sellers` (если страницы лотов не удалось догрузить).
6. **Проблемы запуска:** если поиск остановился по коду `2`/`3`/`4` — точная причина.
