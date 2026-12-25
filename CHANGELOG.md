# CHANGELOG

Краткий журнал **системных** изменений репозитория для владельца и агентов (`AmberBeetle`, `CopperHeron`, `SableCobra`). Даты указываются в **UTC**, новые записи — сверху.

## Границы журнала

**Что добавлять:**
- изменения методик и регламентов (`AGENTS.md`, `SEARCH.md`, `LOTS.md`, `MONITOR.md`, `HISTORY.md`, `DESIRE.md`, `REPAIR.md`, `VALUE.md`);
- добавление/изменение поисков и правил отбора (`searches/`, `rules/`);
- изменения инструментов автоматизации, экстракторов, шаблонов, JSON-схем и тестов (`tools/`, `templates/`, `schemas/`, `tests/`).

**Чего НЕ добавлять никогда:**
- плановые снапшоты выдачи (`snapshots/`);
- обновления `registry/`, `BOARD.md`, `state/excluded_lots.json` и `state/source_metrics.json`;
- решения владельца по лотам;
- косметические правки и опечатки, не меняющие правила или поведение инструментов.

Запись добавляется в `CHANGELOG.md` прямо в `main` (см. [AGENTS.md](AGENTS.md)).

---

## 2026-12-25 (UTC)

- **Регламент перевода лотов между состояниями ([`LOTS.md`](LOTS.md)):** добавлена отдельная инструкция для агентов по жизненному циклу лота (`decision`, `auction_state`, карта переходов `ALLOWED_DECISION_TRANSITIONS`, инвариант участнических статусов `counteroffer`/`refused`/`won` при `decision: bidding`, справочник флагов `tools/registry.py decide` и команды-рецепты); добавлены ссылки в [`AGENTS.md`](AGENTS.md) и [`README.md`](README.md).
- **Приостановка поиска `audi-q3-2021-2024` (`status: suspended`):** в [`searches/audi-q3-2021-2024.yaml`](searches/audi-q3-2021-2024.yaml) поиск переведён в `suspended` по решению владельца (совет посредника: невысокая ликвидность Q3 на рынке Грузии и риск продажи с дисконтом против более ликвидных Tiguan/Q5); пересобран [`BOARD.md`](BOARD.md), карточки, правила и снапшоты Q3 сохранены в архиве.
- **Герметичность фикстур автотестов (`tests/`):** временные копии `searches/*.yaml` в [`tests/test_history.py`](tests/test_history.py), [`tests/test_monitor.py`](tests/test_monitor.py), [`tests/test_registry.py`](tests/test_registry.py) и [`tests/test_scoring.py`](tests/test_scoring.py) теперь принудительно нормализуются к `status: active`, чтобы приостановка реальных поисков не ломала юнит-тесты; добавлен тест `test_plan_skips_new_lots_of_suspended_search_but_keeps_watching`.

## 2026-12-24 (UTC)

- **Переход от «1 лот = 1 PR» к SSOT-реестру `registry/vehicles/` + `registry/lots/` и `BOARD.md`, жизненный цикл поисков и разделение осей `D`/`R`/`V`:**
  - **Управление поисками (гипотезами):** добавлен регламент [`SEARCH.md`](SEARCH.md) и поле `status` (`draft | active | suspended | retired`) + `line` в `searches/*.yaml`; изменение критериев и приостановка поиска работают динамически поверх реестра без удаления карточек и без поломки аудита исторических снапшотов.
  - **Чистая 3NF-модель SSOT в `main`:** упразднены ветки `lot/*`, PR на лоты, `git worktree` и дублирующие `state/lot_facts.json`, `state/lot_history.json`, `state/lot_scoring.json`. Единый источник правды — статичные паспорта автомобилей `registry/vehicles/<line>/<VIN>.md` (без статусов решения) и самостоятельные карточки лотов `registry/lots/<line>/<lot_id>.md` (связь по `vin`), а [`BOARD.md`](BOARD.md) генерируется автоматически. В `state/` остались только `state/source_metrics.json` и кэш отсеянных лотов `state/excluded_lots.json`.
  - **Модель статусов лота:** разделены `decision` владельца (`new | watching | bidding | rejected` с картой переходов) и `auction_state` (публичные `upcoming | live | pending_result | not_sold | sold | disappeared` + защищённые от затирания участнические `counteroffer | refused | won` при `decision: bidding`).
  - **Документация и независимые оси оценки:** `MONITORING.md` переименован в [`MONITOR.md`](MONITOR.md); `SCORING.md` разделён на три независимых документа [`DESIRE.md`](DESIRE.md), [`REPAIR.md`](REPAIR.md) и [`VALUE.md`](VALUE.md); обновлены [`AGENTS.md`](AGENTS.md), [`HISTORY.md`](HISTORY.md), [`README.md`](README.md) и шаблоны `templates/`.
  - **CLI и тесты:** добавлен сериализатор `dump_yaml` в [`tools/mini_yaml.py`](tools/mini_yaml.py) и ядро реестра [`tools/registry.py`](tools/registry.py) (`list-searches`, `board`, `decide`, `reconcile`, `audit`); переведены [`tools/monitor.py`](tools/monitor.py), [`tools/history.py`](tools/history.py) и [`tools/scoring.py`](tools/scoring.py) (с независимыми командами `desire`, `repair`, `value` / `--axis`) на работу с `registry/` в `main`; мигрированы все 113 автомобилей и 113 лотов из веток `origin/lot/*`; обновлены и расширены автотесты (`tests/test_registry.py`, `test_monitor.py`, `test_history.py`, `test_scoring.py`).

