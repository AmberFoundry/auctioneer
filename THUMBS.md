# Компонент `THUMBS` — резолв миниатюр лотов (`lot.media`)

Регламент самостоятельного компонента медиа-превью. Реализован в [`tools/thumbs.py`](tools/thumbs.py) поверх общего read-only слоя SSR-источников [`tools/media_sources.py`](tools/media_sources.py) (стандартная библиотека Python без браузера и без `git`; для конвертации локальных не-WebP изображений в компактный WebP используются внешние утилиты `ffmpeg` / `cwebp` или опциональный `Pillow`).

---

## 1. Назначение и границы ответственности

- **Единственный писатель (`Single Writer`)** доменного блока `media` (`thumb_url`, `thumb_fallback_url`, `source`, `resolved_at`) в карточках `registry/lots/<line>/<lot_id>.md` и локальных превью `docs/thumbs/<lot_id>.webp`.
- **Fail-closed гейткипер и атомарная запись:** любые изменения `lot.media` проходят через единый валидатор ядра `tools/registry.py:apply_lot_media` (схема, allowlist хостов, совпадение `lot_id`, платформы `0-*`/`1-*` и `source`, ISO-формат `resolved_at`, идемпотентность без шумовой перезаписи `resolved_at`). Запись выполняется двухфазно (`CardRenderer` + побайтный rollback всех изменённых/созданных/удалённых файлов при любой ошибке).
- **Никогда не изменяет:** `listing`, `history`, `repair`, `value`, `auction_state`, `decision` / `v_limit_usd` / `counteroffer_usd`, паспорта `registry/vehicles/`, проекцию доски (`BOARD`) и не выполняет `git`-операций.
- **Строго локальная запись и честный dry-run:** без флага `--write` команды `resolve`, `import-webp` и `prune-orphans` полностью валидируют входные данные (включая magic bytes и WebP-кодирование в памяти), не создают и не меняют файлы на диске (`modified_files: []`). При `--write` в JSON-отчёт (`--out`) записывается точный список `modified_files`, `commit_subject` и `commit_body` для публикации через [`tools/git_sync.py`](tools/git_sync.py) ([GIT.md](GIT.md)).
- **Разделение с `TRIAGE`:** общие read-only SSR-парсеры галерей и безопасный HTTPS-клиент вынесены в [`tools/media_sources.py`](tools/media_sources.py) (без `subprocess`), поэтому `triage.py` и `thumbs.py` независимы друг от друга.

---

## 2. Вход, выборка лотов и контракт `lot.media`

Единственный вход — SSOT-реестр `registry/lots/` (и связанные `registry/vehicles/` для рендера карточек через `CardRenderer`). `THUMBS` не зависит от `searches/*.yaml` и `rules/*.yaml`.

- **Выборка по умолчанию (`resolve`):** автоматически выбирает все лоты без превью (`media == null` или `media.thumb_url == null`), **пропуская `sold`, `delisted` и `rejected`, но сохраняя выигранные лоты (`won`)**.
- **Явный `--lots <id1,id2>`:** обходит фильтр `sold`/`delisted`/`rejected` (удобно для точечного добора недостающего фото). Лоты, у которых `media.thumb_url` уже заполнен, без `--refresh` пропускаются (`selected_count: 0`); для перепроверки или исправления существующего превью передавайте `--lots <id> --refresh`. Неизвестные `lot_id` отклоняются с кодом `1`.
- **Дополнительные фильтры:**
  - `--include-final` — включить также `sold`, `delisted` и `rejected` (несовместимо с `--active-only`);
  - `--active-only` — строго активные нефинальные лоты (дополнительно пропускает `won`);
  - `--line <line>` — ограничить одной линейкой;
  - `--refresh` — перепроверить лоты, у которых `media.thumb_url` уже заполнен (идемпотентно: неизменённые карточки не перезаписываются; при временном сбое источника или верификации существующая внешняя ссылка сохраняется — замена на fallback/локальный WebP выполняется только при подтверждённом отсутствии фото `404`/`410`/не-изображение; при переходе `local_webp → external` сиротский `docs/thumbs/<lot_id>.webp` удаляется автоматически и попадает в `modified_files`).

**Контракт `lot.media` ([`schemas/lot.schema.json`](schemas/lot.schema.json)):**
- `thumb_url` — `https://` на доменах `vis.iaai.com`, `cs.copart.com`, `vinscan.ge` (с совпадением площадки `0-*` IAAI / `1-*` Copart) либо локальный путь `thumbs/<lot_id>.webp` (строго свой `lot_id`, валидный WebP `<= 400px` и `<= 100 KB`);
- `thumb_fallback_url` — `https://` из того же allowlist или `null` (для `local_webp` всегда `null`);
- `source` — `"vinscan" | "bid_rider" | "local_webp"`;
- `resolved_at` — UTC timestamp в формате ISO-8601.

