#!/usr/bin/env python3
"""Deterministic lot scoring CLI (independent DESIRE / REPAIR / VALUE axes) for AmberFoundry/auctioneer.

Shared infrastructure for DESIRE.md, REPAIR.md, VALUE.md (reads/writes SSOT registry/vehicles/ + registry/lots/).

Subcommands:
  plan     Discover active lots from registry/ and list missing inputs for chosen axis (desire|repair|value|all).
  desire   Independently compute DESIRE (D) and optionally write directly to registry/lots/.
  repair   Independently compute REPAIR (R) + gates and optionally write directly to registry/.
  value    Independently compute Georgia VALUE (V) and optionally write directly to registry/.
  build    Unified compute command supporting --axis desire|repair|value|all (never overwrites other axes).
  calc-v   Standalone Georgia landed-cost, customs, equity, and b_max calculator.
  publish  Write computed axis block(s) to registry/lots/ + permanent passport facts to registry/vehicles/ locally (use git_sync.py publish --zone core to commit/push).
  audit    Validate rules/scoring.yaml math invariants and active-search profile alignment.

Exit codes:
  0  Success
  1  Configuration, argument, or runtime error
  5  Audit found policy or data errors
"""

from __future__ import annotations

import argparse
import copy
import json
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT_DEFAULT = SCRIPT_DIR.parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from mini_yaml import load_yaml_file  # noqa: E402
import domain_rules  # noqa: E402
import registry as reg  # noqa: E402

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_AUDIT_FAIL = 5

LOT_ID_RE = re.compile(r"^[01]-\d+$")
VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
STATE_CODE_RE = re.compile(r"\(([A-Z]{2})\)")
VALID_AXES = ("desire", "repair", "value", "all")


# ---------------------------------------------------------------------------
# Config & State I/O
# ---------------------------------------------------------------------------

def utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def load_scoring_config(repo_root: Path) -> dict[str, Any]:
    path = repo_root / "rules" / "scoring.yaml"
    if not path.exists():
        raise FileNotFoundError(f"Missing scoring config: {path}")
    cfg = load_yaml_file(path)
    if not isinstance(cfg, dict) or "profiles" not in cfg:
        raise ValueError(f"Invalid scoring config format: {path}")
    return cfg


def empty_lot_scoring() -> dict[str, Any]:
    return {"schema_version": 1, "updated_at": None, "lots": {}}


