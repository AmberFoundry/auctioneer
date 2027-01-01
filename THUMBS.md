# Компонент `THUMBS` — резолв миниатюр лотов (`lot.media`)

Регламент самостоятельного компонента медиа-превью. Реализован в [`tools/thumbs.py`](tools/thumbs.py) (только стандартная библиотека Python, без `git` и без браузера).

---

## Назначение и границы ответственности

- **Единственный писатель (`Single Writer`)** доменного блока `media` (`thumb_url`, `thumb_fallback_url`, `source`, `resolved_at`) в карточках `registry/lots/<line>/<lot_id>.md` и локальных превью `docs/thumbs/<lot_id>.webp`.
- **Никогда не изменяет:** `listing`, `history`, `repair`, `value`, `auction_state`, `decision` / `v_limit_usd` / `counteroffer_usd`, паспорта `registry/vehicles/`, проекцию доски (`BOARD`) и не выполняет `git`-операций.
- **Строго локальная запись:** при запуске без `--write` команды `resolve` и `import-webp` работают в сухом режиме (`modified_files: []`, файлы на диске не создаются и не меняются). При `--write` в JSON-отчёт (`--out`) записывается точный список реально изменённых файлов `modified_files`, готовые `commit_subject` и `commit_body` для публикации через компонент `GIT` ([GIT.md](GIT.md)).

---

## Вход и выборка лотов

Единственный вход — SSOT-реестр `registry/lots/` (и связанные `registry/vehicles/` для рендера карточек).

- По умолчанию `resolve` автоматически выбирает все лоты с отсутствующим превью (`media == null` или `media.thumb_url == null`).
- Выборку можно сузить флагами `--lots <id1,id2>`, `--line <line>`, `--active-only` (пропускает `sold`, `won` и `rejected`) либо принудительно перепроверить существующие превью флагом `--refresh`.

---

## Каскад резолва (zero-browser HTTP → локальный WebP)

Для каждого выбранного лота `tools/thumbs.py` проверяет совпадение `VIN` и `lot_id` (защита от подстановки фото от другого ре-листа) и идёт по каскаду:

1. **Основной источник (`vinscan.ge` SSR HTTP):**
   - `GET https://vinscan.ge/vin/<VIN>` → извлекается чистый URL первоисточника без водяных знаков (`vis.iaai.com/resizer` для IAAI, `cs.copart.com/..._ful.jpg` для Copart) и Cloudflare-кэш `vinscan.ge/api/img/...&w=400` в `thumb_fallback_url`.
   - При включённой проверке (`--verify`, по умолчанию) URL проверяются по HTTP (`HEAD`/`Range GET`, `image/*`); если URL первоисточника истёк, `thumb_fallback_url` автоматически повышается в основной `thumb_url`.
2. **Вторичный источник (`bid-rider.com` SSR HTTP):**
   - `GET https://bid-rider.com/en/vin/<VIN>` → прямой URL первоисточника (`cs.copart.com` / `vis.iaai.com`, `media.source: "bid_rider"`) либо ссылка на архивный WebP/JPG `carstat.dev` для локального фолбэка.
3. **Фолбэк по умолчанию — компактный локальный WebP (`<=400px`):**
   - если внешние URL недоступны, берётся файл из `--fallback-dir` (`<lot_id>.(webp|jpg|jpeg|png)`), уже существующий `docs/thumbs/<lot_id>.webp` или скачанное архивное фото из Bid Rider, сжимается в `<=400px` WebP (`ffmpeg` / `cwebp` / `Pillow` или прямой WebP) и сохраняется в `docs/thumbs/<lot_id>.webp` (`media.thumb_url: "thumbs/<lot_id>.webp"`, `media.source: "local_webp"`).
   - для ручного или браузерного фолбэка (файлы или `data:image/...;base64,...`) используется подкоманда `import-webp`.

**Белый список ссылок (`audit`):** разрешены только `https://` на доменах `vis.iaai.com`, `cs.copart.com`, `vinscan.ge` либо локальный путь `thumbs/<lot_id>.webp` с фактически существующим файлом `docs/thumbs/<lot_id>.webp`.

---

## Штатные команды CLI и публикация через `GIT`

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

*(Полезные флаги: `--lots <id1,id2>`, `--line <line>`, `--active-only`, `--refresh`, `--fallback-dir <dir>`, `--prefer upstream|vinscan`, `--no-verify`, `--workers 2`, `--delay 0.25`.)*

### 2. Импорт локальных изображений / data URL в WebP (`import-webp`)

**bash:**
```bash
python3 tools/git_sync.py sync
python3 tools/thumbs.py import-webp --dir /tmp/fallback_imgs --write --out /tmp/thumbs_import.json
# или один лот: --lot 0-46506882 --image /tmp/photo.jpg --write --out /tmp/thumbs_import.json
# или JSON-манифест {lot_id: path_or_data_url}: --manifest /tmp/manifest.json --write --out /tmp/thumbs_import.json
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

*(Без флага `--write` команда выполняет сухой просмотр, ничего не записывая ни в `docs/thumbs/`, ни в `registry/lots/`, и возвращает `"modified_files": []`.)*

### 3. Аудит медиа-слоя (`audit`)

Проверяет валидность `media.*` во всех `registry/lots/`, запрет устаревших `listing.thumb_url`/`listing.thumb_fallback_url`, наличие локальных файлов `docs/thumbs/*.webp` и предупреждает о «сиротских» файлах в `docs/thumbs/`.

```bash
python3 tools/thumbs.py audit
```