## 2026-12-23 (UTC)

- **Калибровка методики скоринга `SCORING.md` и детерминированный CLI `tools/scoring.py`:**
  - переработана методика [`SCORING.md`](SCORING.md): удалены версионирование профилей (`v0.1`) и формальные статусы `Decision`, добавлены откалиброванные профили `D` для всех трёх линеек (`audi-q5-2021-2024`, `audi-q3-2021-2024`, `vw-tiguan-2022-2024` с `w_year = 0%` внутри поколения и учётом пакетов Window Sticker), структурирован `R` в 3 слоя (нетехнические гейты, распознавание аварийных пиктограмм приборной панели, карта повреждённых/отсутствующих элементов кузова + опциональный R&D-трек 3D-реконструкции, операционные рубрики 5 узлов) и добавлена экономика ввоза в Грузию (`V`: сборы Copart/IAAI, доставка США → Батуми/Поти с тарифами BICT/грузинских логистов, растаможка по Закону № 1477 с проверкой 6-летней ступеньки для MY2021 и поправка на рынок `myauto.ge` с фактором VIN);
  - добавлены машиночитаемые правила [`rules/scoring.yaml`](rules/scoring.yaml), схема визуальных/экономических наблюдений [`schemas/raw_scoring.schema.json`](schemas/raw_scoring.schema.json), zero-dependency CLI [`tools/scoring.py`](tools/scoring.py) (`plan`, `build`, `calc-v`, `publish` с неконфликтующими HTML-маркерами `<!-- scoring:... -->` и сохранением единого комментария PR, `audit`) и автотесты [`tests/test_scoring.py`](tests/test_scoring.py) (10 unit/E2E тестов);
  - в [`tools/history.py`](tools/history.py) исправлен офлайн-фолбэк `discover_target_lots` для веток `lot/<lot_id>`, чтобы при наличии смерженных карточек в `main/registry/` выбиралась карточка именно целевого `lot_id`.
- **Эмпирическая калибровка `Seller Reserve` (`VinScan.ge` + `Copart`):** после завершения Live по лоту `1-78334576` официальный интерфейс Copart показал `Seller Minimum: $12,259`, до доллара совпавший с предаукционным `Seller reserve: $12,259` на `VinScan.ge` (при отсутствии `Buy Now`). В [`rules/history_sources.yaml`](rules/history_sources.yaml) и [`HISTORY.md`](HISTORY.md) вес `vinscan.weights.seller_reserve` поднят с `0.35` до `0.80` (с сохранением предохранителя `reserve_conflates_buy_now` при совпадении с `Buy Now`), а `copart.weights.seller_reserve` поднят до `1.00` (для явных авторизованных/постаукционных значений); добавлен регрессионный тест в [`tests/test_history.py`](tests/test_history.py).
- **Калибровка порядка доменов, веса `Bid Rider` и правила повторного CF-запроса по итогам пакетного прогона (20 лотов):**
  - в [`rules/history_sources.yaml`](rules/history_sources.yaml) и [`tools/history.py`](tools/history.py) (`plan`) порядок Прохода 1 перестроен на `vinscan` → `finalbid` → `statvin` → `copart` → `iaai`, а `bidcars` переведён в Проход 2 (эскалация по прошлым раундам и конфликтам), что сокращает число обращений к `bid.cars` на ~85–90%;
  - вес `bid_rider.weights.current_bid` откалиброван с `0.65` до `0.55`, чтобы первичный `Copart` (`1.00`) автоматически перекрывал отстающие в день торгов ставки `Bid Rider` без ложного конфликта (добавлен тест в [`tests/test_history.py`](tests/test_history.py));
  - в `HISTORY.md` (§4.8) и `rules/history_sources.yaml` (`cf_challenge_policy.max_prompts_per_run: null`) закреплено правило: при повторном появлении CF/Imperva агент не пропускает домен самовольно, а зовёт владельца столько раз, сколько потребуется (пропуск только по явному сигналу владельца или тайм-ауту 10 мин).
