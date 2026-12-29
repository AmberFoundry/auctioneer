# AGENTS.md — правила для всех агентов в этом репозитории

Прочитай целиком до первого коммита. Правила обязательны для каждого агента и каждого человека, который работает от имени агента.

## Главное правило

**Единственная рабочая ветка — `main`. PR и ветки на лоты не используются.**

Все данные реестра, снапшоты, правила, поиски и методики хранятся и обновляются обычными коммитами прямо в `main`.

- Запрещено создавать ветки `lot/*` и открывать PR на лоты, документы или «черновики».
- **Force push в `main` запрещён.** История `main` не переписывается никем, кроме владельца репозитория.

## Единый источник правды (SSOT)

Реестр разделён на две независимые сущности в `main`:

- **`registry/vehicles/<line>/<VIN>.md`** — SSOT автомобиля (статичный паспорт `make`, `model`, `year`, `manufacture_year`, `trim`, `engine`, `body`, `drive`, `confirmed_packages`, `provenance` и внешние архивные раунды, не имеющие своей карточки лота; изменения паспорта проходят только через монотонный гейткипер `tools/registry.py:apply_vehicle_facts`). У `VIN` нет статусов решения; карточка создаётся один раз и остаётся в реестре навсегда.
- **`registry/lots/<line>/<lot_id>.md`** — SSOT конкретного выставления (лота), связанного с автомобилем по полю `vin` (`schema_version: 3`, принцип Single Writer). Содержит слой владельца (`decision`, `decision_reason`, `decision_at`, `v_limit_usd`, `counteroffer_usd`), `auction_state` (гейткипер `apply_public_auction_state` / `apply_owner_decision`), доменные блоки `listing` (включая `listing.open_questions` — только `MONITOR`), `media` (только `THUMBS`), `history` (включая `iaai_item_id` — только `HISTORY`), `repair` (только `REPAIR`) и `value` (только `VALUE`). Ось **`desire` (`D`)** и объединённые открытые вопросы/предупреждения (`passport` / `listing` / `history` / `repair` / `staleness`) не хранятся в YAML лота, а вычисляются чистыми производными проекциями ядра `tools/registry.py`.
- **`BOARD.md`** — регламент компонента `BOARD`: чистая read-only **JSON-проекция** доски (`tools/registry.py board` / `export-json` → `docs/data.json`, не коммитится в `main` и добавлена в `.gitignore`; данные доски не хранятся в Markdown).
- **`state/`** — только глобальные/технические файлы вне конкретных карточек: `state/source_metrics.json` (статистика источников истории) и `state/excluded_lots.json` (кэш отсеянных на фильтрации не-подходящих лотов).

## Границы полномочий: `decision` vs `auction_state`

- **`decision`** (`new | watching | bidding | rejected`), **`v_limit_usd`**, **`counteroffer_usd`** и ручной блок `## Заметки` — слой решений владельца (`Human Authority Boundary`). **Меняет только владелец** (или агент по прямому указанию владельца через `tools/registry.py decide` / `apply-batch`; карта переходов и команды-рецепты — в [LOTS.md](LOTS.md)). Автономные агенты (`MONITOR`, `TRIAGE`, `HISTORY`, `DESIRE`, `REPAIR`, `VALUE`, `THUMBS`) **никогда не перезаписывают** эти поля самовольно (кроме автосброса `counteroffer_usd` ядром `apply_public_auction_state` при выходе из `counteroffer` по новому будущему раунду).
- **`auction_state`** разделён на два уровня:
  - *публичные* (`upcoming | live | pending_result | not_sold | sold | disappeared`) — обновляются через единый гейткипер `tools/registry.py:apply_public_auction_state` по фактам площадок;
  - *участнические* (`counteroffer | refused | won`, только при `decision: bidding`) — фиксируются **только со слов владельца**. Агенты `HISTORY` / `MONITOR` **никогда не затирают** `won`, `counteroffer` или `refused` менее точными публичными статусами (`sold` / `pending_result` / `not_sold`) в рамках того же раунда.
- Не трогай `rules/`, `searches/`, `AGENTS.md`, `GIT.md`, `BOARD.md`, `SEARCH.md`, `LOTS.md`, `MONITOR.md`, `THUMBS.md`, `TRIAGE.md`, `HISTORY.md`, `DESIRE.md`, `REPAIR.md`, `VALUE.md` без прямого указания владельца.

## Как коммитить в `main`

1. Перед локальной записью обнови `main` с GitHub через компонент `GIT` (`python3 tools/git_sync.py sync`, см. [GIT.md](GIT.md)) либо `git fetch origin` и `git rebase origin/main` на чистом рабочем дереве (без `--autostash`).
2. **Принцип «фаза коммитит только свои файлы»:** публикуй строго список изменённых файлов своей фазы (`python3 tools/git_sync.py publish --from-report <report.json>` или `--files ...`); сводная доска (`docs/data.json`) является производной JSON-проекцией и в `main` не коммитится.
3. Коммить только свои изменения и только то, о чём просил владелец.
4. Push обычный. Force push в `main` запрещён.

## Журнал изменений (`CHANGELOG.md`)

При любом значимом системном изменении в `main` добавляй короткую запись в [CHANGELOG.md](CHANGELOG.md) (в том же коммите, дата в UTC, новые записи сверху).

- **Добавлять:** изменения методик и регламентов (`AGENTS.md`, `GIT.md`, `BOARD.md`, `SEARCH.md`, `LOTS.md`, `MONITOR.md`, `THUMBS.md`, `TRIAGE.md`, `HISTORY.md`, `DESIRE.md`, `REPAIR.md`, `VALUE.md`), поисков и правил (`searches/`, `rules/`), инструментов, шаблонов, схем и тестов (`tools/`, `templates/`, `schemas/`, `tests/`).
- **НЕ добавлять никогда:** плановые снапшоты (`snapshots/`), обновления `registry/`, `state/excluded_lots.json`, `state/vpic_cache.json` и `state/source_metrics.json`, решения владельца по лотам, мелкие опечатки без изменения правил или поведения.

## Коротко

- Все изменения → коммит в `main` (без веток `lot/*` и без PR).
- `registry/vehicles/<line>/<VIN>.md` и `registry/lots/<line>/<lot_id>.md` → SSOT; сводная доска → чистая JSON-проекция (`docs/data.json`, не коммитится; регламент в `BOARD.md`).
- Публикация в `main` → через компонент `GIT` ([GIT.md](GIT.md)); каждая фаза коммитит только свои файлы.
- `decision` и участнические `auction_state` (`counteroffer`, `refused`, `won`) → только по команде владельца.
- Значимое системное изменение → запись в `CHANGELOG.md`.
- Force push в `main` — никогда.
