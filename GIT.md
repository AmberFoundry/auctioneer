# Компонент `GIT` — синхронизация, зоны владения и публикация

Регламент единого слоя **Persistence / Sync** поверх локальных фаз пайплайна. Реализован в [`tools/git_sync.py`](tools/git_sync.py) (только стандартная библиотека Python, `0` зависимостей от других модулей `tools/`).

Назначение: разделить доменную логику (анализ и локальная запись файлов) и git-транзакции, обеспечив в одном месте все инварианты [AGENTS.md](AGENTS.md), карты владения [`.github/ownership.json`](.github/ownership.json) и режима публикаций ([ADR-001](decisions/001-ownership-and-pr-workflow.md), Вариант B).

---

## Гарантируемые инварианты ([AGENTS.md](AGENTS.md))

1. **Разрешённые ветки — `main`, `core/*` и `board/*`:** любые другие имена (`lot/*`, произвольные ветки) отклоняются с кодом `1`. Для `publish` параметр `--branch` по умолчанию равен `main` и обязан совпадать с текущей веткой (это защищает открытую PR-ветку от случайной публикации живых данных). Префикс PR-ветки (`core/*` или `board/*`) обязан совпадать с `--zone`.
2. **Обязательный `--zone` и карта владения (`.github/ownership.json`, код `4`):**
   - `publish` требует обязательный `--zone core` или `--zone board` (без значения по умолчанию);
   - карта читается из целевой ветки `<remote>/main` (`map_source: "remote"`), чтобы PR не мог расширить свою зону сам себе (fallback на рабочую копию `map_source: "working_tree"` разрешён только при первичном внедрении; `check-zone` всегда требует карту в `--base`);
   - действует первое совпавшее правило сверху вниз (`*` не пересекает `/`, `**` пересекает `/`; замыкающее `**` относит неизвестные файлы к `core`);
   - до `git add` проверяются **и** запрошенные файлы (`source: "requested"`), **и** файлы существующих непушенных локальных коммитов (`source: "existing_commit"`) через `git diff --no-renames --name-only -z <remote>/main...HEAD` (**три точки** на `main` и в ветках, чтобы не цеплять чужие коммиты при отставании `main` или merge `origin/main` в ветку);
   - при любом нарушении отклоняется вся публикация с кодом `4` (`zone_violation`), ничего не индексируется, не коммитится и не отправляется.
3. **Правила доступа (Вариант B, [ADR-001](decisions/001-ownership-and-pr-workflow.md)):**

   | Файл по `.github/ownership.json` | `main` | Ветка `core/*` или `board/*` |
   |---|---|---|
   | своя зона или `shared`, без `contract: true` | разрешён | разрешён |
   | своя зона или `shared`, с `contract: true` | отказ (`4`, `pr_required`) | разрешён (`requires_review: true`, `contract_files`) |
   | чужая зона | отказ (`4`, `foreign_zone`) | отказ (`4`, `foreign_zone`); разрешён с `--cross-zone` (`requires_review: true`) |

   - `--cross-zone` на `main` — ошибка аргументов (`1`), а не обход проверки;
   - `--cross-zone` относится ко всему составу ветки (`<remote>/main...HEAD` + текущая публикация): после первого чужого файла флаг нужен при каждой следующей публикации в эту ветку;
   - при `contract: true` или `--cross-zone` в JSON-ответе возвращаются `contract_files` и `requires_review: true`.
4. **Чистое дерево перед `sync` без `--autostash`:** при наличии незакоммиченных правок или неотслеживаемых файлов `sync` завершается с кодом `2` (`dirty`) и списком `dirty_files`.
5. **Никакого зависшего `rebase` / `merge`:** при конфликте слияния в `sync` или при ретрае `push` на `main` выполняется `git rebase --abort` (для веток `core/*`/`board/*` — `git merge --abort`), возвращается код `3` (`conflict`, `aborted: true`).
6. **Точечный `git add` и `--no-renames`:** `publish` принимает только конкретные repo-relative пути файлов (`--files` и/или `modified_files` из `--from-report`), отклоняя директории (`registry/`, `.`), `..`, wildcards (`*`) и посторонние уже проиндексированные файлы в `git index` (включая переименования `git mv`, которые не скрываются благодаря `--no-renames`).
7. **Безопасный `push` без `force push`:**
   - на `main` при конкурентном non-fast-forward `publish` выполняет до `--max-retries` (по умолчанию `3`) циклов `git fetch` → `git rebase <remote>/main` → `git push <remote> main`;
   - на ветках `core/*` / `board/*` выполняется прямой `git push -u <remote> <branch>` без автоматического rebase (при non-fast-forward нужно сначала выполнить `sync --branch <branch>`);
   - флаги `--force` / `--force-with-lease` не используются никогда.

---

## Справочник команд

### 1. `status` — диагностика состояния репозитория

Проверяет текущую ветку, чистоту рабочего дерева, список изменённых/проиндексированных файлов, `ahead`/`behind` относительно `<remote>/<branch>` и `HEAD` SHA.

**bash:**
```bash
python3 tools/git_sync.py status
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py status
```

### 2. `sync` — синхронизация `main` или PR-ветки (`core/*`, `board/*`)