def load_json_state(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default))
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_state(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    path.write_text(text, encoding="utf-8", newline="\n")


def _load_latest_snapshots_by_lot(repo_root: Path) -> dict[str, dict[str, Any]]:
    snap_root = repo_root / "snapshots"
    by_lot: dict[str, dict[str, Any]] = {}
    if not snap_root.exists():
        return by_lot
    for search_dir in sorted(snap_root.iterdir()):
        if not search_dir.is_dir():
            continue
        csvs = sorted(p for p in search_dir.glob("*.csv") if p.is_file())
        if not csvs:
            continue
        latest = csvs[-1]
        with latest.open("r", encoding="utf-8", newline="") as fh:
            for row in csv.DictReader(fh):
                lid = (row.get("lot_id") or "").strip()
                if not LOT_ID_RE.match(lid):
                    continue
                row["_snapshot_path"] = latest.relative_to(repo_root).as_posix()
                row["_search"] = search_dir.name
                by_lot[lid] = row
    return by_lot


def _load_model_rules_cache(repo_root: Path, scoring_cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    cache: dict[str, dict[str, Any]] = {}
    for pid, prof in (scoring_cfg.get("profiles") or {}).items():
        ref = prof.get("model_rules")
        if not ref:
            continue
        p = Path(ref) if Path(ref).is_absolute() else (repo_root / ref)
        if p.exists():
            cache[pid] = load_yaml_file(p)
    return cache


def _parse_int_or_none(raw: Any) -> int | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    try:
        return int(round(float(str(raw).replace(",", "").strip())))
    except (TypeError, ValueError):
        return None


def _parse_float_or_none(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, bool):
        return None
    try:
        return float(str(raw).replace(",", "").strip())
    except (TypeError, ValueError):
        return None


def _fmt_usd(val: int | float | None) -> str:
    if val is None:
        return "—"
    iv = int(round(float(val)))
    sign = "-" if iv < 0 else ""
    return f"{sign}${abs(iv):,}"


def _fmt_signed_usd(val: int | float | None) -> str:
    if val is None:
        return "—"
    iv = int(round(float(val)))
    sign = "+" if iv > 0 else ("-" if iv < 0 else "")
    return f"{sign}${abs(iv):,}"


# ---------------------------------------------------------------------------
# 1. Desirability Score (D) — pure math delegated to `tools/registry.py`
# ---------------------------------------------------------------------------

compute_s_mileage = reg.compute_s_mileage
compute_desirability = reg.compute_desirability


def extract_trim_and_engine(
    vin: str | None,
    card_trim: str | None,
    model_rules: dict[str, Any] | None,
    profile: dict[str, Any],
) -> dict[str, Any]:
    """Extract canonical trim and engine separately via VIN + rules/<model>.yaml, with safe fallback."""
    trim_out: str | None = None
    engine_out: str | None = None
    source = "unknown"
    vin_notes: list[str] = []

    if vin and model_rules:
        dec = domain_rules.decode_vin(vin, model_rules)
        if dec.get("valid"):
            source = "vin"
            raw_t = dec.get("trim")
            raw_e = dec.get("engine")
            if raw_t and str(raw_t).lower() != "unknown":
                trim_out = str(raw_t)
            else:
                vin_notes.append(f"VIN-код `{dec.get('code')}`: комплектация не подтверждена (unknown/low confidence)")
            if raw_e and str(raw_e).lower() != "unknown":
                engine_out = str(raw_e)

    # Fallback / supplement from card_trim when VIN unavailable or missing engine
    ct = (card_trim or "").strip()
    if ct and ct.lower() != "unknown":
        known_trims = sorted((profile.get("trim_by_year") or {}).keys(), key=len, reverse=True)
        known_engines = sorted((profile.get("engine_scores") or {}).keys(), key=len, reverse=True)
        if engine_out is None:
            for eng in known_engines:
                if eng.lower() in ct.lower():
                    engine_out = eng
                    if source == "unknown":
                        source = "card_trim"
                    break
        if trim_out is None:
            for tr in known_trims:
                if tr.lower() in ct.lower():
                    trim_out = tr
                    if source == "unknown":
                        source = "card_trim"
                    break

    # Single-engine profiles (e.g. Tiguan 2.0 TSI) can fill canonical engine if only 1 exists
    eng_scores = profile.get("engine_scores") or {}
    if engine_out is None and len(eng_scores) == 1:
        engine_out = next(iter(eng_scores.keys()))

    return {
        "trim": trim_out,
        "engine": engine_out,
        "source": source,
        "notes": vin_notes,
    }


# ---------------------------------------------------------------------------
# 2. Restoration Risk (R) + Non-Technical Gates
# ---------------------------------------------------------------------------

def extract_non_tech_gates(
    lot_meta: dict[str, Any],
    fact: dict[str, Any],
    common_rules: dict[str, Any],
    profile: dict[str, Any],
    obs: dict[str, Any] | None,
    declaration_year: int,
    excise_age_cliff: int = 6,
) -> list[dict[str, str]]:
    """Collect document, seller, odometer, operability, and Georgia MY2021 customs gates."""
    gates: list[dict[str, str]] = []
    obs = obs or {}

    export_ok = fact.get("export_ok")
    if export_ok is None:
        raw_exp = str(lot_meta.get("export_ok") or "").strip().lower()
        export_ok = True if raw_exp == "yes" else (False if raw_exp == "no" else None)
    if export_ok is False:
        gates.append({
            "code": "export_not_confirmed",
            "severity": "blocking_check",
            "message": "У документа отсутствует значок `export_ok: yes` — обязательно проверить возможность вывоза из США и регистрации в Грузии.",
        })

    sale_doc = str(fact.get("sale_doc") or lot_meta.get("sale_doc") or "").strip()
    if sale_doc:
        doc_cls = domain_rules.classify_sale_doc(sale_doc, common_rules)
        if doc_cls == "parts_only":
            gates.append({
                "code": "doc_parts_only",
                "severity": "blocking_check",
                "message": f"Документ `{sale_doc}` относится к `parts_only` / `nonrepairable` — проверить легальность регистрации в Грузии.",
            })
        elif doc_cls == "clean":
            gates.append({
                "code": "flag_check_doc",
                "severity": "warning",
                "message": f"Чистый титул у страховой (`{sale_doc}`, `flag: check_doc`) — проверить причину попадания на аукцион.",
            })
        elif doc_cls == "unverified":
            gates.append({
                "code": "doc_unverified",
                "severity": "warning",
                "message": f"Нерасшифрованный код документа `{sale_doc}` (`doc: unverified`) — уточнить тип тайтла.",
            })

    seller_status = str(fact.get("seller_status") or lot_meta.get("seller_status") or "").strip().lower()
    if seller_status == "likely_insurance":
        gates.append({
            "code": "seller_likely_insurance",
            "severity": "warning",
            "message": "Продавец `likely_insurance` (`No information` с галочкой) — проверить историю на предмет перекупа/куклы.",
        })
    elif seller_status == "unverified":
        gates.append({
            "code": "seller_unverified",
            "severity": "warning",
            "message": "Продавец не подтверждён — проверить страницу лота до торгов.",
        })

    odo_status = str(fact.get("odometer_status") or "").strip()
    susp_odo = [str(x).lower() for x in ((common_rules.get("mileage") or {}).get("suspicious_odometer_statuses") or [])]
    if odo_status and odo_status.lower() in susp_odo:
        gates.append({
            "code": "suspicious_odometer",
            "severity": "blocking_check",
            "message": f"Сомнительный статус одометра `{odo_status}` — сверить пробег по истории и фото приборки.",
        })

    keys = str(fact.get("keys") or "").strip()
    status_str = str(lot_meta.get("vehicle_status") or "").strip()
    if "missing" in keys.lower() or "key missing" in status_str.lower():
        gates.append({
            "code": "keys_missing",
            "severity": "warning",
            "message": "Ключ отсутствует (`Keys: Missing`) — заложить изготовление/привязку ключа VAG и проверить запуск.",
        })

    non_run = [str(x).lower() for x in (common_rules.get("non_running_statuses") or [])]
    if status_str and any(status_str.lower().startswith(nr) for nr in non_run):
        gates.append({
            "code": "non_running_status",
            "severity": "warning",
            "message": f"Не-ходовой статус `{status_str}` — требуется разбор причины по фото/приборке и повышенный буфер ремонта.",
        })

    dmg_all = f"{lot_meta.get('damage') or ''} {fact.get('secondary_damage') or ''}".lower()
    for wk in (common_rules.get("warn_damage_keywords") or []):
        if str(wk).lower() in dmg_all:
            gates.append({
                "code": "warn_damage_all_over",
                "severity": "warning",
                "message": f"Повреждение `{wk}` — необходим детальный осмотр всех панелей по фото.",
            })

    airbags = str(fact.get("airbags") or "").strip()
    if airbags and airbags.lower() not in ("intact", "none", "not deployed"):
        gates.append({
            "code": "airbags_deployed",
            "severity": "warning",
            "message": f"Подушки безопасности: `{airbags}` — обязателен разбор SRS и учёт фактора VIN в цене на рынке Грузии.",
        })

    # Georgia 6-year excise cliff check for MY2021 (and any MY at age >= cliff)
    my = _parse_int_or_none(lot_meta.get("year"))
    mfg_year = _parse_int_or_none(obs.get("manufacture_year"))
    if my is not None and (declaration_year - my) >= excise_age_cliff:
        if mfg_year is None:
            cc_val = int(profile.get("engine_cc", 1984))
            pen_usd = int(round(((cc_val * 3.0) / 2.59) / 100.0) * 100)
            pen_str = f"{pen_usd:,}".replace(",", " ")
            gates.append({
                "code": "my2021_manufacture_year_unverified",
                "severity": "blocking_check",
                "message": (
                    f"MY{my} на границе 6-летнего порога растаможки Грузии в {declaration_year} г.: "
                    f"проверить год производства на шильдике в проёме двери (`{my - 1}` → возраст {declaration_year - (my - 1)} лет, акциз ×3, ~+${pen_str}!)."
                ),
            })
        elif (declaration_year - mfg_year) > excise_age_cliff:
            gates.append({
                "code": "georgia_excise_triple",
                "severity": "warning",
                "message": (
                    f"Подтверждён выпуск `{mfg_year}` (возраст {declaration_year - mfg_year} лет в {declaration_year} г. > 6): "
                    "применяется тройная ставка акциза `4.50 ₾/см³`."
                ),
            })

    # Expensive repair trim hint (e.g. Prestige on Q5, SEL R-Line on Tiguan)
    exp_trims = [str(t) for t in (profile.get("expensive_repair_trims") or [])]
    canon_trim = str(lot_meta.get("canonical_trim") or "")
    if canon_trim in exp_trims:
        gates.append({
            "code": "expensive_repair_trim",
            "severity": "info",
            "message": f"Комплектация `{canon_trim}`: дорогая оптика/датчики/стёкла повышают смету ремонта при ударе в перед или остекление.",
        })

    return gates


def compute_restoration_risk(
    scoring_cfg: dict[str, Any],
    obs_rr: dict[str, Any] | None,
    gates: list[dict[str, str]],
) -> dict[str, Any]:
    """Aggregate visual diagnostics (dashboard + body map) and 5 weighted R criteria."""
    rr_cfg = scoring_cfg.get("restoration_risk") or {}
    weights = {k: float(v) for k, v in (rr_cfg.get("weights") or {}).items() if float(v) > 0.0}
    w_sum = sum(weights.values())
    allowed = set(int(x) for x in (rr_cfg.get("allowed_scores") or [0, 25, 50, 75, 100]))
    crit_val = int(rr_cfg.get("critical_score", 100))
    warn_to_crit = rr_cfg.get("dashboard_warning_to_criterion") or {}

    obs_rr = obs_rr or {}

    # Dashboard diagnostics
    dash_in = obs_rr.get("dashboard") or {}
    ignition = dash_in.get("ignition_state")
    warnings = [str(w).strip().lower() for w in (dash_in.get("warnings") or []) if str(w).strip()]
    warning_signals: list[dict[str, str]] = [
        {"warning": w, "criterion": str(warn_to_crit.get(w, "unmapped"))}
        for w in warnings
    ]
    dashboard_out = {
        "evaluated": bool(ignition),
        "ignition_state": ignition or "not_inspected",
        "warnings": warnings,
        "warning_signals": warning_signals,
        "odometer_photo_mi": _parse_int_or_none(dash_in.get("odometer_photo_mi")),
        "notes": dash_in.get("notes"),
    }

    # Body damage / missing parts map (hint for repair estimation)
    bmap_in = obs_rr.get("body_map") or {}
    status_counts: dict[str, int] = defaultdict(int)
    for elem, st in bmap_in.items():
        status_counts[str(st)] += 1
    visible_cnt = sum(
        cnt for st, cnt in status_counts.items()
        if st in ("intact", "cosmetic", "deformed", "missing_or_destroyed")
    )
    deformed_or_missing = status_counts["deformed"] + status_counts["missing_or_destroyed"]
    any_damaged = status_counts["cosmetic"] + deformed_or_missing
    body_map_out = {
        "evaluated": visible_cnt > 0,
        "visible_elements": visible_cnt,
        "intact": status_counts["intact"],
        "cosmetic": status_counts["cosmetic"],
        "deformed": status_counts["deformed"],
        "missing_or_destroyed": status_counts["missing_or_destroyed"],
        "not_visible": status_counts["not_visible"],
        "severe_ratio_pct": round(100.0 * deformed_or_missing / visible_cnt, 1) if visible_cnt > 0 else None,
        "any_damage_ratio_pct": round(100.0 * any_damaged / visible_cnt, 1) if visible_cnt > 0 else None,
        "elements": dict(bmap_in),
    }

    # Weighted 5-criterion score
    scores_in = obs_rr.get("scores") or {}
    parsed_scores: dict[str, dict[str, Any]] = {}
    unknown_criteria: list[str] = []
    critical_criteria: list[str] = []

    for crit in weights:
        entry = scores_in.get(crit)
        if not isinstance(entry, dict) or entry.get("score") is None or str(entry.get("score")).lower() == "unknown":
            parsed_scores[crit] = {
                "score": "unknown",
                "reason": (entry.get("reason") if isinstance(entry, dict) else None) or "Визуальный разбор не проведён",
                "source": (entry.get("source") if isinstance(entry, dict) else None),
            }
            unknown_criteria.append(crit)
        else:
            sv = int(entry["score"])
            if sv not in allowed:
                raise ValueError(f"Invalid R score {sv} for {crit}; allowed: {sorted(allowed)}")
            parsed_scores[crit] = {
                "score": sv,
                "reason": str(entry.get("reason") or ""),
                "source": entry.get("source"),
            }
            if sv >= crit_val:
                critical_criteria.append(crit)

    blocking_issues = list(obs_rr.get("blocking_issues") or [])
    for g in gates:
        if g.get("severity") == "blocking_check":
            blocking_issues.append(g["message"])

    if not unknown_criteria:
        r_raw = sum(weights[c] * float(parsed_scores[c]["score"]) for c in weights) / w_sum
        return {
            "evaluated": True,
            "r_raw": round(r_raw, 4),
            "r_display": round(r_raw, 1),
            "r_min": round(r_raw, 1),
            "r_max": round(r_raw, 1),
            "provisional": False,
            "unknown_criteria": [],
            "critical_criteria": critical_criteria,
            "blocking_issues": blocking_issues,
            "gates": gates,
            "dashboard": dashboard_out,
            "body_map": body_map_out,
            "scores": parsed_scores,
        }

    r_min = sum(
        weights[c] * (0.0 if parsed_scores[c]["score"] == "unknown" else float(parsed_scores[c]["score"]))
        for c in weights
    ) / w_sum
    r_max = sum(
        weights[c] * (100.0 if parsed_scores[c]["score"] == "unknown" else float(parsed_scores[c]["score"]))
        for c in weights
    ) / w_sum

    return {
        "evaluated": len(unknown_criteria) < len(weights),
        "r_raw": None,
        "r_display": None,
        "r_min": round(r_min, 1),
        "r_max": round(r_max, 1),
        "provisional": True,
        "unknown_criteria": unknown_criteria,
        "critical_criteria": critical_criteria,
        "blocking_issues": blocking_issues,
        "gates": gates,
        "dashboard": dashboard_out,
        "body_map": body_map_out,
        "scores": parsed_scores,
    }


# ---------------------------------------------------------------------------
# 3. Value Assessment (V) — Georgia (Batumi / Poti)
# ---------------------------------------------------------------------------

def _lookup_tier(tiers: list[dict[str, Any]], bid: float) -> float:
    for t in tiers:
        if bid <= float(t["max_bid"]):
            return float(t["fee"])
    return float(tiers[-1]["fee"])


def compute_auction_fees(
    va_cfg: dict[str, Any],
    auction: str,
    bid_usd: float,
    is_clean_title: bool = False,
    broker_fee_usd: float | None = None,
    override_auction_fees_usd: float | None = None,
) -> dict[str, Any]:
    """Compute US auction fees (Copart/IAAI) + broker fee; honors bid.cars override when provided."""
    broker = float(va_cfg.get("default_broker_fee_usd", 350)) if broker_fee_usd is None else float(broker_fee_usd)
    au_norm = (auction or "Copart").strip().lower()
    if override_auction_fees_usd is not None:
        au_tot = float(override_auction_fees_usd)
        return {
            "source": "bidcars_override",
            "schedule": f"{au_norm}_override",
            "buyer_fee_usd": None,
            "virtual_bid_fee_usd": None,
            "fixed_yard_fees_usd": None,
            "auction_fees_usd": round(au_tot, 2),
            "broker_fee_usd": round(broker, 2),
            "total_fees_usd": round(au_tot + broker, 2),
        }

    fees_cfg = va_cfg.get("auction_fees") or {}
    if au_norm.startswith("iaa"):
        sched_name = "iaai_standard"
    else:
        sched_name = "copart_clean" if is_clean_title else "copart_salvage"
    sched = fees_cfg[sched_name]

    b = max(0.0, float(bid_usd))
    pct_from = float(sched.get("high_value_pct_from", 15000))
    if b >= pct_from:
        buyer_fee = b * float(sched["high_value_pct"])
    else:
        buyer_fee = _lookup_tier(sched["buyer_tiers"], b)
    virt_fee = _lookup_tier(sched["virtual_bid_tiers"], b)
    fixed_yard = (
        float(sched.get("gate_usd", 95))
        + float(sched.get("environmental_usd", 15))
        + float(sched.get("title_usd", 20))
    )
    au_tot = buyer_fee + virt_fee + fixed_yard
    return {
        "source": "reference_table",
        "schedule": sched_name,
        "buyer_fee_usd": round(buyer_fee, 2),
        "virtual_bid_fee_usd": round(virt_fee, 2),
        "fixed_yard_fees_usd": round(fixed_yard, 2),
        "auction_fees_usd": round(au_tot, 2),
        "broker_fee_usd": round(broker, 2),
        "total_fees_usd": round(au_tot + broker, 2),
    }


def extract_us_state(location: str | None) -> str | None:
    if not location:
        return None
    s = str(location).strip()
    if len(s) == 2 and s.isalpha():
        return s.upper()
    m = STATE_CODE_RE.search(s)
    if m:
        return m.group(1).upper()
    return None


def compute_logistics(
    va_cfg: dict[str, Any],
    location: str | None,
    override_inland_usd: float | None = None,
    override_ocean_usd: float | None = None,
    override_port_usd: float | None = None,
    include_insurance: bool | None = None,
    override_insurance_usd: float | None = None,
    vehicle_size: str = "suv",
) -> dict[str, Any]:
    """Compute US inland + ocean container (SUV or sedan/compact) + Batumi/Poti port unloading + optional insurance."""
    log_cfg = va_cfg.get("logistics_us_to_georgia") or {}
    state = extract_us_state(location)
    routing_map = log_cfg.get("state_routing") or {}
    route = routing_map.get(state) if state else None
    routing_source = f"state:{state}" if route else "default_fallback"
    if not route:
        route = log_cfg.get("default_routing") or {"port": "nj", "inland_usd": 550}

    port_key = str(route["port"])
    port_cfg = (log_cfg.get("export_ports") or {}).get(port_key) or {
        "label": port_key,
        "ocean_suv_usd": 1600,
        "ocean_sedan_usd": 1350,
        "transit_days": [30, 45],
    }

    vsize = str(vehicle_size or "suv").strip().lower()
    is_compact = vsize in ("compact", "sedan", "hatchback", "coupe")
    ocean_key = "ocean_sedan_usd" if (is_compact and "ocean_sedan_usd" in port_cfg) else "ocean_suv_usd"

    inland = float(route["inland_usd"]) if override_inland_usd is None else float(override_inland_usd)
    ocean = float(port_cfg.get(ocean_key, port_cfg.get("ocean_suv_usd", 1600))) if override_ocean_usd is None else float(override_ocean_usd)
    port_ge = float(log_cfg.get("port_unloading_georgia_usd", 250)) if override_port_usd is None else float(override_port_usd)

    use_ins = bool(va_cfg.get("default_include_insurance", True)) if include_insurance is None else bool(include_insurance)
    if override_insurance_usd is not None:
        insurance = float(override_insurance_usd)
    else:
        insurance = float(va_cfg.get("default_insurance_usd", 200)) if use_ins else 0.0

    total = inland + ocean + port_ge + insurance
    return {
        "us_state": state,
        "routing_source": routing_source,
        "export_port": port_key,
        "export_port_label": port_cfg.get("label", port_key),
        "transit_days": port_cfg.get("transit_days"),
        "vehicle_size": vsize,
        "inland_usd": round(inland, 2),
        "inland_source": "bidcars_override" if override_inland_usd is not None else "state_reference",
        "ocean_freight_usd": round(ocean, 2),
        "ocean_source": "override" if override_ocean_usd is not None else ocean_key,
        "ocean_suv_usd": round(ocean, 2),
        "port_unloading_georgia_usd": round(port_ge, 2),
        "insurance_usd": round(insurance, 2),
        "total_logistics_usd": round(total, 2),
    }


def compute_georgia_customs(
    va_cfg: dict[str, Any],
    engine_cc: int,
    manufacture_year: int,
    declaration_year: int | None = None,
    gel_per_usd: float | None = None,
    is_full_hybrid: bool = False,
) -> dict[str, Any]:
    """Compute Georgia private-import customs & registration under Law No. 1477 (Apr 2, 2026)."""
    cust_cfg = va_cfg.get("customs_georgia") or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027)) if declaration_year is None else int(declaration_year)
    rate = float(va_cfg.get("gel_per_usd", 2.59)) if gel_per_usd is None else float(gel_per_usd)
    cliff = int(cust_cfg.get("excise_age_cliff", 6))

    age = max(0, decl_yr - int(manufacture_year))
    if age <= cliff:
        excise_rate = float(cust_cfg.get("excise_rate_le_6_gel", 1.50))
        if is_full_hybrid:
            excise_rate *= float(cust_cfg.get("hybrid_discount_multiplier", 0.40))
    else:
        excise_rate = float(cust_cfg.get("excise_rate_gt_6_gel", 4.50))

    cc = int(engine_cc)
    excise_gel = cc * excise_rate
    duty_base = float(cust_cfg.get("import_duty_base_per_cc", 0.05))
    duty_age = float(cust_cfg.get("import_duty_age_per_cc", 0.0025))
    import_duty_gel = cc * (duty_base + duty_age * age)
    fixed_gel = float(cust_cfg.get("fixed_fees_gel", 480.0))
    total_gel = excise_gel + import_duty_gel + fixed_gel
    total_usd = total_gel / rate

    return {
        "engine_cc": cc,
        "manufacture_year": int(manufacture_year),
        "declaration_year": decl_yr,
        "age": age,
        "over_6y_cliff": age > cliff,
        "excise_rate_gel_per_cc": round(excise_rate, 3),
        "excise_gel": round(excise_gel, 2),
        "import_duty_gel": round(import_duty_gel, 2),
        "fixed_fees_gel": round(fixed_gel, 2),
        "total_gel": round(total_gel, 2),
        "gel_per_usd": rate,
        "total_usd": round(total_usd, 2),
    }


