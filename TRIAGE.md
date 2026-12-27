# Паспортный триаж лотов (`TRIAGE.md`)

Промежуточный этап **сразу после [MONITOR.md](MONITOR.md)** (до выбора `watching`, проверки `HISTORY.md` и тяжёлого разбора `REPAIR.md`).

## Зачем нужен этот шаг

Некоторые факты паспорта автомобиля **невозможно** узнать из выдачи `bid.cars`, локального VIN-декодера или NHTSA vPIC:
1. **Неоднозначный код VIN (`trim: unknown`)** — главный пример: у **VW Tiguan MY2021** заводской код `pos4=2` (`3VV2B7AX...MM`) общий для трёх комплектаций (`SE`, `SE R-Line Black`, `SEL`), и по VIN они не различимы ([rules/vw-tiguan-2021-2021.md](rules/vw-tiguan-2021-2021.md)).
2. **Год производства по шильдику двери (`manufacture_year`) для пограничных лет (`MY2021`)** — выпуск конца `2020` года при декларировании в Грузии в `2027` г. превышает 6-летний порог и утраивает акциз (`~+$2 300`, [VALUE.md](VALUE.md) §3).

## Принцип деактивации (без изменения `decision`)

Агент паспортного триажа **никогда не меняет `decision` владельца и не мутирует YAML карточек лотов** ([AGENTS.md](AGENTS.md)). Он записывает **только объективные факты** в статичный паспорт `registry/vehicles/<line>/<VIN>.md` через единый гейткипер ядра `tools/registry.py:apply_vehicle_facts` (`trim`, `manufacture_year`, `manufacture_date_raw` + обязательное доказательство `evidence` в корневом блоке `provenance` карточки VIN):

- Если подтверждённая комплектация **подходит под критерии поиска** (например, `SE R-Line Black` для `vw-tiguan-2021-2021`):
  - в производных проекциях (карточки лотов, `BOARD.md`, `docs/data.json`) автоматически снимается паспортный вопрос `unknown_vin` и вычисляется точный балл **`DESIRE` (`D`)** вместо интервала `[D_min..D_max]`;
  - при `manufacture_year: 2020` производные проекции автоматически генерируют сигнал `excise_over_6y` (`⚠ акциз ×3 (2020)`) и предупреждение о тройном акцизе Грузии (`+$2 300`), которые **не затираются** последующими прогонами `MONITOR.md`.
- Если подтверждённая комплектация **не подходит под критерии поиска** (например, обычный `SE` или `SEL` для `vw-tiguan-2021-2021`):
  - для лота со статусом `decision: new` система автоматически переводит его в корзину `hidden_out_of_criteria` (`trim_excluded:SE` / `trim_excluded:SEL`);
  - лот **исчезает** из рабочих таблиц [BOARD.md](BOARD.md), веб-доски (`docs/`), очередей [HISTORY.md](HISTORY.md) и `SCORING`;
  - на всех последующих прогонах [MONITOR.md](MONITOR.md) (`tools/monitor.py`) подхватывает подтверждённый паспорт из `registry/vehicles/` и отсекает этот `VIN` на этапе фильтрации — **включая будущие ре-листы под новым `lot_id`**.
  - *(Если нецелевой лот уже находится в `watching` или `bidding`, CLI не трогает его `decision` и помечает `requires_owner_decision: true` для решения владельца через `tools/registry.py decide`.)*

---

## Модель и Effort (Antigravity / Gemini)

- **Точка входа и рабочая модель координатора:** **`Gemini Helium (Medium)`** (в селекторе Antigravity App или `agy --model gemini-helium-medium "Выполни паспортный триаж по TRIAGE.md"`).
- **Браузерный субагент (`invoke_subagent(TypeName="browser")`):** всегда **`Model: "flash"`** (открывает галереи фото на `bid.cars` / `vinscan.ge` и считывает табличку проёма двери).
- **Гейт `JS-eval` и эскалация на `Gemini Neon` не требуются:** в отличие от Режима A в [MONITOR.md](MONITOR.md), `TRIAGE.md` не парсит длинную DOM-таблицу выдачи — очередь и подсказки выдаёт детерминированный `tools/triage.py plan`, а валидацию и запись делает `tools/triage.py apply`. Уровень `Medium` нужен координатору для перекрёстной сверки отчёта `browser`-субагента (`tire_size` ↔ `confirmed_trim` ↔ визуальные признаки) и просмотра скриншота через `read_file` при спорном/обрезанном шильдике.
- **Автоматический запуск из фоновой автоматизации (`auctioneer-triage`):** если стартовая сессия автоматизации запущена на дефолтной модели `agentapi`, координатор после Шага 1 (`triage.py plan` с `total_targets > 0`) делегирует Шаги 2–3 воркеру `invoke_subagent(TypeName="self", Model="Gemini Helium (Medium)", Role="Passport Triage Runner")` с запретом повторять делегирование и требованием оставлять `browser` на `Model: "flash"`.
- **Если шильдик отсутствует или нечитаем:** не угадывать и не эскалировать модель — оставлять `null` / `unknown` (до появления новых фото или разбора в [REPAIR.md](REPAIR.md)).

