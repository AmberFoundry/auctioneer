---
schema_version: 3
entity: vehicle
vin: {vin}
line: {line}
vehicle:
  make: {make}
  model: {model}
  year: {year}
  manufacture_year: null
  manufacture_date_raw: null
  trim: {trim}
  engine: {engine}
  body: {body}
  drive: {drive}
  confirmed_packages: []
  window_sticker_source: null
  first_seen_at: {first_seen_at}
provenance: {}
external_history_rounds: []
---

# {year} {make} {model} {trim_display} — {vin}

## Паспорт

| Параметр | Значение |
|---|---|
| VIN | `{vin}` |
| Линейка | `{line}` |
| Модель / MY | {year} {make} {model} |
| Год выпуска (шильдик) | Не подтверждён |
| Комплектация / мотор | {trim_display} |
| Кузов / привод | {body} / {drive} |
| Подтверждённые пакеты | — |

## Лоты

<!-- auto:vehicle-lots:start -->
_Связанных лотов пока нет._
<!-- auto:vehicle-lots:end -->