def solve_b_max(
    target_total_usd: float,
    va_cfg: dict[str, Any],
    auction: str,
    is_clean_title: bool,
    logistics_usd: float,
    registration_usd: float,
    repair_usd: float,
    buffer_usd: float,
    broker_fee_usd: float | None = None,
    override_auction_fees_usd: float | None = None,
    bid_step_usd: int | None = None,
) -> int | None:
    """Find max b >= 0 (multiple of bid_step_usd) with C(b) <= target_total_usd."""
    step = int(va_cfg.get("bid_step_usd", 50)) if bid_step_usd is None else int(bid_step_usd)
    step = max(1, step)
    non_bid_fixed = float(logistics_usd) + float(registration_usd) + float(repair_usd) + float(buffer_usd)

    def total_at(b_val: int) -> float:
        f = compute_auction_fees(
            va_cfg,
            auction,
            float(b_val),
            is_clean_title=is_clean_title,
            broker_fee_usd=broker_fee_usd,
            override_auction_fees_usd=override_auction_fees_usd,
        )
        return float(b_val) + float(f["total_fees_usd"]) + non_bid_fixed

    if total_at(0) > float(target_total_usd):
        return None

    # Upper bound search (monotone piecewise cost)
    hi = step
    while total_at(hi) <= float(target_total_usd) and hi < 200000:
        hi *= 2

    lo = 0
    while lo + step <= hi:
        mid = ((lo + hi) // (2 * step)) * step
        if mid == lo:
            mid = lo + step
        if total_at(mid) <= float(target_total_usd):
            lo = mid
        else:
            hi = mid - step
    return lo


def compute_value_assessment(
    va_cfg: dict[str, Any],
    profile: dict[str, Any],
    auction: str,
    location: str | None,
    model_year: int | None,
    is_clean_title: bool = False,
    history_prices: dict[str, Any] | None = None,
    value_inputs: dict[str, Any] | None = None,
    manufacture_year: int | None = None,
    declaration_year: int | None = None,
    gel_per_usd: float | None = None,
    eval_bid_usd: float | None = None,
) -> dict[str, Any]:
    """Full Georgia Value Assessment (V): fees, logistics, customs (incl. MY2021 cliff), equity & b_max."""
    vi = value_inputs or {}
    hp = history_prices or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027)) if declaration_year is None else int(declaration_year)
    rate = float(va_cfg.get("gel_per_usd", 2.59)) if gel_per_usd is None else float(gel_per_usd)
    engine_cc = int(profile.get("engine_cc", 1984))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))

    # Logistics
    logistics = compute_logistics(
        va_cfg,
        location=location,
        override_inland_usd=_parse_float_or_none(vi.get("bidcars_trucking_usd")),
        override_ocean_usd=_parse_float_or_none(vi.get("ocean_freight_usd")),
        override_port_usd=_parse_float_or_none(vi.get("port_unloading_usd")),
        override_insurance_usd=_parse_float_or_none(vi.get("insurance_usd")),
        vehicle_size=str(profile.get("vehicle_size") or "suv"),
    )

    # Customs (with dual MY2021 build-year sensitivity if manufacture_year not verified)
    eff_mfg_year = manufacture_year if manufacture_year is not None else (model_year or decl_yr - 3)
    customs_base = compute_georgia_customs(
        va_cfg,
        engine_cc=engine_cc,
        manufacture_year=eff_mfg_year,
        declaration_year=decl_yr,
        gel_per_usd=rate,
        is_full_hybrid=False,
    )
    customs_prev_year_risk: dict[str, Any] | None = None
    if manufacture_year is None and model_year is not None and (decl_yr - model_year) >= cliff:
        customs_prev_year_risk = compute_georgia_customs(
            va_cfg,
            engine_cc=engine_cc,
            manufacture_year=model_year - 1,
            declaration_year=decl_yr,
            gel_per_usd=rate,
            is_full_hybrid=False,
        )

    broker_override = _parse_float_or_none(vi.get("broker_fee_usd"))
    fees_override = _parse_float_or_none(vi.get("bidcars_auction_fees_usd"))

    # Live auction price signals from history (or snapshot)
    cur_bid = _parse_float_or_none(hp.get("current_bid_usd"))
    reserve = _parse_float_or_none(hp.get("seller_reserve_usd"))
    buy_now = _parse_float_or_none(hp.get("buy_now_usd"))

    # Reference bid for landed cost preview: explicit eval_bid > seller_reserve > buy_now > current_bid (if >0)
    ref_bid: float | None = None
    ref_bid_label = "none"
    if eval_bid_usd is not None:
        ref_bid = float(eval_bid_usd)
        ref_bid_label = "explicit_bid"
    elif reserve is not None and reserve > 0:
        ref_bid = reserve
        ref_bid_label = "seller_reserve"
    elif buy_now is not None and buy_now > 0:
        ref_bid = buy_now
        ref_bid_label = "buy_now"
    elif cur_bid is not None and cur_bid > 0:
        ref_bid = cur_bid
        ref_bid_label = "current_bid"

    ref_fees = (
        compute_auction_fees(
            va_cfg, auction, ref_bid, is_clean_title=is_clean_title,
            broker_fee_usd=broker_override, override_auction_fees_usd=fees_override,
        )
        if ref_bid is not None
        else None
    )
    landed_before_repair_usd = (
        round(ref_bid + ref_fees["total_fees_usd"] + logistics["total_logistics_usd"] + customs_base["total_usd"], 2)
        if (ref_bid is not None and ref_fees is not None)
        else None
    )

    # Effective market value in Georgia (myauto.ge + VIN-history factor)
    eff_mv = _parse_float_or_none(vi.get("effective_market_value_usd"))
    asking_med = _parse_float_or_none(vi.get("market_asking_median_usd"))
    vin_tier = str(vi.get("market_vin_tier") or "").strip().lower() or None
    vin_adj_map = va_cfg.get("market_vin_adjustments") or {"light": 0.94, "medium": 0.88, "heavy": 0.80}
    if eff_mv is None and asking_med is not None:
        mult = float(vin_adj_map.get(vin_tier or "medium", 0.88))
        eff_mv = round(asking_med * mult, 2)

    rep_exp = _parse_float_or_none(vi.get("repair_expected_usd"))
    rep_high = _parse_float_or_none(vi.get("repair_high_usd"))
    buf = _parse_float_or_none(vi.get("buffer_usd"))
    if buf is None:
        buf = float(va_cfg.get("default_buffer_usd", 800))
    # Local all-in cost target T inside lot.value (decoupled from owner's bid limit `lot.v_limit_usd`)
    target_all_in = _parse_float_or_none(
        vi.get("target_all_in_usd") if vi.get("target_all_in_usd") is not None else vi.get("v_limit_usd")
    )

    # Scenarios & b_max when repair + market (or target_all_in) are known
    scenarios: dict[str, Any] = {}
    b_max_targets: dict[str, Any] = {}

    for sc_name, rep_val in (("expected", rep_exp), ("high", rep_high)):
        if rep_val is None:
            continue
        sc_info: dict[str, Any] = {"repair_usd": round(rep_val, 2), "buffer_usd": round(buf, 2)}
        if landed_before_repair_usd is not None:
            c_tot = round(landed_before_repair_usd + rep_val + buf, 2)
            sc_info["total_cost_at_ref_bid_usd"] = c_tot
            if eff_mv is not None and eff_mv > 0:
                eq = round(eff_mv - c_tot, 2)
                sc_info["equity_usd"] = eq
                sc_info["discount_pct"] = round(100.0 * eq / eff_mv, 1)
            if customs_prev_year_risk is not None:
                pen = customs_prev_year_risk["total_usd"] - customs_base["total_usd"]
                c_tot_2020 = round(c_tot + pen, 2)
                sc_info["total_cost_if_2020_build_usd"] = c_tot_2020
                if eff_mv is not None and eff_mv > 0:
                    eq20 = round(eff_mv - c_tot_2020, 2)
                    sc_info["equity_if_2020_build_usd"] = eq20
                    sc_info["discount_if_2020_build_pct"] = round(100.0 * eq20 / eff_mv, 1)
        scenarios[sc_name] = sc_info

        # Solve b_max for target discounts and optional target_all_in_usd
        targets_map: dict[str, int | None] = {}
        if eff_mv is not None and eff_mv > 0:
            for disc in (va_cfg.get("target_discounts_pct") or [0, 15, 20]):
                t_val = eff_mv * (1.0 - float(disc) / 100.0)
                key = "parity_0pct" if int(disc) == 0 else f"discount_{int(disc)}pct"
                targets_map[key] = solve_b_max(
                    target_total_usd=t_val,
                    va_cfg=va_cfg,
                    auction=auction,
                    is_clean_title=is_clean_title,
                    logistics_usd=logistics["total_logistics_usd"],
                    registration_usd=customs_base["total_usd"],
                    repair_usd=rep_val,
                    buffer_usd=buf,
                    broker_fee_usd=broker_override,
                    override_auction_fees_usd=fees_override,
                )
        if target_all_in is not None and target_all_in > 0:
            targets_map["target_all_in"] = solve_b_max(
                target_total_usd=target_all_in,
                va_cfg=va_cfg,
                auction=auction,
                is_clean_title=is_clean_title,
                logistics_usd=logistics["total_logistics_usd"],
                registration_usd=customs_base["total_usd"],
                repair_usd=rep_val,
                buffer_usd=buf,
                broker_fee_usd=broker_override,
                override_auction_fees_usd=fees_override,
            )
        if targets_map:
            b_max_targets[sc_name] = targets_map

    my_ref_corridor = (profile.get("myauto_reference_usd") or {}).get(str(model_year)) if model_year else None
    has_full_v = bool(scenarios and eff_mv is not None)

    return {
        "status": "full" if has_full_v else "landed_only",
        "budget_compass_usd": int(va_cfg.get("budget_compass_usd", 15000)),
        "gel_per_usd": rate,
        "live_prices": {
            "current_bid_usd": cur_bid,
            "seller_reserve_usd": reserve,
            "buy_now_usd": buy_now,
            "sale_type": hp.get("sale_type"),
            "rounds_count": hp.get("rounds_count"),
        },
        "reference_bid_usd": ref_bid,
        "reference_bid_label": ref_bid_label,
        "fees_at_ref_bid": ref_fees,
        "logistics": logistics,
        "customs": customs_base,
        "customs_2020_build_risk": customs_prev_year_risk,
        "customs_2020_penalty_usd": (
            round(customs_prev_year_risk["total_usd"] - customs_base["total_usd"], 2)
            if customs_prev_year_risk is not None
            else None
        ),
        "landed_before_repair_usd": landed_before_repair_usd,
        "myauto_reference_corridor_usd": my_ref_corridor,
        "market_asking_median_usd": asking_med,
        "market_vin_tier": vin_tier,
        "effective_market_value_usd": eff_mv,
        "market_source": vi.get("market_source"),
        "target_all_in_usd": target_all_in,
        "scenarios": scenarios,
        "b_max": b_max_targets,
    }


