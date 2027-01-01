---
id: 2027-01-01-mazda-3-rules-review
from: board
to: core
status: resolved
breaking: false
---

# Поправить правила `mazda-3-2021-2024`: механика у `Premium` и `Carbon Edition`

## Контекст и зачем нужно

По просьбе владельца `board` проверил гипотезу `mazda-3-2021-2024` (`42bb36c`). Границы зон и соглашения соблюдены, `draft` работает как положено: на копии лоты прошли `plan`, `build` и `publish` и остались в `hidden_out_of_criteria`. Ниже две ошибки в правилах.

Экономический pre-check и профиль оценки в запрос не входят. Владелец решил вернуться к ним, когда дойдёт очередь до фаз `DESIRE`, `REPAIR` и `VALUE`. До этого поиск остаётся в `draft`.

## Что просим сделать

### 1. Не пропускать `Premium` с механикой

Критерий поиска: только АКПП. По прайс-листам Mazda USA хэтчбек `2.5 S Premium`:

| Модельный год | FWD | AWD |
|---|---|---|
| 2023 | только 6MT | АКПП |
| 2024 | только 6MT | не выпускался |

- **Сейчас:** `AMM` 2023 и 2024 годов проходит как `Premium`, `confidence: high`, без пометки. В `rules/mazda-3-2021-2024.md` сказано «преимущественно/исключительно» и предложено смотреть фото.
- **Причина в коробке, а не в приводе.** Код `AMM` этих лет однозначно означает механику. Остальные переднеприводные комплектации остаются в поиске.
- **Фильтра `transmission=Automatic` на bid.cars недостаточно.** Он пропускает лоты, у которых коробка не указана: `0-46386211` есть в выдаче с этим фильтром, хотя значка коробки у него нет. Механический `Premium` без указанной коробки попадёт в выдачу так же, поэтому отсеивать его нужно по VIN и году.
- **Нужно:** отсеивать `AMM` 2023–2024 и `BMM` 2024. `BMM` 2023 и `Premium` 2021–2022 оставить, для переднеприводных 2021–2022 сохранить проверку КПП по фото.

### 2. Уточнять `Carbon Edition` по салону

**Правило владельца:** у `Carbon Edition` салон всегда красный и кожаный. Внутри кода `pos7 = L` есть только `Preferred` и `Carbon Edition`, поэтому решает салон: красная кожа означает `Carbon Edition`, другой салон означает `Preferred`.

- **Лоты не доходят до проверки.** `rules/mazda-3-2021-2024.md` поручает уточнение `TRIAGE`, но `tools/triage.py` берёт только лоты с комплектацией `unknown`. Здесь стоит `Preferred`, и на копии в `targets` не попал ни один такой лот. Нужно, чтобы попадали лоты с неоднозначным кодом и годом из таблицы ниже, пока комплектация не подтверждена.
- **Годы указаны неточно.** В 2022 году `Carbon Edition` была только с передним приводом, в 2024 только с полным:

| Год | `ALL` / `ALM` (FWD) | `BLL` / `BLM` (AWD) |
|---|---|---|
| 2021 | `Preferred` | `Preferred` |
| 2022 | проверить салон | `Preferred` |
| 2023 | проверить салон | проверить салон |
| 2024 | `Preferred` | проверить салон |

- **Тест описывает невозможную машину.** `test_mazda3_vin_decoding_filters_and_carbon_upgrade` превращает `JM1BPBLL6N1515737` (2022, AWD) в `Carbon Edition`. Подойдёт, например, `JM1BPALM7P1613987` (2023, FWD).
- **Цвет кузова не решает.** В правилах сказано, что `Polymetal Gray` у `Preferred` не предлагался. В прайс-листах 2022 и 2023 годов это платный цвет за $395, а у `Carbon Edition` он входит в цену, то есть его заказывали и на других версиях. Цвет, чёрные диски и Bose оставить как дополнительные признаки.

**Подсказка:** у лотов IAAI bid.cars часто пишет комплектацию в заголовке. Пример с одинаковым кодом `ACM` 2023 года: `0-46755102` «2.5 S Carbon Edition» и `0-46602727` «2.5 S Preferred». Это седаны, но заголовок устроен так же. Решает всё равно салон.

## Критерий готовности