---

## 3. Каскад резолва (zero-browser HTTP → локальный WebP)

В рамках пакетного прогона действуют общий межпоточный rate-limiter (`--delay`), per-run кэш HTML по `VIN` (дедупликация ре-листов) и трёхсостоянный per-host circuit breaker (`closed → open → half_open`: после паузы делает пробный запрос и при восстановлении добирает пропущенные `circuit_open`-лоты в том же прогоне). Для каждого выбранного лота проверяется совпадение `VIN` и `lot_id` (с границами слова, проверкой площадки и отсечением блоков «Similar vehicles»):

1. **Основной источник (`vinscan.ge` SSR HTTP):**
   - `GET https://vinscan.ge/vin/<VIN>` → чистый URL первоисточника без водяных знаков (`vis.iaai.com/resizer` `400×300` для IAAI; `cs.copart.com/..._ful.jpg` для Copart, включая нормализацию `_vhrs.jpg`/`_hrs.jpg`) и Cloudflare-кэш `vinscan.ge/api/img/...&w=400` в `thumb_fallback_url`.
   - При `--verify` (по умолчанию) URL проверяются по HTTP (`HEAD` + `Range GET 0-63`) с контролем всех HTTP-редиректов против CSP-списка `ALLOWED_THUMB_HOSTS`, проверкой `Content-Length > 0` и сигнатуры растрового изображения; если первоисточник истёк, `thumb_fallback_url` автоматически повышается в `thumb_url`.
2. **Вторичный источник (`bid-rider.com` SSR HTTP):**
   - Выполняется при любой неудаче основного источника (включая сетевой сбой `vinscan.ge`), ошибки Bid Rider не проглатываются и отражаются в `missing[]`.
   - `GET https://bid-rider.com/en/vin/<VIN>` → прямой URL первоисточника (`media.source: "bid_rider"`) либо архивный `carstat.dev` для локальной конвертации.
3. **Фолбэк по умолчанию — компактный локальный WebP (`<= 400px`, `<= 100 KB`):**
   - Берётся файл из `--fallback-dir` (`<lot_id>.(webp|jpg|jpeg|png)`), валидированный существующий `docs/thumbs/<lot_id>.webp` или скачанное архивное фото из Bid Rider (с проверкой magic bytes `detect_image_ext`), конвертируется во временном буфере в `<= 400px` / `<= 100 KB` WebP (`ffmpeg` / `cwebp` / `Pillow`, с таймаутом `30s`; прямой pass-through WebP допускается только при строгом соблюдении обоих лимитов) и сохраняется в `docs/thumbs/<lot_id>.webp` (`media.thumb_url: "thumbs/<lot_id>.webp"`, `media.source: "local_webp"`).
   - Для ручного или браузерного фолбэка (файлы или `data:image/(webp|jpeg|jpg|png|gif);base64,...`) используется подкоманда `import-webp`.

---

## 4. Штатные команды CLI и публикация через `GIT`

### 1. Автоматический резолв недостающих миниатюр (`resolve`)

**bash:**
```bash
python3 tools/git_sync.py sync
python3 tools/thumbs.py resolve --write --out /tmp/thumbs_report.json
python3 tools/thumbs.py audit
python3 tools/git_sync.py publish --zone core --from-report /tmp/thumbs_report.json
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py sync
python tools/thumbs.py resolve --write --out "<ArtifactDir>\scratch\thumbs_report.json"
python tools/thumbs.py audit
python tools/git_sync.py publish --zone core --from-report "<ArtifactDir>\scratch\thumbs_report.json"
```

*(Полезные флаги: `--lots <id1,id2>`, `--line <line>`, `--include-final`, `--active-only`, `--refresh`, `--fallback-dir <dir>`, `--prefer upstream|vinscan`, `--no-verify`, `--workers 2`, `--delay 0.25`, `--timeout 15`. В `--out` сохраняется полный JSON-отчёт включая `resolved[]`, в `stdout` печатается компактная сводка без `resolved[]`.)*

**Граница штатного прогона:** по команде «выполни шаг `THUMBS`» агент выполняет только цепочку `sync → resolve --write → audit → publish` (если `modified_files` пуст — `publish` пропускается; при ненулевом коде `git_sync.py sync` или `resolve`/`audit` выполнение останавливается без публикации). Браузер и `import-webp` самовольно не запускаются — только по отдельному указанию владельца.

### 2. Импорт локальных изображений / data URL в WebP (`import-webp`)

Формат `--manifest`: JSON-объект `{"<lot_id>": "<путь_к_файлу_или_data:image/...;base64,...>"}`.

