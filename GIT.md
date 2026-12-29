# Компонент `GIT` — синхронизация и публикация в `main`

Регламент единого слоя **Persistence / Sync** поверх локальных фаз пайплайна. Реализован в [`tools/git_sync.py`](tools/git_sync.py) (только стандартная библиотека Python, `0` зависимостей от других модулей `tools/`).

Назначение: разделить доменную логику (анализ и локальная запись файлов) и git-транзакции, обеспечив в одном месте все инварианты [AGENTS.md](AGENTS.md).

---

## Гарантируемые инварианты ([AGENTS.md](AGENTS.md))

1. **Только ветка `main`:** команды `sync` и `publish` жёстко отклоняют любую ветку, отличную от `main` (никаких `lot/*` и PR).
2. **Чистое дерево перед `sync` без `--autostash`:** если в рабочем дереве есть незакоммиченные правки или неотслеживаемые файлы, `sync` завершается с кодом `2` (`dirty`) и перечнем `dirty_files`, не пряча чужую работу в `stash`.
3. **Никакого зависшего `rebase`:** при любом конфликте слияния в `sync` или при ретрае `push` в `publish` инструмент гарантированно выполняет `git rebase --abort` и возвращает код `3` (`conflict`, `aborted: true`).
4. **Точечный `git add` по точному списку файлов:** `publish` принимает только конкретные repo-relative пути файлов (`--files` и/или `modified_files` из `--from-report`), отклоняя директории (`registry/`, `.`), выходы за пределы репозитория (`..`), wildcards (`*`) и посторонние уже проиндексированные файлы в `git index`. Посторонние локальные правки в рабочем дереве не попадают в коммит.
5. **Безопасный `push` без `force push`:** при конкурентном non-fast-forward отклонении (например, решение владельца с веб-доски `apply_decision.yml`) `publish` выполняет до `--max-retries` (по умолчанию `3`) циклов `git fetch` → `git rebase origin/main` → `git push origin main`. Флаги `--force` / `--force-with-lease` не используются никогда.

---

## Справочник команд

### 1. `status` — диагностика состояния репозитория

Проверяет текущую ветку, чистоту рабочего дерева, список изменённых/проиндексированных файлов, `ahead`/`behind` относительно `origin/main` и `HEAD` SHA.

**bash:**
```bash
python3 tools/git_sync.py status
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py status
```

### 2. `sync` — синхронизация `main` с `origin/main`

Проверяет чистоту дерева, делает `git fetch origin`, переключается на `main` (если `HEAD` был detached или на другой ветке) и при `behind > 0` выполняет `git rebase origin/main`. Вызывается на Шаге 0 и перед локальной записью `publish`.

**bash:**
```bash
python3 tools/git_sync.py sync
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py sync
```

### 3. `publish --from-report` — публикация по JSON-отчёту локального компонента

Читает `modified_files`, `commit_subject` и `commit_body` из одного или нескольких JSON-отчётов (например, от `tools/monitor.py publish --out ...`), индексирует строго перечисленные файлы, коммитит в `main` и пушит с ретраями.

**bash:**
```bash
python3 tools/git_sync.py publish --from-report /tmp/publish_<id>.json
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py publish --from-report "$env:TEMP\publish_<id>.json"
```

*(Можно передавать несколько `--from-report`, а также переопределить сообщение флагами `--message` / `--body` или пропустить отправку на remote флагом `--no-push`.)*

### 4. `publish --files` — публикация явного списка файлов

**bash:**
```bash
python3 tools/git_sync.py publish \
  --files registry/lots/audi-q5-2021-2024/0-46616776.md BOARD.md \
  --message "Decision update: 1 lot(s)"
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py publish --files registry/lots/audi-q5-2021-2024/0-46616776.md BOARD.md --message "Decision update: 1 lot(s)"
```

---

## Коды выхода `tools/git_sync.py`

| Код | Статус JSON | Смысл | Действие агента |
|---:|---|---|---|
| `0` | `ok` | Успех (`sync` завершён; `publish` закоммитил и запушил либо зафиксировал отсутствие изменений `committed: false`) | Продолжить пайплайн |
| `1` | `error` | Ошибка валидации, не-`main` ветка, посторонние файлы в `git index`, передача директории вместо файла, ошибка сети/доступа `fetch`/`push` | Остановиться, диагностировать и сообщить владельцу |
| `2` | `dirty` | Рабочее дерево содержит незакоммиченные правки (`dirty_files`) — `sync` отказал без `--autostash` (либо неиндексированные правки заблокировали `rebase` при ретрае `push`) | Не запускать `--autostash`; разобраться с незакоммиченными файлами до повтора |
| `3` | `conflict` | Конфликт слияния при `rebase` (`aborted: true`, репозиторий возвращён в чистое состояние без `.git/rebase-merge`) | Остановиться и передать конфликт владельцу |
