---
schema_version: 3
entity: vehicle
vin: WA1BAAFYXM2029812
line: audi-q5-2021-2024
vehicle:
  make: Audi
  model: Q5
  year: 2021
  manufacture_year: 2020
  manufacture_date_raw: 11/20
  trim: Premium Plus
  engine: 45 TFSI
  body: SUV
  drive: AWD
  confirmed_packages: []
  window_sticker_source: null
  first_seen_at: 2026-12-22T07:06:00Z
provenance:
  trim:
    source: vin_rules_high
    actor: monitor
    lot_id: 0-45239581
    verified_at: 2026-12-22T07:06:00Z
    evidence: null
  manufacture_year:
    source: door_sticker
    actor: triage
    lot_id: 0-45239581
    verified_at: 2026-12-22T07:06:00Z
    evidence: "Шильдик двери B-pillar: 11/20 (мигрировано из v2)"
  engine:
    source: vin_rules_high
    actor: monitor
    lot_id: 0-45239581
    verified_at: 2026-12-22T07:06:00Z
    evidence: null
  body:
    source: vin_rules_high
    actor: monitor
    lot_id: 0-45239581
    verified_at: 2026-12-22T07:06:00Z
    evidence: null
  drive:
    source: vin_rules_high
    actor: monitor
    lot_id: 0-45239581
    verified_at: 2026-12-22T07:06:00Z
    evidence: null
external_history_rounds: []
---

# 2021 Audi Q5 Premium Plus 45 TFSI — WA1BAAFYXM2029812

## Паспорт

| Параметр | Значение |
|---|---|
| VIN | `WA1BAAFYXM2029812` |
| Линейка | `audi-q5-2021-2024` |
| Модель / MY | 2021 Audi Q5 |
| Год выпуска (шильдик) | 2020 (`11/20`) |
| Комплектация / мотор | Premium Plus 45 TFSI |
| Кузов / привод | SUV / AWD |
| Подтверждённые пакеты | — |
| Впервые замечен | `2026-12-22T07:06:00Z` |
| Подтверждения (`provenance`) | `manufacture_year` (`door_sticker`): Шильдик двери B-pillar: 11/20 (мигрировано из v2) |

## Лоты

<!-- auto:vehicle-lots:start -->
| Лот | Площадка | Состояние торгов | Решение | Пробег | `D` | `R` | Ставка / Резерв / BN | Торги (GMT) |
|---|---|---|---|---:|---:|---|---|---|
| [0-45239581](../../lots/audi-q5-2021-2024/0-45239581.md) | IAAI | `upcoming` | `new` | 32k | **94.6** | — | Bid $1,800 | `2026-12-29T19:30:00Z` |
<!-- auto:vehicle-lots:end -->