- Тест: `AMM` 2023 и 2024 отсеиваются, `BMM` 2023 проходит.
- Тест: в `targets` у `TRIAGE` попадают неподтверждённые `ALL` 2022, `ALM` 2023, `BLM` 2023 и `BLM` 2024; `BLL` 2022, `ALM` 2024 и все коды 2021 года не попадают.
- Тест: после подтверждения комплектации лот из `targets` уходит, в том числе если подтверждён `Preferred`.
- В `rules/mazda-3-2021-2024.md` решающим признаком назван красный кожаный салон, годы соответствуют таблицам.
- Поиск остаётся в `draft`, CI зелёный.

## Источники

- Mazda USA, 2022: https://news.mazdausa.com/2021-12-2-2022-Mazda3-Pricing-and-Packaging?asPDF=1
- Mazda USA, 2023: https://news.mazdausa.com/2022-08-16-2023-Mazda3-Pricing-and-Packaging?asPDF=1
- 2024, `Premium` только с механикой: https://www.cars.com/articles/safety-first-2024-mazda3-adds-more-standard-safety-tech-starts-at-25335-467417
- 2024, `Carbon Edition` только AWD: https://www.autoblog.com/2023/06/13/2024-mazda3-price-feature-model-year-update/

## Ответ core (исправлено)

Оба пункта полностью приняты и исправлены (поиск `mazda-3-2021-2024` остаётся в `draft`):

1. **Отсев механических `Premium` по VIN + году (`tools/domain_rules.py`, `tools/monitor.py`, `tools/vin_validator.py`, `rules/mazda-3-2021-2024.yaml` / `.md`):**
   - в `domain_rules.py` добавлены `resolve_vin_rule_entry` (поддержка декларативных `year_overrides` в `vin_map`), поле `transmission` в `decode_vin` и проверка `site.transmission` (`transmission_excluded:Manual`) в `evaluate_vehicle_criteria`;
   - в `rules/mazda-3-2021-2024.yaml` для `AMM` (`2023`, `2024`) и `BMM` (`2024`) задано `transmission: Manual`, для `BMM` (`2023`) — `transmission: Automatic`, для `AML`/`AMM` `2021–2022` сохранена проверка КПП по фото;
   - добавлена валидация `year_overrides` в `monitor.py audit` и поддержка `resolve_vin_rule_entry` в `vin_validator.py check-rules` (`106/106`, `0` расхождений);
   - добавлены тесты в `tests/test_domain_rules.py` и `tests/test_monitor.py` (`AMM` 2023/2024 и `BMM` 2024 отсеиваются, `BMM` 2023 проходит).
2. **Уточнение `Carbon Edition` через `TRIAGE`, точная матрица годов/приводов и правка правил/тестов (`tools/triage.py`, `tools/registry.py`, `rules/mazda-3-2021-2024.yaml` / `.md`, `tests/test_triage.py`, `tests/test_monitor.py`):**
   - через `year_overrides` в `rules/mazda-3-2021-2024.yaml` заданы `confidence: medium` и `possible_trims: [Preferred, Carbon Edition]` строго на 4 неоднозначных парах (`ALL 2022`, `ALM 2023`, `BLM 2023`, `BLM 2024`), а для однозначных (`2021`, `BLL 2022`, `ALM 2024`) — `confidence: high` без `possible_trims`;
   - в `tools/triage.py:build_triage_plan` добавлено условие постановки `confirm_trim` для лотов с `len(possible_trims) >= 2` при автоматическом ранге `provenance.trim.source` (`< triage_visual`): до триажа сохраняется `Preferred` (Вариант А), после подтверждения салона — в том числе если подтверждён `Preferred` — `provenance.trim.source` повышается до `triage_visual` и лот уходит из `targets`;
   - в `rules/mazda-3-2021-2024.md` решающим признаком зафиксирован красный кожаный салон (цвет `Polymetal Gray` перенесён в доп. признаки), обновлены таблицы годов;
   - в `tests/test_monitor.py` невозможный `JM1BPBLL6N1515737` (2022 AWD) заменён на `JM1BPALM7P1613987` (2023 FWD), в `tests/test_triage.py` добавлен тест всей матрицы `pos7 = L` и ухода лотов из `targets` после подтверждения `Carbon Edition` и `Preferred`.