# ---------------------------------------------------------------------------
# Lot Discovery & Enrichment (SSOT: registry/vehicles/ + registry/lots/)
# ---------------------------------------------------------------------------

def _enrich_discovered_lots(
    repo_root: Path,
    scoring_cfg: dict[str, Any],
    *,
    include_final: bool = False,
    include_rejected: bool = False,
    search_filter: str | None = None,
    lots_filter: set[str] | None = None,
    decision_filter: set[str] | None = None,
) -> list[dict[str, Any]]:
    searches = reg.load_searches(repo_root)
    s_by_line = reg.searches_by_line(searches)
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml") if (repo_root / "rules" / "common.yaml").exists() else {}
    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)
    model_rules_cache = _load_model_rules_cache(repo_root, scoring_cfg)
    profiles = scoring_cfg.get("profiles") or {}

    enriched: list[dict[str, Any]] = []
    for lid, lot in sorted(lots.items()):
        vin = str(lot["vin"]).upper()
        line = str(lot.get("line") or "")
        veh_obj = vehicles.get(vin)
        veh = (veh_obj or {}).get("vehicle") or {}
        lst = lot.get("listing") or {}
        hist_blk = lot.get("history") or {}

        is_explicit = bool(lots_filter and (lid in lots_filter or vin in lots_filter))
        if lots_filter and not is_explicit:
            continue

        astate = str(lot.get("auction_state") or "upcoming")
        dec = str(lot.get("decision") or "new")
        if not is_explicit:
            if astate in reg.FINAL_AUCTION_STATES and not include_final:
                continue
            if dec == "rejected" and not include_rejected:
                continue
            if decision_filter and dec not in decision_filter:
                continue
            if search_filter and line != search_filter:
                continue
            if dec == "new":
                line_searches = s_by_line.get(line) or []
                active_s = [s for s in line_searches if s.get("status") == "active"]
                if not active_s:
                    continue
                if veh_obj is not None and not any(reg.evaluate_lot_against_search(veh_obj, lot, s, common_rules)[0] for s in active_s):
                    continue

        profile = profiles.get(line)
        model_rules = model_rules_cache.get(line)
        te = (
            extract_trim_and_engine(vin, veh.get("trim"), model_rules, profile)
            if profile
            else {"trim": None, "engine": None, "source": "no_profile", "notes": []}
        )
        # Prefer SSOT vehicle passport trim/engine over local VIN re-decode (never downgrade triage/window_sticker!)
        passport_trim = str(veh.get("trim") or "").strip()
        passport_trim_known = passport_trim if (passport_trim and passport_trim.lower() != "unknown") else None
        passport_engine = str(veh.get("engine") or "").strip() or None
        canon_trim = passport_trim_known or te["trim"]
        canon_engine = passport_engine or te["engine"]

        h_cur = hist_blk.get("current_resolved") or {}
        eff_prices = reg.lot_effective_prices(lot)
        live_prices = {
            "current_bid_usd": _parse_float_or_none(eff_prices.get("current_bid_usd")),
            "seller_reserve_usd": _parse_float_or_none(eff_prices.get("seller_reserve_usd")),
            "buy_now_usd": _parse_float_or_none(eff_prices.get("buy_now_usd")),
            "sale_type": eff_prices.get("sale_type"),
            "rounds_count": h_cur.get("rounds_count") if h_cur.get("rounds_count") is not None else len(hist_blk.get("rounds") or []),
            "history_checked_at": hist_blk.get("last_checked_at"),
        }

        fact = {
            "export_ok": lst.get("export_ok"),
            "sale_doc": lst.get("sale_doc"),
            "seller_status": lst.get("seller_status"),
            "odometer_status": lst.get("odometer_status"),
            "keys": lst.get("keys"),
            "airbags": lst.get("airbags"),
            "secondary_damage": lst.get("secondary_damage"),
        }

        enriched.append({
            "lot_id": lid,
            "vin": vin,
            "line": line,
            "search": line,
            "auction": lot.get("platform") or ("IAAI" if lid.startswith("0-") else "Copart"),
            "auction_state": astate,
            "decision": dec,
            "v_limit_usd": lot.get("v_limit_usd"),
            "url": lot.get("url"),
            "year": _parse_int_or_none(veh.get("year")),
            "manufacture_year": _parse_int_or_none(veh.get("manufacture_year")),
            "manufacture_date_raw": veh.get("manufacture_date_raw"),
            "confirmed_packages": list(veh.get("confirmed_packages") or []),
            "window_sticker_source": veh.get("window_sticker_source"),
            "mileage_k": _parse_float_or_none(lst.get("mileage_k")),
            "canonical_trim": canon_trim,
            "canonical_engine": canon_engine,
            "trim_engine_source": te["source"],
            "trim_engine_notes": te["notes"],
            "location": lst.get("location"),
            "damage": lst.get("damage"),
            "vehicle_status": lst.get("vehicle_status"),
            "sale_doc": lst.get("sale_doc"),
            "export_ok": lst.get("export_ok"),
            "seller_status": lst.get("seller_status"),
            "fact": fact,
            "live_prices": live_prices,
            "existing_desire": reg.compute_lot_desire(veh_obj, lot, scoring_cfg),
            "existing_repair": lot.get("repair"),
            "existing_value": lot.get("value"),
        })

    return enriched