- **На `main` (по умолчанию):** проверяет чистое дерево, делает `git fetch origin`, переключается на `main` и при `behind > 0` выполняет `git rebase origin/main`.
- **На ветке `--branch core/<name>` (или `board/<name>`):** проверяет чистое дерево, делает `git fetch origin`, затем:
  1. ветки нет ни локально, ни на сервере → создаёт от `<remote>/main`;
  2. ветка есть только на сервере → создаёт локальную от `<remote>/<branch>`;
  3. ветка есть и там, и там → переключается и подтягивает `<remote>/<branch>` через `git merge --no-edit`;
  4. подтягивает `<remote>/main` через `git merge --no-edit` (для веток используется `merge`, а не `rebase`, чтобы не требовался `force push`; лишние merge-коммиты схлопывает squash-слияние PR). При конфликте выполняется `git merge --abort` (код `3`).

**bash:**
```bash
python3 tools/git_sync.py sync
python3 tools/git_sync.py sync --branch core/schema-update
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py sync
python tools/git_sync.py sync --branch core/schema-update
```

### 3. `publish --zone <core|board> --from-report` — публикация по JSON-отчёту локального компонента

Читает `modified_files`, `commit_subject` и `commit_body` из одного или нескольких JSON-отчётов, проверяет права зоны (на запрошенных файлах и `<remote>/main...HEAD`), индексирует строго перечисленные файлы, коммитит и пушит.

**bash:**
```bash
python3 tools/git_sync.py publish --zone core --from-report /tmp/publish_<id>.json
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py publish --zone core --from-report "<ArtifactDir>\scratch\publish_<id>.json"
```

*(В Antigravity App на Windows временные отчёты сохраняются в `scratch/` внутри Artifact Directory Path текущей беседы — никогда не в корень репозитория. Можно передавать несколько `--from-report`, переопределить сообщение флагами `--message` / `--body` или пропустить отправку флагом `--no-push`.)*

### 4. `publish --zone <core|board> --files` — публикация явного списка файлов (`main` и PR-ветки)

**bash:**
```bash
# Прямая публикация в main (данные или локальный код своей зоны без contract: true)
python3 tools/git_sync.py publish --zone core \
  --files registry/lots/audi-q5-2021-2024/0-46616776.md \
  --message "Decision update: 1 lot(s)"

# Публикация contract: true или межзонных правок в PR-ветку (после sync --branch)
python3 tools/git_sync.py publish --zone core --branch core/split-board --cross-zone \
  --files schemas/lot.schema.json docs/CONTRACT.md \
  --message "Update lot schema contract"
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py publish --zone core --files registry/lots/audi-q5-2021-2024/0-46616776.md --message "Decision update: 1 lot(s)"
python tools/git_sync.py publish --zone core --branch core/split-board --cross-zone --files schemas/lot.schema.json docs/CONTRACT.md --message "Update lot schema contract"
```

После отправки PR-ветки вернуть рабочую копию на `main`: `python3 tools/git_sync.py sync`.

### 5. `check-zone` — read-only проверка зоны для `<base>...HEAD`

Проверяет все файлы ветки `git diff --no-renames --name-only -z <base>...HEAD` по правилам PR-ветки, читая `.github/ownership.json` строго из `<base>` (без fallback на рабочую копию). Используется для локальной предпроверки и совместима с CI-гейтом при переходе на Вариант A.

**bash:**
```bash
python3 tools/git_sync.py check-zone --zone core --base origin/main
python3 tools/git_sync.py check-zone --zone core --base origin/main --cross-zone
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py check-zone --zone core --base origin/main
```

---

## Коды выхода `tools/git_sync.py`

| Код | Статус JSON | Смысл | Действие агента |
|---:|---|---|---|
| `0` | `ok` | Успех (`sync` / `check-zone` завершён; `publish` закоммитил и запушил либо зафиксировал отсутствие изменений `committed: false`). При `contract: true` или `--cross-zone` включает `contract_files` и `requires_review: true` | Продолжить пайплайн; при `requires_review: true` дождаться согласия второй стороны или владельца перед слиянием PR |
| `1` | `error` | Ошибка валидации, неразрешённая ветка или несовпадение ветки с `--branch` / `--zone`, `--cross-zone` на `main`, посторонние файлы в `git index`, передача директории вместо файла, отсутствие `.github/ownership.json` в `--base`, ошибка сети/доступа `fetch`/`push` | Остановиться, диагностировать и сообщить владельцу (если `push` ветки отклонён non-fast-forward — выполнить `sync --branch <branch>`) |
| `2` | `dirty` | Рабочее дерево содержит незакоммиченные правки (`dirty_files`) — `sync` отказал без `--autostash` (либо неиндексированные правки заблокировали `rebase` при ретрае `push`) | Не запускать `--autostash`; разобраться с незакоммиченными файлами до повтора |
| `3` | `conflict` | Конфликт слияния при `rebase` (`main`) или `merge` (`core/*`, `board/*`); операция откачена (`aborted: true`, нет `.git/rebase-merge` и `MERGE_HEAD`) | Остановиться и передать конфликт владельцу |
| `4` | `zone_violation` | Нарушение границ владения или режима PR (`rule: foreign_zone` или `pr_required`; `source: requested` или `existing_commit`; `map_source: remote \| working_tree`). Индекс чист, коммит не создан | Для `pr_required` — перенести правку в PR-ветку `<zone>/*`; для `foreign_zone` — создать карточку в `handoffs/` или согласовать PR с `--cross-zone` |
