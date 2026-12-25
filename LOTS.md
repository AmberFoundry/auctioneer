# Управление состояниями лотов (Agent Runbook)

Регламент жизненного цикла лота (`registry/lots/<line>/<lot_id>.md`) и инструкция по безошибочному переводу лотов между состояниями через CLI [`tools/registry.py`](tools/registry.py).

- Управляющий контур поисков (гипотез) описан отдельно в [SEARCH.md](SEARCH.md).
- Границы полномочий и правила коммитов в `main` — в [AGENTS.md](AGENTS.md).

---

## 1. Главный принцип: `VIN` статичен, состояния живут только у лота

- **`registry/vehicles/<line>/<VIN>.md`** — статичный паспорт автомобиля. У `VIN` **нет** ни `decision`, ни `auction_state`, и переводить `VIN` между статусами нельзя.
- **`registry/lots/<line>/<lot_id>.md`** — конкретное выставление на площадке (IAAI `0-*` / Copart `1-*`). Все решения владельца и статусы торгов принадлежат именно лоту.
- Если тот же автомобиль (`VIN`) повторно выставлен на аукцион под новым `lot_id`, создаётся **новая** карточка лота (`decision: new`, `auction_state: upcoming`); старый лот остаётся в реестре как история и не перезаписывается.
- **Никогда не редактируйте YAML-фронтматтер карточек лотов руками** для смены статусов — всегда используйте `tools/registry.py decide`. CLI сам проверяет переходы и инварианты, обновляет `decision_at`, синхронизирует таблицу лотов в карточке `VIN` и пересобирает [BOARD.md](BOARD.md).

---

## 2. Две независимые оси состояния лота

Состояние каждого лота описывается парой независимых полей: **`decision`** (решение владельца) и **`auction_state`** (факт торгов).

### 2.1. `decision` — решение владельца

Меняется **только по прямому указанию владельца**. Агенты `MONITOR`, `HISTORY`, `DESIRE`, `REPAIR`, `VALUE` никогда не меняют `decision` самовольно.

| Значение | Смысл | Где отображается в `BOARD.md` |
|---|---|---|
| **`new`** | Автоматически найден мониторингом; владелец ещё не разбирал | Раздел 4 «Новые» (только если поиск `active` и лот проходит текущие критерии) |
| **`watching`** | Отобран владельцем в наблюдение; готовим `HISTORY` / `REPAIR` / `VALUE` | Раздел 3 «В наблюдении» (даже если поиск приостановлен или сузил критерии) |
| **`bidding`** | Владелец участвует в торгах (или уже выиграл лот с `auction_state: won`) | Раздел 2 «В торгах» (пока не финальный) / Раздел 6 «Архив» (при `won`) |
| **`rejected`** | Лот отклонён владельцем; исключён из плановых проверок по умолчанию | Раздел 6 «Завершённые и архив» (только счётчик) |

#### Карта допустимых переходов `decision` (`ALLOWED_DECISION_TRANSITIONS`)

```text
new      ──► watching | bidding | rejected
watching ──► bidding  | rejected | new
bidding  ──► watching | rejected          (переход bidding -> new запрещён!)
rejected ──► watching | bidding | new
```

- **Основания для возврата `bidding → watching | rejected`:**
  - проиграли торги (не дотянули по ставке);
  - страховая отказала в продаже (`refused` / `not_sold`) или не сошлись по `counteroffer`;
  - передумали участвовать до начала торгов.
- **Выигранный лот НЕ переводится из `bidding`:** у `decision` нет значения `won`. Победа фиксируется парой `decision: bidding` + `auction_state: won`.
- Переход `bidding → new` заблокирован защитой CLI (переопределение `--force` допустимо только при явном указании владельца, например при исправлении ошибки ввода).

### 2.2. `auction_state` — состояние торгов

Разделён на **публичный** и **участнический** уровни:

