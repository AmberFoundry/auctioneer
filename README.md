# auctioneer

Система отбора, мониторинга торгов и оценки автомобилей на аукционах США (IAAI / Copart) для импорта в Грузию.

## Карта документов

| Файл | Назначение |
|---|---|
| [BOARD.md](BOARD.md) | Регламент read-only JSON-проекции сводной доски (зона `board`; `docs/data.json`, не коммитится в `main`) |
| [AGENTS.md](AGENTS.md) | Правила работы с репозиторием, SSOT, правами записи и коммитами в `main` |
| [GIT.md](GIT.md) | Регламент компонента `GIT` (`tools/git_sync.py`): зоны владения (`--zone`), ветки `main`/`core/*`/`board/*`, синхронизация без `--autostash`, точечный `git add` и безопасный `push` |
| [SEARCH.md](SEARCH.md) | Жизненный цикл поисков/гипотез (`draft`, `active`, `suspended`, `retired`): создание, изменение, приостановка |
| [LOTS.md](LOTS.md) | Структура карточек авто (паспорт `VIN`, `provenance`) и лотов (`history.sources[]`, `D`/`R`/`V`), жизненный цикл состояний и CLI `tools/registry.py` (`decide`, `vehicle-set`) |
| [MONITOR.md](MONITOR.md) | Регламент фазы Discovery (`tools/monitor.py`): плановый сбор выдачи `bid.cars`, фильтрация, снапшоты и обновление слоя `listing` |
| [THUMBS.md](THUMBS.md) | Регламент компонента медиа-превью (`tools/thumbs.py`): Single Writer `lot.media` (VinScan.ge / Bid Rider SSR → локальный WebP в `docs/thumbs/`) |
| [TRIAGE.md](TRIAGE.md) | Паспортный триаж после `MONITOR.md`: определение комплектации по фото/табличке (`unknown_vin`, напр. Tiguan MY2021 `pos4=2`) и года выпуска `MY2021` без изменения `decision` |
| [HISTORY.md](HISTORY.md) | Методика восстановления и мониторинга аукционной истории по VIN |
| [DESIRE.md](DESIRE.md) | Ось `D` (Desirability): привлекательность автомобиля и профили линеек |
| [REPAIR.md](REPAIR.md) | Ось `R` (Restoration Risk): гейты, диагностика приборки и кузова, риск восстановления |
| [VALUE.md](VALUE.md) | Ось `V` (Value Assessment): экономика ввоза в Грузию, растаможка, рынок `myauto.ge`, `b_max` |
| [CHANGELOG.md](CHANGELOG.md) | Журнал системных изменений |
| [docs/CONTRACT.md](docs/CONTRACT.md) | Технический контракт GitHub Pages (`data.json` и `apply_decision.yml`) для интерактивной доски в `docs/` |
| [BACKLOG.md](BACKLOG.md) | Отложенные улучшения, известные ограничения и триггеры к их решению |
| [decisions/](decisions/) | Архитектурные решения (ADR), начиная с [001-ownership-and-pr-workflow.md](decisions/001-ownership-and-pr-workflow.md) |
| [handoffs/](handoffs/) | Межзонные запросы (`to-core/`, `to-board/`) между агентами `core` и `board` |

## Структура репозитория

- `searches/<id>.yaml` — конфигурации поисков (гипотез).
- `rules/` — общие правила (`common.yaml`), таблицы VIN по линейкам (`<line>.yaml|.md`), реестр источников истории (`history_sources.yaml`) и параметры `D`/`R`/`V` (`scoring.yaml`).
- `registry/vehicles/<line>/<VIN>.md` — SSOT-карточки автомобилей (статичный паспорт навсегда).
- `registry/lots/<line>/<lot_id>.md` — SSOT-карточки лотов (`auction_state`, `decision`, торги, `D`/`R`/`V`).
- `snapshots/<search_id>/<timestamp>.csv` — иммутабельные исторические срезы выдачи.
- `state/` — системный кэш отсеянных лотов (`excluded_lots.json`), VDS-кэш NHTSA vPIC (`vpic_cache.json`) и метрики источников (`source_metrics.json`).
- `tools/` — zero-dependency CLI (`domain_rules.py`, `git_sync.py`, `registry.py`, `board.py`, `monitor.py`, `thumbs.py`, `triage.py`, `vin_validator.py`, `history.py`, `scoring.py`, `mini_yaml.py`).
- `decisions/` — архитектурные решения (ADR, 3-значная нумерация `001-...md`).
- `handoffs/` — карточки межзонных запросов (`to-core/`, `to-board/`).
- `docs/` и `.github/` — статический веб-интерфейс доски (GitHub Pages), карта владения (`ownership.json`) и workflow CI (`ci.yml`), деплоя (`pages.yml`) и записи решений владельца (`apply_decision.yml`).