def render_chat_summary(items: list[dict[str, Any]], scored_at: str, axes: list[str]) -> str:
    by_line: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for it in items:
        by_line[it["line"]].append(it)

    lines = [
        f"### Сводка оценки ({', '.join(a.upper() for a in axes)} — `{scored_at}`)",
        "",
        f"Обработано лотов: **{len(items)}**.",
    ]

    for line_id in sorted(by_line.keys()):
        group = by_line[line_id]
        group.sort(
            key=lambda x: (
                0 if x.get("desire") and not x["desire"].get("provisional") else 1,
                -(
                    (x.get("desire") or {}).get("d_raw")
                    if (x.get("desire") or {}).get("d_raw") is not None
                    else ((x.get("desire") or {}).get("d_max") or 0.0)
                ),
                x["lot_id"],
            )
        )
        lines.extend([
            "",
            f"#### `{line_id}` ({len(group)} лотов)",
            "",
            "| Лот | Статус / решение | Авто | `mi` | `D` | `R` | `V` (Грузия) |",
            "|---|---|---|---:|---:|---|---|",
        ])
        for x in group:
            d = x.get("desire")
            r = x.get("repair")
            v = x.get("value")
            car_s = f"{x.get('year') or '?'} {x.get('canonical_trim') or 'unknown'}"
            if x.get("canonical_engine"):
                car_s += f" {x['canonical_engine']}"
            mk_s = f"`{int(round(x['mileage_k']))}k`" if x.get("mileage_k") is not None else "—"
            lines.append(
                f"| `{x['lot_id']}` | `{x['auction_state']}` / `{x['decision']}` | {car_s} | {mk_s} | "
                f"{reg._fmt_d_cell(d)} | {reg._fmt_r_cell(r)} | {reg._fmt_v_cell(v)} |"
            )

    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Subcommands: plan, desire, repair, value, build, calc-v, publish, audit
# ---------------------------------------------------------------------------

def _parse_lots_arg(raw: str | None) -> set[str] | None:
    if not raw:
        return None
    out: set[str] = set()
    for t in re.split(r"[,\s]+", raw.strip()):
        if t.strip():
            out.add(t.strip())
            out.add(t.strip().upper())
    return out or None


def _parse_axes(axis_arg: str | None) -> list[str]:
    a = (axis_arg or "all").strip().lower()
    if a == "all":
        return ["desire", "repair", "value"]
    if a in ("desire", "repair", "value"):
        return [a]
    raise ValueError(f"Unknown axis: {axis_arg!r}")


def cmd_plan(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    scoring_cfg = load_scoring_config(repo_root)
    va_cfg = scoring_cfg.get("value_assessment") or {}
    decl_yr = int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))
    axes = _parse_axes(args.axis)

    decision_filter = (
        {t.strip().lower() for t in re.split(r"[,\s]+", args.decision.strip()) if t.strip()}
        if args.decision
        else None
    )
    lots = _enrich_discovered_lots(
        repo_root,
        scoring_cfg,
        include_final=args.include_sold,
        search_filter=args.search,
        lots_filter=_parse_lots_arg(args.lots),
        decision_filter=decision_filter,
    )

    plan_items: list[dict[str, Any]] = []
    for lot in lots:
        missing: list[str] = []
        if "desire" in axes:
            if not lot.get("canonical_trim"):
                missing.append("desire:confirm_trim_from_vin_or_sticker")
        if "repair" in axes:
            rep = lot.get("existing_repair") or {}
            if not (rep.get("dashboard") or {}).get("evaluated"):
                missing.append("repair:dashboard_photo_warnings")
            if not (rep.get("body_map") or {}).get("evaluated"):
                missing.append("repair:body_damage_map")
            if lot.get("year") and (decl_yr - int(lot["year"])) >= cliff and not lot.get("manufacture_year"):
                missing.append("repair:my2021_door_jamb_manufacture_year")
            if lot.get("manufacture_year") is not None and any(
                isinstance(g, dict) and g.get("code") == "my2021_manufacture_year_unverified"
                for g in (rep.get("gates") or [])
            ):
                missing.append("repair:stale_my2021_gate_resolved")
        if "value" in axes:
            val = lot.get("existing_value") or {}
            if not (val.get("scenarios") or {}).get("expected"):
                missing.append("value:repair_estimate")
            if val.get("effective_market_value_usd") is None:
                missing.append("value:myauto_ge_comparables")
            if lot.get("year") and (decl_yr - int(lot["year"])) >= cliff and not lot.get("manufacture_year"):
                missing.append("value:my2021_door_jamb_manufacture_year")
            v_mfg = (val.get("customs") or {}).get("manufacture_year")
            if lot.get("manufacture_year") is not None and v_mfg is not None and int(v_mfg) != int(lot["manufacture_year"]):
                missing.append("value:stale_manufacture_year_changed")

        plan_items.append({
            "lot_id": lot["lot_id"],
            "vin": lot["vin"],
            "line": lot["line"],
            "auction_state": lot["auction_state"],
            "decision": lot["decision"],
            "year": lot.get("year"),
            "trim": lot.get("canonical_trim"),
            "engine": lot.get("canonical_engine"),
            "mileage_k": lot.get("mileage_k"),
            "url": lot.get("url"),
            "has_desire": bool(lot.get("existing_desire")),
            "has_repair": bool((lot.get("existing_repair") or {}).get("evaluated")),
            "has_value": bool((lot.get("existing_value") or {}).get("status") == "full"),
            "missing_inputs": missing,
        })

    out = {
        "schema_version": 2,
        "generated_at": utc_now_iso(),
        "axes": axes,
        "selected_count": len(plan_items),
        "lots": plan_items,
    }
    text = json.dumps(out, ensure_ascii=False, indent=2) + "\n"
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    else:
        print(text, end="")
    return EXIT_OK