| Уровень | Значение | Смысл | Кто обновляет |
|---|---|---|---|
| Публичный | **`upcoming`** | Торги предстоят (дата назначена или ожидается) | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`live`** | Торги идут прямо сейчас | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`pending_result`** | Торги прошли, итог не подтверждён (`On Approval` / `Result Pending`) | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`not_sold`** | Раунд завершился без продажи (и мы не участвовали / вышли из торгов) | `HISTORY` / CLI |
| Публичный | **`sold`** | Подтверждённая продажа другому покупателю (или без нашего участия) | `MONITOR` / `HISTORY` / CLI |
| Публичный | **`disappeared`** | Лот исчез из выдачи до подтверждённого результата | `MONITOR` / CLI |
| Участнический | **`counteroffer`** | Страховая прислала встречное предложение по цене (`counteroffer_usd`) | **Только владелец** через `decide` |
| Участнический | **`refused`** | Страховая отказала / выставила жёсткое «take it or leave it», мы не сошлись | **Только владелец** через `decide` |
| Участнический | **`won`** | Мы выиграли лот (финальное состояние) | **Только владелец** через `decide` |

### 2.3. Жёсткие инварианты (проверяются в `decide` и `audit`)

1. **Участнические статусы (`counteroffer`, `refused`, `won`) допустимы ТОЛЬКО при `decision: bidding`.**
   - Попытка поставить `--auction-state counteroffer|refused|won` лоту с `decision != bidding` завершится ошибкой (нужно в той же команде передать `--decision bidding`, если лот ещё не в `bidding`).
   - **Частая ошибка агентов при выходе из `bidding`:** если у лота сейчас `decision: bidding` и `auction_state: counteroffer` (или `refused`), команда с одним `--decision watching` или `--decision rejected` **упадёт с ошибкой валидации**, потому что `counteroffer`/`refused` останутся на лоте вне `bidding`. При выходе из `bidding` **обязательно** передайте публичный `--auction-state` (обычно `not_sold`, либо `upcoming`, если лот уже перевыставлен на новую дату, либо `sold`, если ушёл другому покупателю).
2. **Защита от затирания:** `MONITOR` и `HISTORY` никогда не перезаписывают `won`, `counteroffer` или `refused` менее точными публичными статусами (`sold`, `pending_result`, `not_sold`, `disappeared`) в рамках того же раунда.
3. **Автоочистка `counteroffer_usd`:** при смене `--auction-state` с `counteroffer` на любой другой статус CLI автоматически сбрасывает `counteroffer_usd` в `null`.

---

## 3. Справочник CLI `tools/registry.py decide`

```bash
python3 tools/registry.py decide \
  --lot <lot_id>[,<lot_id2>...] \
  [--decision new|watching|bidding|rejected] \
  [--auction-state upcoming|live|pending_result|not_sold|sold|disappeared|counteroffer|refused|won] \
  [--reason "Текст причины или комментария"] \
  [--v-limit <USD>] \
  [--counteroffer <USD>] \
  [--force] \
  [--commit] [--push]
```

*(На Windows, если `python3` не в `PATH`, используйте путь к установленному интерпретатору Python 3.)*

| Флаг | Назначение и нюансы |
|---|---|
| `--lot` | **Обязателен.** Номер лота (`0-XXXXXXXX` или `1-XXXXXXXX`), **не VIN**. Можно передать несколько через запятую или пробел в кавычках: `--lot "0-46141803,1-75017176"`. |
| `--decision` | Новое решение владельца (`new \| watching \| bidding \| rejected`). Если не передан — сохраняется текущее. |
| `--auction-state` | Новый статус торгов. Если не передан — сохраняется текущий (но см. инвариант 2.3 при выходе из `bidding`!). |
| `--reason` | Причина решения или заметка к событию (`decision_reason`). Передача пустой строки `--reason ""` очищает поле (`null`). |
| `--v-limit` | Верхний предел ставки владельца в USD (`v_limit_usd`, округляется до целого). Передача `--v-limit 0` очищает поле (`null`). |
| `--counteroffer` | Сумма встречного предложения страховой в USD (`counteroffer_usd`). Используется вместе с `--auction-state counteroffer`. Передача `--counteroffer 0` очищает поле. |
| `--force` | Отключает проверку `ALLOWED_DECISION_TRANSITIONS` (например, для `bidding → new`). **Не отключает** инвариант участнических статусов. Использовать только по явному указанию владельца. |
| `--commit` / `--push` | Автоматически делает `git add registry/ BOARD.md`, коммит в `main` (`Decision update: N lot(s)`) и (с `--push`) пуш в `origin/main`. |

