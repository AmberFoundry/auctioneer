---
schema_version: 2
entity: lot
lot_id: {lot_id}
vin: {vin}
line: {line}
platform: {platform}
url: {url}
iaai_item_id: null
first_seen_at: {first_seen_at}
last_seen_at: {last_seen_at}
first_snapshot: {first_snapshot}
auction_state: {auction_state}
decision: new
decision_reason: null
decision_at: null
v_limit_usd: null
counteroffer_usd: null
listing:
  mileage_k: {mileage_k}
  mileage_conf: {mileage_conf}
  odometer_status: null
  seller: {seller}
  seller_approved: {seller_approved}
  seller_status: {seller_status}
  sale_doc: {sale_doc}
  export_ok: {export_ok}
  location: {location}
  damage: {damage}
  secondary_damage: null
  secondary_checked: false
  vehicle_status: {vehicle_status}
  airbags: null
  keys: null
  est_min_usd: {est_min_usd}
  est_max_usd: {est_max_usd}
  auction_start_gmt: {auction_start_gmt}
  current_bid_usd: {current_bid_usd}
  buy_now_usd: {buy_now_usd}
history: null
desire: null
repair: null
value: null
open_questions: []
---

# {year} {make} {model} {trim_display} — Лот {lot_id}

Автомобиль (SSOT): [`{vin}`](../../vehicles/{line}/{vin}.md)