---

## Алгоритм запуска

### Шаг 1. Сформировать очередь паспортного триажа (`plan`)

```bash
python3 tools/triage.py plan [--search vw-tiguan-2021-2021] [--trim-only] [--out /tmp/triage_plan.json]
```

Команда возвращает только активные (не `sold`/`won`/`disappeared`/`rejected` и не деактивированные) лоты, которым требуется:
- `confirm_trim` (`vehicle.trim == "unknown"`);
- `confirm_manufacture_year` (`declaration_year - year >= 6` и `vehicle.manufacture_year == null`).

В каждом элементе `targets[]` выдаются `url`, `possible_trims`, `allowed_trims` и готовая подсказка `rule_hint` из `rules/<line>.yaml`.

Если `total_targets == 0` — этап пропускается.

### Шаг 2. Визуальная проверка по фото и шильдику двери

Открыть `url` каждого лота из `targets[]` в браузере (если `bid.cars` недоступен, проверить фото на IAAI/Copart/VinScan/FinalBid) и определить:

- **Для `vw-tiguan-2021-2021` (`pos4=2`, подробный чек-лист в [rules/vw-tiguan-2021-2021.md](rules/vw-tiguan-2021-2021.md) §3):**
  1. **Табличка шин (Tire and Loading Information, B-pillar):**
     - `255/40 R20` → **`SE R-Line Black`** (целевая);
     - `215/65 R17` → **`SE`** (исключается);
     - `235/50 R19` → **`SEL`** (исключается).
  2. **Внешние и салонные признаки (если фото таблички шин нет или нечитаемо):**
     - `SE R-Line Black`: 20" чёрные диски, спортивные бамперы R-Line в цвет кузова, шильдики R-Line на передних крыльях и решётке, антихром окон/рейлингов, панорамная крыша, **чёрный потолок**, руль R-Line.
     - `SE`: некрашеный чёрный пластик по низу, 17" серебристые диски, светлый потолок, нет шильдиков R-Line.
     - `SEL`: 19" серебристые диски, хром-окантовка и серебристые рейлинги, панорама со **светлым потолком**, цифровая приборка Digital Cockpit, нет шильдиков R-Line.
- **Дата выпуска (`MFD BY ... MM/YY` на Federal Certification Label, B-pillar):**
  - записать точную строку (`03/21`, `11/20` и т. п.) и/или 4-значный год (`2021` / `2020`).
  - если фото шильдика отсутствует или нечитаемо — оставить поле пустым (`null`), не угадывать!

### Шаг 3. Записать результаты и пересобрать доску (`apply`)

Собрать наблюдения в JSON ([schemas/raw_triage.schema.json](schemas/raw_triage.schema.json)) или компактный TSV:

```tsv
# observed_at=2026-12-27T00:00:00Z
lot_id	vin	confirmed_trim	manufacture_year	manufacture_date_raw	evidence
0-46302653	3VV2B7AX9MM033560	SE	2020	11/20	Фото 8: шильдик 11/20, 215/65 R17, светлый потолок, нет R-Line
1-79503096	3VV2B7AX1MM110678	SE R-Line Black	2021	04/21	Фото 10: шильдик 04/21, 255/40 R20, чёрные 20" диски, шильдик R-Line, чёрный потолок
```

Проверить (dry-run) и применить:

```bash
python3 tools/triage.py apply --obs /tmp/triage_obs.tsv --dry-run
python3 tools/triage.py apply --obs /tmp/triage_obs.tsv --write [--force] [--commit --push]
```

*(Поле `evidence` обязательно для подтверждения фактов триажа и сохраняется в `provenance.<field>.evidence` карточки VIN. Флаг `--force` разрешает перезапись факта того же ранга, но никогда не позволяет перебить более высокий источник `window_sticker` или `owner`.)*

Что делает `apply`:
1. Атомарно валидирует все записи (неизвестная комплектация, противоречие `manufacture_year` ↔ `manufacture_date_raw`, пустое `evidence` или несоответствие `lot_id` ↔ `vin` прерывают запуск до записи файлов).
2. Обновляет **только** паспорт `registry/vehicles/<line>/<VIN>.md` через `tools/registry.py:apply_vehicle_facts` (`trim`, `manufacture_year`, `manufacture_date_raw` и `provenance`). YAML карточек лотов не мутируется.
3. Перерендеривает Markdown-тело всех связанных лотов этого VIN (`rerender_lots_for_vin`) — производный `D`, снятие `unknown_vin`, сигнал `excise_over_6y` и предупреждение о тройном акцизе обновляются автоматически, а нецелевые `new`-лоты деактивируются в `hidden_out_of_criteria`.
4. Пересобирает [BOARD.md](BOARD.md) и при `--commit` коммитит изменения прямо в `main`.