- **Детерминированный CLI истории `tools/history.py`, схема и автотесты (Этап 2):**
  - добавлена JSON-схема сырых наблюдений [`schemas/raw_history.schema.json`](schemas/raw_history.schema.json) (также поддерживается компактный TSV);
  - реализован zero-dependency CLI [`tools/history.py`](tools/history.py) с подкомандами `plan` (обнаружение активных `MERGED` + `OPEN` лотов, фильтрация и группировка запросов по доменам с учётом `--env`), `fetch-http` (прямой HTTP-сбор `Bid Rider` без браузера), `build` (нормализация денег без смешения `$0`/`null`, парсинг TZ с переводом в `GMT` + `Asia/Tbilisi`, применение `guards` и движка весов/фидов, дедупликация раундов, расчёт diff `было → стало`, обновление `state/lot_history.json` и `state/source_metrics.json`, рендер Markdown-таблиц и сводки), `publish` (гибкая маршрутизация `MERGED` в `main` / `OPEN` в `lot/<lot_id>` worktree + перевод frontmatter `status: active` → `status: sold` + единый комментарий PR и метки `history`/`sold`), `rank-sources` и `audit`;
  - добавлен набор автотестов [`tests/test_history.py`](tests/test_history.py) (8 unit/E2E тестов) и описание CLI-команд в `HISTORY.md`.
- **Реестр источников истории, скоринг и редизайн `HISTORY.md` (Этап 1, `a83579e`):**
  - добавлен машиночитаемый реестр всех 33 источников [`rules/history_sources.yaml`](rules/history_sources.yaml) без исключения каких-либо площадок: числовые веса доверия (`0.00–1.00`) по 7 показателям (`current_bid`, `buy_now`, `seller_reserve`, `sale_type`, `event_time`, `final_bid_and_status`, `rounds_history`), `feed_group`, пререквизиты среды/IP (`local_browser`, `cloud_browser`, `http_direct`) и эмпирические предохранители (`guards`: `reserve_conflates_buy_now` для `VinScan.ge`/`RCMotorsports`, `history_omits_unsold_bids` + `provides_iaai_item_id` для `FinalBid`, `detail_countdown_widget_drift` для `BidCars`, `vincheck_duplicates_round` для `Leśniewski`, `stale_bid_carryover_risk` для `USAuto`, `unlabeled_tz_cet` для `AtlanticMOTO`);
  - в `HISTORY.md` заменён механический обход всех 33 сайтов на 3-ступенчатый бюджет опроса, унифицированы правила отметок достоверности (§4.8 + §6) с привязкой к весам и `feed_group`, закреплён протокол интерактивной паузы до 10 мин на Cloudflare/Imperva/CAPTCHA (с группировкой по доменам и без снижения скора качества при недоступности среды/капчи), описана гибкая публикация для обоих активных состояний (`OPEN` PR в ветку `lot/<lot_id>` и `MERGED` PR коммитом в `main` с обязательным обновлением `status: active` → `status: sold` во frontmatter при подтверждённой продаже) и хранение машиночитаемых баз `state/lot_history.json` и `state/source_metrics.json` в `main`.
