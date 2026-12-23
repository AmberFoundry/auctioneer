# CHANGELOG

Краткий журнал **системных** изменений репозитория для владельца и агентов (`AmberBeetle`, `CopperHeron`, `SableCobra`). Даты указываются в **UTC**, новые записи — сверху.

## Границы журнала

**Что добавлять:**
- изменения методик и регламентов (`AGENTS.md`, `MONITORING.md`, `HISTORY.md`, `SCORING.md`);
- добавление/изменение поисков и правил отбора (`searches/`, `rules/`);
- изменения инструментов автоматизации, экстракторов, шаблонов, JSON-схем и тестов (`tools/`, `templates/`, `schemas/`, `tests/`).

**Чего НЕ добавлять никогда:**
- плановые снапшоты выдачи (`snapshots/`);
- обновления кэша фактов лотов (`state/lot_facts.json`);
- карточки лотов (`registry/`), открытия/комментарии/мержи/закрытия PR по лотам;
- косметические правки и опечатки, не меняющие правила или поведение инструментов.

Запись добавляется в `CHANGELOG.md` прямо в `main` (вместе с изменением, без PR — см. [AGENTS.md](AGENTS.md)).

---

## 2026-12-23 (UTC)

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
