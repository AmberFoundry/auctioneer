# Компонент `BOARD` — read-only JSON-проекция сводной доски

Регламент компонента сводной доски `auctioneer`. Реализован в [`tools/registry.py`](tools/registry.py) (`build_board_json`, подкоманды `board` и `export-json`; только стандартная библиотека Python).

> **Ключевой инвариант:** данные доски **не хранятся в Markdown** и **не коммитятся в `main`**. Единственное каноническое представление доски — структурированный **`JSON`** (`docs/data.json`, добавлен в `.gitignore`). Корневой файл `BOARD.md` является исключительно регламентом этого компонента и никогда не перезаписывается скриптами или workflow.

---

## 1. Назначение и источники данных

`BOARD` строит детерминированную **read-only проекцию** поверх единого источника правды (SSOT) репозитория:

- `searches/*.yaml` — поисковые гипотезы и их статусы (`draft | active | suspended | retired`) и фильтры;
- `rules/common.yaml` и `rules/scoring.yaml` — общие правила отбора и профили оценки `DESIRE` (`D`) / порог акциза Грузии;
- `registry/vehicles/<line>/<VIN>.md` — статичные паспорта автомобилей (`vehicle`, `provenance`, `external_history_rounds`);
- `registry/lots/<line>/<lot_id>.md` — карточки лотов (`decision`, `auction_state`, `listing`, `media`, `history`, `repair`, `value`, `## Заметки`).

---

## 2. Схема, вычисляемая проекция и потребители

- **Формальный JSON-контракт:** [`docs/CONTRACT.md`](docs/CONTRACT.md) (`schema_version: 1`).
- **Потребители единого артефакта `data.json`:**
  1. Веб-интерфейс доски [`docs/`](docs/) (публикуется на GitHub Pages через [`.github/workflows/pages.yml`](.github/workflows/pages.yml) при пуше в `main` и после каждого `apply_decision.yml`).
  2. Локальные скрипты и ИИ-агенты (чтение актуальных очередей `bidding` / `watching` / `new`, сводных счётчиков, сигналов и производного `D` без разбора сотен Markdown-файлов вручную).

### Что вычисляется при сборке проекции (`build_board_json`)

| Раздел JSON | Вычисляемое содержимое |
|---|---|
| `summary` | Сводные счётчики по реестру и корзинам: `vehicles_count`, `lots_count`, `bidding_count`, `watching_count`, `new_active_count`, `won_count`, `rejected_count`, `sold_count`, `new_disappeared_count`, `new_hidden_out_of_criteria_count` |
| `searches[]` | Все поиски из `searches/*.yaml` с метаданными (`status`, `suspended_reason`, `site`) и динамически вычисленными счётчиками `counts: { bidding, watching, new_active, total_lots }` |
| `vehicles{}` | Словарь паспортов по 17-значному `VIN` с `trim_display`, `provenance`, `external_history_rounds[]`, `lot_ids[]` и `notes` |
| `lots[]` | Полный список лотов (отсортирован по `lot_id`), для каждого вычисляются: |
| ↳ `board_bucket` | Каноническая секция доски: `bidding \| watching \| new \| won \| sold \| rejected \| hidden_disappeared \| hidden_out_of_criteria` (с динамической проверкой критериев активных поисков `matched_active_searches`, `out_of_criteria_reasons`, `search_suspended`) |
| ↳ `effective` | Объединённые актуальные цены и даты (`history.current_resolved` приоритетнее `listing`): `current_bid_usd`, `seller_reserve_usd`, `buy_now_usd`, `sale_type`, `live_at_gmt`, `timed_at_gmt` |
| ↳ `signals[]` | Машиночитаемые коды сигналов: `counteroffer`, `bidding_refused`, `bidding_not_sold`, `disappeared`, `search_suspended`, `out_of_criteria`, `relist`, `likely_insurance`, `no_export`, `excise_over_6y`, `check_2020_mfg`, `no_keys`, `srs_check` |
| ↳ `desire` | Чистая производная проекция оси `DESIRE` (`D`) из паспорта `vehicle` + `listing.mileage_k` + `rules/scoring.yaml` (`null` для подтверждённых нецелевых комплектаций) |
| ↳ `warnings_by_domain` & `open_questions[]` | Доменная разбивка предупреждений (`passport`, `listing`, `history`, `repair`, `staleness`) и плоский список `open_questions` |

---

## 3. Команды CLI

### `board` — сборка канонического JSON доски (по умолчанию `docs/data.json`)

**bash:**
```bash
python3 tools/registry.py board
# или с явным путём и минификацией:
python3 tools/registry.py board --out docs/data.json --compact
```

**Windows PowerShell 5.1:**
```powershell
python tools/registry.py board
# или с явным путём и минификацией:
python tools/registry.py board --out docs/data.json --compact
```

Параметры подкоманды `board`:
- `--out <path>` — путь к выходному JSON (по умолчанию `docs/data.json`, относительно `--repo-root` либо абсолютный);
- `--compact` — компактный однострочный JSON;
- `--commit-sha <sha>` — явный SHA коммита в метаданных (по умолчанию читается `HEAD`);
- `--repo <owner/name>` — слаг репозитория в метаданных (по умолчанию `AmberFoundry/auctioneer`);
- `--sync-vehicles` — opt-in флаг синхронизации обратных таблиц `## Лоты` в `registry/vehicles/` перед сборкой (по умолчанию **выключен**).

### `export-json` — обратно-совместимый алиас (используется в CI `pages.yml`)

```bash
python3 tools/registry.py export-json --compact --out _site/data.json --commit-sha "$SHA" --repo "AmberFoundry/auctioneer"
```

*(При отсутствии `--out` подкоманда `export-json` выводит JSON в `stdout`.)*

---

## 4. Границы ответственности

1. **Строго read-only к `registry/` по умолчанию:** команда `tools/registry.py board` не изменяет карточки в `registry/vehicles/` и `registry/lots/` (мутация обратных таблиц `## Лоты` возможна только по явному флагу `--sync-vehicles`) и никогда не трогает корневой `BOARD.md`.
2. **Никаких `git`-коммитов и пушей:** `BOARD` не добавляет файлы в git-индекс, не коммитит и не пушит; сгенерированный `docs/data.json` игнорируется `.gitignore`.
3. **Разделение генерации и автоматизации:** публикация доски на GitHub Pages выполняется CI-контуром [`.github/workflows/pages.yml`](.github/workflows/pages.yml), а локальная сборка/вызов в пайплайнах — внешним оркестратором или вручную; сами операционные компоненты (`MONITOR`, `THUMBS`, `TRIAGE`, `HISTORY`, `REPAIR`, `VALUE`, `decide`) доску не пересобирают.