def _deep_merge_obs(base: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    out = json.loads(json.dumps(base))
    for k, v in incoming.items():
        if v is None:
            continue
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge_obs(out[k], v)
        else:
            out[k] = v
    return out


def _apply_report_to_registry(repo_root: Path, report: dict[str, Any]) -> dict[str, Any]:
    """Write ONLY `repair` / `value` axis blocks into registry/lots/ and passport facts via `reg.apply_vehicle_facts()`.

    Never modifies owner fields (`decision`, `v_limit_usd`, `counteroffer_usd`) and never writes derived `desire` into YAML.
    """
    axes = list(report.get("axes") or ["desire", "repair", "value"])
    scored_at = str(report.get("scored_at") or utc_now_iso())
    scoring_cfg = load_scoring_config(repo_root)
    searches = reg.load_searches(repo_root)
    search_by_line = {str(s.get("line") or sid): s for sid, s in searches.items()}
    model_rules_cache = _load_model_rules_cache(repo_root, scoring_cfg)

    vehicles = reg.load_all_vehicles(repo_root)
    lots = reg.load_all_lots(repo_root)

    # Phase 1: Atomically validate and apply ALL mutations onto deep working copies in memory (ZERO disk writes!)
    working_vehicles: dict[str, dict[str, Any]] = {}
    working_lots: dict[str, dict[str, Any]] = {}
    mutated_lids: set[str] = set()
    updated_vehicles_set: set[str] = set()
    report_lids_present: list[str] = []
    skipped: list[dict[str, Any]] = []

    for item in (report.get("lots") or []):
        lid = item.get("lot_id")
        if lid not in lots:
            skipped.append({"lot_id": lid, "reason": "lot_not_in_registry"})
            continue
        report_lids_present.append(str(lid))
        w_lot = working_lots.setdefault(lid, copy.deepcopy(lots[lid]))
        vin = str(w_lot["vin"]).upper()
        line = str(w_lot.get("line") or "")
        w_veh = working_vehicles.setdefault(vin, copy.deepcopy(vehicles[vin])) if vin in vehicles else None

        # Permanent vehicle passport updates via single core gatekeeper (validated + provenance tracked!)
        p_upd = item.get("vehicle_passport_updates") or {}
        if w_veh is not None and p_upd:
            v_facts: dict[str, Any] = {}
            for pk in ("trim", "manufacture_year", "manufacture_date_raw", "confirmed_packages", "window_sticker_source"):
                if p_upd.get(pk) is not None:
                    v_facts[pk] = p_upd[pk]
            if v_facts:
                ev_str = (
                    p_upd.get("evidence")
                    or v_facts.get("window_sticker_source")
                    or (f"B-pillar certification label {v_facts['manufacture_date_raw']}" if v_facts.get("manufacture_date_raw") else None)
                )
                has_ws = bool(v_facts.get("confirmed_packages") or v_facts.get("window_sticker_source"))
                has_mfg = bool(v_facts.get("manufacture_year") is not None or v_facts.get("manufacture_date_raw"))
                ev_low = str(ev_str or "").lower()
                sticker_hint = any(k in ev_low for k in ("шильдик", "табличк", "sticker", "b-pillar", "tire", "255/40", "215/65", "235/50"))
                base_src = "window_sticker" if has_ws else ("door_sticker" if (has_mfg or sticker_hint) else "triage_visual")
                field_sources: dict[str, str] = {}
                if "confirmed_packages" in v_facts or "window_sticker_source" in v_facts:
                    field_sources["confirmed_packages"] = "window_sticker"
                    field_sources["window_sticker_source"] = "window_sticker"
                if "manufacture_year" in v_facts or "manufacture_date_raw" in v_facts:
                    mfg_src = "window_sticker" if has_ws else "door_sticker"
                    field_sources["manufacture_year"] = mfg_src
                    field_sources["manufacture_date_raw"] = mfg_src
                vres = reg.apply_vehicle_facts(
                    w_veh,
                    facts=v_facts,
                    source=base_src,
                    actor="scoring",
                    observed_at=scored_at,
                    model_rules=model_rules_cache.get(line),
                    search_cfg=search_by_line.get(line),
                    scoring_cfg=scoring_cfg,
                    lot_id=lid,
                    evidence=ev_str,
                    field_sources=field_sources,
                )
                if vres["changed"]:
                    updated_vehicles_set.add(vin)

        # Granularly update ONLY stored axis blocks (`repair` / `value`); `desire` is a pure derived projection
        lot_mutated = False
        if "repair" in axes and item.get("repair") is not None:
            r_blk = dict(item["repair"])
            r_blk["evaluated_at"] = scored_at
            w_lot["repair"] = r_blk
            lot_mutated = True
        if "value" in axes and item.get("value") is not None:
            v_blk = dict(item["value"])
            v_blk["evaluated_at"] = scored_at
            w_lot["value"] = v_blk
            lot_mutated = True

        if lot_mutated:
            mutated_lids.add(str(lid))

    # Phase 2: All items passed validation — commit working copies (preserving `_notes`) to disk
    for vin, v_copy in working_vehicles.items():
        v_copy["_notes"] = vehicles[vin].get("_notes")
        vehicles[vin] = v_copy
    for lid, l_copy in working_lots.items():
        l_copy["_notes"] = lots[lid].get("_notes")
        lots[lid] = l_copy

    lots_by_vin: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for lobj in lots.values():
        lots_by_vin[str(lobj["vin"]).upper()].append(lobj)

    updated_lots_set = set(mutated_lids) | {
        lid for lid in report_lids_present if str(lots[lid]["vin"]).upper() in updated_vehicles_set
    }

    modified_files: set[str] = set()
    for lid in sorted(mutated_lids):
        lot = lots[lid]
        vin = str(lot["vin"]).upper()
        if vin in updated_vehicles_set:
            continue
        lpath = reg.lot_card_path(repo_root, str(lot["line"]), lid)
        old_l = lpath.read_text(encoding="utf-8") if lpath.exists() else None
        reg.save_lot_card(repo_root, lot, vehicles.get(vin), sibling_lots=lots_by_vin.get(vin, []), scoring_cfg=scoring_cfg)
        if lpath.exists() and lpath.read_text(encoding="utf-8") != old_l:
            modified_files.add(lpath.relative_to(repo_root).as_posix())

    # Sync vehicle backlinks & re-render all lots (mutated + sibling) for updated vehicles
    affected_vins = {str(lots[lid]["vin"]).upper() for lid in updated_lots_set} | updated_vehicles_set
    for vin in sorted(affected_vins):
        if vin in vehicles:
            vobj = vehicles[vin]
            vpath = reg.vehicle_card_path(repo_root, str(vobj["line"]), vin)
            old_v = vpath.read_text(encoding="utf-8") if vpath.exists() else None
            reg.save_vehicle_card(repo_root, vobj, lots_by_vin.get(vin, []), scoring_cfg=scoring_cfg)
            if vpath.exists() and vpath.read_text(encoding="utf-8") != old_v:
                modified_files.add(vpath.relative_to(repo_root).as_posix())
            if vin in updated_vehicles_set:
                changed_lids = reg.rerender_lots_for_vin(
                    repo_root, vin, vehicles=vehicles, lots_by_vin=lots_by_vin, scoring_cfg=scoring_cfg
                )
                for rlid in changed_lids:
                    rlot = lots.get(rlid)
                    if rlot is not None:
                        rpath = reg.lot_card_path(repo_root, str(rlot["line"]), rlid)
                        modified_files.add(rpath.relative_to(repo_root).as_posix())

    return {
        "updated_lots": sorted(updated_lots_set),
        "updated_vehicles": sorted(updated_vehicles_set),
        "skipped": skipped,
        "modified_files": sorted(modified_files),
    }


def _run_axis_build(args: argparse.Namespace, axes: list[str]) -> int:
    repo_root = Path(args.repo_root).resolve()
    scoring_cfg = load_scoring_config(repo_root)
    common_rules = load_yaml_file(repo_root / "rules" / "common.yaml")
    profiles = scoring_cfg.get("profiles") or {}
    va_cfg = scoring_cfg.get("value_assessment") or {}

    obs_by_lot: dict[str, dict[str, Any]] = {}
    gel_override = _parse_float_or_none(getattr(args, "gel_rate", None))
    for obs_path in (getattr(args, "obs", None) or []):
        payload = json.loads(Path(obs_path).read_text(encoding="utf-8"))
        if gel_override is None and payload.get("gel_per_usd") is not None:
            gel_override = float(payload["gel_per_usd"])
        for entry in (payload.get("lots") or []):
            lid = str(entry.get("lot_id") or "").strip()
            if LOT_ID_RE.match(lid):
                obs_by_lot[lid] = _deep_merge_obs(obs_by_lot.get(lid, {}), entry)

    decision_filter = (
        {t.strip().lower() for t in re.split(r"[,\s]+", args.decision.strip()) if t.strip()}
        if getattr(args, "decision", None)
        else None
    )
    lots = _enrich_discovered_lots(
        repo_root,
        scoring_cfg,
        include_final=bool(getattr(args, "include_sold", False)),
        search_filter=getattr(args, "search", None),
        lots_filter=_parse_lots_arg(getattr(args, "lots", None)),
        decision_filter=decision_filter,
    )

    scored_at = utc_now_iso()
    decl_yr_arg = getattr(args, "declaration_year", None)
    decl_yr = int(decl_yr_arg) if decl_yr_arg else int(va_cfg.get("default_declaration_year", 2027))
    cliff = int((va_cfg.get("customs_georgia") or {}).get("excise_age_cliff", 6))

    results: list[dict[str, Any]] = []
    skipped_no_profile: list[str] = []

    for lot in lots:
        lid = lot["lot_id"]
        line = lot["line"]
        profile = profiles.get(line)
        if not profile:
            skipped_no_profile.append(lid)
            continue

        obs = obs_by_lot.get(lid, {})
        eff_trim = str(obs.get("confirmed_trim") or "").strip() or lot.get("canonical_trim")
        eff_mfg_year = _parse_int_or_none(obs.get("manufacture_year")) or lot.get("manufacture_year")
        eff_pkgs = sorted(set(lot.get("confirmed_packages") or []) | set(obs.get("confirmed_packages") or []))
        passport_updates: dict[str, Any] = {}
        if obs.get("confirmed_trim"):
            passport_updates["trim"] = str(obs["confirmed_trim"]).strip()
        if obs.get("manufacture_year") is not None:
            passport_updates["manufacture_year"] = int(obs["manufacture_year"])
        if obs.get("manufacture_date_raw"):
            passport_updates["manufacture_date_raw"] = str(obs["manufacture_date_raw"])
        if obs.get("confirmed_packages"):
            passport_updates["confirmed_packages"] = list(obs["confirmed_packages"])
        if obs.get("window_sticker_source"):
            passport_updates["window_sticker_source"] = str(obs["window_sticker_source"])
        if obs.get("evidence"):
            passport_updates["evidence"] = str(obs["evidence"]).strip()

        d_res = None
        if "desire" in axes:
            scored_trims = profile.get("trim_by_year") or {}
            if eff_trim and str(eff_trim).strip().lower() != "unknown" and eff_trim not in scored_trims:
                d_res = None
            else:
                d_res = compute_desirability(
                    profile=profile,
                    year=lot.get("year"),
                    trim=None if (eff_trim and str(eff_trim).strip().lower() == "unknown") else eff_trim,
                    engine=lot.get("canonical_engine"),
                    mileage_k=lot.get("mileage_k"),
                    confirmed_packages=eff_pkgs,
                )

        r_res = None
        if "repair" in axes:
            prev_rr = lot.get("existing_repair") or {}
            prev_rr_inputs: dict[str, Any] = {}
            if (prev_rr.get("dashboard") or {}).get("evaluated"):
                prev_rr_inputs["dashboard"] = {
                    k: prev_rr["dashboard"].get(k)
                    for k in ("ignition_state", "warnings", "odometer_photo_mi", "notes")
                    if prev_rr["dashboard"].get(k) is not None
                }
            if (prev_rr.get("body_map") or {}).get("elements"):
                prev_rr_inputs["body_map"] = dict(prev_rr["body_map"]["elements"])
            if prev_rr.get("scores"):
                prev_rr_inputs["scores"] = prev_rr["scores"]
            merged_rr = _deep_merge_obs(prev_rr_inputs, obs.get("restoration_risk") or {})
            gates = extract_non_tech_gates(
                lot_meta=lot,
                fact=lot.get("fact") or {},
                common_rules=common_rules,
                profile=profile,
                obs={"manufacture_year": eff_mfg_year},
                declaration_year=decl_yr,
                excise_age_cliff=cliff,
            )
            r_res = compute_restoration_risk(scoring_cfg=scoring_cfg, obs_rr=merged_rr, gates=gates)

        v_res = None
        if "value" in axes:
            prev_v = lot.get("existing_value") or {}
            prev_vi: dict[str, Any] = {}
            if prev_v.get("market_asking_median_usd") is not None:
                prev_vi["market_asking_median_usd"] = prev_v["market_asking_median_usd"]
            if prev_v.get("market_vin_tier"):
                prev_vi["market_vin_tier"] = prev_v["market_vin_tier"]
            if prev_v.get("effective_market_value_usd") is not None and prev_v.get("market_asking_median_usd") is None:
                prev_vi["effective_market_value_usd"] = prev_v["effective_market_value_usd"]
            if prev_v.get("market_source"):
                prev_vi["market_source"] = prev_v["market_source"]
            if (prev_v.get("scenarios") or {}).get("expected"):
                prev_vi["repair_expected_usd"] = prev_v["scenarios"]["expected"].get("repair_usd")
                prev_vi["buffer_usd"] = prev_v["scenarios"]["expected"].get("buffer_usd")
            if (prev_v.get("scenarios") or {}).get("high"):
                prev_vi["repair_high_usd"] = prev_v["scenarios"]["high"].get("repair_usd")
            prev_t_cap = prev_v.get("target_all_in_usd") if prev_v.get("target_all_in_usd") is not None else prev_v.get("v_limit_usd")
            if prev_t_cap is not None:
                prev_vi["target_all_in_usd"] = prev_t_cap
            merged_vi = _deep_merge_obs(prev_vi, obs.get("value_inputs") or {})

            raw_sd = str(lot.get("sale_doc") or "")
            doc_cls = domain_rules.classify_sale_doc(raw_sd, common_rules) if raw_sd else "salvage"
            v_res = compute_value_assessment(
                va_cfg=va_cfg,
                profile=profile,
                auction=str(lot.get("auction") or "Copart"),
                location=lot.get("location"),
                model_year=lot.get("year"),
                is_clean_title=(doc_cls == "clean"),
                history_prices=lot.get("live_prices"),
                value_inputs=merged_vi,
                manufacture_year=eff_mfg_year,
                declaration_year=decl_yr,
                gel_per_usd=gel_override,
            )

        results.append({
            "lot_id": lid,
            "vin": lot["vin"],
            "line": line,
            "auction": lot["auction"],
            "auction_state": lot["auction_state"],
            "decision": lot["decision"],
            "year": lot.get("year"),
            "canonical_trim": eff_trim,
            "canonical_engine": lot.get("canonical_engine"),
            "mileage_k": lot.get("mileage_k"),
            "desire": d_res if "desire" in axes else lot.get("existing_desire"),
            "repair": r_res if r_res is not None else lot.get("existing_repair"),
            "value": v_res if v_res is not None else lot.get("existing_value"),
            "vehicle_passport_updates": passport_updates,
        })

    chat_md = render_chat_summary(results, scored_at, axes)
    report: dict[str, Any] = {
        "schema_version": 2,
        "axes": axes,
        "scored_at": scored_at,
        "lots_count": len(results),
        "skipped_no_profile": skipped_no_profile,
        "lots": results,
        "chat_summary_md": chat_md,
    }

    if getattr(args, "write", False):
        wr = _apply_report_to_registry(repo_root, report)
        axis_label = "/".join(a.upper() for a in axes)
        report["registry_write"] = wr
        report["modified_files"] = wr["modified_files"]
        report["commit_subject"] = f"Scoring ({axis_label}) {scored_at}: {len(wr['updated_lots'])} lots"
        report["commit_body"] = ""

    text = json.dumps(report, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    if getattr(args, "summary_only", False):
        print(chat_md, end="")
    elif not getattr(args, "out", None):
        print(text, end="")
    return EXIT_OK


def cmd_desire(args: argparse.Namespace) -> int:
    return _run_axis_build(args, ["desire"])


def cmd_repair(args: argparse.Namespace) -> int:
    return _run_axis_build(args, ["repair"])


def cmd_value(args: argparse.Namespace) -> int:
    return _run_axis_build(args, ["value"])


def cmd_build(args: argparse.Namespace) -> int:
    return _run_axis_build(args, _parse_axes(args.axis))


def cmd_calc_v(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    scoring_cfg = load_scoring_config(repo_root)
    va_cfg = scoring_cfg.get("value_assessment") or {}
    profile = (scoring_cfg.get("profiles") or {}).get(args.profile)
    if not profile:
        print(f"Unknown profile: {args.profile}", file=sys.stderr)
        return EXIT_ERROR

    vi: dict[str, Any] = {
        "bidcars_auction_fees_usd": args.auction_fees,
        "bidcars_trucking_usd": args.inland,
        "ocean_freight_usd": args.ocean,
        "port_unloading_usd": args.port_unloading,
        "broker_fee_usd": args.broker_fee,
        "insurance_usd": args.insurance,
        "repair_expected_usd": args.repair_expected,
        "repair_high_usd": args.repair_high,
        "buffer_usd": args.buffer,
        "market_asking_median_usd": args.market_asking,
        "market_vin_tier": args.vin_tier,
        "effective_market_value_usd": args.market,
        "target_all_in_usd": args.target_all_in if args.target_all_in is not None else args.v_limit,
    }
    res = compute_value_assessment(
        va_cfg=va_cfg,
        profile=profile,
        auction=args.auction,
        location=args.state,
        model_year=args.year,
        is_clean_title=bool(args.clean_title),
        value_inputs=vi,
        manufacture_year=args.mfg_year,
        declaration_year=args.declaration_year,
        gel_per_usd=args.gel_rate,
        eval_bid_usd=args.bid,
    )
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return EXIT_OK


def cmd_publish(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    report = json.loads(Path(args.report).read_text(encoding="utf-8"))
    axes = list(report.get("axes") or ["desire", "repair", "value"])
    lots_items = report.get("lots") or []
    axis_label = "/".join(a.upper() for a in axes)

    if args.dry_run:
        out_payload: dict[str, Any] = {
            "dry_run": True,
            "axes": axes,
            "scored_at": report.get("scored_at"),
            "lots_to_update": [it.get("lot_id") for it in lots_items],
            "modified_files": [],
            "commit_subject": f"Scoring ({axis_label}) {report.get('scored_at')}: {len(lots_items)} lots",
            "commit_body": "",
        }
    else:
        wr = _apply_report_to_registry(repo_root, report)
        out_payload = {
            "published": True,
            "axes": axes,
            "scored_at": report.get("scored_at"),
            **wr,
            "commit_subject": f"Scoring ({axis_label}) {report.get('scored_at')}: {len(wr['updated_lots'])} lots",
            "commit_body": "",
        }

    text = json.dumps(out_payload, ensure_ascii=False, indent=2) + "\n"
    if getattr(args, "out", None):
        out_p = Path(args.out)
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_text(text, encoding="utf-8", newline="\n")
    print(text, end="")
    return EXIT_OK


def cmd_audit(args: argparse.Namespace) -> int:
    del args
    repo_root = Path(REPO_ROOT_DEFAULT).resolve()
    # Respect --repo-root via closure in build_parser; override below if passed
    return _audit_repo(repo_root)


def _audit_repo(repo_root: Path) -> int:
    errors: list[str] = []
    warnings: list[str] = []

    try:
        cfg = load_scoring_config(repo_root)
    except Exception as exc:
        print(json.dumps({"ok": False, "errors": [str(exc)]}, ensure_ascii=False, indent=2))
        return EXIT_AUDIT_FAIL

    profiles = cfg.get("profiles") or {}
    searches = reg.load_searches(repo_root)

    for sid, scfg in sorted(searches.items()):
        line = str(scfg.get("line") or sid)
        st = str(scfg.get("status") or "active")
        if line not in profiles:
            if st == "active":
                errors.append(f"Active search `{sid}` (line `{line}`) is missing a profile in rules/scoring.yaml")
            else:
                warnings.append(f"Search `{sid}` (status `{st}`) has no profile in rules/scoring.yaml yet")
            continue

        prof = profiles[line]
        weights = {k: float(v) for k, v in (prof.get("weights") or {}).items()}
        if any(v < 0 for v in weights.values()) or sum(weights.values()) <= 0:
            errors.append(f"Profile `{line}` has invalid weights: {weights}")

        m_cfg = prof.get("mileage") or {}
        v_max = float(m_cfg.get("v_max", 0))
        p = float(m_cfg.get("p", 0))
        if v_max <= 0 or p <= 1.0:
            errors.append(f"Profile `{line}` has invalid mileage params v_max={v_max}, p={p}")
        else:
            s0 = compute_s_mileage(0, v_max, p)
            sv = compute_s_mileage(v_max, v_max, p)
            if s0 is None or abs(s0 - 100.0) > 1e-9 or sv is None or abs(sv) > 1e-9:
                errors.append(f"Profile `{line}` fails s_mileage boundary check: s(0)={s0}, s(v_max)={sv}")
            prev = 101.0
            for v_chk in range(0, int(v_max) + 1, 5):
                cur = compute_s_mileage(float(v_chk), v_max, p)
                if cur is None or cur >= prev:
                    errors.append(f"Profile `{line}` fails monotonicity at v={v_chk}")
                prev = cur or 0.0

        yr_range = (scfg.get("site") or {}).get("year") or []
        inc_trims = (scfg.get("trims") or {}).get("include") or []
        tby = prof.get("trim_by_year") or {}
        for tr in inc_trims:
            if tr not in tby:
                errors.append(f"Profile `{line}` missing included trim `{tr}`")
            elif len(yr_range) == 2:
                for y in range(int(yr_range[0]), int(yr_range[1]) + 1):
                    if str(y) not in tby[tr] and y not in tby[tr]:
                        errors.append(f"Profile `{line}` trim `{tr}` missing MY `{y}`")

        if weights.get("engine", 0.0) > 0:
            inc_eng = (scfg.get("engine") or {}).get("include") or []
            for eng in inc_eng:
                if eng not in (prof.get("engine_scores") or {}):
                    errors.append(f"Profile `{line}` missing included engine `{eng}`")

    rr_w = {k: float(v) for k, v in ((cfg.get("restoration_risk") or {}).get("weights") or {}).items()}
    if not rr_w or any(v < 0 for v in rr_w.values()) or abs(sum(rr_w.values()) - 1.0) > 1e-6:
        errors.append(f"restoration_risk.weights must sum to 1.0, got {rr_w}")

    va_cfg = cfg.get("value_assessment") or {}
    c6 = compute_georgia_customs(va_cfg, engine_cc=1984, manufacture_year=2021, declaration_year=2027)
    c7 = compute_georgia_customs(va_cfg, engine_cc=1984, manufacture_year=2020, declaration_year=2027)
    if c6["over_6y_cliff"] or not c7["over_6y_cliff"] or c7["excise_gel"] <= c6["excise_gel"] * 2.5:
        errors.append(f"Georgia customs cliff invariant failed: age6={c6}, age7={c7}")

    for sname, sched in ((va_cfg.get("auction_fees") or {}).items()):
        for tkey in ("buyer_tiers", "virtual_bid_tiers"):
            tiers = sched.get(tkey) or []
            if not tiers:
                errors.append(f"auction_fees.{sname}.{tkey} is empty")
                continue
            prev_mb = -1.0
            for t in tiers:
                mb = float(t["max_bid"])
                if mb <= prev_mb:
                    errors.append(f"auction_fees.{sname}.{tkey} not strictly increasing at {mb}")
                prev_mb = mb

    ok = not errors
    print(json.dumps({
        "ok": ok,
        "profiles_checked": sorted(profiles.keys()),
        "active_searches": sorted(sid for sid, c in searches.items() if c.get("status") == "active"),
        "errors": errors,
        "warnings": warnings,
    }, ensure_ascii=False, indent=2))
    return EXIT_OK if ok else EXIT_AUDIT_FAIL


def _cmd_audit_entry(args: argparse.Namespace) -> int:
    return _audit_repo(Path(args.repo_root).resolve())


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def _add_common_axis_args(sp: argparse.ArgumentParser) -> None:
    sp.add_argument("--obs", action="append", default=[], help="Path(s) to raw_scoring JSON observations")
    sp.add_argument("--include-sold", action="store_true")
    sp.add_argument("--search", default=None)
    sp.add_argument("--lots", default=None, help="Comma/space-separated lot_ids or VINs")
    sp.add_argument("--decision", default=None, help="Filter by decision(s), e.g. bidding,watching")
    sp.add_argument("--declaration-year", type=int, default=None)
    sp.add_argument("--gel-rate", type=float, default=None)
    sp.add_argument("--write", action="store_true", help="Write computed axis directly to registry/")
    sp.add_argument("--summary-only", action="store_true")
    sp.add_argument("--out", default=None)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Deterministic lot scoring CLI (DESIRE / REPAIR / VALUE) for auctioneer.")
    p.add_argument("--repo-root", default=str(REPO_ROOT_DEFAULT), help="Repository root path")
    sub = p.add_subparsers(dest="command", required=True)

    sp_plan = sub.add_parser("plan", help="Discover active lots in registry/ and list missing inputs")
    sp_plan.add_argument("--axis", choices=list(VALID_AXES), default="all")
    sp_plan.add_argument("--include-sold", action="store_true")
    sp_plan.add_argument("--search", default=None)
    sp_plan.add_argument("--lots", default=None)
    sp_plan.add_argument("--decision", default=None)
    sp_plan.add_argument("--out", default=None)
    sp_plan.set_defaults(func=cmd_plan)

    sp_des = sub.add_parser("desire", help="Independently compute DESIRE (D) without touching R or V")
    _add_common_axis_args(sp_des)
    sp_des.set_defaults(func=cmd_desire)

    sp_rep = sub.add_parser("repair", help="Independently compute REPAIR (R) without touching D or V")
    _add_common_axis_args(sp_rep)
    sp_rep.set_defaults(func=cmd_repair)

    sp_val = sub.add_parser("value", help="Independently compute Georgia VALUE (V) without touching D or R")
    _add_common_axis_args(sp_val)
    sp_val.set_defaults(func=cmd_value)

    sp_build = sub.add_parser("build", help="Compute selected axis or all (D/R/V) across registry lots")
    sp_build.add_argument("--axis", choices=list(VALID_AXES), default="all")
    _add_common_axis_args(sp_build)
    sp_build.set_defaults(func=cmd_build)

    sp_cv = sub.add_parser("calc-v", help="Standalone Georgia landed-cost and b_max calculator")
    sp_cv.add_argument("--profile", default="audi-q5-2021-2024")
    sp_cv.add_argument("--auction", default="Copart", choices=["Copart", "IAAI"])
    sp_cv.add_argument("--state", default="VA", help="US state code or location string")
    sp_cv.add_argument("--year", type=int, required=True, help="Model Year")
    sp_cv.add_argument("--mfg-year", type=int, default=None, help="Actual manufacture year from door jamb sticker")
    sp_cv.add_argument("--declaration-year", type=int, default=None)
    sp_cv.add_argument("--gel-rate", type=float, default=None)
    sp_cv.add_argument("--clean-title", action="store_true")
    sp_cv.add_argument("--bid", type=float, default=None)
    sp_cv.add_argument("--auction-fees", type=float, default=None)
    sp_cv.add_argument("--broker-fee", type=float, default=None)
    sp_cv.add_argument("--inland", type=float, default=None)
    sp_cv.add_argument("--ocean", type=float, default=None)
    sp_cv.add_argument("--port-unloading", type=float, default=None)
    sp_cv.add_argument("--insurance", type=float, default=None)
    sp_cv.add_argument("--repair-expected", type=float, default=None)
    sp_cv.add_argument("--repair-high", type=float, default=None)
    sp_cv.add_argument("--buffer", type=float, default=None)
    sp_cv.add_argument("--market", type=float, default=None, help="Effective Georgia market value (USD)")
    sp_cv.add_argument("--market-asking", type=float, default=None, help="myauto.ge asking median (USD)")
    sp_cv.add_argument("--vin-tier", choices=["light", "medium", "heavy"], default=None)
    sp_cv.add_argument("--target-all-in", type=float, default=None, help="Optional target all-in landed+repair cap T (USD) for b_max")
    sp_cv.add_argument("--v-limit", type=float, default=None, help="Deprecated alias for --target-all-in")
    sp_cv.set_defaults(func=cmd_calc_v)

    sp_pub = sub.add_parser("publish", help="Write axis report to registry/ locally (use git_sync.py publish --zone core to commit/push)")
    sp_pub.add_argument("--report", required=True)
    sp_pub.add_argument("--dry-run", action="store_true")
    sp_pub.add_argument("--out", default=None, help="Optional JSON report output path (consumable by git_sync.py publish --zone core --from-report)")
    sp_pub.set_defaults(func=cmd_publish)

    sp_aud = sub.add_parser("audit", help="Validate rules/scoring.yaml and active-search alignment")
    sp_aud.add_argument("--offline", action="store_true")
    sp_aud.set_defaults(func=_cmd_audit_entry)

    return p


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