Что делает команда автоматически:
1. Валидирует существование лота, допустимость перехода `decision` и инвариант `auction_state`.
2. Обновляет `registry/lots/<line>/<lot_id>.md` (включая `decision_at` в UTC).
3. Синхронизирует сводную таблицу лотов в `registry/vehicles/<line>/<VIN>.md`.
4. Пересобирает [BOARD.md](BOARD.md).

---

## 4. Типовые сценарии (команды-рецепты)

Ниже — готовые команды для всех типовых указаний владельца. Замените `<lot_id>` и значения аргументов на фактические из запроса.

### Взять лот в наблюдение (`new → watching`)
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision watching
```

### Отклонить один или несколько лотов (`* → rejected`)
```bash
python3 tools/registry.py decide --lot 1-80646336 --decision rejected --reason "Высокий риск ремонта / не подходит"
# Пакетно:
python3 tools/registry.py decide --lot "1-75017176,1-75741866" --decision rejected --reason "Высокий пробег и слабая комплектация"
```

### Вернуть отклонённый лот обратно (`rejected → watching` или `new`)
```bash
python3 tools/registry.py decide --lot 1-80646336 --decision watching --reason "Пересмотрели после снижения резерва"
```

### Пойти в торги и задать лимит ставки (`watching → bidding`)
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --v-limit 14650 --reason "Играем до b15"
```

### Обновить лимит ставки без смены статуса
```bash
python3 tools/registry.py decide --lot 0-46141803 --v-limit 15000
```

### Зафиксировать встречное предложение страховой (`counteroffer`)
*(Подсвечивается на `BOARD.md` как `🔥 COUNTEROFFER $...` и поднимается в верх секции «В торгах».)*
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --auction-state counteroffer --counteroffer 15500 --reason "Страховая просит $15,500 после нашей ставки $14,650"
```

### Зафиксировать отказ страховой (`refused`)
*(Оставляем в `bidding`, пока владелец решает — ждать следующий раунд или закрыть лот.)*
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --auction-state refused --reason "Страховая отклонила $14,650, take it or leave it $16,000"
```

### Зафиксировать победу на торгах (`won`)
*(Финальное состояние: `decision` остаётся `bidding`, `auction_state` становится `won`, `counteroffer_usd` обнуляется.)*
```bash
python3 tools/registry.py decide --lot 0-46141803 --decision bidding --auction-state won --reason "Выиграли за $14,400"
```

### Выйти из торгов после проигрыша / отказа / `counteroffer` (`bidding → watching | rejected`)
**Обязательно указать публичный `--auction-state`**, если лот был в `counteroffer` или `refused`:
```bash
# Не отдали на этом раунде, но продолжаем следить за возможным перевыставлением этого же лота:
python3 tools/registry.py decide --lot 0-46141803 --decision watching --auction-state not_sold --v-limit 0 --reason "Не сошлись по counteroffer $15,500, ждём перевыставления"

# Проиграли торги другому покупателю и закрываем лот:
python3 tools/registry.py decide --lot 0-46141803 --decision rejected --auction-state sold --v-limit 0 --reason "Ушёл за $15,800 выше нашего лимита $14,650"

# Передумали участвовать до начала торгов (лот ещё upcoming):
python3 tools/registry.py decide --lot 0-46141803 --decision watching --v-limit 0 --reason "Пауза до ответа посредника"
```

---

## 5. Протокол коммита для агента

1. **Если владелец назвал VIN вместо `lot_id`:** найдите актуальный `lot_id` в `registry/vehicles/<line>/<VIN>.md` (если у VIN несколько лотов — уточните у владельца, к какому именно `lot_id` относится решение).
2. **Обновите `main` до изменений:**
   ```bash
   git fetch origin && git rebase origin/main
   ```
3. **Выполните `tools/registry.py decide ...`** (без `--commit`, если хотите сначала проверить diff и аудит).
4. **Проверьте целостность реестра:**
   ```bash
   python3 tools/registry.py audit
   ```
5. **Закоммитьте и запушьте в `main`:**
   - включайте только `registry/` и `BOARD.md`;
   - **НЕ добавляйте запись в [CHANGELOG.md](CHANGELOG.md)** — решения владельца по лотам в системный журнал не вносятся ([AGENTS.md](AGENTS.md));
   - никаких веток `lot/*`, PR и force push.
