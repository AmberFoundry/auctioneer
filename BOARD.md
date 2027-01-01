# Компонент `BOARD` — read-only JSON-проекция сводной доски

Регламент компонента сводной доски `auctioneer` (зона **`board`**, владелец — Claude; см. [`.github/ownership.json`](.github/ownership.json)). Реализован в [`tools/board.py`](tools/board.py) (подкоманды `board` и `export-json`; только стандартная библиотека Python + публичное read-only API [`tools/registry.py`](tools/registry.py)).

> **Ключевой инвариант:** данные доски **не хранятся в Markdown** и **не коммитятся в `main`**. Единственное каноническое представление доски — структурированный **`JSON`** (`docs/data.json`, добавлен в `.gitignore`). Корневой файл `BOARD.md` является исключительно регламентом этого компонента и никогда не перезаписывается скриптами или workflow.

---

## 1. Назначение и источники данных

`BOARD` строит детерминированную **строго read-only проекцию** поверх единого источника правды (SSOT) репозитория:

- `searches/*.yaml` — поисковые гипотезы, их статусы (`draft | active | suspended | retired`) и фильтры;
- `rules/common.yaml` и `rules/scoring.yaml` — общие правила отбора, профили оценки `DESIRE` (`D`) и порог акциза Грузии;
- `registry/vehicles/<line>/<VIN>.md` — статичные паспорта автомобилей (`vehicle`, `provenance`, `external_history_rounds`, метаданные `_path`/`_notes`);
- `registry/lots/<line>/<lot_id>.md` — карточки лотов (`decision`, `auction_state`, `listing`, `media`, `history`, `repair`, `value`, метаданные `_path`/`_notes`).

---

## 2. Схема, корзины (`board_bucket`) и вычисляемая проекция

- **Формальный JSON-контракт:** [`docs/CONTRACT.md`](docs/CONTRACT.md) (`schema_version: 1`).
- **Контрактный гейт:** [`tests/test_board_contract.py`](tests/test_board_contract.py) проверяет совместимость Core ↔ Board (публичное API `registry.py`, `_path`/`_notes`, enum `decision`/`auction_state`, `ALLOWED_THUMB_HOSTS` ↔ `common.js` ↔ CSP, наличие в схемах лота и автомобиля всех полей, которые читает сайт, метаданные поисков и структуру `data.json`) и запускается как блокирующая проверка в [`.github/workflows/pages.yml`](.github/workflows/pages.yml) перед деплоем GitHub Pages.
- **Потребители единого артефакта `data.json`:**
  1. Веб-интерфейс доски [`docs/`](docs/) (публикуется на GitHub Pages через [`.github/workflows/pages.yml`](.github/workflows/pages.yml)).
  2. Локальные скрипты и ИИ-агенты (чтение очередей `bidding` / `watching` / `new`, сводных счётчиков, сигналов и производного `D`).

### Каноническая классификация корзин (`board_bucket`)

| Условие (`auction_state` / `decision` / критерии) | Корзина `board_bucket` | Счётчик в `summary` |
|---|---|---|
| `auction_state: won` | `won` | `won_count` |
| `auction_state: sold` | `sold` | `sold_count` |
| `auction_state: delisted` | `delisted` | `delisted_count` |
| `decision: rejected` (не финальный) | `rejected` | `rejected_count` |
| `decision: bidding` (не финальный) | `bidding` | `bidding_count` |
| `decision: watching` (не финальный) | `watching` | `watching_count` |
| `decision: new` + проходит хотя бы один `active`-поиск | `new` | `new_active_count` |
| `decision: new` + не проходит ни один `active`-поиск | `hidden_out_of_criteria` | `new_hidden_out_of_criteria_count` |

### Что вычисляется при сборке проекции (`build_board_json`)

| Раздел JSON | Вычисляемое содержимое |
|---|---|
| `summary` | Сводные счётчики по реестру и корзинам: `vehicles_count`, `lots_count`, `bidding_count`, `watching_count`, `new_active_count`, `won_count`, `rejected_count`, `sold_count`, `delisted_count`, `new_hidden_out_of_criteria_count` |
| `searches[]` | Все поиски из `searches/*.yaml` с метаданными (`status`, `suspended_reason`, `site`) и динамическими счётчиками `counts: { bidding, watching, new_active, total_lots }` |
| `vehicles{}` | Словарь паспортов по 17-значному `VIN` с `trim_display`, `provenance`, `external_history_rounds[]`, `lot_ids[]`, `notes` и `card_path` |
| `lots[]` | Полный список лотов (отсортирован по `lot_id`): `board_bucket`, `effective` (у активных лотов дата, ставка и Buy Now берутся из более свежего источника: `listing` или `history`), `signals[]` (`counteroffer`, `bidding_refused`, `bidding_not_sold`, `search_suspended`, `out_of_criteria`, `relist`, `likely_insurance`, `no_export`, `excise_over_6y`, `check_2020_mfg`, `no_keys`, `srs_check`), производный `desire`, `warnings_by_domain` и плоский `open_questions[]` |

---

## 3. Команды CLI (`tools/board.py`)

### `board` — сборка канонического JSON доски (по умолчанию `docs/data.json`)

**bash:**
```bash
python3 tools/board.py board
# или с явным путём и минификацией:
python3 tools/board.py board --out docs/data.json --compact
```

**Windows PowerShell 5.1:**
```powershell
python tools/board.py board
# или с явным путём и минификацией:
python tools/board.py board --out docs/data.json --compact
```

Параметры подкоманды `board`:
- `--out <path>` — путь к выходному JSON (по умолчанию `docs/data.json`, относительно `--repo-root` либо абсолютный);
- `--compact` — компактный однострочный JSON;
- `--commit-sha <sha>` — явный SHA коммита в метаданных (по умолчанию читается `HEAD`);
- `--repo <owner/name>` — слаг репозитория в метаданных (по умолчанию `AmberFoundry/auctioneer`).

### `export-json` — экспорт JSON-бандла (используется в CI `pages.yml`)

```bash
python3 tools/board.py export-json --compact --out _site/data.json --commit-sha "$SHA" --repo "AmberFoundry/auctioneer"
```

*(При отсутствии `--out` подкоманда `export-json` выводит JSON в `stdout`.)*

---

## 4. Границы ответственности

1. **Строго read-only к `registry/`:** `tools/board.py` никогда не изменяет карточки в `registry/vehicles/` и `registry/lots/` и никогда не трогает корневой `BOARD.md`. Синхронизация обратных таблиц `## Лоты` в паспортах авто принадлежит зоне `core` (`python3 tools/registry.py sync-vehicles`).
2. **Никаких `git`-коммитов и пушей:** `BOARD` не обращается к `git`; сгенерированный `docs/data.json` игнорируется `.gitignore`.
3. **Разделение генерации и автоматизации:** публикация доски на GitHub Pages выполняется CI-контуром [`.github/workflows/pages.yml`](.github/workflows/pages.yml) после прохождения `tests/test_board_contract.py`; операционные компоненты `core` (`MONITOR`, `THUMBS`, `TRIAGE`, `HISTORY`, `REPAIR`, `VALUE`, `decide`) доску не пересобирают.