**bash:**
```bash
python3 tools/git_sync.py sync
python3 tools/thumbs.py import-webp --dir /tmp/fallback_imgs --write --out /tmp/thumbs_import.json
# или один лот: --lot 0-46506882 --image /tmp/photo.jpg --write --out /tmp/thumbs_import.json
# или JSON-манифест: --manifest /tmp/manifest.json --write --out /tmp/thumbs_import.json
python3 tools/thumbs.py audit
python3 tools/git_sync.py publish --zone core --from-report /tmp/thumbs_import.json
```

**Windows PowerShell 5.1:**
```powershell
python tools/git_sync.py sync
python tools/thumbs.py import-webp --manifest "<ArtifactDir>\scratch\manifest.json" --write --out "<ArtifactDir>\scratch\thumbs_import.json"
python tools/thumbs.py audit
python tools/git_sync.py publish --zone core --from-report "<ArtifactDir>\scratch\thumbs_import.json"
```

*(Дополнительные флаги: `--max-width` `16..400`, по умолчанию `400`; `--quality` `1..100`, по умолчанию `78`.)*

### 3. Аудит медиа-слоя (`audit`) и очистка сирот (`prune-orphans`)

- `audit` (offline по умолчанию, запускается в CI) через единый валидатор `registry.validate_lot_media` и `registry.audit_local_thumbs_dir` проверяет схему `lot.media`, allowlist, совпадение `lot_id`/площадки/`source`, запрет legacy `listing.thumb_*`, валидность байтов, ширину `<= 400 px` и лимит `<= 100 KB` файлов в `docs/thumbs/`, запрет посторонних файлов в `docs/thumbs/` (ошибка) и сиротские `.webp` (предупреждение). Флаг `--online` дополнительно проверяет доступность внешних `thumb_url` по HTTP (с опциональными `--line`, `--include-final`, `--timeout`).
- `prune-orphans` находит и (при `--write`) атомарно удаляет неиспользуемые `docs/thumbs/<lot_id>.webp`, выдавая `modified_files` для `git_sync.py publish --zone core --from-report`.

```bash
python3 tools/thumbs.py audit
python3 tools/thumbs.py audit --online
python3 tools/thumbs.py prune-orphans --write --out /tmp/thumbs_prune.json
```

---

## 5. Коды выхода `tools/thumbs.py` и разбор `missing[]`

| Код | Смысл | Действие агента |
|---:|---|---|
| `0` | Успех (`resolve` / `import-webp` / `prune-orphans` / `audit` завершены без ошибок; частичный результат `resolve` также возвращает `0`, `modified_files` может быть пустым) | При наличии `modified_files` опубликовать через `git_sync.py publish --zone core --from-report`; при непустом `missing[]` разобрать причины по таблице ниже |
| `1` | Ошибка аргументов, валидации, неизвестного `--lots`/`--lot`, битого изображения, отсутствия WebP-энкодера или сбоя записи (все частичные записи автоматически откачены) | `git_sync.py publish` не запускать; диагностировать ошибку по `stderr` и сообщить владельцу |
| `2` | Полный временный сбой `resolve` (`status: "transient_error"`): все выбранные лоты остались в `missing[]` из-за временных ошибок сети / `429` / `5xx` / `skeleton_or_rate_limited` / `circuit_open` / временного сбоя верификации | `git_sync.py publish` не запускать; повторить `resolve` позже |
| `5` | Ошибки целостности при `audit` (`errors_count > 0`) | Не публиковать изменения до устранения ошибок в `lot.media` / `docs/thumbs/` |

**Что делать с записями в `missing[]`:**

| `status` в `missing[]` | Причина | Действие |
|---|---|---|
| `network_error`, `http_error`, `skeleton_or_rate_limited`, `circuit_open`, `verify_transient_error` | Временная недоступность сети, лимит запросов или `5xx` (при `--refresh` существующая внешняя ссылка сохранена) | Повторить `resolve` позже |
| `not_found`, `lot_mismatch`, `vin_mismatch`, `lot_unconfirmed`, `image_unavailable` | Фото отсутствует на VinScan / Bid Rider, страница принадлежит другому ре-листу либо внешние ссылки окончательно недоступны (`404`/`410`) | Отметить в отчёте как кандидатов на ручной `import-webp` (браузер самовольно не открывать) |

---

## 6. Итоговый отчёт запуска

После завершения штатного прогона вывести короткую сводку:
- счётчики: `selected_count`, `resolved_count`, `fallback_local_count`, `missing_count` и статус `thumbs.py audit`;
- публикация: SHA коммита (или «изменений нет», если `modified_files` пуст);
- при непустом `missing[]` — разбивка на временные сбои (повторить позже) и отсутствующие/несовпадающие лоты (кандидаты на `import-webp`).