- **Калибровка живого DOM `bid.cars` (`412e9c7`):** откалиброваны CSS-селекторы в `tools/bidcars_selectors.json` (`calibrated: true`) на реальной выдаче (`All (35)` и `All (483)`) и 3 страницах лотов IAAI/Copart; исправлены крайние случаи парсинга живого HTML в `tools/bidcars_extract.js` (включая разделение бейджей `Seller Approved` и `Sale Document Export possible`); добавлены регрессионные тесты в `tests/test_extract.mjs`. В `MONITORING.md` зафиксировано, что встроенный браузер Antigravity App (`This Computer`) проходит Cloudflare (`HTTP 200`), но не поддерживает `page.evaluate` (использует Режим A / TSV), а Режим B с прямым JS-eval работает через локальный Chrome (`agy` CLI / IDE).
- **Раздел браузеров для Antigravity (`ba0a37f`):** в `MONITORING.md` добавлен отдельный блок `### Antigravity (Gemini)` рядом с блоком `### Claude` (с явной фиксацией блокировки `HTTP 403` Cloudflare в облачной песочнице `Remote`).
- **Журнал системных изменений:** добавлен `CHANGELOG.md` и жёсткие правила его ведения в `AGENTS.md`.

## 2026-12-22 (UTC)

- **Режим без JS-eval для облачных и встроенных браузеров (`41c9aa0`):** `tools/monitor.py` научился автоопределять и принимать компактный TSV (`--raw` / `--details`) с обязательной проверкой заголовка `# all=<N>` и умными нормализаторами пробега, сумм USD, диапазонов оценки, мощности `HP`, смещений `GMT±N` и флагов `yes/no/?`. В `MONITORING.md` описаны два режима сбора: **Режим A (TSV без JS-eval)** и **Режим B (`bidcars_extract.js` с JS-eval)**.
- **Переход на агентский пайплайн мониторинга (`fa4fc07`):**
  - вынесены машиночитаемые правила отбора и таблицы VIN в `rules/common.yaml`, `rules/audi-q3-2021-2024.yaml`, `rules/audi-q5-2021-2024.yaml`, `rules/vw-tiguan-2022-2024.yaml` (со ссылками из `rules/*.md` и `searches/*.yaml`);
  - добавлен zero-dependency Python CLI `tools/monitor.py` (`plan`, `build`, `publish`, `init-cache`, `audit`) + `tools/mini_yaml.py`: двухфазная фильтрация, кэш проверенных страниц лотов `state/lot_facts.json` (инициализирован на 85 подтверждённых лотах), дедупликация по `lot_id` + `VIN` (включая закрытые PR с удалёнными ветками), перекрёстная сверка `VIN ↔ HP`, воронка отсева, `LF`-CSV (+2 колонки `secondary_damage`, `sale_status`), diff снапшотов (`disappeared_lots`, `changed_lots`), идемпотентный `publish` через `git worktree` с REST-fallback;
  - добавлены браузерный экстрактор `tools/bidcars_extract.js`, конфиг селекторов `tools/bidcars_selectors.json`, канонические шаблоны `templates/lot_card.md` и `templates/lot_pr.md` (убрана битая ссылка на удалённую ветку `lot/1-78855956`), JSON-схемы `schemas/` и автотесты `tests/test_monitor.py`, `tests/test_extract.mjs`;
  - переписан `MONITORING.md` как агентский runbook с кодами выхода (`0`–`5`).
- **Методика аукционной истории `HISTORY.md` (`4acbf8d`, `a7de9ed`, `fda32de`–`73e7cac`):** добавлена и доработана методика восстановления истории торгов по VIN, реестр источников и доверия по полям, хранение времени в GMT, ручной запуск, публикация результатов в карточку лота и единый итоговый комментарий PR, метки `history` и `sold`.
- **Новый поиск `audi-q3-2021-2024` (`dd46fed`, `11b5c97`):** добавлены поиск и расшифровка VIN Audi Q3 (по 34 лотам).
- **Расширение поиска `audi-q5-2021-2024` (`e29f495`):** включены все комплектации (`Premium`, `Premium Plus`, `Prestige`) и моторы `40`/`45 TFSI` (без `55 TFSI e` и `Sportback`).
- **Регламент `AGENTS.md` и скоринг `SCORING.md` (`ef1c92b`, `8b33562`, `2ae5286`, `4e109e9`):** зафиксировано правило «1 PR = 1 лот, всё остальное коммитом в `main`», метки площадок `iaai`/`copart`, снят запрет на merge/close PR лотов, добавлена методика скоринга v0.1 с профилем Audi Q5.

## 2026-12-21 (UTC)

- **Старт репозитория (`e927c00`, `6b554d0`, `f3b091b`, `ddcea16`, `94e0a11`):** базовые общие правила `rules/common.md`, первые поиски и VIN-таблицы для `vw-tiguan-2022-2024` и `audi-q5-2021-2024`, первая версия `MONITORING.md`.
