# Межзонные запросы (`handoffs/`)

Каталог для **запросов** между зонами владения `core` (Gemini) и `board` (Claude) по [ADR-001](../decisions/001-ownership-and-pr-workflow.md):

- **`handoffs/to-core/`** — запросы от `board` к `core` (например: «добавить поле в схему», «экспонировать публичный метод в `registry.py`»);
- **`handoffs/to-board/`** — запросы от `core` к `board` (например: «поддержать новый сигнал или формат поля на сайте»).

## Правила работы

1. **Только для запросов, не для готовых PR.** Если изменение уже реализовано в согласованном PR (`core/*` или `board/*`), сам PR служит описанием — отдельная карточка в `handoffs/` не нужна.
2. **Прямая публикация в `main`.** В [`.github/ownership.json`](../.github/ownership.json) каталог `handoffs/**` относится к `shared` с `"direct": true`: оба агента могут создавать и обновлять карточки напрямую в `main` через `tools/git_sync.py publish --zone <core|board>`.
3. **Именование файлов:** `YYYY-MM-DD-<short-slug>.md` (например, `2026-12-30-expose-search-display-title.md`).
4. **Статус меняет получатель:** допустимые значения `open | in_progress | deferred | resolved | declined` (`deferred` — запрос принят по сути и осознанно припаркован до указанного триггера/этапа). Поля `source_commit` / `resolved_commit` не ведутся — коммиты видны в `git log` файла.

## Шаблон карточки

```markdown
---
id: YYYY-MM-DD-short-slug
from: board        # core | board
to: core           # core | board
status: open       # open | in_progress | deferred | resolved | declined
breaking: false    # true, если меняет схему, enum или публичный контракт
---

# Краткий заголовок запроса

## Контекст и зачем нужно
...

## Что просим сделать
- ...

## Критерий готовности
- ...
```
